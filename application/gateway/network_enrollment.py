"""Local candidate CA signs device-generated CSRs; no device private key import."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .core import Rejected, canonical, strict_json
from .local_settings import _dpapi
from .network_identity import IdentityBundle, MAGIC as IDENTITY_MAGIC, _load as load_identity, _private_key

MAGIC=b'FERRO-ENROLLMENT-CA-1\x00'
MAX_CSR_BYTES=2048
MAX_CERTIFICATE_DAYS=30


@dataclass(frozen=True)
class EnrollmentRequest:
    device_id: str
    tls_name: str
    spki_sha256: str
    csr: x509.CertificateSigningRequest


@dataclass(frozen=True)
class EnrollmentCertificate:
    certificate_der: bytes
    authority_der: bytes
    device_spki_sha256: str
    authority_sha256: str
    production_ready: bool=False


def parse_device_csr(raw, *, device_id, tls_name, expected_spki):
    _identity(device_id,tls_name,expected_spki)
    try:
        if not isinstance(raw,bytes) or not 0<len(raw)<=MAX_CSR_BYTES:raise ValueError()
        csr=x509.load_der_x509_csr(raw)
        key=csr.public_key()
        if (not csr.is_signature_valid or not isinstance(key,ec.EllipticCurvePublicKey) or
                key.curve.name!='secp256r1' or csr.signature_hash_algorithm.name!='sha256'):
            raise ValueError()
        names=[x509.DNSName(tls_name),x509.UniformResourceIdentifier('urn:ferrofluid:device:'+device_id)]
        if csr.subject!=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,tls_name)]):raise ValueError()
        if len(csr.extensions)!=1:raise ValueError()
        extension=csr.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        if extension.critical or len(extension.value)!=2 or set(extension.value)!=set(names):raise ValueError()
        actual=_spki(key)
        if actual!=expected_spki:raise ValueError()
    except Exception:raise Rejected('NET_ENROLLMENT_CSR_REJECTED') from None
    return EnrollmentRequest(device_id,tls_name,actual,csr)


class EnrollmentAuthority:
    """Explicit independent DPAPI CA, never installed into the OS trust store."""
    def __init__(self,root,*,create=False):
        self.root=Path(root)
        if not self.root.is_absolute():raise Rejected('NET_ENROLLMENT_ABSOLUTE_ROOT_REQUIRED')
        path=self.root/'enrollment-ca.dpapi'
        if path.exists():
            self.key,self.certificate=_load(path)
        else:
            if create is not True:raise Rejected('NET_ENROLLMENT_CREATE_NOT_AUTHORIZED')
            self.key=ec.generate_private_key(ec.SECP256R1())
            now=datetime.now(timezone.utc)
            subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Ferrofluid independent candidate CA')])
            self.certificate=(x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(self.key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(days=365))
                .add_extension(x509.BasicConstraints(ca=True,path_length=0),critical=True)
                .add_extension(x509.KeyUsage(digital_signature=True,content_commitment=False,
                    key_encipherment=False,data_encipherment=False,key_agreement=False,
                    key_cert_sign=True,crl_sign=True,encipher_only=False,decipher_only=False),critical=True)
                .sign(self.key,hashes.SHA256()))
            raw=canonical(dict(schema=1,certificate=self.certificate.public_bytes(
                serialization.Encoding.PEM).decode('ascii'),key=self.key.private_bytes(
                serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).decode('ascii'))).encode()
            protected=_dpapi(raw)
            self.root.mkdir(parents=True,exist_ok=True)
            with path.open('xb') as target:
                target.write(MAGIC+protected);target.flush();os.fsync(target.fileno())

    def issue(self,request,*,authenticated_device_id,authenticated_spki,local_confirmation,days=7):
        if (local_confirmation is not True or authenticated_device_id!=request.device_id or
                authenticated_spki!=request.spki_sha256):
            raise Rejected('NET_ENROLLMENT_AUTHENTICATED_BINDING_REQUIRED')
        if type(days) is not int or not 1<=days<=MAX_CERTIFICATE_DAYS:
            raise Rejected('NET_ENROLLMENT_VALIDITY_BUDGET')
        now=datetime.now(timezone.utc)
        if not self.certificate.not_valid_before_utc<=now<self.certificate.not_valid_after_utc:
            raise Rejected('NET_ENROLLMENT_AUTHORITY_EXPIRED')
        until=now+timedelta(days=days)
        if until>self.certificate.not_valid_after_utc:raise Rejected('NET_ENROLLMENT_AUTHORITY_EXPIRED')
        certificate=(x509.CertificateBuilder().subject_name(request.csr.subject)
            .issuer_name(self.certificate.subject).public_key(request.csr.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
            .not_valid_after(until).add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
            .add_extension(request.csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value,critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True,content_commitment=False,
                key_encipherment=False,data_encipherment=False,key_agreement=False,
                key_cert_sign=False,crl_sign=False,encipher_only=False,decipher_only=False),critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
            .sign(self.key,hashes.SHA256()))
        authority=self.certificate.public_bytes(serialization.Encoding.DER)
        return EnrollmentCertificate(certificate.public_bytes(serialization.Encoding.DER),authority,
            request.spki_sha256,hashlib.sha256(authority).hexdigest())

    def host_identity(self,*,host_id,tls_name='gateway.local',create=False):
        if not isinstance(host_id,str) or not re.fullmatch('[0-9a-f]{32}',host_id):
            raise Rejected('NET_ENROLLMENT_HOST_ID_INVALID')
        _identity('0'*12,tls_name,'0'*64)
        path=self.root/'host-identity.dpapi'
        authority_pem=self.certificate.public_bytes(serialization.Encoding.PEM)
        if path.exists():
            bundle=load_identity(path)
            if (bundle.identity_id,bundle.tls_name,bundle.ca_pem)!=(host_id,tls_name,authority_pem):
                raise Rejected('NET_ENROLLMENT_HOST_BINDING_CHANGED')
            return bundle
        if create is not True:raise Rejected('NET_ENROLLMENT_CREATE_NOT_AUTHORIZED')
        now=datetime.now(timezone.utc)
        if now+timedelta(days=30)>self.certificate.not_valid_after_utc:
            raise Rejected('NET_ENROLLMENT_AUTHORITY_EXPIRED')
        key=ec.generate_private_key(ec.SECP256R1())
        certificate=(x509.CertificateBuilder().subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME,tls_name)])).issuer_name(self.certificate.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(tls_name),
                x509.UniformResourceIdentifier('urn:ferrofluid:host:'+host_id)]),critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True,content_commitment=False,
                key_encipherment=False,data_encipherment=False,key_agreement=False,
                key_cert_sign=False,crl_sign=False,encipher_only=False,decipher_only=False),critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),critical=False)
            .sign(self.key,hashes.SHA256()))
        certificate_pem=certificate.public_bytes(serialization.Encoding.PEM)
        raw=canonical(dict(schema=1,role='host',identity_id=host_id,tls_name=tls_name,
            certificate=certificate_pem.decode('ascii'),ca=authority_pem.decode('ascii'),
            key=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).decode('ascii'))).encode()
        protected=_dpapi(raw)
        with path.open('xb') as target:
            target.write(IDENTITY_MAGIC+protected);target.flush();os.fsync(target.fileno())
        return IdentityBundle('host',host_id,tls_name,certificate_pem,authority_pem,
            _spki(key.public_key()),protected,mode='independent_enrollment_candidate')

    def renew_host(self,*,host_id,expected_spki,days=30):
        bundle=self.host_identity(host_id=host_id)
        if bundle.spki_sha256!=expected_spki:raise Rejected('NET_ENROLLMENT_HOST_BINDING_CHANGED')
        original=x509.load_pem_x509_certificate(bundle.certificate_pem)
        certificate=self.renew_certificate(original,role='host',identity_id=host_id,
            tls_name=bundle.tls_name,expected_spki=expected_spki,days=days)
        key=_private_key(bundle)
        raw=canonical(dict(schema=1,role='host',identity_id=host_id,tls_name=bundle.tls_name,
            certificate=certificate.public_bytes(serialization.Encoding.PEM).decode('ascii'),
            ca=bundle.ca_pem.decode('ascii'),key=key.private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode('ascii'))).encode()
        protected=_dpapi(raw)
        path=self.root/'host-identity.dpapi'
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root,prefix='.host-renew-',delete=False) as stream:
                temporary=Path(stream.name)
                stream.write(IDENTITY_MAGIC+protected);stream.flush();os.fsync(stream.fileno())
            os.replace(temporary,path)
        finally:
            if temporary is not None:temporary.unlink(missing_ok=True)
        return load_identity(path)

    def renew_certificate(self,certificate,*,role,identity_id,tls_name,expected_spki,days=7):
        if type(days) is not int or not 1<=days<=MAX_CERTIFICATE_DAYS:
            raise Rejected('NET_ENROLLMENT_VALIDITY_BUDGET')
        certificate.verify_directly_issued_by(self.certificate)
        eku=ExtendedKeyUsageOID.CLIENT_AUTH if role=='host' else ExtendedKeyUsageOID.SERVER_AUTH
        san=certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if (role not in ('host','device') or _spki(certificate.public_key())!=expected_spki or
                set(san)!={x509.DNSName(tls_name),x509.UniformResourceIdentifier('urn:ferrofluid:'+role+':'+identity_id)} or
                certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca or
                list(certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)!=[eku] or
                not certificate.extensions.get_extension_for_class(x509.KeyUsage).value.digital_signature):
            raise Rejected('NET_ENROLLMENT_RENEW_BINDING_CHANGED')
        now=datetime.now(timezone.utc);until=now+timedelta(days=days)
        if not self.certificate.not_valid_before_utc<=now<until<=self.certificate.not_valid_after_utc:
            raise Rejected('NET_ENROLLMENT_AUTHORITY_EXPIRED')
        renewed=(x509.CertificateBuilder().subject_name(certificate.subject).issuer_name(self.certificate.subject)
            .public_key(certificate.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now-timedelta(minutes=1)).not_valid_after(until))
        for extension in certificate.extensions:renewed=renewed.add_extension(extension.value,extension.critical)
        return renewed.sign(self.key,hashes.SHA256())


def _identity(device,tls_name,fingerprint):
    if (not isinstance(device,str) or not re.fullmatch('[0-9a-f]{12}',device) or
            not isinstance(fingerprint,str) or not re.fullmatch('[0-9a-f]{64}',fingerprint) or
            not isinstance(tls_name,str) or len(tls_name)>253 or
            not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:[.][a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+',tls_name) or
            any(len(part)>63 for part in tls_name.split('.'))):
        raise Rejected('NET_ENROLLMENT_IDENTITY_INVALID')


def _spki(key):
    return hashlib.sha256(key.public_bytes(serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()


def _load(path):
    try:
        raw=path.read_bytes()
        if not raw.startswith(MAGIC) or len(raw)>16384:raise ValueError()
        document=strict_json(_dpapi(raw[len(MAGIC):],decrypt=True),16384)
        if set(document)!={'schema','certificate','key'} or document['schema']!=1:raise ValueError()
        key=serialization.load_pem_private_key(document['key'].encode('ascii'),password=None)
        certificate=x509.load_pem_x509_certificate(document['certificate'].encode('ascii'))
        if not isinstance(key,ec.EllipticCurvePrivateKey) or key.curve.name!='secp256r1':raise ValueError()
        if key.public_key().public_numbers()!=certificate.public_key().public_numbers():raise ValueError()
        certificate.verify_directly_issued_by(certificate)
        if certificate.extensions.get_extension_for_class(x509.BasicConstraints).value!=x509.BasicConstraints(ca=True,path_length=0):
            raise ValueError()
        return key,certificate
    except Exception:raise Rejected('NET_ENROLLMENT_AUTHORITY_LOAD_FAILED') from None
