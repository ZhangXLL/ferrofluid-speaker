"""Export public, tracked Hermes source at one pinned revision, never dirty files."""
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import tarfile

REVISION = '4075c8fd5ade673c93f757903b003ddc52603577'
FILE_MAP_SHA256 = '1dfc50de58b744d962839907fc316580aff37630880dd4990eb820f9317b7655'
PACKAGES = {'agent', 'tools', 'hermes_cli', 'gateway', 'providers', 'locales', 'plugins'}


def prepare(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if destination.exists():
        return verify(destination)
    # Archive reads the Git object database, not the installed working files.
    archive = subprocess.run(['git', '-C', str(source), 'archive', REVISION],
                             capture_output=True, check=True).stdout
    members = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for item in tar:
            p = PurePosixPath(item.name)
            if (not item.isfile() or '..' in p.parts or p.is_absolute()
                    or p.name in ('AGENTS.md', '.env') or p.name.startswith('.')
                    or (len(p.parts) > 1 and p.parts[0] not in PACKAGES)
                    or p.suffix not in ('.py', '.json', '.yaml', '.md') and p.name != 'LICENSE'):
                continue
            members[item.name] = tar.extractfile(item).read()
    if 'run_agent.py' not in members or 'agent/conversation_loop.py' not in members:
        raise ValueError('hermes_source_incomplete')
    destination.mkdir(parents=True, exist_ok=False)
    for name, data in members.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manifest = {'revision': REVISION, 'files': {k: hashlib.sha256(v).hexdigest() for k, v in sorted(members.items())}}
    (destination / 'source-manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    return verify(destination)


def verify(destination):
    destination = Path(destination).resolve()
    manifest = json.loads((destination / 'source-manifest.json').read_text(encoding='utf-8'))
    if (manifest['revision'] != REVISION or hashlib.sha256(json.dumps(
            manifest['files'], sort_keys=True, separators=(',', ':')).encode()).hexdigest() != FILE_MAP_SHA256):
        raise ValueError('hermes_revision_mismatch')
    for name, digest in manifest['files'].items():
        p = PurePosixPath(name)
        if p.is_absolute() or '..' in p.parts:
            raise ValueError('hermes_manifest_invalid')
        target = destination / name
        if (target.is_symlink() or any(p.is_symlink() for p in target.parents)
                or hashlib.sha256(target.read_bytes()).hexdigest() != digest):
            raise ValueError('hermes_source_changed')
    actual = {p.relative_to(destination).as_posix() for p in destination.rglob('*') if p.is_file()}
    if actual != set(manifest['files']) | {'source-manifest.json'}:
        raise ValueError('hermes_stage_extra_files')
    return manifest
