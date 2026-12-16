"""Prepare an independent managed Mosquitto candidate without starting it."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import secrets
import subprocess
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .core import Rejected, canonical
from .local_settings import _dpapi
from .network_enrollment import EnrollmentAuthority

MAGIC=b'FERRO-MANAGED-BROKER-1\x00'
from .runtime_paths import broker_file
PASSWORD_TOOL=broker_file('password_tool','mosquitto_passwd.exe')
ROOT=Path(__file__).resolve().parents[1]
BLOCKERS=('selected_interface_and_port_conflict_not_checked',
    'runtime_private_key_materialization_not_implemented',
    'broker_not_started_or_contacted', 'account_delivery_to_device_not_implemented',
    'broker_acl_enforcement_not_live_tested', 'active_connections_not_revoked',
    'device_and_gateway_private_ca_and_spki_transport_not_connected',
    'ha_accounts_and_discovery_permissions_not_enabled')


@dataclass(frozen=True)
class BrokerCandidate:
    root: Path
    broker_id: str
    host_id: str
    device_id: str
    binding_epoch: int
    tls_name: str
    bind_ip: str
    port: int
    spki_sha256: str

    def public_status(self):
        return dict(status='managed_broker_candidate',mode='managed',
            broker_id=self.broker_id,host_id=self.host_id,device_id=self.device_id,
            binding_epoch=self.binding_epoch,tls_name=self.tls_name,
            bind_ip=self.bind_ip,port=self.port,broker_key=self.spki_sha256,
            certificate_path=str(self.root/'server-cert.pem'),
            authority_path=str(self.root/'ca.pem'),configuration_path=str(self.root/'mosquitto.conf'),
            credentials_ref=str(self.root/'broker-secrets.dpapi'),
            accounts=2,production_accepted=False,services_started=0,
            services_contacted=0,known_blockers=list(BLOCKERS))


def create_candidate(root, *, host_id, device_id, binding_epoch, tls_name,
        bind_ip, port=8883, password_tool=PASSWORD_TOOL):
    root, address, tool = _inputs(root,host_id,device_id,binding_epoch,tls_name,bind_ip,port,password_tool)
    root.mkdir()
    authority=EnrollmentAuthority(root/'authority',create=True)
    broker_id=secrets.token_hex(16)
    key, certificate=_server_identity(authority,broker_id,tls_name)
    users=[('device','device-'+device_id+'-e'+str(binding_epoch)),
        ('gateway','gateway-'+host_id+'-e'+str(binding_epoch))]
    accounts={role:dict(username=username,password=secrets.token_urlsafe(32)) for role,username in users}
    private=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
    secret=canonical(dict(schema=1,broker_id=broker_id,device_id=device_id,host_id=host_id,
        binding_epoch=binding_epoch,server_key=private.decode('ascii'),accounts=accounts)).encode()
    (root/'broker-secrets.dpapi').write_bytes(MAGIC+_dpapi(secret))
    _password_file(root/'passwords.hash',accounts,tool)
    (root/'acl.conf').write_text(_acl(device_id,accounts),encoding='utf-8')
    (root/'server-cert.pem').write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    (root/'ca.pem').write_bytes(authority.certificate.public_bytes(serialization.Encoding.PEM))
    (root/'mosquitto.conf').write_text(_configuration(root,address,port),encoding='utf-8')
    fingerprint=hashlib.sha256(key.public_key().public_bytes(serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
    candidate=BrokerCandidate(root,broker_id,host_id,device_id,binding_epoch,tls_name,address,port,fingerprint)
    (root/'broker.public.json').write_text(json.dumps(candidate.public_status(),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    return candidate


def prepare_revocation(candidate, root, *, binding_epoch):
    root=_new_root(root)
    if type(binding_epoch) is not int or not candidate.binding_epoch<binding_epoch<=0xffffffff:
        raise Rejected('NET_BROKER_REVOCATION_EPOCH_REQUIRED')
    root.mkdir()
    (root/'passwords.hash').write_bytes(b'')
    (root/'acl.conf').write_bytes(b'')
    result=dict(status='broker_revocation_prepared',broker_id=candidate.broker_id,
        device_id=candidate.device_id,previous_epoch=candidate.binding_epoch,
        binding_epoch=binding_epoch,device_revocation_observed=False,
        broker_revocation_applied=False,broker_cleanup_pending=True,
        password_file=str(root/'passwords.hash'),acl_file=str(root/'acl.conf'),
        required_actions=['apply_generated_password_and_acl_files',
            'reload_owned_broker_configuration','terminate_old_authenticated_connections',
            'verify_old_accounts_and_other_device_topics_are_denied'],
        services_started=0,services_contacted=0,production_accepted=False)
    (root/'revocation.public.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    return result


def _new_root(root):
    root=Path(root)
    if (not root.is_absolute() or root.drive.lower()!='c:' or root.exists() or
            not root.parent.is_dir() or root.resolve().is_relative_to(ROOT) or
            any(p.name.lower() in ('.hermes','.openclaw')
                for p in (root,*root.parents))):
        raise Rejected('NET_BROKER_NEW_C_PROJECT_REQUIRED')
    if any(c in str(root) for c in '\r\n#'):
        raise Rejected('NET_BROKER_PATH_INVALID')
    return root


def _inputs(root,host,device,epoch,name,address,port,tool):
    root=_new_root(root)
    for value,length in ((host,32),(device,12)):
        if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{'+str(length)+'}',value) or not value.strip('0'):
            raise Rejected('NET_BROKER_IDENTITY_INVALID')
    if type(epoch) is not int or not 1<=epoch<=0xffffffff:
        raise Rejected('NET_BROKER_EPOCH_INVALID')
    if (not isinstance(name,str) or len(name)>253 or
            not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:[.][a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+',name) or
            any(len(p)>63 for p in name.split('.'))):
        raise Rejected('NET_BROKER_TLS_NAME_INVALID')
    try:address=ipaddress.IPv4Address(address)
    except ValueError:raise Rejected('NET_BROKER_SELECTED_IPV4_REQUIRED') from None
    if address.is_unspecified or address.is_multicast or address.is_loopback or int(address)==0xffffffff:
        raise Rejected('NET_BROKER_SELECTED_IPV4_REQUIRED')
    if type(port) is not int or not 1<=port<=65535 or port in (1883,1884):
        raise Rejected('NET_BROKER_DISTINCT_TLS_PORT_REQUIRED')
    tool=Path(tool)
    if not tool.is_absolute() or not tool.is_file() or tool.name.lower()!='mosquitto_passwd.exe':
        raise Rejected('NET_BROKER_PASSWORD_TOOL_REQUIRED')
    return root,str(address),tool


def _server_identity(authority,broker_id,name):
    key=ec.generate_private_key(ec.SECP256R1())
    now=datetime.now(timezone.utc)
    certificate=(x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,name)]))
        .issuer_name(authority.certificate.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name),
            x509.UniformResourceIdentifier('urn:ferrofluid:broker:'+broker_id)]),critical=False)
        .add_extension(x509.KeyUsage(digital_signature=True,content_commitment=False,key_encipherment=False,
            data_encipherment=False,key_agreement=False,key_cert_sign=False,crl_sign=False,
            encipher_only=False,decipher_only=False),critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
        .sign(authority.key,hashes.SHA256()))
    return key,certificate


def _password_file(target,accounts,tool):
    # -U keeps generated passwords out of command arguments; plaintext is only
    # in this owned temporary file while the official utility transforms it.
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='ascii',dir=target.parent,
                prefix='.password-upgrade-',delete=False) as stream:
            temporary=Path(stream.name)
            for account in accounts.values():
                stream.write(account['username']+':'+account['password']+'\n')
        result=subprocess.run([str(tool),'-H','sha512-pbkdf2','-U',str(temporary)],
            capture_output=True,timeout=20,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode:raise Rejected('NET_BROKER_PASSWORD_TOOL_FAILED')
        hashed=temporary.read_bytes()
        if len(hashed)>8192 or hashed.count(b':$7$')!=len(accounts):
            raise Rejected('NET_BROKER_PASSWORD_FORMAT_UNSUPPORTED')
        target.write_bytes(hashed)
    except (OSError,subprocess.TimeoutExpired):
        raise Rejected('NET_BROKER_PASSWORD_TOOL_FAILED') from None
    finally:
        if temporary is not None:temporary.unlink(missing_ok=True)


def _acl(device,accounts):
    base='ferrofluid/'+device+'/'
    rows=['user '+accounts['device']['username']]
    rows.extend('topic write '+base+t for t in ('state','result','availability'))
    rows.append('topic read '+base+'cmd')
    rows.extend(('', 'user '+accounts['gateway']['username'],'topic write '+base+'cmd'))
    rows.extend('topic read '+base+t for t in ('state','result','availability'))
    return '\n'.join(rows)+'\n'


def _configuration(root,address,port):
    path=lambda name:(root/name).as_posix()
    return '\n'.join(('per_listener_settings true','listener '+str(port)+' '+address,
        'protocol mqtt','allow_anonymous false','password_file '+path('passwords.hash'),
        'acl_file '+path('acl.conf'),'certfile '+path('server-cert.pem'),
        'keyfile '+path('runtime/server-key.pem'),'tls_version tlsv1.2',
        'persistence false','log_dest stdout'))+'\n'
