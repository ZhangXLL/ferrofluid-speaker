"""Selected-interface mutual HTTPS transport; no production admission or retries."""
from dataclasses import asdict, dataclass
import errno
import hashlib
import ipaddress
import math
import re
import select
import socket
import ssl
import threading
import time

from cryptography import x509

from .core import Rejected, canonical
from .network_endpoint_candidate import EndpointProfile, parse_endpoint_profile
from .network_identity import spki_fingerprint
from .network_tls import _context, _peer

MAX_HEADER_BYTES = 8192
MAX_BODY_BYTES = 65536
MAX_REQUEST_BYTES = 16384
POLL_SECONDS = .05


@dataclass(frozen=True)
class HTTPSResponse:
    status: int
    headers: tuple
    body: bytes
    peer_spki: str
    mode: str
    production_ready: bool = False


class HTTPSConnectionCache:
    """One short-idle connection, owned by one authenticated checker."""
    idle_seconds = .75

    def __init__(self):
        self.lock = threading.Lock()
        self.entry = self.timer = None

    def take(self, key):
        with self.lock:
            entry, self.entry = self.entry, None
            if self.timer:self.timer.cancel()
            self.timer = None
        if entry is None:return None
        connection, saved_key, expires_ms, certificates = entry
        # A readable idle TLS socket may contain EOF or unsolicited data.
        if (key != saved_key or int(time.time()*1000) >= expires_ms
                or connection.pending() or select.select([connection], [], [], 0)[0]):
            connection.close()
            return None
        return connection, certificates

    def put(self, connection, key, certificates, expires_ms):
        self.close()
        with self.lock:
            self.entry = (connection, key, expires_ms, certificates)
            self.timer = threading.Timer(self.idle_seconds, self._expire, (self.entry,))
            self.timer.daemon = True
            self.timer.start()

    def _expire(self, entry):
        with self.lock:
            if self.entry is not entry:return
            self.entry = self.timer = None
        entry[0].close()

    def close(self):
        with self.lock:
            entry, self.entry = self.entry, None
            if self.timer:self.timer.cancel()
            self.timer = None
        if entry:entry[0].close()


