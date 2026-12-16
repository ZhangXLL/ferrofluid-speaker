"""Per-installation HA connection and MQTT setup; secrets stay in a DPAPI file."""
import json
import os
from pathlib import Path
import re
import secrets
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .core import Rejected, canonical, strict_json
from .local_settings import _dpapi
from .runtime_paths import data_root


def settings_path():return data_root()/'private/ha-integration.dpapi'


def validate(value):
    keys={'schema','enabled','ha_url','ha_token','mqtt_mode','mqtt_host','mqtt_port','mqtt_username','mqtt_password','mqtt_tls','local_username','local_password'}
    if (not isinstance(value,dict) or set(value)!=keys or type(value['schema']) is not int or value['schema']!=1
            or type(value['enabled']) is not bool or type(value['mqtt_tls']) is not bool
            or type(value['mqtt_port']) is not int or not 1<=value['mqtt_port']<=65535
            or any(not isinstance(value[k],str) or len(value[k])>4096 or any(ord(c)<32 for c in value[k])
                   for k in keys-{'schema','enabled','mqtt_tls','mqtt_port'})):
        raise Rejected('HA_SETTINGS_INVALID')
    url=urlsplit(value['ha_url'])
    if (url.scheme not in ('http','https') or not url.hostname or url.username or url.password
            or url.query or url.fragment or not value['ha_token']
            or not re.fullmatch(r'[A-Za-z0-9._:-]{1,253}',value['mqtt_host'])
            or value['mqtt_mode'] not in ('builtin','external') or not value['mqtt_username'] or not value['mqtt_password']
            or not re.fullmatch(r'ffha-[0-9a-f]{16}',value['local_username'])
            or not re.fullmatch(r'[A-Za-z0-9_-]{40,64}',value['local_password'])):
        raise Rejected('HA_SETTINGS_INVALID')
    return value


def load(path=None,*,unprotect=None):
    path=Path(path) if path else settings_path()
    if not path.exists():return None
    raw=path.read_bytes()
    if len(raw)>32768:raise Rejected('HA_SETTINGS_INVALID')
    decoder=unprotect or (lambda data:_dpapi(data,decrypt=True))
    return validate(strict_json(decoder(raw),16384))


def save(fields,path=None,*,protect=None,unprotect=None):
    path=Path(path) if path else settings_path()
    old=load(path,unprotect=unprotect)
    value=dict(schema=1,local_username=old['local_username'] if old else 'ffha-'+secrets.token_hex(8),
               local_password=old['local_password'] if old else secrets.token_urlsafe(32),**fields)
    for key in ('ha_token','mqtt_password'):
        if not value[key] and old:value[key]=old[key]
    if value['mqtt_mode']=='builtin':
        value.update(mqtt_port=1884,mqtt_username=value['local_username'],mqtt_password=value['local_password'],mqtt_tls=False)
    validate(value)
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+secrets.token_hex(6)+'.tmp')
    try:
        temporary.write_bytes((protect or _dpapi)(canonical(value).encode()))
        os.replace(temporary,path)
    finally:temporary.unlink(missing_ok=True)
    return value


class HAClient:
    def __init__(self,url,token):
        self.url=url.rstrip('/');self.token=token
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self,path,body=None,method=None):
        request=urllib.request.Request(self.url+path,data=canonical(body).encode() if body is not None else None,
            method=method,headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json'})
        try:
            with self.opener.open(request,timeout=8) as response:raw=response.read(1048577)
        except urllib.error.HTTPError as error:raise Rejected('HA_HTTP_'+str(error.code)) from None
        except (OSError,ValueError):raise Rejected('HA_CONNECTION_FAILED') from None
        if len(raw)>1048576:raise Rejected('HA_RESPONSE_TOO_LARGE')
        try:return json.loads(raw)
        except (ValueError,UnicodeError):raise Rejected('HA_RESPONSE_INVALID') from None

    def verify(self):
        config=self.request('/api/config')
        if not isinstance(config,dict) or 'version' not in config:raise Rejected('HA_RESPONSE_INVALID')
        return dict(status='connected',version=config['version'])

    def configure_mqtt(self,settings):
        entries=self.request('/api/config/config_entries/entry')
        if not isinstance(entries,list) or any(not isinstance(e,dict) for e in entries):raise Rejected('HA_RESPONSE_INVALID')
        existing=[e for e in entries if e.get('domain')=='mqtt']
        if existing:raise Rejected('HA_MQTT_ALREADY_CONFIGURED')
        flow=self.request('/api/config/config_entries/flow',dict(handler='mqtt',show_advanced_options=False))
        if flow.get('type')!='form' or flow.get('step_id') not in ('user','broker'):
            raise Rejected('HA_MQTT_FLOW_UNSUPPORTED')
        if settings['mqtt_tls']:raise Rejected('HA_MQTT_TLS_USE_HA_UI')
        result=self.request('/api/config/config_entries/flow/'+flow['flow_id'],dict(
            broker=settings['mqtt_host'],port=settings['mqtt_port'],username=settings['mqtt_username'],
            password=settings['mqtt_password']))
        if result.get('type')!='create_entry':raise Rejected('HA_MQTT_CONFIGURATION_NOT_CONFIRMED')
        return dict(status='mqtt_configured')


def verify_mqtt(value):
    from .ha_ir_bridge import mqtt_client, connect
    client=mqtt_client(value,'ff-ha-check-'+secrets.token_hex(6))
    try:connect(client,value['mqtt_host'],value['mqtt_port'])
    finally:client.disconnect();client.loop_stop()
    return dict(status='mqtt_connected')


def bridge_status(root=None):
    path=Path(root) if root else data_root()/'.agent-runtime/daily-voice'
    try:return json.loads((path/'ha-status.json').read_bytes())
    except (OSError,ValueError):return dict(phase='not_started',buttons=0)


def local_password_file(original,target,settings,tool):
    from .network_broker import _password_file
    _password_file(target,dict(ha=dict(username=settings['local_username'],password=settings['local_password'])),tool)
    hashed=target.read_bytes()
    previous=Path(original).read_bytes()
    if any(line.split(b':',1)[0]==settings['local_username'].encode() for line in previous.splitlines()):
        raise Rejected('HA_LOCAL_ACCOUNT_CONFLICT')
    target.write_bytes(previous.rstrip(b'\r\n')+b'\n'+hashed)
    return target
