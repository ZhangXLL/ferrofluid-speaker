"""Public pairing transcript boundary; no credentials, network or device access."""
from dataclasses import asdict, dataclass
import hashlib
import re
from .core import Rejected, canonical, strict_json

CONTRACT = 'ferrofluid.network-pairing.v1'
MAX_BYTES = 8192
WINDOW_MS = 120000
FAILURES_PER_WINDOW = 5
COOLDOWN_MS = 60000


@dataclass(frozen=True)
class Transcript:
    schema: int
    pairing_id: str
    device_id: str
    host_id: str
    broker_id: str
    binding_epoch: int
    device_key: str
    host_key: str
    broker_key: str
    device_nonce: str
    host_nonce: str
    tls_name: str
    issued_unix_ms: int
    expires_unix_ms: int
    permission: str

    def digest(self):
        return hashlib.sha256(canonical(asdict(self)).encode()).hexdigest()


@dataclass(frozen=True)
class CommitReceipt:
    role: str
    pairing_id: str
    transcript_sha256: str
    binding_epoch: int


def parse_transcript(raw):
    try:
        value = strict_json(raw, MAX_BYTES)
        if set(value) != set(Transcript.__dataclass_fields__):
            raise ValueError()
        for key, length in (('pairing_id',32),('device_id',12),('host_id',32),
                ('broker_id',32),('device_key',64),('host_key',64),('broker_key',64),
                ('device_nonce',32),('host_nonce',32)):
            if not isinstance(value[key],str) or not re.fullmatch('[0-9a-f]{'+str(length)+'}',value[key]):
                raise ValueError()
        if type(value['schema']) is not int or value['schema'] != 1:
            raise ValueError()
        if type(value['binding_epoch']) is not int or not 1 <= value['binding_epoch'] <= 0xffffffff:
            raise ValueError()
        if any(type(value[k]) is not int or not 0 < value[k] < 2**63 for k in ('issued_unix_ms','expires_unix_ms')):
            raise ValueError()
        if not 0 < value['expires_unix_ms']-value['issued_unix_ms'] <= WINDOW_MS:
            raise ValueError()
        name=value['tls_name']
        if not isinstance(name,str) or len(name)>253 or not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+',name):
            raise ValueError()
        if any(len(label)>63 for label in name.split('.')):
            raise ValueError()
        if value['permission'] != 'configure_connect':
            raise ValueError()
        return Transcript(**value)
    except (ValueError,TypeError,KeyError,UnicodeError):
        raise Rejected('NET_PAIRING_TRANSCRIPT_INVALID') from None
