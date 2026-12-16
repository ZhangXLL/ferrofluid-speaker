"""Only a child fixture owned by this object can be started or stopped."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading


COUNTERS = dict(real_agent_calls=0, paid_calls=0, real_asr_calls=0,
    real_tts_calls=0, real_weather_calls=0, background_requests=0,
    device_actions=0, existing_services_contacted=0, production_accepted=False)


class FixtureLifecycle:
    def __init__(self):
        self.process = None
        self.home = None

    def start(self):
        if self.process is not None:
            if self.process.poll() is None:
                return dict(status='fixture_already_running', live_enabled=False, **COUNTERS)
            self.stop()
        self.home = tempfile.TemporaryDirectory(prefix='ff-i6-owned-')
        env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR') if key in os.environ}
        env.update(HOME=self.home.name, USERPROFILE=self.home.name,
            APPDATA=self.home.name, LOCALAPPDATA=self.home.name, PYTHONIOENCODING='utf-8')
        worker = Path(__file__).with_name('integration_fixture_worker.py').resolve()
        try:
            # A Windows venv launcher can exit before its delegated Python child.
            # Own the interpreter itself so stop/kill also releases its cwd.
            python=getattr(sys,'_base_executable',sys.executable)
            self.process = subprocess.Popen([python, '-I', '-S', str(worker)],
                cwd=self.home.name, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding='utf-8')
            ready = queue.Queue(maxsize=1)
            threading.Thread(target=lambda: ready.put(self.process.stdout.readline(1024)), daemon=True).start()
            value = json.loads(ready.get(timeout=3))
            if value != dict(mode='owned_lifecycle_fixture',status='fixture_ready'):
                raise ValueError('fixture_start_invalid')
            result = self.status()
            if result['status'] != 'fixture_ready':
                raise ValueError('fixture_not_ready')
            return result
        except (OSError, ValueError, queue.Empty):
            self.stop()
            raise ValueError('fixture_start_failed') from None

    def status(self):
        if self.process is None or self.process.poll() is not None:
            return dict(status='fixture_stopped', live_enabled=False, **COUNTERS)
        return dict(status='fixture_ready', live_enabled=False, **COUNTERS)

    def stop(self):
        if self.process is None:
            return dict(status='fixture_stopped', exit_confirmed=True, live_enabled=False, **COUNTERS)
        process, self.process = self.process, None
        try:
            if process.poll() is None:
                try:
                    process.stdin.write('stop\n')
                    process.stdin.flush()
                except OSError:
                    pass
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            return dict(status='fixture_stopped', exit_confirmed=process.poll() is not None,
                exit_code=process.returncode, live_enabled=False, **COUNTERS)
        finally:
            process.stdin.close()
            process.stdout.close()
            self.home.cleanup()
            self.home = None


def diagnostic_event(event, result):
    return dict(event=event, **{key: result[key] for key in
        ('status', 'live_enabled', 'exit_confirmed', 'exit_code', *COUNTERS) if key in result})
