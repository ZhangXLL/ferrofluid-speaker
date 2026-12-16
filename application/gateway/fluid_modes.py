"""Installed Windows mode controller through the paired daily Wi-Fi worker."""
import hmac
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .personal_hermes import write_json
from .runtime_paths import data_root, runtime_root

MODES = {'fixed': 0, 'random': 1, 'smooth': 2, 'pulse': 3}
DEFAULT = dict(mode='random', minimum=20, maximum=40, hz=2.0, gate_ppm=1000, high_percent=40)


def validate(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULT):
        raise ValueError('参数字段不完整')
    if value['mode'] not in MODES:
        raise ValueError('未知模式')
    for key, low, high in (('minimum', 0, 100), ('maximum', 0, 100),
                           ('gate_ppm', 1, 50000), ('high_percent', 10, 90)):
        if type(value[key]) is not int or not low <= value[key] <= high:
            raise ValueError('参数超出范围：' + key)
    if type(value['hz']) not in (int, float) or not 0.1 <= value['hz'] <= 10:
        raise ValueError('节奏频率须在 0.1–10 Hz')
    if value['minimum'] > value['maximum']:
        raise ValueError('最低占空比不能高于最高占空比')
    return dict(value)


class Tuner:
    def __init__(self, directory):
        self.directory = directory
        self.lock = threading.RLock()
        self.connected = False
        self.link_requested = False
        self.reconnecting = False
        self.resume_config = None
        self.boot_id = None
        self.pending_action = None
        self.device = None
        self.active = False
        self.persistent = False
        self.ui_seen = 0
        self.ack_at = 0
        self.revision = 0
        self.last_op = 0
        self.error = None
        self.closed = threading.Event()
        self.worker = threading.Thread(target=self._poll, daemon=True)
        self.worker.start()

    @staticmethod
    def ports():
        return ['已配对的音响（Wi-Fi）']

    def _command(self, op, config=None):
        from .fluid_network import request
        reply = request(op, self.revision, config)
        self.device = reply
        self.ack_at = time.monotonic()
        return reply

    def connect(self, port=None):
        with self.lock:
            if self.connected:
                raise ValueError('已连接，请先断开')
            reply = self._command('status')
            self.revision = reply['revision']
            self.connected = True
            self.link_requested = True
            self.boot_id = reply['boot_id']
            self.error = None

    def _poll(self):
        while not self.closed.wait(1):
            with self.lock:
                if not self.link_requested:
                    continue
                try:
                    if self.active and not self.persistent and time.monotonic() - self.ui_seen > 5:
                        self.active = False
                        self.resume_config = None
                        self.pending_action = 'off'
                    from .fluid_network import available
                    if not available():raise ValueError('日常后台正在恢复连接；当前参数保留，恢复后继续')
                    if not self.connected:
                        reply = self._command('status')
                        if reply['boot_id'] != self.boot_id:
                            self.active = self.persistent = False
                            self.resume_config = None
                            self.boot_id = reply['boot_id']
                        self.connected = True
                        self.revision = reply['revision']
                        if self.active:self._apply_config(self.resume_config)
                    if self.pending_action:
                        self._command(self.pending_action)
                        self.pending_action = None
                    elif self.active:
                        reply = self._command('ping')
                        if reply['revision'] != self.revision or not reply['active']:
                            self._apply_config(self.resume_config)
                    else:
                        self._command('status')
                    self.reconnecting = False
                    self.error = None
                except Exception as error:
                    self.error = str(error)
                    self.connected = False
                    self.reconnecting = True

    def _apply_config(self, c):
        self.revision = self.revision % 0xffffffff + 1
        reply = self._command('apply', dict(mode=MODES[c['mode']], minimum=c['minimum'], maximum=c['maximum'],
            millihz=round(c['hz'] * 1000), gate_ppm=c['gate_ppm'], high_percent=c['high_percent']))
        if reply['revision'] != self.revision or not reply['active'] or not reply['armed']:
            self.active = self.persistent = False
            self.resume_config = None
            self._command('off')
            raise ValueError('设备尚未就绪，输出保持关闭')

    def action(self, action, body):
        with self.lock:
            seq = body.get('seq')
            if type(seq) is not int or seq <= self.last_op:
                raise ValueError('已丢弃过时的页面操作，请刷新状态')
            self.last_op = seq
            if action == 'apply':
                if not self.connected:
                    raise ValueError('正在等待 Wi-Fi 恢复；可关闭线圈，恢复后再调节参数')
                c = validate(body.get('config'))
                persistent = body.get('persistent', False)
                if type(persistent) is not bool:
                    raise ValueError('使用方式无效')
                self.active = self.persistent = False
                self.resume_config = None
                self._apply_config(c)
                if persistent:
                    self.directory.mkdir(parents=True, exist_ok=True)
                    try:
                        write_json(self.directory / 'selected.json', dict(schema=1, config=c))
                    except OSError:
                        self._command('off')
                        raise ValueError('模式保存失败，输出已停止；请检查安装数据目录权限') from None
                self.active = True
                self.resume_config = c
                self.persistent = persistent
                self.pending_action = None
                self.ui_seen = time.monotonic()
            else:
                self.active = self.persistent = False
                self.resume_config = None
                self.pending_action = 'restore' if action == 'restore' else 'off'
                if self.connected:
                    try:
                        self._command(self.pending_action)
                        self.pending_action = None
                    except Exception as error:
                        self.connected = False
                        self.reconnecting = self.link_requested
                        self.error = str(error)
            return self.snapshot()

    def snapshot(self):
        with self.lock:
            return dict(connected=self.connected, active=self.active,
                        reconnecting=self.reconnecting, pending_action=self.pending_action,
                        persistent=self.persistent, service_pid=os.getpid(),
                        device=self.device, ack_age_ms=round((time.monotonic() - self.ack_at) * 1000)
                        if self.ack_at else None, error=self.error, last_op=self.last_op)

    def profiles(self):
        path = self.directory / 'profiles.json'
        return json.loads(path.read_text('utf-8')) if path.exists() else {}

    def selected(self):
        path = self.directory / 'selected.json'
        return validate(json.loads(path.read_text('utf-8'))['config']) if path.exists() else DEFAULT

    def save(self, name, config):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 32 or not name.isprintable():
            raise ValueError('模式名称须为 1–32 个可见字符')
        c = validate(config)
        with self.lock:
            profiles = self.profiles()
            profiles[name.strip()] = c
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / 'profiles.json'
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding='utf-8')
            temporary.replace(path)
        return profiles

    def disconnect(self):
        with self.lock:
            self.active = False
            self.persistent = False
            self.resume_config = None
            self.link_requested = False
            self.reconnecting = False
            self.pending_action = None
            if self.connected:
                try:
                    self._command('off')
                except Exception as error:
                    self.error = str(error)
                finally:
                    self.connected = False


