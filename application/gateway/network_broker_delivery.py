"""Explicit one-attempt broker material delivery through the original mTLS binding."""
import time
import ipaddress
import re

from .core import Rejected, canonical, strict_json
from .network_broker_runtime import _secret
from .network_identity import _load


class BoundBrokerDelivery:
    def __init__(self, checker, boot_id):
        self.checker = checker
        self.boot_id = boot_id
        self.used = set()
        self.diagnostic = {}

    def request(self, op, *, broker_ip=None, broker_port=None, endpoint_session=None, expected_revision=None):
        if op not in ('status', 'install', 'connect', 'stop','endpoint','legacy_endpoint') or op != 'status' and op in self.used:
            raise Rejected('NET_BROKER_OPERATION_NOT_AVAILABLE')
        checker = self.checker
        project, t = checker.project, checker.transcript
        store, active = project.open_bound_readonly()
        transport = None
        try:
            if active != t or not checker.interface_current() or checker.cancelled.is_set():
                raise Rejected('NET_BROKER_BINDING_CHANGED')
            host = _load(project.root/'identity/host-identity.dpapi')
            transport = checker.transport_factory(checker.transport.profile, host,
                (project.root/'identity/ca.pem').read_bytes(), verify_name=t.tls_name,
                device_id=t.device_id, pinned_device_key=t.device_key, host_id=t.host_id,
                pinned_host_key=t.host_key, deadline=time.monotonic()+10,
                max_requests=1, max_response_bytes=8192)
            transport.cancelled = checker.cancelled
            now = checker.clock_ms()
            value = dict(schema=1, op=op, host_id=t.host_id, device_id=t.device_id,
                broker_id=t.broker_id, binding_epoch=t.binding_epoch,
                transcript_sha256=t.digest(), boot_id=self.boot_id,
                issued_ms=now-1000, expires_ms=now+8000)
            if op == 'install':
                candidate = project.broker
                if (candidate.broker_id, candidate.spki_sha256, candidate.binding_epoch) != (t.broker_id, t.broker_key, t.binding_epoch):
                    raise Rejected('NET_BROKER_BINDING_CHANGED')
                # Explicit install is the sole point that opens this project's device account.
                account = _secret(candidate)['accounts']['device']
                value.update(tls_name=candidate.tls_name, dial_ip=broker_ip or candidate.bind_ip,
                    port=broker_port or candidate.port, username=account['username'],
                    password=account['password'], ca_pem=(candidate.root/'ca.pem').read_text('ascii'))
            if op in ('endpoint','legacy_endpoint'):
                if (broker_ip!=checker.transport.profile.interface_ip or type(broker_port) is not int
                        or not 1<=broker_port<=65535 or type(expected_revision) is not int or not 0<=expected_revision<2**32
                        or not isinstance(endpoint_session,str) or not re.fullmatch('[0-9a-f]{32}',endpoint_session)):
                    raise Rejected('NET_BROKER_ENDPOINT_INVALID')
                value.update(dial_ip=broker_ip,port=broker_port,endpoint_session=endpoint_session,
                    expected_revision=expected_revision)
            self.used.add(op)
            self.diagnostic = dict(operation=op, requests=1, automatic_retries=0, stage='request')
            response = transport.request('POST', '/api/network/broker', canonical(value).encode())
            reply = strict_json(response.body, 8192)
            if isinstance(reply,dict) and reply.get('ok') is False:
                known = {'NET_BROKER_ALREADY_CONFIGURED','NET_BROKER_ALLOCATION_FAILED',
                    'NET_BROKER_MATERIAL_INVALID','NET_BROKER_STORE_UNKNOWN','NET_BROKER_NOT_CONFIGURED',
                    'NET_BROKER_CONNECT_ALREADY_USED','NET_BROKER_START_FAILED','NET_BROKER_DEVICE_TRANSPORT_REQUIRED',
                    'NET_BROKER_BINDING_NOT_CURRENT','NET_BROKER_STORED_MATERIAL_INVALID','NET_BROKER_REQUEST_INVALID',
                    'NET_BROKER_ENDPOINT_CONFLICT','NET_BROKER_ENDPOINT_BUSY','NET_LEGACY_MQTT_READDRESS_FAILED'}
                if reply.get('error') in known:
                    self.diagnostic['device_error'] = reply['error']
                    raise Rejected(reply['error'])
            identity = dict(device_id=t.device_id, host_id=t.host_id, broker_id=t.broker_id,
                binding_epoch=t.binding_epoch, transcript_sha256=t.digest(), boot_id=self.boot_id)
            expected = set(identity)|{'status','ok','configured','connected','connect_used',
                'hardware_protected','automatic_retries','business_admitted','production_accepted'}
            endpoint_fields={'endpoint_revision','endpoint_session','dial_ip','port','legacy_connected','legacy_address_adapted'}
            modern=isinstance(reply,dict) and set(reply)==expected|endpoint_fields
            if op in ('endpoint','legacy_endpoint') and not modern:
                raise Rejected('NET_BROKER_ADDRESS_ADAPTATION_FIRMWARE_REQUIRED')
            if modern:
                if (type(reply['endpoint_revision']) is not int or not 0<=reply['endpoint_revision']<2**32
                        or not isinstance(reply['endpoint_session'],str)
                        or not re.fullmatch('(?:[0-9a-f]{32})?',reply['endpoint_session'])
                        or type(reply['port']) is not int or not 0<=reply['port']<=65535
                        or type(reply['legacy_connected']) is not bool or type(reply['legacy_address_adapted']) is not bool):
                    raise Rejected('NET_BROKER_REPLY_INVALID')
                if reply['configured']:
                    try:ipaddress.IPv4Address(reply['dial_ip'])
                    except (ValueError,TypeError):raise Rejected('NET_BROKER_REPLY_INVALID') from None
                elif reply['dial_ip']!='' or reply['port']!=0:
                    raise Rejected('NET_BROKER_REPLY_INVALID')
                if op in ('endpoint','legacy_endpoint') and (reply['endpoint_session']!=endpoint_session
                        or reply['endpoint_revision']!=expected_revision+(op=='endpoint')
                        or reply['dial_ip']!=broker_ip or (op=='endpoint' and reply['port']!=broker_port)
                        or (op=='legacy_endpoint' and not reply['legacy_address_adapted'])):
                    raise Rejected('NET_BROKER_REPLY_INVALID')
            if (response.status != 200 or response.peer_spki != t.device_key or
                    not isinstance(reply, dict) or not (set(reply)==expected or modern) or
                    any(type(reply.get(k)) is not type(v) or reply[k] != v for k,v in identity.items()) or
                    reply.get('ok') is not True or reply.get('production_accepted') is not False or
                    reply.get('business_admitted') is not False or reply.get('automatic_retries') != 0 or
                    any(type(reply.get(k)) is not bool for k in ('configured','connected','connect_used','hardware_protected'))):
                raise Rejected('NET_BROKER_DELIVERY_RESULT_UNKNOWN')
            if not store.current(t) or not checker.interface_current():
                raise Rejected('NET_BROKER_BINDING_CHANGED')
            self.diagnostic['stage'] = 'complete'
            return reply
        finally:
            if transport is not None:
                self.diagnostic.update(transport=dict(transport.diagnostic))
            store.close()