class BoundHTTPSClient:
    """Single-owner transport; the caller still owns binding/route admission."""
    production_ready = False

    def __init__(self, profile, host, ca_pem, *, verify_name, device_id,
                 pinned_device_key, host_id, pinned_host_key, deadline,
                 max_requests=8, max_response_bytes=262144, max_body_bytes=MAX_BODY_BYTES,
                 temp_root=None, connections=None):
        profile = parse_endpoint_profile(canonical(asdict(profile)).encode())
        self._configure(profile, host, ca_pem, verify_name, device_id,
                        pinned_device_key, host_id, pinned_host_key,
                        deadline, max_requests, max_response_bytes, max_body_bytes,
                        temp_root, 'selected_interface_https_candidate')
        self.connections = connections

    @classmethod
    def owned_loopback(cls, port, host, ca_pem, **options):
        """Only connects to this machine; never resolves a device or admits I5."""
        if type(port) is not int or not 1 <= port <= 65535:
            raise Rejected('NET_HTTPS_TEST_PORT_INVALID')
        obj = cls.__new__(cls)
        profile = EndpointProfile('owned-loopback', '127.0.0.1', '127.0.0.0/8',
                                  '127.0.0.1', port, 1, 1)
        obj._configure(profile, host, ca_pem, options.pop('verify_name'),
                       options.pop('device_id'), options.pop('pinned_device_key'),
                       options.pop('host_id', host.identity_id),
                       options.pop('pinned_host_key', host.spki_sha256),
                       options.pop('deadline'), options.pop('max_requests', 8),
                       options.pop('max_response_bytes', 262144),
                        options.pop('max_body_bytes', MAX_BODY_BYTES),
                       options.pop('temp_root', None), 'owned_loopback_https')
        obj.connections = options.pop('connections', None)
        if options:
            raise TypeError('unexpected loopback options')
        return obj

    def request(self, method, path, body=b'', *, body_factory=None):
        raw = self._request_bytes(method, path, body)
        self._live()
        if self.requests >= self.max_requests:
            raise Rejected('NET_HTTPS_REQUEST_BUDGET')
        self.requests += 1
        self.diagnostic = dict(stage='socket_create', source_bound=False,
            tcp_connected=False, tls_established=False, peer_verified=False,
            request_bytes=len(raw), sent_bytes=0, peer_eof=False)
        connection = None
        try:
            connecting = time.monotonic()
            cached = self.connections.take(self.connection_key) if self.connections else None
            if cached:
                connection, certificates = cached
                self.certificate_deadline_ms=min(self.certificate_deadline_ms,certificates['device_expires_ms'])
                self.diagnostic.update(source_bound=True, tcp_connected=True, tls_established=True,
                    peer_verified=True, connection_reused=True, certificates=dict(certificates))
            else:
                connection = self._connect()
                self.diagnostic['connection_reused'] = False
            self.diagnostic['connect_elapsed_ms'] = round((time.monotonic()-connecting)*1000)
            if body_factory is not None:
                self.diagnostic['stage'] = 'request_prepare'
                raw = self._request_bytes(method,path,body_factory())
                self.diagnostic['request_bytes'] = len(raw)
            self._send(connection, raw)
            reader = _ResponseReader(self, connection, self.max_body_bytes)
            response = reader.read_response()
            self._live()
            self.diagnostic['stage'] = 'response_complete'
            if self.connections and reader.reusable:
                self.connections.put(connection, self.connection_key,
                    dict(self.diagnostic['certificates']), self.certificate_deadline_ms)
                connection = None
            return response
        except ssl.SSLCertVerificationError as error:
            self._record_failure(error)
            raise Rejected('NET_HTTPS_CERTIFICATE_REJECTED') from None
        except (ssl.SSLError, OSError) as error:
            self._record_failure(error)
            self._live()
            # A peer may have processed a sent request even if no reply arrived.
            raise Rejected('NET_HTTPS_RESULT_UNKNOWN') from None
        except Rejected as error:
            self._record_failure(error)
            raise
        finally:
            if connection is not None:
                connection.close()

    def cancel(self):
        self.cancelled.set()

    def _record_failure(self, error):
        # Exception messages can contain local paths or peer-controlled text.
        failure = dict(type=type(error).__name__)
        for field in ('errno', 'winerror', 'verify_code'):
            value = getattr(error, field, None)
            if type(value) is int:
                failure[field] = value
        for field in ('library', 'reason'):
            value = getattr(error, field, None)
            if isinstance(value, str) and re.fullmatch('[A-Z0-9_]{1,96}', value):
                failure[field] = value
        if isinstance(error, Rejected):
            failure['code'] = str(error)
        self.diagnostic['failure'] = failure

    def _configure(self, profile, host, ca_pem, verify_name, device_id, pin, host_id, host_pin,
                   deadline, max_requests, max_response_bytes, max_body_bytes, temp_root, mode):
        if (not isinstance(verify_name, str) or len(verify_name) > 253 or
                not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', verify_name) or
                '.' not in verify_name or
                not isinstance(device_id, str) or not re.fullmatch('[0-9a-f]{12}', device_id) or
                not isinstance(pin, str) or not re.fullmatch('[0-9a-f]{64}', pin) or
                type(deadline) not in (int, float) or not math.isfinite(deadline) or
                not time.monotonic() < deadline <= time.monotonic() + 120 or
                type(max_requests) is not int or not 1 <= max_requests <= 8 or
                type(max_response_bytes) is not int or not 1 <= max_response_bytes <= 262144 or
                type(max_body_bytes) is not int or not 1 <= max_body_bytes <= 256000):
            raise Rejected('NET_HTTPS_OPTIONS_INVALID')
        try:
            ipaddress.ip_address(verify_name)
        except ValueError:
            pass
        else:
            raise Rejected('NET_HTTPS_DNS_VERIFY_NAME_REQUIRED')
        certificate = x509.load_pem_x509_certificate(host.certificate_pem)
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if (host.role != 'host' or host.identity_id != host_id or
                host.spki_sha256 != host_pin or host_pin != spki_fingerprint(certificate) or
                'urn:ferrofluid:host:' + host.identity_id not in
                san.get_values_for_type(x509.UniformResourceIdentifier)):
            raise Rejected('NET_HTTPS_CLIENT_IDENTITY_REJECTED')
        self.profile, self.verify_name, self.device_id = profile, verify_name, device_id
        self.host_id, self.host_pin = host_id, host_pin
        self.pin, self.deadline, self.mode = pin, deadline, mode
        self.max_requests, self.max_response_bytes = max_requests, max_response_bytes
        self.max_body_bytes = max_body_bytes
        self.requests, self.response_bytes = 0, 0
        self.diagnostic = dict(stage='not_started')
        self.cancelled = threading.Event()
        self.context = _context(host, ca_pem, server=False, temp_root=temp_root)
        self.connections = None
        self.connection_key = (profile, verify_name, device_id, pin, host_id, host_pin,
            hashlib.sha256(host.certificate_pem + ca_pem).digest())
        authority = x509.load_pem_x509_certificate(ca_pem)
        self.certificate_deadline_ms = min(int(cert.not_valid_after_utc.timestamp()*1000)
            for cert in (certificate, authority))
        self.context.hostname_checks_common_name = False
        self.host_certificate_expires_ms=int(certificate.not_valid_after_utc.timestamp()*1000)

    def _request_bytes(self, method, path, body):
        if (method not in ('GET', 'POST') or not isinstance(path, str) or
                not re.fullmatch(r'/[A-Za-z0-9_./?=&%-]{0,511}', path) or
                path.startswith('//') or not isinstance(body, bytes) or
                len(body) > MAX_REQUEST_BYTES or (method == 'GET' and body)):
            raise Rejected('NET_HTTPS_REQUEST_INVALID')
        authority = self.verify_name
        if self.profile.port != 443:
            authority += ':' + str(self.profile.port)
        connection = 'keep-alive' if self.connections else 'close'
        headers = (f'{method} {path} HTTP/1.1\r\nHost: {authority}\r\n'
                   f'Connection: {connection}\r\nAccept: application/json\r\n'
                   'Content-Type: application/json\r\n'
                   f'Content-Length: {len(body)}\r\n\r\n')
        return headers.encode('ascii') + body

    def _connect(self):
        raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            raw.setblocking(False)
            self.diagnostic['stage'] = 'source_bind'
            raw.bind((self.profile.interface_ip, 0))
            self.diagnostic.update(source_bound=True, stage='tcp_connect')
            result = raw.connect_ex((self.profile.dial_ip, self.profile.port))
            pending = (0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY,
                       getattr(errno, 'WSAEWOULDBLOCK', 10035))
            if result not in pending:
                raise OSError(result, 'connect rejected')
            self._wait(raw, write=True)
            error = raw.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if error:
                raise OSError(error, 'connect rejected')
            self.diagnostic.update(tcp_connected=True, stage='tls_handshake')
            secured = self.context.wrap_socket(raw, server_hostname=self.verify_name,
                                               do_handshake_on_connect=False)
            raw = secured
            while True:
                self._live()
                try:
                    secured.do_handshake()
                    break
                except ssl.SSLWantReadError:
                    self._wait(secured)
                except ssl.SSLWantWriteError:
                    self._wait(secured, write=True)
            self.diagnostic.update(tls_established=True, stage='peer_identity')
            _peer(secured, 'device', self.device_id, self.pin)
            certificate=x509.load_der_x509_certificate(secured.getpeercert(binary_form=True))
            device_expires=int(certificate.not_valid_after_utc.timestamp()*1000)
            self.certificate_deadline_ms=min(self.certificate_deadline_ms,device_expires)
            self.diagnostic['certificates']=dict(host_expires_ms=self.host_certificate_expires_ms,
                device_expires_ms=device_expires,renewal_due=
                min(device_expires,self.host_certificate_expires_ms)-int(time.time()*1000)<=2*86400000)
            self.diagnostic['peer_verified'] = True
            return secured
        except Exception:
            raw.close()
            raise

    def _send(self, connection, raw):
        self.diagnostic['stage'] = 'http_send'
        pending = memoryview(raw)
        while pending:
            self._live()
            try:
                count = connection.send(pending)
                if not count:
                    raise Rejected('NET_HTTPS_RESULT_UNKNOWN')
                self.diagnostic['sent_bytes'] += count
                pending = pending[count:]
            except ssl.SSLWantReadError:
                self._wait(connection)
            except ssl.SSLWantWriteError:
                self._wait(connection, write=True)

    def _receive(self, connection):
        self.diagnostic['stage'] = 'http_receive'
        while True:
            self._live()
            try:
                raw = connection.recv(4096)
                if not raw:
                    self.diagnostic['peer_eof'] = True
                self.response_bytes += len(raw)
                if self.response_bytes > self.max_response_bytes:
                    raise Rejected('NET_HTTPS_RESPONSE_BUDGET')
                return raw
            except ssl.SSLWantReadError:
                self._wait(connection)
            except ssl.SSLWantWriteError:
                self._wait(connection, write=True)

    def _wait(self, connection, write=False):
        while True:
            self._live()
            timeout = min(POLL_SECONDS, self.deadline - time.monotonic())
            readable, writable, exceptional = select.select(
                [] if write else [connection], [connection] if write else [],
                [connection], timeout)
            if exceptional:
                error = connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if error:
                    raise OSError(error, 'socket rejected')
                raise Rejected('NET_HTTPS_RESULT_UNKNOWN')
            if readable or writable:
                return

    def _live(self):
        if self.cancelled.is_set():
            raise Rejected('NET_HTTPS_CANCELLED')
        if time.monotonic() >= self.deadline:
            raise Rejected('NET_HTTPS_DEADLINE')


