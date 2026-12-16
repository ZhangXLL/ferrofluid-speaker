"""Long-term binding current over bounded HTTPS; separate from fixture proofs."""
from dataclasses import dataclass
import secrets
import time

from .core import Rejected, canonical, strict_json
from .network_tls import MAX_CURRENT_BYTES, MAX_CURRENT_TTL_MS, _current_message

CURRENT_BACKDATE_MS = 1000


@dataclass(frozen=True)
class HTTPSCurrentProof:
    host_id: str
    device_id: str
    binding_epoch: int
    transcript_sha256: str
    nonce: str
    verified_ms: int
    expires_ms: int
    server_spki: str
    client_spki: str
    mode: str = 'https_current_candidate'
    production_ready: bool = False

    @property
    def epoch(self):
        return self.binding_epoch


class HTTPSCurrentClient:
    """Default receipt window: host now - 1000ms through now + 2000ms.

    The unchanged device checks the full 3000ms interval. Backdating covers
    bounded local setup transport delay and reduces remaining proof lifetime.
    """
    production_ready = False

    def __init__(self, transport, transcript, host_store, clock_ms):
        if (transport.device_id,transport.host_id,transport.pin,transport.host_pin,
                transport.verify_name)!=(transcript.device_id,transcript.host_id,
                transcript.device_key,transcript.host_key,transcript.tls_name):
            raise Rejected('NET_TLS_TRANSCRIPT_KEY_MISMATCH')
        self.transport, self.transcript = transport, transcript
        self.host_store, self.clock_ms = host_store, clock_ms
        self.requests = 0
        self.diagnostic = {}

    def current(self, ttl_ms=MAX_CURRENT_TTL_MS):
        if type(ttl_ms) is not int or not 0 < ttl_ms <= MAX_CURRENT_TTL_MS:
            raise Rejected('NET_TLS_CURRENT_TTL_INVALID')
        t = self.transcript
        if not self.host_store.current(t):
            raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
        backdate = min(CURRENT_BACKDATE_MS, ttl_ms // 3)
        request = {}
        self.diagnostic = dict(stage='connect',automatic_retries=0)
        started = time.monotonic()
        def body():
            now = self.clock_ms()
            request.update(schema=1,kind='binding_current_request',host_id=t.host_id,
                device_id=t.device_id,binding_epoch=t.binding_epoch,transcript_sha256=t.digest(),
                nonce=secrets.token_hex(16),issued_ms=now-backdate,expires_ms=now+ttl_ms-backdate)
            self.diagnostic.update(stage='request',issued_ms=request['issued_ms'],expires_ms=request['expires_ms'])
            return canonical(request).encode()
        self.requests += 1
        try:
            response = self.transport.request('POST','/api/network/current',body_factory=body)
            self.diagnostic.update(stage='reply_validation',http_status=response.status,
                response_bytes=len(response.body),received_ms=self.clock_ms())
            return self._proof(response,request)
        except Rejected as error:
            self.diagnostic['error'] = str(error)
            raise
        finally:
            self.diagnostic['elapsed_ms'] = round((time.monotonic()-started)*1000)

    def _proof(self,response,request):
        t = self.transcript
        if response.status != 200:
            try:
                rejected=strict_json(response.body,1024)
            except (ValueError,UnicodeError):
                rejected={}
            code=rejected.get('error') if set(rejected)=={'error'} else None
            allowed={'NET_TLS_BINDING_NOT_CURRENT','NET_SECURITY2_REQUEST_INVALID',
                'NET_PAIRING_STORE_UNKNOWN','NET_TLS_CURRENT_NOT_YET_VALID',
                'NET_TLS_CURRENT_EXPIRED','NET_TLS_CURRENT_NONCE_REJECTED'}
            self.diagnostic['device_error']=code if type(code) is str and code in allowed else 'UNRECOGNIZED'
            raise Rejected('NET_HTTPS_CURRENT_REJECTED')
        if len(response.body) > MAX_CURRENT_BYTES:
            raise Rejected('NET_TLS_CURRENT_MESSAGE_INVALID')
        received = _current_message(response.body,'binding_current_response',t,self.clock_ms())
        expected = dict(request,kind='binding_current_response',
                        server_spki=t.device_key,client_spki=t.host_key)
        if received != expected or response.peer_spki != t.device_key:
            raise Rejected('NET_TLS_CURRENT_RESPONSE_MISMATCH')
        if not self.host_store.current(t):
            raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
        self.transport._live()
        verified_ms=self.clock_ms()
        if verified_ms>=received['expires_ms']:
            raise Rejected('NET_TLS_CURRENT_MESSAGE_INVALID')
        self.diagnostic['stage'] = 'complete'
        return HTTPSCurrentProof(t.host_id,t.device_id,t.binding_epoch,t.digest(),
            received['nonce'],verified_ms,received['expires_ms'],t.device_key,t.host_key)

    def cancel(self):
        self.transport.cancel()
