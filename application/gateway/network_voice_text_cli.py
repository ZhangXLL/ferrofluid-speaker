"""One explicit fresh capture and paid text turn; --check/--rehearse stay offline."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

from .agent_adapter import AgentError, bounded_id
from .agent_supervisor import NativeHermes, encoded
from .agents.hermes import strict_json
from .asr import XunfeiASR
from .core import Rejected
from .hermes_acceptance import MODEL, ProcessHTTPS, ROOT
from .network_broker_controller import BoundBrokerController
from .network_broker_mqtt import pinned_mqtt
from .network_discovery import Interface
from .network_interfaces import InterfaceSelection
from .network_voice_text import BoundVoiceTextCandidate, VoiceTextTurn

AUTHORIZATION='VOICE-TEXT-1-ASR-1-MODEL-NO-RETRY'
KEY_ENV='FERRO_VOICE_DEEPSEEK_KEY'
STAGING=Path.home()/'.codex/agent-staging'


def load_plan(path,*,instance_prefix='voice-text-'):
    with Path(path).open('rb') as source:raw=source.read(8193)
    value=strict_json(raw.removeprefix(b'\xef\xbb\xbf'))
    keys={'schema','instance','project_root','device_id','host_id','binding_epoch','transcript_sha256',
          'interface','interface_ip','interface_cidr','asr'}
    if (len(raw)>8192 or not isinstance(value,dict) or set(value)!=keys
            or type(value['schema']) is not int or value['schema']!=1
            or type(value['binding_epoch']) is not int or value['binding_epoch']<1
            or any(not isinstance(value[k],str) or not value[k] for k in keys-{'schema','binding_epoch','asr'})
            or not bounded_id(value['instance']).startswith(instance_prefix)):
        raise AgentError('voice_text_plan_invalid','config')
    XunfeiASR(value['asr'])
    Interface(value['interface'],value['interface_ip'],value['interface_cidr']).network()
    return value,hashlib.sha256(encoded(value)).hexdigest()


def claim_plan(plan,digest):
    root=ROOT/'.agent-runtime'/'voice-text'
    root.mkdir(parents=True,exist_ok=True)
    if root.resolve()!=root.absolute():raise AgentError('voice_text_state_redirected','config')
    path=root/plan['instance']
    try:path.mkdir()
    except FileExistsError:raise AgentError('voice_text_instance_consumed','admission') from None
    (path/'manifest.json').write_bytes(encoded(dict(plan_sha256=digest,plan=plan,
        state='claimed_no_resume',asr_limit=1,model_limit=1,tts_limit=0,device_action_limit=0)))
    return path


def _startup_failure_eligible(result,instance):
    session=result.get('session',{})
    broker,gateway=session.get('broker') or {},session.get('gateway') or {}
    zero_fields=('physical_model_attempts','real_asr_calls','real_agent_calls','paid_calls','device_actions','tts_calls')
    dependency_failure=(result.get('error')=='NET_BROKER_PAHO_2_1_0_REQUIRED'
        and session.get('error')=='NET_BROKER_PAHO_2_1_0_REQUIRED'
        and gateway.get('peer_verified') is False)
    delivery=session.get('delivery_diagnostic') or {}
    transport=delivery.get('transport') or {}
    interrupted_status=(result.get('error')=='voice_text_interrupted' and session.get('error') is None
        and delivery.get('operation')=='status' and delivery.get('requests')==1
        and type(transport.get('sent_bytes')) is int and transport['sent_bytes']==0
        and transport.get('stage') in ('tcp_connect','tls_handshake'))
    capture=session.get('capture') or {}
    voice=capture.get('voice_text') or {}
    wake=session.get('wake_observation') or {}
    precloud_capture=(session.get('error') is None and result.get('capture')==capture
        and capture.get('status')=='bound_capture_candidate_failed' and capture.get('error')=='NET_CAPTURE_NOT_READY'
        and capture.get('used') is True and capture.get('running') is False
        and capture.get('download_attempted') is False and capture.get('lease_released') is True
        and capture.get('owner_state')=='unknown' and voice.get('stage')=='waiting_pcm'
        and all(type(capture.get(k)) is int and capture[k]==0 for k in ('asr_calls','agent_calls','tts_calls','device_actions'))
        and all(type(voice.get(k)) is int and voice[k]==0 for k in ('asr_calls','agent_calls','model_requests','tool_calls'))
        and any(v.get('capture_state')=='idle' and v.get('capture_reason')=='audio_gap'
                for v in capture.get('capture_observations',[]))
        and session.get('wake_observation_used') is True and wake.get('accepted')==1 and wake.get('error') is None
        and bool(wake.get('wake_id')) and bool((session.get('device') or {}).get('boot_id')))
    if (result.get('instance')!=instance or result.get('instance_consumed') is not True
            or result.get('status')!='voice_text_not_completed'
            or not (dependency_failure or interrupted_status or precloud_capture)
            or any(type(result.get(k)) is not int or result[k]!=0 for k in zero_fields)
            or broker.get('running') is not False or broker.get('cleanup_complete') is not True
            or gateway.get('connected') is not False
            or (not precloud_capture and (session.get('device') is not None or session.get('capture') is not None
                or session.get('wake_observation_used') is not False or session.get('owner_recovery_used') is not False))):
        raise AgentError('voice_text_startup_recovery_not_eligible','admission')
    return precloud_capture


def _closed_capture_owner(plan,result):
    from contextlib import closing
    path=STAGING/('ferrofluid-owner-'+plan['host_id']+'-'+plan['device_id'])/'owner.sqlite'
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        rows=db.execute('SELECT wake,boot,owner,state,epoch,request FROM wake_claims WHERE device=? ORDER BY rowid',
                        (plan['device_id'],)).fetchall()
    session=result['session']
    if (not rows or any(row[3] not in ('closed','local') for row in rows)
            or not any(row[:4]==(session['wake_observation']['wake_id'],session['device']['boot_id'],'cloud','closed')
                       for row in rows)):
        raise AgentError('voice_text_capture_owner_review_required','admission')
    return dict(owner_evidence_sha256=hashlib.sha256(encoded(rows)).hexdigest(),
                excluded_boot_ids=sorted({row[1] for row in rows}))


def review_startup(plan,digest):
    path=ROOT/'.agent-runtime'/'voice-text'/plan['instance']
    manifest_raw=(path/'manifest.json').read_bytes()
    manifest=strict_json(manifest_raw)
    if (manifest.get('plan')!=plan or manifest.get('plan_sha256')!=digest
            or any(path.glob('history.sqlite3*'))):
        raise AgentError('voice_text_startup_recovery_not_eligible','admission')
    result_raw=(path/'result.json').read_bytes()
    previous_file='result.json'
    legacy=path/'startup-recovery.json'
    while True:
        result=strict_json(result_raw)
        capture_failed=_startup_failure_eligible(result,plan['instance'])
        review_sha256=hashlib.sha256(encoded(dict(plan_sha256=digest,
            manifest_sha256=hashlib.sha256(manifest_raw).hexdigest(),
            result_sha256=hashlib.sha256(result_raw).hexdigest()))).hexdigest()
        # Preserve and follow the earlier format's completed attempt, too.
        if previous_file=='result.json' and legacy.exists():
            if strict_json(legacy.read_bytes()).get('review_sha256')!=review_sha256:
                raise AgentError('voice_text_startup_review_changed','admission')
            previous_file='startup-recovery-result.json'
            if not (path/previous_file).exists():
                raise AgentError('voice_text_startup_recovery_consumed','admission')
            result_raw=(path/previous_file).read_bytes()
            continue
        claim=path/('startup-review-'+review_sha256+'.json')
        if not claim.exists():
            owner=_closed_capture_owner(plan,result) if capture_failed else {}
            claim_sha256=review_sha256
            # Keep the claim keyed by the terminal result even if owner rows
            # later change; otherwise a completed cloud call could be bypassed.
            if owner:review_sha256=hashlib.sha256(encoded(dict(result_review=review_sha256,**owner))).hexdigest()
            return dict(status='voice_text_startup_reviewed',instance=plan['instance'],plan_sha256=digest,
                review_sha256=review_sha256,claim_sha256=claim_sha256,
                previous_error=result.get('error') or result['capture']['error'],previous_result_file=previous_file,
                **owner,
                asr_calls=0,model_attempts=0,broker_stopped=True,cleanup_complete=True,
                original_result_preserved=True,state_created=False,credentials_read=False,
                network_requests=0,paid_calls=0,production_accepted=False)
        record=strict_json(claim.read_bytes())
        if record.get('claim_sha256',record.get('review_sha256'))!=review_sha256 or record.get('state')!='finished':
            raise AgentError('voice_text_startup_recovery_consumed','admission')
        result_raw=encoded(record['result']);previous_file=claim.name


def claim_startup_recovery(plan,digest,review_sha256):
    review=review_startup(plan,digest)
    if review_sha256!=review['review_sha256']:
        raise AgentError('voice_text_startup_review_changed','admission')
    path=ROOT/'.agent-runtime'/'voice-text'/plan['instance']
    try:
        with (path/('startup-review-'+review['claim_sha256']+'.json')).open('xb') as target:
            target.write(encoded(dict(review,state='explicit_startup_recovery_claimed',
                asr_limit=1,model_limit=1,automatic_retries=0)))
    except FileExistsError:raise AgentError('voice_text_startup_recovery_consumed','admission') from None
    return path


def finish_startup_recovery(path,review_sha256,summary,*,claim_sha256=None):
    record_path=path/('startup-review-'+(claim_sha256 or review_sha256)+'.json')
    record=strict_json(record_path.read_bytes())
    summary=dict(summary,startup_review_sha256=review_sha256)
    record_path.write_bytes(encoded(dict(record,state='finished',result=summary)))


def run(plan,digest,runtime,*,startup_review_sha256=None):
    pinned_mqtt()
    controller=BoundBrokerController(progress=lambda message:print(message,file=sys.stderr,flush=True))
    controller.load(plan)
    t=controller.connector.checker.transcript
    if (t.device_id,t.host_id,t.binding_epoch,t.digest())!=(plan['device_id'],plan['host_id'],
            plan['binding_epoch'],plan['transcript_sha256']):
        raise AgentError('voice_text_binding_mismatch','admission')
    InterfaceSelection(Interface(plan['interface'],plan['interface_ip'],plan['interface_cidr']))
    review=review_startup(plan,digest) if startup_review_sha256 else {}
    path=(claim_startup_recovery(plan,digest,startup_review_sha256) if startup_review_sha256
          else claim_plan(plan,digest))
    transport=None
    summary=dict(status='voice_text_not_completed',production_accepted=False)
    try:
        asr=XunfeiASR(plan['asr'])
        asr.credentials()
        transport=ProcessHTTPS(os.environ.get(KEY_ENV))
        turn=VoiceTextTurn(asr,runtime,transport,database=path/'history.sqlite3',profile=plan['instance'])
        controller.capture_factory=lambda *args,**kwargs:BoundVoiceTextCandidate(*args,turn=turn,**kwargs)
        controller.start(plan)
        if controller.last_device['boot_id'] in review.get('excluded_boot_ids',[]):
            raise AgentError('voice_text_fresh_boot_required','device')
        if not controller.last_device['connected']:
            controller.stopped.wait(2)
            controller.device_status()
        if not controller.last_device['connected']:raise AgentError('voice_text_device_mqtt_not_ready','device')
        controller.capture_once()
        print('已准备一次新采音：说“你好小智”，等提示音完整结束后说一句短句。失败不重试；Ctrl+C 停止。',
              file=sys.stderr,flush=True)
        end=time.monotonic()+120
        while time.monotonic()<end:
            status=controller.capture.status()
            if status['used'] and not status['running']:
                summary=dict(status='voice_text_candidate_completed' if status['status']=='bound_voice_text_candidate_completed'
                    and status.get('lease_released') and status.get('owner_state')=='closed' else 'voice_text_not_completed',
                    capture=status,production_accepted=False)
                break
            if controller.stopped.wait(.1):raise AgentError('voice_text_connection_stopped','network')
        else:raise AgentError('voice_text_session_deadline','session',submitted='unknown')
    except (Exception,KeyboardInterrupt) as error:
        summary=dict(status='voice_text_not_completed',error=error.code if isinstance(error,AgentError)
            else str(error) if isinstance(error,Rejected) else 'voice_text_interrupted' if isinstance(error,KeyboardInterrupt)
            else 'voice_text_runtime_unknown',production_accepted=False)
    finally:
        try:summary['session']=controller.stop()
        except Exception:summary.update(status='voice_text_not_completed',cleanup_error='voice_text_stop_unconfirmed')
        if controller.capture and controller.capture.status()['running']:
            summary.update(status='voice_text_not_completed',cleanup_error='voice_text_worker_stop_unconfirmed')
        if controller.failure:summary['status']='voice_text_not_completed'
        if transport:transport._key=None
        attempts=transport.attempts if transport else 0
        capture=controller.capture.status() if controller.capture else {}
        summary.update(instance=plan['instance'],instance_consumed=True,physical_model_attempts=attempts,
            real_asr_calls=capture.get('asr_calls',0),real_agent_calls=capture.get('agent_calls',0),
            paid_calls='unknown' if attempts or capture.get('asr_calls') else 0,
            automatic_retries=0,tts_calls=0,device_actions=0,real_voice_complete=False)
        summary['startup_recovery']=startup_review_sha256 is not None
        if startup_review_sha256:
            finish_startup_recovery(path,startup_review_sha256,summary,claim_sha256=review['claim_sha256'])
        else:(path/'result.json').write_bytes(encoded(summary))
    return summary


def main(argv=None):
    parser=argparse.ArgumentParser(description='绑定设备单次语音转文字回答候选')
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check',action='store_true')
    mode.add_argument('--review-startup',action='store_true')
    mode.add_argument('--rehearse',action='store_true')
    mode.add_argument('--run',action='store_true')
    parser.add_argument('--config',default='gateway/voice.text.example.json')
    parser.add_argument('--stage',default='.agent-runtime/hermes-source')
    parser.add_argument('--python')
    parser.add_argument('--authorize')
    parser.add_argument('--plan-sha256')
    parser.add_argument('--recover-startup',action='store_true')
    parser.add_argument('--startup-review-sha256')
    args=parser.parse_args(argv)
    try:
        plan,digest=load_plan(args.config)
        if args.run and (args.authorize!=AUTHORIZATION or args.plan_sha256!=digest):
            raise AgentError('voice_text_matching_permit_required','admission')
        if not args.run and (args.authorize or args.plan_sha256):
            raise AgentError('voice_text_permit_only_for_run','admission')
        if ((args.recover_startup or args.startup_review_sha256) and not args.run
                or args.recover_startup!=bool(args.startup_review_sha256)):
            raise AgentError('voice_text_explicit_startup_recovery_required','admission')
        if args.review_startup:
            result=review_startup(plan,digest)
        elif args.check:
            result=dict(status='voice_text_offline_plan_valid',plan_sha256=digest,plan=plan,
                authorization=AUTHORIZATION,credential_env=KEY_ENV,credentials_read=False,state_created=False,
                asr_limit=1,model_limit=1,tts_limit=0,device_actions=0,network_requests=0,paid_calls=0,
                production_accepted=False)
        else:
            if not args.python:raise AgentError('explicit_interpreter_required','config')
            runtime=NativeHermes(args.stage,args.python,model=MODEL)
            if args.rehearse:
                from .network_voice_text_rehearsal import rehearse
                from .offline_agent_checks import owned_network_only
                with tempfile.TemporaryDirectory(prefix='ff-voice-text-rehearsal-') as temp,owned_network_only():
                    result=rehearse(runtime,Path(temp)/'history.sqlite3')
            else:result=run(plan,digest,runtime,startup_review_sha256=args.startup_review_sha256)
        print(json.dumps(result,ensure_ascii=False))
        return 0 if result['status'] in ('voice_text_offline_plan_valid','voice_text_native_rehearsal_passed',
                                        'voice_text_candidate_completed','voice_text_startup_reviewed') else 2
    except (Exception,KeyboardInterrupt) as error:
        result=dict(status='voice_text_not_completed',error=error.code if isinstance(error,AgentError)
            else str(error) if isinstance(error,Rejected) else 'voice_text_configuration_or_runtime_failed',
            automatic_retries=0,production_accepted=False)
        print(json.dumps(result,ensure_ascii=False));return 2


if __name__=='__main__':raise SystemExit(main())
