"""I5 bounded daemon core; ports are explicit, production admission is closed.

    trusted wake -> durable owner -> authenticated lease -> ASR -> true Agent
    -> I3 SpeechQueue -> correlated played/guard -> bounded listen or release.

No serial/Broker/discovery/HTTP/provider constructors or auto service startup.
"""
from dataclasses import dataclass
import secrets
import threading
import time
from .agent_adapter import AgentError,Scope,Budget,Event
from .agent_bridge import HostTurn
from .agent_network import CONTRACT,EndpointSnapshot,Wake,Lease,denied,hexid
from .speech_queue import SpeechQueue,SpeechBudget,MediaGrant
from .speech_render import from_completed


@dataclass(frozen=True)
class ServiceBudget:
    max_turns:int=5
    session_seconds:int=150
    turn_seconds:int=50
    poll_seconds:int=1
    source_polls:int=256
    wakes:int=32
    def __post_init__(self):
        for name,limits in {'max_turns':(1,5),'session_seconds':(1,150),'turn_seconds':(1,50),
                'poll_seconds':(1,1),'source_polls':(1,4096),'wakes':(1,128)}.items():
            if type(getattr(self,name)) is not int or not limits[0]<=getattr(self,name)<=limits[1]:denied('auto_budget_invalid')


@dataclass(frozen=True)
class CapturedInput:
    session_id:str
    capture_id:str
    boot_id:str
    turn:int
    status:str='ready'
    def validate(self,lease):
        if (self.session_id!=lease.session_id or self.capture_id!=lease.capture_id or self.boot_id!=lease.boot_id
                or type(self.turn) is not int or self.turn!=lease.turn or self.status not in ('ready','silence')):denied('auto_capture_binding_invalid')


@dataclass(frozen=True)
class Transcript:
    capture_id:str
    text:str
    continue_listening:bool=False
    # continue flag must come from trusted host policy, never Agent final text.
    def validate(self,capture):
        if self.capture_id!=capture.capture_id or not isinstance(self.text,str) or not self.text.strip() or len(self.text.encode())>8192 or any(ord(c)<32 for c in self.text) or type(self.continue_listening) is not bool:denied('auto_asr_result_invalid')


@dataclass(frozen=True)
class ListenReceipt:
    request_id:str
    lease:Lease


