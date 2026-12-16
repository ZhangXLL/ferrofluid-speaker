"""Explicit background observations; short proofs never become session leases."""
from collections import deque
from copy import deepcopy
import threading
import time

from .core import Rejected
from .network_connect import BoundNetworkConnect
from .network_discovery import Interface
from .network_interfaces import InterfaceSelection


class EndpointScope:
    """One immutable candidate and lifetime cancellation subscriptions."""
    def __init__(self, checker):
        self.checker = checker
        self.candidate = checker.candidate
        self.invalidated = threading.Event()
        self.lock = threading.Lock()
        self.listeners = set()

    def snapshot(self):
        return self.candidate.snapshot if self.current(self.candidate.snapshot) else None

    def current(self, snapshot):
        if snapshot != self.candidate.snapshot or self.invalidated.is_set():
            return False
        if self.checker.current(self.candidate):
            return not self.invalidated.is_set()
        self.invalidate()
        return False

    def watch(self, snapshot, callback):
        current = self.current(snapshot)
        with self.lock:
            notify = not current or self.invalidated.is_set()
            if not notify:
                self.listeners.add(callback)
        if notify:
            callback()
        def unsubscribe():
            with self.lock:
                self.listeners.discard(callback)
        return unsubscribe

    def invalidate(self):
        with self.lock:
            self.invalidated.set()
            listeners = tuple(self.listeners)
            self.listeners.clear()
        # Service.cancel may acquire its own gate; never call it under ours.
        for callback in listeners:
            callback()


class BoundConnectionMonitor:
    interval_seconds = 10
    poll_seconds = .1
    history_limit = 8

    def __init__(self, *, connector_factory=BoundNetworkConnect):
        self.factory = connector_factory
        self.connector = self.factory()
        self.project = None
        self.used = False
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.thread = None
        self.active_scope = None
        self.interface_selection = None
        self.state = 'unconfigured'
        self.cycles = 0
        self.observations = deque(maxlen=self.history_limit)
        self.last_result = None
        self.error = None

    @property
    def diagnostic(self):
        return self.connector.diagnostic

    def load(self, fields):
        result = self.connector.load(fields)
        self.project = self.connector.project
        result['status'] = 'network_monitor_project_loaded_read_only'
        self.state = 'loaded'
        return result

    def start(self, fields):
        interface = Interface(fields['interface'], fields['interface_ip'], fields['interface_cidr'])
        interface.network()
        with self.lock:
            if self.project is None or self.used or self.stopped.is_set():
                raise Rejected('NET_MONITOR_NOT_AVAILABLE')
            self.interface_selection = InterfaceSelection(interface, self.connector.interface_provider)
            self.connector.interface_selection = self.interface_selection
            self.used = True
            self.state = 'connecting'
            selected = dict(fields, project_root=str(self.project.root))
            self.thread = threading.Thread(target=self._run, args=(selected,), daemon=True)
            self.thread.start()
        return self.status()

    def check(self, fields):
        return self.start(fields)

    def _run(self, fields):
        original = self.connector.checker.transcript
        stage = 'connection_cycle'
        try:
            while not self.stopped.is_set():
                with self.lock:
                    self.cycles += 1
                    self.state = 'connecting'
                stage = 'connection_cycle'
                result = self.connector.connect(fields)
                scope = self._make_scope()
                diagnostic = result['connect_diagnostic']
                with self.lock:
                    self.active_scope = scope
                    self.last_result = deepcopy(result)
                    self.observations.append(dict(cycle=self.cycles, status=result['status'],
                        bootstrap_requests=diagnostic['bootstrap_requests'],
                        https_requests=diagnostic['https_requests'], time_restore_sent=diagnostic['time_restore_sent'],
                        boot_id_hint=diagnostic['boot_id_hint'], nonce=result['proof']['nonce'],
                        expires_ms=result['proof']['expires_ms'], binding_preserved=result['binding_preserved']))
                    self.state = 'candidate_verified'
                next_cycle = time.monotonic() + self.interval_seconds
                while not self.stopped.is_set() and time.monotonic() < next_cycle:
                    if hasattr(scope,'maintain') and scope.maintain() is False:break
                    if scope.snapshot() is None:
                        with self.lock:
                            self.state = 'waiting_next_observation'
                    if self.stopped.wait(min(self.poll_seconds, max(0, next_cycle-time.monotonic()))):
                        break
                scope.invalidate()
                self.connector.cancel()
                if self.stopped.is_set():
                    break
                stage = 'local_binding_check'
                self.interface_selection.require_current()
                connector = self.factory()
                connector.interface_selection = self.interface_selection
                connector.load(fields)
                if connector.checker.transcript != original:
                    raise Rejected('NET_CONNECT_BINDING_CHANGED')
                with self.lock:
                    self.connector = connector
                    self.active_scope = None
        except Exception as error:
            with self.lock:
                self.error = str(error) if isinstance(error, Rejected) else 'NET_MONITOR_UNKNOWN'
                self.state = 'failed'
                self.last_result = dict(status='network_connect_candidate_failed', error=self.error,
                    diagnostic=deepcopy(self.diagnostic) if stage == 'connection_cycle' else
                        dict(stage=stage, network_requests=0), production_accepted=False)
        finally:
            self.connector.cancel()
            with self.lock:
                scope = self.active_scope
                self.active_scope = None
                if self.stopped.is_set():
                    self.state = 'stopped'
            if scope is not None:
                scope.invalidate()

    def scope(self):
        with self.lock:
            scope = self.active_scope
        return scope if scope is not None and scope.snapshot() is not None else None

    def _make_scope(self):return EndpointScope(self.connector.checker)

    def status(self):
        scope = self.scope()
        with self.lock:
            running=self.thread is not None and self.thread.is_alive()
            if (self.active_scope is not scope or self.state!='candidate_verified' or not running
                    or self.stopped.is_set() or (scope is not None and scope.invalidated.is_set())):
                scope=None
            return dict(status='network_monitor_'+self.state,
                running=running, used=self.used,
                cycles=self.cycles, continuous=True, interval_seconds=self.interval_seconds,
                cycle_deadline_seconds=20, candidate_current=scope is not None,
                proof_poll_seconds=self.poll_seconds, history_limit=self.history_limit,
                observations=deepcopy(list(self.observations)), last_result=deepcopy(self.last_result),
                error=self.error, automatic_failure_retries=0, session_resumes=0,
                business_admitted=False, production_accepted=False,**self._scope_status(scope))

    def _scope_status(self,scope):return {}

    def cancel(self):
        self.stopped.set()
        with self.lock:
            connector, scope = self.connector, self.active_scope
        connector.cancel()
        if scope is not None:
            scope.invalidate()

    def wait(self, timeout=1):
        if self.thread is not None:
            self.thread.join(timeout)
        return self.thread is None or not self.thread.is_alive()
