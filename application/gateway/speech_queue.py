"""Bounded half-duplex I3 queue. Transport is injected; no device constructors.

Media permission does not extend a device-action lease. Every POST is single
attempt and is durably claimed before dispatch. Restart never resumes audio.
"""
from dataclasses import dataclass
from contextlib import closing
from copy import deepcopy
import math
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from .agent_adapter import Scope
from .speech_render import Answer, SpeechError, digest

CONTRACT = 'ferrofluid.playback.group.v1'


@dataclass(frozen=True)
class SpeechBudget:
    max_segments: int = 16
    wall_seconds: int = 240
    segment_seconds: int = 60
    queue_depth: int = 2
    pcm_bytes: int = 640000
    status_polls: int = 2400

    def __post_init__(self):
        for name, bounds in {'max_segments':(1,16),'wall_seconds':(1,600),
                'segment_seconds':(1,60),'queue_depth':(1,2),'pcm_bytes':(2,640000),
                'status_polls':(1,6000)}.items():
            if type(getattr(self,name)) is not int or not bounds[0] <= getattr(self,name) <= bounds[1]:
                raise SpeechError('speech_budget_invalid')


@dataclass(frozen=True)
class MediaGrant:
    scope: Scope
    run_id: str
    dialog_session: str
    capture: str
    boot_id: str
    deadline: float
    start_segment: int = 0

    def __post_init__(self):
        import re
        if (not isinstance(self.scope, Scope)
                or not isinstance(self.run_id,str) or not re.fullmatch('[A-Za-z0-9_-]{1,96}',self.run_id)
                or any(not isinstance(x,str) or not re.fullmatch('[0-9a-f]{32}',x)
                       for x in (self.dialog_session,self.capture,self.boot_id))
                or type(self.deadline) not in (float,int) or not math.isfinite(self.deadline)
                or type(self.start_segment) is not int or self.start_segment < 0):
            raise SpeechError('speech_media_grant_invalid')


