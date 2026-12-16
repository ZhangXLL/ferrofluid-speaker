"""Independent first-pairing project preparation; no serial or network access."""
from dataclasses import dataclass
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import sqlite3
import time

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from .core import Rejected, canonical, strict_json
from .network_broker import BrokerCandidate, ROOT, create_candidate, _new_root
from .network_enrollment import EnrollmentAuthority
from .network_identity import spki_fingerprint
from .network_pairing_store import PairingStore

MANIFEST='pairing-project.public.json'
PUBLIC_FILES=('identity/ca.pem','broker/ca.pem','broker/server-cert.pem',
    'broker/broker.public.json','broker/mosquitto.conf','broker/acl.conf')


@dataclass(frozen=True)
class PreparedPairingProject:
    root: Path
    device_id: str
    host_id: str
    broker: BrokerCandidate

    def public_status(self):
        return dict(schema=1,status='pairing_project_prepared',project_root=str(self.root),
            device_id=self.device_id,host_id=self.host_id,binding_epoch=1,
            pairing_store_path=str(self.root/'pairing.sqlite'),
            identity_authority_path=str(self.root/'identity/ca.pem'),
            broker=self.broker.public_status(),device_connected=False,
            device_actions=0,production_accepted=False)

    def open_resources(self, *, retry_cancelled=False, expired_window_review=None):
        if open_project(self.root)!=self:
            raise Rejected('NET_PAIRING_PROJECT_CHANGED')
        recovering=expired_window_review is not None
        if recovering and expired_window_review!=self.review_expired_window():
            raise Rejected('NET_SETUP_RECOVERY_PROJECT_CHANGED')
        if not recovering:
            _require_unattempted(self.root/'pairing.sqlite',retry_cancelled=retry_cancelled)
        authority=EnrollmentAuthority(self.root/'identity',create=False)
        if authority.certificate.public_bytes(serialization.Encoding.PEM)!=(self.root/'identity/ca.pem').read_bytes():
            raise Rejected('NET_PAIRING_PROJECT_AUTHORITY_CHANGED')
        store=PairingStore(self.root/'pairing.sqlite','host',preserve_expired_windows=recovering)
        if store.identity()!=self.host_id:
            store.close()
            raise Rejected('NET_PAIRING_PROJECT_HOST_CHANGED')
        return store,authority

    def can_restart_cancelled(self):
        try:
            return _require_unattempted(self.root/'pairing.sqlite',retry_cancelled=True)
        except Rejected:
            return False

    def open_bound_readonly(self):
        from .network_pairing_contract import parse_transcript
        if open_project(self.root)!=self:raise Rejected('NET_PAIRING_PROJECT_CHANGED')
        store=PairingStore.open_readonly(self.root/'pairing.sqlite','host')
        try:
            status=store.public_status()
            if not status['bound'] or status['host_id']!=self.host_id:
                raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
            row=store.db.execute('SELECT transcript,local_confirmed,peer_confirmed FROM pairing_transactions '
                'WHERE pairing_id=?',(status['active_pairing_id'],)).fetchone()
            if not row or not row['transcript'] or (row['local_confirmed'],row['peer_confirmed'])!=(1,1):
                raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
            transcript=parse_transcript(row['transcript'].encode('utf-8'))
            if (not store.current(transcript) or
                    (transcript.host_id,transcript.device_id,transcript.broker_id,transcript.broker_key)!=
                    (self.host_id,self.device_id,self.broker.broker_id,self.broker.spki_sha256)):
                raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
            return store,transcript
        except BaseException:store.close();raise

    def review_expired_window(self):
        _require_unattempted(self.root/'pairing.sqlite',retry_expired_window=True)
        return dict(pairing_store_sha256=hashlib.sha256((self.root/'pairing.sqlite').read_bytes()).hexdigest(),
            host=self.local_status())

    def local_status(self):
        database=sqlite3.connect((self.root/'pairing.sqlite').as_uri()+'?mode=ro',uri=True)
        database.row_factory=sqlite3.Row
        try:
            meta=dict(database.execute('SELECT key,value FROM pairing_meta'))
            if meta.get('role')!='host' or meta.get('identity')!=self.host_id:
                raise Rejected('NET_PAIRING_PROJECT_HOST_CHANGED')
            active=meta.get('active') or None
            row=database.execute('SELECT state,digest FROM pairing_transactions WHERE pairing_id=?',
                (active,)).fetchone() if active else None
            last=database.execute('SELECT pairing_id,state,digest,epoch AS binding_epoch '
                'FROM pairing_transactions ORDER BY rowid DESC LIMIT 1').fetchone()
            return dict(host_id=self.host_id,binding_epoch=int(meta['epoch']),
                bound=bool(row and row['state']=='bound'),active_pairing_id=active,
                active_digest=row['digest'] if row else None,
                last_attempt=dict(last) if last else None,
                observation='local_persisted_only_no_remote_probe')
        finally:
            database.close()


