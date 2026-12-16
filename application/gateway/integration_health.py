"""I6 static health facts. It never probes Agent, device, network or secrets."""
from pathlib import Path


GAPS = (
    ('network_trust_required', '网络长期可信绑定、HTTPS与撤销尚未验收'),
    ('device_auto_lease_required', '设备认证唤醒、唯一owner与自动租约尚未接通'),
    ('production_media_owner_required', 'I3独立媒体owner尚未集成生产固件'),
    ('bounded_real_ports_required', '真实网络、采音、ASR和播放端口尚未装配'),
)


def health(config, *, package_root: Path, runtime_available=False,
        port_available=True, interface_available=True):
    root = Path(package_root)
    files = ('gateway/agents/hermes.py', 'gateway/agent_integrated.py',
        'agent-profile/hermes/SOUL.md', 'agent-profile/hermes/config.i4.yaml.example')
    missing = [name for name in files if not (root/name).is_file()]
    reasons = [dict(code=code, message=message) for code, message in GAPS]
    if config.agent == 'openclaw':
        reasons.insert(0, dict(code='unsupported_agent', message='OpenClaw可保留为选择，但当前没有项目监督适配器'))
    elif missing or not runtime_available:
        reasons.insert(0, dict(code='missing_agent', message='项目Hermes文件或显式运行环境就绪证明尚未齐备'))
    if not port_available:
        reasons.append(dict(code='host_port_conflict', message='调用方报告所选本机端口已被占用'))
    if not interface_available:
        reasons.append(dict(code='network_interface_unavailable', message='调用方报告所选网络接口不可用'))
    return dict(status='blocked', agent=config.agent, profile=config.profile,
        configuration_valid=True, runtime_available=runtime_available,
        port_available=port_available, interface_available=interface_available,
        observation='caller_supplied_no_probe', runtime_observation='caller_supplied_no_probe',
        missing_public_files=missing,
        reasons=reasons, live_enabled=False, production_accepted=False,
        real_agent_calls=0, device_actions=0, existing_services_contacted=0)