class AgentService:
    def __init__(self,owner,network,device,asr,agent,*,media_ledger,
                 gateway_id='project_gateway',household='project_household',budget=ServiceBudget(),
                 agent_budget=Budget(),speech_budget=SpeechBudget(),clock=time.monotonic,
                 wall=lambda:int(time.time()*1000)):
        # No true-by-default trusted mocks accidentally becoming live wiring.
        if any(getattr(x,'mode',None)!='owned_fixture' for x in (network,device,asr,agent)):
            denied('auto_real_admission_not_implemented')
        from .agent_adapter import bounded_id
        bounded_id(gateway_id);bounded_id(household)
        if not isinstance(budget,ServiceBudget) or not isinstance(agent_budget,Budget) or not isinstance(speech_budget,SpeechBudget):denied('auto_budget_invalid')
        if (agent_budget.model_requests>3 or agent_budget.tool_calls>2 or agent_budget.wall_seconds>45
                or agent_budget.output_bytes>16384 or agent_budget.output_tokens>2048 or agent_budget.events>256):denied('auto_budget_invalid')
        self.owner,self.network,self.device,self.asr,self.agent=owner,network,device,asr,agent
        self.media_ledger,self.gateway_id,self.household=media_ledger,gateway_id,household
        self.budget,self.agent_budget,self.speech_budget=budget,agent_budget,speech_budget
        self.clock,self.wall=clock,wall;self.stop=threading.Event();self.gate=threading.RLock()
        self.active=None;self.queue=None;self.cancel_failed=False

    def _dispatch(self,method,*args,**kwargs):
        # Linearize a single-attempt permit with stop, without holding a lock
        # across I/O. A call already admitted at stop can be ambiguous, never
        # retried. Production ports must enforce their own bounded deadline.
        with self.gate:
            if self.stop.is_set():denied('auto_cancelled')
        return method(*args,**kwargs)

    def cancel(self):
        # Lifetime stop: cannot restart this instance or replay its wake claims.
        with self.gate:
            self.stop.set();queue=self.queue
        if queue:queue.cancel()
        try:self.agent.cancel()
        except Exception:self.cancel_failed=True

    def _check(self,snapshot,wake,lease=None,*,media=False):
        if self.stop.is_set():denied('auto_cancelled')
        current=self.network.snapshot()
        if not isinstance(current,EndpointSnapshot) or current!=snapshot or self.wall()>=snapshot.expires_unix_ms:denied('auto_endpoint_changed_or_expired')
        if self.network.current(snapshot) is not True:denied('auto_binding_revoked')
        if lease:
            if self.clock()>=(lease.media_deadline if media else min(lease.deadline,self.session_end)):denied('auto_lease_expired')
            value=self.device.status(lease,snapshot)
            if (not isinstance(value,dict) or value.get('contract')!=CONTRACT or value.get('session_id')!=lease.session_id
                    or value.get('capture_id')!=lease.capture_id or value.get('boot_id')!=wake.boot_id
                    or type(value.get('owner_epoch')) is not int or value['owner_epoch']!=self.owner.epoch
                    or value.get('owner')!='cloud' or value.get('active') is not True
                    or type(value.get('turn')) is not int or value['turn']!=lease.turn
                    or value.get('endpoint_key')!=snapshot.key() or type(value.get('busy')) is not bool
                    or type(value.get('playback_guard')) is not bool):denied('auto_owner_status_unverified')
            if not media and (value['busy'] or value['playback_guard']):denied('auto_playback_blocks_capture')
            return value

    def _finish(self,wake,lease,snapshot,request,*,uncertain=False):
        state=self.owner.state(wake.wake_id)
        if state['state']=='unknown':return False
        self.owner.transition(wake.wake_id,'closing')
        try:
            # Even after cancel/revoke, only the same authenticated endpoint may
            # accept a single cleanup. Never reconnect to a newly found address.
            reply=self.device.release(lease,snapshot,request)
            valid=(isinstance(reply,dict) and reply.get('contract')==CONTRACT and reply.get('wake_id')==wake.wake_id
                and reply.get('request_id')==request and reply.get('boot_id')==wake.boot_id
                and reply.get('owner_epoch')==self.owner.epoch and type(reply.get('owner_epoch')) is int
                and reply.get('endpoint_key')==snapshot.key() and reply.get('status')=='released'
                and reply.get('busy') is False and reply.get('playback_guard') is False)
        except Exception:valid=False
        self.owner.transition(wake.wake_id,'closed' if valid and not uncertain and not self.cancel_failed else 'unknown')
        return valid and not uncertain and not self.cancel_failed

    def handle(self,wake):
        with self.gate:
            if self.active is not None:denied('auto_service_busy')
            if self.stop.is_set():denied('auto_service_stopped')
            self.active=wake
        claimed=False;lease=None;snapshot=None;request=None;turns=[];status='rejected';reason=None
        unwatch=None
        try:
            if not isinstance(wake,Wake):denied('auto_wake_invalid')
            snapshot=self.network.snapshot()
            if not isinstance(snapshot,EndpointSnapshot):denied('auto_trusted_endpoint_required')
            wake.validate(snapshot,self.wall())
            # Signature/channel evidence belongs to a trusted port; event fields
            # alone are not authentication. No claim/local dispatch before proof.
            if self.network.verify(wake,snapshot) is not True:denied('auto_wake_authentication_failed')
            self._check(snapshot,wake)
            if hasattr(self.network,'watch'):unwatch=self.network.watch(snapshot,self.cancel)
            if self.device.available(wake,snapshot) is not True:denied('auto_device_resource_busy')
            owner='cloud' if self.agent.ready() is True else 'local'
            request=self.owner.claim(wake,owner);claimed=True
            self._check(snapshot,wake)
            wake.validate(snapshot,self.wall())  # readiness must not age a wake into an arm
            if owner=='local':
                # Correlated device arbitration receipt only, never execute a
                # cloud-owned utterance through local capability after failure.
                reply=self._dispatch(self.device.local,wake,snapshot,request,self.owner.epoch)
                if (not isinstance(reply,dict) or reply.get('contract')!=CONTRACT or reply.get('status')!='local' or reply.get('wake_id')!=wake.wake_id
                        or reply.get('request_id')!=request or reply.get('boot_id')!=wake.boot_id
                        or reply.get('endpoint_key')!=snapshot.key() or type(reply.get('owner_epoch')) is not int
                        or reply['owner_epoch']!=self.owner.epoch):denied('auto_local_ack_unknown')
                self._check(snapshot,wake)
                self.owner.settle_local(wake.wake_id,True)
                status='local';return self._result(status,None,turns,wake)
            self.session_end=self.clock()+self.budget.session_seconds
            # Opening attempt consumed durably before physical dispatch. A lost
            # response never calls open again, console arm, another Agent/local.
            lease=self._dispatch(self.device.open,wake,snapshot,request,self.owner.epoch)
            if not isinstance(lease,Lease):denied('auto_lease_response_invalid')
            lease.validate(wake,request,self.owner.epoch,snapshot,self.clock)
            self.owner.transition(wake.wake_id,'capturing')
            captures=set()
            for index in range(self.budget.max_turns):
                value=self._check(snapshot,wake,lease)
                if value['busy'] or value['playback_guard']:denied('auto_playback_blocks_capture')
                if lease.capture_id in captures:denied('auto_capture_reused')
                captures.add(lease.capture_id)
                capture=self._dispatch(self.device.capture,lease,snapshot)
                if not isinstance(capture,CapturedInput):denied('auto_capture_invalid')
                capture.validate(lease);self._check(snapshot,wake,lease)
                self.owner.claim_capture(wake,capture)
                if capture.status=='silence':status='silence';break
                self.owner.transition(wake.wake_id,'thinking')
                # The durable claim plus captured-input state precedes paid ASR.
                turn_deadline=min(lease.deadline,self.session_end,self.clock()+self.budget.turn_seconds)
                text=self._dispatch(self.asr.transcribe,capture,deadline=turn_deadline,stop=self.stop)
                if not isinstance(text,Transcript):denied('auto_asr_result_invalid')
                text.validate(capture);self._check(snapshot,wake,lease)
                if self.clock()>=turn_deadline:denied('auto_turn_deadline')
                scope=Scope(wake.device_id,self.gateway_id,self.household,'anonymous',wake.wake_id,
                    'turn_'+str(lease.turn),self.owner.epoch)
                host=HostTurn(scope,lease.turn,text.text,'voice',lease.session_id,lease.capture_id,
                    turn_deadline,execute=False)
                final=self._dispatch(self.agent.run,host,self.agent_budget,self.stop)
                if not isinstance(final,Event) or final.kind!='completed':denied('auto_agent_not_completed')
                answer=from_completed(final)  # preserves full text; I3 authoritative device facts.
                self.owner.transition(wake.wake_id,'playing')
                turn_result=dict(turn=lease.turn,run_id=final.run_id,text=answer.original,truncated=False,
                    full_text_chars=len(answer.original),source_sha256=answer.source_sha256,
                    model_requests=final.data.get('model_requests'),tool_calls=final.data.get('tool_calls'))
                turns.append(turn_result)
                self._check(snapshot,wake,lease,media=True)
                grant=MediaGrant(scope,final.run_id,lease.session_id,lease.capture_id,wake.boot_id,lease.media_deadline)
                def authority():
                    self._check(snapshot,wake,lease,media=True)
                    return dict(scope=scope.key(),run_id=final.run_id,dialog_session=lease.session_id,
                        capture=lease.capture_id,boot_id=wake.boot_id,owner_epoch=self.owner.epoch,
                        owner='cloud',media_allowed=True,listen_allowed=self.clock()<min(lease.deadline,self.session_end))
                with self.gate:
                    if self.stop.is_set():denied('auto_cancelled')
                    self.queue=SpeechQueue(self.media_ledger,clock=self.clock,sleep=self.device.sleep)
                playback=self.device.playback(grant,authority,snapshot)
                media=self.queue.play(answer,grant,authority,playback,self.speech_budget)
                turn_result['media']=media
                if media['status']!='completed':
                    status=media['status'];reason=media['reason'];break
                self._check(snapshot,wake,lease,media=True)
                if not text.continue_listening:status='completed';break
                if index+1==self.budget.max_turns:status='limit_reached';reason='auto_turn_budget';break
                if self.clock()>=min(lease.deadline,self.session_end):
                    status='completed';reason='auto_listen_lease_expired';break
                # Independent media deadline NEVER extends action/listen lease.
                value=self._check(snapshot,wake,lease)
                if value['busy'] or value['playback_guard'] or not media['can_listen']:denied('auto_guard_before_listen')
                self.owner.transition(wake.wake_id,'listening')
                request_listen='listen_'+secrets.token_hex(12)
                receipt=self._dispatch(self.device.listen,lease,snapshot,request_listen)
                if not isinstance(receipt,ListenReceipt) or receipt.request_id!=request_listen:denied('auto_listen_unverified')
                next_lease=receipt.lease
                if (not isinstance(next_lease,Lease) or next_lease.session_id!=lease.session_id or next_lease.boot_id!=lease.boot_id
                        or next_lease.wake_id!=lease.wake_id or type(next_lease.owner_epoch) is not int or next_lease.owner_epoch!=lease.owner_epoch
                        or next_lease.endpoint_key!=lease.endpoint_key or next_lease.request_id!=lease.request_id
                        or type(next_lease.turn) is not int or next_lease.turn!=lease.turn+1
                        or next_lease.capture_id in captures or next_lease.deadline!=lease.deadline
                        or next_lease.media_deadline!=lease.media_deadline):denied('auto_listen_unverified')
                hexid(next_lease.capture_id);lease=next_lease
                self.owner.transition(wake.wake_id,'capturing')
            if status=='rejected' and reason is None:status='limit_reached';reason='auto_turn_budget'
        except Exception as exc:
            status='cancelled' if isinstance(exc,AgentError) and exc.code=='auto_cancelled' else 'unknown' if claimed else 'rejected'
            reason=exc.code if isinstance(exc,AgentError) else 'auto_port_failed_no_retry'
        finally:
            if unwatch is not None:unwatch()
            if claimed and self.owner.state(wake.wake_id)==dict(owner='local',state='local_pending',epoch=self.owner.epoch):
                self.owner.settle_local(wake.wake_id,False)
            if claimed and self.owner.state(wake.wake_id)['owner']=='cloud':
                # No valid lease still has a single release-by-wake cleanup;
                # opening ambiguity remains unknown even if cleanup is reported.
                uncertain=lease is None or status=='unknown' or status=='rejected'
                released=self._finish(wake,lease,snapshot,request,uncertain=uncertain)
                if not released:status='unknown'
            with self.gate:self.active=None;self.queue=None
        return self._result(status,reason,turns,wake)

    def _result(self,status,reason,turns,wake):
        result=dict(status=status,reason=reason,turns=turns,retryable=False,
            owner=self.owner.state(wake.wake_id) if isinstance(wake,Wake) else None,
            real_agent_calls=0,real_asr_calls=0,real_tts_calls=0,device_actions=0,
            production_accepted=False)
        return result

    def serve(self,source):
        if getattr(source,'mode',None)!='owned_fixture':denied('auto_event_source_not_admitted')
        count=0;results=[];poll=-1
        for poll in range(self.budget.source_polls):
            if self.stop.is_set():break
            wake=source.poll(timeout=self.budget.poll_seconds,stop=self.stop)
            if wake is None:continue
            if count>=self.budget.wakes:denied('auto_wake_budget')
            count+=1;results.append(self.handle(wake))
        return dict(status='stopped' if self.stop.is_set() else 'limit_reached',wakes=count,polls=poll+1,results=results)
