"""Wireless first setup and existing-speaker computer transfer."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time

from .core import Rejected, canonical, strict_json
from .daily_deployment import initialize, owned, stage, clean_environment, launcher_source
from .integration_package import _atomic_pointer
from .local_settings import LocalSettings, credential_id, valid_secret
from .personal_hermes import validate_settings, write_json

HERMES_REVISION='4075c8fd5ade673c93f757903b003ddc52603577'
ASR=dict(kind='xunfei_iat',app_id_env='FERRO_ASR_APP_ID',api_key_env='FERRO_ASR_API_KEY',api_secret_env='FERRO_ASR_API_SECRET')
HERMES_REQUIRED_FILES=tuple('hermes/python/Lib/site-packages/prompt_toolkit/application/'+name
    for name in ('__init__.py','application.py','current.py','dummy.py','run_in_terminal.py'))


def verify_bundle(bundle):
    bundle=Path(bundle).resolve();m=json.loads((bundle/'bundle-manifest.json').read_bytes())
    if m.get('schema')!=1 or m.get('kind')!='first_user_windows_x64' or m.get('production_accepted') is not False:
        raise Rejected('INSTALL_BUNDLE_INVALID')
    if not set(HERMES_REQUIRED_FILES)<=set(m['files']):
        raise Rejected('INSTALL_HERMES_DEPENDENCIES_MISSING')
    for name,digest in m['files'].items():
        p=bundle/name
        if not p.resolve().is_relative_to(bundle) or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=digest:
            raise Rejected('INSTALL_BUNDLE_CHANGED')
    actual={p.relative_to(bundle).as_posix() for p in bundle.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc'}
    if actual!=set(m['files'])|{'bundle-manifest.json'}:raise Rejected('INSTALL_BUNDLE_EXTRA_FILES')
    return m


def install_bundle(bundle,root):
    bundle=Path(bundle).resolve();verify_bundle(bundle);root=Path(root).resolve()
    if root.exists() and any(root.iterdir()):
        owned(root)
        if (root/'data/gateway/voice.daily.local.json').exists():raise Rejected('INSTALL_EXISTING_USE_UPGRADE')
        if not (root/'first-install.json').exists():raise Rejected('INSTALL_EXISTING_USE_MIGRATION')
        saved=json.loads((root/'first-install.json').read_bytes())
        if saved['phase']!='copying':
            install_shortcuts(root)
            return root
        if Path(saved['bundle'])!=bundle:raise Rejected('INSTALL_RESUME_ORIGINAL_BUNDLE_REQUIRED')
    else:
        initialize(root)
        write_json(root/'first-install.json',dict(schema=1,phase='copying',setup_id=secrets.token_hex(16),bundle=str(bundle)))
    shutil.copytree(bundle/'runtime',root/'runtime',dirs_exist_ok=True)
    for folder in ('data/gateway','data/private','backups'):(root/folder).mkdir(parents=True,exist_ok=True)
    write_json(root/'runtime.json',dict(schema=1,data_root=str(root/'data'),
        broker_executable=str(root/'runtime/broker/mosquitto.exe'),password_tool=str(root/'runtime/broker/mosquitto_passwd.exe'),
        legacy_password_file=str(root/'data/private/legacy-passwords'),tool_config=str(root/'data/gateway/tool-config.json')))
    (root/'launch.py').write_text(launcher_source(),encoding='utf-8')
    release=stage(bundle/'application',root)
    from .daily_deployment import ensure_mode_runtime
    # Old bundles may lack a serial runtime; the verified application carries an offline wheel.
    shutil.copyfile(bundle/'runtime-manifest.json',root/'runtime-manifest.json')
    ensure_mode_runtime(release,root)
    _atomic_pointer(root/'app',dict(schema=1,current=release.name,previous=None))
    write_json(root/'data/data-schema.json',dict(schema=1))
    state=json.loads((root/'first-install.json').read_bytes());state['phase']='installed';write_json(root/'first-install.json',state)
    install_shortcuts(root)
    return root


class FirstInstall:
    def __init__(self,root,*,channel_factory=None):
        self.root=owned(root);self.path=self.root/'first-install.json'
        if (self.root/'data/gateway/voice.daily.local.json').exists():raise Rejected('INSTALL_ALREADY_CONFIGURED')
        self.state=json.loads(self.path.read_bytes());self.setup=None;self.store=None;self.channel=None
        self.vault=LocalSettings(self.root/'data/private/first-install.dpapi')
        from .network_setup_wireless import WirelessSetupChannel
        self.make_channel=channel_factory or (lambda _:WirelessSetupChannel(self.state.get('device_id')))

    def remember(self,**values):
        self.state.update(values);write_json(self.path,self.state)

    def migrate_computer(self,path,password,selected):
        from .computer_migration import import_computer
        agent=self.state.get('agent');validate_settings(agent)
        result=import_computer(self.root,path,password,agent,selected)
        self.remember(phase='configured_not_yet_ready',route='migration',device_id=result['device_id'])
        install_shortcuts(self.root)
        return result

    def select_home(self,selected):
        if selected.interface.address.startswith('192.168.4.'):
            raise Rejected('INSTALL_HOME_NETWORK_REQUIRED')
        self.remember(adapter_id=selected.adapter_id,interface=selected.interface.identifier,
            interface_ip=selected.interface.address,interface_cidr=selected.interface.subnet)
        path=self.root/'data/gateway/voice.daily.local.json'
        if path.exists():
            daily=json.loads(path.read_bytes());daily['adapter_id']=selected.adapter_id
            plan_path=Path(daily['plan_path']);plan=json.loads(plan_path.read_bytes())
            plan.update(interface=selected.interface.identifier,interface_ip=selected.interface.address,
                interface_cidr=selected.interface.subnet)
            write_json(plan_path,plan);write_json(path,daily)
        return dict(status='home_network_selected')

    def hermes_install(self):
        bundle=Path(self.state['bundle']);verify_bundle(bundle)
        home=self.root/'hermes';source=home/'source';python=home/'python'
        if not (home/'.public-install.json').exists():
            if home.exists():raise Rejected('INSTALL_HERMES_INCOMPLETE_REVIEW_REQUIRED')
            home.mkdir();shutil.copytree(bundle/'hermes/source',source);shutil.copytree(bundle/'hermes/python',python)
            (home/'workspace').mkdir()
            env=clean_environment(self.root);env['HERMES_HOME']=str(home)
            result=subprocess.run([str(python/'python.exe'),'-I','-B','-m','pip','install',
                '--no-index','--no-deps','--no-build-isolation','-e',str(source)],cwd=home,env=env,capture_output=True,timeout=120)
            if result.returncode:raise Rejected('INSTALL_HERMES_EDITABLE_INSTALL_FAILED')
            write_json(home/'.public-install.json',dict(schema=1,revision=HERMES_REVISION))
        settings=dict(kind='personal_hermes',source=str(source),python=str(python/'python.exe'),home=str(home),cwd=str(home/'workspace'))
        self.remember(agent=settings)
        return settings

    def hermes_setup(self):
        agent=self.state.get('agent')
        if not agent:raise Rejected('INSTALL_SELECT_HERMES_FIRST')
        env=clean_environment(self.root);env['HERMES_HOME']=agent['home']
        code='import sys;sys.path.insert(0,sys.argv.pop(1));from hermes_cli.main import main;main()'
        return subprocess.Popen([agent['python'],'-I','-B','-c',code,agent['source'],'setup'],
            cwd=agent['cwd'],env=env,creationflags=getattr(subprocess,'CREATE_NEW_CONSOLE',0))

    def hermes_select(self,source,python,home,cwd):
        agent=dict(kind='personal_hermes',**{k:str(Path(v).resolve()) for k,v in dict(source=source,python=python,home=home,cwd=cwd).items()})
        validate_settings(agent)
        code='import sys;sys.path.insert(0,sys.argv[1]);import cli,hermes_cli.main,run_agent;print("HERMES_IMPORT_OK")'
        env=clean_environment(self.root);env['HERMES_HOME']=agent['home']
        r=subprocess.run([agent['python'],'-I','-B','-c',code,agent['source']],cwd=agent['cwd'],env=env,capture_output=True,timeout=90)
        if r.returncode or b'HERMES_IMPORT_OK' not in r.stdout:raise Rejected('INSTALL_HERMES_DEPENDENCIES_MISSING')
        self.remember(agent=agent)
        return dict(status='hermes_validated_no_model_call',configuration_preserved=True)

    def serial_call(self,port,value):
        from .network_setup_serial import PREFIX
        channel=self.make_channel(port)
        try:
            raw=channel(PREFIX+canonical(value).encode(),time.monotonic()+20,lambda:False)
            result=strict_json(raw[len(PREFIX):].strip())
            if type(result) is not dict or type(result.get('ok')) is not bool or result.get('production_accepted') is not False:
                raise Rejected('INSTALL_DEVICE_REPLY_INVALID')
            if not result['ok']:
                code=result.get('error','')
                raise Rejected(code if re.fullmatch('NET_[A-Z0-9_]{1,80}',code) else 'INSTALL_DEVICE_REJECTED')
            return result
        finally:channel.stop()

    def probe(self,port):
        value=self.serial_call(port,dict(op='user_status'))
        if (value.get('schema')!=1 or not re.fullmatch('[0-9a-f]{12}',value.get('device_id','')) or
                type(value.get('configured')) is not bool or type(value.get('binding_epoch')) is not int):
            raise Rejected('INSTALL_DEVICE_SETUP_FIRMWARE_REQUIRED')
        if value['binding_epoch'] or value.get('binding_state')!=0:raise Rejected('INSTALL_BOUND_DEVICE_PRESERVED')
        if value['configured'] and value.get('setup_id')!=self.state['setup_id']:
            raise Rejected('INSTALL_DEVICE_OTHER_SETUP_PRESERVED')
        if self.state.get('device_id') and value['device_id']!=self.state['device_id']:raise Rejected('INSTALL_DEVICE_CHANGED')
        self.remember(device_id=value['device_id'],port=port,device_configured=value['configured'])
        return value

    def configure_device(self,port,ssid,wifi_password,tts,asr,selected):
        validate_credentials(ssid,wifi_password,tts,asr)
        status=self.probe(port)
        if status['configured']:return dict(status='device_settings_already_confirmed_no_write')
        doc,rev=self.vault.load()
        if doc['profiles']:
            raise Rejected('INSTALL_DEVICE_WRITE_UNRESOLVED_QUERY_STATUS_FIRST')
        username='speaker-'+secrets.token_hex(8);password=secrets.token_urlsafe(32)
        doc['profiles']['asr']=ASR
        fields=dict(ssid=ssid,wifi_password=wifi_password,mqtt_username=username,mqtt_password=password,
            mqtt_uri='mqtt://'+selected.interface.address+':1884',
            **{'tts_'+k:v for k,v in tts.items()})
        retained=dict(mqtt_username=username,mqtt_password=password,**{'asr_'+k:v for k,v in asr.items()})
        for name,value in retained.items():
            doc['credentials'][credential_id(name,'first-install')]=dict(name=name,binding='first-install',value=value)
        self.vault.save(doc,rev)
        self.remember(phase='device_write_pending',configuration_boot=status['boot_id'],
            adapter_id=selected.adapter_id,interface=selected.interface.identifier,
            interface_ip=selected.interface.address,interface_cidr=selected.interface.subnet)
        try:
            result=self.serial_call(port,dict(op='user_configure',device_id=status['device_id'],setup_id=self.state['setup_id'],
                **{k:v.encode('utf-8').hex() for k,v in fields.items()}))
            if result.get('reboot_required') is not True:raise Rejected('INSTALL_DEVICE_WRITE_UNKNOWN')
        except Exception:
            self.remember(phase='device_write_unknown');raise
        self.remember(phase='device_written_reboot_required',device_configured=True)
        return dict(status='device_settings_written_reboot_required')

    def prepare_pairing(self,port,selected):
        from .network_pairing_project import prepare_project,open_project
        from .network_setup import NetworkSetup
        status=self.probe(port)
        if not status['configured']:raise Rejected('INSTALL_CONFIGURE_DEVICE_FIRST')
        if status.get('boot_id')==self.state.get('configuration_boot'):raise Rejected('INSTALL_DEVICE_REBOOT_REQUIRED')
        root=self.root/'data/pairing'
        project=open_project(root) if root.exists() else prepare_project(root,device_id=status['device_id'],
            bind_ip=selected.interface.address,tls_name='ff-gateway.local')
        self.store,authority=project.open_resources()
        self.channel=self.make_channel(port);self.setup=NetworkSetup(self.channel,self.store,authority)
        self.remember(phase='pairing_pending',adapter_id=selected.adapter_id,interface=selected.interface.identifier,
            interface_ip=selected.interface.address,interface_cidr=selected.interface.subnet)
        try:
            result=self.setup.begin(expected_device_id=project.device_id,broker_id=project.broker.broker_id,
                broker_key=project.broker.spki_sha256,require_unbound=True)
        except Exception:
            self.remember(phase='pairing_unknown');self.close();raise
        self.remember(phase='awaiting_confirmation')
        return result

    def confirm_pairing(self):
        if not self.setup:raise Rejected('INSTALL_PAIRING_NOT_PENDING')
        try:result=self.setup.confirm_local()
        except Exception:
            self.remember(phase='pairing_unknown');raise
        finally:self.close()
        self.remember(phase='paired')
        return result

    def finish(self):
        from .network_pairing_project import open_project
        if (self.root/'data/gateway/voice.daily.local.json').exists():
            return dict(status='installed_configuration_already_complete',configuration_preserved=True)
        project=open_project(self.root/'data/pairing');store,t=project.open_bound_readonly();store.close()
        agent=self.state.get('agent');validate_settings(agent)
        doc,_=self.vault.load()
        if not doc['profiles']:raise Rejected('INSTALL_VOICE_CREDENTIALS_MISSING')
        def secret(name):return doc['credentials'][credential_id(name,'first-install')]['value']
        from .network_broker import _password_file
        legacy=self.root/'data/private/legacy-passwords'
        if not legacy.exists():
            _password_file(legacy,dict(device=dict(username=secret('mqtt_username'),password=secret('mqtt_password'))),
                self.root/'runtime/broker/mosquitto_passwd.exe')
        store=LocalSettings();saved,revision=store.load()
        for key,name in [('app_id','FERRO_ASR_APP_ID'),('api_key','FERRO_ASR_API_KEY'),('api_secret','FERRO_ASR_API_SECRET')]:
            binding='xunfei_iat:v2/iat';identity=credential_id(name,binding);value=secret('asr_'+key)
            if identity in saved['credentials'] and saved['credentials'][identity]['value']!=value:
                raise Rejected('INSTALL_EXISTING_ASR_CREDENTIAL_PRESERVED')
            saved['credentials'][identity]=dict(name=name,binding=binding,value=value)
        store.save(saved,revision)
        plan=dict(schema=1,instance='voice-speech-setup-'+secrets.token_hex(8),project_root=str(project.root),
            device_id=t.device_id,host_id=t.host_id,binding_epoch=t.binding_epoch,transcript_sha256=t.digest(),
            interface=self.state['interface'],interface_ip=self.state['interface_ip'],interface_cidr=self.state['interface_cidr'],asr=ASR)
        write_json(self.root/'data/gateway/voice.speech.local.json',plan)
        tool=dict(schema=1,provider=dict(kind='mock'),device=dict(device_id=t.device_id,status_url='http://127.0.0.1/api/status'),
            mqtt=dict(uri='mqtt://'+self.state['interface_ip']+':1884',username_env='FERRO_MQTT_USERNAME',
                password_env='FERRO_MQTT_PASSWORD',allow_plaintext=True),
            devices=[dict(target='speaker',name='音响',aliases=['音响'],actions=['play','pause','next','previous','stop'])])
        write_json(self.root/'data/gateway/tool-config.json',tool)
        write_json(self.root/'data/gateway/voice.daily.local.json',dict(schema=1,
            plan_path=str(self.root/'data/gateway/voice.speech.local.json'),adapter_id=self.state['adapter_id'],agent=agent))
        self.remember(phase='configured_not_yet_ready')
        install_shortcuts(self.root)
        return dict(status='installed_configuration_complete',network_ready=False,production_accepted=False)

    def close(self):
        if self.setup:self.setup.close();self.setup=None
        if self.channel:self.channel.stop();self.channel=None
        if self.store:self.store.close();self.store=None


def validate_credentials(ssid,password,tts,asr):
    if (not isinstance(ssid,str) or not 1<=len(ssid.encode('utf-8'))<=32 or any(ord(c)<32 for c in ssid) or
            not isinstance(password,str) or (password and not 8<=len(password)<=63) or any(not 32<=ord(c)<=126 for c in password)):
        raise Rejected('INSTALL_WIFI_INVALID')
    if set(tts)!={'app_id','api_key','api_secret','voice'} or set(asr)!={'app_id','api_key','api_secret'}:
        raise Rejected('INSTALL_VOICE_FIELDS_INVALID')
    for fields in (tts,asr):
        for key,value in fields.items():
            if not valid_secret(value,64 if key in ('app_id','voice') else 128):raise Rejected('INSTALL_VOICE_FIELD_INVALID')


def install_shortcuts(root):
    from .daily_voice_startup import shortcut
    root=Path(root);python=root/'runtime/python/pythonw.exe'
    for name,args in [('安装向导.lnk',['--setup']),('日常语音管理.lnk',['--panel'])]:
        shortcut(root/name,python,subprocess.list2cmdline(['-I','-B',str(root/'launch.py'),*args]))
    programs=Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/磁流体音响'
    programs.mkdir(parents=True,exist_ok=True)
    shortcut(programs/'日常语音管理.lnk',python,subprocess.list2cmdline(['-I','-B',str(root/'launch.py'),'--panel']))
    install_fluid_shortcuts(root)
    install_migration_shortcuts(root)


def install_fluid_shortcuts(root,*,remove=False):
    from .daily_voice_startup import shortcut
    root=Path(root);python=root/'runtime/python/pythonw.exe'
    if not python.exists():return
    if remove and not (root/'磁流体模式.lnk').exists():return
    programs=Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/磁流体音响'
    if not remove:programs.mkdir(parents=True,exist_ok=True)
    arguments=subprocess.list2cmdline(['-I','-B',str(root/'launch.py'),'--fluid-modes'])
    for path in (root/'磁流体模式.lnk',programs/'磁流体模式.lnk'):
        shortcut(path,python,arguments,remove=remove)


def install_migration_shortcuts(root,*,remove=False):
    from .daily_voice_startup import shortcut
    root=Path(root);python=root/'runtime/python/pythonw.exe'
    if not python.exists():return
    if remove and not (root/'换电脑迁移.lnk').exists():return
    programs=Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/磁流体音响'
    if not remove:programs.mkdir(parents=True,exist_ok=True)
    arguments=subprocess.list2cmdline(['-I','-B',str(root/'launch.py'),'--migration'])
    for path in (root/'换电脑迁移.lnk',programs/'换电脑迁移.lnk'):
        shortcut(path,python,arguments,remove=remove)
