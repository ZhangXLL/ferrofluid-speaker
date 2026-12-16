"""Password-encrypted transfer of the existing installation's durable identity."""
import io
from contextlib import closing
import json
import os
import re
from pathlib import Path, PurePosixPath
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import zipfile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .core import Rejected
from .local_settings import LocalSettings, MAGIC as SETTINGS_MAGIC, _dpapi, credential_id
from .personal_hermes import write_json

MAGIC = b"FERRO-COMPUTER-TRANSFER-1\0"
DPAPI_HEADERS = (SETTINGS_MAGIC, b"FERRO-NETWORK-IDENTITY-1\0",
                 b"FERRO-ENROLLMENT-CA-1\0", b"FERRO-MANAGED-BROKER-1\0")
MAX_ARCHIVE = 256 * 1024 * 1024
FOLDERS = {'pairing', 'owners', 'gateway', 'private', 'fluid-modes', '.agent-runtime'}


def _key(password, salt):
    if not isinstance(password, str) or not 12 <= len(password) <= 256:
        raise Rejected("MIGRATION_PASSWORD_MINIMUM_12")
    return Scrypt(salt=salt, length=32, n=32768, r=8, p=1).derive(password.encode("utf-8"))


def _dpapi_header(raw):
    return next((header for header in DPAPI_HEADERS if raw.startswith(header)), b"")


def export_computer(root, destination, password):
    from .daily_deployment import owned, stop
    from .network_pairing_project import open_project
    root = owned(root)
    destination = Path(destination).resolve()
    if destination.exists() or destination.is_relative_to(root / "data"):
        raise Rejected("MIGRATION_NEW_OUTPUT_REQUIRED")
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    key = _key(password, salt)
    daily = json.loads((root / "data/gateway/voice.daily.local.json").read_bytes())
    plan = json.loads(Path(daily["plan_path"]).read_bytes())
    project = open_project(plan["project_root"])
    if project.root != root / "data/pairing":
        raise Rejected("MIGRATION_INSTALL_PAIRING_REQUIRED")
    store, binding = project.open_bound_readonly()
    store.close()
    stop(root)
    files, protected = {}, []
    for folder in sorted(FOLDERS):
        for path in (root / "data" / folder).rglob("*"):
            if not path.is_file() or path.name.endswith(("-wal", "-shm")):
                continue
            if path.is_symlink() or not path.resolve().is_relative_to(root / 'data'):
                raise Rejected('MIGRATION_LINKED_DATA_UNSUPPORTED')
            name = path.relative_to(root / "data").as_posix()
            if (name.startswith('.agent-runtime/fluid-modes/') or
                    name in {'.agent-runtime/daily-voice/status.json', '.agent-runtime/daily-voice/stop.request',
                             '.agent-runtime/daily-voice/service.lock', '.agent-runtime/daily-voice/personal-hermes/current-task.json'}
                    or name.startswith('.agent-runtime/daily-voice/connections/')):
                continue
            if name.startswith('.agent-runtime/') and (path.name in {
                    'request.json','running.json','device-request.json','device-response.json',
                    'interaction.json','interaction-answer.json'} or path.name.endswith('.request')):
                name='.agent-runtime/migration-archived-requests/'+name[len('.agent-runtime/'):]
            if path.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
                # Snapshot SQLite with its pending WAL, even when another reader holds it.
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
                    with tempfile.TemporaryDirectory() as temporary:
                        snapshot = Path(temporary) / "snapshot.sqlite"
                        with closing(sqlite3.connect(snapshot)) as target:
                            source.backup(target)
                            if target.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                                raise Rejected('MIGRATION_DATABASE_INVALID')
                        raw = snapshot.read_bytes()
            else:
                raw = path.read_bytes()
            if path.suffix == ".dpapi":
                header = _dpapi_header(raw)
                raw = header + _dpapi(raw[len(header):], decrypt=True)
                protected.append(name)
            files[name] = raw
    settings, _ = LocalSettings().load()
    asr = {}
    for label in ("APP_ID", "API_KEY", "API_SECRET"):
        name = "FERRO_ASR_" + label
        identity = credential_id(name, "xunfei_iat:v2/iat")
        if identity in settings["credentials"]:
            asr[identity] = settings["credentials"][identity]
    document = dict(schema=1, old_root=str(root), device_id=binding.device_id,
                    host_id=binding.host_id, binding_epoch=binding.binding_epoch,
                    transcript_sha256=binding.digest(), dpapi=protected, asr=asr)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("transfer.json", json.dumps(document).encode())
        for name, raw in files.items():
            archive.writestr("data/" + name, raw)
    payload = buffer.getvalue()
    if len(payload) > MAX_ARCHIVE or sum(map(len, files.values())) + len(json.dumps(document).encode()) > MAX_ARCHIVE:
        raise Rejected("MIGRATION_ARCHIVE_TOO_LARGE")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as stream:
        stream.write(MAGIC + salt + nonce + AESGCM(key).encrypt(nonce, payload, MAGIC))
    from .daily_voice_startup import shortcut, startup_folder, NAME
    shortcut(startup_folder()/NAME, root/'runtime/python/pythonw.exe',
        subprocess.list2cmdline(['-I','-B',str(root/'launch.py'),'--run']), remove=True)
    return dict(status="migration_exported_old_computer_stopped", device_id=binding.device_id,
                file=str(destination), credentials_encrypted=True)


