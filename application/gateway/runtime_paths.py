"""Stable installed paths; an absent descriptor keeps the development layout."""
import json
import os
from pathlib import Path
import shutil

APP_ROOT = Path(__file__).resolve().parents[1]


def deployment():
    path = os.environ.get('FERROFLUID_RUNTIME_CONFIG')
    if not path:return None
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    keys = {'schema', 'data_root', 'broker_executable', 'password_tool', 'legacy_password_file', 'tool_config'}
    if (not isinstance(value, dict) or set(value) != keys or type(value['schema']) is not int
            or value['schema'] != 1 or any(not isinstance(value[k], str) or not Path(value[k]).is_absolute()
                for k in keys - {'schema'})):
        raise ValueError('DEPLOYMENT_RUNTIME_CONFIG_INVALID')
    return value


def data_root():
    value = deployment()
    return Path(value['data_root']) if value else APP_ROOT


def runtime_root():return data_root()/'.agent-runtime'


def device_ledger():return data_root()/'gateway/.state/dialog.sqlite3'


def owner_path(host, device):
    value = deployment()
    base = Path(value['data_root'])/'owners' if value else Path.home()/'.codex/agent-staging'
    return base/('ferrofluid-owner-'+host+'-'+device)/'owner.sqlite'


def broker_sessions():
    value = deployment()
    base = Path(value['data_root'])/'runtime' if value else Path.home()/'.codex/agent-staging'
    base.mkdir(parents=True, exist_ok=True)
    return base


def broker_file(key, name):
    value = deployment()
    if value:return Path(value[key])
    found = shutil.which(name)
    return Path(found) if found else Path('D:/Mosquitto')/name


def tool_config():
    value = deployment()
    return Path(value['tool_config']) if value else None
