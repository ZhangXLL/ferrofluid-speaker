"""Current-user daily application deployment and durable-state migration."""
import hashlib
from contextlib import closing
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

from .integration_package import PUBLIC_FILES, PackageError, _atomic_pointer, _pointer, _package_id
from .personal_hermes import process_running, validate_settings, write_json

SCHEMA = 1
MARKER = '.ferrofluid-daily-install.json'
MANIFEST = 'daily-manifest.json'
BROKER_FILES = ('mosquitto.exe','mosquitto_passwd.exe','cjson.dll','libcrypto-3.dll','libssl-3.dll',
    'libmicrohttpd-dll.dll','mosquitto.dll','mosquitto_common.dll','mosquitto_password_file.dll','pthreadVC3.dll',
    'NOTICE.md','edl-v10','epl-v20','README-windows.txt')


def build(source, output):
    source, output = Path(source).resolve(), Path(output).resolve()
    if output.exists() and any(output.iterdir()):raise PackageError('daily_package_output_not_empty')
    files = {name:(source/name).read_bytes() for name in PUBLIC_FILES}
    digests = {name:hashlib.sha256(raw).hexdigest() for name,raw in sorted(files.items())}
    manifest = dict(schema=1, kind='daily_voice', package_id=_package_id(digests), files=digests,
        data_schema_min=1, data_schema_max=1, production_accepted=False,
        dependencies_bundled=False, hermes='external_personal_installation')
    output.mkdir(parents=True, exist_ok=True)
    for name,raw in files.items():
        path=output/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
    write_json(output/MANIFEST,manifest)
    return verify(output)


