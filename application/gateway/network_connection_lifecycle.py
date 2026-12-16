"""Bounded scheduled connection observations; never replays a failed attempt."""
from copy import deepcopy
import threading
import time

from .core import Rejected
from .network_connect import BoundNetworkConnect
from .network_discovery import Interface
from .network_interfaces import InterfaceSelection


class BoundConnectionLifecycle:
    max_cycles=3
    max_seconds=60
    interval_seconds=10

    def __init__(self,*,connector_factory=BoundNetworkConnect):
        self.factory=connector_factory
        self.connector=self.factory()
        self.project=None
        self.used=False
        self.stopped=threading.Event()
        self.lock=threading.RLock()
        self.thread=None
        self.candidate=None
        self.state='unconfigured'
        self.cycles=0
        self.observations=[]
        self.last_result=None
        self.error=None
        self.interface_selection=None

    @property
    def diagnostic(self):return self.connector.diagnostic

    def load(self,fields):
        result=self.connector.load(fields)
        self.project=self.connector.project
        result['status']='network_lifecycle_project_loaded_read_only'
        self.state='loaded'
        return result

    def start(self,fields):
        interface=Interface(fields['interface'],fields['interface_ip'],fields['interface_cidr'])
        interface.network()
        with self.lock:
            if self.project is None or self.used or self.stopped.is_set():
                raise Rejected('NET_LIFECYCLE_NOT_AVAILABLE')
            self.interface_selection=InterfaceSelection(interface,self.connector.interface_provider)
            self.connector.interface_selection=self.interface_selection
            self.used=True
            self.state='connecting'
            selected=dict(fields,project_root=str(self.project.root))
            self.thread=threading.Thread(target=self._run,args=(selected,),daemon=True)
            self.thread.start()
        return self.status()

    def check(self,fields):return self.start(fields)

    def _run(self,fields):
        deadline=time.monotonic()+self.max_seconds
        original=self.connector.checker.transcript
        stage='local_binding_check'
        try:
            for index in range(self.max_cycles):
                if self.stopped.is_set():break
                if index:
                    if self.stopped.wait(min(self.interval_seconds,max(0,deadline-time.monotonic()))):break
                    if time.monotonic()+20>deadline:break
                    stage='local_binding_check'
                    self.interface_selection.require_current()
                    connector=self.factory()
                    connector.interface_selection=self.interface_selection
                    connector.load(fields)
                    if connector.checker.transcript!=original:
                        raise Rejected('NET_CONNECT_BINDING_CHANGED')
                    with self.lock:
                        self.connector.cancel()
                        self.connector=connector
                with self.lock:
                    self.candidate=None
                    if self.stopped.is_set():break
                    self.cycles+=1
                    self.state='connecting'
                stage='connection_cycle'
                result=self.connector.connect(fields)
                with self.lock:
                    self.last_result=deepcopy(result)
                    diagnostic=result['connect_diagnostic']
                    self.observations.append(dict(cycle=self.cycles,status=result['status'],
                        bootstrap_requests=diagnostic['bootstrap_requests'],https_requests=diagnostic['https_requests'],
                        time_restore_sent=diagnostic['time_restore_sent'],
                        boot_id_hint=diagnostic['boot_id_hint'],nonce=result['proof']['nonce'],
                        expires_ms=result['proof']['expires_ms'],binding_preserved=result['binding_preserved']))
                    if self.stopped.is_set():break
                    self.candidate=self.connector.checker.candidate
                    self.state='candidate_verified'
        except Exception as error:
            with self.lock:
                self.error=str(error) if isinstance(error,Rejected) else 'NET_LIFECYCLE_UNKNOWN'
                self.state='failed'
                self.last_result=dict(status='network_connect_candidate_failed',error=self.error,
                    diagnostic=deepcopy(self.connector.diagnostic) if stage=='connection_cycle' else
                        dict(stage=stage,network_requests=0),production_accepted=False)
        finally:
            with self.lock:
                self.candidate=None
                self.connector.cancel()
                if self.stopped.is_set():self.state='stopped'
                elif self.state!='failed':self.state='complete'

    def current(self,candidate):
        with self.lock:
            if candidate is None or candidate is not self.candidate or self.stopped.is_set():return False
            if not self.interface_selection.current():
                self.candidate=None
                return False
            if self.connector.checker.current(candidate):return True
            self.candidate=None
            self.state='candidate_expired_or_invalidated'
            return False

    def status(self):
        with self.lock:
            current=self.current(self.candidate)
            return dict(status='network_lifecycle_'+self.state,running=self.thread is not None and self.thread.is_alive(),
                used=self.used,cycles=self.cycles,max_cycles=self.max_cycles,max_seconds=self.max_seconds,
                interval_seconds=self.interval_seconds,candidate_current=current,
                interface_selection=None if self.interface_selection is None else
                    dict(adapter_id=self.interface_selection.selected.adapter_id,index=self.interface_selection.selected.index,
                        os_verified=True,invalidated=self.interface_selection.invalidated),
                observations=deepcopy(self.observations),
                last_result=deepcopy(self.last_result),error=self.error,
                automatic_failure_retries=0,business_admitted=False,production_accepted=False)

    def cancel(self):
        with self.lock:
            self.stopped.set()
            self.candidate=None
            self.connector.cancel()
            if self.thread is None or not self.thread.is_alive():self.state='stopped'

    def wait(self,timeout=1):
        if self.thread is not None:self.thread.join(timeout)
        return self.thread is None or not self.thread.is_alive()
