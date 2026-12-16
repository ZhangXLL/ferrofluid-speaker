"""Explicit one-shot HTTPS current check using an existing read-only binding."""
from dataclasses import asdict
from functools import partial
import threading
import time
import sqlite3

from cryptography import x509

from .core import Rejected, canonical
from .network_current import HTTPSCurrentClient
from .network_endpoint_candidate import HTTPSEndpointResolver, parse_endpoint_profile
from .network_https import BoundHTTPSClient, HTTPSConnectionCache
from .network_identity import _load as load_identity
from .network_pairing_project import open_project


def system_time_ms():
    return int(time.time()*1000)


class BoundNetworkCheck:
    def __init__(self,*,transport_factory=BoundHTTPSClient,reuse_connections=False,clock_ms=system_time_ms):
        self.clock_ms=clock_ms
        self.transport_factory=transport_factory
        self.connections=None
        if reuse_connections and transport_factory is BoundHTTPSClient:
            self.connections=HTTPSConnectionCache()
            self.transport_factory=partial(transport_factory,connections=self.connections)
        self.project=self.transcript=self.transport=None
        self.used=False
        self.cancelled=threading.Event()
        self.diagnostic={}
        self.candidate=None
        self.candidate_deadline=0
        self.candidate_issued_ms=0
        self.interface_current=lambda:True

    def load(self,fields):
        if self.project is not None:raise Rejected('NET_BOUND_CHECK_ALREADY_LOADED')
        project=open_project(fields['project_root'].strip(chr(13)+chr(10)))
        store,transcript=project.open_bound_readonly()
        try:host=project.local_status()
        finally:store.close()
        self.project,self.transcript=project,transcript
        authority=x509.load_pem_x509_certificate((project.root/'identity/ca.pem').read_bytes())
        authority_expires=int(authority.not_valid_after_utc.timestamp()*1000)
        remaining=authority_expires-int(time.time()*1000)
        return dict(status='bound_project_loaded_read_only',project_root=str(project.root),
            host=host,device_id=transcript.device_id,tls_name=transcript.tls_name,
            server_spki=transcript.device_key,client_spki=transcript.host_key,
            transcript_sha256=transcript.digest(),network_requests=0,
            credentials_loaded=False,certificate_maintenance=dict(ca_expires_ms=authority_expires,
                ca_renewal_blocked=remaining<=30*86400000,ca_warning=remaining<=37*86400000,
                leaf_expiry_observation='requires_explicit_authenticated_connection'),production_accepted=False)

    def check(self,fields,*,deadline=None):
        if self.project is None or self.used:raise Rejected('NET_BOUND_CHECK_NOT_AVAILABLE')
        profile=parse_endpoint_profile(canonical(dict(interface=fields['interface'],
            interface_ip=fields['interface_ip'],interface_cidr=fields['interface_cidr'],
            dial_ip=fields['dial_ip'],port=8443,profile_revision=1,
            binding_revision=self.transcript.binding_epoch)).encode())
        self.used=True
        self.diagnostic=dict(requests=0,response_bytes=0,max_requests=1,
            max_response_bytes=8192,deadline_seconds=10,automatic_retries=0,
            endpoint=asdict(profile),verify_name=self.transcript.tls_name,
            request_count_scope='connection_attempts_not_http_delivery',
            response_byte_scope='decrypted_http_only',transport=dict(stage='local_binding_check'))
        deadline=min(time.monotonic()+10,deadline) if deadline is not None else time.monotonic()+10
        store,transcript=self.project.open_bound_readonly()
        client=None
        try:
            if transcript!=self.transcript:raise Rejected('NET_BOUND_CHECK_BINDING_CHANGED')
            self.diagnostic['transport']['stage']='local_credentials'
            host=load_identity(self.project.root/'identity/host-identity.dpapi')
            ca=(self.project.root/'identity/ca.pem').read_bytes()
            x509.load_pem_x509_certificate(host.certificate_pem).verify_directly_issued_by(
                x509.load_pem_x509_certificate(ca))
            if host.ca_pem!=ca:raise Rejected('NET_BOUND_CHECK_AUTHORITY_CHANGED')
            self.transport=self.transport_factory(profile,host,ca,verify_name=transcript.tls_name,
                device_id=transcript.device_id,pinned_device_key=transcript.device_key,
                host_id=transcript.host_id,pinned_host_key=transcript.host_key,
                deadline=deadline,max_requests=1,max_response_bytes=8192)
            self.transport.cancelled=self.cancelled
            client=HTTPSCurrentClient(self.transport,transcript,store,self.clock_ms)
            resolver=HTTPSEndpointResolver(client,profile,transcript,store,self.clock_ms)
            candidate=resolver.resolve()
            proof=resolver.latest_proof
            self.candidate=candidate
            self.candidate_issued_ms=proof.verified_ms
            self.candidate_deadline=time.monotonic()+max(0,proof.expires_ms-self.clock_ms())/1000
            return dict(status='https_current_candidate_verified',project_root=str(self.project.root),
                endpoint=asdict(profile),verify_name=transcript.tls_name,proof=asdict(proof),
                endpoint_candidate=asdict(candidate),
                proof_scope='single_request_observation_not_durable_admission',
                diagnostic=self.diagnostic,device_actions=0,production_accepted=False)
        finally:
            if client is not None:self.diagnostic['current_proof']=dict(client.diagnostic)
            if self.transport is not None:
                self.diagnostic.update(requests=self.transport.requests,response_bytes=self.transport.response_bytes,
                    transport=dict(self.transport.diagnostic))
            store.close()

    def cancel(self):
        self.cancelled.set()
        if self.connections:self.connections.close()
        self.candidate=None

    def current(self,candidate):
        if candidate is None or candidate is not self.candidate:return False
        try:
            self.transport._live()
            if not self.interface_current():raise Rejected('NET_INTERFACE_CHANGED')
            now=self.clock_ms()
            if (not self.candidate_issued_ms<=now<candidate.snapshot.expires_unix_ms
                    or time.monotonic()>=self.candidate_deadline):
                raise Rejected('NET_ENDPOINT_CURRENT_INVALID')
            store,transcript=self.project.open_bound_readonly()
            try:valid=transcript==self.transcript and store.current(transcript)
            finally:store.close()
            if not valid:raise Rejected('NET_TLS_BINDING_NOT_CURRENT')
        except (Rejected,OSError,sqlite3.Error):
            self.candidate=None
            return False
        return True
