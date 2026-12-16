"""Verify the public snapshot without importing device or model integrations."""
import hashlib
import json
from pathlib import Path

root=Path(__file__).resolve().parents[1]
manifest=json.loads((root/'source-manifest.json').read_text(encoding='utf-8'))
for name,digest in manifest['files'].items():
    path=root/name
    if not path.resolve().is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
        raise SystemExit('Source changed: '+name)
print('Verified '+str(len(manifest['files']))+' public source files.')