class SpeechQueue:
    def __init__(self, ledger_path, *, clock=time.monotonic, sleep=time.sleep):
        self.path,self.clock,self.sleep=ledger_path,clock,sleep
        self.lock=threading.RLock()
        self.gate=threading.Lock()
        self.busy=False
        self.cancelled=threading.Event()
        self.used=False
        self.high_water=0

    def _claim(self,key,fingerprint):
        # Shared Ledger file; additive media table, never delete existing turns.
        Path(self.path).parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.path,timeout=1)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('CREATE TABLE IF NOT EXISTS speech_claims (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL)')
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM speech_claims WHERE id=?',(key,)).fetchone():
                raise SpeechError('speech_already_claimed_no_replay')
            if db.execute('SELECT COUNT(*) FROM speech_claims').fetchone()[0] >= 2048:
                raise SpeechError('speech_ledger_full')
            db.execute('INSERT INTO speech_claims VALUES (?,?)',(key,fingerprint))

    def cancel(self):
        """Desktop stop: invalidate new permits immediately; drive confirms stop."""
        with self.gate:
            self.cancelled.set()

    def _authority(self,grant,authority,deadline):
        if self.cancelled.is_set():
            raise SpeechError('speech_cancelled')
        if self.clock() >= deadline:
            raise SpeechError('speech_deadline')
        value=authority()
        expected=dict(scope=grant.scope.key(),run_id=grant.run_id,
            dialog_session=grant.dialog_session,capture=grant.capture,boot_id=grant.boot_id,
            owner_epoch=grant.scope.owner_epoch,owner='cloud',media_allowed=True)
        if not isinstance(value,dict) or any(type(value.get(k)) is not type(v) or value[k]!=v for k,v in expected.items()):
            raise SpeechError('speech_authority_changed')
        return value

    def play(self, answer, grant, authority, transport, budget=SpeechBudget()):
        if not isinstance(answer,Answer) or not isinstance(grant,MediaGrant):
            raise SpeechError('speech_answer_binding_invalid')
        with self.lock:
            if self.used or self.busy:
                raise SpeechError('speech_queue_consumed_or_busy')
            self.used=self.busy=True
        group='pg_'+secrets.token_hex(12)
        segment_ids=[];played=[];sessions=set();attempts=0;opened=False;stop_attempts=0;status_polls=0
        status='rejected';reason=None;can_listen=False;continuation=None
        submit_diagnostic={};segment_diagnostic={};failure_diagnostic={}
        began=self.clock();timings={}
        deadline=min(grant.deadline,self.clock()+budget.wall_seconds)
        try:
            if (not isinstance(answer,Answer) or answer.run_id!=grant.run_id
                    or not 0 <= grant.start_segment < len(answer.segments)
                    or digest(answer.original)!=answer.source_sha256
                    or digest(answer.spoken)!=answer.spoken_sha256
                    or ''.join(s.text for s in answer.segments)!=answer.spoken
                    or any(not s.text or len(s.text.encode())>192 for s in answer.segments)):
                raise SpeechError('speech_answer_binding_invalid')
            self._authority(grant,authority,deadline)
            caps=transport.capabilities()
            timings['capabilities_ms']=round((self.clock()-began)*1000)
            if (not isinstance(caps,dict) or caps.get('contract')!=CONTRACT
                    or caps.get('independent_media_lifetime') is not True
                    or caps.get('stop_confirmed') is not True
                    or caps.get('boot_id')!=grant.boot_id
                    or type(caps.get('max_segments')) is not int or caps['max_segments']<budget.max_segments
                    or caps.get('segment_bytes')!=192):
                raise SpeechError('speech_group_firmware_required')
            continuous=caps.get('continuous_answer') is True
            if continuous:
                from .continuous_queue import ContinuousClient,wait_answer
                transport=ContinuousClient(transport.dialog,clock=self.clock,sleep=self.sleep,capabilities=caps)
            selected=answer.segments[grant.start_segment:grant.start_segment+budget.max_segments]
            # The group identity and each source range are consumed before any
            # network operation. Ambiguous start/send cannot be retried.
            identity=digest(grant.scope.key()+grant.run_id+answer.spoken_sha256)
            self._claim('media-capture-'+grant.dialog_session+'-'+grant.capture,identity)
            self._claim('media-group-'+identity+'-'+str(grant.start_segment),answer.source_sha256)
            self._authority(grant,authority,deadline)
            with self.gate:
                if self.cancelled.is_set():raise SpeechError('speech_cancelled')
                opened=True
            start=transport.begin(group,grant,len(selected),min(600000,int((deadline-self.clock())*1000)))
            timings['begin_complete_ms']=round((self.clock()-began)*1000)
            if (start.get('group_id')!=group or start.get('status')!='accepted'
                    or start.get('boot_id')!=grant.boot_id):
                raise SpeechError('speech_begin_unconfirmed')
            buffer=[];position=0
            while position < len(selected) or buffer:
                while position < len(selected) and len(buffer)<budget.queue_depth:
                    buffer.append(selected[position]);position+=1
                    self.high_water=max(self.high_water,len(buffer))
                segment=buffer.pop(0)
                self._authority(grant,authority,deadline)
                index=len(segment_ids)
                segment_id=group+'_'+str(index)
                self._claim('media-segment-'+identity+'-'+str(segment.index),digest(segment.text))
                with self.gate:
                    if self.cancelled.is_set():raise SpeechError('speech_cancelled')
                    attempts+=1;segment_ids.append(segment_id)
                reply=transport.submit(group,segment_id,index,segment.text)
                self._authority(grant,authority,deadline)
                checks=dict(group_id=reply.get('group_id')==group,segment_id=reply.get('segment_id')==segment_id,
                    index=type(reply.get('index')) is int and reply['index']==index,
                    status=reply.get('status')=='accepted',
                    tts_session=type(reply.get('tts_session')) is int and 0<reply['tts_session']<=0xffffffff,
                    unique_session=type(reply.get('tts_session')) is int and ((not sessions or reply['tts_session'] in sessions) if continuous else reply['tts_session'] not in sessions))
                submit_diagnostic=dict(index=index,
                    status=reply.get('status') if reply.get('status') in
                        ('accepted','playing','played','unknown','error','cancelled','rejected') else 'invalid',
                    tts_session=reply.get('tts_session') if type(reply.get('tts_session')) is int
                        and 0<=reply['tts_session']<=0xffffffff else None,
                    tts_session_type=type(reply.get('tts_session')).__name__,
                    failed_checks=[name for name,ok in checks.items() if not ok])
                if not all(checks.values()):
                    raise SpeechError('speech_submit_unconfirmed')
                if not timings.get('first_segment_accepted_ms'):
                    timings['first_segment_accepted_ms']=round((self.clock()-began)*1000)
                session=reply['tts_session'];sessions.add(session)
                if continuous:continue
                segment_end=min(deadline,self.clock()+budget.segment_seconds)
                while True:
                    self._authority(grant,authority,segment_end)
                    if status_polls>=budget.status_polls:raise SpeechError('speech_status_poll_budget')
                    status_polls+=1
                    event=transport.poll(group)
                    self._authority(grant,authority,segment_end)
                    if (event.get('group_id')!=group or event.get('boot_id')!=grant.boot_id
                            or event.get('segment_id')!=segment_id or type(event.get('tts_session')) is not int or event['tts_session']!=session
                            or type(event.get('index')) is not int or event['index']!=index):
                        raise SpeechError('speech_late_or_foreign_event')
                    segment_diagnostic={key:event[key] for key in
                        ('status','index','tts_session','pcm_bytes','played_segments','busy','playback_guard') if key in event}
                    if event.get('status') in ('unknown','error','cancelled','rejected'):
                        raise SpeechError('speech_segment_'+event['status'])
                    if event.get('status') not in ('accepted','playing','played'):
                        raise SpeechError('speech_event_invalid')
                    if event.get('status')=='played':
                        if (type(event.get('pcm_bytes')) is not int or not 0<event['pcm_bytes']<=budget.pcm_bytes
                                or event['pcm_bytes']%2):
                            raise SpeechError('speech_pcm_capacity')
                        if event.get('playback_guard') is False and event.get('busy') is False:
                            played.append(segment_id)
                            if len(played)==1:timings['first_segment_played_ms']=round((self.clock()-began)*1000)
                            break
                    self.sleep(.1)
            self._authority(grant,authority,deadline)
            if continuous:
                status_polls,event=wait_answer(self,grant,authority,transport,group,segment_id,index,session,
                    len(selected),deadline,budget,status_polls,segment_diagnostic)
                played=list(segment_ids)
                segment_diagnostic={key:event[key] for key in
                    ('status','index','tts_session','pcm_bytes','played_segments','busy','playback_guard') if key in event}
                timings['answer_output_completed_ms']=round((self.clock()-began)*1000)
            final=transport.finish(group)
            self._authority(grant,authority,deadline)
            if (final.get('group_id')!=group or final.get('status')!='completed'
                    or final.get('boot_id')!=grant.boot_id or final.get('playback_guard') is not False
                    or final.get('busy') is not False):
                raise SpeechError('speech_group_finish_unconfirmed')
            continuation=grant.start_segment+len(selected)
            if continuation < len(answer.segments):
                status='limit_reached'
                reason='speech_more_text_requires_new_media_permission'
            else:
                status='completed';continuation=None
                can_listen=self._authority(grant,authority,deadline).get('listen_allowed') is True
        except Exception as exc:
            reason=exc.code if isinstance(exc,SpeechError) else 'speech_transport_or_ledger_unknown'
            # Stop/release have their own transport outcome; keep the first
            # media reply or failure before cleanup can replace it.
            failure_diagnostic=deepcopy(getattr(transport,'diagnostic',{}))
            status='unknown' if opened else 'rejected'
            if opened:
                try:
                    stop_attempts=1
                    stopped=transport.stop(group)
                    if (stopped.get('group_id')==group and stopped.get('status')=='cancelled'
                            and stopped.get('playback_guard') is False and stopped.get('busy') is False
                            and stopped.get('boot_id')==grant.boot_id and self.cancelled.is_set()):
                        status='cancelled';reason='speech_cancelled'
                except Exception:
                    pass
        finally:
            with self.lock:self.busy=False
        timings['total_ms']=round((self.clock()-began)*1000)
        return dict(status=status,reason=reason,group_id=group,run_id=answer.run_id,timings=timings,
            source_sha256=answer.source_sha256,spoken_sha256=answer.spoken_sha256,
            segment_count=len(segment_ids),played_segments=len(played),segment_ids=segment_ids,
            attempted_tts=attempts,stop_attempts=stop_attempts,can_listen=can_listen,
            submit_diagnostic=submit_diagnostic,segment_diagnostic=segment_diagnostic,failure_diagnostic=failure_diagnostic,
            status_polls=status_polls,
            continuation_segment=continuation,full_text_retained=True,retryable=False,
            queue_high_water=self.high_water,device_actions=0,listen_calls=0,
            notice='本次播放已达段数上限，完整文字已保留；继续播放需要新的媒体许可。' if status=='limit_reached' else None)
