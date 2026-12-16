"""Fresh bound capture -> text turn -> existing I3 queue -> tracked device TTS."""
import time
from copy import deepcopy
import secrets

from .agent_adapter import AgentError,Scope
from .agent_service import CapturedInput
from .core import Rejected
from .network_voice_text import BoundVoiceTextCandidate
from .speech_queue import CONTRACT,MediaGrant,SpeechQueue,SpeechBudget
from .speech_render import render


# Admit a new capture only with room for listen (3s), capture wait (12s),
# download (3s), media preflight (3s), ASR (21s) and release (3s).
FOLLOWUP_RESERVE_SECONDS=45


class BoundVoiceSpeechCandidate(BoundVoiceTextCandidate):
    def __init__(self,*args,speech_ledger,speech_budget=SpeechBudget(),followup=False,**kwargs):
        super().__init__(*args,**kwargs)
        self.queue=SpeechQueue(speech_ledger)
        self.speech_budget=speech_budget
        self.answer=None;self.speech=None
        self.followup=followup;self.conversation_turns=[];self.continuation_end=None

    def _consume_pcm(self,wake,lease,pcm):
        while True:
            try:result=self._consume_turn(wake,lease,pcm)
            finally:
                self.conversation_turns.append(dict(turn=lease.turn,capture_id=lease.capture_id,
                    answer=deepcopy(self.answer),diagnostic=deepcopy(self.turn.diagnostic),speech=deepcopy(self.speech)))
            if result.get('followup_end'):
                self.continuation_end='invalid_or_empty_speech'
                previous=self.conversation_turns[-2]
                self.answer,self.speech=previous['answer'],previous['speech']
                self.turn.diagnostic.update(stage='complete',backend=previous['diagnostic'].get('backend'),
                    followup_termination=deepcopy(self.turn.diagnostic))
                return dict(self.answer,status='bound_voice_speech_candidate_completed',speech=self.speech)
            if result.get('status')=='bound_voice_speech_candidate_cancelled':return result
            if not self.followup or not self.speech or result.get('task_pending'):return result
            if lease.turn>=5 or time.monotonic()+FOLLOWUP_RESERVE_SECONDS>=lease.deadline:
                self.continuation_end='session_limit';return result
            if self.observation.wall()+FOLLOWUP_RESERVE_SECONDS*1000>=self.observation.snapshot.expires_unix_ms:
                self.continuation_end='transport_scope_limit';return result
            self.owner.transition(wake.wake_id,'listening')
            self.turn.diagnostic['stage']='followup_listening'
            receipt=self.device.listen(lease,self.observation.snapshot,'listen_'+secrets.token_hex(12))
            lease=receipt.lease
            self.owner.transition(wake.wake_id,'capturing')
            pcm=self._followup_pcm(wake,lease)
            if pcm is None:return result
            self.turn=self.turn.fresh()
            self.queue=SpeechQueue(self.queue.path)

    def _followup_pcm(self,wake,lease):
        end=min(time.monotonic()+12,lease.deadline)
        while time.monotonic()<end:
            if self.stop.is_set():raise Rejected('NET_CAPTURE_CANCELLED')
            info=self.device.capture_info(lease)
            if info['busy'] or info['playback_guard']:raise Rejected('NET_CAPTURE_PLAYBACK_GUARD')
            if info['capture_state']=='ready':
                pcm=self.device.download(lease,info['pcm_bytes'])
                try:self.owner.claim_capture(wake,CapturedInput(lease.session_id,lease.capture_id,lease.boot_id,lease.turn))
                except Exception:
                    pcm[:]=bytes(len(pcm));raise
                return pcm
            if info['capture_reason']=='no_speech':
                self.continuation_end='silence';self.turn.diagnostic['stage']='complete';return None
            if info['capture_state'] not in ('armed','prompt','recording'):
                raise Rejected('NET_CAPTURE_NOT_READY')
            self.stop.wait(.15)
        raise Rejected('NET_CAPTURE_WAIT_DEADLINE')

    def _consume_turn(self,wake,lease,pcm):
        self.answer=None;self.speech=None
        self.owner.transition(wake.wake_id,'thinking')
        unsubscribe=self.admission.watch(self.observation.snapshot,self.stop.set)
        try:
            scope=Scope(wake.device_id,wake.host_id,'ferrofluid-local','anonymous',wake.wake_id,'turn_'+str(lease.turn),self.owner.epoch)
            probe=MediaGrant(scope,'media_capabilities',lease.session_id,lease.capture_id,wake.boot_id,lease.deadline)
            caps=self.device.playback(probe,lambda:None,self.observation.snapshot).capabilities()
            if (caps.get('contract')!=CONTRACT or caps.get('boot_id')!=wake.boot_id
                    or caps.get('independent_media_lifetime') is not True or caps.get('stop_confirmed') is not True
                    or type(caps.get('max_segments')) is not int or caps['max_segments']<16
                    or caps.get('segment_bytes')!=192):
                raise AgentError('voice_speech_media_firmware_required','device')
            self.answer=self.turn.run(wake,lease,self.owner.epoch,pcm,self.stop,
                lambda:self.admission.current(self.observation.snapshot))
            pcm[:]=b'\x00'*len(pcm)
            if self.answer.get('speech_required') is False:
                self.turn.diagnostic['speech_ms']=0
                return dict(self.answer,status='bound_voice_speech_candidate_completed',speech=None)
            answer=render(self.answer['run_id'],self.answer['text'])
            grant=MediaGrant(scope,answer.run_id,lease.session_id,lease.capture_id,wake.boot_id,lease.media_deadline)
            self.owner.transition(wake.wake_id,'playing')
            def authority():
                current=(not self.stop.is_set() and self.admission.current(self.observation.snapshot)
                    and self.owner.state(wake.wake_id)['state']=='playing')
                if not current:self.queue.cancel()
                return dict(scope=scope.key(),run_id=grant.run_id,dialog_session=grant.dialog_session,
                    capture=grant.capture,boot_id=grant.boot_id,owner_epoch=scope.owner_epoch,owner='cloud',
                    media_allowed=current and time.monotonic()<grant.deadline,listen_allowed=False)
            # Only immutable protocol limits from this turn's authenticated
            # preflight; playback state is still read for every segment.
            protocol={k:caps[k] for k in ('contract','boot_id','independent_media_lifetime',
                'stop_confirmed','max_segments','segment_bytes')}
            if caps.get('continuous_answer') is True:protocol['continuous_answer']=True
            client=self.device.playback(grant,authority,self.observation.snapshot,capabilities=protocol)
            started=time.monotonic()
            try:self.speech=self.queue.play(answer,grant,authority,client,self.speech_budget)
            finally:self.turn.diagnostic['speech_ms']=round((time.monotonic()-started)*1000)
            if self.speech['status']=='cancelled':
                self.continuation_end='cancelled'
                return dict(self.answer,status='bound_voice_speech_candidate_cancelled',speech=self.speech)
            if self.speech['status']!='completed':
                if self.speech['failure_diagnostic'] and not self.device.failure_diagnostic:
                    self.device.failure_diagnostic=self.speech['failure_diagnostic']
                raise AgentError(self.speech['reason'] or 'voice_speech_playback_incomplete','speech',submitted='unknown')
            return dict(self.answer,status='bound_voice_speech_candidate_completed',speech=self.speech)
        finally:
            pcm[:]=bytes(len(pcm))
            self._capture_close()
            unsubscribe()

    def status(self):
        result=super().status()
        if self.answer:
            result.update(text=self.answer['text'],transcript_redacted=self.answer['transcript_redacted'],
                          run_id=self.answer['run_id'],truncated=False,
                          speech_suppressed=self.answer.get('speech_required') is False)
        result.update(speech=self.speech,tts_calls=self.speech['attempted_tts'] if self.speech else 0,
                      real_voice_complete=result['status']=='bound_voice_speech_candidate_completed'
                        and result.get('lease_released') is True and result.get('owner_state')=='closed')
        result['voice_cancelled']=(result['status']=='bound_voice_speech_candidate_cancelled'
            and result.get('lease_released') is True and result.get('owner_state')=='closed')
        bridge=self.turn.diagnostic.get('device_bridge',{})
        if bridge:result['device_actions']=bridge['device_actions']
        result['library_operations']=bridge.get('library_operations',0)
        if self.followup and self.conversation_turns:
            result.update(conversation_turns=deepcopy(self.conversation_turns),continuation_end=self.continuation_end)
            if self.device.lease:
                result['final_capture_id']=self.device.lease.capture_id
                result['final_turn']=self.device.lease.turn
            diagnostics=[t['diagnostic'] for t in self.conversation_turns]
            result['tts_calls']=sum(t['speech']['attempted_tts'] for t in self.conversation_turns if t['speech'])
            for field in ('asr_calls','agent_calls'):
                result[field]=sum(d.get(field,0) for d in diagnostics)
            for field in ('model_requests','tool_calls'):
                result['voice_text'][field]=sum(d.get(field) or 0 for d in diagnostics)
            result['device_actions']=sum(d.get('device_bridge',{}).get('device_actions',0) for d in diagnostics)
            result['library_operations']=sum(d.get('device_bridge',{}).get('library_operations',0) for d in diagnostics)
        return result

    def close(self):
        self.queue.cancel()
        super().close()


