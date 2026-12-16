"""Real mutual TLS in MemoryBIO only; never opens a socket or admits I5.

OpenSSL needs a key path: an encrypted PKCS8 file and public certificate exist
only while load_cert_chain runs, inside a private temporary directory.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import ssl
import tempfile
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from .core import Rejected, canonical, strict_json
from .network_identity import _private_key, spki_fingerprint

MAX_CURRENT_TTL_MS=3000
MAX_CURRENT_BYTES=2048
MAX_PUMP_STEPS=64
MAX_CURRENT_REQUESTS=8


@dataclass(frozen=True)
class TLSCurrentProof:
    host_id: str
    device_id: str
    binding_epoch: int
    transcript_sha256: str
    nonce: str
    verified_ms: int
    expires_ms: int
    server_spki: str
    client_spki: str
    mode: str='owned_offline_tls'
    production_ready: bool=False

    @property
    def epoch(self):return self.binding_epoch


class MemoryTLSSession:
    mode='owned_offline_tls'
    production_ready=False

    def __init__(self,host,device,ca_pem,*,verify_name,pinned_device_key,
            pinned_host_key,host_store,device_store,transcript,clock_ms,
            temp_root=None,deadline_ms=None):
        self.host,self.device,self.ca_pem=host,device,ca_pem
        self.verify_name=verify_name
        self.pinned_device_key,self.pinned_host_key=pinned_device_key,pinned_host_key
        self.host_store,self.device_store=host_store,device_store
        self.transcript,self.clock_ms=transcript,clock_ms
        self.temp_root=Path(temp_root) if temp_root is not None else None
        self.deadline_ms=deadline_ms if deadline_ms is not None else clock_ms()+10000
        self.monotonic_deadline=time.monotonic()+10
        self.cancelled=threading.Event()
        self.ready=False
        self.requests=0
        self.seen_nonces=set()
        self.last_request=None
        self.last_response=None
        self.client=self.server=None

    def handshake(self):
        self._live()
        if self.ready:return self
        client_context=_context(self.host,self.ca_pem,server=False,temp_root=self.temp_root)
        server_context=_context(self.device,self.ca_pem,server=True,temp_root=self.temp_root)
        self.client_in,self.client_out=ssl.MemoryBIO(),ssl.MemoryBIO()
        self.server_in,self.server_out=ssl.MemoryBIO(),ssl.MemoryBIO()
        self.client=client_context.wrap_bio(self.client_in,self.client_out,
            server_hostname=self.verify_name)
        self.server=server_context.wrap_bio(self.server_in,self.server_out,server_side=True)
        completed=set()
        try:
            for _ in range(MAX_PUMP_STEPS):
                self._live()
                for name,peer in (('client',self.client),('server',self.server)):
                    if name not in completed:
                        try:peer.do_handshake();completed.add(name)
                        except (ssl.SSLWantReadError,ssl.SSLWantWriteError):pass
                self._transfer()
                if len(completed)==2:break
            else:raise Rejected('NET_TLS_HANDSHAKE_BUDGET')
            self.server_spki=_peer(self.client,'device',self.transcript.device_id,self.pinned_device_key)
            self.client_spki=_peer(self.server,'host',self.transcript.host_id,self.pinned_host_key)
        except ssl.SSLError:raise Rejected('NET_TLS_CERTIFICATE_REJECTED') from None
        if (self.pinned_device_key,self.pinned_host_key)!=(self.transcript.device_key,self.transcript.host_key):
            raise Rejected('NET_TLS_TRANSCRIPT_KEY_MISMATCH')
        self.ready=True
        return self

    def current(self,ttl_ms=MAX_CURRENT_TTL_MS):
        if type(ttl_ms) is not int or not 0<ttl_ms<=MAX_CURRENT_TTL_MS:
            raise Rejected('NET_TLS_CURRENT_TTL_INVALID')
        if self.requests>=MAX_CURRENT_REQUESTS:raise Rejected('NET_TLS_CURRENT_BUDGET')
        self.handshake()
        t=self.transcript
        now=self.clock_ms()
        request=dict(schema=1,kind='binding_current_request',host_id=t.host_id,
            device_id=t.device_id,binding_epoch=t.binding_epoch,transcript_sha256=t.digest(),
            nonce=secrets.token_hex(16),issued_ms=now,expires_ms=now+ttl_ms)
        self.last_request=request.copy()
        self._write(self.client,request)
        incoming=self._read(self.server)
        response=self._serve_current(incoming)
        self._write(self.server,response)
        received=self._read(self.client)
        proof=self._accept_current(received,request)
        self.last_response=received
        return proof

    def cancel(self):self.cancelled.set()

    def _serve_current(self,raw):
        request=_current_message(raw,'binding_current_request',self.transcript,self.clock_ms())
        if request['nonce'] in self.seen_nonces:raise Rejected('NET_TLS_CURRENT_REPLAY')
        if not self.host_store.current(self.transcript) or not self.device_store.current(self.transcript):
            raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
        if self.requests>=MAX_CURRENT_REQUESTS:raise Rejected('NET_TLS_CURRENT_BUDGET')
        self.requests+=1
        self.seen_nonces.add(request['nonce'])
        return dict(request,kind='binding_current_response',
            server_spki=self.server_spki,client_spki=self.client_spki)

    def _accept_current(self,raw,request):
        response=_current_message(raw,'binding_current_response',self.transcript,self.clock_ms())
        expected=dict(request,kind='binding_current_response',
            server_spki=self.server_spki,client_spki=self.client_spki)
        if response!=expected:raise Rejected('NET_TLS_CURRENT_RESPONSE_MISMATCH')
        if not self.host_store.current(self.transcript) or not self.device_store.current(self.transcript):
            raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
        self._live()
        return TLSCurrentProof(response['host_id'],response['device_id'],response['binding_epoch'],
            response['transcript_sha256'],response['nonce'],self.clock_ms(),response['expires_ms'],
            response['server_spki'],response['client_spki'])

    def _live(self):
        if self.cancelled.is_set():raise Rejected('NET_TLS_CANCELLED')
        if self.clock_ms()>=self.deadline_ms or time.monotonic()>=self.monotonic_deadline:
            raise Rejected('NET_TLS_DEADLINE')

    def _transfer(self):
        for source,target in ((self.client_out,self.server_in),(self.server_out,self.client_in)):
            while source.pending:target.write(source.read())

    def _write(self,peer,value):
        self._live()
        raw=canonical(value).encode()+b'\n'
        if len(raw)>MAX_CURRENT_BYTES:raise Rejected('NET_TLS_CURRENT_SIZE')
        try:
            if peer.write(raw)!=len(raw):raise Rejected('NET_TLS_CURRENT_PARTIAL_WRITE')
            self._transfer()
        except ssl.SSLError:raise Rejected('NET_TLS_CHANNEL_CLOSED') from None

    def _read(self,peer):
        result=bytearray()
        for _ in range(MAX_PUMP_STEPS):
            self._live()
            try:result.extend(peer.read(MAX_CURRENT_BYTES+1-len(result)))
            except ssl.SSLWantReadError:self._transfer();continue
            except ssl.SSLError:raise Rejected('NET_TLS_CHANNEL_CLOSED') from None
            if not result or len(result)>MAX_CURRENT_BYTES:raise Rejected('NET_TLS_CURRENT_SIZE')
            if result.endswith(b'\n'):return bytes(result[:-1])
        raise Rejected('NET_TLS_CURRENT_IO_BUDGET')


def _context(bundle,ca_pem,*,server,temp_root):
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version=ssl.TLSVersion.TLSv1_2
    context.verify_mode=ssl.CERT_REQUIRED
    context.load_verify_locations(cadata=ca_pem.decode('ascii'))
    if not server:context.check_hostname=True
    password=secrets.token_urlsafe(32).encode('ascii')
    encrypted=_private_key(bundle).private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,serialization.BestAvailableEncryption(password))
    with tempfile.TemporaryDirectory(prefix='ferro-tls-',dir=temp_root) as directory:
        os.chmod(directory,0o700)
        certificate=Path(directory)/'certificate.pem'
        key=Path(directory)/'encrypted-key.pem'
        for path,data in ((certificate,bundle.certificate_pem),(key,encrypted)):
            fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            with os.fdopen(fd,'wb') as target:target.write(data)
        context.load_cert_chain(str(certificate),str(key),password=password)
    return context


def _peer(peer,role,identity,pin):
    certificate=x509.load_der_x509_certificate(peer.getpeercert(binary_form=True))
    fingerprint=spki_fingerprint(certificate)
    try:san=certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:raise Rejected('NET_TLS_PEER_IDENTITY_REJECTED') from None
    if fingerprint!=pin:raise Rejected('NET_TLS_PIN_REJECTED')
    if 'urn:ferrofluid:'+role+':'+identity not in san.get_values_for_type(x509.UniformResourceIdentifier):
        raise Rejected('NET_TLS_PEER_IDENTITY_REJECTED')
    return fingerprint


def _current_message(raw,kind,transcript,now):
    try:
        value=strict_json(raw,MAX_CURRENT_BYTES)
        fields={'schema','kind','host_id','device_id','binding_epoch','transcript_sha256',
            'nonce','issued_ms','expires_ms'}
        if kind=='binding_current_response':fields|={'server_spki','client_spki'}
        if set(value)!=fields or type(value['schema']) is not int or value['schema']!=1 or value['kind']!=kind:
            raise ValueError()
        if (value['host_id'],value['device_id'],value['binding_epoch'],value['transcript_sha256'])!=(
                transcript.host_id,transcript.device_id,transcript.binding_epoch,transcript.digest()):
            raise ValueError()
        if type(value['binding_epoch']) is not int:raise ValueError()
        nonce=value['nonce']
        if not isinstance(nonce,str) or len(nonce)!=32 or any(c not in '0123456789abcdef' for c in nonce):
            raise ValueError()
        if type(value['issued_ms']) is not int or type(value['expires_ms']) is not int:
            raise ValueError()
        if not value['issued_ms']<=now<value['expires_ms'] or not 0<value['expires_ms']-value['issued_ms']<=MAX_CURRENT_TTL_MS:
            raise ValueError()
        return value
    except (ValueError,TypeError,KeyError,UnicodeError):
        raise Rejected('NET_TLS_CURRENT_MESSAGE_INVALID') from None