def verify(package):
    package=Path(package).resolve();m=json.loads((package/MANIFEST).read_bytes())
    current=set(PUBLIC_FILES)
    installed={name for name in current if not name.startswith('third_party/')
        and name not in ('gateway/first_install.py','gateway/first_install_ui.py')}
    if (m.get('schema')!=1 or m.get('kind')!='daily_voice' or m.get('production_accepted') is not False
            or set(m.get('files',{})) not in tuple(files-extra-ha-fluid-serial-guide-continuous-wifi-migration for files in (current,installed)
                for wifi in (set(),{'gateway/fluid_network.py'})
                for migration in (set(),{'gateway/computer_migration.py','gateway/computer_migration_ui.py','gateway/network_setup_wireless.py'})
                for continuous in (set(),{'gateway/continuous_queue.py'})
                for guide in (set(),{'gateway/onboarding.html'})
                for serial in (set(),{'third_party/pyserial/pyserial-3.5-py2.py3-none-any.whl','third_party/pyserial/LICENSE.txt','third_party/pyserial/upstream-manifest.json'})
                for fluid in (set(),{'gateway/fluid_modes.py',*('gateway/fluid_modes_assets/'+n for n in ('index.html','app.js','style.css'))})
                for ha in (set(),{'gateway/ha_integration.py','gateway/ha_integration_ui.py','gateway/ha_ir_bridge.py'})
                for extra in (set(),{'gateway/ir_management.py'},{'gateway/manual_ir.py','gateway/ir_management.py'}))
            or m.get('package_id')!=_package_id(m['files'])):
        raise PackageError('daily_package_manifest_invalid')
    for name,digest in m['files'].items():
        if PurePosixPath(name).is_absolute() or '..' in PurePosixPath(name).parts:
            raise PackageError('daily_package_path_invalid')
        if hashlib.sha256((package/name).read_bytes()).hexdigest()!=digest:
            raise PackageError('daily_package_file_changed')
    actual={p.relative_to(package).as_posix() for p in package.rglob('*')
        if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc'}
    if actual!=set(m['files'])|{MANIFEST}:raise PackageError('daily_package_extra_files')
    return m


def initialize(root):
    root=Path(root).resolve()
    if root.exists() and any(root.iterdir()):owned(root)
    else:
        root.mkdir(parents=True,exist_ok=True)
        write_json(root/MARKER,dict(schema=1,kind='daily_voice_current_user'))
    (root/'app/versions').mkdir(parents=True,exist_ok=True)
    return root


def owned(root):
    root=Path(root).resolve()
    if json.loads((root/MARKER).read_bytes())!=dict(schema=1,kind='daily_voice_current_user'):
        raise PackageError('daily_install_not_owned')
    return root


def prepare_runtime(root,python_source,broker_source,source):
    root=owned(root);source=Path(source);python_source=Path(python_source);broker_source=Path(broker_source)
    runtime=root/'runtime';runtime.mkdir(exist_ok=True)
    if (runtime/'python').exists():raise PackageError('daily_runtime_already_exists')
    if not all((python_source/name).is_file() for name in ('python.exe','pythonw.exe','python311.dll','LICENSE.txt')):
        raise PackageError('daily_standalone_python_required')
    for name in BROKER_FILES:
        if not (broker_source/name).is_file():raise PackageError('daily_broker_distribution_incomplete')
    destination=runtime/'python';destination.mkdir()
    for name in ('DLLs','Lib','tcl'):
        shutil.copytree(python_source/name,destination/name,
            ignore=shutil.ignore_patterns('site-packages','__pycache__','*.pyc'))
    (destination/'Lib/EXTERNALLY-MANAGED').unlink(missing_ok=True)
    for name in ('python.exe','pythonw.exe','python3.dll','python311.dll','vcruntime140.dll','vcruntime140_1.dll','LICENSE.txt','BUILD'):
        if (python_source/name).is_file():shutil.copy2(python_source/name,destination/name)
    # Bootstrap pip from the public runtime, without copying any existing application venv.
    pip=python_source/'Lib/site-packages/pip'
    if not pip.is_dir():raise PackageError('daily_runtime_pip_required')
    (destination/'Lib/site-packages').mkdir()
    shutil.copytree(pip,destination/'Lib/site-packages/pip',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    for metadata in (python_source/'Lib/site-packages').glob('pip-*.dist-info'):
        shutil.copytree(metadata,destination/'Lib/site-packages'/metadata.name)
    (runtime/'broker').mkdir()
    for name in BROKER_FILES:shutil.copy2(broker_source/name,runtime/'broker'/name)
    shutil.copy2(source/'gateway/requirements-daily.txt',runtime/'requirements-daily.txt')
    command=[str(destination/'python.exe'),'-I','-B','-m','pip','install','--disable-pip-version-check',
        '--only-binary=:all:','-r',str(runtime/'requirements-daily.txt')]
    with (runtime/'dependency-install.log').open('ab') as log:
        result=subprocess.run(command,cwd=root,stdout=log,stderr=log,timeout=300)
    if result.returncode:raise PackageError('daily_pinned_dependencies_install_failed')
    write_json(root/'runtime.json',dict(schema=1,data_root=str(root/'data'),
        broker_executable=str(runtime/'broker/mosquitto.exe'),password_tool=str(runtime/'broker/mosquitto_passwd.exe'),
        legacy_password_file=str(root/'data/private/legacy-passwords'),tool_config=str(root/'data/gateway/tool-config.json')))
    (root/'launch.py').write_text(launcher_source(),encoding='utf-8')
    hashes={p.relative_to(runtime).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
        for p in runtime.rglob('*') if p.is_file() and p.name!='dependency-install.log' and p.suffix!='.pyc'}
    write_json(root/'runtime-manifest.json',dict(schema=1,files=hashes,python_source_license='runtime/python/LICENSE.txt',
        broker_licenses=['runtime/broker/edl-v10','runtime/broker/epl-v20','runtime/broker/NOTICE.md']))
    return dict(status='daily_runtime_prepared',runtime_files=len(hashes))


def launcher_source():
    return '''"""Stable installed launcher; version files and durable data remain separate."""
import hashlib,json,os,re,runpy,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent
def main():
    pointer=json.loads((ROOT/'app/current.json').read_bytes())
    version=pointer['current']
    if not isinstance(version,str) or not re.fullmatch('[0-9a-f]{64}',version):raise ValueError('daily_pointer_invalid')
    release=ROOT/'app/versions'/version
    manifest=json.loads((release/'daily-manifest.json').read_bytes())
    if manifest['package_id']!=version:raise ValueError('daily_version_identity_invalid')
    for name,digest in manifest['files'].items():
        path=release/name
        if not path.resolve().is_relative_to(release):raise ValueError('daily_version_path_invalid')
        if hashlib.sha256(path.read_bytes()).hexdigest()!=digest:raise ValueError('daily_version_file_changed')
    setup='--setup' in sys.argv[1:] or not (ROOT/'data/gateway/voice.daily.local.json').is_file()
    if not setup and sys.argv[1:3]!=['--manage','restore']:
        schema=json.loads((ROOT/'data/data-schema.json').read_bytes())['schema']
        if not manifest['data_schema_min']<=schema<=manifest['data_schema_max']:raise ValueError('daily_data_schema_incompatible')
    os.environ['FERROFLUID_RUNTIME_CONFIG']=str(ROOT/'runtime.json')
    sys.path.insert(0,str(release))
    if '--guide' in sys.argv[1:]:
        from gateway.first_install_ui import open_guide
        open_guide();return
    if '--migration' in sys.argv[1:]:
        from gateway.computer_migration_ui import run
        run(ROOT);return
    if '--fluid-modes' in sys.argv[1:]:
        from gateway.fluid_modes import run
        run();return
    if setup and not (len(sys.argv)>1 and sys.argv[1]=='--manage'):
        from gateway.first_install_ui import run
        run(ROOT);return
    if len(sys.argv)>1 and sys.argv[1]=='--manage':
        sys.argv=[str(release/'tools/manage-daily-install.py'),*sys.argv[2:],'--root',str(ROOT)]
    else:sys.argv=[str(release/'tools/start-daily-voice.py'),*sys.argv[1:]]
    runpy.run_path(sys.argv[0],run_name='__main__')
try:main()
except Exception as error:
    if sys.stdout:print(json.dumps(dict(status='daily_launch_failed',error=str(error) if isinstance(error,ValueError) else 'daily_launch_failed')))
    raise SystemExit(2)
'''


def stage(package,root):
    m=verify(package);root=owned(root);release=root/'app/versions'/m['package_id']
    if not release.exists():
        temp=Path(tempfile.mkdtemp(prefix='.stage-',dir=root/'app/versions'))
        try:
            shutil.copytree(package,temp,dirs_exist_ok=True,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
            verify(temp);os.replace(temp,release)
        finally:
            if temp.exists():shutil.rmtree(temp)
    else:verify(release)
    return release


def clean_environment(root):
    env={k:v for k,v in os.environ.items() if not k.upper().startswith(('PYTHON','FERRO_','FERROFLUID_'))}
    env['FERROFLUID_RUNTIME_CONFIG']=str(Path(root)/'runtime.json')
    env['PYTHONIOENCODING']='utf-8';env['PYTHONUTF8']='1'
    return env


def check_release(release,root):
    m=verify(release);root=owned(root);data=json.loads((root/'data/data-schema.json').read_bytes())
    if not m['data_schema_min']<=data['schema']<=m['data_schema_max']:
        raise PackageError('daily_data_schema_incompatible')
    ensure_mode_runtime(release,root)
    code="import runpy,sys;sys.path.insert(0,sys.argv[1]);import gateway.personal_device_tools,gateway.conversation_words,gateway.personal_ha;import tkinter;w=tkinter.Tk();w.withdraw();w.destroy();sys.argv=[sys.argv[1]+'/tools/start-daily-voice.py','--check'];runpy.run_path(sys.argv[0],run_name='__main__')"
    result=subprocess.run([str(root/'runtime/python/python.exe'),'-I','-B','-c',code,str(release)],
        cwd=root,env=clean_environment(root),capture_output=True,timeout=30)
    if result.returncode:raise PackageError('daily_isolated_config_check_failed')
    result=json.loads(result.stdout)
    if result.get('agent_backend')!='personal_hermes':raise PackageError('daily_personal_hermes_required')
    deps=dependencies(root)
    return dict(status='daily_release_valid',package_id=m['package_id'],dependencies=deps,
        data_schema=data['schema'],network_requests=0,paid_calls=0,production_accepted=False)


def ensure_mode_runtime(release,root):
    wheel=Path(release)/'third_party/pyserial/pyserial-3.5-py2.py3-none-any.whl'
    if not wheel.exists():return
    python=Path(root)/'runtime/python/python.exe'
    result=subprocess.run([str(python),'-I','-B','-c','import serial; assert serial.__version__ == "3.5"'],
        capture_output=True,timeout=15)
    if result.returncode:
        result=subprocess.run([str(python),'-I','-B','-m','pip','--isolated','install','--no-index','--no-deps',
            '--disable-pip-version-check',str(wheel)],capture_output=True,timeout=60)
        if result.returncode:raise PackageError('daily_offline_serial_runtime_install_failed')
        result=subprocess.run([str(python),'-I','-B','-c','import serial; assert serial.__version__ == "3.5"'],
            capture_output=True,timeout=15)
        if result.returncode:raise PackageError('daily_serial_runtime_check_failed')
        runtime=Path(root)/'runtime';path=Path(root)/'runtime-manifest.json'
        manifest=json.loads(path.read_bytes())
        manifest['files']={p.relative_to(runtime).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in runtime.rglob('*') if p.is_file() and p.suffix!='.pyc' and '__pycache__' not in p.parts}
        write_json(path,manifest)


def dependencies(root):
    root=Path(root);python=root/'runtime/python/python.exe'
    requirements=(root/'runtime/requirements-daily.txt').read_text(encoding='utf-8')
    pins=[line.strip().split('==') for line in requirements.splitlines() if line.strip() and not line.startswith('#')]
    code='import json,importlib.metadata as m;print(json.dumps({n:m.version(n) for n in '+repr([x[0] for x in pins])+'}))'
    result=subprocess.run([str(python),'-I','-B','-c',code],cwd=root,env=clean_environment(root),capture_output=True,timeout=15)
    if result.returncode:raise PackageError('daily_dependencies_missing')
    versions=json.loads(result.stdout)
    if any(versions[n]!=v for n,v in pins):raise PackageError('daily_dependency_version_mismatch')
    d=json.loads((root/'runtime.json').read_bytes())
    if any(not Path(d[k]).is_file() for k in ('broker_executable','password_tool','legacy_password_file','tool_config')):
        raise PackageError('daily_runtime_file_missing')
    broker=subprocess.run([d['broker_executable'],'-h'],cwd=root/'runtime/broker',capture_output=True,timeout=15)
    if broker.returncode:raise PackageError('daily_broker_dependencies_missing')
    c=json.loads((root/'data/gateway/voice.daily.local.json').read_bytes());validate_settings(c['agent'])
    p=subprocess.run([c['agent']['python'],'-I','-B','-c','import sys;print(sys.version.split()[0])'],
        cwd=c['agent']['cwd'],capture_output=True,timeout=15)
    if p.returncode:raise PackageError('personal_hermes_interpreter_unusable')
    versions['personal_hermes_python']=p.stdout.decode().strip()
    versions['mosquitto']=broker.stdout.decode(errors='replace').splitlines()[0]
    return versions


def backup_data(root):
    root=owned(root);require_stopped(root/'data/.agent-runtime/daily-voice')
    from .fluid_modes import stop_service
    stop_service(root)
    backup=root/'backups'/('data-'+str(time.time_ns()));backup.mkdir(parents=True)
    snapshot(root/'data',backup/'data')
    from .local_settings import settings_path
    if settings_path().is_file():
        (backup/'data/private').mkdir(exist_ok=True)
        shutil.copy2(settings_path(),backup/'data/private/settings.dpapi')
    files={p.relative_to(backup/'data').as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (backup/'data').rglob('*') if p.is_file()}
    write_json(backup/'backup-manifest.json',dict(schema=1,data_schema=SCHEMA,files=files,
        scope='same_windows_user_dpapi',current=_pointer(root/'app')))
    return dict(status='daily_private_backup_complete',backup=str(backup),files=len(files))


def restore_data(backup,root):
    root=owned(root);backup=Path(backup).resolve()
    if (root/'data').exists():raise PackageError('daily_restore_existing_data_refused')
    m=json.loads((backup/'backup-manifest.json').read_bytes())
    if m.get('schema')!=1 or m.get('data_schema')!=SCHEMA or m.get('scope')!='same_windows_user_dpapi':
        raise PackageError('daily_restore_schema_incompatible')
    actual={p.relative_to(backup/'data').as_posix() for p in (backup/'data').rglob('*') if p.is_file()}
    if actual!=set(m['files']):raise PackageError('daily_restore_files_changed')
    for name,digest in m['files'].items():
        file=backup/'data'/name
        if not file.resolve().is_relative_to(backup/'data') or hashlib.sha256(file.read_bytes()).hexdigest()!=digest:
            raise PackageError('daily_restore_files_changed')
    from .local_settings import LocalSettings
    try:
        _,revision=LocalSettings(backup/'data/private/settings.dpapi').load()
        if revision is None:raise PackageError('daily_restore_settings_missing')
    except Exception:raise PackageError('daily_restore_same_user_reauthorization_required') from None
    config=json.loads((backup/'data/gateway/voice.daily.local.json').read_bytes())
    # A restore uses the same stable install root; relocation goes through migration.
    if Path(config['plan_path']).parent!=root/'data/gateway':raise PackageError('daily_restore_original_root_required')
    pending=root/'data-restore'
    if pending.exists():raise PackageError('daily_restore_incomplete_evidence_exists')
    snapshot(backup/'data',pending)
    os.replace(pending,root/'data')
    from .local_settings import settings_path
    vault=settings_path();vault_restored=False
    if not vault.exists():
        vault.parent.mkdir(parents=True,exist_ok=True)
        with vault.open('xb') as out:out.write((root/'data/private/settings.dpapi').read_bytes())
        vault_restored=True
    for name in ('stop.request','service.lock'):(root/'data/.agent-runtime/daily-voice'/name).unlink(missing_ok=True)
    return dict(status='daily_private_data_restored_not_started',unknown_replayed=False,
        data_schema=SCHEMA,settings_restored=vault_restored,production_accepted=False)


def install_entries(root,source,old_python):
    root=owned(root);source=Path(source).resolve();old_python=Path(old_python).resolve()
    from .daily_voice_startup import shortcut,startup_folder,NAME
    python=root/'runtime/python/pythonw.exe'
    arguments=lambda action:subprocess.list2cmdline(['-I','-B',str(root/'launch.py'),'--'+action])
    old_args=lambda action:subprocess.list2cmdline(['-B',str(source/'tools/start-daily-voice.py'),
        '--'+action,'--config',str(source/'gateway/voice.daily.local.json')])
    # Each replacement must still match the exact previously owned command.
    results=[]
    results.append(shortcut(root/'日常语音管理.lnk',python,arguments('panel')))
    results.append(shortcut(source/'日常语音管理.lnk',python,arguments('panel'),
        replace_from=(old_python,old_args('panel'))))
    results.append(shortcut(startup_folder()/NAME,python,arguments('run'),
        replace_from=(old_python,old_args('run'))))
    write_json(source/'.daily-installed.json',dict(schema=1,root=str(root),
        old_config=str(source/'gateway/voice.daily.local.json')))
    write_json(root/'entries.json',dict(schema=1,source=str(source),old_python=str(old_python),installed=results))
    return dict(status='daily_owned_entries_migrated',entries=len(results),unrelated_entries_changed=0)


def snapshot(source,target):
    source,target=Path(source),Path(target)
    if source.is_dir():
        target.mkdir(parents=True,exist_ok=True)
        for child in source.iterdir():
            if child.name.endswith(('-wal','-shm')):continue
            snapshot(child,target/child.name)
    elif source.suffix in ('.sqlite','.sqlite3','.db'):
        with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as a,closing(sqlite3.connect(target)) as b:
            a.backup(b)
            if b.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise PackageError('daily_backup_integrity_failed')
    else:shutil.copy2(source,target)


def require_stopped(state):
    state=Path(state);status=state/'status.json'
    if status.exists():
        s=json.loads(status.read_bytes())
        if s['phase'] not in ('stopped','blocked') or process_running(s.get('pid',0)):
            raise PackageError('daily_stop_required')
    task=state/'personal-hermes/current-task.json'
    if task.exists():
        ref=json.loads(task.read_bytes());s=json.loads((task.parent/'tasks'/ref['task_id']/'status.json').read_bytes())
        if s['phase'] in ('starting','running') or process_running(s.get('pid',0)):
            raise PackageError('daily_active_task_migration_refused')
    connections=list((state/'connections').glob('*.json'))
    if connections:
        c=json.loads(max(connections,key=lambda p:p.stat().st_mtime).read_bytes())
        for key in ('broker','legacy_broker'):
            b=c.get(key)
            if b and (b.get('running') or b.get('cleanup_complete') is not True):
                raise PackageError('daily_owned_cleanup_unconfirmed')


def database_rows(path):
    with closing(sqlite3.connect(Path(path).as_uri()+'?mode=ro',uri=True)) as db:
        return {name:db.execute('SELECT * FROM "'+name.replace('"','""')+'" ORDER BY rowid').fetchall()
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def migrate(source,root,*,legacy_password_file):
    source=Path(source).resolve();root=owned(root);data=root/'data';journal=root/'migration.json'
    if journal.exists():
        previous=json.loads(journal.read_bytes())
        if previous.get('source')!=str(source):raise PackageError('daily_migration_source_changed')
        return dict(status='daily_migration_already_complete',**previous)
    require_stopped(source/'.agent-runtime/daily-voice')
    if data.exists():raise PackageError('daily_migration_target_not_empty')
    config=json.loads((source/'gateway/voice.daily.local.json').read_text(encoding='utf-8-sig'))
    validate_settings(config['agent']);plan=json.loads(Path(config['plan_path']).read_text(encoding='utf-8-sig'))
    from .network_pairing_project import open_project,MANIFEST as PAIRING_MANIFEST,_public_hashes
    from .network_broker import BrokerCandidate,_configuration
    from .local_settings import tool_config_path,settings_path,LocalSettings
    old_project=open_project(plan['project_root']);old_store,old_binding=old_project.open_bound_readonly();old_store.close()
    tool=tool_config_path();owner=Path.home()/'.codex/agent-staging'/('ferrofluid-owner-'+plan['host_id']+'-'+plan['device_id'])
    temp=root/'data-migration';temp.mkdir();data_targets={}
    try:
        (temp/'gateway').mkdir();(temp/'owners').mkdir();(temp/'private').mkdir()
        for name in ('daily-voice','voice-speech','voice-text'):
            src=source/'.agent-runtime'/name
            if src.exists():snapshot(src,temp/'.agent-runtime'/name)
        snapshot(source/'gateway/.state',temp/'gateway/.state')
        snapshot(owner,temp/'owners'/owner.name)
        snapshot(Path(plan['project_root']),temp/'pairing')
        snapshot(tool,temp/'gateway/tool-config.json')
        snapshot(Path(legacy_password_file),temp/'private/legacy-passwords')
        snapshot(settings_path(),temp/'private/settings.dpapi')
        LocalSettings().load()
        for file in (temp/'.agent-runtime/daily-voice/stop.request',temp/'.agent-runtime/daily-voice/service.lock'):
            file.unlink(missing_ok=True)
        # Public paths move, while every DPAPI identity and database row remains intact.
        old_broker=old_project.broker
        broker=BrokerCandidate(data/'pairing/broker',old_broker.broker_id,old_broker.host_id,old_broker.device_id,
            old_broker.binding_epoch,old_broker.tls_name,old_broker.bind_ip,old_broker.port,old_broker.spki_sha256)
        write_json(temp/'pairing/broker/broker.public.json',broker.public_status())
        (temp/'pairing/broker/mosquitto.conf').write_text(_configuration(broker.root,broker.bind_ip,broker.port),encoding='utf-8')
        from .network_pairing_project import PreparedPairingProject
        project=PreparedPairingProject(data/'pairing',old_project.device_id,old_project.host_id,broker)
        write_json(temp/'pairing'/PAIRING_MANIFEST,dict(project.public_status(),public_files_sha256=_public_hashes(temp/'pairing')))
        plan['project_root']=str(data/'pairing');config['plan_path']=str(data/'gateway/voice.speech.json')
        write_json(temp/'gateway/voice.speech.json',plan);write_json(temp/'gateway/voice.daily.local.json',config)
        write_json(temp/'data-schema.json',dict(schema=SCHEMA))
        for src,dst in ((source/'gateway/.state/dialog.sqlite3',temp/'gateway/.state/dialog.sqlite3'),
                (owner/'owner.sqlite',temp/'owners'/owner.name/'owner.sqlite'),
                (old_project.root/'pairing.sqlite',temp/'pairing/pairing.sqlite')):
            if database_rows(src)!=database_rows(dst):raise PackageError('daily_migration_database_changed')
        for base in ('identity','broker'):
            for file in (old_project.root/base).rglob('*.dpapi'):
                if file.read_bytes()!=(temp/'pairing'/file.relative_to(old_project.root)).read_bytes():
                    raise PackageError('daily_migration_identity_changed')
        os.replace(temp,data)
        moved=open_project(data/'pairing');store,binding=moved.open_bound_readonly();store.close()
        if binding!=old_binding:raise PackageError('daily_migration_binding_changed')
        if tool.read_bytes()!=(data/'gateway/tool-config.json').read_bytes():raise PackageError('daily_migration_tools_changed')
        value=dict(source=str(source),data_schema=SCHEMA,device_id=plan['device_id'],host_id=plan['host_id'],
            binding_epoch=plan['binding_epoch'],transcript_sha256=plan['transcript_sha256'],
            completed_unix_ms=int(time.time()*1000),unknown_replayed=False,production_accepted=False)
        write_json(journal,value)
        return dict(status='daily_migrated',**value)
    except Exception:
        # Preserve incomplete evidence for diagnosis; never overwrite or retry it silently.
        raise


def health(root,*,since=0):
    root=owned(root);s=json.loads((root/'data/.agent-runtime/daily-voice/status.json').read_bytes())
    age=time.time()-s['updated_unix_ms']/1000
    good=(s['phase']=='ready' and process_running(s.get('pid',0)) and age<15
        and s['updated_unix_ms']>=since and s.get('error') is None)
    return dict(healthy=good,phase=s['phase'],pid=s.get('pid'),error=s.get('error'),
        heartbeat_age_seconds=round(age,1),production_accepted=False)


def dispatch(root,action):
    root=owned(root);python=root/'runtime/python'/('pythonw.exe' if action in ('run','panel','setup','ha-settings') else 'python.exe')
    command=[str(python),'-I','-B',str(root/'launch.py'),'--'+action]
    with (root/'deployment.log').open('ab') as log:
        return subprocess.Popen(command,cwd=root,env=clean_environment(root),stdin=subprocess.DEVNULL,
            stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))


def stop(root,timeout=60):
    root=owned(root)
    from .fluid_modes import stop_service
    stop_service(root)
    state=root/'data/.agent-runtime/daily-voice'
    state.mkdir(parents=True,exist_ok=True)
    (state/'stop.request').write_text('stop',encoding='ascii')
    end=time.monotonic()+timeout
    while True:
        try:require_stopped(state);return dict(status='daily_stopped_clean')
        except PackageError:
            if time.monotonic()>=end:raise PackageError('daily_stop_unconfirmed') from None
            time.sleep(.2)


def await_health(root,process,since,timeout):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        try:
            result=health(root,since=since)
            if result['healthy']:return result
            if result['phase']=='blocked' and json.loads((root/'data/.agent-runtime/daily-voice/status.json').read_bytes())['updated_unix_ms']>=since:break
        except FileNotFoundError:pass
        if process.poll() is not None:break
        time.sleep(.5)
    raise PackageError('daily_new_version_health_failed')


def activate(package,root,*,start=True,timeout=90):
    root=owned(root);release=stage(package,root);check_release(release,root)
    pointer=_pointer(root/'app');m=verify(release)
    if pointer['current']==m['package_id']:return dict(status='daily_version_already_current',package_id=m['package_id'])
    stop(root)
    pending_launcher=root/'.launch.py.tmp'
    pending_launcher.write_text(launcher_source(),encoding='utf-8')
    os.replace(pending_launcher,root/'launch.py')
    if pointer['current'] is not None:
        backup=root/'backups'/('upgrade-'+str(time.time_ns()));backup.mkdir(parents=True)
        snapshot(root/'data',backup/'data');write_json(backup/'pointer.json',pointer)
    _atomic_pointer(root/'app',dict(schema=1,current=m['package_id'],previous=pointer['current']))
    from .first_install import install_fluid_shortcuts
    install_fluid_shortcuts(root,remove='gateway/fluid_modes.py' not in m['files'])
    from .first_install import install_migration_shortcuts
    install_migration_shortcuts(root,remove='gateway/computer_migration.py' not in m['files'])
    if not start:return dict(status='daily_version_selected_not_started',package_id=m['package_id'])
    try:
        since=int(time.time()*1000);process=dispatch(root,'run')
        result=await_health(root,process,since,timeout)
        return dict(status='daily_upgrade_healthy',package_id=m['package_id'],**result)
    except Exception:
        stop(root)
        if pointer['current'] is not None:check_release(root/'app/versions'/pointer['current'],root)
        _atomic_pointer(root/'app',pointer)
        previous=root/'app/versions'/pointer['current'] if pointer['current'] else None
        install_fluid_shortcuts(root,remove=previous is None or not (previous/'gateway/fluid_modes.py').exists())
        install_migration_shortcuts(root,remove=previous is None or not (previous/'gateway/computer_migration.py').exists())
        restored=False
        if pointer['current'] is not None:
            since=int(time.time()*1000);process=dispatch(root,'run')
            restored=await_health(root,process,since,timeout)['healthy']
        write_json(root/'last-upgrade.json',dict(status='daily_upgrade_failed_rolled_back',
            attempted=m['package_id'],current=pointer['current'],previous_healthy=restored,data_restored=False))
        raise


def rollback(root,*,start=True,timeout=90):
    root=owned(root);pointer=_pointer(root/'app')
    if pointer['previous'] is None:raise PackageError('daily_no_previous_version')
    result=activate(root/'app/versions'/pointer['previous'],root,start=start,timeout=timeout)
    result.update(status='daily_rolled_back',data_preserved=True)
    return result


def uninstall(root):
    root=owned(root);stop(root)
    from .daily_voice_startup import shortcut,startup_folder,NAME
    python=root/'runtime/python/pythonw.exe'
    args=lambda action:subprocess.list2cmdline(['-I','-B',str(root/'launch.py'),'--'+action])
    shortcut(startup_folder()/NAME,python,args('run'),remove=True)
    shortcut(root/'日常语音管理.lnk',python,args('panel'),remove=True)
    from .first_install import install_fluid_shortcuts
    install_fluid_shortcuts(root,remove=True)
    from .first_install import install_migration_shortcuts
    install_migration_shortcuts(root,remove=True)
    if (root/'first-install.json').exists():
        shortcut(root/'安装向导.lnk',python,args('setup'),remove=True)
        programs=Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/磁流体音响'
        shortcut(programs/'日常语音管理.lnk',python,args('panel'),remove=True)
    entries=root/'entries.json'
    if entries.exists():
        source=Path(json.loads(entries.read_bytes())['source'])
        shortcut(source/'日常语音管理.lnk',python,args('panel'),remove=True)
    # User data and all anti-replay ledgers survive program removal.
    shutil.rmtree(root/'app')
    return dict(status='daily_program_removed',data_preserved=True,hermes_unchanged=True)
