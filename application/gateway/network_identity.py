"""Explicit, independent DPAPI identity files for owned offline TLS fixtures."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .core import Rejected, canonical, strict_json
from .local_settings import _dpapi

MAGIC=b'FERRO-NETWORK-IDENTITY-1\x00'
MAX_IDENTITY_BYTES=32768


@dataclass(frozen=True)
class IdentityBundle:
    role: str
    identity_id: str
    tls_name: str
    certificate_pem: bytes
    ca_pem: bytes
    spki_sha256: str
    protected_key: bytes=field(repr=False)
    mode: str='owned_offline_identity'
    production_ready: bool=False


class IdentityVault:
    def __init__(self,root):
        self.root=Path(root)
        if not self.root.is_absolute():raise Rejected('NET_IDENTITY_EXPLICIT_ABSOLUTE_ROOT_REQUIRED')

    def load_or_create(self,name,role,*,identity_id,tls_name,authority=None,create=False):
        _arguments(name,role,identity_id,tls_name)
        path=self.root/(name+'.dpapi')
        if path.exists():
            bundle=_load(path)
            if (bundle.role,bundle.identity_id,bundle.tls_name)!=(role,identity_id,tls_name):
                raise Rejected('NET_IDENTITY_BINDING_CHANGED')
            if authority is not None and bundle.ca_pem!=authority.certificate_pem:
                raise Rejected('NET_IDENTITY_AUTHORITY_CHANGED')
            return bundle
        if create is not True:raise Rejected('NET_IDENTITY_CREATION_NOT_AUTHORIZED')
        key=ec.generate_private_key(ec.SECP256R1())
        certificate=_certificate(key,role,identity_id,tls_name,authority)
        certificate_pem=certificate.public_bytes(serialization.Encoding.PEM)
        ca_pem=certificate_pem if role=='ca' else authority.certificate_pem
        document=dict(schema=1,role=role,identity_id=identity_id,tls_name=tls_name,
            certificate=certificate_pem.decode('ascii'),ca=ca_pem.decode('ascii'),
            key=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).decode('ascii'))
        protected=_dpapi(canonical(document).encode())
        self.root.mkdir(parents=True,exist_ok=True)
        try:
            with path.open('xb') as target:
                target.write(MAGIC+protected);target.flush();os.fsync(target.fileno())
        except OSError:raise Rejected('NET_IDENTITY_WRITE_FAILED') from None
        return IdentityBundle(role,identity_id,tls_name,certificate_pem,ca_pem,
            spki_fingerprint(certificate),protected)


class CertificateFixture:
    """Explicit CA and two independent DPAPI files; no system certificate install."""
    def __init__(self,root,*,host_id,device_id,tls_name='speaker.local'):
        vault=IdentityVault(root)
        self.authority=vault.load_or_create('ca','ca',identity_id='offline-fixture-ca',
            tls_name='offline-ca.local',create=True)
        self.ca_pem=self.authority.certificate_pem
        self.host=vault.load_or_create('host','host',identity_id=host_id,
            tls_name='gateway.local',authority=self.authority,create=True)
        self.device=vault.load_or_create('device','device',identity_id=device_id,
            tls_name=tls_name,authority=self.authority,create=True)


def spki_fingerprint(certificate):
    return hashlib.sha256(certificate.public_key().public_bytes(
        serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()


def _private_key(bundle):
    document=strict_json(_dpapi(bundle.protected_key,decrypt=True),MAX_IDENTITY_BYTES)
    return serialization.load_pem_private_key(document['key'].encode('ascii'),password=None)


def _arguments(name,role,identity_id,tls_name):
    if not isinstance(name,str) or not re.fullmatch('[a-z][a-z0-9_-]{0,47}',name):
        raise Rejected('NET_IDENTITY_NAME_INVALID')
    if role not in ('ca','host','device'):raise Rejected('NET_IDENTITY_ROLE_INVALID')
    size={'host':32,'device':12}.get(role)
    if size and (not isinstance(identity_id,str) or not re.fullmatch('[0-9a-f]{'+str(size)+'}',identity_id)):
        raise Rejected('NET_IDENTITY_ID_INVALID')
    if role=='ca' and identity_id!='offline-fixture-ca':raise Rejected('NET_IDENTITY_ID_INVALID')
    if (not isinstance(tls_name,str) or len(tls_name)>253 or
            not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:[.][a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+',tls_name) or
            any(len(label)>63 for label in tls_name.split('.'))):
        raise Rejected('NET_IDENTITY_TLS_NAME_INVALID')


def _certificate(key,role,identity_id,tls_name,authority):
    if role!='ca' and (not isinstance(authority,IdentityBundle) or authority.role!='ca'):
        raise Rejected('NET_IDENTITY_AUTHORITY_REQUIRED')
    subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,tls_name)])
    issuer=subject if role=='ca' else x509.load_pem_x509_certificate(authority.certificate_pem).subject
    now=datetime.now(timezone.utc)
    certificate=(x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=role=='ca',path_length=0 if role=='ca' else None),critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True,content_commitment=False,
            key_encipherment=False,data_encipherment=False,key_agreement=False,
            key_cert_sign=role=='ca',crl_sign=role=='ca',encipher_only=False,decipher_only=False),critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(tls_name),
            x509.UniformResourceIdentifier('urn:ferrofluid:'+role+':'+identity_id)]),critical=False))
    if role!='ca':
        certificate=certificate.add_extension(x509.ExtendedKeyUsage([
            ExtendedKeyUsageOID.CLIENT_AUTH if role=='host' else ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
    return certificate.sign(key if role=='ca' else _private_key(authority),hashes.SHA256())


def _load(path):
    try:
        with path.open('rb') as source:raw=source.read(MAX_IDENTITY_BYTES+1)
        if len(raw)>MAX_IDENTITY_BYTES or not raw.startswith(MAGIC):raise ValueError()
        protected=raw[len(MAGIC):]
        document=strict_json(_dpapi(protected,decrypt=True),MAX_IDENTITY_BYTES)
        if set(document)!={'schema','role','identity_id','tls_name','certificate','ca','key'} or document['schema']!=1:
            raise ValueError()
        _arguments(path.stem,document['role'],document['identity_id'],document['tls_name'])
        cert=x509.load_pem_x509_certificate(document['certificate'].encode('ascii'))
        key=serialization.load_pem_private_key(document['key'].encode('ascii'),password=None)
        if not isinstance(key,ec.EllipticCurvePrivateKey) or key.curve.name!='secp256r1':raise ValueError()
        if key.public_key().public_numbers()!=cert.public_key().public_numbers():raise ValueError()
        uri='urn:ferrofluid:'+document['role']+':'+document['identity_id']
        san=cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if uri not in san.get_values_for_type(x509.UniformResourceIdentifier) or document['tls_name'] not in san.get_values_for_type(x509.DNSName):
            raise ValueError()
        return IdentityBundle(document['role'],document['identity_id'],document['tls_name'],
            document['certificate'].encode('ascii'),document['ca'].encode('ascii'),spki_fingerprint(cert),protected)
    except Exception:raise Rejected('NET_IDENTITY_LOAD_FAILED') from None
