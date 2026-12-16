"""Per-user, DPAPI-protected local settings. No network, device or logging."""
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .core import Rejected, canonical, strict_json

MAX_BYTES = 65536
MAGIC = b'FERRO-SETTINGS-1\x00'
ROOT = Path(__file__).resolve().parent
RESERVED_CREDENTIAL_NAMES = {'FERRO_ASR_TOKEN'}


class SettingsFailure(Rejected):
    pass


def settings_path():
    base = os.environ.get('LOCALAPPDATA')
    if not base:
        raise SettingsFailure('settings_windows_profile_unavailable')
    return Path(base) / 'FerrofluidGateway' / 'settings.dpapi'


def _dpapi(data, decrypt=False):
    if os.name != 'nt':
        raise SettingsFailure('settings_windows_required')
    class Blob(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_ubyte))]
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    out = Blob()
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                   ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    try:
        # Current-user scope (no LOCAL_MACHINE), UI_FORBIDDEN, no prompt or entropy.
        if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(out)):
            raise SettingsFailure('settings_decrypt_failed' if decrypt else 'settings_encrypt_failed')
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        if out.pbData:
            ctypes.memset(out.pbData, 0, out.cbData)
            kernel.LocalFree(out.pbData)
        ctypes.memset(buf, 0, len(data))


def _document(value):
    if (not isinstance(value, dict) or set(value) != {'schema', 'profiles', 'credentials', 'tool_config'}
            or type(value['schema']) is not int or value['schema'] != 1
            or not isinstance(value['profiles'], dict) or set(value['profiles']) - {'assistant', 'asr'}
            or not isinstance(value['credentials'], dict) or len(value['credentials']) > 32
            or not isinstance(value['tool_config'], str)):
        raise SettingsFailure('settings_format_invalid')
    for profile in value['profiles'].values():
        if not isinstance(profile, dict):raise SettingsFailure('settings_format_invalid')
    for key, entry in value['credentials'].items():
        if (not isinstance(entry, dict) or set(entry) != {'name', 'binding', 'value'}
                or not all(isinstance(x, str) for x in entry.values())
                or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', entry['name'])
                or entry['name'].upper() in RESERVED_CREDENTIAL_NAMES
                or key != credential_id(entry['name'], entry['binding'])
                or not valid_secret(entry['value'])):
            raise SettingsFailure('settings_format_invalid')
    return value


def valid_secret(value, maximum=4096):
    return isinstance(value, str) and 0 < len(value) <= maximum and all(33 <= ord(c) <= 126 for c in value)


class LocalSettings:
    def __init__(self, path=None, *, protect=None, unprotect=None):
        self.path = Path(path) if path is not None else settings_path()
        self.protect = protect or _dpapi
        self.unprotect = unprotect or (lambda raw: _dpapi(raw, decrypt=True))

    def load(self):
        try:
            with self.path.open('rb') as source:raw = source.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return dict(schema=1, profiles={}, credentials={}, tool_config=''), None
        except OSError:
            raise SettingsFailure('settings_read_failed') from None
        if len(raw) > MAX_BYTES or not raw.startswith(MAGIC):raise SettingsFailure('settings_format_invalid')
        try:
            doc = _document(strict_json(self.unprotect(raw[len(MAGIC):]), MAX_BYTES))
        except SettingsFailure:raise
        except Exception:raise SettingsFailure('settings_decrypt_failed') from None
        return doc, hashlib.sha256(raw).hexdigest()

    def save(self, doc, expected_revision):
        raw = canonical(_document(doc)).encode('utf-8')
        if len(raw) > MAX_BYTES - 4096:raise SettingsFailure('settings_size_limit')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive lock prevents two settings windows overwriting each other.
        lock = self.path.with_suffix('.lock')
        try:fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:raise SettingsFailure('settings_busy') from None
        temp = None
        try:
            os.close(fd)
            _, revision = self.load()
            if revision != expected_revision:raise SettingsFailure('settings_changed_reload')
            encrypted = MAGIC + self.protect(raw)
            if len(encrypted) > MAX_BYTES:raise SettingsFailure('settings_size_limit')
            handle, temp = tempfile.mkstemp(prefix='.settings-', suffix='.tmp', dir=self.path.parent)
            with os.fdopen(handle, 'wb') as out:
                out.write(encrypted);out.flush();os.fsync(out.fileno())
            os.replace(temp, self.path);temp = None
            return hashlib.sha256(encrypted).hexdigest()
        except SettingsFailure:raise
        except Exception:raise SettingsFailure('settings_save_failed') from None
        finally:
            if temp:
                try:os.unlink(temp)
                except OSError:pass
            try:lock.unlink()
            except OSError:pass


