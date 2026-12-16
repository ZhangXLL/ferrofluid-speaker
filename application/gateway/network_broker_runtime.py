"""Owned loopback Mosquitto runtime; no existing service or device access."""
import base64
import ctypes
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from .core import Rejected, strict_json
from .local_settings import _dpapi
from .network_broker import MAGIC, ROOT, _acl, _configuration

from .runtime_paths import broker_file
BROKER_TOOL = broker_file('broker_executable','mosquitto.exe')


class OwnedBrokerRuntime:
    mode = 'owned_loopback_candidate'

    def __init__(self, candidate, runtime_root, *, executable=BROKER_TOOL):
        self.candidate = candidate
        self.root = Path(runtime_root)
        self.executable = Path(executable)
        self.process = None
        self.reader = None
        self.used = False
        self.state = 'prepared'
        self.exit_code = None
        self.port = None
        self.secret = None
        self.cleanup_complete = False
        self.revoked = False
        self.created = False
        self.bind_ip = '127.0.0.1'
        self.selected_port = None
        self.interface_current = lambda: True
        self.gate = threading.RLock()
        if (not self.root.is_absolute() or self.root.drive.lower() != 'c:' or self.root.exists()
                or not self.root.parent.is_dir() or self.root.resolve().is_relative_to(ROOT)
                or self.root.resolve().is_relative_to(candidate.root.resolve())
                or any(p.name.lower() in ('.hermes', '.openclaw') for p in (self.root, *self.root.parents))
                or any(c in str(self.root) for c in '\r\n#')
                or not self.executable.is_file() or self.executable.name.lower() != 'mosquitto.exe'):
            raise Rejected('NET_BROKER_RUNTIME_NEW_C_ROOT_REQUIRED')

    def start(self):
        if self.used:
            raise Rejected('NET_BROKER_RUNTIME_ALREADY_USED')
        self.used = True
        try:
            secret = _secret(self.candidate)
            self.root.mkdir()
            self.created = True
            _restrict_directory(self.root)
            for name in ('server-cert.pem', 'ca.pem', 'passwords.hash', 'acl.conf'):
                shutil.copyfile(self.candidate.root/name, self.root/name)
            (self.root/'runtime').mkdir()
            (self.root/'runtime/server-key.pem').write_bytes(secret['server_key'].encode('ascii'))
            # Reserve an OS-selected port; verify the listener's owning PID
            # before any client can dial it, including a port handoff conflict.
            if not self.interface_current():raise Rejected('NET_INTERFACE_CHANGED')
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
                if os.name == 'nt':reserved.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
                reserved.bind((self.bind_ip, self.selected_port or 0))
                self.port = reserved.getsockname()[1]
            # Mosquitto on Windows may decode absolute UTF-8 file paths using
            # the system code page. All material is local to this private cwd.
            configuration = _configuration(Path('.'), self.bind_ip, self.port)
            # One listener needs no per-listener auth scope. The installed 2.1.2
            # rejects the old allow_anonymous/per_listener_settings combination.
            configuration = configuration.replace('per_listener_settings true\n', '')
            configuration += 'max_connections 8\nmax_packet_size 4096\n'
            (self.root/'mosquitto.conf').write_text(configuration, encoding='utf-8')
            self.state = 'starting'
            self.process = subprocess.Popen([str(self.executable), '-c', 'mosquitto.conf'],
                cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            self.reader = threading.Thread(target=self._read_startup, daemon=True)
            self.reader.start()
            deadline = time.monotonic()+5
            while self.process.poll() is None and time.monotonic()<deadline:
                if _owns_listener(self.process.pid, self.port, self.bind_ip):break
                time.sleep(.05)
            else:
                raise Rejected('NET_BROKER_RUNTIME_START_FAILED')
            self.secret = secret
            self.state = 'running'
            return self.status()
        except Exception:
            self.state = 'failed'
            self.stop()
            raise Rejected('NET_BROKER_RUNTIME_START_FAILED') from None

    def _read_startup(self):
        # Drain without retaining or exposing broker logs, usernames or payloads.
        for _ in iter(self.process.stdout.readline, b''):
            pass

    def status(self):
        running = self.process is not None and self.process.poll() is None
        return dict(status='owned_broker_'+self.state, mode=self.mode, running=running,
            broker_id=self.candidate.broker_id, device_id=self.candidate.device_id,
            host_id=self.candidate.host_id, binding_epoch=self.candidate.binding_epoch,
            bind_ip=self.bind_ip, port=self.port, process_exit_code=self.exit_code,
            cleanup_complete=self.cleanup_complete, revoked=self.revoked,
            revocation_scope='owned_process_connections_only', original_epoch_revoked=False,
            original_candidate_modified=False, existing_services_contacted=0,
            device_accounts_delivered=False, device_actions=0, automatic_restarts=0,
            business_admitted=False, production_accepted=False)

    def stop(self):
        with self.gate:
            return self._stop()

    def _stop(self):
        process = self.process
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:process.wait(3)
                except subprocess.TimeoutExpired:
                    process.kill();process.wait(3)
            self.exit_code = process.returncode
            if self.reader is not None:self.reader.join(1)
            process.stdout.close()
        self.secret = None
        if self.created and self.root.exists():
            if self.root.resolve() != self.root.absolute() or bool(self.root.lstat().st_file_attributes & 0x400):
                raise Rejected('NET_BROKER_RUNTIME_CLEANUP_PATH_CHANGED')
            shutil.rmtree(self.root)
        self.cleanup_complete = True
        if self.state != 'failed':self.state = 'stopped'
        return self.status()

    def revoke(self):
        # Terminating this owned process closes every old authenticated socket.
        # Nothing reloads another broker or mutates the original pairing epoch.
        self.revoked = True
        return self.stop()


def _secret(candidate):
    try:
        raw = (candidate.root/'broker-secrets.dpapi').read_bytes()
        if len(raw) > 32768 or not raw.startswith(MAGIC):raise ValueError()
        value = strict_json(_dpapi(raw[len(MAGIC):], decrypt=True), 16384)
        if (set(value) != {'schema','broker_id','device_id','host_id','binding_epoch','server_key','accounts'}
                or type(value['schema']) is not int or value['schema'] != 1
                or type(value['binding_epoch']) is not int
                or (value['broker_id'],value['device_id'],value['host_id'],value['binding_epoch']) !=
                (candidate.broker_id,candidate.device_id,candidate.host_id,candidate.binding_epoch)
                or set(value['accounts']) != {'device','gateway'}):raise ValueError()
        for role, identity in (('device',candidate.device_id),('gateway',candidate.host_id)):
            account = value['accounts'][role]
            if (set(account) != {'username','password'}
                    or account['username'] != role+'-'+identity+'-e'+str(candidate.binding_epoch)
                    or not isinstance(account['password'],str) or not 32 <= len(account['password']) <= 128
                    or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_'
                        for c in account['password'])):raise ValueError()
        if (candidate.root/'acl.conf').read_text(encoding='utf-8') != _acl(candidate.device_id,value['accounts']):
            raise ValueError()
        hashed = (candidate.root/'passwords.hash').read_bytes()
        if len(hashed)>8192 or hashed.count(b':$7$')!=2:raise ValueError()
        key = serialization.load_pem_private_key(value['server_key'].encode('ascii'), password=None)
        certificate = x509.load_pem_x509_certificate((candidate.root/'server-cert.pem').read_bytes())
        ca = x509.load_pem_x509_certificate((candidate.root/'ca.pem').read_bytes())
        certificate.verify_directly_issued_by(ca)
        spki = lambda k:k.public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
        if (spki(key.public_key()) != spki(certificate.public_key())
                or hashlib.sha256(spki(certificate.public_key())).hexdigest() != candidate.spki_sha256):raise ValueError()
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if (san.get_values_for_type(x509.DNSName) != [candidate.tls_name]
                or san.get_values_for_type(x509.UniformResourceIdentifier) != ['urn:ferrofluid:broker:'+candidate.broker_id]
                or ExtendedKeyUsageOID.SERVER_AUTH not in certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
                or not certificate.not_valid_before_utc <= datetime.now(timezone.utc) < certificate.not_valid_after_utc):
            raise ValueError()
        return value
    except Exception:raise Rejected('NET_BROKER_RUNTIME_MATERIAL_REJECTED') from None


