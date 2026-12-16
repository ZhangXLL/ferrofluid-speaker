"""FFPAIR1 setup over the speaker's password-protected, temporary AP only."""
import http.client
import json
import re
import threading
import time

from .core import Rejected, strict_json
from .network_setup_serial import PREFIX, MAX_FRAME_BYTES

ADDRESS = '192.168.4.1'


class WirelessSetupChannel:
    def __init__(self, expected_device=None):
        self.expected_device = expected_device
        self.token = None
        self.closed = False
        self.owner = threading.Lock()

    def _http(self, method, path, body, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Rejected('NET_SETUP_DEADLINE')
        connection = http.client.HTTPConnection(ADDRESS, timeout=min(20, remaining))
        headers = {'Origin': 'http://' + ADDRESS, 'Content-Type': 'application/json'}
        if self.token:
            headers['X-Provision-Token'] = self.token
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            raw = response.read(MAX_FRAME_BYTES + 1)
            if response.status != 200 or len(raw) > MAX_FRAME_BYTES:
                raise Rejected('NET_SETUP_AP_SESSION_REQUIRED')
            return raw
        except (OSError, http.client.HTTPException):
            raise Rejected('NET_SETUP_AP_UNREACHABLE') from None
        finally:
            connection.close()

    def __call__(self, request, deadline, cancelled):
        if self.closed or cancelled():
            raise Rejected('NET_SETUP_CANCELLED')
        if not isinstance(request, bytes) or not request.startswith(PREFIX) or len(request) > MAX_FRAME_BYTES:
            raise Rejected('NET_SETUP_LOCAL_SIZE')
        if not self.owner.acquire(blocking=False):
            raise Rejected('NET_SETUP_OWNER_BUSY')
        try:
            if self.token is None:
                status = strict_json(self._http('GET', '/api/provision/status', None, deadline))
                if (not status.get('session_open') or not status.get('seconds_left')
                        or not re.fullmatch('[0-9a-f]{32}', status.get('token', ''))):
                    raise Rejected('NET_SETUP_AP_SESSION_REQUIRED')
                self.token = status['token']
                # Identify before sending credentials or creating a pairing transaction.
                identity = strict_json(self._http('POST', '/api/provision/setup', b'{"op":"user_status"}', deadline))
                if identity.get('ok') is not True or not re.fullmatch('[0-9a-f]{12}', identity.get('device_id', '')):
                    raise Rejected('INSTALL_DEVICE_SETUP_FIRMWARE_REQUIRED')
                if self.expected_device and identity['device_id'] != self.expected_device:
                    raise Rejected('INSTALL_DEVICE_CHANGED')
                self.expected_device = identity['device_id']
            if cancelled():
                raise Rejected('NET_SETUP_CANCELLED')
            raw = self._http('POST', '/api/provision/setup', request[len(PREFIX):], deadline)
            if cancelled() or time.monotonic() >= deadline:
                raise Rejected('NET_SETUP_LOCAL_LATE')
            return PREFIX + raw
        finally:
            self.owner.release()

    def stop(self):
        self.closed = True
        self.token = None
