"""HA MQTT discovery and single-attempt IR button dispatch via the original device codec."""
import json
from pathlib import Path
import queue
import re
import secrets
import threading
import time

from .core import Rejected,canonical,strict_json,validate_session,correlated
from .personal_hermes import write_json


def mqtt_client(settings,client_id):
    import paho.mqtt.client as mqtt
    client=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,client_id=client_id,clean_session=True,
                       protocol=mqtt.MQTTv311,reconnect_on_failure=False)
    client.username_pw_set(settings['mqtt_username'],settings['mqtt_password'])
    client.max_queued_messages_set(64);client.connect_timeout=4
    if settings['mqtt_tls']:client.tls_set()
    return client


def connect(client,host,port):
    connected=threading.Event();result=[]
    def on_connect(c,u,f,reason,props):result.append(reason==0);connected.set()
    client.on_connect=on_connect
    client.connect(host,port,keepalive=15);client.loop_start()
    if not connected.wait(5) or result!=[True]:raise Rejected('HA_MQTT_CONNECTION_FAILED')


def records_value(records):
    if not isinstance(records,list) or len(records)>16:raise Rejected('HA_IR_DIRECTORY_INVALID')
    ids=set();active=[]
    for row in records:
        if (not isinstance(row,dict) or set(row)!={'id','state','revision','crc','name'}
                or type(row['id']) is not int or not 16<=row['id']<=254 or row['id'] in ids
                or type(row['state']) is not int or row['state'] not in (3,4)
                or type(row['revision']) is not int or not 1<=row['revision']<=0xffffffff
                or type(row['crc']) is not int or not 0<=row['crc']<=0xffffffff
                or not isinstance(row['name'],str) or not 1<=len(row['name'].encode())<=24):
            raise Rejected('HA_IR_DIRECTORY_INVALID')
        ids.add(row['id'])
        if row['state']==4:active.append(dict(row))
    return active