def make_server(tuner, port=0):
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, code, value, content_type='application/json; charset=utf-8'):
            data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def allowed(self):
            host = '127.0.0.1:' + str(self.server.server_port)
            return self.headers.get('Host') == host and self.headers.get('Origin', 'http://' + host) == 'http://' + host

        def do_GET(self):
            files = {'/': ('index.html', 'text/html; charset=utf-8'),
                     '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                     '/style.css': ('style.css', 'text/css; charset=utf-8')}
            if not self.allowed():
                return self.send(403, {'error': '仅支持本机页面'})
            if self.path not in files:
                return self.send(404, {'error': '不存在'})
            name, kind = files[self.path]
            self.send(200, (Path(__file__).parent / 'fluid_modes_assets' / name).read_bytes(), kind)

        def do_POST(self):
            if not self.allowed() or not hmac.compare_digest(self.headers.get('X-Tuning-Token', ''), token):
                return self.send(403, {'error': '请通过启动脚本打开本机调参页'})
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 1 <= size <= 4096:
                    raise ValueError('请求大小无效')
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError('请求格式无效')
                action = self.path.removeprefix('/api/')
                if action == 'ports':
                    result = dict(ports=tuner.ports())
                elif action == 'connect':
                    tuner.connect(body.get('port'))
                    result = tuner.snapshot()
                elif action == 'state':
                    with tuner.lock:
                        if body.get('keepalive') is True:
                            tuner.ui_seen = time.monotonic()
                        result = tuner.snapshot()
                elif action in ('apply', 'off', 'restore'):
                    result = tuner.action(action, body)
                elif action == 'disconnect':
                    tuner.disconnect()
                    result = tuner.snapshot()
                elif action == 'profiles':
                    result = tuner.profiles()
                elif action == 'selected':
                    result = tuner.selected()
                elif action == 'save':
                    result = tuner.save(body.get('name'), body.get('config'))
                elif action == 'shutdown':
                    tuner.disconnect()
                    result = dict(stopped=True)
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                else:
                    return self.send(404, {'error': '不存在'})
                self.send(200, result)
            except Exception as error:
                self.send(400, {'error': str(error)})

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    return server, token


def endpoint(folder):
    path = Path(folder) / 'endpoint.json'
    if not path.exists():
        return None
    value = json.loads(path.read_text('utf-8'))
    url = urlsplit(value['url'])
    if url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port or url.path or url.username:
        raise ValueError('模式服务地址无效，请重新打开管理入口')
    return value


def request_endpoint(value, action):
    request = Request(value['url'] + '/api/' + action, data=b'{}',
                      headers={'Content-Type': 'application/json', 'X-Tuning-Token': value['token']})
    with urlopen(request, timeout=4) as response:
        result = json.load(response)
    if action == 'state' and result.get('service_pid') != value['pid']:
        raise ValueError('模式服务实例已变化，请重新打开管理入口')
    return result


def stop_service(root):
    folder = Path(root) / 'data/.agent-runtime/fluid-modes'
    value = endpoint(folder)
    if value is None:
        return
    from .personal_hermes import process_running
    if not process_running(value['pid']):
        return
    request_endpoint(value, 'state')
    request_endpoint(value, 'shutdown')
    deadline = time.monotonic() + 8
    while process_running(value['pid']):
        if time.monotonic() >= deadline:
            raise ValueError('模式服务停止尚未确认，请先关闭模式服务')
        time.sleep(0.1)


def open_page():
    descriptor = os.environ.get('FERROFLUID_RUNTIME_CONFIG')
    if not descriptor:
        raise ValueError('请从安装后的磁流体模式入口打开')
    root = Path(descriptor).parent
    python = root / 'runtime/python/pythonw.exe'
    subprocess.Popen([str(python), '-I', '-B', str(root / 'launch.py'), '--fluid-modes'],
                     cwd=root, stdin=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return dict(status='fluid_modes_opened')


def run(*, browse=True):
    if not os.environ.get('FERROFLUID_RUNTIME_CONFIG'):
        raise ValueError('请从安装后的磁流体模式入口打开')
    folder = runtime_root() / 'fluid-modes'
    previous = endpoint(folder)
    if previous:
        from .personal_hermes import process_running
        if process_running(previous['pid']):
            request_endpoint(previous, 'state')
            if browse:
                webbrowser.open(previous['url'] + '/#' + previous['token'])
            return
    tuner = Tuner(data_root() / 'fluid-modes')
    server, token = make_server(tuner)
    url = f'http://127.0.0.1:{server.server_port}/#{token}'
    folder.mkdir(parents=True, exist_ok=True)
    write_json(folder / 'endpoint.json', dict(url=url.split('/#')[0], token=token, pid=os.getpid()))
    if browse:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        tuner.closed.set()
        try:
            tuner.disconnect()
        finally:
            server.server_close()
            current = endpoint(folder)
            if current and current['pid'] == os.getpid():
                (folder / 'endpoint.json').unlink()


if __name__ == '__main__':
    run()
