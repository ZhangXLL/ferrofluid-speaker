"""Explicit bound PCM -> one Xunfei ASR -> one native Hermes text turn.

The existing capture owner still owns download, wiping and release. No device
tools, playback, listen, retries or admission changes are introduced here.
"""
import asyncio
import hashlib
import threading
import time

from .agent_adapter import AgentError, Scope
from .agent_bridge import HostTurn
from .agent_supervisor import Supervisor, encoded, supervised_service, validate_history
from .agents.hermes import HermesAdapter, LoopbackHTTP
from .asr import redact
from .hermes_acceptance import BUDGET, MODEL, CandidateProvider, ProcessHTTPS, RehearsalTransport
from .network_capture import BoundCaptureCandidate


class VoiceTextSupervisor(Supervisor):
    def __init__(self,runtime,provider,host,current,*,database,profile,history=None):
        if (type(provider) is not CandidateProvider or runtime.model!=MODEL
                or type(provider.transport) not in (ProcessHTTPS,RehearsalTransport)
                or host.origin!='voice' or host.execute):
            raise AgentError('voice_text_assembly_invalid','config')
        self.host,self.current,self.admitted=host,current,False
        self.prior_history=history or []
        validate_history(self.prior_history)
        super().__init__(runtime,provider,database=database,profile=profile,batch_limit=1,tools=False)

    def _work(self,control,session,text,history):
        return super()._work(control,session,text,history or self.prior_history)

    def _provider_admitted(self):return type(self.provider) is CandidateProvider

    def _system(self):
        return ('你是磁流体音响的通用助手。自然中文回答，完整保留回答。输入来自用户语音转写。'
                '本轮仅回答文字，没有工具、设备状态或执行权限，不声称已执行设备操作。')

    def _admit(self,body,budget):
        s=self.host.scope
        if (self.admitted or not self.current() or time.monotonic()>=self.host.deadline
                or budget!=BUDGET or body['session_id']!=s.key() or body['input']!=self.host.text
                or body['ferrofluid']['turn_id']!=s.turn
                or body['ferrofluid']['memory_scope']!=s.key(memory=True)):
            raise AgentError('voice_text_scope_or_budget_denied','admission')
        self.admitted=True
        if len(encoded(self.prior_history+[dict(role='user',content=body['input'])]))>65536:
            raise AgentError('history_capacity_exceeded','history')

    def _created(self,control,body):
        control.deadline=min(control.deadline,self.host.deadline)

    def _dispatch(self,control,item):
        if not self.current():control.fail('voice_text_scope_expired')
        return super()._dispatch(control,item)

    def _validate_final(self,control,output):
        if not self.current():control.fail('voice_text_scope_expired')