def prepare_project(root, *, device_id, bind_ip, tls_name, port=8883):
    root=_new_root(root)
    _public_inputs(device_id,bind_ip,tls_name,port)
    root.mkdir()
    store=PairingStore(root/'pairing.sqlite','host')
    try:
        host_id=store.identity()
        authority=EnrollmentAuthority(root/'identity',create=True)
        (root/'identity/ca.pem').write_bytes(authority.certificate.public_bytes(serialization.Encoding.PEM))
        broker=create_candidate(root/'broker',host_id=host_id,device_id=device_id,
            binding_epoch=1,tls_name=tls_name,bind_ip=bind_ip,port=port)
        project=PreparedPairingProject(root,device_id,host_id,broker)
        document=dict(project.public_status(),public_files_sha256=_public_hashes(root))
        with (root/MANIFEST).open('x',encoding='utf-8') as output:
            json.dump(document,output,ensure_ascii=False,indent=2)
            output.write('\n')
        return project
    finally:
        store.close()


def open_project(root):
    root=_existing_root(root)
    try:
        document=strict_json(_read_public(root/MANIFEST),16384)
        broker_document=document['broker']
        device,host=document['device_id'],document['host_id']
        _public_inputs(device,broker_document['bind_ip'],broker_document['tls_name'],broker_document['port'])
        for value,length in ((host,32),(broker_document['broker_id'],32),(broker_document['broker_key'],64)):
            if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{'+str(length)+'}',value):
                raise ValueError()
        broker=BrokerCandidate(root/'broker',broker_document['broker_id'],host,device,1,
            broker_document['tls_name'],broker_document['bind_ip'],broker_document['port'],
            broker_document['broker_key'])
        project=PreparedPairingProject(root,device,host,broker)
        if canonical(document)!=canonical(dict(project.public_status(),public_files_sha256=_public_hashes(root))):
            raise ValueError()
        if canonical(strict_json(_read_public(root/'broker/broker.public.json')))!=canonical(broker.public_status()):
            raise ValueError()
        _verify_certificates(project)
        if _stored_host(root/'pairing.sqlite')!=host:
            raise Rejected('NET_PAIRING_PROJECT_HOST_CHANGED')
        return project
    except Exception:
        raise Rejected('NET_PAIRING_PROJECT_INVALID') from None


def _existing_root(root):
    supplied=str(root)
    root=Path(root)
    checks=dict(absolute=root.is_absolute(),c_drive=root.drive.lower()=='c:',
        existing_directory=root.is_dir(),outside_repository=not root.resolve().is_relative_to(ROOT),
        outside_agent_profile=not any(p.name.lower() in ('.hermes','.openclaw')
            for p in (root,*root.parents)))
    if not all(checks.values()):
        error=Rejected('NET_PAIRING_PROJECT_EXPLICIT_C_DIRECTORY_REQUIRED')
        error.directory_diagnostic=dict(input_repr=ascii(supplied),checks=checks,
            failed_checks=[name for name,passed in checks.items() if not passed])
        raise error
    return root