def read_transfer(path, password):
    path = Path(path)
    if path.stat().st_size > MAX_ARCHIVE + 128:
        raise Rejected("MIGRATION_ARCHIVE_TOO_LARGE")
    raw = path.read_bytes()
    if not raw.startswith(MAGIC) or len(raw) < len(MAGIC) + 44:
        raise Rejected("MIGRATION_FILE_INVALID")
    offset = len(MAGIC)
    salt, nonce = raw[offset:offset+16], raw[offset+16:offset+28]
    try:
        payload = AESGCM(_key(password, salt)).decrypt(nonce, raw[offset+28:], MAGIC)
    except InvalidTag:
        raise Rejected("MIGRATION_PASSWORD_OR_FILE_INVALID") from None
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            infos = archive.infolist()
            if (len(infos) > 100000 or len({i.filename.casefold() for i in infos}) != len(infos)
                    or sum(i.file_size for i in infos) > MAX_ARCHIVE):
                raise ValueError()
            for info in infos:
                path = PurePosixPath(info.filename)
                if (path.as_posix()!=info.filename or any(part.endswith((' ','.')) for part in path.parts)
                        or path.is_absolute() or ".." in path.parts or "\\" in info.filename
                        or ":" in info.filename or info.is_dir()
                        or (info.filename != "transfer.json" and
                            (len(path.parts) < 3 or path.parts[:1] != ("data",)
                             or path.parts[1] not in FOLDERS))):
                    raise ValueError()
            document = json.loads(archive.read("transfer.json"))
            if (set(document) != {"schema", "old_root", "device_id", "host_id", "binding_epoch",
                                  "transcript_sha256", "dpapi", "asr"} or document["schema"] != 1
                    or not isinstance(document['old_root'], str) or not Path(document['old_root']).is_absolute()
                    or not isinstance(document["dpapi"], list) or not all(isinstance(n,str) and n.endswith('.dpapi') for n in document['dpapi'])
                    or not isinstance(document["asr"], dict)):
                raise ValueError()
            expected_asr={credential_id('FERRO_ASR_'+label,'xunfei_iat:v2/iat'):'FERRO_ASR_'+label
                          for label in ('APP_ID','API_KEY','API_SECRET')}
            if set(document['asr'])-set(expected_asr):raise ValueError()
            for identity,credential in document['asr'].items():
                if (not isinstance(credential,dict) or set(credential)!={'name','binding','value'}
                        or credential['name']!=expected_asr[identity] or credential['binding']!='xunfei_iat:v2/iat'
                        or not isinstance(credential['value'],str) or not 1<=len(credential['value'])<=128):raise ValueError()
            if (any(not isinstance(document[k],str) or not re.fullmatch('[0-9a-f]{'+str(n)+'}',document[k])
                    for k,n in [('device_id',12),('host_id',32),('transcript_sha256',64)])
                    or type(document['binding_epoch']) is not int or document['binding_epoch']<1):raise ValueError()
            files = {i.filename[5:]: archive.read(i) for i in infos if i.filename.startswith("data/")}
            if not set(document["dpapi"]).issubset(files):
                raise ValueError()
    except (ValueError, KeyError, zipfile.BadZipFile, TypeError):
        raise Rejected("MIGRATION_FILE_INVALID") from None
    return document, files


