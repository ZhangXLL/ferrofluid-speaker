"""Explicit bounded signed time recovery with the original bound identities."""
from datetime import datetime, timezone
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

from .core import Rejected
from .network_identity import _load, _private_key, spki_fingerprint
from .network_pairing_project import open_project
from .network_setup import NetworkSetup, _hex, _hex_bytes, _status
from .network_setup_worker import worker_channel_factory


class BoundTimeRecovery:
    def __init__(self,*,channel_factory=worker_channel_factory,clock=time.monotonic,
            clock_ms=lambda:int(time.time()*1000)):
        self.channel_factory,self.clock,self.clock_ms=channel_factory,clock,clock_ms
        self.project=self.transcript=self.setup=None
        self.used=False
        self.cancelled=threading.Event()
        self.diagnostic={}

    def load(self,fields):
        if self.project is not None:raise Rejected('NET_TIME_PROJECT_ALREADY_LOADED')
        project=open_project(fields['project_root'].strip(chr(13)+chr(10)))
        store,transcript=project.open_bound_readonly()
        try:host=store.public_status()
        finally:store.close()
        self.project,self.transcript=project,transcript
        return dict(status='time_recovery_project_loaded_read_only',project_root=str(project.root),
            host=host,device_id=transcript.device_id,transcript_sha256=transcript.digest(),
            local_calls=0,credentials_loaded=False,production_accepted=False)

    def restore(self,fields):
        if self.project is None or self.used:raise Rejected('NET_TIME_RECOVERY_NOT_AVAILABLE')
        factory=self.channel_factory(fields['port'])
        self.used=True
        self.diagnostic=dict(local_calls=0,max_local_calls=3,deadline_seconds=10,automatic_retries=0,
            begin_sent=False,transaction_created=False,security2_exchanges=0,
            time_restore_sent=False,stage='local_binding_check')
        deadline=self.clock()+10
        store,transcript=self.project.open_bound_readonly()
        try:
            if transcript!=self.transcript:raise Rejected('NET_TIME_BINDING_CHANGED')
            self.diagnostic['stage']='local_credentials'
            host=_load(self.project.root/'identity/host-identity.dpapi')
            ca=(self.project.root/'identity/ca.pem').read_bytes()
            if (host.role,host.identity_id,host.spki_sha256,host.ca_pem)!=(
                    'host',transcript.host_id,transcript.host_key,ca):
                raise Rejected('NET_TIME_HOST_REJECTED')
            _certificate(host.certificate_pem,ca,transcript,False,self.clock_ms())
            channel=factory()
            self.setup=NetworkSetup(channel,None,None,clock=self.clock,clock_ms=self.clock_ms,max_local_calls=3)
            self.setup.cancelled=self.cancelled;self.setup.deadline=deadline
            self.diagnostic['stage']='device_challenge'
            cert=x509.load_pem_x509_certificate(host.certificate_pem)
            reply=self.setup._request(dict(op='time_challenge',
                host_certificate=cert.public_bytes(serialization.Encoding.DER).hex()))
            nonce=_challenge(reply,ca,transcript,self.clock_ms())
            self.diagnostic['stage']='sign_current_time'
            if not store.current(transcript):raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
            now=self.clock_ms()
            signature=_private_key(host).sign(
                time_message(transcript,nonce,now),ec.ECDSA(hashes.SHA256()))
            self.setup._live()
            self.diagnostic.update(stage='time_restore',time_restore_sent=True)
            self.setup._request(dict(op='time_restore',nonce=nonce,unix_ms=now,signature=signature.hex()))
            self.diagnostic['stage']='status_after_restore'
            status=self.setup._request(dict(op='status'))
            _status(status,transcript.device_id)
            if (status['tls_name']!=transcript.tls_name or status['binding_state']!=4 or
                    status['binding_epoch']!=transcript.binding_epoch or
                    status.get('clock_valid') is not True or
                    status.get('clock_source')!='bound_host_signed_time' or
                    status['https_started'] is not True):
                raise Rejected('NET_TIME_RESTORE_RESULT_UNKNOWN')
            current,active=self.project.open_bound_readonly()
            try:
                if active!=transcript:raise Rejected('NET_TIME_BINDING_CHANGED')
            finally:current.close()
            self.diagnostic['stage']='complete'
            return dict(status='signed_time_listener_candidate_restored',device_status=status,
                transcript_sha256=transcript.digest(),binding_epoch=transcript.binding_epoch,
                diagnostic=self.diagnostic,binding_preserved=True,http_requests=0,
                device_actions=0,production_accepted=False)
        except Rejected:raise
        except Exception:raise Rejected('NET_TIME_RECOVERY_UNKNOWN') from None
        finally:
            store.close()
            if self.setup is not None:
                try:self.setup.close()
                finally:
                    self.diagnostic.update(self.setup.failure_summary())

    def cancel(self):
        self.cancelled.set()