def _public_inputs(device,address,name,port):
    if not isinstance(device,str) or not re.fullmatch('[0-9a-f]{12}',device) or not device.strip('0'):
        raise Rejected('NET_PAIRING_PROJECT_DEVICE_INVALID')
    if (not isinstance(name,str) or len(name)>253 or
            not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:[.][a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+',name) or
            any(len(part)>63 for part in name.split('.'))):
        raise Rejected('NET_PAIRING_PROJECT_TLS_NAME_INVALID')
    try:address=ipaddress.IPv4Address(address)
    except ValueError:raise Rejected('NET_PAIRING_PROJECT_SELECTED_IPV4_REQUIRED') from None
    if address.is_unspecified or address.is_multicast or address.is_loopback or int(address)==0xffffffff:
        raise Rejected('NET_PAIRING_PROJECT_SELECTED_IPV4_REQUIRED')
    if type(port) is not int or not 1<=port<=65535 or port in (1883,1884):
        raise Rejected('NET_PAIRING_PROJECT_DISTINCT_TLS_PORT_REQUIRED')


def _read_public(path):
    with path.open('rb') as source:raw=source.read(16385)
    if len(raw)>16384:raise ValueError()
    return raw


def _public_hashes(root):
    return {name:hashlib.sha256(_read_public(root/name)).hexdigest() for name in PUBLIC_FILES}


def _stored_host(path):
    database=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        values=dict(database.execute("SELECT key,value FROM pairing_meta WHERE key IN ('role','identity')"))
    finally:
        database.close()
    if values.get('role')!='host':raise ValueError()
    return values.get('identity')


def _require_unattempted(path, *, retry_cancelled=False, retry_expired_window=False):
    database=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        epoch=database.execute("SELECT value FROM pairing_meta WHERE key='epoch'").fetchone()
        rows=database.execute('SELECT state,digest,transcript,epoch,local_confirmed,peer_confirmed,expires,failures '
            'FROM pairing_transactions').fetchall()
        active=database.execute("SELECT value FROM pairing_meta WHERE key='active'").fetchone()
        # A new attempt may follow only an expired cancellation before prepare;
        # keep every old row and require a fresh device status before begin.
        recoverable=bool(rows) and all(row[:6]==('cancelled',None,None,None,0,0)
            and row[6]<=int(time.time()*1000) for row in rows)
        now=int(time.time()*1000)
        expired_window=bool(rows) and any(row[0]=='window' for row in rows) and all(
            row[0] in ('window','cancelled') and row[1:6]==(None,None,None,0,0)
            and row[6]<=now and row[7]==0 for row in rows)
        cooldown=database.execute("SELECT value FROM pairing_meta WHERE key='cooldown'").fetchone()
        if (epoch!=('0',) or (active and active[0]) or
                (retry_expired_window and (not expired_window or not cooldown or int(cooldown[0])>now)) or
                (rows and not ((retry_cancelled and recoverable) or (retry_expired_window and expired_window)))):
            raise Rejected('NET_SETUP_PROJECT_ALREADY_ATTEMPTED')
        return recoverable
    finally:
        database.close()


def _verify_certificates(project):
    broker=project.broker
    authority=x509.load_pem_x509_certificate(_read_public(broker.root/'ca.pem'))
    certificate=x509.load_pem_x509_certificate(_read_public(broker.root/'server-cert.pem'))
    enrollment=x509.load_pem_x509_certificate(_read_public(project.root/'identity/ca.pem'))
    authority.verify_directly_issued_by(authority)
    enrollment.verify_directly_issued_by(enrollment)
    certificate.verify_directly_issued_by(authority)
    if (not authority.extensions.get_extension_for_class(x509.BasicConstraints).value.ca or
            not enrollment.extensions.get_extension_for_class(x509.BasicConstraints).value.ca or
            certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca or
            spki_fingerprint(certificate)!=broker.spki_sha256):
        raise ValueError()
    san=certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    if (san.get_values_for_type(x509.DNSName)!=[broker.tls_name] or
            san.get_values_for_type(x509.UniformResourceIdentifier)!=['urn:ferrofluid:broker:'+broker.broker_id] or
            list(certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)!=[ExtendedKeyUsageOID.SERVER_AUTH]):
        raise ValueError()
