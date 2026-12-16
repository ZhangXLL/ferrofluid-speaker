"""Bounded, untrusted DNS-SD candidates. Discovery never creates trust.

No sockets are opened by importing this module or validating candidates.
The explicit browser entry point needs one selected IPv4 interface.
"""
from __future__ import annotations
from dataclasses import dataclass
import ipaddress
import re
import threading
import time
from .core import Rejected

SERVICES = {'device': '_ff-spk._tcp.local.', 'host': '_ff-host._tcp.local.'}
HEX = re.compile(r'[0-9a-f]+\Z')


def fail(code):
    raise Rejected(code)


@dataclass(frozen=True)
class Interface:
    identifier: str
    address: str
    subnet: str

    def network(self):
        try:
            network = ipaddress.IPv4Network(self.subnet, strict=True)
            own = ipaddress.IPv4Address(self.address)
            if not self.identifier or len(self.identifier.encode()) > 128 or not 8 <= network.prefixlen <= 30:
                fail('NET_INTERFACE_REQUIRED')
            if own not in network or forbidden(own, network):
                fail('NET_ADDRESS_FORBIDDEN')
            return network
        except (ValueError, TypeError, UnicodeError):
            fail('NET_INTERFACE_REQUIRED')


def forbidden(ip, network):
    return (ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip.is_reserved
            or ip.is_link_local or int(ip) == 0xffffffff
            or ip in (network.network_address, network.broadcast_address)
            or not any(ip in ipaddress.IPv4Network(block) for block in
                       ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


def address(value, interface):
    network = interface.network()
    try:
        ip = ipaddress.IPv4Address(value)
        if ip not in network or forbidden(ip, network):
            fail('NET_ADDRESS_FORBIDDEN')
        return str(ip)
    except (ValueError, TypeError):
        fail('NET_ADDRESS_FORBIDDEN')


def bounded_text(value, maximum):
    if not isinstance(value, str):
        fail('NET_DISCOVERY_INVALID')
    try:
        raw = value.encode('utf-8', errors='strict')
    except UnicodeError:
        fail('NET_DISCOVERY_INVALID')
    if not raw or len(raw) > maximum or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        fail('NET_DISCOVERY_INVALID')
    return value


@dataclass(frozen=True)
class Candidate:
    instance: str
    kind: str
    identity_hint: str
    key_hint: str
    server_name: str
    addresses: tuple[str, ...]
    port: int
    expires_at: float
    interface: Interface
    trusted: bool = False


def parse_candidate(*, instance, kind, server_name, addresses, port, txt_items, ttl, interface, now):
    if kind not in SERVICES or type(port) is not int or not 1 <= port <= 65535:
        fail('NET_DISCOVERY_INVALID')
    bounded_text(instance, 63)
    bounded_text(server_name, 253)
    if not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.local\.', server_name):
        fail('NET_DISCOVERY_INVALID')
    if type(ttl) not in (int, float) or not 0 <= ttl <= 0x7fffffff:
        fail('NET_DISCOVERY_INVALID')
    if type(now) not in (int, float) or not 0 <= now < float('inf'):
        fail('NET_DISCOVERY_INVALID')
    if not isinstance(addresses, (list, tuple)) or not 1 <= len(addresses) <= 4:
        fail('NET_ADDRESS_LIMIT')
    checked = tuple(address(v, interface) for v in addresses)
    if len(set(checked)) != len(checked):
        fail('NET_DISCOVERY_INVALID')
    if not isinstance(txt_items, (list, tuple)) or len(txt_items) > 8:
        fail('NET_DISCOVERY_INVALID')
    total = 0
    properties = {}
    for raw in txt_items:
        if not isinstance(raw, bytes) or len(raw) > 255:
            fail('NET_DISCOVERY_INVALID')
        total += 1 + len(raw)
        if total > 512 or b'=' not in raw:
            fail('NET_DISCOVERY_INVALID')
        key, value = raw.split(b'=', 1)
        try:
            key = key.decode('ascii')
            value = value.decode('utf-8')
        except UnicodeError:
            fail('NET_DISCOVERY_INVALID')
        if key in properties or key not in ('proto', 'device_id', 'host_id', 'key', 'caps', 'broker_id'):
            fail('NET_DISCOVERY_INVALID')
        bounded_text(value, 128)
        properties[key] = value
    identity_field = 'device_id' if kind == 'device' else 'host_id'
    expected = {'proto', identity_field, 'key', 'caps'}
    if not expected <= properties.keys() or properties.keys() - expected - {'broker_id'}:
        fail('NET_DISCOVERY_INVALID')
    if properties['proto'] != '1':
        fail('NET_SCHEMA_UNSUPPORTED')
    for field, length in ((identity_field, 12 if kind == 'device' else 32), ('key', 64)):
        if len(properties[field]) != length or not HEX.fullmatch(properties[field]):
            fail('NET_DISCOVERY_INVALID')
    if not re.fullmatch(r'[0-9a-f]{1,8}', properties['caps']):
        fail('NET_DISCOVERY_INVALID')
    if 'broker_id' in properties and not re.fullmatch(r'[0-9a-f]{32}', properties['broker_id']):
        fail('NET_DISCOVERY_INVALID')
    return Candidate(instance, kind, properties[identity_field], properties['key'],
                     server_name, checked, port, now + min(ttl, 120), interface)


class CandidateCache:
    def __init__(self, interface, clock=time.monotonic):
        interface.network()
        self.interface = interface
        self.clock = clock
        self._items = {}
        self._lock = threading.Lock()

    def update(self, candidate):
        if candidate.interface != self.interface or candidate.trusted:
            fail('NET_INTERFACE_REQUIRED')
        with self._lock:
            self._expire()
            key = (candidate.kind, candidate.instance)
            if candidate.expires_at <= self.clock():
                self._items.pop(key, None)
                return
            if key not in self._items and len(self._items) >= 8:
                fail('NET_CANDIDATE_LIMIT')
            self._items[key] = candidate

    def _expire(self):
        for key, value in list(self._items.items()):
            if value.expires_at <= self.clock():
                del self._items[key]

    def remove(self, kind, instance):
        with self._lock:
            self._items.pop((kind, instance), None)

    def snapshot(self):
        with self._lock:
            self._expire()
            return tuple(self._items.values())


def parse_wire_txt(raw):
    if not isinstance(raw, bytes) or len(raw) > 512:
        fail('NET_DISCOVERY_INVALID')
    items = []
    offset = 0
    while offset < len(raw):
        count = raw[offset]
        offset += 1
        if not count or offset + count > len(raw) or len(items) == 8:
            fail('NET_DISCOVERY_INVALID')
        items.append(raw[offset:offset+count])
        offset += count
    return items


def remaining_record_ttl(zc, info, type_, name, *, now_ms):
    """Read actual received-record lifetimes, never ServiceInfo publish defaults.

    This adapter is pinned to zeroconf 0.148.0. Missing/changed cache records
    invalidate the candidate instead of granting a fresh 120-second lease.
    """
    records = []
    for record_type, owner in ((12,type_), (33,name), (16,name), (1,info.server)):
        group = [record for record in zc.cache.get_all_by_details(owner,record_type,1)
                 if record_type != 12 or getattr(record,'alias','').lower() == name.lower()]
        if not group:
            return 0
        if record_type == 1:
            expected = {ipaddress.IPv4Address(value).packed for value in info.parsed_addresses()}
            group = [record for record in group if getattr(record,'address',None) in expected]
            if {record.address for record in group} != expected:
                return 0
        records.extend(group)
    return max(0,min(120,*(record.get_remaining_ttl(now_ms) for record in records)))


def discover(interface, *, duration=5.0, cancelled=None, zeroconf_factory=None):
    """Explicit read-only multicast browse, never automatically called by CLI.

    Callbacks enqueue names only. One owner resolves sequentially under the total
    deadline. Overflow poisons the round, so a truncated set cannot be selected.
    """
    if type(duration) not in (int, float) or not 0 < duration <= 5:
        fail('NET_DISCOVERY_TIMEOUT')
    if cancelled is not None and cancelled.is_set():fail('NET_DISCOVERY_CANCELLED')
    from zeroconf import IPVersion, ServiceBrowser, ServiceInfo, Zeroconf
    from zeroconf._utils.time import current_time_millis
    from queue import Empty, Full, Queue
    interface.network()
    cache = CandidateCache(interface)
    queue = Queue(maxsize=8)
    poisoned = threading.Event()
    generations = {}
    generation_lock = threading.Lock()
    def generation(type_, name, *, increment=False):
        with generation_lock:
            key=(type_,name)
            if increment:
                # This transient map is bounded independently of candidate cache.
                if key not in generations and len(generations) >= 8:
                    poisoned.set()
                    return -1
                generations[key]=generations.get(key,0)+1
            return generations.get(key,0)
    class Listener:
        def add_service(self, zc, type_, name):
            token=generation(type_,name,increment=True)
            try:
                queue.put_nowait((type_, name, token))
            except Full:
                poisoned.set()
        update_service = add_service
        def remove_service(self, zc, type_, name):
            generation(type_,name,increment=True)
            kind = next((k for k, v in SERVICES.items() if v == type_), None)
            if kind:
                cache.remove(kind, name.removesuffix('.' + type_))
    deadline = time.monotonic() + duration
    zc = (zeroconf_factory or Zeroconf)(interfaces=[interface.address], ip_version=IPVersion.V4Only)
    browser = None
    try:
        browser = ServiceBrowser(zc, list(SERVICES.values()), listener=Listener())
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled.is_set():fail('NET_DISCOVERY_CANCELLED')
            if poisoned.is_set():
                fail('NET_CANDIDATE_LIMIT')
            try:
                type_, name, token = queue.get(timeout=min(.05, max(.001, deadline-time.monotonic())))
            except Empty:
                continue
            info = ServiceInfo(type_, name)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not info.request(zc, timeout=max(1, int(remaining*1000))):
                continue
            if time.monotonic() >= deadline:
                break
            if token != generation(type_,name):
                continue
            kind = next(k for k, value in SERVICES.items() if value == type_)
            candidate = parse_candidate(instance=name.removesuffix('.'+type_), kind=kind,
                server_name=info.server, addresses=info.parsed_addresses(IPVersion.V4Only),
                port=info.port, txt_items=parse_wire_txt(info.text),
                ttl=remaining_record_ttl(zc,info,type_,name,now_ms=current_time_millis()),
                interface=interface, now=time.monotonic())
            cache.update(candidate)
        if poisoned.is_set():
            fail('NET_CANDIDATE_LIMIT')
        return cache.snapshot()
    finally:
        if browser is not None:
            browser.cancel()
        zc.close()
