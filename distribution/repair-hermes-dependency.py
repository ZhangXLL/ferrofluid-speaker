"""Restore the five public prompt-toolkit files omitted from the wireless bundle."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


FILES=tuple('hermes/python/Lib/site-packages/prompt_toolkit/application/'+name
    for name in ('__init__.py','application.py','current.py','dummy.py','run_in_terminal.py'))


def repair(root,payload,notify=print):
    root=Path(root).resolve();payload=Path(payload).resolve()
    manifest=json.loads((payload/'hermes-dependency-repair.json').read_bytes())
    if manifest.get('schema')!=1 or set(manifest.get('files',{}))!=set(FILES):
        raise ValueError('REPAIR_MANIFEST_INVALID')
    for name,digest in manifest['files'].items():
        if hashlib.sha256((payload/name).read_bytes()).hexdigest()!=digest:
            raise ValueError('REPAIR_PAYLOAD_CHANGED')
    if not (root/'hermes/.public-install.json').is_file():
        return dict(status='external_hermes_preserved',restored=0)
    marker=json.loads((root/'hermes/.public-install.json').read_bytes())
    if marker.get('revision')!=manifest['hermes_revision']:
        raise ValueError('REPAIR_HERMES_REVISION_MISMATCH')
    metadata=root/'hermes/python/Lib/site-packages/prompt_toolkit-3.0.52.dist-info/METADATA'
    if not metadata.is_file() or '\nVersion: 3.0.52\n' not in metadata.read_text(encoding='utf-8'):
        raise ValueError('REPAIR_DEPENDENCY_VERSION_MISMATCH')
    changed=[]
    for name,digest in manifest['files'].items():
        target=root/name
        if not target.resolve().is_relative_to(root/'hermes/python'):
            raise ValueError('REPAIR_TARGET_OUTSIDE_RUNTIME')
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest()!=digest:
            changed.append(name)
    if not changed:return dict(status='dependency_already_complete',restored=0)
    pointer=json.loads((root/'app/current.json').read_bytes())
    release=root/'app/versions'/pointer['current']
    sys.path.insert(0,str(release))
    from gateway.daily_deployment import owned,stop,clean_environment
    owned(root)
    notify('1/4 已核对公共依赖与安装目录，正在停止本安装的后台。')
    stop(root)
    backup=root/'backups'/('hermes-dependency-'+str(time.time_ns()))
    backup.mkdir(parents=True)
    previous={}
    for name in changed:
        target=root/name
        previous[name]=hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        if target.is_file():
            saved=backup/name;saved.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(target,saved)
    (backup/'restore-manifest.json').write_text(json.dumps(dict(schema=1,previous=previous),indent=2)+'\n',encoding='utf-8')
    notify('2/4 已备份原依赖状态，只补齐 prompt_toolkit.application。')
    for name in changed:
        target=root/name;target.parent.mkdir(parents=True,exist_ok=True)
        temporary=target.with_suffix('.repair-tmp');shutil.copyfile(payload/name,temporary);os.replace(temporary,target)
    notify('3/4 正在用本机 Hermes Python 验证原生模块导入，不调用模型。')
    env=clean_environment(root);env['HERMES_HOME']=str(root/'hermes')
    code='import sys;sys.path.insert(0,sys.argv[1]);import prompt_toolkit.application,cli,run_agent;print("HERMES_IMPORT_OK")'
    result=subprocess.run([str(root/'hermes/python/python.exe'),'-I','-B','-c',code,str(root/'hermes/source')],
        cwd=root/'hermes/workspace',env=env,capture_output=True,timeout=90,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    (backup/'import-check.log').write_bytes(result.stdout+result.stderr)
    if result.returncode or b'HERMES_IMPORT_OK' not in result.stdout:
        raise ValueError('REPAIR_NATIVE_IMPORT_FAILED: '+str(backup/'import-check.log'))
    report=dict(status='hermes_dependency_repaired',restored=len(changed),backup=str(backup),
        native_import_verified=True,model_calls=0,device_actions=0,service_restarted=False)
    (backup/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    notify('4/4 修复及原生导入验证成功。请重新打开日常语音管理并启动。')
    return report


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--root',required=True,type=Path)
    parser.add_argument('--payload',type=Path,default=Path(__file__).resolve().parent)
    args=parser.parse_args()
    try:
        result=repair(args.root,args.payload)
        print(json.dumps(result,ensure_ascii=False))
        return 0 if result['status']!='external_hermes_preserved' else 2
    except Exception as error:
        print('修复未完成：'+str(error)+'。请保留此提示，不删除 Hermes 或 data。')
        return 2


if __name__=='__main__':raise SystemExit(main())