def _store():
    # No test-only environment switch that silently redirects credentials.
    if os.name != 'nt' or not os.environ.get('LOCALAPPDATA'):return None
    return LocalSettings()


def managed_profile(kind):
    store = _store()
    if store is None:return None
    return store.load()[0]['profiles'].get(kind)


def credential(name, binding):
    # Explicit process overrides remain compatible; blank falls back to vault.
    value = os.environ.get(name)
    if value:return value
    store = _store()
    if store is None:return ''
    entry = store.load()[0]['credentials'].get(credential_id(name, binding))
    if not entry:return ''
    if entry['name'] != name or entry['binding'] != binding:raise SettingsFailure('settings_binding_invalid')
    return entry['value']


def credential_id(name, binding):
    return hashlib.sha256(canonical([name, binding]).encode()).hexdigest()


def tool_config_path():
    from .runtime_paths import tool_config
    installed=tool_config()
    if installed is not None:return installed
    store = _store()
    path = store.load()[0]['tool_config'] if store else ''
    if path:return Path(path)
    local = ROOT / 'config.local.json'
    return local if local.is_file() else ROOT / 'config.example.json'


def default_asr_path():
    local = ROOT / 'asr.config.local.json'
    return local if local.is_file() else ROOT / 'asr.config.example.json'


def validate_profiles(assistant, asr, tool_path):
    from .assistant_provider import CompatibleAssistantProvider
    from .asr import XunfeiASR
    from .assistant import load_policy
    CompatibleAssistantProvider(assistant)
    XunfeiASR(asr)
    if tool_path:
        if not Path(tool_path).is_absolute():raise SettingsFailure('settings_tool_path_absolute_required')
        load_policy(Path(tool_path))


def credential_specs(assistant, asr):
    return [('模型 API Key', assistant['api_key_env'], assistant['endpoint'], 4096),
            ('讯飞 APPID', asr['app_id_env'], 'xunfei_iat:v2/iat', 256),
            ('讯飞 APIKey', asr['api_key_env'], 'xunfei_iat:v2/iat', 256),
            ('讯飞 APISecret', asr['api_secret_env'], 'xunfei_iat:v2/iat', 256)]


def save_profiles(store, assistant, asr, tool_path, updates, revision):
    validate_profiles(assistant, asr, tool_path)
    doc, current = store.load()
    if current != revision:raise SettingsFailure('settings_changed_reload')
    specs = credential_specs(assistant, asr)
    if any(name.upper() in RESERVED_CREDENTIAL_NAMES for _, name, _, _ in specs):
        raise SettingsFailure('settings_session_token_forbidden')
    if len({name for _,name,_,_ in specs}) != len(specs):
        raise SettingsFailure('settings_credential_names_must_differ')
    if set(updates) - {name for _, name, _, _ in specs}:raise SettingsFailure('settings_credential_name_invalid')
    for _, name, binding, maximum in specs:
        value = updates.get(name)
        if value is None:continue  # Empty GUI entry preserves saved value, never erases it.
        if not valid_secret(value, maximum):raise SettingsFailure('settings_credential_invalid')
        doc['credentials'][credential_id(name, binding)] = dict(name=name, binding=binding, value=value)
    doc.update(profiles=dict(assistant=dict(assistant), asr=dict(asr)), tool_config=tool_path)
    return store.save(doc, revision)
