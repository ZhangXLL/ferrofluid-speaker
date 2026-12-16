"""Pinned upstream byte-encoding corrections in a private Python namespace."""
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import sys

from .core import Rejected

ROOT=Path(__file__).resolve().parents[1]
PATCH=ROOT/'firmware/security2/compatibility.json'
SRP='examples/protocols/esp_local_ctrl/scripts/security/srp6a.py'
SECURITY='components/protocomm/src/security/security2.c'


def corrected_source(idf_path,relative):
    spec=json.loads(PATCH.read_text(encoding='utf-8'))
    entry=next(row for row in spec['files'] if row['path']==relative)
    path=Path(idf_path)/relative
    raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=entry['sha256']:
        raise Rejected('NET_SECURITY2_UPSTREAM_CHANGED')
    source=raw.decode('utf-8')
    for replacement in entry['replacements']:
        before,after=replacement['before'],replacement['after']
        if source.count(before)!=1:raise Rejected('NET_SECURITY2_PATCH_ANCHOR_CHANGED')
        source=source.replace(before,after)
    return source


def compatible_security2(idf_path):
    from .network_security2 import official_security2
    official_security2(idf_path)
    name='_ferrofluid_compatible_security'
    if name not in sys.modules:
        scripts=Path(idf_path)/'examples/protocols/esp_local_ctrl/scripts'
        package=importlib.util.module_from_spec(importlib.util.spec_from_loader(name,loader=None,is_package=True))
        package.__path__=[str(scripts/'security')]
        srp=importlib.util.module_from_spec(importlib.util.spec_from_loader(name+'.srp6a',loader=None))
        exec(compile(corrected_source(idf_path,SRP),str(scripts/'security/srp6a.py')+' [isolated encoding patch]','exec'),srp.__dict__)
        sys.modules[name]=package
        sys.modules[name+'.srp6a']=srp
    module=importlib.import_module(name+'.security2')
    return module.Security2,module.generate_salt_and_verifier
