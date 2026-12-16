"""I5 JSON seam over an injected bounded exchange; no live transport."""
from dataclasses import asdict,replace
import hashlib
import json
import re
import threading
import time
from .agent_adapter import AgentError
from .agents.hermes import strict_json
from .agent_network import CONTRACT,Lease,denied
from .agent_service import CapturedInput,ListenReceipt
from .speech_group_client import PlaybackGroupClient

PATH='/api/auto-session'
STATUS_PATH=PATH+'/status'
MAX_WIRE_BYTES=16384


class AutoWireRemoteRejected(AgentError):
    def __init__(self,error):
        super().__init__('auto_wire_remote_rejected','auto_session')
        self.device_error=error if isinstance(error,str) and error in (
            'auto_wire_request_invalid','auto_binding_required','auto_wake_unverified',
            'auto_wire_response_scope','auto_session_unknown','auto_session_rejected') else 'unknown'


class WireNetwork:
    def __init__(self,resolve_snapshot,is_current,verify_proof,*,mode='blocked',watch=None):
        self.resolve_snapshot,self.is_current,self.verify_proof=resolve_snapshot,is_current,verify_proof
        self.mode=mode
        self.watch_endpoint=watch

    def watch(self,snapshot,cancel):
        self._admit()
        return self.watch_endpoint(snapshot,cancel) if self.watch_endpoint else lambda:None

    def snapshot(self):
        self._admit()
        return self.resolve_snapshot()

    def current(self,snapshot):
        self._admit()
        return self.is_current(snapshot)

    def verify(self,wake,snapshot):
        self._admit()
        return self.verify_proof(wake,snapshot)

    def _admit(self):
        if self.mode!='owned_fixture':denied('auto_real_admission_not_implemented')


