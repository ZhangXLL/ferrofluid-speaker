"""I5 owned device/network/ASR ports. No hardware or service constructors.

The device state machine is a protocol stub, not firmware authentication.
All authenticated network evidence below is invented inside the fixture.
"""
from dataclasses import replace
import hashlib
from pathlib import Path
from types import SimpleNamespace
from .agent_adapter import Event
from .agent_network import CONTRACT,EndpointSnapshot,Wake,Lease,denied
from .agent_service import AgentService,CapturedInput,Transcript,ListenReceipt
from .session_owner import SessionOwner
from .speech_fixture import FakeClock,FakePlayback,LONG_ANSWER


class FixtureNetwork:
    mode='owned_fixture'
    def __init__(self,clock):
        self.clock=clock;self.authenticated=True;self.bound=True
        self.value=EndpointSnapshot('aabbccddeeff','1'*32,'https://fixture.invalid','fixture-interface',
            1,1,1,'fixture_trust',self.wall()+600000)
        self.proofs=set()
    def wall(self):return 1793232000000+int(self.clock()*1000)
    def snapshot(self):return self.value
    def current(self,value):return self.bound and value==self.value
    def verify(self,wake,value):return self.authenticated and wake in self.proofs and self.current(value)
    def wake(self,sequence=1,boot='2'*32):
        wake=Wake(self.value.device_id,self.value.host_id,f'{sequence:032x}',boot,sequence,self.value.key(),self.wall(),self.wall()+3000)
        self.proofs.add(wake);return wake


class FixtureSessionDevice:
    mode='owned_fixture'
    def __init__(self,clock,*,scenario='normal'):
        self.clock=clock;self.scenario=scenario;self.calls=[];self.lease=None
        self.active=False;self.busy=False;self.guard=False;self.released=False
        self.captured=set();self.playbacks=[];self.hooks={};self.resource_ready=True;self.boot_id='2'*32
    def _call(self,name):
        self.calls.append(name)
        if name in self.hooks:self.hooks[name]()
    def available(self,wake,snapshot):
        self._call('available');return self.resource_ready and wake.boot_id==self.boot_id and not self.active and not self.busy and not self.guard
    def open(self,wake,snapshot,request,epoch):
        self._call('open')
        if self.active or self.busy or self.guard:denied('fixture_device_busy')
        self.active=True;self.released=False;self.wake=wake;self.request=request;self.epoch=epoch;self.endpoint=snapshot.key()
        session=hashlib.sha256((wake.wake_id+'session').encode()).hexdigest()[:32]
        capture=hashlib.sha256((wake.wake_id+'capture').encode()).hexdigest()[:32]
        self.lease=Lease(wake.wake_id,request,wake.boot_id,epoch,snapshot.key(),session,capture,self.clock()+120,self.clock()+240)
        if self.scenario=='open_unknown':raise TimeoutError('owned fixture')
        return self.lease
    def status(self,lease,snapshot):
        self._call('status')
        if self.scenario=='status_unknown':return {}
        return dict(contract=CONTRACT,session_id=self.lease.session_id,capture_id=self.lease.capture_id,
            boot_id=self.boot_id,owner_epoch=self.epoch,owner='cloud',active=self.active,
            endpoint_key=self.endpoint,turn=self.lease.turn,busy=self.busy,playback_guard=self.guard)
    def capture(self,lease,snapshot):
        self._call('capture')
        if self.busy or self.guard or lease.capture_id in self.captured:denied('fixture_capture_not_admitted')
        self.captured.add(lease.capture_id)
        capture=CapturedInput(lease.session_id,lease.capture_id,lease.boot_id,lease.turn,
            'silence' if self.scenario=='silence' else 'ready')
        if self.scenario=='foreign_capture':capture=replace(capture,capture_id='f'*32)
        return capture
    def playback(self,grant,authority,snapshot):
        self._call('playback')
        playback=FakePlayback(SimpleNamespace(grant=grant),self.clock,
            {'media_unknown':'late','guard':'guard','overflow':'overflow'}.get(self.scenario,'normal'))
        outer=self
        old_begin,old_finish,old_stop=playback.begin,playback.finish,playback.stop
        def begin(*args):
            outer.busy=True;outer.guard=True
            return old_begin(*args)
        def finish(*args):
            result=old_finish(*args);outer.busy=False;outer.guard=False;return result
        def stop(*args):
            result=old_stop(*args);outer.busy=result['busy'];outer.guard=result['playback_guard'];return result
        playback.begin=begin;playback.finish=finish;playback.stop=stop
        if self.scenario=='cancel_media':playback.on_submit=self.hooks.get('cancel_media')
        self.playbacks.append(playback);return playback
    def listen(self,lease,snapshot,request):
        self._call('listen')
        if self.busy or self.guard or not self.clock()<lease.deadline:denied('fixture_listen_not_admitted')
        capture=hashlib.sha256((lease.session_id+str(lease.turn+1)).encode()).hexdigest()[:32]
        self.lease=replace(lease,capture_id=capture,turn=lease.turn+1)
        if self.scenario=='reused_capture':self.lease=replace(self.lease,capture_id=lease.capture_id)
        return ListenReceipt('foreign_request' if self.scenario=='late_listen' else request,self.lease)
    def release(self,lease,snapshot,request):
        self._call('release')
        if self.scenario=='release_unknown':raise TimeoutError('owned fixture')
        self.active=False;self.released=True
        return dict(contract=CONTRACT,wake_id=self.wake.wake_id,request_id=request,boot_id=self.wake.boot_id,
            owner_epoch=self.epoch,endpoint_key=self.endpoint,status='released',busy=self.busy,playback_guard=self.guard)
    def local(self,wake,snapshot,request,epoch):
        self._call('local')
        return dict(contract=CONTRACT,status='local',wake_id=wake.wake_id,request_id=request,boot_id=wake.boot_id,
            owner_epoch=epoch,endpoint_key=snapshot.key())
    def sleep(self,seconds):self.clock.sleep(seconds)