def time_message(transcript,nonce,unix_ms=None):
    fields=['FFTIME-CHALLENGE-1' if unix_ms is None else 'FFTIME-SET-1',
        transcript.device_id,transcript.host_id,str(transcript.binding_epoch),transcript.digest(),nonce]
    if unix_ms is not None:fields.append(str(unix_ms))
    return '|'.join(fields).encode('ascii')


def _challenge(value,ca,transcript,now):
    if (set(value)!={'ok','production_accepted','device_id','host_id','binding_epoch',
            'transcript_sha256','nonce','device_certificate','signature'} or
            (value['device_id'],value['host_id'],value['binding_epoch'],value['transcript_sha256'])!=(
                transcript.device_id,transcript.host_id,transcript.binding_epoch,transcript.digest()) or
            type(value['binding_epoch']) is not int or not _hex(value['nonce'],32) or
            not _hex_bytes(value['device_certificate'],1536) or not _hex_bytes(value['signature'],80)):
        raise Rejected('NET_TIME_CHALLENGE_REJECTED')
    try:
        cert=_certificate(bytes.fromhex(value['device_certificate']),ca,transcript,True,now,renewal=True)
        cert.public_key().verify(bytes.fromhex(value['signature']),
            time_message(transcript,value['nonce']),ec.ECDSA(hashes.SHA256()))
    except Exception:raise Rejected('NET_TIME_DEVICE_REJECTED') from None
    utc=datetime.fromtimestamp(now/1000,timezone.utc)
    if utc>=cert.not_valid_after_utc:raise Rejected('NET_TIME_DEVICE_CERTIFICATE_EXPIRED')
    if utc<cert.not_valid_before_utc:raise Rejected('NET_TIME_DEVICE_CERTIFICATE_NOT_YET_VALID')
    return value['nonce']


def _certificate(raw,ca_pem,transcript,device,now,*,renewal=False):
    cert=(x509.load_der_x509_certificate(raw) if device else x509.load_pem_x509_certificate(raw))
    ca=x509.load_pem_x509_certificate(ca_pem)
    cert.verify_directly_issued_by(ca)
    key=cert.public_key();utc=datetime.fromtimestamp(now/1000,timezone.utc)
    role,identity,pin=('device',transcript.device_id,transcript.device_key) if device else (
        'host',transcript.host_id,transcript.host_key)
    san=cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    eku=cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    if (not isinstance(key,ec.EllipticCurvePublicKey) or key.curve.name!='secp256r1' or
            spki_fingerprint(cert)!=pin or
            cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca or
            not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca or
            not cert.extensions.get_extension_for_class(x509.KeyUsage).value.digital_signature or
            list(eku)!=[ExtendedKeyUsageOID.SERVER_AUTH if device else ExtendedKeyUsageOID.CLIENT_AUTH] or
            san.get_values_for_type(x509.UniformResourceIdentifier)!=['urn:ferrofluid:'+role+':'+identity] or
            (device and san.get_values_for_type(x509.DNSName)!=[transcript.tls_name]) or
            not ca.not_valid_before_utc<=utc<ca.not_valid_after_utc or
            (not renewal and not cert.not_valid_before_utc<=utc<cert.not_valid_after_utc)):
        raise Rejected('NET_TIME_CERTIFICATE_REJECTED')
    return cert
