"""Exercise real offline Hermes imports and the dependency repair in a blank profile."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--bundle',required=True,type=Path)
    parser.add_argument('--workspace',required=True,type=Path);parser.add_argument('--exercise',action='store_true')
    args=parser.parse_args();bundle=args.bundle.resolve();workspace=args.workspace.resolve()
    if args.exercise:return exercise(bundle,workspace)
    workspace.mkdir();profile=workspace/'空白 Windows 用户';profile.mkdir()
    env={k:v for k,v in os.environ.items() if k.upper() in ('SYSTEMROOT','WINDIR','COMSPEC','PROGRAMDATA',
        'PROGRAMFILES','PROGRAMFILES(X86)','COMMONPROGRAMFILES','COMMONPROGRAMFILES(X86)','SYSTEMDRIVE','PATHEXT')}
    windows=Path(env['SYSTEMROOT']);temporary=workspace/'temp';temporary.mkdir()
    env.update(PATH=os.pathsep.join(str(windows/p) for p in ('System32','System32/WindowsPowerShell/v1.0','System32/Wbem')),
        LOCALAPPDATA=str(profile/'AppData/Local'),APPDATA=str(profile/'AppData/Roaming'),USERPROFILE=str(profile),
        HOME=str(profile),TEMP=str(temporary),TMP=str(temporary),PYTHONUTF8='1')
    result=subprocess.run([str(bundle/'runtime/python/python.exe'),'-I','-B','-X','utf8',str(Path(__file__).resolve()),
        '--bundle',str(bundle),'--workspace',str(workspace),'--exercise'],env=env,cwd=workspace,
        capture_output=True,timeout=300)
    (workspace/'exercise.log').write_bytes(result.stdout+result.stderr)
    if result.returncode:raise RuntimeError(result.stderr.decode('utf-8',errors='replace')[-1500:])
    print(result.stdout.decode('utf-8'));return 0


def exercise(bundle,workspace):
    sys.path.insert(0,str(bundle/'application'))
    from gateway.first_install import install_bundle,FirstInstall,verify_bundle
    from gateway.core import Rejected
    checks=[]
    root=Path(os.environ['LOCALAPPDATA'])/'FerrofluidSpeaker/音响 安装'
    install_bundle(bundle,root);agent=FirstInstall(root).hermes_install()
    env=dict(os.environ,HERMES_HOME=agent['home'])
    code='import sys;sys.path.insert(0,sys.argv[1]);import prompt_toolkit.application,cli,run_agent;print("HERMES_IMPORT_OK")'
    def imports():
        return subprocess.run([agent['python'],'-I','-B','-c',code,agent['source']],
            cwd=agent['cwd'],env=env,capture_output=True,timeout=90)
    result=imports();assert result.returncode==0,result.stderr.decode(errors='replace')[-800:]
    checks.append('blank_profile_offline_install_and_native_import')
    # Keep real personal files and a binary data sentinel across the repair.
    protected={root/'hermes/config.yaml':b'model:\n  default: offline-fixture\n',root/'hermes/.env':b'# public fixture\n',
        root/'hermes/SOUL.md':b'Fixture personality\n',root/'hermes/memories/MEMORY.md':b'Fixture memory\n',
        root/'data/private/identity-fixture.bin':bytes(range(64))}
    for path,raw in protected.items():path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
    before={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in protected}
    spec=importlib.util.spec_from_file_location('repair',bundle/'hermes_dependency_repair.py')
    repair=importlib.util.module_from_spec(spec);spec.loader.exec_module(repair)
    for name in repair.FILES:
        target=root/name;assert target.resolve().is_relative_to(root);target.unlink()
    (root/repair.FILES[0]).parent.rmdir()
    result=imports();assert result.returncode!=0 and b"No module named 'prompt_toolkit.application'" in result.stderr,result.stderr.decode(errors='replace')[-800:]
    checks.append('original_missing_application_error_reproduced')
    result=repair.repair(root,bundle);assert result['restored']==5 and result['native_import_verified']
    assert imports().returncode==0
    assert all(hashlib.sha256(Path(p).read_bytes()).hexdigest()==h for p,h in before.items())
    checks+=['five_file_offline_repair_and_real_native_import','personal_and_identity_sentinels_unchanged']
    result=repair.repair(root,bundle);assert result['status']=='dependency_already_complete' and result['restored']==0
    checks.append('repair_idempotent_no_replay')
    invalid=workspace/'bad-self-consistent-bundle';invalid.mkdir()
    manifest=json.loads((bundle/'bundle-manifest.json').read_bytes())
    for name in repair.FILES:manifest['files'].pop(name)
    (invalid/'bundle-manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
    try:verify_bundle(invalid)
    except Rejected as error:assert str(error)=='INSTALL_HERMES_DEPENDENCIES_MISSING'
    else:raise AssertionError('omission_not_rejected')
    checks.append('self_consistent_manifest_omission_rejected_before_install')
    bad=workspace/'tampered-payload';bad.mkdir()
    m=json.loads((bundle/'hermes-dependency-repair.json').read_bytes())
    (bad/'hermes-dependency-repair.json').write_text(json.dumps(m),encoding='utf-8')
    for name in repair.FILES:
        target=bad/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(b'changed')
    try:repair.repair(root,bad)
    except ValueError as error:assert str(error)=='REPAIR_PAYLOAD_CHANGED'
    else:raise AssertionError('payload_tamper_not_rejected')
    checks.append('tampered_payload_rejected_before_installed_writes')
    report=dict(passed=True,checks=checks,model_calls=0,device_actions=0,
        clean_windows_physical_tested=False,production_accepted=False)
    (workspace/'result.json').write_text(json.dumps(report,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report));return 0


if __name__=='__main__':raise SystemExit(main())
