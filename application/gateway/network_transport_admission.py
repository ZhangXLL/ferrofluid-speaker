"""Renewed same-boot transport scope, independent of wake/action/media grants."""
from dataclasses import replace
import secrets
import sqlite3
import time

from .core import Rejected,canonical,strict_json
from .network_connection_monitor import EndpointScope,BoundConnectionMonitor
from .network_identity import _load


class TransportAdmission(EndpointScope):
    refresh_seconds=5
    # The device allows a 5s TLS handshake. Include its reply tail, still
    # bounded by the original 10s refresh and 3s signed request freshness.
    request_seconds=6

    def __init__(self,checker):
        super().__init__(checker)
        if not checker.current(self.candidate):raise Rejected('NET_ADMISSION_INITIAL_PROOF_EXPIRED')
        self.id=secrets.token_hex(16);self.sequence=0;self.boot_id=None
        self.started_ms=checker.clock_ms();self.started=time.monotonic()
        self.deadline=self.refresh_deadline=self.next_refresh=self.started
        self._snapshot=None;self.request_count=0
        self.diagnostic={}
        self._renew(initial=True)

    def _renew(self,*,initial=False):
        if self.invalidated.is_set():raise Rejected('NET_ADMISSION_INVALIDATED')
        if not initial and not self.current(self._snapshot):raise Rejected('NET_ADMISSION_EXPIRED')
        checker=self.checker;t=checker.transcript
        store,active=checker.project.open_bound_readonly()
        transport=None;sent=None
        self.diagnostic=dict(stage='local_binding_check',sequence=self.sequence+1,requests=0,
            automatic_retries=0)
        try:
            if active!=t or not checker.interface_current():raise Rejected('NET_ADMISSION_BINDING_CHANGED')
            host=_load(checker.project.root/'identity/host-identity.dpapi')
            ca=(checker.project.root/'identity/ca.pem').read_bytes()
            preparing=time.monotonic()
            deadline=min(preparing+self.request_seconds,self.refresh_deadline) if not initial else preparing+self.request_seconds
            self.diagnostic.update(request_budget_ms=round((deadline-preparing)*1000),
                scope_remaining_ms=round((self.refresh_deadline-preparing)*1000) if not initial else None)
            transport=checker.transport_factory(checker.transport.profile,host,ca,verify_name=t.tls_name,
                device_id=t.device_id,pinned_device_key=t.device_key,host_id=t.host_id,pinned_host_key=t.host_key,
                deadline=deadline,
                max_requests=1,max_response_bytes=8192)
            transport.cancelled=checker.cancelled
            if initial and not checker.current(self.candidate):raise Rejected('NET_ADMISSION_INITIAL_PROOF_EXPIRED')
            # The existing absolute deadline includes handshake time; only
            # the request freshness window starts after authenticated TLS.
            sent=time.monotonic();now=None;request={}
            def body():
                nonlocal now
                now=checker.clock_ms()
                request.update(schema=1,kind='transport_admission_request',host_id=t.host_id,device_id=t.device_id,
                    binding_epoch=t.binding_epoch,transcript_sha256=t.digest(),nonce=secrets.token_hex(16),
                    issued_ms=now-1000,expires_ms=now+2000,admission_id=self.id,sequence=self.sequence+1)
                self.diagnostic.update(issued_ms=request['issued_ms'],expires_ms=request['expires_ms'])
                return canonical(request).encode()
            self.request_count+=1
            self.diagnostic.update(stage='admission_request',sequence=self.sequence+1,
                context_setup_ms=round((sent-preparing)*1000))
            response=transport.request('POST','/api/network/admission',body_factory=body)
            reply=strict_json(response.body,2048)
            expected=dict(request,kind='transport_admission_response',server_spki=t.device_key,client_spki=t.host_key,
                business_admitted=False)
            checks=dict(http_status=response.status==200,peer_spki=response.peer_spki==t.device_key,
                fields=set(reply)==set(expected)|{'boot_id','remaining_ms','refresh_ms'},
                request_echo=all(type(reply.get(k)) is type(v) and reply.get(k)==v for k,v in expected.items()),
                remaining_ms=type(reply.get('remaining_ms')) is int and 0<reply['remaining_ms']<=240000,
                refresh_ms=type(reply.get('refresh_ms')) is int and reply['refresh_ms']==10000,
                boot_id=type(reply.get('boot_id')) is str and len(reply['boot_id'])==32 and
                    all(c in '0123456789abcdef' for c in reply['boot_id']) and
                    (self.boot_id is None or reply['boot_id']==self.boot_id),
                # The device checks request freshness; its independent scope
                # remains valid after that request's expires_ms.
                response_before_deadline=time.monotonic()<transport.deadline,
                wall_clock_in_response_window=now<=checker.clock_ms()<now+3000,
                interface_current=checker.interface_current(),binding_current=store.current(t))
            self.diagnostic.update(stage='admission_reply',http_status=response.status,
                failed_checks=[k for k,v in checks.items() if not v],
                device_error=reply.get('error') if reply.get('error')=='NET_ADMISSION_NOT_CURRENT' else None)
            if not all(checks.values()):
                raise Rejected('NET_ADMISSION_REPLY_INVALID')
            # Upper bound for replacing this scope after its device lease ends;
            # unlike refresh_deadline, this must include the received reply tail.
            self.replacement_after=time.monotonic()+min(reply['remaining_ms'],reply['refresh_ms'])/1000+.1
            if initial:
                self.boot_id=reply['boot_id']
                self.deadline=sent+reply['remaining_ms']/1000
                self._snapshot=replace(self.candidate.snapshot,expires_unix_ms=now+reply['remaining_ms'])
            self.refresh_deadline=min(self.deadline,sent+reply['refresh_ms']/1000)
            self.next_refresh=sent+self.refresh_seconds;self.sequence+=1
            if not self.current(self._snapshot):raise Rejected('NET_ADMISSION_LATE')
            self.diagnostic['stage']='complete'
        except BaseException:
            self.invalidate();raise
        finally:
            if sent is not None:self.diagnostic['request_elapsed_ms']=round((time.monotonic()-sent)*1000)
            if transport is not None:
                self.diagnostic.update(requests=transport.requests,response_bytes=transport.response_bytes,
                    transport=dict(transport.diagnostic))
            checker.diagnostic['transport_admission']=dict(self.diagnostic)
            store.close()

    def snapshot(self):
        return self._snapshot if self.current(self._snapshot) else None

    def current(self,snapshot):
        valid=(snapshot is not None and snapshot==self._snapshot and not self.invalidated.is_set()
            and not self.checker.cancelled.is_set() and self.started_ms<=self.checker.clock_ms()<snapshot.expires_unix_ms
            and time.monotonic()<min(self.deadline,self.refresh_deadline))
        if valid:
            try:
                store,t=self.checker.project.open_bound_readonly()
                try:valid=t==self.checker.transcript and store.current(t) and self.checker.interface_current()
                finally:store.close()
            except (Rejected,OSError,sqlite3.Error):valid=False
        if not valid:self.invalidate()
        return valid

    def watch(self,snapshot,callback):
        current=self.current(snapshot)
        with self.lock:
            notify=not current or self.invalidated.is_set()
            if not notify:self.listeners.add(callback)
        if notify:callback()
        def unsubscribe():
            with self.lock:self.listeners.discard(callback)
        return unsubscribe

    def maintain(self,*,reserve_seconds=0):
        if time.monotonic()>=self.deadline:
            self.invalidate();return False
        if not self.current(self._snapshot):raise Rejected('NET_ADMISSION_EXPIRED')
        now=time.monotonic()
        # The shared gate must leave time for this request and the next renewal.
        if now>=self.next_refresh or reserve_seconds and now+reserve_seconds+self.request_seconds>=self.refresh_deadline:
            self._renew()
        return True


class BoundAdmissionMonitor(BoundConnectionMonitor):
    interval_seconds=240

    def _make_scope(self):return TransportAdmission(self.connector.checker)

    @property
    def diagnostic(self):
        result=self.connector.diagnostic
        admission=self.connector.checker.diagnostic.get('transport_admission')
        if admission is not None:result['transport_admission']=admission
        return result

    def _scope_status(self,scope):
        return dict(transport_admission=True,action_lease_granted=False,media_grant_created=False,
            admission_sequence=scope.sequence if scope is not None else None,
            admission_requests=scope.request_count if scope is not None else None)
