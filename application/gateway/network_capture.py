"""One signed wake -> existing owner -> real I5 lease and one PCM download.

Explicit candidate only. ASR/Agent/TTS service admission stays blocked.
"""
import hashlib
import base64
import binascii
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import threading
import time

from .agent_adapter import AgentError
from .agent_network import CONTRACT
from .agent_service import CapturedInput
from .asr import pcm_diagnostic
from .auto_session_wire import AutoSessionWireDevice,AutoWireRemoteRejected
from .core import Rejected,canonical,strict_json
from .network_identity import _load
from .session_owner import SessionOwner


def reconcile_previous_boot(owner,observation):
    rows=owner.unresolved(observation.checker.transcript.device_id)
    if not rows:raise Rejected('NET_CAPTURE_NO_UNKNOWN_OWNER')
    if any(r['state']!='unknown' or r['owner']!='cloud' for r in rows):
        raise Rejected('NET_CAPTURE_OWNER_NOT_UNKNOWN')
    same_boot=any(r['boot_id']==observation.admission.boot_id for r in rows)
    result=observation.control('status')
    repeat=result.get('repeat_wake_supported') is True
    if repeat:
        if not result['capture_idle'] or any(result[k] for k in ('used','armed','submitted','published')):
            result=observation.control('stop')
        if not result['capture_idle'] or any(result[k] for k in ('used','armed','submitted','published')):
            raise Rejected('NET_CAPTURE_DEVICE_NOT_IDLE')
        if any(r['boot_id']==observation.admission.boot_id and r['sequence']>result['sequence'] for r in rows):
            raise Rejected('NET_CAPTURE_RECONCILE_SEQUENCE')
    else:
        if same_boot:raise Rejected('NET_CAPTURE_PREVIOUS_BOOT_REQUIRED')
        if result['used'] or result['armed'] or result['submitted'] or result['published'] or result['sequence']!=0:
            raise Rejected('NET_CAPTURE_NEW_BOOT_NOT_IDLE')
    def verify(wake_id,epoch):
        return (observation.admission.current(observation.snapshot)
            and any(r['wake_id']==wake_id and r['epoch']==epoch for r in rows))
    for row in rows:owner.reconcile(row['wake_id'],verifier=verify)
    return dict(status='capture_owner_reconciled_idle' if same_boot else 'previous_boot_capture_owner_reconciled',
        closed_wake_ids=[r['wake_id'] for r in rows],authenticated_boot_id=observation.admission.boot_id,
        evidence='fresh_bound_mtls_idle_stop' if repeat else 'fresh_bound_mtls_admission_and_unused_new_boot',
        old_wake_replayed=False,device_actions=0,production_accepted=False)