def import_computer(root, path, password, agent, selected):
    from .daily_deployment import owned
    from .network_pairing_project import open_project, _public_hashes, MANIFEST
    from .personal_hermes import validate_settings
    root = owned(root)
    validate_settings(agent)
    if (root / "data/gateway/voice.daily.local.json").exists() or (root / "data/pairing").exists():
        raise Rejected("MIGRATION_EMPTY_INSTALL_REQUIRED")
    document, files = read_transfer(path, password)
    old_root = document["old_root"]

    def remap(value):
        if isinstance(value, dict):
            return {key: remap(item) for key, item in value.items()}
        if isinstance(value, list):
            return [remap(item) for item in value]
        if isinstance(value, str):
            normalized = value.replace("\\", "/")
            old = old_root.replace("\\", "/").rstrip("/")
            if normalized == old or normalized.startswith(old + "/"):
                return str(root / normalized[len(old):].lstrip("/"))
        return value

    with tempfile.TemporaryDirectory(prefix=".migration-", dir=root) as temp:
        staging = Path(temp)
        for name, raw in files.items():
            if name in document["dpapi"]:
                header = _dpapi_header(raw)
                if header == SETTINGS_MAGIC:
                    value=remap(json.loads(raw[len(header):]));value['tool_config']=str(root/'data/gateway/tool-config.json')
                    raw=header+json.dumps(value).encode()
                elif name=='private/ha-integration.dpapi':
                    value=json.loads(raw)
                    if value.get('mqtt_mode')=='builtin':value['mqtt_host']=selected.interface.address
                    raw=json.dumps(value).encode()
                raw = header + _dpapi(raw[len(header):])
            elif name.endswith(".json"):
                raw = (json.dumps(remap(json.loads(raw)), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        daily_path = staging / "gateway/voice.daily.local.json"
        daily = json.loads(daily_path.read_bytes())
        daily.update(agent=agent, adapter_id=selected.adapter_id)
        plan_path = Path(daily["plan_path"])
        if not plan_path.is_relative_to(root / "data/gateway"):
            raise Rejected("MIGRATION_PLAN_PATH_INVALID")
        plan = json.loads((staging / plan_path.relative_to(root / "data")).read_bytes())
        plan.update(interface=selected.interface.identifier, interface_ip=selected.interface.address,
                    interface_cidr=selected.interface.subnet)
        write_json(staging / plan_path.relative_to(root / "data"), plan)
        write_json(daily_path, daily)
        from .network_broker import _configuration
        broker=json.loads((staging/'pairing/broker/broker.public.json').read_bytes())
        (staging/'pairing/broker/mosquitto.conf').write_text(
            _configuration(root/'data/pairing/broker',broker['bind_ip'],broker['port']),encoding='utf-8')
        # Existing completed transactions stay in SQLite. Only install paths change.
        manifest_path = staging / "pairing" / MANIFEST
        manifest = json.loads(manifest_path.read_bytes())
        manifest["public_files_sha256"] = _public_hashes(staging / "pairing")
        write_json(manifest_path, manifest)
        moved, previous = [], []
        try:
            for child in staging.iterdir():
                destination = root / "data" / child.name
                if destination.exists():
                    old = root / (".migration-before-" + child.name + "-" + secrets.token_hex(4))
                    destination.rename(old)
                    previous.append((old, destination))
                child.rename(destination)
                moved.append(destination)
            project = open_project(root / "data/pairing")
            store, binding = project.open_bound_readonly()
            store.close()
            if (binding.device_id, binding.host_id, binding.binding_epoch, binding.digest()) != (
                    document["device_id"], document["host_id"], document["binding_epoch"], document["transcript_sha256"]):
                raise Rejected("MIGRATION_BINDING_CHANGED")
            settings = LocalSettings()
            saved, revision = settings.load()
            for identity, credential in document["asr"].items():
                if identity in saved["credentials"] and saved["credentials"][identity] != credential:
                    raise Rejected("MIGRATION_EXISTING_ASR_CONFLICT")
                saved["credentials"][identity] = credential
            settings.save(saved, revision)
        except Exception:
            for destination in reversed(moved):
                destination.rename(staging / destination.name)
            for old, destination in reversed(previous):
                old.rename(destination)
            raise
        for old, _ in previous:
            shutil.rmtree(old)
    return dict(status="migration_imported", device_id=binding.device_id,
                binding_preserved=True, usb_required=False)
