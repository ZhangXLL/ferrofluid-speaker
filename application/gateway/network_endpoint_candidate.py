"""Authenticated endpoint candidate. It never opens the I5 production gate."""
from dataclasses import dataclass
import ipaddress

from .agent_network import EndpointSnapshot
from .core import Rejected, strict_json
from .network_current import HTTPSCurrentProof
from .network_tls import TLSCurrentProof


@dataclass(frozen=True)
class EndpointProfile:
    interface: str
    interface_ip: str
    interface_cidr: str
    dial_ip: str
    port: int
    profile_revision: int
    binding_revision: int


@dataclass(frozen=True)
class AuthenticatedEndpointCandidate:
    snapshot: EndpointSnapshot
    dial_ip: str
    verify_name: str
    server_spki: str
    client_spki: str
    proof_nonce: str
    mode: str = 'owned_offline_candidate'
    production_ready: bool = False
    business_admitted: bool = False


class EndpointResolver:
    proof_type = TLSCurrentProof
    proof_mode = 'owned_offline_tls'
    candidate_mode = 'owned_offline_candidate'

    def __init__(self, session, profile, transcript, host_store, device_store, clock_ms):
        self.session, self.profile, self.transcript = session, profile, transcript
        self.host_store, self.device_store, self.clock_ms = host_store, device_store, clock_ms
        self.latest = None
        self.latest_profile = None
        self.latest_proof = None

    def resolve(self):
        self.latest = self.latest_profile = self.latest_proof = None
        proof = self.session.current()
        t, profile, now = self.transcript, self.profile, self.clock_ms()
        if (type(proof) is not self.proof_type or proof.mode != self.proof_mode
                or proof.production_ready is not False
                or (proof.host_id, proof.device_id, proof.binding_epoch,
                    proof.transcript_sha256, proof.server_spki, proof.client_spki) !=
                   (t.host_id, t.device_id, t.binding_epoch, t.digest(), t.device_key, t.host_key)
                or not proof.verified_ms <= now < proof.expires_ms
                or not self._binding_current()):
            raise Rejected('NET_ENDPOINT_CURRENT_INVALID')
        origin = 'https://' + t.tls_name + (':'+str(profile.port) if profile.port != 443 else '')
        snapshot = EndpointSnapshot(t.device_id, t.host_id, origin, profile.interface,
            profile.profile_revision, t.binding_epoch, profile.binding_revision,
            'pairing-'+t.pairing_id, proof.expires_ms)
        candidate = AuthenticatedEndpointCandidate(snapshot, profile.dial_ip, t.tls_name,
            proof.server_spki, proof.client_spki, proof.nonce, mode=self.candidate_mode)
        self.latest = candidate
        self.latest_profile = profile
        self.latest_proof = proof
        return candidate

    def current(self, candidate):
        if (self.latest is not candidate or self.profile != self.latest_profile
                or not self.latest_proof.verified_ms <= self.clock_ms() < candidate.snapshot.expires_unix_ms):
            return False
        p, s, t = self.profile, candidate.snapshot, self.transcript
        return ((s.profile_revision, s.binding_revision, s.interface, candidate.dial_ip) ==
            (p.profile_revision, p.binding_revision, p.interface, p.dial_ip)
            and self._binding_current())

    def _binding_current(self):
        return self.host_store.current(self.transcript) and self.device_store.current(self.transcript)


class HTTPSEndpointResolver(EndpointResolver):
    """Real remote current proof; no local replica of the device's pairing DB."""
    proof_type = HTTPSCurrentProof
    proof_mode = 'https_current_candidate'
    candidate_mode = 'https_current_candidate'

    def __init__(self, session, profile, transcript, host_store, clock_ms):
        super().__init__(session, profile, transcript, host_store, None, clock_ms)

    def _binding_current(self):
        return self.host_store.current(self.transcript)

    def current(self, candidate):
        try:
            self.session.transport._live()
        except Rejected:
            return False
        return super().current(candidate)


def parse_endpoint_profile(raw):
    try:
        value = strict_json(raw, 2048)
        if set(value) != set(EndpointProfile.__dataclass_fields__):
            raise ValueError()
        interface = value['interface']
        if (not isinstance(interface, str) or not 1 <= len(interface) <= 128
                or any(ord(c) < 32 for c in interface)):
            raise ValueError()
        if any(type(value[k]) is not int or not 1 <= value[k] <= limit
               for k, limit in (('port', 65535), ('profile_revision', 0xffffffff),
                   ('binding_revision', 0xffffffff))):
            raise ValueError()
        network = ipaddress.ip_network(value['interface_cidr'], strict=True)
        local = ipaddress.ip_address(value['interface_ip'])
        dial = ipaddress.ip_address(value['dial_ip'])
        if (network.version != 4 or network.prefixlen > 30 or
                any(address.version != 4 or address not in network or
                    address in (network.network_address, network.broadcast_address) or
                    address.is_unspecified or address.is_multicast or address.is_loopback or
                    address.is_link_local or address.is_reserved or address.is_global
                    for address in (local, dial)) or local == dial):
            raise ValueError()
        return EndpointProfile(**value)
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise Rejected('NET_ENDPOINT_PROFILE_INVALID') from None