def _restrict_directory(root):
    if os.name != 'nt':raise Rejected('NET_BROKER_RUNTIME_WINDOWS_REQUIRED')
    path = str(root).replace("'", "''")
    command = ("$ErrorActionPreference='Stop';$p='"+path+"';"
        "$sid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User;"
        "$acl=New-Object System.Security.AccessControl.DirectorySecurity;"
        "$acl.SetAccessRuleProtection($true,$false);"
        "$rule=New-Object System.Security.AccessControl.FileSystemAccessRule($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow');"
        "$acl.AddAccessRule($rule);[System.IO.Directory]::SetAccessControl($p,$acl);"
        "if(-not [System.IO.Directory]::GetAccessControl($p).AreAccessRulesProtected){exit 1}")
    done = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-EncodedCommand',
        base64.b64encode(command.encode('utf-16le')).decode('ascii')],capture_output=True,timeout=10,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if done.returncode:raise Rejected('NET_BROKER_RUNTIME_PRIVATE_DIRECTORY_REQUIRED')


class SelectedBrokerRuntime(OwnedBrokerRuntime):
    mode = 'selected_interface_owned_broker_candidate'

    def __init__(self,candidate,runtime_root,selection,**options):
        super().__init__(candidate,runtime_root,**options)
        selection.require_current()
        self.bind_ip = selection.selected.interface.address
        self.selected_port = candidate.port
        self.interface_current = selection.current

    def status(self):
        with self.gate:
            if self.process is not None and self.process.poll() is None and not self.interface_current():
                self.state = 'failed'
                self.stop()
            return super().status()


def _owns_listener(pid, port, bind_ip='127.0.0.1'):
    size = ctypes.c_ulong(0)
    api = ctypes.WinDLL('iphlpapi',use_last_error=True).GetExtendedTcpTable
    api.argtypes = [ctypes.c_void_p,ctypes.POINTER(ctypes.c_ulong),ctypes.c_bool,
        ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong]
    api.restype = ctypes.c_ulong
    if api(None,ctypes.byref(size),False,2,3,0) != 122:
        raise Rejected('NET_BROKER_LISTENER_OWNER_UNAVAILABLE')
    buffer = ctypes.create_string_buffer(size.value)
    if api(buffer,ctypes.byref(size),False,2,3,0):
        raise Rejected('NET_BROKER_LISTENER_OWNER_UNAVAILABLE')
    count = ctypes.c_ulong.from_buffer(buffer).value
    rows = (ctypes.c_ulong*6*count).from_buffer(buffer,4)
    address=int.from_bytes(socket.inet_aton(bind_ip),'little')
    return any(row[0]==2 and row[1]==address and socket.ntohs(row[2]&0xffff)==port
        and row[5]==pid for row in rows)