class HAIRBridge:
    def __init__(self,settings,device_id,root,*,wall=lambda:int(time.time()*1000)):
        if not re.fullmatch('[0-9a-f]{12}',device_id):raise Rejected('HA_DEVICE_INVALID')
        self.settings,self.device_id,self.root,self.wall=settings,device_id,Path(root),wall
        self.base='ferrofluid_ha/'+device_id
        self.epoch=secrets.token_hex(16);self.records=[];self.state=None
        self.remote=self.local=None;self.pending=queue.Queue(maxsize=1);self.results=queue.Queue(maxsize=32)
        self.stopping=False;self.remote_ready=False;self.local_ready=False;self.resync=False
        self.last_availability=None;self.last_tick=0;self.last_result=None
        self.catalog_ready=False
        self.error=None;self.phase='starting'
        self.journal=self.root/'ha-discovery.json'
        previous=json.loads(self.journal.read_bytes()) if self.journal.exists() else {}
        self.published=set(previous.get('ids',[])) if previous.get('device_id')==device_id else set()
        status=self.root/'ha-status.json'
        if status.exists():
            previous=json.loads(status.read_bytes())
            if previous.get('device_id')==device_id:self.last_result=previous.get('last_result')
        self.logged_result=canonical(self.last_result)

    def start(self,local_ip,*,local_port=1884,remote_only=False):
        self.root.mkdir(parents=True,exist_ok=True)
        self.remote=mqtt_client(self.settings,'ff-ha-'+secrets.token_hex(8))
        self.remote.will_set(self.base+'/availability','offline',qos=1,retain=True)
        self.remote.on_message=self.remote_message
        connect(self.remote,self.settings['mqtt_host'],self.settings['mqtt_port'])
        self.remote.on_disconnect=lambda *args:self.disconnected('ha_mqtt_disconnected')
        self.remote.subscribe([(self.base+'/press',0),('homeassistant/status',0)])
        self.remote_ready=True
        if remote_only:return
        local=dict(mqtt_username=self.settings['local_username'],mqtt_password=self.settings['local_password'],mqtt_tls=False)
        self.local=mqtt_client(local,'ff-ir-'+secrets.token_hex(8))
        self.local.on_message=self.local_message
        connect(self.local,local_ip,local_port)
        self.local.on_disconnect=lambda *args:self.disconnected('device_mqtt_disconnected')
        self.local.subscribe([('ferrofluid/'+self.device_id+'/state',1),('ferrofluid/'+self.device_id+'/result',1)])
        self.local_ready=True;self.phase='connected';self.resync=True;self.write_status()

    def disconnected(self,error):
        if self.stopping:return
        self.error=error;self.remote_ready=False;self.local_ready=False

    def remote_message(self,client,userdata,message):
        if message.topic=='homeassistant/status':
            if message.payload==b'online':self.resync=True
            return
        if message.topic!=self.base+'/press' or message.retain or self.stopping:return
        try:
            value=strict_json(message.payload,512)
            if (not isinstance(value,dict) or set(value)!={'epoch','id','revision','crc'}
                    or any(type(value[k]) is not int for k in ('id','revision','crc'))
                    or value['epoch']!=self.epoch or not any(all(value[k]==row[k] for k in ('id','revision','crc')) for row in self.records)):
                raise Rejected('HA_BUTTON_STALE')
            self.pending.put_nowait((dict(value),self.wall(),secrets.token_hex(16)))
        except (ValueError,queue.Full):self.error='HA_BUTTON_REJECTED_OR_BUSY'

    def local_message(self,client,userdata,message):
        try:
            value=strict_json(message.payload,4096)
            if message.topic.endswith('/state'):
                if isinstance(value,dict) and value.get('device_id')==self.device_id:self.state=value
            elif not message.retain:self.results.put_nowait(value)
        except (ValueError,queue.Full):pass

    def config_topic(self,ident):return 'homeassistant/button/ferrofluid_'+self.device_id+'/ir_'+str(ident)+'/config'

    def publish(self,topic,payload,*,retain=True):
        info=self.remote.publish(topic,payload,qos=1,retain=retain)
        info.wait_for_publish(timeout=3)
        if info.rc or not info.is_published():raise Rejected('HA_DISCOVERY_PUBLISH_UNKNOWN')

    def synchronize(self,records):
        records=records_value(records)
        ids={r['id'] for r in records}
        # Journal the union first so interrupted discovery can still remove old entries.
        write_json(self.journal,dict(device_id=self.device_id,ids=sorted(self.published|ids)))
        for ident in sorted(self.published-ids):self.publish(self.config_topic(ident),'')
        for row in records:
            unique='ferrofluid_'+self.device_id+'_ir_'+str(row['id'])
            payload=dict(epoch=self.epoch,**{k:row[k] for k in ('id','revision','crc')})
            config=dict(name=row['name'],unique_id=unique,command_topic=self.base+'/press',
                payload_press=canonical(payload),qos=0,retain=False,
                availability_topic=self.base+'/availability',icon='mdi:remote',
                device=dict(identifiers=['ferrofluid_'+self.device_id],name='磁流体互联音响',
                            manufacturer='磁流体音响项目',model='ESP32-S3 + WROOM'))
            self.publish(self.config_topic(row['id']),canonical(config))
        self.records=records;self.published=ids;self.resync=False;self.catalog_ready=True
        write_json(self.journal,dict(device_id=self.device_id,ids=sorted(ids)))
        self.error=None;self.write_status()

    def tick(self,*,busy=False):
        now=self.wall()
        if self.resync and self.remote_ready and self.catalog_ready:self.synchronize(self.records)
        available=False
        try:
            validate_session(self.state,now)
            available=self.catalog_ready and self.remote_ready and self.local_ready and not busy and self.state['device_id']==self.device_id
        except Rejected:pass
        label='online' if available else 'offline'
        if self.remote_ready and (label!=self.last_availability or now-self.last_tick>5000):
            self.publish(self.base+'/availability',label);self.last_availability=label;self.last_tick=now
            self.phase='ready' if available else 'voice_busy' if busy else 'waiting_device'
            self.write_status()
        try:item=self.pending.get_nowait()
        except queue.Empty:item=None
        if item:
            value,received,request_id=item
            if not available or not 0<=now-received<3000:
                self.last_result=dict(request_id=request_id,status='rejected',reason='HA_DEVICE_BUSY_OFFLINE_OR_EXPIRED')
            else:self.execute(value,request_id,received)
            self.write_status()

    def execute(self,value,request_id,received):
        # Consume the in-memory press before the only publish. Never replay it on restart.
        state=dict(self.state);validate_session(state,self.wall())
        if not any(all(value[k]==row[k] for k in ('id','revision','crc')) for row in self.records):
            self.last_result=dict(status='rejected',reason='HA_BUTTON_STALE');return
        body=dict(schema=1,request_id='ha-'+request_id,target='ir_'+str(value['id']),action='toggle',
                  session_id=state['session_id'],expires_at_unix_ms=min(received+5000,self.wall()+5000),
                  args=dict(ir_revision=value['revision'],ir_crc=value['crc']))
        self.last_result=dict(request_id=body['request_id'],status='attempted',target=body['target'])
        self.write_status()
        # The installed device accepts command frames only at QoS 1. A duplicate
        # frame keeps this request_id; the original dispatcher deduplicates it.
        # This client never reconnects or replays an unconfirmed command.
        info=self.local.publish('ferrofluid/'+self.device_id+'/cmd',canonical(body),qos=1,retain=False)
        if info.rc:self.last_result.update(status='unknown',reason='publish_unknown_no_replay');return
        end=time.monotonic()+max(0,(body['expires_at_unix_ms']-self.wall())/1000)
        while time.monotonic()<end and not self.stopping:
            try:result=self.results.get(timeout=.1)
            except queue.Empty:continue
            if correlated(result,body,state):self.last_result=result;return
        self.last_result.update(status='unknown',reason='result_timeout_no_replay')

    def write_status(self):
        result=canonical(self.last_result)
        if self.last_result is not None and result!=self.logged_result:
            with (self.root/'ha-commands.jsonl').open('a',encoding='utf-8') as stream:
                stream.write(canonical(dict(device_id=self.device_id,updated_unix_ms=self.wall(),result=self.last_result))+'\n')
            self.logged_result=result
        write_json(self.root/'ha-status.json',dict(phase=self.phase,error=self.error,buttons=len(self.records),
            availability=self.last_availability,mqtt_host=self.settings['mqtt_host'],mqtt_port=self.settings['mqtt_port'],
            device_id=self.device_id,last_result=self.last_result,updated_unix_ms=self.wall(),production_accepted=False))

    def close(self,*,remove=False):
        self.stopping=True
        try:
            if self.remote is not None:
                if self.remote.is_connected():
                    self.publish(self.base+'/availability','offline')
                    self.last_availability='offline'
                    if remove:
                        for ident in sorted(self.published):self.publish(self.config_topic(ident),'')
                        write_json(self.journal,dict(device_id=self.device_id,ids=[]))
                elif remove:raise Rejected('HA_REMOVE_REQUIRES_CONNECTION')
        finally:
            if self.remote is not None:self.remote.disconnect();self.remote.loop_stop()
            if self.local is not None:self.local.disconnect();self.local.loop_stop()
            self.phase='stopped';self.write_status()
