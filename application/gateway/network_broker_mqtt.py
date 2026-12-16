"""Original bound gateway account over pinned TLS; one MQTT connection only."""
import secrets
import socket
import ssl
import time
from collections import deque

from .core import Rejected
from .network_tls import _peer


def pinned_mqtt():
    try:
        import paho.mqtt as package
        import paho.mqtt.client as mqtt
        if package.__version__ != '2.1.0':raise ImportError()
    except ImportError:raise Rejected('NET_BROKER_PAHO_2_1_0_REQUIRED') from None
    return mqtt


class BoundGatewayMQTT:
    def __init__(self, runtime, binding_current, *, on_message=None, cancelled=lambda:False):
        self.runtime, self.binding_current = runtime, binding_current
        self.cancelled = cancelled
        self.client = None
        self.used = self.connected = self.peer_verified = False
        self.subscribed = False
        self.failure = None
        self.received = 0
        self.messages = deque(maxlen=16)
        self.subscription = None
        self.observer = on_message

    def start(self):
        if self.used:raise Rejected('NET_BROKER_GATEWAY_ALREADY_USED')
        self.used = True
        runtime, candidate = self.runtime, self.runtime.candidate
        mqtt = pinned_mqtt()
        if not runtime.status()['running'] or not self.binding_current():
            raise Rejected('NET_BROKER_GATEWAY_BINDING_CHANGED')
        account = runtime.secret['accounts']['gateway']
        context = ssl.create_default_context(cadata=(candidate.root/'ca.pem').read_text('ascii'))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        owner = self

        # Paho 2.1.0 calls these hooks before constructing MQTT CONNECT.
        # Dial only the selected literal IPv4; verify the original TLS name/pin.
        class PinnedClient(mqtt.Client):
            def _create_socket_connection(self):
                raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    raw.settimeout(2)
                    raw.bind((runtime.bind_ip, 0))
                    raw.connect((runtime.bind_ip, runtime.port))
                    return raw
                except Exception:
                    raw.close();raise

            def _ssl_wrap_socket(self, raw):
                wrapped = None
                try:
                    wrapped = context.wrap_socket(raw, server_hostname=candidate.tls_name)
                    _peer(wrapped, 'broker', candidate.broker_id, candidate.spki_sha256)
                    if not owner.binding_current():raise Rejected('NET_BROKER_GATEWAY_BINDING_CHANGED')
                    owner.peer_verified = True
                    return wrapped
                except Exception:
                    (wrapped or raw).close();raise

        self.client = PinnedClient(mqtt.CallbackAPIVersion.VERSION2,
            client_id='ff-gateway-'+secrets.token_hex(12), protocol=mqtt.MQTTv5,
            reconnect_on_failure=False)
        self.client.tls_set_context(context)
        self.client.username_pw_set(account['username'], account['password'])
        self.client.max_inflight_messages_set(1)
        self.client.max_queued_messages_set(4)
        self.client.on_connect = self._connected
        self.client.on_disconnect = self._disconnected
        self.client.on_subscribe = self._subscribed
        self.client.on_message = self._message
        try:
            self.client.connect(runtime.bind_ip, runtime.port, keepalive=15)
            deadline = time.monotonic()+5
            while not self.subscribed and self.failure is None and time.monotonic()<deadline:
                self.pump()
            if not self.connected or not self.subscribed:raise Rejected(self.failure or 'NET_BROKER_GATEWAY_DEADLINE')
            return self.status()
        except Exception as error:
            self.failure = str(error) if isinstance(error,Rejected) else 'NET_BROKER_GATEWAY_RESULT_UNKNOWN'
            self.stop()
            raise Rejected(self.failure) from None

    def _connected(self, client, userdata, flags, reason, properties):
        if reason.is_failure:
            self.failure = 'NET_BROKER_GATEWAY_ACCOUNT_REJECTED';return
        self.connected = True
        base = 'ferrofluid/'+self.runtime.candidate.device_id+'/'
        result, self.subscription = client.subscribe([(base+suffix,1) for suffix in ('state','result','availability')])
        if result:self.failure = 'NET_BROKER_GATEWAY_SUBSCRIBE_FAILED'

    def _subscribed(self, client, userdata, mid, reasons, properties):
        if mid != self.subscription or len(reasons)!=3 or any(r.is_failure for r in reasons):
            self.failure = 'NET_BROKER_GATEWAY_SUBSCRIBE_FAILED'
        else:self.subscribed = True

    def _disconnected(self, client, userdata, flags, reason, properties):
        self.connected = self.subscribed = False

    def _message(self, client, userdata, message):
        base = 'ferrofluid/'+self.runtime.candidate.device_id+'/'
        if message.topic not in tuple(base+s for s in ('state','result','availability')) or message.retain or len(message.payload)>4096:
            return
        self.received += 1
        self.messages.append((message.topic,bytes(message.payload)))
        if self.observer is not None:self.observer(message.topic,bytes(message.payload))

    def pump(self):
        if self.cancelled():return
        if not self.binding_current() or not self.runtime.status()['running']:
            if self.cancelled():return
            self.failure = 'NET_BROKER_GATEWAY_BINDING_CHANGED';self.stop()
            raise Rejected(self.failure)
        if self.client.loop(timeout=.1):
            self.connected = self.subscribed = False
            raise Rejected('NET_BROKER_GATEWAY_DISCONNECTED')

    def status(self):
        return dict(status='broker_gateway_connected_candidate' if self.connected and self.subscribed else 'broker_gateway_stopped_candidate',
            connected=self.connected, peer_verified=self.peer_verified, subscribed=self.subscribed,
            messages_received=self.received, error=self.failure, automatic_retries=0,
            business_admitted=False, production_accepted=False)

    def stop(self):
        if self.client is not None:
            self.client.disconnect()
            self.client._sock_close()
        self.connected = self.subscribed = False
        self.messages.clear()
        return self.status()
