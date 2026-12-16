"""I5 offline auto-session CLI. No live/daemon/device service startup option."""
import argparse
from dataclasses import asdict,replace
import json
from pathlib import Path
import tempfile
from .agent_adapter import Budget,AgentError
from .agent_network import CONTRACT,denied
from .agent_service import ServiceBudget
from .agent_service_fixture import SessionFixture,FixtureSource,LONG_ANSWER
from .speech_queue import SpeechBudget

SCENARIOS=('normal','follow','silence','local','idle','replay','auth','endpoint','open_unknown',
    'release_unknown','late_listen','media_unknown','cancel','limit','lease_expired')
COUNTERS=dict(real_agent_calls=0,paid_calls=0,real_asr_calls=0,real_tts_calls=0,real_weather_calls=0,
    background_requests=0,device_actions=0,existing_services_contacted=0,production_accepted=False,cost_usd=None)


def configuration(path):
    path=Path(path)
    if path.stat().st_size>8192:denied('auto_config_invalid')
    from .agents.hermes import strict_json
    body=strict_json(path.read_text(encoding='utf-8'))
    if (not isinstance(body,dict) or set(body)!={'contract','mode','real_admission','auto_transport','service_budget','agent_budget','speech_budget'}
            or body['contract']!=CONTRACT or body['mode']!='offline_owned_fixture'
            or body['real_admission'] is not False or body['auto_transport']!='unavailable'):denied('auto_config_real_admission_closed')
    try:
        service=ServiceBudget(**body['service_budget']);agent=Budget(**body['agent_budget']);speech=SpeechBudget(**body['speech_budget'])
    except (TypeError,ValueError):denied('auto_config_invalid')
    if (agent.model_requests>3 or agent.tool_calls>2 or agent.wall_seconds>45 or agent.output_bytes>16384
            or agent.output_tokens>2048 or agent.events>256):denied('auto_budget_invalid')
    return service,agent,speech


def rehearse(scenario,config='gateway/agent-service.config.example.json'):
    service,agent,speech=configuration(config)
    device_scenario={'open_unknown':'open_unknown','release_unknown':'release_unknown','late_listen':'late_listen',
        'media_unknown':'media_unknown','cancel':'cancel_media','silence':'silence'}.get(scenario,'normal')
    follow=1 if scenario in ('follow','late_listen','media_unknown','lease_expired') else 9 if scenario=='limit' else 0
    with tempfile.TemporaryDirectory(prefix='ff-i5-demo-') as root:
        f=SessionFixture(root,scenario=device_scenario,follow=follow,budget=service,agent_budget=agent,speech_budget=speech)
        try:
            if scenario=='local':f.agent.available=False
            if scenario=='auth':f.network.authenticated=False
            if scenario=='endpoint':f.asr.hook=lambda:setattr(f.network,'value',replace(f.network.value,binding_revision=2))
            if scenario=='lease_expired':f.agent.hook=lambda:f.clock.sleep(121)
            if scenario=='idle':
                f.service.budget=replace(service,source_polls=3)
                result=f.service.serve(FixtureSource());expected='limit_reached'
            else:
                wake=f.network.wake();result=f.service.handle(wake)
                if scenario=='replay':
                    if result['status']!='completed':denied('auto_fixture_first_turn_failed')
                    result=f.service.handle(wake)
                expected={'silence':'silence','local':'local','auth':'rejected','replay':'rejected','endpoint':'unknown',
                    'open_unknown':'unknown','release_unknown':'unknown','late_listen':'unknown','media_unknown':'unknown',
                    'cancel':'cancelled','limit':'limit_reached'}.get(scenario,'completed')
            passed=result['status']==expected
            if scenario=='replay':passed=passed and result['reason']=='wake_replayed_or_stale' and f.device.calls.count('open')==1
            if scenario=='idle':passed=passed and not f.device.calls and result['wakes']==0
            if scenario=='auth':passed=passed and not f.device.calls
            if scenario=='follow':passed=passed and len(result['turns'])==2 and len(f.asr.calls)==2
            if scenario=='limit':passed=passed and len(f.agent.hosts)==service.max_turns and f.device.calls.count('listen')==service.max_turns-1
            if scenario=='lease_expired':passed=passed and 'listen' not in f.device.calls
            for turn in result.get('turns',[]):
                passed=passed and turn['text']==LONG_ANSWER and turn['truncated'] is False
            return dict(mode='i5_offline_service_ports',scenario=scenario,passed=passed,result=result,
                simulated_agent_turns=len(f.agent.hosts),simulated_asr_calls=len(f.asr.calls),
                simulated_open_calls=f.device.calls.count('open'),simulated_listen_calls=f.device.calls.count('listen'),
                simulated_release_calls=f.device.calls.count('release'),**COUNTERS)
        finally:f.close()


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--check-config',metavar='JSON')
    group.add_argument('--demo',action='store_true')
    parser.add_argument('--config',default='gateway/agent-service.config.example.json')
    parser.add_argument('--scenario',choices=SCENARIOS,default='normal')
    args=parser.parse_args(argv)
    from .offline_agent_checks import owned_network_only
    try:
        with owned_network_only():
            if args.check_config:
                service,agent,speech=configuration(args.check_config)
                result=dict(status='configuration_valid',contract=CONTRACT,auto_transport='unavailable',
                    service_budget=asdict(service),agent_budget=asdict(agent),speech_budget=asdict(speech),**COUNTERS)
            else:result=rehearse(args.scenario,args.config)
        print(json.dumps(result,ensure_ascii=False));return 0 if result.get('passed',True) else 1
    except (AgentError,OSError,ValueError) as exc:
        print(json.dumps(dict(status='failed',reason=exc.code if isinstance(exc,AgentError) else 'auto_config_or_fixture_invalid',**COUNTERS)));return 1


if __name__=='__main__':raise SystemExit(main())
