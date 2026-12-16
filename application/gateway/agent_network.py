"""I5 immutable network seam. Never discovers, pairs, loads keys or sends I/O."""
from dataclasses import dataclass
import hashlib
import json
import math
import re
from urllib.parse import urlsplit
from .agent_adapter import AgentError,bounded_id

CONTRACT='ferrofluid.auto-session.v1'
HEX=re.compile(r'[0-9a-f]{32}\Z')


def denied(code):raise AgentError(code,'auto_session')


def hexid(value):
    if not isinstance(value,str) or not HEX.fullmatch(value):denied('auto_identifier_invalid')
    return value


@dataclass(frozen=True)
class EndpointSnapshot:
    device_id:str
    host_id:str
    origin:str
    interface:str
    profile_revision:int
    binding_epoch:int
    binding_revision:int
    trust_ref:str
    expires_unix_ms:int

    def __post_init__(self):
        if not isinstance(self.device_id,str) or not re.fullmatch('[0-9a-f]{12}',self.device_id):denied('auto_device_invalid')
        hexid(self.host_id);bounded_id(self.trust_ref)
        if not isinstance(self.interface,str) or not 1<=len(self.interface)<=128 or any(ord(c)<32 for c in self.interface):denied('auto_interface_invalid')
        for n in (self.profile_revision,self.binding_epoch,self.binding_revision):
            if type(n) is not int or not 1<=n<=0xffffffff:denied('auto_revision_invalid')
        if type(self.expires_unix_ms) is not int or not 0<self.expires_unix_ms<2**63:denied('auto_expiry_invalid')
        try:
            p=urlsplit(self.origin)
            if p.scheme!='https' or not p.hostname or p.username is not None or p.password is not None or p.path or p.query or p.fragment or p.port is not None and not 1<=p.port<=65535 or len(self.origin)>256 or any(c.isspace() for c in self.origin):raise ValueError()
        except (ValueError,TypeError):denied('auto_tls_origin_required')

    def key(self):
        from dataclasses import asdict
        return hashlib.sha256(json.dumps(asdict(self),sort_keys=True).encode()).hexdigest()


def stage1_endpoint(snapshot):
    """Consume the existing network line's EndpointConfig shape, without copy.

    Stage 1 explicitly has no binding epoch/proof/expiry; cannot auto-arm.
    This is a descriptive adapter, not another profile persistence manager.
    """
    required=('device_id','base_url','status_url','interface','revision','mode','trusted','binding_state')
    if not all(hasattr(snapshot,k) for k in required):denied('network_snapshot_shape_invalid')
    if snapshot.trusted is not False or snapshot.binding_state!='legacy_unpaired':denied('network_stage1_contract_changed')
    return dict(device_id=snapshot.device_id,base_url=snapshot.base_url,status_url=snapshot.status_url,
        profile_revision=snapshot.revision,interface=snapshot.interface,
        binding_state='legacy_unpaired',auto_ready=False,reason='network_trust_not_implemented')


@dataclass(frozen=True)
class Wake:
    device_id:str
    host_id:str
    wake_id:str
    boot_id:str
    sequence:int
    endpoint_key:str
    issued_unix_ms:int
    expires_unix_ms:int

    def validate(self,snapshot,now):
        if self.device_id!=snapshot.device_id or self.host_id!=snapshot.host_id or self.endpoint_key!=snapshot.key():denied('auto_wake_binding_changed')
        hexid(self.wake_id);hexid(self.boot_id)
        if type(self.sequence) is not int or not 1<=self.sequence<=0x7fffffff:denied('auto_wake_sequence_invalid')
        if any(type(v) is not int for v in (now,self.issued_unix_ms,self.expires_unix_ms)):denied('auto_wake_time_invalid')
        if not self.issued_unix_ms<=now<self.expires_unix_ms<=self.issued_unix_ms+3000 or now>=snapshot.expires_unix_ms:denied('auto_wake_expired')


@dataclass(frozen=True)
class Lease:
    wake_id:str
    request_id:str
    boot_id:str
    owner_epoch:int
    endpoint_key:str
    session_id:str
    capture_id:str
    deadline:float
    media_deadline:float
    turn:int=1

    def validate(self,wake,request_id,epoch,snapshot,clock):
        if (self.wake_id!=wake.wake_id or self.request_id!=request_id or self.boot_id!=wake.boot_id
                or type(self.owner_epoch) is not int or self.owner_epoch!=epoch or self.endpoint_key!=snapshot.key()):denied('auto_lease_binding_changed')
        hexid(self.session_id);hexid(self.capture_id)
        if type(self.turn) is not int or self.turn!=1:denied('auto_lease_turn_invalid')
        for value,limit in ((self.deadline,180),(self.media_deadline,240)):
            if type(value) not in (int,float) or not math.isfinite(value) or not clock()<value<=clock()+limit:denied('auto_lease_expiry_invalid')


class UnavailableAutoTransport:
    """Default production seam: no fallback to console, HTTP arm or discovery."""
    mode='unavailable'
    def verify(self,*args):denied('auto_trusted_transport_not_implemented')
    def open(self,*args):denied('auto_trusted_transport_not_implemented')
