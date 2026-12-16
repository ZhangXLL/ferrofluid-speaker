"""Fixed-origin original mTLS channel for the I5 codec; no service admission."""
import time

from .core import Rejected
from .network_identity import _load


class BoundAutoSessionExchange:
    def __init__(self, checker, snapshot, current):
        self.checker, self.snapshot, self.current = checker, snapshot, current
        self.profile = checker.transport.profile
        self.attempts = 0
        self.diagnostic = {}

    def __call__(self, method, path, payload, deadline, stop):
        routes = {'/api/auto-session':'POST','/api/auto-session/status':'GET',
            '/api/dialog/media':'POST','/api/dialog/media/status':'GET'}
        if path not in routes or method != routes[path] or not isinstance(payload,bytes) or len(payload)>16384:
            raise Rejected('NET_AUTO_CHANNEL_REQUEST_INVALID')
        if stop.is_set() or time.monotonic()>=deadline:raise Rejected('NET_AUTO_CHANNEL_CANCELLED')
        checker, t = self.checker, self.checker.transcript
        store, active = checker.project.open_bound_readonly()
        transport = None
        try:
            if active != t or not checker.interface_current() or not self.current(self.snapshot):
                raise Rejected('NET_AUTO_CHANNEL_BINDING_CHANGED')
            transport = checker.transport_factory(self.profile,_load(checker.project.root/'identity/host-identity.dpapi'),
                (checker.project.root/'identity/ca.pem').read_bytes(),verify_name=t.tls_name,
                device_id=t.device_id,pinned_device_key=t.device_key,host_id=t.host_id,
                pinned_host_key=t.host_key,deadline=min(deadline,time.monotonic()+3),max_requests=1,max_response_bytes=16384)
            transport.cancelled = stop
            self.attempts += 1
            # Wire metadata retains its existing GET contract. HTTPS carries
            # scoped JSON with POST, keeping GET-with-body prohibited.
            response = transport.request('POST',path,payload)
            if response.status != 200 or response.peer_spki != t.device_key:
                raise Rejected('NET_AUTO_CHANNEL_REPLY_REJECTED')
            if stop.is_set() or time.monotonic()>=deadline:raise Rejected('NET_AUTO_CHANNEL_LATE')
            if not store.current(t) or not checker.interface_current():raise Rejected('NET_AUTO_CHANNEL_BINDING_CHANGED')
            return response.body
        finally:
            if transport:self.diagnostic = dict(transport.diagnostic)
            store.close()
