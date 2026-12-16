"""Explicit stage-four GUI controller, preserving the original binding and broker."""
from pathlib import Path
import secrets
import threading
import time

from .core import Rejected
from .agent_adapter import AgentError
from .network_connect import BoundNetworkConnect
from .network_broker_delivery import BoundBrokerDelivery
from .network_broker_runtime import SelectedBrokerRuntime
from .network_broker_mqtt import BoundGatewayMQTT
from .network_interfaces import InterfaceSelection
from .runtime_paths import broker_sessions,owner_path


class BoundBrokerController:
    def __init__(self, *, connector=None, runtime_factory=SelectedBrokerRuntime, capture_factory=None, progress=None,
                 legacy_factory=None):
        self.connector = connector or BoundNetworkConnect()
        self.runtime_factory = runtime_factory
        self.capture_factory = capture_factory
        self.progress = progress or (lambda message:None)
        self.runtime = self.gateway = self.delivery = None
        self.used = False
        self.stopped = threading.Event()
        self.observer = None
        self.maintainer = None
        self.last_device = None
        self.failure = None
        self.wake = self.admission = self.wake_checker = None
        self.wake_used = False
        self.wake_gate = threading.RLock()
        self.request_gate = threading.RLock()
        self.capture = None
        self.owner_recovery_used=False;self.owner_recovery=None
        self.wake_operation_diagnostic={}
        self.endpoint_session=secrets.token_hex(16)
        self.address_adaptation={}
        self.legacy_factory=legacy_factory
        self.legacy_runtime=None
        self.startup_capture_reset=None

    @property
    def project(self):return self.connector.project

    def load(self, fields):
        result = self.connector.load(fields)
        result.update(status='broker_project_loaded_read_only', broker=self.project.broker.public_status())
        return result

    def binding_current(self):
        return not self.stopped.is_set() and self._binding_current()

    def _binding_current(self):
        if not self.connector.interface_selection.current():return False
        store, active = self.project.open_bound_readonly()
        try:return active == self.connector.checker.transcript and store.current(active)
        finally:store.close()

    def start(self, fields):
        if self.project is None or self.used:raise Rejected('NET_BROKER_SESSION_NOT_AVAILABLE')
        rows=[row for row in self.connector.interface_provider()
              if row.interface.identifier==fields['interface'] and
              (not fields.get('adapter_id') or row.adapter_id==fields['adapter_id'])]
        if len(rows)!=1:raise Rejected('NET_INTERFACE_NOT_CURRENT' if not rows else 'NET_INTERFACE_AMBIGUOUS')
        interface=rows[0].interface
        fields=dict(fields,interface_ip=interface.address,interface_cidr=interface.subnet)
        selection = InterfaceSelection(interface,self.connector.interface_provider)
        self.connector.interface_selection = selection
        self.used = True
        root = broker_sessions()/('ferrofluid-broker-session-'+secrets.token_hex(12))
        try:
            self.progress('正在启动本窗口独立 Broker。')
            self.runtime = self.runtime_factory(self.project.broker,root,selection)
            self.runtime.start()
            self.progress('正在发现设备、按需恢复授时并验证 HTTPS/current（本阶段上限 20 秒）。')
            result = self.connector.connect(fields)
            self.progress('正在建立网关 MQTT 连接。')
            self.gateway = BoundGatewayMQTT(self.runtime,self.binding_current,cancelled=self.stopped.is_set)
            self.gateway.start()
            self.delivery = BoundBrokerDelivery(self.connector.checker,result['connect_diagnostic']['boot_id_hint'])
            self.progress('正在读取设备 MQTT 状态（单次请求上限 10 秒），请等待。')
            self.last_device = self.delivery.request('status')
            if not self.last_device['configured']:
                self.progress('正在下发原绑定 Broker 配置（单次）。')
                self.last_device = self.delivery.request('install',broker_ip=self.runtime.bind_ip,broker_port=self.runtime.port)
            if fields.get('reset_previous_capture',False):
                with self.wake_gate,self.request_gate:
                    self._prepare_wake(capture=False)
                    stopped=self.wake.control('stop')
                    if stopped.get('capture_idle') is not True:
                        raise Rejected('NET_CAPTURE_DEVICE_NOT_IDLE')
                    self.startup_capture_reset=stopped
                    # Endpoint setup can outlast this short cleanup scope.
                    # Create the listening scope only after setup completes.
                    self.admission.invalidate()
                    self.admission=self.wake=self.wake_checker=None
            if 'endpoint_revision' in self.last_device:
                self.progress('正在通过原绑定同步当前 Broker 地址与连接代次。')
                self.last_device=self.delivery.request('endpoint',broker_ip=self.runtime.bind_ip,
                    broker_port=self.runtime.port,endpoint_session=self.endpoint_session,
                    expected_revision=self.last_device['endpoint_revision'])
                self.address_adaptation=dict(status='broker_endpoint_adapted',dial_ip=self.runtime.bind_ip,
                    port=self.runtime.port,endpoint_revision=self.last_device['endpoint_revision'],
                    original_bind_ip=self.project.broker.bind_ip,identity_preserved=True)
                if fields.get('restore_legacy_mqtt',False):
                    from .network_legacy_broker import LegacyBrokerRuntime
                    factory=self.legacy_factory or LegacyBrokerRuntime
                    self.legacy_runtime=factory(root.with_name(root.name+'-legacy'),selection)
                    self.legacy_runtime.start()
                    self.last_device=self.delivery.request('legacy_endpoint',broker_ip=self.runtime.bind_ip,
                        broker_port=1884,endpoint_session=self.endpoint_session,
                        expected_revision=self.last_device['endpoint_revision'])
            elif self.project.broker.bind_ip!=interface.address or fields.get('restore_legacy_mqtt',False):
                raise Rejected('NET_BROKER_ADDRESS_ADAPTATION_FIRMWARE_REQUIRED')
            if not self.last_device['connected'] and not self.last_device['connect_used']:
                self.progress('正在请求设备连接 MQTT（当前连接代次单次）。')
                self.last_device = self.delivery.request('connect')
            self.observer = threading.Thread(target=self._observe,daemon=True)
            self.observer.start()
            return self.status()
        except Exception as error:
            self.failure = str(error) if isinstance(error,Rejected) else 'NET_BROKER_SESSION_RESULT_UNKNOWN'
            self.stop()
            raise Rejected(self.failure) from None

    def _observe(self):
        self.maintainer=threading.Thread(target=self._maintain_admission,daemon=True)
        self.maintainer.start()
        try:
            while not self.stopped.is_set():
                self.gateway.pump()
        except Exception as error:
            if not self.stopped.is_set():
                self.failure = str(error) if isinstance(error,Rejected) else 'NET_BROKER_SESSION_RESULT_UNKNOWN'
        finally:
            self.stopped.set()
            self.maintainer.join()
            if self.capture:self.capture.close()
            self.gateway.stop()
            self.runtime.stop()
            if self.legacy_runtime:self.legacy_runtime.stop()

    def _maintain_admission(self):
        # HTTPS renewal can take seconds. Keep MQTT receipt independent of it;
        # capture/open still shares this gate and the original handoff budget.
        try:
            while not self.stopped.is_set():
                with self.request_gate:
                    if self.admission is not None and not self.admission.maintain():
                        raise Rejected('NET_WAKE_SCOPE_NOT_CURRENT')
                self.stopped.wait(.1)
        except Exception as error:
            if not self.stopped.is_set():
                self.failure=str(error) if isinstance(error,Rejected) else 'NET_BROKER_SESSION_RESULT_UNKNOWN'
                self.stopped.set()

    def device_status(self):
        if self.delivery is None or self.stopped.is_set():raise Rejected('NET_BROKER_SESSION_NOT_RUNNING')
        self.progress('正在读取设备 MQTT 连接结果（单次请求上限 10 秒）。')
        self.last_device = self.delivery.request('status')
        return self.status()

    def observe_wake(self):return self._arm_wake(capture=False)

    def capture_once(self):return self._arm_wake(capture=True)

    def renew_idle_scope(self,*,cancelled=lambda:False):
        """Replace only the idle admission; retain both brokers, MQTT and HA."""
        with self.wake_gate,self.request_gate:
            if self.stopped.is_set():raise Rejected('NET_BROKER_SESSION_NOT_RUNNING')
            if self.capture and self.capture.status()['running']:return False
            old=self.admission;boot=old.boot_id
            if self.wake.control('stop').get('capture_idle') is not True:
                raise Rejected('NET_CAPTURE_DEVICE_NOT_IDLE')
            if self.capture:self.capture.close()
            self.capture=None
            self.admission=None
            old.invalidate()
            self.wake_checker.cancel()
            self.wake_checker=self.wake=None
            self.wake_used=False
            # Existing firmware refuses a new admission while the old 10s
            # refresh lease is live. Do not tear down MQTT while waiting.
            while time.monotonic()<old.replacement_after:
                if cancelled() or self.stopped.wait(min(.1,max(0,old.replacement_after-time.monotonic()))):
                    return False
            if cancelled() or self.stopped.is_set():return False
            self._prepare_wake(capture=True)
            if self.admission.boot_id!=boot:raise Rejected('NET_WAKE_SCOPE_NOT_CURRENT')
            self.capture_once()
            return True

    def _prepare_wake(self,*,capture):
        from dataclasses import asdict
        from .network_bound_check import BoundNetworkCheck
        from .network_transport_admission import TransportAdmission
        from .network_wake import BoundWakeObservation
        if self.admission is not None:
            if not self.admission.maintain():raise Rejected('NET_WAKE_SCOPE_NOT_CURRENT')
            self.wake=BoundWakeObservation(self.wake_checker,self.admission,capture=capture)
            return
        self.progress('正在验证新鲜 HTTPS/current 并准备签名唤醒与采音，请等待准备完成提示。')
        self.wake_checker=BoundNetworkCheck(transport_factory=self.connector.checker.transport_factory,
            reuse_connections=True,clock_ms=self.connector.checker.clock_ms)
        self.wake_operation_diagnostic['stage']='load_bound_project'
        self.wake_checker.load(dict(project_root=str(self.project.root)))
        self.wake_checker.interface_current=self._binding_current
        self.wake_operation_diagnostic['stage']='https_current'
        self.wake_checker.check(asdict(self.connector.checker.transport.profile))
        self.wake_operation_diagnostic['stage']='transport_admission'
        self.admission=TransportAdmission(self.wake_checker)
        self.wake=BoundWakeObservation(self.wake_checker,self.admission,capture=capture)

    def _owner_path(self):
        t=self.wake_checker.transcript
        return owner_path(t.host_id,t.device_id)

    def owner_review_state(self,*,pending=False):
        device=self.last_device
        if pending:
            reason,notice='operation_pending','旧 owner 复核不可用：当前操作尚未结束。'
        elif self.stopped.is_set():
            reason,notice='broker_session_stopped','旧 owner 复核不可用：本窗口 Broker 已停止。'
        elif self.wake_used:
            reason,notice='wake_already_used','本轮已开始；结束后可再次点击录音，自动确认清理并开启新一轮。'
        elif self.owner_recovery_used:
            reason,notice='owner_review_already_used','旧 owner 复核不可用：本窗口的一次复核已使用，请保留结果。'
        elif device is None:
            reason,notice='device_status_required','旧 owner 复核不可用：先启动本窗口 Broker 并读取设备 MQTT 状态。'
        elif not device['connected']:
            if device['connect_used']:
                reason='device_mqtt_disconnected_connect_used'
                notice=('设备连接已断开。请停止本窗口 Broker，再打开连接页开始新连接；'
                    '新连接使用新的连接代次，无需重启音响。')
            else:
                reason,notice='device_mqtt_not_connected','旧 owner 复核不可用：设备 MQTT 尚未连接，请先读取设备 MQTT 状态。'
        else:
            reason,notice=None,'旧会话复核可用：认证确认设备空闲后可在同一次开机开始新一轮。'
        return dict(button_state='normal' if reason is None else 'disabled',blocker=reason,notice=notice,
            device_boot_id=device.get('boot_id') if device else None)

    def reconcile_capture_owner(self):
        from .network_capture import reconcile_previous_boot
        from .session_owner import SessionOwner
        if self.owner_review_state()['blocker'] is not None:
            raise Rejected('NET_CAPTURE_OWNER_REVIEW_NOT_AVAILABLE')
        self.owner_recovery_used=True
        try:
            with self.wake_gate,self.request_gate:
                self._prepare_wake(capture=False)
                owner=SessionOwner(self._owner_path())
                try:self.owner_recovery=reconcile_previous_boot(owner,self.wake)
                finally:owner.close()
        except Exception as error:
            self.owner_recovery=dict(status='capture_owner_review_failed',error=str(error) if isinstance(error,Rejected)
                else 'NET_CAPTURE_OWNER_REVIEW_UNKNOWN',production_accepted=False)
        return self.status()

    def _arm_wake(self, *, capture):
        if not self.last_device or not self.last_device['connected'] or self.stopped.is_set():
            raise Rejected('NET_WAKE_DEVICE_NOT_READY')
        if self.capture and self.capture.status()['running']:raise Rejected('NET_CAPTURE_STILL_RUNNING')
        repeating=self.wake_used
        self.wake_used = True
        self.wake_operation_diagnostic=dict(operation='arm_capture' if capture else 'arm',stage='prepare_scope')
        try:
            with self.wake_gate,self.request_gate:
                if repeating:
                    if self.capture:self.capture.close()
                    self.capture=None
                    if self.wake.control('stop').get('capture_idle') is not True:
                        raise Rejected('NET_CAPTURE_DEVICE_NOT_IDLE')
                self._prepare_wake(capture=capture)
                if capture:
                    self.wake_operation_diagnostic['stage']='owner_check'
                    from .network_capture import BoundCaptureCandidate
                    factory=self.capture_factory or BoundCaptureCandidate
                    self.capture=factory(self.wake_checker,self.wake,self.admission,self.request_gate,
                        owner_path=self._owner_path())
                    if self.capture.owner.unresolved(self.wake_checker.transcript.device_id):
                        if not repeating:raise Rejected('NET_CAPTURE_OWNER_REVIEW_REQUIRED')
                        from .network_capture import reconcile_previous_boot
                        self.owner_recovery=reconcile_previous_boot(self.capture.owner,self.wake)
                self.gateway.observer = self._receive_wake
                self.wake_operation_diagnostic['stage']='wake_control'
                self.wake.control('arm_capture' if capture else 'arm')
                self.wake_operation_diagnostic['stage']='complete'
        except Exception as error:
            self.failure = str(error) if isinstance(error,Rejected) else 'NET_WAKE_CONTROL_RESULT_UNKNOWN'
            self.wake_operation_diagnostic['error']=self.failure
            self.stop()
            raise Rejected(self.failure) from None
        return self.status()

    def _receive_wake(self, topic, payload):
        with self.wake_gate:
            if getattr(self,'manual_ir_active',False):return
            try:
                wake=self.wake.receive(topic,payload)
                if wake is not None and self.capture:self.capture.accept(wake)
            except Exception as error:
                self.wake.failure = 'NET_WAKE_EVENT_REJECTED'
                self.wake.failure_diagnostic = dict(operation='receive',error_type=type(error).__name__)
                if isinstance(error,AgentError):self.wake.failure_diagnostic['code']=error.code
                elif isinstance(error,Rejected):self.wake.failure_diagnostic['code']=str(error)
                raise

    def wake_result(self):
        return self.status()

    def status(self):
        return dict(status='broker_session_failed' if self.failure else 'broker_session_stopped' if self.stopped.is_set() else 'broker_session_candidate',
            error=self.failure, broker=self.runtime.status() if self.runtime else None,
            address_adaptation=dict(self.address_adaptation),
            legacy_broker=self.legacy_runtime.status() if self.legacy_runtime else None,
            gateway=self.gateway.status() if self.gateway else None, device=self.last_device,
            delivery_diagnostic=dict(self.delivery.diagnostic) if self.delivery else None,
            connect_diagnostic=dict(self.connector.diagnostic),
            wake_observation=self.wake.status() if self.wake else None,
            wake_observation_used=self.wake_used,
            wake_operation_diagnostic=dict(self.wake_operation_diagnostic),
            wake_prepare_diagnostic=dict(self.wake_checker.diagnostic) if self.wake_checker else None,
            admission_diagnostic=dict(self.admission.diagnostic) if self.admission else None,
            capture=self.capture.status() if self.capture else None,
            owner_recovery=self.owner_recovery,owner_recovery_used=self.owner_recovery_used,
            startup_capture_reset=self.startup_capture_reset,
            owner_review=self.owner_review_state(),
            binding_preserved=True, unknown_replayed=False, automatic_retries=0,
            business_admitted=False, production_accepted=False)

    def stop(self):
        self.stopped.set()
        if self.capture:self.capture.close()
        if self.capture and self.wake and self.wake.used and self.wake_checker and not self.wake_checker.cancelled.is_set():
            try:
                with self.wake_gate,self.request_gate:self.wake.control('stop')
            except Exception:
                if self.capture and not self.failure:self.failure='NET_CAPTURE_STOP_UNKNOWN'
        if self.wake_checker:self.wake_checker.cancel()
        if self.admission:self.admission.invalidate()
        self.connector.checker.cancel()
        if self.observer is not None and self.observer is not threading.current_thread():self.observer.join(3)
        if self.observer is None or not self.observer.is_alive():
            if self.gateway:self.gateway.stop()
            if self.runtime:self.runtime.stop()
            if self.legacy_runtime:self.legacy_runtime.stop()
        return self.status()
