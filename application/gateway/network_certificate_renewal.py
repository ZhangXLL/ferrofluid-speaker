"""Explicit same-key, same-CA renewal; signed bootstrap never grants business."""
from dataclasses import replace
import hashlib
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .core import Rejected,canonical
from .network_connect import BoundNetworkConnect,_metadata
from .network_discovery import Interface
from .network_endpoint_candidate import parse_endpoint_profile
from .network_enrollment import EnrollmentAuthority
from .network_identity import _private_key
from .network_interfaces import InterfaceSelection
from .network_time_recovery import _certificate
from .network_setup import _hex,_hex_bytes


def certificate_message(t,boot,operation,nonce=None,unix_ms=None,certificate_sha256=None):
    fields=['FFCERT-'+operation+'-1',t.device_id,t.host_id,str(t.binding_epoch),t.digest(),boot]
    if nonce is not None:fields.append(nonce)
    if unix_ms is not None:fields.extend((str(unix_ms),certificate_sha256))
    return '|'.join(fields).encode('ascii')


class BoundCertificateRenewal(BoundNetworkConnect):
    def load(self,fields):
        result=super().load(fields)
        result['status']='certificate_renewal_project_loaded_read_only'
        return result

    def check(self,fields):
        if self.project is None or self.used:raise Rejected('NET_CERTIFICATE_RENEWAL_NOT_AVAILABLE')
        interface=Interface(fields['interface'],fields['interface_ip'],fields['interface_cidr'])
        selection=InterfaceSelection(interface,self.interface_provider)
        self.interface_selection=selection;self.checker.interface_current=selection.current
        self.used=True
        self.diagnostic=dict(stage='local_binding_check',total_seconds=20,bootstrap_requests=0,
            https_requests=0,automatic_retries=0,host_certificate_replaced=False,
            device_certificate_sent=False,begin_sent=False,transaction_created=False)
        deadline=time.monotonic()+20;t=self.checker.transcript
        store,active=self.project.open_bound_readonly()
        try:
            if active!=t:raise Rejected('NET_CONNECT_BINDING_CHANGED')
            authority=EnrollmentAuthority(self.project.root/'identity')
            ca=(self.project.root/'identity/ca.pem').read_bytes()
            if authority.certificate.public_bytes(serialization.Encoding.PEM)!=ca:
                raise Rejected('NET_PAIRING_PROJECT_AUTHORITY_CHANGED')
            host=authority.renew_host(host_id=t.host_id,expected_spki=t.host_key)
            self.diagnostic.update(stage='discovery',host_certificate_replaced=True)
            candidates=self.browser(interface,duration=5,cancelled=self.checker.cancelled)
            selection.require_current()
            addresses={ip for c in candidates if c.kind=='device' and c.identity_hint==t.device_id
                and c.key_hint==t.device_key and c.port==8443 and c.interface==interface
                and c.expires_at>time.monotonic() for ip in c.addresses}
            if len(addresses)!=1:raise Rejected('NET_DISCOVERY_NOT_FOUND' if not addresses else 'NET_DISCOVERY_AMBIGUOUS')
            selected=dict(fields,dial_ip=addresses.pop())
            profile=parse_endpoint_profile(canonical(dict(interface=interface.identifier,interface_ip=interface.address,
                interface_cidr=interface.subnet,dial_ip=selected['dial_ip'],port=8443,profile_revision=1,
                binding_revision=t.binding_epoch)).encode())
            self.bootstrap=self.bootstrap_factory(replace(profile,port=8444),deadline=min(deadline,time.monotonic()+10),
                cancelled=self.checker.cancelled)
            self.diagnostic['stage']='bootstrap_metadata'
            info=self.bootstrap.request(dict(op='bootstrap'));_metadata(info,t);boot=info['boot_id']
            cert=x509.load_pem_x509_certificate(host.certificate_pem)
            signature=_private_key(host).sign(certificate_message(t,boot,'OPEN'),ec.ECDSA(hashes.SHA256()))
            selection.require_current();self.diagnostic['stage']='signed_certificate_challenge'
            reply=self.bootstrap.request(dict(op='certificate_challenge',boot_id=boot,
                host_certificate=cert.public_bytes(serialization.Encoding.DER).hex(),signature=signature.hex()))
            expected={'ok','production_accepted','device_id','host_id','binding_epoch','transcript_sha256',
                'boot_id','nonce','device_certificate','signature'}
            if (set(reply)!=expected or type(reply['binding_epoch']) is not int or
                    (reply['device_id'],reply['host_id'],reply['binding_epoch'],reply['transcript_sha256'],reply['boot_id'])!=
                    (t.device_id,t.host_id,t.binding_epoch,t.digest(),boot) or not _hex(reply['nonce'],32) or
                    not _hex_bytes(reply['device_certificate'],1200) or not _hex_bytes(reply['signature'],80)):
                raise Rejected('NET_CERTIFICATE_CHALLENGE_REJECTED')
            previous=_certificate(bytes.fromhex(reply['device_certificate']),ca,t,True,int(time.time()*1000),renewal=True)
            previous.public_key().verify(bytes.fromhex(reply['signature']),
                certificate_message(t,boot,'CHALLENGE',reply['nonce']),ec.ECDSA(hashes.SHA256()))
            self.diagnostic.update(previous_certificate_expires_ms=int(previous.not_valid_after_utc.timestamp()*1000),
                previous_certificate_expired=int(time.time()*1000)>=int(previous.not_valid_after_utc.timestamp()*1000))
            renewed=authority.renew_certificate(previous,role='device',identity_id=t.device_id,
                tls_name=t.tls_name,expected_spki=t.device_key)
            der=renewed.public_bytes(serialization.Encoding.DER);now=int(time.time()*1000)
            digest=hashlib.sha256(der).hexdigest()
            signature=_private_key(host).sign(certificate_message(t,boot,'INSTALL',reply['nonce'],now,digest),
                ec.ECDSA(hashes.SHA256()))
            selection.require_current()
            if not store.current(t):raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
            self.diagnostic.update(stage='signed_certificate_install',device_certificate_sent=True)
            installed=self.bootstrap.request(dict(op='certificate_install',boot_id=boot,nonce=reply['nonce'],unix_ms=now,
                certificate=der.hex(),signature=signature.hex()))
            if (installed.get('certificate_sha256')!=digest or installed.get('binding_epoch')!=t.binding_epoch
                    or installed.get('binding_preserved') is not True):
                raise Rejected('NET_CERTIFICATE_INSTALL_UNKNOWN')
            selection.require_current();self.diagnostic['stage']='mtls_current'
            result=self.checker.check(selected,deadline=deadline)
            self.diagnostic['stage']='complete'
            result.update(status='bound_certificates_renewed_candidate',binding_preserved=True,
                certificate_sha256=digest,certificate_expires_ms=int(renewed.not_valid_after_utc.timestamp()*1000),
                renewal_diagnostic=self.diagnostic,production_accepted=False)
            return result
        finally:
            store.close()
            if self.bootstrap:self.diagnostic['bootstrap_requests']=self.bootstrap.requests
            self.diagnostic['https_requests']=self.checker.diagnostic.get('requests',0)
