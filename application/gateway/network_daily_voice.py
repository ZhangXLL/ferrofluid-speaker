"""Daily fresh-wake voice sessions, using the verified bound capture pipeline."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
import time

from .agent_adapter import AgentError
from .agent_supervisor import encoded
from .asr import XunfeiASR
from .core import Rejected
from .hermes_acceptance import ProcessHTTPS
from .network_broker_controller import BoundBrokerController
from .network_connect import DeviceRequestClock
from .network_interfaces import local_interfaces
from .network_voice_speech import BoundVoiceSpeechCandidate,BoundPlaybackCheckCandidate
from .network_voice_speech_cli import claim_plan
from .network_voice_text import VoiceTextTurn
from .personal_hermes import PersonalHermesTasks,PersonalVoiceTurn,write_json
from .runtime_paths import device_ledger


class VoiceContext:
    def __init__(self,*,clock=time.monotonic):
        self.clock=clock;self.messages=[];self.completed_at=None

    def clear(self):
        self.messages=[];self.completed_at=None

    def snapshot(self):
        if self.completed_at is None or self.clock()-self.completed_at>=120:self.clear()
        return deepcopy(self.messages)

    def commit(self,history):
        messages=[m for m in history if m['role']!='system'][-12:]
        while len(encoded(messages))>32768:messages=messages[2:]
        self.messages=deepcopy(messages);self.completed_at=self.clock()


class ServiceLock:
    def __init__(self,path):self.path=Path(path);self.file=None

    def __enter__(self):
        self.file=self.path.open('a+b')
        if self.file.seek(0,2)==0:self.file.write(b'1');self.file.flush()
        self.file.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.file,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            self.file.close();raise Rejected('DAILY_ALREADY_RUNNING') from None
        return self

    def __exit__(self,*args):self.file.close()


class DailyVoice:
    poll_seconds=.2
    rotate_remaining_seconds=90
    reconnect_errors={'DAILY_NETWORK_UNAVAILABLE','DAILY_DEVICE_MQTT_NOT_READY',
        'NET_DISCOVERY_NOT_FOUND','NET_CONNECT_DEADLINE','NET_INTERFACE_CHANGED','NET_INTERFACE_NOT_CURRENT',
        'NET_BROKER_GATEWAY_DISCONNECTED','NET_BROKER_GATEWAY_DEADLINE','NET_BROKER_GATEWAY_BINDING_CHANGED',
        'NET_WAKE_SCOPE_NOT_CURRENT','NET_ADMISSION_EXPIRED','NET_ADMISSION_LATE',
        'NET_BROKER_SESSION_RESULT_UNKNOWN','NET_HTTPS_RESULT_UNKNOWN','NET_HTTPS_DEADLINE',
        'NET_CAPTURE_RESERVATION_REJECTED'}

    def __init__(self,plan,adapter_id,state_root,runtime,key,*,controller_factory=BoundBrokerController,
                 interfaces=local_interfaces,progress=None,clock=time.monotonic,personal_hermes=None):
        self.plan=plan;self.adapter_id=adapter_id;self.root=Path(state_root)
        self.runtime=runtime;self.key=key;self.controller_factory=controller_factory
        self.interfaces=interfaces;self.progress=progress or (lambda value:None);self.clock=clock
        self.stop=threading.Event();self.context=VoiceContext(clock=clock)
        self.request_clock=DeviceRequestClock()
        self.controller=None;self.turn=None;self.transport=None;self.turn_path=None
        self.turns=0;self.connections=0;self.last_turn=None;self.state={};self.last_publish=0
        self._turn_saved=False;self.playback_check=False
        self.context_boot=None
        self.last_connection_event=None
        self.connection_reason='startup'
        self.connection_network={}
        self.endpoint_hint=None
        try:
            hint=json.loads((self.root/'last-device-endpoint.json').read_bytes())
            if isinstance(hint,dict):self.endpoint_hint=hint
        except (FileNotFoundError,ValueError):pass
        self.personal_hermes=personal_hermes
        self.ha=None;self.ha_retry_at=0;self.ha_settings=None;self.ha_ip=None;self.ha_cleanup_pending=False

    def _publish(self,phase,**fields):
        value=dict(phase=phase,pid=os.getpid(),turns=self.turns,connections=self.connections,
            last_turn=self.last_turn,device_id=self.plan['device_id'],automatic_turn_retries=0,
            device_actions=None if self.personal_hermes else 0,
            agent_backend='personal_hermes' if self.personal_hermes else 'isolated_text',
            connection_reason=self.connection_reason,last_connection_event=self.last_connection_event,
            connection_network=dict(self.connection_network),
            production_accepted=False,**fields)
        changed=value!=self.state
        if not changed and self.clock()-self.last_publish<2:return
        self.state=deepcopy(value);self.last_publish=self.clock()
        write_json(self.root/'status.json',dict(value,updated_unix_ms=int(time.time()*1000)))
        if changed:self.progress(deepcopy(value))

    def _connection_event(self,event,**fields):
        value=dict(event=event,unix_ms=int(time.time()*1000),pid=os.getpid(),connection=self.connections,**fields)
        self.last_connection_event=value
        with (self.root/'connection-events.jsonl').open('a',encoding='utf-8') as log:
            log.write(json.dumps(value,ensure_ascii=False)+'\n')

    def _stopping(self):return self.stop.is_set() or (self.root/'stop.request').exists()

    def _wait(self,seconds):
        end=self.clock()+seconds
        while not self._stopping() and self.clock()<end:
            self.stop.wait(min(self.poll_seconds,max(0,end-self.clock())))

    def _fields(self):
        rows=[r for r in self.interfaces() if r.adapter_id==self.adapter_id]
        if not rows:return None
        if len(rows)!=1:raise Rejected('NET_INTERFACE_AMBIGUOUS')
        i=rows[0].interface
        hint=self.endpoint_hint or {}
        self.connection_network=dict(interface_ip=i.address,interface_cidr=i.subnet,
            last_device_ip=hint.get('dial_ip'),last_device_cidr=hint.get('interface_cidr'),
            changed_since_device_seen=bool(hint and hint.get('interface_cidr')!=i.subnet))
        result=dict(self.plan,interface=i.identifier,interface_ip=i.address,interface_cidr=i.subnet,
                    adapter_id=self.adapter_id,restore_legacy_mqtt=True,reset_previous_capture=True)
        if self.endpoint_hint:result['device_endpoint_hint']=self.endpoint_hint
        return result

    def _capture(self,*args,**kwargs):
        plan=dict(self.plan,instance='voice-speech-daily-'+secrets.token_hex(12))
        self.turn_path=claim_plan(plan,hashlib.sha256(encoded(plan)).hexdigest(),
            reconcile_owner=True,restore_legacy_mqtt=True,playback_check=self.playback_check)
        self._turn_saved=False
        if self.playback_check:
            self.turn=None;self.transport=None
            return BoundPlaybackCheckCandidate(*args,speech_ledger=self.turn_path/'speech.sqlite3',
                owner_capacity=4096,**kwargs)
        if self.personal_hermes:
            self.transport=None
            self.turn=PersonalVoiceTurn(XunfeiASR(self.plan['asr']),
                PersonalHermesTasks(self.personal_hermes,self.root/'personal-hermes'))
            manifest_path=self.turn_path/'manifest.json'
            manifest=json.loads(manifest_path.read_bytes())
            manifest.update(agent_backend='personal_hermes',model_limit='native_personal_config',
                tool_limit='native_personal_config',personal_home=self.personal_hermes['home'],
                device_action_limit='native_personal_tools',provider_retry_policy='native_personal_config',
                max_conversation_turns=5,asr_limit=5,tts_limit=80,tts_per_turn_limit=16,
                continuation='after_completed_tts',silence_end_ms=3000)
            manifest_path.write_bytes(encoded(manifest))
        else:
            self.transport=ProcessHTTPS(self.key)
            self.turn=VoiceTextTurn(XunfeiASR(self.plan['asr']),self.runtime,self.transport,
                database=self.turn_path/'history.sqlite3',profile=plan['instance'],history_provider=self.context.snapshot)
        candidate=BoundVoiceSpeechCandidate(*args,turn=self.turn,speech_ledger=self.turn_path/'speech.sqlite3',
            owner_capacity=4096,followup=bool(self.personal_hermes),**kwargs)
        if self.personal_hermes:
            from .personal_device_tools import PersonalDeviceTurn
            from .agent_bridge import DeviceBridge
            bridge=DeviceBridge(device_ledger())
            self.turn.device_factory=lambda wake,lease,epoch,text,stop,current:PersonalDeviceTurn(
                candidate.device,candidate.observation.snapshot,wake,lease,epoch,text,stop,current,
                ledger_path=device_ledger(),
                task_root=self.root/'personal-hermes',bridge=bridge)
        return candidate

    def _save_turn(self,status):
        if self._turn_saved or not status.get('used') or status.get('running'):return
        success=status.get('real_playback_complete' if self.playback_check else 'real_voice_complete') is True
        if success and self.turn is not None and self.turn.completed_history is not None:
            self.context.commit(self.turn.completed_history)
        elif not success:self.context.clear()
        self.turns+=1
        self.last_turn=dict(completed=success,error=status.get('error'),
            conversation_turns=len(status.get('conversation_turns',[])),continuation_end=status.get('continuation_end'),
            instance=self.turn_path.name,asr_calls=status.get('asr_calls',0),
            model_requests=(status.get('voice_text',{}).get('model_requests') if self.personal_hermes
                            else self.transport.attempts if self.transport else 0),
            tool_calls=status.get('voice_text',{}).get('tool_calls'),
            agent_backend=status.get('voice_text',{}).get('backend','personal_hermes') if self.personal_hermes else 'isolated_text',
            device_actions=status.get('device_actions',0),
            speech_suppressed=status.get('speech_suppressed',False),
            local_message=status.get('text') if status.get('speech_suppressed') else None,
            local_result=status.get('voice_text',{}).get('local_result'),
            tts_calls=status.get('tts_calls',0),timings=status.get('timings',{}),
            voice_timings={k:v for k,v in status.get('voice_text',{}).items() if k.endswith('_ms')},
            voice_cancelled=status.get('voice_cancelled',False),
            task_pending=status.get('task_pending',False),
            lease_released=status.get('lease_released'),owner_state=status.get('owner_state'))
        (self.turn_path/'result.json').write_bytes(encoded(dict(capture=status,daily_service=True,
            real_voice_complete=success and not self.playback_check,automatic_retries=0,
            provider_retry_policy='native_personal_config' if self.personal_hermes else 'disabled',
            production_accepted=False)))
        self._turn_saved=True
        if self.transport:self.transport._key=None
        self._publish('turn_cancelled' if status.get('voice_cancelled') else 'turn_completed' if success else 'turn_failed')

    def _connect(self,fields):
        self.turn=self.transport=self.turn_path=None;self._turn_saved=False
        self.controller=self.controller_factory(capture_factory=self._capture)
        c=self.controller
        c.connector.request_clock=self.request_clock
        c.load(fields)
        t=c.connector.checker.transcript
        if (t.device_id,t.host_id,t.binding_epoch,t.digest())!=(self.plan['device_id'],self.plan['host_id'],
                self.plan['binding_epoch'],self.plan['transcript_sha256']):
            raise Rejected('DAILY_BINDING_CHANGED')
        self.connections+=1;self._publish('connecting')
        c.start(fields)
        if not c.last_device['connected']:
            self._wait(2);c.device_status()
        if not c.last_device['connected']:raise Rejected('DAILY_DEVICE_MQTT_NOT_READY')
        boot=c.last_device.get('boot_id')
        if self.context_boot!=boot or boot is None:self.context.clear()
        self.context_boot=boot
        recovery=c.reconcile_capture_owner()['owner_recovery']
        if recovery.get('status') not in ('capture_owner_reconciled_idle','previous_boot_capture_owner_reconciled') \
                and recovery.get('error')!='NET_CAPTURE_NO_UNKNOWN_OWNER':
            raise Rejected(recovery.get('error') or 'DAILY_OWNER_REVIEW_FAILED')
        self.ha_ip=fields['interface_ip'];self._ha_start()
        c.capture_once()
        diagnostic=getattr(c.connector,'diagnostic',{})
        if diagnostic.get('stage')=='complete' and diagnostic.get('dial_ip'):
            self.endpoint_hint=dict(device_id=t.device_id,transcript_sha256=t.digest(),
                interface=fields['interface'],interface_ip=fields['interface_ip'],interface_cidr=fields['interface_cidr'],
                dial_ip=diagnostic['dial_ip'])
            write_json(self.root/'last-device-endpoint.json',self.endpoint_hint)
            self.connection_network['changed_since_device_seen']=False
            self.connection_network['last_device_ip']=self.endpoint_hint['dial_ip']
            self.connection_network['last_device_cidr']=self.endpoint_hint['interface_cidr']
        self._connection_event('ready',reason=self.connection_reason,endpoint_source=diagnostic.get('endpoint_source'))
        self._publish('ready',context_messages=len(self.context.snapshot()))

    def _ha_error(self,error):
        from .ha_integration import bridge_status
        previous=bridge_status(self.root)
        write_json(self.root/'ha-status.json',dict(previous,phase='needs_attention',
            error=str(error) if isinstance(error,Rejected) else 'HA_SYNC_FAILED',
            updated_unix_ms=int(time.time()*1000),production_accepted=False))
        self.ha_retry_at=self.clock()+30

    def _ha_catalog(self):
        from .manual_ir import ManualIRDevice
        from .ir_management import catalog
        c=self.controller
        with c.wake_gate,c.request_gate:
            if c.capture:
                status=c.capture.status()
                if status['running']:return
                if not c.wake.control('stop').get('capture_idle'):raise Rejected('HA_DEVICE_BUSY')
                c.capture.close();c.capture=None
            records=catalog(ManualIRDevice(c,secrets.token_hex(16),'红外目录'))
        self.ha.synchronize(records);c.ha_catalog_dirty=False
        (self.root/'ha-catalog.request').unlink(missing_ok=True)

    def _ha_start(self):
        from .ha_integration import load
        from .ha_ir_bridge import HAIRBridge
        try:
            self.ha_settings=load()
            if not self.ha_settings:return
            self.ha_cleanup_pending=not self.ha_settings['enabled']
            settings=dict(self.ha_settings)
            # Follow the selected adapter locally. HA's broker address may need
            # updating separately if the router changes the Windows LAN address.
            if settings['mqtt_mode']=='builtin':settings['mqtt_host']=self.ha_ip
            self.ha=HAIRBridge(settings,self.plan['device_id'],self.root)
            self.ha.start(self.ha_ip,remote_only=not settings['enabled'])
            if not settings['enabled']:
                self.ha.close(remove=True);self.ha=None
                self.ha_cleanup_pending=False
                write_json(self.root/'ha-status.json',dict(phase='disabled',buttons=0,error=None))
                return
            self._ha_catalog()
        except Exception as error:
            if self.ha:
                try:self.ha.close()
                except Exception:pass
                self.ha=None
            self._ha_error(error)

    def _ha_tick(self,status):
        if self.clock()<self.ha_retry_at:return
        c=self.controller
        if self.ha is None:
            if self.ha_settings and (self.ha_settings['enabled'] or self.ha_cleanup_pending) and not status['running'] and not status['used']:self._ha_start()
            if c.capture is None and not self._stopping():c.capture_once()
            return
        try:
            if not self.ha.remote_ready or not self.ha.local_ready:
                error=Rejected(self.ha.error or 'HA_MQTT_DISCONNECTED')
                self.ha.close();self.ha=None;self._ha_error(error);return
            if (getattr(c,'ha_catalog_dirty',False) or (self.root/'ha-catalog.request').exists()) and not status['running'] and not status['used']:
                self._ha_catalog()
            with c.wake_gate:
                current=c.capture.status() if c.capture else status
                self.ha.tick(busy=current['running'] or current['used'] or getattr(c,'manual_ir_active',False))
        except Exception as error:self._ha_error(error)
        finally:
            if c.capture is None and not self._stopping():c.capture_once()

    def _listen(self,max_turns,deadline):
        c=self.controller
        while not self._stopping() and self.clock()<deadline:
            from .fluid_network import handle_requests
            handle_requests(c,self.root)
            if (self.root/'ha-refresh.request').exists() and not c.capture.status()['running']:
                (self.root/'ha-refresh.request').unlink()
                return 'renew_idle_scope'
            requests=sorted((self.root/'manual-ir').glob('*/request.json'))
            if requests:
                from .manual_ir import handle_request
                self._publish('manual_ir')
                try:handle_request(c,requests[0].parent,stopping=self._stopping)
                finally:
                    if c.capture is None and not self._stopping():c.capture_once()
                if self._stopping():return 'finished'
                self._publish('ready',context_messages=len(self.context.snapshot()))
            status=c.capture.status()
            self._ha_tick(status)
            if status['used'] and not status['running']:
                self._save_turn(status)
                if status.get('error') in ('owner_ledger_full','owner_capture_capacity','owner_already_running'):
                    raise Rejected(status['error'])
                if max_turns is not None and self.turns>=max_turns:return 'finished'
                if not status.get('real_playback_complete' if self.playback_check else 'real_voice_complete'):
                    if (str(status.get('error','')).startswith('speech_') and status.get('lease_released') is True
                            and not c.stopped.is_set() and c.admission.deadline-self.clock()>=self.rotate_remaining_seconds+20):
                        # A failed TTS segment with confirmed release is not a
                        # lost network. Rearm a fresh wake; never replay the turn.
                        self._connection_event('turn_failed_connection_retained',error=status['error'])
                        c.capture_once()
                        self._publish('ready',context_messages=0)
                        continue
                    return 'new_connection'
                if c.stopped.is_set():return 'new_connection'
                # Stop/arm itself takes several authenticated requests. Avoid
                # announcing ready and immediately rotating the same scope.
                if c.admission.deadline-self.clock()<self.rotate_remaining_seconds+20:
                    self._renew_idle_scope()
                    continue
                c.capture_once();self._publish('ready',context_messages=len(self.context.snapshot()))
            elif status['running']:
                self._publish('responding',stage=status.get('voice_text',{}).get('stage','capture'))
            elif c.admission.deadline-self.clock()<self.rotate_remaining_seconds:
                self._renew_idle_scope()
            else:self._publish('ready',context_messages=len(self.context.snapshot()))
            if c.stopped.is_set():return 'new_connection'
            self.stop.wait(self.poll_seconds)
        return 'finished'

    def _renew_idle_scope(self):
        started=self.clock()
        self._connection_event('scope_renewal_started',brokers_retained=True)
        self._publish('renewing_session',context_messages=len(self.context.snapshot()))
        if not self.controller.renew_idle_scope(cancelled=self._stopping):return False
        self._connection_event('scope_renewed',brokers_retained=True,elapsed_ms=round((self.clock()-started)*1000))
        self._publish('ready',context_messages=len(self.context.snapshot()))
        return True

    def _disconnect(self,*,preserve_context=False):
        if self.controller is None:return
        c=self.controller
        if self.ha:
            try:
                from .ha_integration import load
                settings=load()
                self.ha.close(remove=bool(settings and not settings['enabled']))
                if settings and not settings['enabled']:
                    write_json(self.root/'ha-status.json',dict(phase='disabled',buttons=0,error=None))
            except Exception as error:self._ha_error(error)
            finally:self.ha=None
        result=c.stop()
        cleanup=self.root/'connections';cleanup.mkdir(exist_ok=True)
        (cleanup/(secrets.token_hex(12)+'.json')).write_bytes(encoded(result))
        capture=result.get('capture') or {}
        if capture.get('running'):raise Rejected('DAILY_CAPTURE_STOP_UNCONFIRMED')
        self._save_turn(capture)
        if any(result.get(k) and (result[k].get('running') or not result[k].get('cleanup_complete'))
                for k in ('broker','legacy_broker')) or (result.get('gateway') or {}).get('connected'):
            raise Rejected('DAILY_CONNECTION_STOP_UNCONFIRMED')
        if self.turn_path and self._turn_saved:
            (self.turn_path/'connection-cleanup.json').write_bytes(encoded(result))
        self.controller=None
        if not preserve_context or getattr(c,'failure',None) not in (None,'NET_CAPTURE_RESERVATION_REJECTED'):
            self.context.clear();self.context_boot=None

    def run(self,*,max_turns=None,max_seconds=None,playback_check=False):
        self.root.mkdir(parents=True,exist_ok=True)
        self.playback_check=playback_check
        deadline=self.clock()+max_seconds if max_seconds is not None else float('inf')
        with ServiceLock(self.root/'service.lock'):
            (self.root/'stop.request').unlink(missing_ok=True)
            self._publish('starting');backoff=5;failure=None
            try:
                while not self._stopping() and self.clock()<deadline:
                    if max_turns is not None and self.turns>=max_turns:break
                    renew=False
                    try:
                        fields=self._fields()
                        if fields is None:
                            self.context.clear();self.context_boot=None
                            self._publish('waiting_network');self._wait(2);continue
                        self._connect(fields);backoff=5;failure=None
                        outcome=self._listen(max_turns,deadline)
                        if outcome=='finished':break
                        renew=outcome=='renew_idle_scope'
                        self.connection_reason='planned_scope_renewal' if renew else 'connection_recovery'
                        capture=self.controller.capture.status() if self.controller.capture else {}
                        self._connection_event('planned_scope_renewal' if renew else 'connection_lost',
                            error=getattr(self.controller,'failure',None) or capture.get('error'),
                            capture_running=capture.get('running'),capture_used=capture.get('used'),
                            scope_remaining_ms=round((self.controller.admission.deadline-self.clock())*1000)
                                if self.controller.admission else None)
                    except (AgentError,Rejected,OSError) as error:
                        failure=error.code if isinstance(error,AgentError) else str(error) if isinstance(error,Rejected) else 'DAILY_NETWORK_UNAVAILABLE'
                        self.connection_reason='connection_recovery'
                        diagnostic=getattr(getattr(self.controller,'connector',None),'diagnostic',{})
                        proof=diagnostic.get('https_current',{}).get('current_proof',{})
                        self._connection_event('connection_failed',error=failure,stage=diagnostic.get('stage'),
                            endpoint_source=diagnostic.get('endpoint_source'),device_error=proof.get('device_error'))
                        if diagnostic.get('endpoint_source')=='last_verified_address_hint' and diagnostic.get('stage')!='complete':
                            self.endpoint_hint=None
                            (self.root/'last-device-endpoint.json').unlink(missing_ok=True)
                        if failure=='NET_CAPTURE_RESERVATION_REJECTED':
                            # This explicit device refusal allocated no wake/PCM.
                            # A prior completed answer may survive a fresh idle connection.
                            renew=bool(self.last_turn and self.last_turn['completed'] and self.controller
                                and self.controller.capture and not self.controller.capture.status()['used'])
                        self._publish('waiting_reconnect',error=failure)
                        # Read-only bootstrap metadata can time out during idle
                        # reconnect; signed restore/install unknowns still block.
                        metadata_timeout=(failure in ('NET_BOOTSTRAP_RESULT_UNKNOWN','NET_BOOTSTRAP_DEADLINE') and self.controller is not None
                            and self.controller.connector.diagnostic.get('stage')=='bootstrap_metadata')
                        current_window_rejected=(failure=='NET_HTTPS_CURRENT_REJECTED'
                            and proof.get('device_error') in ('NET_TLS_CURRENT_NOT_YET_VALID','NET_TLS_CURRENT_EXPIRED')
                            and diagnostic.get('https_current',{}).get('transport',{}).get('peer_verified') is True)
                        if failure not in self.reconnect_errors and not metadata_timeout and not current_window_rejected:raise
                    finally:self._disconnect(preserve_context=renew)
                    if renew and failure!='NET_CAPTURE_RESERVATION_REJECTED':continue
                    self._publish('waiting_reconnect',error=failure)
                    self._wait(backoff);backoff=min(backoff*2,60)
                self._publish('stopped',error=None)
            except (Exception,KeyboardInterrupt) as error:
                failure=error.code if isinstance(error,AgentError) else str(error) if isinstance(error,Rejected) else 'DAILY_SERVICE_FAILED'
                self._publish('blocked',error=failure)
                raise
            finally:
                self.key=None
        return deepcopy(self.state)