PLAYBACK_CHECK_TEXT=(
    '这是第一段播报检查。音响正在使用已有的语音合成与播放通道，这次不调用语音识别或模型。'
    '这是第二段播报检查。请确认从第一段到这一段都能完整听到，播报结束后会自动释放本次会话。')


class PlaybackCheckText:
    """Fixed public text, with no ASR, Agent, credentials, history or provider."""
    def __init__(self):
        self.diagnostic=dict(asr_calls=0,agent_calls=0,model_requests=0,physical_model_attempts=0,
            tool_calls=0,stage='fixed_playback_text')

    def run(self,wake,lease,epoch,pcm,stop,current):
        if stop.is_set() or not current():raise AgentError('playback_check_cancelled','speech')
        return dict(status='playback_check_text_ready',error=None,run_id='playback_'+wake.wake_id,
            transcript_redacted=None,text=PLAYBACK_CHECK_TEXT,truncated=False)


class BoundPlaybackCheckCandidate(BoundVoiceSpeechCandidate):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,turn=PlaybackCheckText(),speech_budget=SpeechBudget(max_segments=2),**kwargs)

    def status(self):
        result=super().status()
        result['real_playback_complete']=result['real_voice_complete']
        result['real_voice_complete']=False
        result['playback_check']=result.pop('voice_text')
        if result['real_playback_complete']:result['status']='bound_playback_check_completed'
        return result
