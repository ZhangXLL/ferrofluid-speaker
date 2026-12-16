"""Package only verified public bundle files and verify the ZIP's actual contents."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from gateway.first_install import verify_bundle


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--bundle',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args();bundle=args.bundle.resolve();output=args.output.resolve()
    if output.exists() or output.with_suffix('.partial').exists():raise ValueError('release_new_output_required')
    manifest=verify_bundle(bundle)
    with tempfile.TemporaryDirectory(prefix='ff-public-hermes-import-') as temporary:
        env={k:v for k,v in os.environ.items() if not k.upper().startswith(('PYTHON','HERMES','FERRO'))}
        env.update(HERMES_HOME=temporary,HOME=temporary,USERPROFILE=temporary,
            APPDATA=str(Path(temporary)/'Roaming'),LOCALAPPDATA=str(Path(temporary)/'Local'))
        code='import sys;sys.path.insert(0,sys.argv[1]);import prompt_toolkit.application,cli,run_agent;print("HERMES_IMPORT_OK")'
        native=subprocess.run([str(bundle/'hermes/python/python.exe'),'-I','-B','-c',code,str(bundle/'hermes/source')],
            cwd=temporary,env=env,capture_output=True,timeout=90)
        if native.returncode or b'HERMES_IMPORT_OK' not in native.stdout:
            raise ValueError('release_native_hermes_import_failed:'+native.stderr.decode(errors='replace')[-800:])
    files=dict(manifest['files'])
    files['bundle-manifest.json']=hashlib.sha256((bundle/'bundle-manifest.json').read_bytes()).hexdigest()
    prefix=bundle.name+'/'
    temporary=output.with_suffix('.partial');output.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(temporary,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
        for name in sorted(files):archive.write(bundle/name,prefix+name)
    with zipfile.ZipFile(temporary) as archive:
        if len(archive.namelist())!=len(files) or set(archive.namelist())!={prefix+n for n in files}:
            raise ValueError('release_zip_inventory_changed')
        for name,digest in files.items():
            if hashlib.sha256(archive.read(prefix+name)).hexdigest()!=digest:
                raise ValueError('release_zip_content_changed')
    digest=hashlib.sha256(temporary.read_bytes()).hexdigest();temporary.rename(output)
    output.with_suffix('.zip.sha256').write_text(digest+'  '+output.name+'\n',encoding='utf-8')
    report=dict(schema=1,kind='first_user_windows_x64_zip',file=output.name,sha256=digest,
        bytes=output.stat().st_size,files=len(files),zip_contents_verified=True,
        application_package_id=json.loads((bundle/'application/daily-manifest.json').read_bytes())['package_id'],
        native_hermes_blank_home_import_verified=True,
        factory_firmware=json.loads((bundle/'factory-firmware/firmware-manifest.json').read_bytes()),
        clean_windows_physical_tested=False,factory_firmware_physical_tested=False,production_accepted=False)
    output.with_suffix('.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':main()