class VoiceTextTurn:
    def __init__(self,asr,runtime,transport,*,database,profile,history_provider=None):
        self.asr,self.runtime,self.transport=asr,runtime,transport
        self.database,self.profile=database,profile
        self.history_provider=history_provider
        self.completed_history=None
        self.used=False
        self.diagnostic=dict(asr_calls=0,agent_calls=0,model_requests=0,tool_calls=0,
                             stage='waiting_pcm',worker_exit_confirmed=None,provider_exit_confirmed=None)

    async def _recognize(self,pcm,stop,deadline):
        live=getattr(self,'live_asr',None)
        task=asyncio.create_task(live.result() if live is not None else self.asr.recognize(pcm))
        try:
            while True:
                if stop.is_set() or time.monotonic()>=deadline:
                    raise AgentError('voice_text_cancelled_or_expired','asr',submitted='unknown')
                done,_=await asyncio.wait((task,),timeout=.05)
                if done:return await task
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)

    def run(self,wake,lease,owner_epoch,pcm,stop,current):
        if self.used:raise AgentError('voice_text_already_used','admission')
        self.used=True
        if stop.is_set() or not current():raise AgentError('voice_text_scope_expired','admission')
        self.diagnostic.update(stage='asr',asr_calls=1)
        started=time.monotonic()
        try:
            text=asyncio.run(self._recognize(pcm,stop,min(lease.deadline,time.monotonic()+21)))
        finally:
            self.diagnostic['asr_transport']=dict(self.asr.diagnostic)
            self.diagnostic['asr_ms']=round((time.monotonic()-started)*1000)
        # Validates the ASR text boundary; the full transcript goes only to the
        # private native history. Public capture diagnostics show redacted text.
        public_text=redact(text)
        if stop.is_set() or not current():raise AgentError('voice_text_scope_expired','admission')
        scope=Scope(wake.device_id,wake.host_id,'ferrofluid-local','anonymous',wake.wake_id,'turn_1',owner_epoch)
        host=HostTurn(scope,lease.turn,text,'voice',lease.session_id,lease.capture_id,
                      min(lease.deadline,time.monotonic()+BUDGET.wall_seconds))
        supervisor=VoiceTextSupervisor(self.runtime,CandidateProvider(self.transport),host,
            lambda:not stop.is_set() and current(),database=self.database,profile=self.profile,
            history=self.history_provider() if self.history_provider else None)
        self.diagnostic.update(stage='agent',transcript_redacted=public_text)
        finished=threading.Event()

        def cancel():
            while not finished.wait(.05):
                if stop.is_set() or time.monotonic()>=host.deadline:
                    for rid in list(supervisor.runs):supervisor.stop_run(rid)
                    return

        watcher=threading.Thread(target=cancel,daemon=True);watcher.start()
        started=time.monotonic()
        try:
            with supervised_service(supervisor) as endpoint:
                adapter=HermesAdapter(LoopbackHTTP(endpoint,supervisor.token),profile=self.profile)
                self.diagnostic['agent_calls']=1
                rid=adapter.start_turn(scope,text,BUDGET)
                final=None
                for final in adapter.events(rid):pass
                control=supervisor.get(rid)
                self.diagnostic.update(model_requests=control.models,tool_calls=control.tools,
                    worker_exit_confirmed=getattr(control,'worker_exit_confirmed',False),
                    provider_exit_confirmed=getattr(control,'provider_exit_confirmed',None),
                    isolation=getattr(control,'isolation',None),output_tokens=control.tokens)
                if (stop.is_set() or not current() or final is None or final.kind!='completed'
                        or not control.done.wait(3) or not self.diagnostic['worker_exit_confirmed']
                        or self.diagnostic['provider_exit_confirmed'] is False):
                    raise AgentError('voice_text_completion_unverified','agent',submitted='unknown')
                history=supervisor.store.history(scope.key())
                self.completed_history=history
                self.diagnostic.update(stage='complete',history_roles=[m['role'] for m in history],
                    history_sha256=hashlib.sha256(encoded(history)).hexdigest())
                return dict(status='bound_voice_text_candidate_completed',error=None,run_id=rid,
                    transcript_redacted=public_text,text=final.data['text'],truncated=False)
        finally:
            self.diagnostic['agent_ms']=round((time.monotonic()-started)*1000)
            finished.set();watcher.join(1)
            self.diagnostic['model_requests']=supervisor.batch.models
            if supervisor.runs:
                control=next(iter(supervisor.runs.values()))
                self.diagnostic.update(worker_exit_confirmed=getattr(control,'worker_exit_confirmed',False),
                    provider_exit_confirmed=getattr(control,'provider_exit_confirmed',None),
                    agent_state=control.state)
            self.diagnostic['physical_model_attempts']=(self.transport.attempts if isinstance(self.transport,ProcessHTTPS)
                                                       else len(self.transport.requests))


class BoundVoiceTextCandidate(BoundCaptureCandidate):
    def __init__(self,*args,turn,**kwargs):
        super().__init__(*args,**kwargs)
        self.turn=turn

    def _capture_progress(self,lease,value):
        from .asr import LiveASR
        chunk=value.pop('pcm_chunk',None)
        if chunk is not None:
            self.turn.live_asr.feed(chunk);self.capture_offset+=len(chunk)
        elif (self.capture_offset is None and value.get('pcm_preview_limit')==32768
                and value['capture_state'] in ('armed','prompt','recording')
                and hasattr(getattr(self.turn,'asr',None),'recognize_stream')):
            self.turn.live_asr=LiveASR(self.turn.asr,self.stop,min(lease.deadline,time.monotonic()+20))
            self.turn.diagnostic.update(asr_calls=1,stage='asr_streaming')
            self.capture_offset=0

    def _capture_complete(self,pcm):
        live=getattr(self.turn,'live_asr',None)
        if live is not None:
            live.finish(pcm)
            self.turn.diagnostic['asr_overlap_ms']=round((time.monotonic()-live.started)*1000)

    def _capture_close(self):
        live=getattr(self.turn,'live_asr',None)
        if live is not None:
            live.close()
            self.turn.diagnostic.update(asr_total_ms=round(((live.finished or time.monotonic())-live.started)*1000),
                asr_transport=dict(self.turn.asr.diagnostic))
            self.turn.live_asr=None
        self.capture_offset=None

    def _consume_pcm(self,wake,lease,pcm):
        self.owner.transition(wake.wake_id,'thinking')
        unsubscribe=self.admission.watch(self.observation.snapshot,self.stop.set)
        try:
            return self.turn.run(wake,lease,self.owner.epoch,pcm,self.stop,
                                 lambda:self.admission.current(self.observation.snapshot))
        finally:
            self._capture_close();unsubscribe()

    def status(self):
        result=super().status()
        result.update(asr_calls=self.turn.diagnostic['asr_calls'],agent_calls=self.turn.diagnostic['agent_calls'],
                      voice_text=dict(self.turn.diagnostic),tts_calls=0)
        if self.turn.diagnostic.get('backend')=='personal_hermes':
            result.update(device_actions=None,provider_retry_policy='native_personal_config')
        return result
