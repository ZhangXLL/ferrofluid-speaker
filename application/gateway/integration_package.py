"""Public I6 candidate packaging and version pointers; never installs services."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import tempfile

from .hermes_stage import REVISION, FILE_MAP_SHA256

MODULES = (
    '__init__', 'integration_config', 'integration_health', 'integration_cli',
    'integration_ui', 'integration_lifecycle', 'integration_fixture_worker',
    'integration_package', 'agent_adapter', 'agent_config', 'agent_network',
    'agent_service', 'agent_service_cli', 'agent_service_fixture', 'session_owner',
    'agent_integrated', 'agent_supervisor', 'agent_native', 'agent_native_fixture',
    'agent_bridge', 'agent_bridge_supervisor', 'agent_bridge_fixture', 'agent_tools',
    'agent_weather', 'hermes_worker', 'hermes_fixture', 'hermes_stage',
    'hermes_acceptance', 'hermes_https_worker',
    'network_voice_text', 'network_voice_text_cli', 'network_voice_text_rehearsal',
    'network_voice_speech', 'network_voice_speech_cli',
    'network_daily_voice', 'daily_voice_startup', 'personal_hermes', 'personal_hermes_worker', 'personal_hermes_job',
    'personal_device_tools', 'conversation_words', 'personal_ha', 'runtime_paths', 'daily_deployment',
    'computer_migration', 'computer_migration_ui', 'network_setup_wireless',
    'first_install', 'first_install_ui', 'manual_ir', 'ir_management',
    'ha_integration', 'ha_integration_ui', 'ha_ir_bridge', 'fluid_modes', 'fluid_network',
    'offline_agent_checks', 'speech_queue', 'continuous_queue', 'speech_render', 'speech_fixture',
    'speech_group_client', 'settings', 'local_settings', 'assistant_provider',
    'assistant', 'asr', 'chat_provider', 'chat', 'conversation',
    'conversation_context', 'conversation_provider', 'conversation_dialog',
    'core', 'dialog', 'transport', 'providers',
    'network_setup_serial', 'network_setup', 'network_enrollment',
    'network_pairing_store', 'network_pairing_contract', 'network_identity',
    'network_security2', 'network_security2_compat',
    'network_broker', 'network_broker_cli', 'network_current',
    'network_pairing_project', 'network_setup_worker', 'network_bound_check', 'network_time_recovery',
    'network_https', 'network_tls', 'network_endpoint_candidate',
    'network_bootstrap', 'network_discovery', 'network_connect', 'network_connection_lifecycle', 'network_interfaces',
    'network_connection_monitor',
    'network_broker_runtime', 'network_legacy_broker',
    'network_broker_delivery',
    'network_broker_mqtt', 'network_broker_controller', 'network_broker_ui', 'network_wake', 'network_capture',
    'network_certificate_renewal',
    'network_transport_admission',
    'auto_session_https', 'auto_session_wire',
)
PUBLIC_FILES = tuple('gateway/'+name+'.py' for name in MODULES) + (
    'gateway/onboarding.html',
    'third_party/pyserial/pyserial-3.5-py2.py3-none-any.whl', 'third_party/pyserial/LICENSE.txt', 'third_party/pyserial/upstream-manifest.json',
    *('gateway/fluid_modes_assets/'+n for n in ('index.html', 'app.js', 'style.css')),
    'tools/start-daily-voice.py', 'tools/manage-daily-install.py', 'gateway/requirements-daily.txt',
    'gateway/agents/__init__.py', 'gateway/agents/hermes.py',
    'gateway/agents/fake_hermes.py', 'gateway/integration.config.example.json',
    'gateway/agent-service.config.example.json', 'gateway/agent.config.example.json',
    'gateway/weather.config.example.json', 'gateway/config.example.json',
    'gateway/assistant.config.example.json', 'gateway/asr.config.example.json', 'gateway/voice.text.example.json', 'gateway/voice.speech.example.json',
    'gateway/chat.config.example.json', 'gateway/conversation.config.example.json',
    'gateway/requirements.txt', 'gateway/requirements-asr.txt',
    'gateway/requirements-agent-i4.txt', 'gateway/requirements-network.txt',
    'gateway/requirements-setup.txt', 'firmware/security2/compatibility.json',
    *('third_party/esp-idf-security2/'+n for n in ('LICENSE', 'examples/protocols/esp_local_ctrl/scripts/security/security.py', 'examples/protocols/esp_local_ctrl/scripts/security/security2.py', 'examples/protocols/esp_local_ctrl/scripts/security/srp6a.py', 'examples/protocols/esp_local_ctrl/scripts/proto/__init__.py', 'examples/protocols/esp_local_ctrl/scripts/utils/__init__.py', 'examples/protocols/esp_local_ctrl/scripts/utils/convenience.py', 'components/protocomm/python/constants_pb2.py', 'components/protocomm/python/sec0_pb2.py', 'components/protocomm/python/sec1_pb2.py', 'components/protocomm/python/sec2_pb2.py', 'components/protocomm/python/session_pb2.py', 'upstream-manifest.json')),
    'agent-profile/hermes/SOUL.md',
    'agent-profile/hermes/SOUL.i4.md', 'agent-profile/hermes/config.yaml.example',
    'agent-profile/hermes/config.i4.yaml.example',
    'agent-profile/hermes/environment.names.example.json',
    'agent-profile/hermes/tools.i2.example.json',
)
MARKER = '.ferrofluid-i6-candidate.json'
BLOCKERS = ['network_trusted_binding_required', 'device_auto_lease_required',
    'production_media_owner_required', 'real_ports_acceptance_required']


class PackageError(ValueError):
    pass


def build_package(source_root, output_dir):
    source, output = Path(source_root).resolve(), Path(output_dir).resolve()
    _empty_output(output)
    files = {name: (source/name).read_bytes() for name in PUBLIC_FILES}
    files['start-i6.ps1'] = _launcher().encode('utf-8')
    files['README-I6.txt'] = _readme().encode('utf-8')
    digests = {name: _sha(data) for name, data in sorted(files.items())}
    manifest = dict(schema=1, package_id=_package_id(digests), files=digests,
        version_lock=dict(hermes_revision=REVISION, hermes_file_map_sha256=FILE_MAP_SHA256,
            python='>=3.10', dependencies_bundled=False,
            dependency_declarations={name:files[name].decode('utf-8') for name in PUBLIC_FILES
                if name.startswith('gateway/requirements')}),
        production_accepted=False, live_admission_open=False)
    output.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        target = output/name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    _write_json(output/'package-manifest.json', manifest)
    return manifest


def verify_package(package_dir):
    package = Path(package_dir).resolve()
    manifest = _read_json(package/'package-manifest.json')
    _manifest(manifest)
    for name, digest in manifest['files'].items():
        if _sha((package/name).read_bytes()) != digest:
            raise PackageError('package_file_changed')
    declarations = {name:(package/name).read_bytes().decode('utf-8') for name in PUBLIC_FILES
        if name.startswith('gateway/requirements')}
    if manifest['version_lock'].get('dependency_declarations') != declarations:
        raise PackageError('package_dependency_lock_changed')
    actual = {p.relative_to(package).as_posix() for p in package.rglob('*')
        if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc'}
    if actual != set(manifest['files']) | {'package-manifest.json'}:
        raise PackageError('package_extra_files')
    return manifest


def install_plan(package_dir, target_dir):
    manifest = verify_package(package_dir)
    target = Path(target_dir).resolve()
    return dict(mode='i6_candidate_install_plan', package_id=manifest['package_id'],
        target=str(target), actions=['verify_public_package', 'copy_version_directory',
            'retain_previous_version', 'replace_candidate_current_pointer'],
        system_actions=[], services_started=0, credential_files_copied=0,
        device_actions=0, production_accepted=False, live_enabled=False,
        blockers=BLOCKERS)


def activate_package(package_dir, target_dir):
    package, target = Path(package_dir).resolve(), Path(target_dir).resolve()
    manifest = verify_package(package)
    _candidate_root(target)
    pointer = _pointer(target)
    release = target/'versions'/manifest['package_id']
    if not release.exists():
        staging = Path(tempfile.mkdtemp(prefix='.candidate-', dir=target/'versions'))
        try:
            shutil.copytree(package, staging, dirs_exist_ok=True,
                ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            verify_package(staging)
            os.replace(staging, release)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    else:
        verify_package(release)
    if pointer['current'] != manifest['package_id']:
        _atomic_pointer(target, dict(schema=1, current=manifest['package_id'],
            previous=pointer['current']))
    return dict(mode='i6_candidate_activated', package_id=manifest['package_id'],
        previous=_pointer(target)['previous'], production_accepted=False,
        services_started=0, device_actions=0)


def rollback_package(target_dir):
    target = Path(target_dir).resolve()
    _owned_root(target)
    pointer = _pointer(target)
    previous = pointer['previous']
    if previous is None:
        raise PackageError('candidate_no_previous_version')
    verify_package(target/'versions'/previous)
    _atomic_pointer(target, dict(schema=1, current=previous, previous=pointer['current']))
    return dict(mode='i6_candidate_rolled_back', package_id=previous,
        previous=pointer['current'], production_accepted=False,
        services_started=0, device_actions=0)


def _empty_output(output):
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise PackageError('package_output_not_empty')


def _manifest(value):
    if (not isinstance(value, dict) or value.get('schema') != 1
            or value.get('production_accepted') is not False
            or value.get('live_admission_open') is not False
            or not isinstance(value.get('files'), dict) or not value['files']):
        raise PackageError('package_manifest_invalid')
    expected = set(PUBLIC_FILES) | {'start-i6.ps1', 'README-I6.txt'}
    if set(value['files']) != expected:
        raise PackageError('package_manifest_files_invalid')
    for name, digest in value['files'].items():
        path = PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts or not isinstance(digest,str) or len(digest)!=64:
            raise PackageError('package_manifest_invalid')
    if value.get('package_id') != _package_id(value['files']):
        raise PackageError('package_identity_invalid')
    lock = value.get('version_lock', {})
    if (lock.get('hermes_revision') != REVISION or lock.get('hermes_file_map_sha256') != FILE_MAP_SHA256
            or lock.get('dependencies_bundled') is not False or lock.get('python') != '>=3.10'):
        raise PackageError('package_hermes_version_mismatch')


def _candidate_root(target):
    if target.exists() and any(target.iterdir()):
        _owned_root(target)
    else:
        target.mkdir(parents=True, exist_ok=True)
        _write_json(target/MARKER, dict(schema=1, kind='i6_public_candidate'))
    (target/'versions').mkdir(exist_ok=True)


def _owned_root(target):
    if _read_json(target/MARKER) != dict(schema=1, kind='i6_public_candidate'):
        raise PackageError('candidate_target_not_owned')


def _pointer(target):
    path = target/'current.json'
    if not path.exists():
        return dict(schema=1, current=None, previous=None)
    value = _read_json(path)
    if not isinstance(value,dict) or set(value) != {'schema','current','previous'} or value['schema'] != 1:
        raise PackageError('candidate_pointer_invalid')
    for key in ('current','previous'):
        item=value[key]
        if item is not None and (not isinstance(item,str) or len(item)!=64
                or any(c not in '0123456789abcdef' for c in item)):
            raise PackageError('candidate_pointer_invalid')
    return value


def _atomic_pointer(target, value):
    handle, temp = tempfile.mkstemp(prefix='.current-', suffix='.json', dir=target)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
        os.replace(temp, target/'current.json')
    finally:
        if Path(temp).exists():
            Path(temp).unlink()


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (ValueError, OSError):
        raise PackageError('package_metadata_unavailable') from None


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _package_id(files):
    return _sha(json.dumps(files, sort_keys=True, separators=(',', ':')).encode())


def _launcher():
    return '''param(
    [Parameter(Mandatory=$true)][string]$PythonPath,
    [ValidateSet('Window','Status')][string]$Action='Window'
)
$ErrorActionPreference='Stop'
Set-Location -LiteralPath $PSScriptRoot
# Window setup needs the declared network dependencies and the external pinned
# ESP-IDF Python source tree; this public candidate does not install either.
if ($Action -eq 'Status') {
    & $PythonPath -m gateway.integration_cli --status --config 'gateway/integration.config.example.json'
} else {
    & $PythonPath -m gateway.integration_cli --window --config 'gateway/integration.config.example.json'
}
exit $LASTEXITCODE
'''


def _readme():
    return '''I6 public offline candidate. Generated by tools/build-i6-package.py.
Run .\\start-i6.ps1 -PythonPath <an explicitly chosen Python interpreter>.
The default Window action opens project settings without starting a real Agent,
service or device. Add -Action Status for the offline health-only CLI check.
Hermes source and dependency interpreters are NOT bundled. The manifest locks
the public source revision and dependency declarations, not an installed runtime.
First-time pairing UI imports require cryptography from requirements-network.txt.
Explicit local USB setup also requires pyserial==3.5 from requirements-setup.txt.
The local development setup uses the explicit IDF Python for an owned serial
worker when the protocol/UI interpreter has no pyserial; the worker starts only
after the user clicks Start and never resets or flashes the device. Its path
is external and is not a standalone-installation promise.
Prepare Local creates one independent project host identity and an unstarted
managed Broker candidate; the Broker ID/SPKI are loaded automatically. An
existing prepared project can be loaded without opening a device or service.
Managed Broker preparation creates only an independent candidate; the official
mosquitto_passwd.exe tool is external. No Broker executable, runtime private
key, credentials, service installation or live MQTT authorization is bundled.
Security2 requires the separately available pinned ESP-IDF 6.0.2 Python source
tree at C:/esp/v6.0.2/esp-idf and its protobuf/cryptography dependencies. Only the
public compatibility metadata is bundled; no SDK, D-drive runtime, venv, C
fixture executable or network test fixture is copied. This is not a standalone
runtime distribution. A supplied Python interpreter must already have the
required packages. Nothing is downloaded or pip-installed automatically.
Opening the Window does not pair or open a serial port. Pairing requires an
explicitly selected local port and user start/confirmation; hardware acceptance
and firmware compatibility remain separate gates.
Candidate activation changes only versions/ and current.json in an explicitly
owned target. Rollback restores a prior public version, never private settings,
memory, owner state or Ledger. No Windows service/task/firewall installation.
Production remains blocked by trusted pairing, device leases, media ownership
and real-port acceptance. No user API keys or personal Agent files are included.
'''