class BoundCaptureDevice(AutoSessionWireDevice):
    def __init__(self,checker,observation,admission,stop,gate):
        self.checker,self.observation,self.admission,self.gate=checker,observation,admission,gate
        self.snapshot=observation.snapshot
        self.attempts=0;self.diagnostic={}
        self.failure_diagnostic={};self.cleanup_diagnostic={};self.queue_wait_ms=0
        self.open_diagnostic={};self.request_timings=[];self.admission_ms=0
        super().__init__(self.exchange,stop=stop,mode='bound_capture_candidate',
            current=lambda snapshot:admission.current(snapshot))

    def _admit(self,snapshot,cleanup):
        if snapshot!=self.snapshot or self.observation.last is None:
            raise Rejected('NET_CAPTURE_WAKE_REQUIRED')
        if self._snapshot is None:self._snapshot=snapshot
        if not cleanup and (self.stop.is_set() or not self.admission.current(snapshot)):
            raise Rejected('NET_CAPTURE_SCOPE_NOT_CURRENT')

    def exchange(self,method,path,payload,deadline,stop):
        if path not in ('/api/auto-session','/api/auto-session/status','/api/dialog/media','/api/dialog/media/status'):
            raise Rejected('NET_CAPTURE_ROUTE_NOT_ALLOWED')
        return self.request(path,payload,deadline,stop).body

    @contextmanager
    def _slot(self,deadline,*,operation,cleanup=False):
        queued=time.monotonic()
        if not self.gate.acquire(timeout=max(0,deadline-queued)):
            self.diagnostic=dict(operation=operation,stage='request_queue',queue_wait_ms=round((time.monotonic()-queued)*1000))
            raise Rejected('NET_CAPTURE_QUEUE_DEADLINE')
        self.queue_wait_ms=round((time.monotonic()-queued)*1000)
        self.admission_ms=0
        try:
            maintain=getattr(self.admission,'maintain',None)
            if operation!='open' and maintain is not None and (not cleanup or self.admission.current(self.snapshot)):
                self.diagnostic=dict(operation=operation,stage='admission_reserve',queue_wait_ms=self.queue_wait_ms)
                reserving=time.monotonic()
                try:
                    if not maintain(reserve_seconds=6 if operation=='media_status' and not cleanup else 3):raise Rejected('NET_CAPTURE_SCOPE_NOT_CURRENT')
                except Rejected:
                    self.diagnostic['admission']=deepcopy(self.admission.diagnostic)
                    if not cleanup:raise
                finally:self.admission_ms=round((time.monotonic()-reserving)*1000)
            yield
        finally:self.gate.release()

    def _call(self,op,scope,snapshot,*,deadline=None,cleanup=False,**extra):
        if op=='open':deadline=self.observation.received_monotonic+8
        end=deadline if deadline is not None else time.monotonic()+3
        with self._slot(end,operation=op,cleanup=cleanup):
            try:
                if op=='media' and extra['media'].get('op') in ('begin','stream_begin'):
                    # Duration is relative at the device. Rebase after queued
                    # admission renewal, reserving the complete 3s wire budget.
                    remaining=int((deadline-time.monotonic()-3)*1000)
                    if remaining<=0:raise Rejected('NET_CAPTURE_MEDIA_DEADLINE')
                    extra=dict(extra,media=dict(extra['media'],
                        duration_ms=min(extra['media']['duration_ms'],remaining)))
                if op=='media_status' and not cleanup:deadline=min(deadline,self.admission.refresh_deadline)
                result=super()._call(op,scope,snapshot,deadline=deadline,cleanup=cleanup,**extra)
                if op=='open':self.open_diagnostic=deepcopy(self.diagnostic)
                if op=='media':
                    self.diagnostic['media_reply']=dict(
                        status=result.get('status') if result.get('status') in
                            ('accepted','playing','played','completed','stopping','cancelled','unknown','error') else 'invalid',
                        tts_session=result.get('tts_session') if type(result.get('tts_session')) is int
                            and 0<=result['tts_session']<=0xffffffff else None)
                if cleanup:self.cleanup_diagnostic=deepcopy(self.diagnostic)
                return result
            except AutoWireRemoteRejected as error:
                self.diagnostic['device_error']=error.device_error
                if cleanup:self.cleanup_diagnostic=deepcopy(self.diagnostic)
                elif not self.failure_diagnostic:self.failure_diagnostic=deepcopy(self.diagnostic)
                raise
            except Exception:
                if self.diagnostic.get('operation')==op and 'transport' in self.diagnostic:
                    if cleanup:self.cleanup_diagnostic=deepcopy(self.diagnostic)
                    elif not self.failure_diagnostic:self.failure_diagnostic=deepcopy(self.diagnostic)
                raise

    def request(self,path,payload,deadline,stop,*,maximum=16384,body_maximum=65536):
        checker,t=self.checker,self.checker.transcript
        transport=None
        with self.gate:
            started=time.monotonic()
            operation={'/api/network/capture':'capture_info','/api/network/capture/pcm':'download'}.get(path)
            if operation is None:operation=strict_json(payload)['op']
            self.diagnostic=dict(operation=operation,stage='local_binding_check',queue_wait_ms=self.queue_wait_ms,
                request_started_unix_ms=int(time.time()*1000),
                admission_ms=self.admission_ms,wire_budget_ms=round((deadline-started)*1000))
            if operation=='media':
                media=strict_json(payload)['media']
                self.diagnostic['media_operation']=media['op']
                if media['op'] in ('begin','stream_begin'):self.diagnostic['media_duration_ms']=media['duration_ms']
            if operation=='open':
                wake=strict_json(payload)['wake']
                self.diagnostic['wake_window']=dict(issued_ms=wake['issued_unix_ms'],
                    expires_ms=wake['expires_unix_ms'],received_ms=self.observation.received_ms,
                    request_started_ms=int(time.time()*1000))
            store,active=checker.project.open_bound_readonly()
            try:
                if active!=t or not checker.interface_current():raise Rejected('NET_CAPTURE_BINDING_CHANGED')
                transport=checker.transport_factory(checker.transport.profile,
                    _load(checker.project.root/'identity/host-identity.dpapi'),
                    (checker.project.root/'identity/ca.pem').read_bytes(),verify_name=t.tls_name,
                    device_id=t.device_id,pinned_device_key=t.device_key,host_id=t.host_id,
                    pinned_host_key=t.host_key,deadline=deadline,max_requests=1,max_response_bytes=maximum,
                    max_body_bytes=body_maximum)
                transport.cancelled=stop;self.attempts+=1
                if operation=='open':
                    def body():
                        self._admit(self.snapshot,False)
                        now=self.observation.wall()
                        expires=min(now+2000,self.observation.received_ms+8000)
                        if now>=expires:raise Rejected('NET_CAPTURE_HANDOFF_EXPIRED')
                        handoff=dict(received_ms=self.observation.received_ms,issued_ms=now-1000,expires_ms=expires)
                        self.diagnostic['open_handoff']=handoff
                        return canonical(dict(strict_json(payload),handoff=handoff)).encode()
                    response=transport.request('POST',path,body_factory=body)
                else:response=transport.request('POST',path,payload)
                if operation=='open':
                    self.diagnostic['wake_window']['response_received_ms']=int(time.time()*1000)
                if response.status!=200 or response.peer_spki!=t.device_key or time.monotonic()>=deadline or stop.is_set():
                    raise Rejected('NET_CAPTURE_REPLY_UNKNOWN')
                if not store.current(t) or not checker.interface_current():raise Rejected('NET_CAPTURE_BINDING_CHANGED')
                return response
            finally:
                self.diagnostic['request_elapsed_ms']=round((time.monotonic()-started)*1000)
                if transport:
                    self.diagnostic.update(stage=transport.diagnostic['stage'],response_bytes=transport.response_bytes,transport=dict(transport.diagnostic))
                if operation=='release':self.cleanup_diagnostic=deepcopy(self.diagnostic)
                self.request_timings.append({k:v for k,v in self.diagnostic.items() if k in
                    ('operation','media_operation','queue_wait_ms','admission_ms','request_elapsed_ms','stage','request_started_unix_ms','wire_budget_ms')})
                self.request_timings[-1].update({k:v for k,v in self.diagnostic.get('transport',{}).items()
                    if k in ('connect_elapsed_ms','connection_reused')})
                self.request_timings=self.request_timings[-128:]
                store.close()

    def capture_info(self,lease,*,offset=None):
        with self._slot(lease.deadline,operation='capture_info'):return self._capture_info(lease,offset=offset)

    def _capture_info(self,lease,*,offset=None):
        scope=self._lease_scope(lease)
        self._admit(self.snapshot,False)
        extra={} if offset is None else dict(pcm_offset=offset)
        response=self.request('/api/network/capture',canonical(dict(contract=CONTRACT,op='status',**scope,**extra)).encode(),
            min(time.monotonic()+3,lease.deadline),self.stop,maximum=65536)
        value=strict_json(response.body,65536)
        if (not isinstance(value,dict) or set(value)!=set(scope)|{'contract','op','result'}
                or value.get('contract')!=CONTRACT or value.get('op')!='status'
                or any(type(value.get(k)) is not type(v) or value[k]!=v for k,v in scope.items())):
            raise Rejected('NET_CAPTURE_METADATA_INVALID')
        result=value.get('result')
        expected={'owner','active','busy','playback_guard','capture_state','capture_reason','pcm_bytes'}
        if isinstance(result,dict) and 'pcm_preview_limit' in result:
            expected.add('pcm_preview_limit')
            if type(result['pcm_preview_limit']) is not int or result['pcm_preview_limit']!=32768:
                raise Rejected('NET_CAPTURE_METADATA_INVALID')
        preview=offset is not None and isinstance(result,dict) and result.get('capture_state') in ('armed','prompt','recording','ready')
        if preview:expected.update(('pcm_offset','pcm_preview'))
        if (not isinstance(result,dict) or set(result)!=expected or result['owner']!='cloud' or result['active'] is not True
                or any(type(result[k]) is not bool for k in ('busy','playback_guard'))
                or result['capture_state'] not in ('armed','prompt','recording','ready','reading','clearing','idle')
                or not isinstance(result['capture_reason'],str) or type(result['pcm_bytes']) is not int
                or not 0<=result['pcm_bytes']<=256000 or result['pcm_bytes']%2):
            raise Rejected('NET_CAPTURE_METADATA_INVALID')
        if preview:
            if type(result['pcm_offset']) is not int or result['pcm_offset']!=offset or not isinstance(result['pcm_preview'],str):
                raise Rejected('NET_CAPTURE_PREVIEW_INVALID')
            try:chunk=base64.b64decode(result.pop('pcm_preview'),validate=True)
            except (ValueError,binascii.Error):raise Rejected('NET_CAPTURE_PREVIEW_INVALID') from None
            if len(chunk)%2 or len(chunk)>32768 or offset+len(chunk)>result['pcm_bytes']:
                raise Rejected('NET_CAPTURE_PREVIEW_INVALID')
            result['pcm_chunk']=chunk
        return result

    def download(self,lease,size):
        with self._slot(lease.deadline,operation='download'):return self._download(lease,size)

    def _download(self,lease,size):
        self._admit(self.snapshot,False)
        body=canonical(dict(contract=CONTRACT,op='capture',**self._lease_scope(lease))).encode()
        response=self.request('/api/network/capture/pcm',body,min(time.monotonic()+3,lease.deadline),self.stop,
            maximum=262144,body_maximum=size)
        headers=dict(response.headers)
        if (headers.get('x-asr-capture')!=lease.capture_id or headers.get('x-asr-bytes')!=str(size)
                or len(response.body)!=size or not 6400<=size<=256000 or size%2):
            raise Rejected('NET_CAPTURE_DOWNLOAD_UNKNOWN')
        if not self.admission.current(self.snapshot):raise Rejected('NET_CAPTURE_SCOPE_NOT_CURRENT')
        return bytearray(response.body)


