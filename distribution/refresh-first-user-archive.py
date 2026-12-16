"""Refresh explicit public files directly from a verified prior installation ZIP."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from gateway.daily_deployment import verify
from gateway.first_install import HERMES_REQUIRED_FILES


def sha(raw):return hashlib.sha256(raw).hexdigest()


def main():
    parser=argparse.ArgumentParser()
    for name in ('base-zip','application','overlay','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args=parser.parse_args();out=args.output.resolve();partial=out.with_suffix('.partial')
    if out.exists() or partial.exists():raise ValueError('new_archive_output_required')
    expected=args.base_zip.with_suffix('.zip.sha256').read_text(encoding='utf-8').split()[0]
    with args.base_zip.open('rb') as stream:
        if hashlib.file_digest(stream,'sha256').hexdigest()!=expected:raise ValueError('base_zip_checksum_changed')
    app=verify(args.application);updates={}
    for name in (*app['files'],'daily-manifest.json'):
        updates['application/'+name]=(args.application/name).read_bytes()
    for path in args.overlay.rglob('*'):
        if path.is_file():
            name=path.relative_to(args.overlay).as_posix()
            if name.startswith(('application/','runtime/','hermes/')) or name=='bundle-manifest.json':
                raise ValueError('overlay_not_public_release_metadata')
            updates[name]=path.read_bytes()
    out.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(args.base_zip) as prior:
        manifests=[name for name in prior.namelist() if name.count('/')==1 and name.endswith('/bundle-manifest.json')]
        if len(manifests)!=1:raise ValueError('unique_bundle_manifest_required')
        prefix=manifests[0].removesuffix('bundle-manifest.json')
        original=json.loads(prior.read(manifests[0]));files={}
        if not set(HERMES_REQUIRED_FILES)<=set(original['files']):
            raise ValueError('base_zip_hermes_dependencies_missing')
        if set(prior.namelist())!={prefix+n for n in original['files']}|{manifests[0]}:
            raise ValueError('base_zip_inventory_changed')
        with zipfile.ZipFile(partial,'w',zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
            for name,digest in original['files'].items():
                raw=prior.read(prefix+name)
                if sha(raw)!=digest:raise ValueError('base_zip_file_changed:'+name)
                if name.startswith('application/') and name.removeprefix('application/') not in set(app['files'])|{'daily-manifest.json'}:
                    continue
                raw=updates.pop(name,raw);files[name]=sha(raw);archive.writestr(prefix+name,raw)
            for name,raw in updates.items():files[name]=sha(raw);archive.writestr(prefix+name,raw)
            manifest=dict(original,files=files)
            encoded=(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
            archive.writestr(prefix+'bundle-manifest.json',encoded)
    with zipfile.ZipFile(partial) as archive:
        if set(archive.namelist())!={prefix+n for n in files}|{prefix+'bundle-manifest.json'}:
            raise ValueError('refreshed_zip_inventory_changed')
        for name,digest in files.items():
            if sha(archive.read(prefix+name))!=digest:raise ValueError('refreshed_zip_content_changed')
        factory=json.loads(archive.read(prefix+'factory-firmware/firmware-manifest.json'))
    digest=sha(partial.read_bytes());partial.rename(out)
    out.with_suffix('.zip.sha256').write_text(digest+'  '+out.name+'\n',encoding='utf-8')
    report=dict(schema=1,kind='first_user_windows_x64_zip',file=out.name,sha256=digest,
        bytes=out.stat().st_size,files=len(files)+1,zip_contents_verified=True,
        application_package_id=app['package_id'],factory_firmware=factory,
        clean_windows_physical_tested=False,factory_firmware_physical_tested=False,production_accepted=False)
    out.with_suffix('.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=True))


if __name__=='__main__':main()