class AutoSessionWireDevice:
    def __init__(self,exchange,*,clock=time.monotonic,stop=None,mode='blocked',
                 sleep=time.sleep,current=lambda snapshot:False):
        self.exchange,self.clock,self.sleep,self.current=exchange,clock,sleep,current
        self.stop=stop if stop is not None else threading.Event()
        self.mode=mode;self.opening=None;self.lease=None;self._token=None;self._snapshot=None

    def available(self,wake,snapshot):
        request=hashlib.sha256((wake.wake_id+':available').encode()).hexdigest()
        scope=self._wake_scope(wake,snapshot,request,0)
        return self._call('available',scope,snapshot,wake=asdict(wake))['available']

    def open(self,wake,snapshot,request,epoch):
        scope=self._wake_scope(wake,snapshot,request,epoch)
        self.opening=dict(scope=scope,snapshot=snapshot,released=False)
        self.lease=None;self._token=None
        sent=self.clock()
        result=self._call('open',scope,snapshot,wake=asdict(wake))
        self._token=result.pop('access_token',None)
        self.lease=Lease(wake.wake_id,request,wake.boot_id,epoch,snapshot.key(),
            result['session_id'],result['capture_id'],sent+result['remaining_ms']/1000,
            sent+result['media_remaining_ms']/1000,result['turn'])
        if self.clock()>=min(self.lease.deadline,self.lease.media_deadline):denied('auto_wire_late')
        return self.lease

    def status(self,lease,snapshot):
        scope=self._lease_scope(lease)
        result=self._call('status',scope,snapshot,deadline=lease.media_deadline)
        return dict(contract=CONTRACT,session_id=lease.session_id,capture_id=lease.capture_id,
            boot_id=lease.boot_id,owner_epoch=lease.owner_epoch,endpoint_key=lease.endpoint_key,
            turn=lease.turn,**result)

    def capture(self,lease,snapshot):
        result=self._call('capture',self._lease_scope(lease),snapshot,deadline=lease.deadline)
        return CapturedInput(lease.session_id,lease.capture_id,lease.boot_id,lease.turn,result['status'])

    def listen(self,lease,snapshot,request):
        scope=dict(self._lease_scope(lease),request_id=request)
        result=self._call('listen',scope,snapshot,deadline=lease.deadline)
        self.lease=replace(lease,capture_id=result['capture_id'],turn=result['turn'])
        return ListenReceipt(request,self.lease)

    def release(self,lease,snapshot,request):
        opening=self.opening
        if (opening is None or opening['released'] or opening['snapshot']!=snapshot
                or opening['scope']['request_id']!=request):denied('auto_wire_cleanup_scope')
        opening['released']=True
        scope=self._lease_scope(lease) if lease else opening['scope']
        try:result=self._call('release',scope,snapshot,cleanup=True)
        finally:self._token=None
        return dict(contract=CONTRACT,**opening['scope'],**result)

    def local(self,wake,snapshot,request,epoch):
        scope=self._wake_scope(wake,snapshot,request,epoch)
        result=self._call('local',scope,snapshot,wake=asdict(wake))
        return dict(contract=CONTRACT,**scope,**result)

    def playback(self,grant,authority,snapshot,*,capabilities=None):
        return PlaybackGroupClient(_MediaDialog(self,self.lease,grant,authority,snapshot),
            clock=self.clock,sleep=self.sleep,capabilities=capabilities)

    def _call(self,op,scope,snapshot,*,deadline=None,cleanup=False,**extra):
        if scope['endpoint_key']!=snapshot.key():denied('auto_wire_endpoint_scope')
        self._admit(snapshot,cleanup)
        stop=threading.Event() if cleanup else self.stop
        wire_seconds=6 if op=='media_status' and not cleanup else 3
        end=min(self.clock()+wire_seconds,deadline) if deadline is not None else self.clock()+wire_seconds
        if self.clock()>=end:denied('auto_wire_deadline')
        payload=dict(contract=CONTRACT,op=op,**scope,**extra)
        if self._token is not None:payload['auth_token']=self._token
        raw=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode()
        if len(raw)>MAX_WIRE_BYTES:denied('auto_wire_request_too_large')
        path=STATUS_PATH if op=='status' else PATH
        if op=='media_status':path='/api/dialog/media/status'
        elif op=='media':path='/api/dialog/media'
        try:reply=self.exchange('GET' if op in ('status','media_status') else 'POST',path,raw,end,stop)
        except AgentError:raise
        except Exception:denied('auto_wire_exchange_unknown')
        if stop.is_set():denied('auto_cancelled')
        if self.clock()>=end:denied('auto_wire_late')
        return _response(reply,op,scope)

    def _admit(self,snapshot,cleanup):
        if self.mode!='owned_fixture':denied('auto_real_admission_not_implemented')
        if self._snapshot is None:self._snapshot=snapshot
        elif snapshot!=self._snapshot:denied('auto_wire_endpoint_scope')
        if not cleanup:
            if self.stop.is_set():denied('auto_cancelled')
            if self.current(snapshot) is not True:denied('auto_endpoint_changed_or_expired')

    @staticmethod
    def _wake_scope(wake,snapshot,request,epoch):
        return dict(endpoint_key=snapshot.key(),wake_id=wake.wake_id,boot_id=wake.boot_id,
            request_id=request,owner_epoch=epoch)

    @staticmethod
    def _lease_scope(lease):
        return dict(endpoint_key=lease.endpoint_key,wake_id=lease.wake_id,boot_id=lease.boot_id,
            request_id=lease.request_id,owner_epoch=lease.owner_epoch,session_id=lease.session_id,
            capture_id=lease.capture_id,turn=lease.turn)


class _MediaDialog:
    def __init__(self,device,lease,grant,authority,snapshot):
        if (lease is None or lease.session_id!=grant.dialog_session or lease.capture_id!=grant.capture
                or lease.boot_id!=grant.boot_id or lease.endpoint_key!=snapshot.key()
                or lease.owner_epoch!=grant.scope.owner_epoch):denied('auto_wire_media_scope')
        self.device,self.lease,self.grant,self.authority,self.snapshot=device,lease,grant,authority,snapshot
        self.session_id,self.capture_id=lease.session_id,lease.capture_id
        self.cleanup_end=None

    @property
    def diagnostic(self):
        return getattr(self.device,'diagnostic',{})

    def _http(self,path,payload=None):
        if payload is not None and payload.get('op')=='stop':self.cleanup_end=self.device.clock()+3
        cleanup=self.cleanup_end is not None
        if not cleanup:self.authority()
        media_grant=dict(scope=asdict(self.grant.scope),run_id=self.grant.run_id,
            dialog_session=self.grant.dialog_session,capture=self.grant.capture,boot_id=self.grant.boot_id)
        return self.device._call('media_status' if payload is None else 'media',
            self.device._lease_scope(self.lease),self.snapshot,
            deadline=self.cleanup_end if cleanup else self.grant.deadline,cleanup=cleanup,
            media=payload or {},media_grant=media_grant)


