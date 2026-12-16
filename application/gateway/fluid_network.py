"""Fluid requests through the daily worker's existing paired HTTPS connection."""
import json
import secrets
import time

from .core import Rejected, canonical, strict_json
from .network_identity import _load
from .personal_hermes import write_json
from .runtime_paths import runtime_root


def available():
    try:value=json.loads((runtime_root()/'daily-voice/status.json').read_bytes())
    except (FileNotFoundError,ValueError):return False
    return value.get('phase') in ('ready','responding') and time.time()*1000-value.get('updated_unix_ms',0)<15000


def request(op, revision=0, config=None):
    if not available():raise ValueError('日常后台正在恢复连接，设备按保活期限暂停输出')
    folder = runtime_root() / 'daily-voice/fluid-requests' / secrets.token_hex(16)
    folder.mkdir(parents=True)
    expires = time.time() + 8
    write_json(folder / 'request.json', dict(op=op, revision=revision, config=config, expires=expires))
    try:
        while time.time() < expires + 1:
            result = folder / 'result.json'
            if result.exists():
                value = json.loads(result.read_bytes())
                if 'error' in value:
                    raise ValueError(value['error'])
                return value['device']
            time.sleep(.05)
        raise ValueError('日常后台未及时确认；请确认后台 ready、设备在同一 Wi-Fi，勿连续重试')
    finally:
        # An unclaimed operation must never run after the page has given up.
        (folder / 'request.json').unlink(missing_ok=True)
        if not (folder / 'running.json').exists():
            (folder / 'result.json').unlink(missing_ok=True)
            try:folder.rmdir()
            except OSError:pass


def handle_requests(controller, root):
    requests = sorted((root / 'fluid-requests').glob('*/request.json'))
    if not requests:return
    path = requests[0]
    claimed = path.with_name('running.json')
    try:path.rename(claimed)
    except FileNotFoundError:return
    try:
        value = strict_json(claimed.read_bytes(), 4096)
        result = dict(device=device_request(controller, value))
    except Exception as error:
        result = dict(error=str(error))
    write_json(path.with_name('result.json'), result)
    claimed.unlink()
    # Retain no completed request bodies on disk after the waiting page consumes them.
    for old in (root / 'fluid-requests').glob('*/result.json'):
        try:age = time.time() - old.stat().st_mtime
        except FileNotFoundError:continue
        if age > 60:
            old.unlink(missing_ok=True)
            try:old.parent.rmdir()
            except OSError:pass


def device_request(c, value):
    if (not isinstance(value, dict) or set(value) != {'op', 'revision', 'config', 'expires'}
            or value['op'] not in ('status', 'apply', 'ping', 'off', 'restore')
            or type(value['revision']) is not int or not 0 <= value['revision'] <= 0xffffffff
            or type(value['expires']) not in (int, float) or not time.time() < value['expires'] <= time.time() + 10):
        raise Rejected('FLUID_REQUEST_EXPIRED_OR_INVALID')
    checker = c.wake_checker
    t = checker.transcript
    with c.request_gate:
        if c.stopped.is_set() or not c.admission.maintain(reserve_seconds=4):
            raise Rejected('FLUID_CONNECTION_LOST')
        store, active = checker.project.open_bound_readonly()
        try:
            if active != t or not checker.interface_current():raise Rejected('FLUID_BINDING_CHANGED')
            transport = checker.transport_factory(checker.transport.profile,
                _load(checker.project.root / 'identity/host-identity.dpapi'),
                (checker.project.root / 'identity/ca.pem').read_bytes(), verify_name=t.tls_name,
                device_id=t.device_id, pinned_device_key=t.device_key, host_id=t.host_id, pinned_host_key=t.host_key,
                deadline=time.monotonic() + 3, max_requests=1, max_response_bytes=4096)
            transport.cancelled = c.stopped
            rid = secrets.token_hex(16)
            body = dict(schema=1, op=value['op'], revision=value['revision'], config=value['config'],
                host_id=t.host_id, device_id=t.device_id, binding_epoch=t.binding_epoch,
                transcript_sha256=t.digest(), boot_id=c.admission.boot_id, request_id=rid)

            def fresh_body():
                remaining_ms = int((value['expires'] - time.time()) * 1000)
                if remaining_ms <= 0:raise Rejected('FLUID_REQUEST_EXPIRED')
                now = checker.clock_ms()
                return canonical(dict(body, issued_ms=now-1000,
                    expires_ms=now+min(2000, remaining_ms))).encode()

            response = transport.request('POST', '/api/network/fluid', body_factory=fresh_body)
            if response.status != 200:raise Rejected('请先更新支持 Wi-Fi 模式控制的 S3 固件')
            reply = strict_json(response.body, 4096)
            if response.peer_spki != t.device_key or not isinstance(reply, dict):
                raise Rejected('请先更新支持 Wi-Fi 模式控制的 S3 固件')
            if reply.get('ok') is not True:raise Rejected(reply.get('error', 'FLUID_DEVICE_REJECTED'))
            if (reply.get('protocol') != 1 or reply.get('request_id') != rid or reply.get('device_id') != t.device_id
                    or any(type(reply.get(k)) is not bool for k in ('owned', 'active', 'audio', 'armed'))
                    or any(type(reply.get(k)) is not int or not 0 <= reply[k] <= high for k, high in
                        (('revision', 0xffffffff), ('target', 1000), ('applied', 1000), ('ceiling', 100), ('carrier_hz', 100000)))):
                raise Rejected('FLUID_RESULT_UNKNOWN')
            if not store.current(t) or not checker.interface_current():raise Rejected('FLUID_BINDING_CHANGED')
            reply['boot_id']=c.admission.boot_id
            return reply
        finally:store.close()
