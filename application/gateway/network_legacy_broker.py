"""Window-owned legacy listener; reuse its password file, never replace a service."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

from .core import Rejected
from .network_broker_runtime import BROKER_TOOL,ROOT,_owns_listener,_restrict_directory

from .runtime_paths import broker_file
PASSWORD_FILE=broker_file('legacy_password_file','ferrofluid-passwords')


class LegacyBrokerRuntime:
    def __init__(self,root,selection,*,executable=BROKER_TOOL,password_file=PASSWORD_FILE,port=1884):
        self.root=Path(root);self.selection=selection;self.executable=Path(executable)
        self.password_file=Path(password_file);self.port=port
        self.bind_ip=selection.selected.interface.address
        self.process=self.reader=None;self.created=self.used=False;self.cleanup_complete=False
        if (not self.root.is_absolute() or self.root.drive.lower()!='c:' or self.root.exists()
                or not self.root.parent.is_dir() or self.root.resolve().is_relative_to(ROOT)
                or self.executable.name.lower()!='mosquitto.exe' or not self.executable.is_file()
                or not self.password_file.is_absolute() or not self.password_file.is_file()
                or any(c in str(self.password_file)+str(self.root) for c in '\r\n#')):
            raise Rejected('NET_LEGACY_BROKER_CONFIGURATION_REQUIRED')

    def start(self):
        if self.used:raise Rejected('NET_LEGACY_BROKER_ALREADY_USED')
        self.used=True;self.selection.require_current()
        try:
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as reserved:
                if os.name=='nt':reserved.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
                reserved.bind((self.bind_ip,self.port))
            self.root.mkdir();self.created=True;_restrict_directory(self.root)
            password_file=self.password_file
            from .ha_integration import load,local_password_file
            try:integration=load()
            except (ValueError,OSError):integration=None
            if integration:
                try:
                    password_file=local_password_file(self.password_file,self.root/'ha-passwords',integration,
                        broker_file('password_tool','mosquitto_passwd.exe'))
                except (ValueError,OSError):password_file=self.password_file
            shutil.copyfile(password_file,self.root/'passwords.hash')
            (self.root/'mosquitto.conf').write_text(
                f'listener {self.port} {self.bind_ip}\nallow_anonymous false\n'
                'password_file passwords.hash\npersistence false\n'
                'log_dest stdout\nmax_connections 16\n',encoding='utf-8')
            self.process=subprocess.Popen([str(self.executable),'-c','mosquitto.conf'],
                cwd=self.root,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.reader=threading.Thread(target=self._drain,daemon=True);self.reader.start()
            deadline=time.monotonic()+5
            while time.monotonic()<deadline and self.process.poll() is None:
                if _owns_listener(self.process.pid,self.port,self.bind_ip):return self.status()
                time.sleep(.05)
            raise Rejected('NET_LEGACY_BROKER_START_FAILED')
        except Exception:
            self.stop();raise Rejected('NET_LEGACY_BROKER_START_FAILED_OR_PORT_IN_USE') from None

    def _drain(self):
        for _ in iter(self.process.stdout.readline,b''):pass

    def status(self):
        return dict(status='legacy_broker_runtime',running=self.process is not None and self.process.poll() is None,
            bind_ip=self.bind_ip,port=self.port,cleanup_complete=self.cleanup_complete,
            credentials_changed=False,existing_services_modified=False,production_accepted=False)

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:self.process.wait(3)
                except subprocess.TimeoutExpired:self.process.kill();self.process.wait(3)
            if self.reader:self.reader.join(1)
            self.process.stdout.close()
        if self.created and self.root.exists():
            if self.root.resolve()!=self.root.absolute() or bool(self.root.lstat().st_file_attributes & 0x400):
                raise Rejected('NET_LEGACY_BROKER_CLEANUP_PATH_CHANGED')
            shutil.rmtree(self.root)
        self.cleanup_complete=True
        return self.status()
