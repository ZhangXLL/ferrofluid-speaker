"""Build a public offline Windows bundle from verified runtime and public Git archive."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from gateway import daily_deployment as deployment
from gateway.first_install import HERMES_REVISION,HERMES_REQUIRED_FILES,verify_bundle


def upgrade_entry(out):
    shutil.copyfile(ROOT/'tools/upgrade-first-user.py',out/'upgrade.py')
    shutil.copyfile(ROOT/'tools/repair-hermes-dependency.py',out/'hermes_dependency_repair.py')
    shutil.copyfile(ROOT/'tools/repair-hermes-dependency.ps1',out/'repair-hermes-dependency.ps1')
    (out/'修复Hermes依赖.cmd').write_text('@echo off\r\ncd /d "%~dp0"\r\npowershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0repair-hermes-dependency.ps1"\r\npause\r\n',encoding='ascii')
    repair=dict(schema=1,hermes_revision=HERMES_REVISION,dependency='prompt_toolkit==3.0.52',
        files={name:hashlib.sha256((out/name).read_bytes()).hexdigest() for name in HERMES_REQUIRED_FILES})
    (out/'hermes-dependency-repair.json').write_text(json.dumps(repair,indent=2)+'\n',encoding='utf-8')
    (out/'Upgrade.cmd').write_text('@echo off\r\ncd /d "%~dp0"\r\nif not exist "runtime\\python\\pythonw.exe" (echo Package incomplete. Extract the entire ZIP first. & pause & exit /b 2)\r\nstart "" "runtime\\python\\pythonw.exe" -I -B "upgrade.py"\r\n',encoding='ascii')
    if (out/'Setup.cmd').exists():shutil.copyfile(out/'Setup.cmd',out/'开始使用.cmd')
    shutil.copyfile(ROOT/'gateway/onboarding.html',out/'开箱上手.html')
    shutil.copyfile(ROOT/'docs/user/完整语音版与原架构回退.md',out/'完整语音版与原架构回退.md')


def build(args):
    out=args.output.resolve()
    if out.exists():raise ValueError('bundle_new_output_required')
    original=args.runtime_root.resolve();manifest=json.loads((original/'runtime-manifest.json').read_bytes())
    for name,digest in manifest['files'].items():
        path=original/'runtime'/name
        if not path.resolve().is_relative_to(original/'runtime') or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
            raise ValueError('bundle_runtime_source_changed')
    out.mkdir(parents=True)
    for name in manifest['files']:
        target=out/'runtime'/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(original/'runtime'/name,target)
    shutil.copyfile(ROOT/'gateway/requirements-daily.txt',out/'runtime/requirements-daily.txt')
    env={k:v for k,v in os.environ.items() if not k.upper().startswith(('PYTHON','FERRO','HERMES'))}
    env['PIP_CONFIG_FILE']=os.devnull
    result=subprocess.run([str(out/'runtime/python/python.exe'),'-I','-B','-m','pip','install','--only-binary=:all:',
        '--disable-pip-version-check','-r',str(out/'runtime/requirements-daily.txt')],env=env,capture_output=True,timeout=300)
    if result.returncode:raise ValueError('bundle_dependencies_failed')
    deployment.build(args.application_source,out/'application')
    shutil.copytree(args.hermes_python,out/'hermes/python',ignore=shutil.ignore_patterns(
        '__pycache__','*.pyc','Scripts','__editable__*','hermes_agent-*.dist-info'))
    archive=hashlib.sha256(args.hermes_archive.read_bytes()).hexdigest()
    if archive!='912229e68efc1765133b7fca3f56b735bec39b887186f2b05bb4f1b4a81b7c87':
        raise ValueError('bundle_hermes_public_archive_changed')
    with zipfile.ZipFile(args.hermes_archive) as source:
        for info in source.infolist():
            target=out/'hermes/source'/info.filename
            if not target.resolve().is_relative_to(out/'hermes/source'):raise ValueError('bundle_archive_path_invalid')
            if not info.is_dir():target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(source.read(info))
    shutil.copytree(args.firmware,out/'factory-firmware')
    shutil.copyfile(ROOT/'docs/user/首次安装与验收.md',out/'首次使用说明.md')
    shutil.copyfile(ROOT/'docs/user/HA连接与红外按钮.md',out/'HA连接与红外按钮.md')
    shutil.copyfile(ROOT/'docs/user/磁流体模式.md',out/'磁流体模式.md')
    upgrade_entry(out)
    (out/'Setup.cmd').write_text('@echo off\r\ncd /d "%~dp0"\r\nif not exist "runtime\\python\\pythonw.exe" (echo Package incomplete. Extract the entire ZIP first. & pause & exit /b 2)\r\nstart "" "runtime\\python\\pythonw.exe" -I -B "bootstrap.py"\r\n',encoding='ascii')
    shutil.copyfile(out/'Setup.cmd',out/'开始使用.cmd')
    (out/'bootstrap.py').write_text('''import sys
from pathlib import Path
bundle=Path(__file__).resolve().parent
sys.path.insert(0,str(bundle/'application'))
try:
    from gateway.first_install_ui import run
    run(bundle=bundle)
except Exception:
    import tkinter as tk
    from tkinter import messagebox
    w=tk.Tk();w.withdraw()
    messagebox.showerror('安装向导','无法打开安装向导，请重新完整解压并核对安装包。错误码 INSTALL_BOOTSTRAP_FAILED')
    w.destroy()
''',encoding='utf-8')
    runtime=out/'runtime'
    runtime_hashes={p.relative_to(runtime).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
        for p in runtime.rglob('*') if p.is_file() and p.suffix!='.pyc' and '__pycache__' not in p.parts}
    (out/'runtime-manifest.json').write_text(json.dumps(dict(manifest,files=runtime_hashes),indent=2)+'\n')
    files={p.relative_to(out).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
        for p in out.rglob('*') if p.is_file() and p.suffix!='.pyc' and '__pycache__' not in p.parts}
    audit_public_bundle(out,files)
    m=dict(schema=1,kind='first_user_windows_x64',files=files,production_accepted=False,
        offline_application_install=True,hermes_revision=HERMES_REVISION,hermes_public_archive_sha256=archive,
        clean_windows_physical_tested=False,factory_firmware_physical_tested=False)
    (out/'bundle-manifest.json').write_text(json.dumps(m,indent=2)+'\n')
    verify_bundle(out)
    return dict(status='public_bundle_built',files=len(files),bytes=sum((out/n).stat().st_size for n in files),
        output=str(out),clean_windows_physical_tested=False,production_accepted=False)


def audit_public_bundle(out,files):
    private_names={'settings.dpapi','ha-integration.dpapi','first-install.dpapi','pairing.sqlite','voice.daily.local.json','config.local.json','SOUL.local.md'}
    if any(Path(n).name in private_names for n in files):raise ValueError('bundle_private_file_detected')
    for name in files:
        p=out/name
        if p.suffix in ('.py','.json','.yaml','.toml','.pth','.txt','.md','.conf'):
            raw=p.read_bytes().lower()
            # Site-specific identity deny-lists belong to the publisher's private
            # audit configuration, rather than the public source distribution.
            if b'-----begin private key-----' in raw or b'-----begin rsa private key-----' in raw:
                raise ValueError('bundle_private_key_detected')


def main():
    p=argparse.ArgumentParser();p.add_argument('--output',type=Path,required=True)
    p.add_argument('--runtime-root',type=Path,required=True);p.add_argument('--hermes-python',type=Path,required=True)
    p.add_argument('--hermes-archive',type=Path,required=True);p.add_argument('--firmware',type=Path,required=True)
    p.add_argument('--application-source',type=Path,default=ROOT)
    p.add_argument('--refresh-application',action='store_true');args=p.parse_args()
    if args.refresh_application:
        out=args.output.resolve();m=verify_bundle(out)
        # A version refresh changes only public application/document/firmware inputs.
        import tempfile
        with tempfile.TemporaryDirectory(prefix='ff-public-refresh-') as temporary:
            release=Path(temporary)/'application';deployment.build(args.application_source,release)
            shutil.copytree(release,out/'application',dirs_exist_ok=True)
        deployment.ensure_mode_runtime(out/'application',out)
        shutil.copyfile(ROOT/'docs/user/首次安装与验收.md',out/'首次使用说明.md')
        shutil.copyfile(ROOT/'docs/user/HA连接与红外按钮.md',out/'HA连接与红外按钮.md')
        shutil.copyfile(ROOT/'docs/user/磁流体模式.md',out/'磁流体模式.md')
        upgrade_entry(out)
        shutil.copytree(args.firmware,out/'factory-firmware',dirs_exist_ok=True)
        m['files']={p.relative_to(out).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in out.rglob('*') if p.is_file() and p.name!='bundle-manifest.json' and p.suffix!='.pyc' and '__pycache__' not in p.parts}
        audit_public_bundle(out,m['files'])
        (out/'bundle-manifest.json').write_text(json.dumps(m,indent=2)+'\n')
        verify_bundle(out);print(json.dumps(dict(status='public_bundle_refreshed',files=len(m['files']))))
    else:print(json.dumps(build(args),ensure_ascii=False))


if __name__=='__main__':main()
