"""Untrusted HTTP carrier for signed time only; it cannot create TLS proofs."""
import socket
import threading
import time

from .core import Rejected,canonical,strict_json
from .network_https import _ResponseReader


# Fixed runtime codes only: the carrier is unauthenticated and may send arbitrary text.
DEVICE_ERRORS=frozenset((
    'NET_RUNTIME_UNAVAILABLE','NET_LOCAL_REQUEST_INVALID','NET_NETWORK_OPERATION_FORBIDDEN',
    'NET_TLS_BINDING_NOT_CURRENT','NET_TIME_REQUEST_INVALID','NET_TIME_RECOVERY_NOT_AVAILABLE',
    'NET_TIME_CHALLENGE_USED','NET_TLS_IDENTITY_UNAVAILABLE','NET_TLS_BINDING_MISMATCH',
    'NET_TIME_BOOT_CHANGED','NET_TIME_HOST_REJECTED','NET_TIME_CHALLENGE_FAILED',
    'NET_TIME_CHALLENGE_REQUIRED','NET_TIME_CHALLENGE_EXPIRED','NET_TIME_SIGNATURE_REJECTED',
    'NET_LOCAL_TIME_FAILED','NET_TLS_CLOCK_REQUIRED','NET_TLS_LISTENER_FAILED',
    'NET_CERTIFICATE_REQUEST_INVALID','NET_CERTIFICATE_RENEWAL_NOT_AVAILABLE',
    'NET_CERTIFICATE_HOST_REJECTED','NET_CERTIFICATE_CHALLENGE_FAILED',
    'NET_CERTIFICATE_CHALLENGE_REQUIRED','NET_CERTIFICATE_INSTALL_UNKNOWN','NET_LOCAL_ALLOCATION_FAILED','NET_TLS_STOP_UNKNOWN',
))


class BootstrapClient:
    pin=''
    mode='untrusted_signed_time_bootstrap'

    def __init__(self,profile,*,deadline,cancelled=None):
        self.profile,self.deadline=profile,deadline
        self.cancelled=cancelled if cancelled is not None else threading.Event()
        self.requests=self.response_bytes=0
        self.max_response_bytes=16384
        self.diagnostic={}

    def request(self,value):
        self._live()
        if self.requests>=3:raise Rejected('NET_BOOTSTRAP_REQUEST_BUDGET')
        body=canonical(value).encode('ascii')
        if len(body)>4096:raise Rejected('NET_BOOTSTRAP_REQUEST_LIMIT')
        self.requests+=1
        started=time.monotonic();received_before=self.response_bytes
        raw=(f'POST /api/network/bootstrap HTTP/1.1\r\nHost: {self.profile.dial_ip}:{self.profile.port}\r\n'
            f'Connection: close\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n').encode()+body
        self.diagnostic=dict(operation=value['op'],request_bytes=len(raw),sent_bytes=0,
            response_bytes=0,peer_eof=False,tcp_connected=False,stage='source_bind')
        try:
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as connection:
                connection.bind((self.profile.interface_ip,0))
                connection.settimeout(min(2,max(.001,self.deadline-time.monotonic())))
                self.diagnostic['stage']='tcp_connect'
                connection.connect((self.profile.dial_ip,self.profile.port))
                self.diagnostic['tcp_connected']=True
                self._live();self.diagnostic['stage']='http_send'
                connection.settimeout(min(2,max(.001,self.deadline-time.monotonic())))
                connection.sendall(raw);self.diagnostic['sent_bytes']=len(raw)
                response=_ResponseReader(self,connection).read_response()
                self._live()
            if response.status!=200:raise Rejected('NET_BOOTSTRAP_HTTP_REJECTED')
            value=strict_json(response.body,4096)
            if type(value) is not dict or type(value.get('ok')) is not bool or value.get('production_accepted') is not False:
                raise Rejected('NET_BOOTSTRAP_REPLY_INVALID')
            if not value['ok']:
                code=value.get('error')
                self.diagnostic.update(stage='device_rejected_untrusted',
                    device_error=code if type(code) is str and code in DEVICE_ERRORS else 'UNRECOGNIZED',
                    device_error_authenticated=False)
                raise Rejected('NET_BOOTSTRAP_DEVICE_REJECTED')
            self.diagnostic['stage']='reply_complete_untrusted'
            return value
        except OSError as error:
            self.diagnostic['failure_type']=type(error).__name__
            self.diagnostic['errno']=error.errno
            raise Rejected('NET_BOOTSTRAP_RESULT_UNKNOWN') from None
        finally:
            self.diagnostic.update(elapsed_ms=round((time.monotonic()-started)*1000),
                response_bytes=self.response_bytes-received_before)

    def _receive(self,connection):
        self.diagnostic['stage']='http_receive'
        while True:
            self._live()
            connection.settimeout(min(.1,max(.001,self.deadline-time.monotonic())))
            try:raw=connection.recv(4096)
            except socket.timeout:continue
            self.response_bytes+=len(raw)
            if not raw:self.diagnostic['peer_eof']=True
            if self.response_bytes>self.max_response_bytes:raise Rejected('NET_BOOTSTRAP_RESPONSE_LIMIT')
            return raw

    def _live(self):
        if self.cancelled.is_set():raise Rejected('NET_BOOTSTRAP_CANCELLED')
        if time.monotonic()>=self.deadline:raise Rejected('NET_BOOTSTRAP_DEADLINE')
