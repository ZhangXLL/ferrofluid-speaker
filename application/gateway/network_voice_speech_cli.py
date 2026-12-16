"""Explicit single full voice turn. No continuation of spent text/model instances."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from .agent_adapter import AgentError
from .agent_supervisor import NativeHermes,encoded
from .asr import XunfeiASR
from .core import Rejected
from .hermes_acceptance import MODEL,ProcessHTTPS,ROOT
from .runtime_paths import data_root
ROOT=data_root()
from .network_broker_controller import BoundBrokerController
from .network_broker_mqtt import pinned_mqtt
from .network_voice_text import VoiceTextTurn
from .network_voice_text_cli import KEY_ENV,load_plan as load_text_plan
from .network_voice_speech import BoundVoiceSpeechCandidate,BoundPlaybackCheckCandidate,PLAYBACK_CHECK_TEXT

AUTHORIZATION='VOICE-SPEECH-1-ASR-1-MODEL-16-TTS-NO-RETRY'


def load_plan(path):return load_text_plan(path,instance_prefix='voice-speech-')


def require_unclaimed_instance(plan):
    if (ROOT/'.agent-runtime/voice-speech'/plan['instance']).exists():
        raise AgentError('voice_speech_instance_consumed','admission')


def claim_plan(plan,digest,*,reconcile_owner=False,restore_legacy_mqtt=False,playback_check=False):
    root=ROOT/'.agent-runtime/voice-speech'
    root.mkdir(parents=True,exist_ok=True)
    if root.resolve()!=root.absolute():raise AgentError('voice_speech_state_redirected','config')
    path=root/plan['instance']
    try:path.mkdir()
    except FileExistsError:raise AgentError('voice_speech_instance_consumed','admission') from None
    (path/'manifest.json').write_bytes(encoded(dict(plan_sha256=digest,plan=plan,
        state='claimed_no_resume',asr_limit=0 if playback_check else 1,model_limit=0 if playback_check else 1,
        tts_limit=2 if playback_check else 16,device_action_limit=0,playback_check=playback_check,
        fixed_text_sha256=hashlib.sha256(PLAYBACK_CHECK_TEXT.encode()).hexdigest() if playback_check else None,
        reconcile_previous_boot_owner=reconcile_owner,restore_legacy_mqtt=restore_legacy_mqtt)))
    return path


def prepare_capture(controller,*,reconcile_owner=False):
    if reconcile_owner:
        print('正在按原绑定确认设备已空闲并复核旧会话；本次使用新唤醒，不重放旧采音。',
              file=sys.stderr,flush=True)
        result=controller.reconcile_capture_owner()['owner_recovery']
        if result.get('status') not in ('previous_boot_capture_owner_reconciled','capture_owner_reconciled_idle') and result.get('error')!='NET_CAPTURE_NO_UNKNOWN_OWNER':
            raise Rejected(result.get('error') or 'NET_CAPTURE_OWNER_REVIEW_UNKNOWN')
    return controller.capture_once()


def review_discovery(plan,digest):
    path=ROOT/'.agent-runtime/voice-speech'/plan['instance']
    manifest_raw=(path/'manifest.json').read_bytes();manifest=json.loads(manifest_raw)
    if (manifest.get('plan')!=plan or manifest.get('plan_sha256')!=digest
            or any(path.glob('history.sqlite3*')) or any(path.glob('speech.sqlite3*'))):
        raise AgentError('voice_speech_discovery_recovery_not_eligible','admission')
    raw=(path/'result.json').read_bytes()
    while True:
        result=json.loads(raw);_discovery_failure(result,plan)
        review=hashlib.sha256(manifest_raw+b'\n'+raw).hexdigest()
        record=path/('discovery-review-'+review+'.json')
        if not record.exists():
            return dict(status='voice_speech_discovery_reviewed',instance=plan['instance'],plan_sha256=digest,
                review_sha256=review,previous_error='NET_DISCOVERY_NOT_FOUND',original_result_preserved=True,
                credentials_read=False,state_created=False,network_requests=0,paid_calls=0,production_accepted=False)
        saved=json.loads(record.read_bytes())
        if saved.get('review_sha256')!=review or saved.get('state')!='finished':
            raise AgentError('voice_speech_discovery_recovery_consumed','admission')
        raw=encoded(saved['result'])


def _discovery_failure(r,plan):
    session=r.get('session') or {};broker=session.get('broker') or {};d=session.get('connect_diagnostic') or {}
    zero=('physical_model_attempts','real_asr_calls','real_agent_calls','paid_calls','tts_calls','device_actions')
    if (r.get('instance')!=plan['instance'] or r.get('instance_consumed') is not True
            or r.get('status')!='voice_speech_not_completed' or r.get('error')!='NET_DISCOVERY_NOT_FOUND'
            or any(type(r.get(k)) is not int or r[k]!=0 for k in zero)
            or r.get('capture') is not None or r.get('real_voice_complete') is not False or r.get('cleanup_error')
            or session.get('status')!='broker_session_failed' or session.get('error')!='NET_DISCOVERY_NOT_FOUND'
            or broker.get('running') is not False or broker.get('cleanup_complete') is not True
            or (broker.get('host_id'),broker.get('device_id'),broker.get('binding_epoch'))!=
               (plan['host_id'],plan['device_id'],plan['binding_epoch'])
            or any(session.get(k) is not None for k in ('gateway','device','delivery_diagnostic','capture',
                'wake_observation','wake_prepare_diagnostic','admission_diagnostic','owner_recovery'))
            or session.get('wake_observation_used') is not False or session.get('owner_recovery_used') is not False
            or d.get('stage')!='discovery'
            or any(type(d.get(k)) is not int or d[k]!=0 for k in ('bootstrap_requests','https_requests','automatic_retries'))
            or any(d.get(k) is not False for k in ('time_restore_sent','transaction_created','begin_sent'))):
        raise AgentError('voice_speech_discovery_recovery_not_eligible','admission')


def claim_discovery_recovery(plan,digest,review_sha256):
    review=review_discovery(plan,digest)
    if review_sha256!=review['review_sha256']:
        raise AgentError('voice_speech_discovery_review_changed','admission')
    path=ROOT/'.agent-runtime/voice-speech'/plan['instance']
    try:
        with (path/('discovery-review-'+review_sha256+'.json')).open('xb') as target:
            target.write(encoded(dict(review,state='explicit_discovery_recovery_claimed')))
    except FileExistsError:raise AgentError('voice_speech_discovery_recovery_consumed','admission') from None
    return path


def finish_discovery_recovery(path,review_sha256,summary):
    record=path/('discovery-review-'+review_sha256+'.json')
    saved=json.loads(record.read_bytes())
    # Link each terminal result to its claim, including identical repeated
    # zero-call discovery failures. The original terminal file stays immutable.
    result=dict(summary,discovery_review_sha256=review_sha256)
    record.write_bytes(encoded(dict(saved,state='finished',result=result)))


def run(plan,digest,runtime,*,discovery_review_sha256=None,reconcile_owner=False,restore_legacy_mqtt=False,
        playback_check=False):
    if not discovery_review_sha256:require_unclaimed_instance(plan)
    pinned_mqtt()
    controller=BoundBrokerController(progress=lambda message:print(message,file=sys.stderr,flush=True))
    controller.load(plan)
    t=controller.connector.checker.transcript
    if (t.device_id,t.host_id,t.binding_epoch,t.digest())!=(plan['device_id'],plan['host_id'],
            plan['binding_epoch'],plan['transcript_sha256']):
        raise AgentError('voice_speech_binding_mismatch','admission')
    path=(claim_discovery_recovery(plan,digest,discovery_review_sha256) if discovery_review_sha256
          else claim_plan(plan,digest,reconcile_owner=reconcile_owner,restore_legacy_mqtt=restore_legacy_mqtt,
                          playback_check=playback_check));transport=None
    summary=dict(status='voice_speech_not_completed',production_accepted=False)
    try:
        if playback_check:
            controller.capture_factory=lambda *a,**kw:BoundPlaybackCheckCandidate(*a,
                speech_ledger=path/'speech.sqlite3',**kw)
        else:
            asr=XunfeiASR(plan['asr']);asr.credentials()
            transport=ProcessHTTPS(os.environ.get(KEY_ENV))
            turn=VoiceTextTurn(asr,runtime,transport,database=path/'history.sqlite3',profile=plan['instance'])
            controller.capture_factory=lambda *a,**kw:BoundVoiceSpeechCandidate(*a,turn=turn,
                speech_ledger=path/'speech.sqlite3',**kw)
        controller.start(dict(plan,restore_legacy_mqtt=restore_legacy_mqtt,reset_previous_capture=playback_check))
        if not controller.last_device['connected']:
            controller.stopped.wait(2);controller.device_status()
        if not controller.last_device['connected']:raise AgentError('voice_speech_device_mqtt_not_ready','device')
        prepare_capture(controller,reconcile_owner=reconcile_owner)
        print('已准备一次播报专项：说“你好小智”，等“我在”结束后说“播报检查”，等待固定两段播放。ASR/模型均为0。'
              if playback_check else
              '已准备一次完整语音：说“你好小智”，等提示音完整结束后说一句短句，再等待回答播放完毕。Ctrl+C 停止；失败不重试。',
              file=sys.stderr,flush=True)
        end=time.monotonic()+300
        while time.monotonic()<end:
            status=controller.capture.status()
            if status['used'] and not status['running']:
                summary=dict(status='voice_speech_candidate_completed' if status.get(
                    'real_playback_complete' if playback_check else 'real_voice_complete')
                    else 'voice_speech_not_completed',capture=status,production_accepted=False)
                break
            if controller.stopped.wait(.1):raise AgentError('voice_speech_connection_stopped','network')
        else:raise AgentError('voice_speech_session_deadline','session',submitted='unknown')
    except (Exception,KeyboardInterrupt) as error:
        summary=dict(status='voice_speech_not_completed',error=error.code if isinstance(error,AgentError)
            else str(error) if isinstance(error,Rejected) else 'voice_speech_interrupted' if isinstance(error,KeyboardInterrupt)
            else 'voice_speech_runtime_unknown',production_accepted=False)
    finally:
        try:summary['session']=controller.stop()
        except Exception:summary.update(status='voice_speech_not_completed',cleanup_error='voice_speech_stop_unconfirmed')
        capture=controller.capture.status() if controller.capture else {}
        session=summary.get('session') or {}
        broker=session.get('broker') or {};gateway=session.get('gateway') or {}
        if (capture.get('running') or controller.failure or broker.get('running') is not False
                or broker.get('cleanup_complete') is not True or gateway.get('connected') is not False
                or (session.get('legacy_broker') is not None and
                    (session['legacy_broker'].get('running') is not False or
                     session['legacy_broker'].get('cleanup_complete') is not True))):
            summary['status']='voice_speech_not_completed'
        if transport:transport._key=None
        attempts=transport.attempts if transport else 0
        summary.update(instance=plan['instance'],instance_consumed=True,physical_model_attempts=attempts,
            reconcile_previous_boot_owner=reconcile_owner,restore_legacy_mqtt=restore_legacy_mqtt,
            real_asr_calls=capture.get('asr_calls',0),real_agent_calls=capture.get('agent_calls',0),
            paid_calls='unknown' if attempts or capture.get('asr_calls') or capture.get('tts_calls') else 0,
            automatic_retries=0,tts_calls=capture.get('tts_calls',0),device_actions=0,
            real_voice_complete=summary['status']=='voice_speech_candidate_completed')
        if capture:summary['capture']=capture
        if playback_check:
            complete=summary['real_voice_complete']
            summary.update(status='voice_playback_check_completed' if complete else 'voice_playback_check_not_completed',
                real_playback_complete=complete,real_voice_complete=False,playback_check=True)
        if discovery_review_sha256:
            finish_discovery_recovery(path,discovery_review_sha256,summary)
        else:(path/'result.json').write_bytes(encoded(summary))
    return summary


def main(argv=None):
    p=argparse.ArgumentParser(description='原绑定单次完整语音候选')
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check',action='store_true');mode.add_argument('--run',action='store_true')
    mode.add_argument('--review-discovery',action='store_true')
    p.add_argument('--config',default=str(ROOT/'gateway/voice.speech.example.json'))
    p.add_argument('--stage',default=str(ROOT/'.agent-runtime/hermes-source'))
    p.add_argument('--python');p.add_argument('--authorize');p.add_argument('--plan-sha256')
    p.add_argument('--recover-discovery',action='store_true');p.add_argument('--discovery-review-sha256')
    p.add_argument('--reconcile-owner',action='store_true')
    p.add_argument('--restore-legacy-mqtt',action='store_true')
    args=p.parse_args(argv)
    try:
        plan,digest=load_plan(args.config)
        if ((args.recover_discovery or args.discovery_review_sha256) and not args.run
                or args.recover_discovery!=bool(args.discovery_review_sha256)):
            raise AgentError('voice_speech_explicit_discovery_recovery_required','admission')
        if not args.run and (args.authorize or args.plan_sha256):
            raise AgentError('voice_speech_permit_only_for_run','admission')
        if args.review_discovery and (args.reconcile_owner or args.restore_legacy_mqtt):
            raise AgentError('voice_speech_startup_options_require_check_or_run','admission')
        if args.review_discovery:result=review_discovery(plan,digest)
        elif args.check:
            if args.authorize or args.plan_sha256:raise AgentError('voice_speech_permit_only_for_run','admission')
            result=dict(status='voice_speech_offline_plan_valid',plan_sha256=digest,plan=plan,
                instance_available=not (ROOT/'.agent-runtime/voice-speech'/plan['instance']).exists(),
                reconcile_previous_boot_owner=args.reconcile_owner,restore_legacy_mqtt=args.restore_legacy_mqtt,
                authorization=AUTHORIZATION,credentials_read=False,state_created=False,network_requests=0,
                asr_limit=1,model_limit=1,tts_limit=16,device_actions=0,production_accepted=False)
        else:
            if args.authorize!=AUTHORIZATION or args.plan_sha256!=digest:
                raise AgentError('voice_speech_matching_permit_required','admission')
            if not args.python:raise AgentError('explicit_interpreter_required','config')
            result=run(plan,digest,NativeHermes(args.stage,args.python,model=MODEL),
                discovery_review_sha256=args.discovery_review_sha256,
                reconcile_owner=args.reconcile_owner,restore_legacy_mqtt=args.restore_legacy_mqtt)
        print(json.dumps(result,ensure_ascii=False))
        return 0 if result['status'] in ('voice_speech_offline_plan_valid','voice_speech_candidate_completed',
                                        'voice_speech_discovery_reviewed') else 2
    except (Exception,KeyboardInterrupt) as error:
        print(json.dumps(dict(status='voice_speech_not_completed',error=error.code if isinstance(error,AgentError)
            else str(error) if isinstance(error,Rejected) else 'voice_speech_configuration_or_runtime_failed',
            automatic_retries=0,production_accepted=False),ensure_ascii=False));return 2


if __name__=='__main__':raise SystemExit(main())
