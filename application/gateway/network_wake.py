"""Device-signed, single physical wake observation. No ASR, Agent or lease."""
import re
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from .agent_network import Wake
from .agent_adapter import AgentError
from .core import Rejected, canonical, strict_json
from .network_bound_check import system_time_ms
from .network_identity import _load
from .network_time_recovery import _certificate


def wake_message(value):
    names = ('device_id','host_id','binding_epoch','transcript_sha256','boot_id','admission_id',
        'endpoint_key','wake_id','sequence','issued_unix_ms','expires_unix_ms')
    return ('FFWAKE-1|'+'|'.join(str(value[n]) for n in names)).encode('ascii')


class BoundWakeObservation:
    def __init__(self, checker, admission, *, wall=None, capture=False):
        self.checker, self.admission = checker, admission
        self.wall = checker.clock_ms if wall is None else wall
        self.certificate_clock = system_time_ms if wall is None else wall
        self.snapshot = admission.snapshot()
        self.used = False
        self.seen = set()
        self.accepted = 0
        self.sequence_floor = 0
        self.failure = None
        self.last = None
        self.received_ms = None
        self.received_monotonic = None
        self.diagnostic = {}
        self.failure_diagnostic = {}
        self.receive_diagnostic = {}
        self.cleanup_diagnostic = {}
        self.capture = capture

    def control(self, op):
        diagnostic = dict(operation=op,stage='scope_check',requests=0,automatic_retries=0)
        started = time.monotonic()
        try:
            return self._control(op,diagnostic)
        except Exception as error:
            diagnostic['error'] = str(error) if isinstance(error,Rejected) else 'NET_WAKE_CONTROL_RESULT_UNKNOWN'
            if op!='stop':self.failure_diagnostic = diagnostic
            raise
        finally:
            diagnostic['elapsed_ms'] = round((time.monotonic()-started)*1000)
            if op=='stop':self.cleanup_diagnostic = diagnostic
            else:self.diagnostic = diagnostic

    def _control(self, op, diagnostic):
        if op not in (('arm_capture','status','stop') if self.capture else ('arm','status','stop')) or op.startswith('arm') and self.used:
            raise Rejected('NET_WAKE_OBSERVATION_NOT_AVAILABLE')
        if not self.admission.current(self.snapshot):raise Rejected('NET_WAKE_SCOPE_NOT_CURRENT')
        checker, t = self.checker, self.checker.transcript
        diagnostic['stage'] = 'local_binding_check'
        store, active = checker.project.open_bound_readonly();transport = None
        sent = None
        try:
            if active!=t or not checker.interface_current():raise Rejected('NET_WAKE_BINDING_CHANGED')
            diagnostic['stage'] = 'tls_context'
            preparing = time.monotonic()
            transport = checker.transport_factory(checker.transport.profile,
                _load(checker.project.root/'identity/host-identity.dpapi'),
                (checker.project.root/'identity/ca.pem').read_bytes(),verify_name=t.tls_name,
                device_id=t.device_id,pinned_device_key=t.device_key,host_id=t.host_id,
                pinned_host_key=t.host_key,deadline=time.monotonic()+3,max_requests=1,max_response_bytes=4096)
            transport.cancelled = checker.cancelled
            sent = time.monotonic()
            diagnostic.update(stage='control_request',context_setup_ms=round((sent-preparing)*1000))
            identity = dict(schema=1,op=op,device_id=t.device_id,host_id=t.host_id,binding_epoch=t.binding_epoch,
                transcript_sha256=t.digest(),boot_id=self.admission.boot_id,admission_id=self.admission.id,
                endpoint_key=self.snapshot.key())
            if op.startswith('arm'):self.used = True
            def body():
                if not self.admission.current(self.snapshot):raise Rejected('NET_WAKE_SCOPE_NOT_CURRENT')
                now=self.wall()
                diagnostic.update(issued_ms=now-1000,expires_ms=now+2000)
                return canonical(dict(identity,issued_ms=now-1000,expires_ms=now+2000)).encode()
            response = transport.request('POST','/api/network/wake-observation',
                body_factory=body)
            result = strict_json(response.body,4096)
            diagnostic.update(stage='control_reply',http_status=response.status)
            if response.status!=200 or response.peer_spki!=t.device_key or not isinstance(result,dict):
                raise Rejected('NET_WAKE_CONTROL_RESULT_UNKNOWN')
            if result.get('ok') is not True:
                known = {'NET_WAKE_REQUEST_INVALID','NET_WAKE_SCOPE_NOT_CURRENT','NET_WAKE_OBSERVATION_ALREADY_USED',
                    'NET_CAPTURE_RESERVATION_REJECTED','NET_WAKE_WORKER_UNAVAILABLE'}
                diagnostic['device_error'] = result.get('error') if result.get('error') in known else None
                raise Rejected(result.get('error') if result.get('error') in known else 'NET_WAKE_CONTROL_RESULT_UNKNOWN')
            expected = set(identity)|{'status','ok','armed','used','submitted','published','sequence',
                'observer_only','action_lease_granted','production_accepted'}
            if 'repeat_wake_supported' in result:
                expected|={'repeat_wake_supported','capture_idle'}
                if result['repeat_wake_supported'] is not True or type(result.get('capture_idle')) is not bool:
                    raise Rejected('NET_WAKE_CONTROL_RESULT_UNKNOWN')
            if (set(result)!=expected or any(type(result.get(k)) is not type(v) or result[k]!=v for k,v in identity.items())
                    or any(type(result.get(n)) is not bool for n in ('armed','used','submitted','published'))
                    or type(result.get('sequence')) is not int or not 0<=result['sequence']<=0x7fffffff
                    or type(result.get('observer_only')) is not bool
                    or op.startswith('arm') and result['observer_only'] is not (not self.capture)
                    or result.get('action_lease_granted') is not False
                    or result.get('production_accepted') is not False
                    or not store.current(t) or not self.admission.current(self.snapshot)):
                raise Rejected('NET_WAKE_CONTROL_RESULT_UNKNOWN')
            diagnostic['stage'] = 'complete'
            if op.startswith('arm'):self.sequence_floor=result['sequence']
            return result
        finally:
            if sent is not None:diagnostic['request_elapsed_ms'] = round((time.monotonic()-sent)*1000)
            if transport:diagnostic.update(requests=transport.requests,response_bytes=transport.response_bytes,
                transport=dict(transport.diagnostic))
            store.close()

    def receive(self, topic, payload):
        t = self.checker.transcript
        if topic!='ferrofluid/'+t.device_id+'/state':return None
        value = strict_json(payload,4096)
        if not isinstance(value,dict) or value.get('kind')!='bound_wake_observation':return None
        expected = {'schema','kind','device_id','host_id','binding_epoch','transcript_sha256','boot_id',
            'admission_id','endpoint_key','wake_id','sequence','issued_unix_ms','expires_unix_ms',
            'device_certificate','signature'}
        if not self.used or set(value)!=expected:raise Rejected('NET_WAKE_EVENT_INVALID')
        if (type(value.get('schema')) is not int or value['schema']!=1
                or type(value.get('binding_epoch')) is not int
                or (value.get('device_id'),value.get('host_id'),value.get('binding_epoch'),value.get('transcript_sha256'),
                    value.get('boot_id'),value.get('admission_id'),value.get('endpoint_key')) !=
                    (t.device_id,t.host_id,t.binding_epoch,t.digest(),self.admission.boot_id,self.admission.id,self.snapshot.key())
                or not self.admission.current(self.snapshot)):
            raise Rejected('NET_WAKE_SCOPE_NOT_CURRENT')
        for name, maximum in (('device_certificate',2400),('signature',160)):
            raw = value.get(name)
            if not isinstance(raw,str) or len(raw)>maximum or len(raw)%2 or not re.fullmatch('[0-9a-f]+',raw):
                raise Rejected('NET_WAKE_EVENT_INVALID')
        wake = Wake(t.device_id,t.host_id,value['wake_id'],value['boot_id'],value['sequence'],value['endpoint_key'],
            value['issued_unix_ms'],value['expires_unix_ms'])
        received=self.wall()
        self.receive_diagnostic=dict(received_ms=received,issued_ms=wake.issued_unix_ms,
            expires_ms=wake.expires_unix_ms,stage='freshness_before_signature')
        if type(wake.issued_unix_ms) is int:self.receive_diagnostic['age_ms']=received-wake.issued_unix_ms
        try:wake.validate(self.snapshot,received)
        except AgentError as error:
            # Device monotonic time can lead the PC slightly. Verify the
            # original signed interval, then wait for its actual not-before.
            if (error.code!='auto_wake_expired'
                    or not received<wake.issued_unix_ms<=received+1000):raise
            wake.validate(self.snapshot,wake.issued_unix_ms)
        verifying=time.monotonic()
        try:
            cert = _certificate(bytes.fromhex(value['device_certificate']),
                (self.checker.project.root/'identity/ca.pem').read_bytes(),t,True,self.certificate_clock())
            cert.public_key().verify(bytes.fromhex(value['signature']),wake_message(value),ec.ECDSA(hashes.SHA256()))
        except Exception:raise Rejected('NET_WAKE_SIGNATURE_REJECTED') from None
        self.receive_diagnostic.update(stage='freshness_after_signature',signature_ms=round((time.monotonic()-verifying)*1000))
        remaining=wake.issued_unix_ms-self.wall()
        if remaining>0:
            self.receive_diagnostic.update(stage='waiting_not_before',not_before_wait_ms=min(remaining,1000))
            wait_deadline=time.monotonic()+1
            # Windows timed waits can return just before the requested millisecond.
            while remaining>0 and time.monotonic()<wait_deadline:
                if self.checker.cancelled.wait(min(remaining/1000,max(0,wait_deadline-time.monotonic()))):break
                remaining=wake.issued_unix_ms-self.wall()
        wake.validate(self.snapshot,self.wall())
        if not self.admission.current(self.snapshot):raise Rejected('NET_WAKE_SCOPE_NOT_CURRENT')
        marker = (wake.boot_id,wake.sequence,wake.wake_id)
        if wake.sequence<=self.sequence_floor or marker in self.seen or self.accepted:raise Rejected('NET_WAKE_REPLAYED')
        received_ms=self.wall()
        wake.validate(self.snapshot,received_ms)
        self.received_ms=received_ms;self.received_monotonic=time.monotonic()
        self.receive_diagnostic.update(stage='complete',verified_ms=received_ms)
        self.seen.add(marker);self.accepted += 1;self.last = wake
        return wake

    def status(self):
        return dict(status='signed_wake_observation_verified' if self.accepted else 'signed_wake_observation_waiting',
            accepted=self.accepted,error=self.failure,wake_id=self.last.wake_id if self.last else None,
            observer_only=not self.capture,action_lease_granted=False,asr_calls=0,agent_calls=0,tts_calls=0,
            control_diagnostic=dict(self.diagnostic),failure_diagnostic=dict(self.failure_diagnostic),
            receive_diagnostic=dict(self.receive_diagnostic),
            cleanup_diagnostic=dict(self.cleanup_diagnostic),
            production_accepted=False)
