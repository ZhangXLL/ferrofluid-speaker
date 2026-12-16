"""One bounded discover → optional signed restore → real mTLS/current cycle."""
from dataclasses import replace
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .core import Rejected,canonical
from .network_bootstrap import BootstrapClient
from .network_bound_check import BoundNetworkCheck,system_time_ms
from .network_discovery import Interface,discover,address
from .network_endpoint_candidate import parse_endpoint_profile
from .network_identity import _load,_private_key
from .network_time_recovery import _certificate,_challenge,time_message
from .network_setup import _hex
from .network_interfaces import InterfaceSelection,local_interfaces


def open_message(transcript,boot_id):
    return ('|'.join(('FFTIME-OPEN-1',transcript.device_id,transcript.host_id,
        str(transcript.binding_epoch),transcript.digest(),boot_id))).encode('ascii')


class DeviceRequestClock:
    """Keep request timestamps on the device timeline during a daily run."""
    def __init__(self, *, wall=system_time_ms, monotonic_ns=time.monotonic_ns):
        self.wall = wall
        self.monotonic_ns = monotonic_ns
        self.reset()

    def reset(self):
        self.anchor = self.wall(), self.monotonic_ns()
        return self.anchor[0]

    def __call__(self):
        unix_ms, monotonic_ns = self.anchor
        return unix_ms + (self.monotonic_ns() - monotonic_ns) // 1_000_000