class _ResponseReader:
    def __init__(self, client, connection, max_body_bytes=MAX_BODY_BYTES):
        self.client, self.connection = client, connection
        self.max_body_bytes = max_body_bytes
        self.buffer = bytearray()
        self.reusable = False

    def read_response(self):
        header = self._through(b'\r\n\r\n', MAX_HEADER_BYTES)
        status, fields = self._headers(header[:-4])
        headers = dict(fields)
        if 'transfer-encoding' in headers and 'content-length' in headers:
            raise Rejected('NET_HTTPS_FRAMING_INVALID')
        if status in (204, 304):
            if 'transfer-encoding' in headers or (status == 204 and headers.get('content-length', '0') != '0'):
                raise Rejected('NET_HTTPS_FRAMING_INVALID')
            body = b''
        elif 'transfer-encoding' in headers:
            if headers['transfer-encoding'].lower() != 'chunked':
                raise Rejected('NET_HTTPS_FRAMING_INVALID')
            body = self._chunks()
        elif 'content-length' in headers:
            value = headers['content-length']
            if not re.fullmatch('[0-9]{1,10}', value):
                raise Rejected('NET_HTTPS_FRAMING_INVALID')
            length = int(value)
            if length > self.max_body_bytes:
                raise Rejected('NET_HTTPS_BODY_LIMIT')
            body = self._exact(length)
        else:
            body = self._until_close()
        self.reusable = (header.startswith(b'HTTP/1.1 ') and not self.buffer
            and headers.get('connection', '').lower() != 'close'
            and ('content-length' in headers or 'transfer-encoding' in headers or status in (204,304)))
        return HTTPSResponse(status, fields, body, self.client.pin, self.client.mode)

    def _headers(self, raw):
        lines = raw.split(b'\r\n')
        match = re.fullmatch(rb'HTTP/1[.][01] ([2-5][0-9]{2}) [\x20-\x7e]*', lines[0])
        if not match:
            raise Rejected('NET_HTTPS_STATUS_INVALID')
        fields, seen = [], set()
        for line in lines[1:]:
            name, separator, value = line.partition(b':')
            if not separator or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
                raise Rejected('NET_HTTPS_HEADER_INVALID')
            name = name.decode('ascii').lower()
            if any(c < 32 and c != 9 or c == 127 for c in value):
                raise Rejected('NET_HTTPS_HEADER_INVALID')
            if name in seen and name in ('content-length', 'transfer-encoding'):
                raise Rejected('NET_HTTPS_FRAMING_INVALID')
            seen.add(name)
            fields.append((name, value.strip().decode('latin-1')))
        return int(match[1]), tuple(fields)

    def _through(self, marker, limit):
        while True:
            end = self.buffer.find(marker)
            if end >= 0:
                end += len(marker)
                if end > limit:
                    raise Rejected('NET_HTTPS_HEADER_LIMIT')
                result = bytes(self.buffer[:end])
                del self.buffer[:end]
                return result
            if len(self.buffer) >= limit:
                raise Rejected('NET_HTTPS_HEADER_LIMIT')
            self._more()

    def _exact(self, length):
        while len(self.buffer) < length:
            self._more()
        result = bytes(self.buffer[:length])
        del self.buffer[:length]
        return result

    def _chunks(self):
        body = bytearray()
        while True:
            line = self._through(b'\r\n', 128)[:-2]
            size, _, extension = line.partition(b';')
            if not re.fullmatch(rb'[0-9a-fA-F]{1,8}', size) or any(c < 32 or c > 126 for c in extension):
                raise Rejected('NET_HTTPS_FRAMING_INVALID')
            length = int(size, 16)
            if len(body) + length > self.max_body_bytes:
                raise Rejected('NET_HTTPS_BODY_LIMIT')
            if not length:
                trailer_bytes = 0
                while True:
                    trailer = self._through(b'\r\n', MAX_HEADER_BYTES)
                    trailer_bytes += len(trailer)
                    if trailer_bytes > MAX_HEADER_BYTES:
                        raise Rejected('NET_HTTPS_HEADER_LIMIT')
                    if trailer == b'\r\n':
                        return bytes(body)
                    # Trailers are metadata only; framing fields cannot be redefined.
                    _, fields = self._headers(b'HTTP/1.1 200 OK\r\n' + trailer[:-2])
                    if any(key in ('content-length', 'transfer-encoding') for key, _ in fields):
                        raise Rejected('NET_HTTPS_FRAMING_INVALID')
            body.extend(self._exact(length))
            if self._exact(2) != b'\r\n':
                raise Rejected('NET_HTTPS_FRAMING_INVALID')

    def _until_close(self):
        body = bytearray(self.buffer)
        self.buffer.clear()
        while True:
            if len(body) > self.max_body_bytes:
                raise Rejected('NET_HTTPS_BODY_LIMIT')
            raw = self.client._receive(self.connection)
            if not raw:
                return bytes(body)
            body.extend(raw)

    def _more(self):
        raw = self.client._receive(self.connection)
        if not raw:
            raise Rejected('NET_HTTPS_RESULT_UNKNOWN')
        self.buffer.extend(raw)