class BoundCaptureCandidate:
    def __init__(self,checker,observation,admission,gate,*,owner_path,owner_capacity=256):
        self.checker,self.observation,self.admission=checker,observation,admission
        self.stop=threading.Event();self.owner=SessionOwner(Path(owner_path),capacity=owner_capacity)
        self.device=BoundCaptureDevice(checker,observation,admission,self.stop,gate)
        self.thread=None;self.result=dict(status='bound_capture_waiting_for_signed_wake',error=None)
        self.used=False;self.download_attempted=False;self.release_attempted=False
        self.capture_observations=[]
        self.timings={}
        self.capture_offset=None

    def accept(self,wake):
        if self.used:raise Rejected('NET_CAPTURE_ALREADY_USED')
        if wake is not self.observation.last:raise Rejected('NET_CAPTURE_WAKE_REQUIRED')
        self.thread=threading.Thread(target=self._run,args=(wake,),daemon=True);self.thread.start()
        self.used=True

    def _run(self,wake):
        began=time.monotonic()
        request=None;lease=None;pcm=None;uncertain=False;stage='open'
        try:
            snapshot=self.observation.snapshot
            # Freshness was checked after signature verification. The one-use
            # handoff includes the bounded 4.5s admission queue and 3s wire.
            wake.validate(snapshot,self.observation.received_ms)
            if not self.admission.current(snapshot):raise Rejected('NET_CAPTURE_SCOPE_NOT_CURRENT')
            request=self.owner.claim(wake,'cloud')
            started=time.monotonic()
            lease=self.device.open(wake,snapshot,request,self.owner.epoch)
            self.timings['open_ms']=round((time.monotonic()-started)*1000)
            lease.validate(wake,request,self.owner.epoch,snapshot,time.monotonic)
            self.owner.transition(wake.wake_id,'capturing')
            self.result=dict(status='bound_capture_recording_candidate',error=None)
            stage='capture_status'
            started=time.monotonic()
            end=min(time.monotonic()+15,lease.deadline)
            while time.monotonic()<end:
                if self.stop.is_set():raise Rejected('NET_CAPTURE_CANCELLED')
                value=self.device.capture_info(lease,offset=self.capture_offset) if self.capture_offset is not None else self.device.capture_info(lease)
                self._capture_progress(lease,value)
                self.capture_observations.append(dict(value,elapsed_ms=round((time.monotonic()-started)*1000)))
                self.capture_observations=self.capture_observations[-8:]
                if value['busy'] or value['playback_guard']:
                    if value['capture_state'] not in ('armed','prompt'):raise Rejected('NET_CAPTURE_PLAYBACK_GUARD')
                if value['capture_state']=='ready':break
                if value['capture_state'] not in ('armed','prompt','recording'):
                    if value['capture_reason']=='no_speech':
                        self.result=dict(status='bound_capture_silence_candidate',error=None);return
                    raise Rejected('NET_CAPTURE_NOT_READY')
                self.stop.wait(.05 if self.capture_offset is not None else .25)
            else:raise Rejected('NET_CAPTURE_WAIT_DEADLINE')
            self.download_attempted=True
            self.timings['capture_wait_ms']=round((time.monotonic()-started)*1000)
            stage='capture_download'
            started=time.monotonic()
            pcm=self.device.download(lease,value['pcm_bytes'])
            self.timings['download_ms']=round((time.monotonic()-started)*1000)
            self.owner.claim_capture(wake,CapturedInput(lease.session_id,lease.capture_id,lease.boot_id,lease.turn))
            self._capture_complete(pcm)
            self.result=dict(status='bound_capture_candidate_verified',error=None,session_id=lease.session_id,
                capture_id=lease.capture_id,pcm_bytes=len(pcm),pcm_sha256=hashlib.sha256(pcm).hexdigest(),
                sample_rate=16000,channels=1,bits=16,audio_saved=False,pcm_diagnostic=pcm_diagnostic(pcm))
            stage='consume_pcm'
            self.result.update(self._consume_pcm(wake,lease,pcm))
        except Exception as error:
            uncertain=request is not None
            if not self.device.failure_diagnostic:self.device.failure_diagnostic=deepcopy(self.device.diagnostic)
            self.result.update(status='bound_capture_candidate_failed',failure_stage=stage,
                error=error.code if isinstance(error,AgentError)
                else str(error) if isinstance(error,Rejected) else 'NET_CAPTURE_RESULT_UNKNOWN')
        finally:
            self._capture_close()
            if pcm is not None:pcm[:]=b'\x00'*len(pcm)
            if request is not None:
                lease=self.device.lease or lease
                self.owner.transition(wake.wake_id,'closing')
                self.release_attempted=True
                try:
                    self.device.release(lease,self.observation.snapshot,request)
                    self.owner.transition(wake.wake_id,'unknown' if uncertain else 'closed')
                    self.result['lease_released']=True
                except Exception as error:
                    self.device.cleanup_diagnostic['error']=error.code if isinstance(error,AgentError) else str(error) if isinstance(error,Rejected) else 'NET_CAPTURE_RELEASE_UNKNOWN'
                    self.owner.transition(wake.wake_id,'unknown');self.result['lease_released']=False
                    if self.result.get('error') is None:
                        self.result.update(status='bound_capture_candidate_failed',error='NET_CAPTURE_RELEASE_UNKNOWN')
                self.result['owner_state']=self.owner.state(wake.wake_id)['state']
            self.timings['total_ms']=round((time.monotonic()-began)*1000)

    def _capture_progress(self,lease,value):pass

    def _capture_complete(self,pcm):pass

    def _capture_close(self):pass

    def _consume_pcm(self,wake,lease,pcm):
        return {}

    def status(self):
        return dict(self.result,timings=dict(self.timings),used=self.used,running=self.thread is not None and self.thread.is_alive(),
            download_attempted=self.download_attempted,release_attempted=self.release_attempted,
            requests=self.device.attempts,transport_diagnostic=dict(self.device.diagnostic),
            request_timings=deepcopy(self.device.request_timings),
            failure_diagnostic=deepcopy(self.device.failure_diagnostic),
            open_diagnostic=deepcopy(self.device.open_diagnostic),
            cleanup_diagnostic=deepcopy(self.device.cleanup_diagnostic),
            capture_observations=deepcopy(self.capture_observations),
            automatic_retries=0,asr_calls=0,agent_calls=0,tts_calls=0,device_actions=0,production_accepted=False)

    def close(self):
        self.stop.set()
        if self.thread and self.thread is not threading.current_thread():self.thread.join(10)
        if self.thread is None or not self.thread.is_alive():self.owner.close()