class BoundNetworkConnect:
    def __init__(self,*,browser=discover,bootstrap_factory=BootstrapClient,transport_factory=None,interface_provider=local_interfaces):
        self.browser,self.bootstrap_factory=browser,bootstrap_factory
        self.checker=BoundNetworkCheck(**({'transport_factory':transport_factory} if transport_factory else {}))
        self.request_clock=None
        self.used=False;self.bootstrap=None;self.diagnostic={}
        self.interface_provider=interface_provider
        self.interface_selection=None

    @property
    def project(self):return self.checker.project

    def check(self,fields):return self.connect(fields)

    def load(self,fields):
        result=self.checker.load(fields)
        result['status']='network_connect_project_loaded_read_only'
        return result

    def connect(self,fields):
        if self.checker.project is None or self.used:raise Rejected('NET_CONNECT_NOT_AVAILABLE')
        interface=Interface(fields['interface'],fields['interface_ip'],fields['interface_cidr'])
        interface.network()
        if self.checker.cancelled.is_set():raise Rejected('NET_DISCOVERY_CANCELLED')
        if self.interface_selection is None:
            self.interface_selection=InterfaceSelection(interface,self.interface_provider)
        elif self.interface_selection.selected.interface!=interface:
            raise Rejected('NET_INTERFACE_CHANGED')
        self.interface_selection.require_current()
        self.checker.interface_current=self.interface_selection.current
        if self.request_clock is not None:
            self.checker.clock_ms=self.request_clock
        self.used=True
        self.diagnostic=dict(stage='discovery',discovery_seconds=5,total_seconds=20,
            bootstrap_requests=0,max_bootstrap_requests=3,https_requests=0,
            automatic_retries=0,time_restore_sent=False,transaction_created=False,begin_sent=False)
        deadline=time.monotonic()+20
        project,t=self.checker.project,self.checker.transcript
        store,active=project.open_bound_readonly()
        try:
            if active!=t:raise Rejected('NET_CONNECT_BINDING_CHANGED')
            candidates=self.browser(interface,duration=5,cancelled=self.checker.cancelled)
            self.interface_selection.require_current()
            addresses={ip for c in candidates if c.kind=='device' and c.identity_hint==t.device_id
                and c.key_hint==t.device_key and c.port==8443 and c.interface==interface
                and c.expires_at>time.monotonic() for ip in c.addresses}
            self.diagnostic.update(discovered_addresses=len(addresses),endpoint_source='mdns')
            hint=fields.get('device_endpoint_hint')
            if not addresses and isinstance(hint,dict) and all(hint.get(k)==v for k,v in dict(
                    device_id=t.device_id,transcript_sha256=t.digest(),
                    interface=interface.identifier,interface_ip=interface.address,interface_cidr=interface.subnet).items()):
                # A remembered address supplies routing only; metadata and the
                # original mutual TLS/current checks below still establish trust.
                try:ip=address(hint.get('dial_ip'),interface)
                except Rejected:pass
                else:
                    addresses.add(ip)
                    self.diagnostic['endpoint_source']='last_verified_address_hint'
            if len(addresses)!=1:raise Rejected('NET_DISCOVERY_NOT_FOUND' if not addresses else 'NET_DISCOVERY_AMBIGUOUS')
            selected=dict(fields,dial_ip=addresses.pop())
            profile=parse_endpoint_profile(canonical(dict(interface=interface.identifier,
                interface_ip=interface.address,interface_cidr=interface.subnet,dial_ip=selected['dial_ip'],
                port=8443,profile_revision=1,binding_revision=t.binding_epoch)).encode())
            self.bootstrap=self.bootstrap_factory(replace(profile,port=8444),
                deadline=min(deadline,time.monotonic()+10),cancelled=self.checker.cancelled)
            self.diagnostic.update(stage='bootstrap_metadata',dial_ip=profile.dial_ip)
            info=self.bootstrap.request(dict(op='bootstrap'))
            self.interface_selection.require_current()
            _metadata(info,t)
            self.diagnostic['boot_id_hint']=info['boot_id']
            self.diagnostic['bootstrap_state_hint']=dict(clock_valid=info['clock_valid'],
                https_started=info['https_started'],authenticated=False)
            if not info['clock_valid'] or not info['https_started']:
                self.diagnostic['stage']='local_credentials'
                host=_load(project.root/'identity/host-identity.dpapi')
                ca=(project.root/'identity/ca.pem').read_bytes()
                _certificate(host.certificate_pem,ca,t,False,int(time.time()*1000))
                if host.ca_pem!=ca:raise Rejected('NET_TIME_HOST_REJECTED')
                cert=x509.load_pem_x509_certificate(host.certificate_pem)
                authorization=_private_key(host).sign(open_message(t,info['boot_id']),ec.ECDSA(hashes.SHA256()))
                self.diagnostic['stage']='signed_device_challenge'
                self.interface_selection.require_current()
                challenge=self.bootstrap.request(dict(op='network_time_challenge',boot_id=info['boot_id'],
                    host_certificate=cert.public_bytes(serialization.Encoding.DER).hex(),signature=authorization.hex()))
                nonce=_challenge(challenge,ca,t,int(time.time()*1000))
                self.interface_selection.require_current()
                if not store.current(t):raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
                now=self.request_clock.reset() if self.request_clock is not None else system_time_ms()
                signature=_private_key(host).sign(time_message(t,nonce,now),ec.ECDSA(hashes.SHA256()))
                self.diagnostic.update(stage='signed_time_restore',time_restore_sent=True)
                self.bootstrap.request(dict(op='time_restore',nonce=nonce,unix_ms=now,signature=signature.hex()))
            self.diagnostic['stage']='mtls_current'
            self.interface_selection.require_current()
            if time.monotonic()>=deadline:raise Rejected('NET_CONNECT_DEADLINE')
            result=self.checker.check(selected,deadline=deadline)
            self.interface_selection.require_current()
            result['interface_selection']=dict(adapter_id=self.interface_selection.selected.adapter_id,
                index=self.interface_selection.selected.index,os_verified=True)
            self.diagnostic.update(stage='complete',https_requests=result['diagnostic']['requests'])
            result.update(status='network_connect_candidate_verified',connect_diagnostic=self.diagnostic,
                binding_preserved=True,device_actions=0,production_accepted=False)
            return result
        finally:
            store.close()
            self.diagnostic['elapsed_ms']=round((time.monotonic()-(deadline-20))*1000)
            if self.bootstrap:
                self.diagnostic.update(bootstrap_requests=self.bootstrap.requests,
                    bootstrap_transport=dict(self.bootstrap.diagnostic))
            self.diagnostic['https_requests']=self.checker.diagnostic.get('requests',0)
            if self.checker.diagnostic:
                self.diagnostic['https_current']=dict(self.checker.diagnostic)

    def cancel(self):self.checker.cancel()


def _metadata(info,t):
    if (set(info)!={'ok','production_accepted','device_id','host_id','binding_epoch',
            'transcript_sha256','boot_id','device_spki','tls_name','clock_valid','https_started'}
            or (info['device_id'],info['host_id'],info['binding_epoch'],info['transcript_sha256'],
                info['device_spki'],info['tls_name'])!=(t.device_id,t.host_id,t.binding_epoch,t.digest(),t.device_key,t.tls_name)
            or not _hex(info['boot_id'],32) or type(info['binding_epoch']) is not int
            or type(info['clock_valid']) is not bool or type(info['https_started']) is not bool):
        raise Rejected('NET_BOOTSTRAP_METADATA_INVALID')
