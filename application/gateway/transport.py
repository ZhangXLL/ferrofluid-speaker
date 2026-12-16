"""Explicit one-connection MQTT client for the existing S3 command channel."""
import os
import queue
import re
import ssl
import time
import urllib.request
import uuid
from .core import Rejected, canonical, strict_json, validate_session, correlated
from .providers import direct_opener, direct_url

class MQTTTransport:
    def __init__(self, config):
        self.device = config.get("device", {})
        self.settings = config.get("mqtt", {})
        if set(self.device)!={"device_id","status_url"} or not isinstance(self.device["device_id"], str) or not re.fullmatch(r"[0-9a-f]{12}", self.device["device_id"]): raise Rejected("configure_device_identity")
        direct_url(self.device["status_url"], ("http","https"))
        if set(self.settings)!={"uri","username_env","password_env","allow_plaintext"}: raise Rejected("mqtt_config")
        self.uri = direct_url(self.settings["uri"], ("mqtts", "mqtt"))
        if type(self.settings["allow_plaintext"]) is not bool or (self.uri.scheme=="mqtt" and self.settings["allow_plaintext"] is not True): raise Rejected("mqtt_requires_tls_or_explicit_lan")
        if self.uri.path not in ("","/"): raise Rejected("mqtt_path")
        self.client = None
        self.events = queue.Queue(maxsize=32)
        self.failed = False
        self.sent = False
        self.current_session = None
        self.base = "ferrofluid/"+self.device["device_id"]
    def _event(self, kind, value):
        try: self.events.put_nowait((kind,value))
        except queue.Full: self.failed = True
    def _status(self):
        request = urllib.request.Request(self.device["status_url"], headers={"Accept":"application/json"})
        with direct_opener().open(request, timeout=3) as response:
            if response.status!=200: raise Rejected("status_http")
            status = strict_json(response.read(8193),8192).get("mqtt")
        if not isinstance(status,dict) or status.get("device_id")!=self.device["device_id"] or status.get("connected") is not True or status.get("clock_valid") is not True: raise Rejected("device_not_ready")
        return status
    def _pump(self):
        if self.failed: raise Rejected("mqtt_disconnected_or_overflow")
        rc = self.client.loop(timeout=0.05)
        if rc != 0 or self.failed: raise Rejected("mqtt_disconnected_or_overflow")
    def prepare(self):
        import paho.mqtt.client as mqtt
        before = self._status()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="ferro-ai-"+uuid.uuid4().hex[:16], clean_session=True, protocol=mqtt.MQTTv311, reconnect_on_failure=False)
        self.client.max_inflight_messages_set(1); self.client.max_queued_messages_set(1)
        user=os.environ.get(self.settings["username_env"],""); password=os.environ.get(self.settings["password_env"],"")
        if password and not user: raise Rejected("mqtt_username_missing")
        if user: self.client.username_pw_set(user,password)
        if self.uri.scheme=="mqtts": self.client.tls_set_context(ssl.create_default_context())
        def connected(client,userdata,flags,reason,properties):
            if reason!=0: self.failed=True; return
            rc,_=client.subscribe([(self.base+"/result",1),(self.base+"/state",1)])
            if rc!=0: self.failed=True
        def subscribed(client,userdata,mid,reasons,properties):
            self._event("subscribed", len(reasons)==2 and all(r.value<128 for r in reasons))
        def message(client,userdata,incoming):
            if incoming.topic==self.base+"/result" and incoming.retain: return
            try: obj=strict_json(incoming.payload,2048)
            except (ValueError,UnicodeError): return
            if incoming.topic==self.base+"/state":
                self.current_session=obj
                self._event("state",obj)
            elif incoming.topic==self.base+"/result": self._event("result",obj)
        def disconnected(*args): self.failed=True
        self.client.on_connect=connected;self.client.on_subscribe=subscribed;self.client.on_message=message;self.client.on_disconnect=disconnected
        self.client.connect_timeout=3
        self.client.connect(self.uri.hostname,self.uri.port or (8883 if self.uri.scheme=="mqtts" else 1883),keepalive=10)
        end=time.monotonic()+4; ready=False; state=None
        while time.monotonic()<end:
            self._pump()
            while not self.events.empty():
                kind,value=self.events.get_nowait()
                if kind=="subscribed":
                    if not value: raise Rejected("mqtt_subscribe")
                    ready=True
                elif kind=="state": state=value
            if ready and state:
                validate_session(state,int(time.time()*1000))
                if any(state.get(k)!=before.get(k) for k in ("device_id","session_id","generation")): raise Rejected("session_changed")
                after=self._status()
                if any(after.get(k)!=state.get(k) for k in ("device_id","session_id","generation")): raise Rejected("session_changed")
                return state
        raise Rejected("mqtt_prepare_timeout")
    def send_once(self, body, session):
        if self.sent or not self.client: raise Rejected("single_send_only")
        validate_session(session,int(time.time()*1000))
        if body["expires_at_unix_ms"] <= int(time.time()*1000): raise Rejected("expired_before_send")
        self._pump()
        if body["expires_at_unix_ms"] <= int(time.time()*1000): raise Rejected("expired_before_send")
        if self.current_session:
            validate_session(self.current_session,int(time.time()*1000))
            if any(self.current_session.get(k)!=session.get(k) for k in ("device_id","session_id","generation")): raise Rejected("session_changed_before_send")
        self.sent=True
        payload=canonical(body).encode()
        if len(payload)>512: raise Rejected("command_size")
        info=self.client.publish(self.base+"/cmd",payload,qos=1,retain=False)
        if info.rc!=0: raise Rejected("publish_unknown")
        end=time.monotonic()+min(5,max(0,(body["expires_at_unix_ms"]-int(time.time()*1000))/1000))
        while time.monotonic()<end:
            self._pump()
            if time.monotonic()>=end or int(time.time()*1000)>=body["expires_at_unix_ms"]: break
            if self.current_session and any(self.current_session.get(k)!=session.get(k) for k in ("device_id","session_id","generation")): raise Rejected("session_changed_after_send")
            if self.current_session and (self.current_session.get("connected") is not True or self.current_session.get("clock_valid") is not True): raise Rejected("device_became_unavailable")
            while not self.events.empty():
                kind,value=self.events.get_nowait()
                if kind=="result" and correlated(value,body,session): return value
        raise Rejected("result_timeout_no_replay")
    def close(self):
        if self.client:
            try: self.client.disconnect()
            except Exception: pass
            self.client=None