def _response(raw,op,scope):
    if not isinstance(raw,(str,bytes)) or len(raw.encode() if isinstance(raw,str) else raw)>MAX_WIRE_BYTES:
        denied('auto_wire_response_invalid')
    try:value=strict_json(raw)
    except (ValueError,UnicodeError):denied('auto_wire_response_invalid')
    if not isinstance(value,dict) or value.get('contract')!=CONTRACT:
        denied('auto_wire_contract_invalid')
    if value.get('op')!=op:denied('auto_wire_response_scope')
    if any(type(value.get(k)) is not type(v) or value[k]!=v for k,v in scope.items()):
        denied('auto_wire_response_scope')
    expected=set(scope)|{'contract','op'}|({'error'} if 'error' in value else {'result'})
    if 'access_token' in value:expected.add('access_token')
    if set(value)!=expected:denied('auto_wire_response_invalid')
    if 'error' in value:raise AutoWireRemoteRejected(value['error'])
    result=value.get('result')
    if not isinstance(result,dict):denied('auto_wire_response_invalid')
    _result(op,result,scope)
    if 'access_token' in value:
        token=value['access_token']
        if op!='open' or not isinstance(token,str) or not 1<=len(token)<=512 or any(ord(c)<33 or ord(c)>126 for c in token):
            denied('auto_wire_token_invalid')
        result=dict(result,access_token=token)
    return result


def _result(op,value,scope):
    fields={'available':{'available'},'open':{'session_id','capture_id','turn','remaining_ms','media_remaining_ms'},
        'status':{'owner','active','busy','playback_guard'},'capture':{'status'},
        'listen':{'capture_id','turn'},'release':{'status','busy','playback_guard'},'local':{'status'}}
    if op in fields and set(value)!=fields[op]:denied('auto_wire_result_invalid')
    valid=True
    if op=='available':valid=type(value.get('available')) is bool
    elif op=='open':
        valid=(_hex(value.get('session_id')) and _hex(value.get('capture_id'))
            and type(value.get('turn')) is int and value['turn']==1
            and _integer(value.get('remaining_ms'),1,180000)
            and _integer(value.get('media_remaining_ms'),1,240000))
    elif op=='status':
        valid=(value.get('owner') in ('cloud','local')
            and all(type(value.get(k)) is bool for k in ('active','busy','playback_guard')))
    elif op=='capture':valid=value.get('status') in ('ready','silence')
    elif op=='listen':
        valid=(_hex(value.get('capture_id')) and value['capture_id']!=scope['capture_id']
            and type(value.get('turn')) is int and value['turn']==scope['turn']+1
            and not any(k in value for k in ('remaining_ms','media_remaining_ms','deadline','media_deadline')))
    elif op=='release':valid=(value.get('status')=='released' and value.get('busy') is False and value.get('playback_guard') is False)
    elif op=='local':valid=value.get('status')=='local'
    elif op in ('media','media_status'):
        allowed={'continuous_answer','contract','independent_media_lifetime','stop_confirmed','max_segments','segment_bytes',
            'schema','run_id','segments','played_segments',
            'boot_id','group_id','segment_id','index','tts_session','status','pcm_bytes','playback_guard','busy'}
        valid=not set(value)-allowed
    if not valid:denied('auto_wire_result_invalid')


def _hex(value):return isinstance(value,str) and re.fullmatch('[0-9a-f]{32}',value) is not None


def _integer(value,minimum,maximum):return type(value) is int and minimum<=value<=maximum