class FixtureASR:
    mode='owned_fixture'
    def __init__(self,*,follow=0):self.calls=[];self.follow=follow;self.hook=None
    def transcribe(self,capture,*,deadline,stop):
        self.calls.append(capture)
        if self.hook:self.hook()
        return Transcript(capture.capture_id,'第'+str(capture.turn)+'轮离线输入',capture.turn<=self.follow)


class FixtureSessionAgent:
    """Service unit port only. Native integration uses actual Hermes AIAgent."""
    mode='owned_fixture'
    def __init__(self):self.hosts=[];self.available=True;self.hook=None;self.cancelled=False
    def ready(self):return self.available
    def run(self,host,budget,stop):
        self.hosts.append(host)
        if self.hook:self.hook()
        return Event('completed','fixture_run_'+str(host.sequence),dict(text=LONG_ANSWER,truncated=False,model_requests=1,tool_calls=0))
    def cancel(self):self.cancelled=True


class FixtureSource:
    mode='owned_fixture'
    def __init__(self,events=()):self.events=list(events);self.polls=0
    def poll(self,*,timeout,stop):
        self.polls+=1
        return self.events.pop(0) if self.events else None


class SessionFixture:
    def __init__(self,root,*,scenario='normal',follow=0,clock=None,**kwargs):
        self.root=Path(root);self.clock=clock or FakeClock();self.network=FixtureNetwork(self.clock)
        self.owner=SessionOwner(self.root/'owner.db');self.device=FixtureSessionDevice(self.clock,scenario=scenario)
        self.asr=FixtureASR(follow=follow);self.agent=FixtureSessionAgent()
        try:
            self.service=AgentService(self.owner,self.network,self.device,self.asr,self.agent,
                media_ledger=str(self.root/'ledger.db'),clock=self.clock,wall=self.network.wall,**kwargs)
        except Exception:self.owner.close();raise
        self.device.hooks['cancel_media']=self.service.cancel
    def run(self,sequence=1):return self.service.handle(self.network.wake(sequence))
    def close(self):self.owner.close()
