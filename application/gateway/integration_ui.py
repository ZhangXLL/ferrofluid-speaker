"""Project integration settings using the repository's existing Tk approach."""
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import sys
import threading
from .agent_adapter import AgentError
from .core import Rejected

from .integration_config import (load_config, default_config, parse_config,
    to_document, save_config, export_config, migrate_document)
from .integration_health import health
from .integration_lifecycle import FixtureLifecycle, diagnostic_event

ROOT = Path(__file__).resolve().parents[1]


class PairingWizard:
    """Methods run on one UI worker; request_cancel only sets its stop flag."""
    def __init__(self, *, channel_factory=None):
        self.channel_factory = channel_factory
        self.setup = self.store = None
        self.project = None
        self.status = 'unconfigured'
        self.summary = {}
        self.last_probe = None
        self.probe_used = False
        self.recovery_used = False
        self.expired_window_review = None
        self.last_recovery = None
        self.cancelled = threading.Event()

    def prepare(self, fields):
        if self.project is not None or self.setup is not None:
            raise Rejected('NET_SETUP_UI_ALREADY_PREPARED')
        if Path(fields['project_root']).exists():
            return self.load(fields)
        _pairing_port(fields['port'])
        from .network_pairing_project import prepare_project
        self.project = prepare_project(fields['project_root'],device_id=fields['device_id'],
            bind_ip=fields['bind_ip'],tls_name=fields['tls_name'],port=fields['broker_port'])
        self.status = 'project_prepared'
        return dict(self.project.public_status(),status=self.status,port=fields['port'])

    def load(self, fields):
        if self.project is not None or self.setup is not None:
            raise Rejected('NET_SETUP_UI_ALREADY_PREPARED')
        _pairing_port(fields['port'])
        from .network_pairing_project import open_project
        self.project = open_project(fields['project_root'])
        local = self.project.local_status()
        self.status = ('paired_candidate_local_record' if local['bound'] else
            'cancelled_attempt_recoverable' if self.project.can_restart_cancelled() else
            'previous_attempt_requires_review' if local['last_attempt'] is not None or local['binding_epoch'] else
            'project_prepared')
        if self.status=='previous_attempt_requires_review':
            try:self.expired_window_review=self.project.review_expired_window()
            except Rejected:pass
        return dict(self.project.public_status(),status=self.status,host=local,port=fields['port'])

    def recover_expired_window(self,fields):
        if (self.project is None or self.status!='previous_attempt_requires_review' or
                self.expired_window_review is None or self.recovery_used):
            raise Rejected('NET_SETUP_RECOVERY_NOT_AVAILABLE')
        from .network_setup import NetworkSetup, _status
        from .network_setup_worker import worker_channel_factory
        if self.project.review_expired_window()!=self.expired_window_review:
            raise Rejected('NET_SETUP_RECOVERY_PROJECT_CHANGED')
        port=_pairing_port(fields['port'])
        probe=NetworkSetup((self.channel_factory or worker_channel_factory)(port)(),None,None)
        self.recovery_used=True
        try:
            status=probe.device_status()
            _status(status,self.project.device_id)
            if status['binding_state']!=0 or status['binding_epoch']!=0 or status['https_started']:
                raise Rejected('NET_SETUP_RECOVERY_REQUIRES_EMPTY_DEVICE')
            if self.project.review_expired_window()!=self.expired_window_review:
                raise Rejected('NET_SETUP_RECOVERY_PROJECT_CHANGED')
        finally:
            probe.close()
            self.last_recovery=probe.failure_summary()
        self.status='expired_window_recovered'
        return dict(status=self.status,device_status=status,host=self.project.local_status(),
            old_attempt_preserved=True,old_attempt_replayed=False,new_attempt_authorized=True,
            diagnostic=self.last_recovery,begin_sent=False,transaction_created=False,
            device_actions=0,production_accepted=False)

    def start(self, fields):
        if self.setup is not None:
            raise Rejected('NET_SETUP_UI_ALREADY_STARTED')
        if self.cancelled.is_set():
            raise Rejected('NET_SETUP_CANCELLED')
        self.last_probe=None
        if self.project is None:
            root, port = _pairing_inputs(fields)
            self.setup, self.store = _new_setup(root, port, self.channel_factory)
            device_id,broker_id,broker_key = (fields[n] for n in ('device_id','broker_id','broker_key'))
        else:
            from .network_setup import NetworkSetup
            from .network_setup_worker import worker_channel_factory
            port = _pairing_port(fields['port'])
            root = self.project.root
            self.store, authority = self.project.open_resources(
                retry_cancelled=self.status=='cancelled_attempt_recoverable',
                expired_window_review=self.expired_window_review if self.status=='expired_window_recovered' else None)
            try:
                channel = (self.channel_factory or worker_channel_factory)(port)()
                self.setup = NetworkSetup(channel,self.store,authority)
            except Exception:
                self.store.close(); self.store = None
                raise
            device_id = self.project.device_id
            broker_id, broker_key = self.project.broker.broker_id, self.project.broker.spki_sha256
        self.setup.cancelled = self.cancelled
        try:
            result = self.setup.begin(expected_device_id=device_id,
                broker_id=broker_id, broker_key=broker_key,require_unbound=self.project is not None)
            t = self.setup.transcript
            self.summary = dict(result, project_root=str(root), port=port,
                device_spki=t.device_key, tls_name=t.tls_name, broker_id=t.broker_id,
                broker_spki=t.broker_key, permission=t.permission)
            self.status = self.setup.status
            return self.summary
        except Exception:
            self.status = self.setup.status
            raise

    def confirm(self):
        if self.status != 'awaiting_confirmation':
            raise Rejected('NET_SETUP_CONFIRMATION_NOT_PENDING')
        try:
            result = self.setup.confirm_local()
            self.status = self.setup.status
            if self.project:
                result = dict(result,broker=self.project.broker.public_status(),
                    serial_worker_exit_confirmed=getattr(self.setup.channel,'exit_confirmed',None))
            return dict(result,project_root=str(self.project.root)) if self.project else result
        except Exception:
            self.status = self.setup.status
            raise

    def request_cancel(self):
        self.cancelled.set()

    def probe_identity(self, fields):
        if self.project is None or self.status not in ('project_prepared',
                'cancelled_attempt_recoverable','failed','unknown','previous_attempt_requires_review',
                'paired_candidate_local_record') or self.probe_used:
            raise Rejected('NET_SETUP_STATUS_PROBE_NOT_AVAILABLE')
        if self.status=='paired_candidate_local_record':
            store,_=self.project.open_bound_readonly()
            store.close()
        from .network_setup import NetworkSetup, _status
        from .network_setup_worker import worker_channel_factory
        port=_pairing_port(fields['port'])
        channel=(self.channel_factory or worker_channel_factory)(port)()
        probe=NetworkSetup(channel,None,None)
        self.probe_used=True
        previous=self.status
        review=previous in ('unknown','previous_attempt_requires_review','paired_candidate_local_record')
        if not review:self.status='identity_probe_failed'
        try:
            status=probe.device_status()
            _status(status,self.project.device_id)
        finally:
            probe.close()
            self.last_probe=probe.failure_summary()
        if not review:self.status='identity_probe_complete'
        return dict(status='device_identity_read_only',device_status=status,
            pairing_status=self.status,host=self.project.local_status(),retry_allowed=False,
            observation='local_usb_status_not_authenticated_https_current',
            diagnostic=self.last_probe,local_calls=probe.local_calls,begin_sent=False,
            transaction_created=False,device_actions=0,production_accepted=False)

    def cancel(self):
        if self.status == 'paired_candidate':
            return dict(status=self.status, production_accepted=False)
        if self.setup is None:
            self.status = 'cancelled'
            return dict(status=self.status, remote_stop='not_started', production_accepted=False)
        result = self.setup.cancel()
        self.status = self.setup.status
        return result

    def device_status(self):
        if self.setup is None:
            if self.project is not None:
                return dict(self.project.public_status(),status=self.status,
                    host=self.project.local_status(),observation='local_persisted_only_no_remote_probe')
            raise Rejected('NET_SETUP_UI_NOT_STARTED')
        return dict(status=self.status, host=self.store.public_status(),
            prepared_identity=self.summary, observation='local_persisted_only_no_remote_probe',
            production_accepted=False)

    def close(self):
        if self.setup is not None:
            self.setup.close()
        if self.store is not None:
            self.store.close()
            self.store = None


def _pairing_port(port):
    if not isinstance(port,str) or not re.fullmatch(r'COM[1-9][0-9]{0,3}', port):
        raise Rejected('NET_SETUP_SERIAL_EXPLICIT_COM_REQUIRED')
    return port


def _pairing_inputs(fields):
    _pairing_port(fields['port'])
    for name, length in (('device_id',12), ('broker_id',32), ('broker_key',64)):
        if not re.fullmatch('[0-9a-f]{'+str(length)+'}', fields[name]) or not fields[name].strip('0'):
            raise Rejected('NET_SETUP_UI_PUBLIC_IDENTITY_REQUIRED')
    root = Path(fields['project_root'])
    if (not root.is_absolute() or root.exists() or not root.parent.is_dir() or
            root.resolve().is_relative_to(ROOT) or
            any(p.name.lower() in ('.hermes','.openclaw') for p in (root,*root.parents))):
        raise Rejected('NET_SETUP_UI_NEW_INDEPENDENT_DIRECTORY_REQUIRED')
    return root, fields['port']


def _new_setup(root, port, channel_factory):
    from .network_enrollment import EnrollmentAuthority
    from .network_pairing_store import PairingStore
    from .network_setup import NetworkSetup
    from .network_setup_serial import serial_channel_factory
    make_channel = (channel_factory or serial_channel_factory)(port)
    root.mkdir()
    store = PairingStore(root/'pairing.sqlite','host')
    try:
        authority = EnrollmentAuthority(root/'identity',create=True)
        return NetworkSetup(make_channel(),store,authority), store
    except Exception:
        store.close()
        raise


def _pairing_tab(parent, window, *, channel_factory=None):
    import tkinter as tk
    from tkinter import ttk, filedialog
    wizard = PairingWizard(channel_factory=channel_factory)
    executor = ThreadPoolExecutor(max_workers=1)
    variables = {}
    pending = None
    pending_kind = None
    cancelling = False
    closing = False
    parent.columnconfigure(1,weight=1)
    ttk.Label(parent,text='首次可信配对 · 软件候选',font=('Microsoft YaHei',13,'bold')).grid(
        row=0,column=0,columnspan=3,sticky='w')
    ttk.Label(parent,text='开始或只读复核才访问你选定的USB串口。不会刷机/复位；请先关闭占用该端口的终端。\n'
        '先本机准备独立项目与Broker身份，再开始配对；Broker不会启动或替换原服务。',wraplength=790).grid(
        row=1,column=0,columnspan=3,sticky='w',pady=8)
    entries = []
    for row,(name,label) in enumerate((('port','明确指定串口（例 COM12）'),
            ('project_root','独立项目目录（新建或载入）'), ('device_id','预期设备ID（12位小写hex）'),
            ('bind_ip','候选Broker本机IPv4（需自行确认）'),
            ('tls_name','候选Broker验证名（例 ff-gateway.local）'),
            ('broker_port','独立候选端口（建议8883）')),2):
        ttk.Label(parent,text=label).grid(row=row,column=0,sticky='w',pady=5,padx=(0,8))
        variables[name]=tk.StringVar()
        entry=ttk.Entry(parent,textvariable=variables[name])
        entry.grid(row=row,column=1,columnspan=2,sticky='ew',pady=5)
        entries.append(entry)
    def choose_root():
        root=filedialog.askdirectory(parent=window,title='选择已准备项目本身，不选父目录',mustexist=True)
        if root:variables['project_root'].set(root)
    choose=ttk.Button(parent,text='选择已有项目…',command=choose_root)
    choose.grid(row=8,column=0,sticky='w',pady=5)
    def choose_new_root():
        base=filedialog.askdirectory(parent=window,title='选择新项目的父目录',mustexist=True)
        if base:variables['project_root'].set(str(Path(base)/'Ferrofluid-Pairing'))
    choose_new=ttk.Button(parent,text='选择新项目父目录…',command=choose_new_root)
    choose_new.grid(row=8,column=1,sticky='w',pady=5)
    variables['broker_port'].set('8883')
    notice=tk.StringVar(value='未配置；本机准备不访问设备。目录已存在时仅载入核对，保留原身份和配对记录。')
    ttk.Label(parent,textvariable=notice,wraplength=790).grid(row=9,column=0,columnspan=3,sticky='w',pady=8)
    output=tk.Text(parent,wrap='word',height=11)
    output.grid(row=10,column=0,columnspan=3,sticky='nsew')
    parent.rowconfigure(10,weight=1)
    controls=ttk.Frame(parent)
    controls.grid(row=11,column=0,columnspan=3,sticky='ew',pady=8)
    probe_notice=tk.StringVar()
    ttk.Label(parent,textvariable=probe_notice,wraplength=790).grid(
        row=12,column=0,columnspan=3,sticky='w')

    def render(result):
        result=dict(result,ui_state=dict(project_loaded=wizard.project is not None,
            status=wizard.status,probe_used=wizard.probe_used,pending=pending is not None,
            pending_kind=pending_kind,probe_button_state=str(probe.cget('state')),
            recovery_used=wizard.recovery_used,recovery_button_state=str(recover.cget('state')),
            probe_notice=probe_notice.get(),source_file=str(Path(__file__).resolve()),
            python_executable=sys.executable))
        output.delete('1.0','end')
        output.insert('1.0',json.dumps(result,ensure_ascii=False,indent=2))

    def states():
        busy=pending is not None
        unprepared=not busy and wizard.project is None and wizard.setup is None and wizard.status!='cancelled'
        prepare.configure(state='normal' if unprepared else 'disabled')
        load.configure(state='normal' if unprepared else 'disabled')
        begin.configure(state='normal' if not busy and wizard.status in
            ('project_prepared','cancelled_attempt_recoverable','expired_window_recovered') and wizard.setup is None else 'disabled')
        confirm.configure(state='normal' if not busy and wizard.status=='awaiting_confirmation' else 'disabled')
        cancel.configure(state='normal' if wizard.status not in ('cancelled','paired_candidate',
            'paired_candidate_local_record','unknown','previous_attempt_requires_review',
            'expired_window_recovered','identity_probe_complete','identity_probe_failed')
            and (busy or wizard.project or wizard.setup) else 'disabled')
        status.configure(state='normal' if not busy and (wizard.project or wizard.setup) else 'disabled')
        probe_reason=('只读复核不可用：正在处理当前操作。' if busy else
            '只读复核不可用：项目尚未成功载入；请核对目录后点击“载入已准备项目”。' if wizard.project is None else
            '只读复核不可用：本窗口的一次复核已使用；保留结果，不自动重试。' if wizard.probe_used else
            '只读复核不可用：当前配对状态不允许复核。' if wizard.status not in
            ('project_prepared','cancelled_attempt_recoverable','failed','unknown','previous_attempt_requires_review',
             'paired_candidate_local_record') else '')
        probe.configure(state='disabled' if probe_reason else 'normal')
        recover.configure(state='normal' if not busy and wizard.status=='previous_attempt_requires_review'
            and wizard.expired_window_review is not None and not wizard.recovery_used else 'disabled')
        probe_notice.set(probe_reason or '只读复核可用：仅在明确点击时发送一次status；载入项目不会访问设备。')
        for entry in (*entries,choose,choose_new):
            entry.configure(state='normal' if unprepared else 'disabled')
        if not busy and wizard.status in ('project_prepared','cancelled_attempt_recoverable'):
            entries[0].configure(state='normal')

    def submit(kind):
        nonlocal pending, pending_kind
        if pending is not None:return
        pending_kind=kind
        if kind in ('prepare','load','begin','probe','recover'):
            fields={name:value.get() for name,value in variables.items()}
            if kind in ('prepare','load'):
                fields['project_root']=fields['project_root'].strip('\r\n')
                variables['project_root'].set(fields['project_root'])
            if kind=='prepare':
                try:fields['broker_port']=int(fields['broker_port'])
                except ValueError:
                    pending_kind=None
                    notice.set('端口必须是整数；尚未创建项目或访问设备。')
                    return
            pending=executor.submit({'prepare':wizard.prepare,'load':wizard.load,
                'begin':wizard.start,'probe':wizard.probe_identity,'recover':wizard.recover_expired_window}[kind],fields)
        elif kind=='confirm':pending=executor.submit(wizard.confirm)
        elif kind=='cancel':pending=executor.submit(wizard.cancel)
        else:pending=executor.submit(wizard.device_status)
        notice.set('正在生成本机独立身份；不访问设备或服务。' if kind=='prepare' else
            '正在核对已准备项目；不访问设备或服务。' if kind=='load' else
            '只读取一次设备身份；不发begin、不创建事务。' if kind=='probe' else
            '正在只读核对旧窗口恢复条件；不发begin、不改原事务，完成后仍须另点开始。' if kind=='recover' else
            '正在读取设备并准备；尚未本地确认。' if kind=='begin' else
            '正在提交本地明确确认。' if kind=='confirm' else '正在取消，未知结果不会重发。' if kind=='cancel' else '读取本机持久状态，不探测设备。')
        states()
        window.after(30,poll)

    def poll():
        nonlocal pending, pending_kind, cancelling
        if closing:return
        if not pending.done():
            window.after(30,poll)
            return
        try:
            result=pending.result()
            if result['status']=='project_prepared':
                notice.set('本机项目已准备，Broker ID/SPKI自动取得；关闭串口监视器后单独点击开始。端口可用性尚未实测。')
            elif result['status']=='cancelled_attempt_recoverable':
                notice.set('上次在提交前取消且窗口已结束。关闭串口监视器后可点击开始：先只读核对设备仍未绑定，'
                    '再开始新一轮；沿用原身份、保留旧记录，仍需单独确认。')
            elif result['status'] in ('paired_candidate_local_record','previous_attempt_requires_review'):
                last=result['host']['last_attempt']
                previous=last['state'] if last else 'epoch='+str(result['host']['binding_epoch'])
                notice.set('已载入原项目；上次状态：'+previous+'。尚未探测设备，开始按钮保持禁用；'+
                    ('旧窗口过期且未prepare，可单独点下方恢复按钮实时复核；保留旧记录，不自动开始。'
                     if wizard.expired_window_review is not None else
                     '保留此目录，先核对设备只读状态，不重复配对。'))
            elif result['status']=='awaiting_confirmation':
                notice.set('请核对设备ID、SPKI、Broker身份和摘要，再单独点击“确认本地配对”。尚未commit。')
            elif result['status']=='device_identity_read_only':
                notice.set('只读身份检查完成；本次仅发一次status。原事务未改变，不代表已恢复，'
                    '开始和确认保持禁用，请保留完整结果。')
            elif result['status']=='expired_window_recovered':
                notice.set('已核对过期且未prepare的旧窗口及当前空设备；原记录保留、未发送begin。'
                    '如要新一轮，请另点“开始读取身份并准备”，仍需独立确认；不要重发旧事务。')
            elif result['status']=='paired_candidate':
                notice.set('双方绑定与证书候选已完成；生产网络和自动语音尚未验收，不能显示为生产就绪。')
            elif result['status']=='cancelled':
                notice.set('本地已取消；远端停止：'+result['remote_stop']+'。unknown时请等120秒窗口过期，不自动重发。')
        except Exception as exc:
            code=str(exc) if isinstance(exc,Rejected) else 'NET_SETUP_UI_OPERATION_FAILED'
            result=dict(status=wizard.status,error=code,production_accepted=False)
            if pending_kind=='recover' and wizard.last_recovery is not None:result['diagnostic']=wizard.last_recovery
            elif wizard.last_probe is not None:result['diagnostic']=wizard.last_probe
            elif wizard.setup is not None:result['diagnostic']=wizard.setup.failure_summary()
            if hasattr(exc,'directory_diagnostic'):
                result['directory_diagnostic']=exc.directory_diagnostic
            if wizard.status=='unknown':
                notice.set('结果未知：开始和确认保持禁用。'+
                    ('本窗口的一次只读复核已使用；' if wizard.probe_used else
                     '可点“只读复核身份（一次）”读取当前状态；')+
                    '不重发begin，不取消或删除原事务，请保留结果。')
            elif code=='NET_PAIRING_PROJECT_INVALID':
                notice.set('目录已存在，但不是完整可核验的已准备项目；未覆盖任何文件。保留原目录并核对路径。')
            elif code=='NET_PAIRING_PROJECT_EXPLICIT_C_DIRECTORY_REQUIRED':
                notice.set('原项目未载入，所以只读复核禁用。请选择C盘仓库及Agent配置目录之外、已存在的项目目录本身；'
                    '不要附引号或换行。具体未通过项见directory_diagnostic，可在本窗口更正后重新载入；未访问设备。')
            elif code=='NET_BROKER_NEW_C_PROJECT_REQUIRED':
                notice.set('需要C盘仓库外的独立项目目录，且父目录必须存在；未访问设备。')
            elif code=='NET_LOCAL_REQUEST_INVALID':
                notice.set('只读复核也被设备拒绝；请保留diagnostic，不继续配对或再次尝试。'
                    if wizard.probe_used else '设备拒绝本次请求；请查看diagnostic.operation。若为status且未发begin，'
                    '可单独点“只读复核身份（一次）”并保留结果；不要重复开始或清库。')
            else:notice.set('未完成：'+code)
        pending=None
        pending_kind=None
        if cancelling:
            cancelling=False
            submit('cancel')
        states()
        render(result)

    def request_cancel():
        nonlocal cancelling
        if pending is not None:
            cancelling=True
            wizard.request_cancel()
            notice.set('已请求停止当前操作；将串行清理，丢失回执保持unknown。')
            cancel.configure(state='disabled')
        else:submit('cancel')

    prepare=ttk.Button(controls,text='本机准备',command=lambda:submit('prepare'))
    prepare.pack(side='left')
    load=ttk.Button(controls,text='载入已准备项目',command=lambda:submit('load'))
    load.pack(side='left',padx=6)
    begin=ttk.Button(controls,text='开始读取身份并准备',command=lambda:submit('begin'),state='disabled')
    begin.pack(side='left')
    confirm=ttk.Button(controls,text='确认本地配对（提交）',command=lambda:submit('confirm'),state='disabled')
    confirm.pack(side='left',padx=6)
    cancel=ttk.Button(controls,text='取消',command=request_cancel,state='disabled')
    cancel.pack(side='left')
    status=ttk.Button(controls,text='查看本机绑定状态',command=lambda:submit('status'),state='disabled')
    status.pack(side='left',padx=6)
    probe=ttk.Button(controls,text='只读复核身份（一次）',command=lambda:submit('probe'),state='disabled')
    probe.pack(side='left')
    recover=ttk.Button(parent,text='复核过期未准备窗口并允许新一轮（一次）',
        command=lambda:submit('recover'),state='disabled')
    recover.grid(row=13,column=0,columnspan=3,sticky='w',pady=5)
    states()

    def close():
        nonlocal closing
        closing=True
        if pending is not None and pending_kind in ('begin','confirm','cancel'):
            wizard.request_cancel()
            if pending_kind!='cancel':executor.submit(wizard.cancel)
        elif wizard.status=='awaiting_confirmation':executor.submit(wizard.cancel)
        executor.submit(wizard.close)
        executor.shutdown(wait=False,cancel_futures=False)
    return close


def _bound_network_tab(parent,window,*,transport_factory=None,connect_mode=False,connector_factory=None,lifecycle_mode=False,monitor_factory=None,renewal_mode=False,admission_factory=None):
    import tkinter as tk
    from tkinter import ttk,filedialog
    from .network_bound_check import BoundNetworkCheck
    if lifecycle_mode:
        from .network_connection_lifecycle import BoundConnectionLifecycle
        checker=(connector_factory or BoundConnectionLifecycle)()
    elif connect_mode:
        from .network_connect import BoundNetworkConnect
        checker=(connector_factory or BoundNetworkConnect)()
    else:checker=BoundNetworkCheck(**({'transport_factory':transport_factory} if transport_factory else {}))
    executor=ThreadPoolExecutor(max_workers=1)
    pending=None
    closing=False
    continuous=tk.BooleanVar(value=False)
    admission=tk.BooleanVar(value=False)
    previous_observation=None
    variables={}
    parent.columnconfigure(1,weight=1)
    ttk.Label(parent,text='原绑定同密钥证书续签' if renewal_mode else '原绑定连接监视 · 有界候选' if lifecycle_mode else '原绑定自动发现与签名恢复' if connect_mode else '原绑定 HTTPS/current · 单次候选检查',font=('Microsoft YaHei',13,'bold')).grid(
        row=0,column=0,columnspan=2,sticky='w',pady=8)
    description=('只读载入后，明确点击才在所选网卡发现原设备；需要时用原身份签名授时，最后验证mTLS/current。'
        '无需设备IP或串口；20秒、无自动重试，结果未知即停。' if connect_mode else
        '载入只读本机记录。明确点击校验后才用原项目主机凭据访问指定IPv4:8443；不扫描、不配对、不启动Broker，成功也不开放生产或自动语音。')
    if lifecycle_mode:description=('默认最多3周期/60秒；可在载入前选择持续后台监视。每周期最多20秒，成功后间隔10秒重新发现认证，失败或未知立即停止。'
        '当前证明过期即失效，历史成功不表示持续在线；不录音、不调用Agent、不开放业务。停止或关窗会取消本轮。')
    if lifecycle_mode:description+=('新固件可明确选择独立通道续签：5秒刷新、10秒失效、每个通道最长240秒；不授予动作或媒体租约。')
    if renewal_mode:description=('载入仍只读。明确点击后在原CA下保留原主机/设备密钥、绑定epoch和历史事务，更新证书并验证mTLS/current。'
        '发现5秒、总20秒、最多3次签名bootstrap和1次HTTPS；证书写入后丢回执视为未知，不自动补发。')
    ttk.Label(parent,text=description,wraplength=760).grid(
        row=1,column=0,columnspan=2,sticky='w',pady=8)
    entries=[]
    form=[('project_root','原已绑定项目目录'),('interface','Windows网卡名（非Wi-Fi名称）'),
            ('interface_ip','网卡本机IPv4'),('interface_cidr','网卡网段CIDR')]
    if not connect_mode:form.append(('dial_ip','设备当前IPv4（不猜历史IP）'))
    for row,(name,label) in enumerate(form,2):
        ttk.Label(parent,text=label).grid(row=row,column=0,sticky='w',pady=5)
        variables[name]=tk.StringVar()
        entry=ttk.Entry(parent,textvariable=variables[name]);entry.grid(row=row,column=1,sticky='ew',pady=5)
        entries.append(entry)
    interface_choices=()
    if connect_mode:
        interface_controls=ttk.Frame(parent)
        interface_controls.grid(row=6,column=0,columnspan=2,sticky='ew',pady=5)
        interface_controls.columnconfigure(1,weight=1)
        def refresh_interfaces():
            nonlocal interface_choices
            for name in ('interface','interface_ip','interface_cidr'):variables[name].set('')
            picker.set('')
            try:
                connector=checker.connector if lifecycle_mode else checker
                connector.interface_selection=None
                interface_choices=connector.interface_provider()
                notice.set('请选择实际联网网卡；名称、IPv4和CIDR由本机系统读取，不填Wi-Fi名称。'
                    if interface_choices else '没有可用的本机私有IPv4网卡；请先检查系统网络连接。')
            except Rejected as error:
                interface_choices=()
                notice.set('读取本机网卡失败：'+str(error))
            picker.configure(values=[row.label() for row in interface_choices])
            states()
        def select_interface(event=None):
            index=picker.current()
            if index<0:return
            selected=interface_choices[index].interface
            for name,value in zip(('interface','interface_ip','interface_cidr'),
                    (selected.identifier,selected.address,selected.subnet)):variables[name].set(value)
            states()
        refresh_button=ttk.Button(interface_controls,text='读取本机网卡',command=refresh_interfaces)
        refresh_button.grid(row=0,column=0,padx=(0,8))
        picker=ttk.Combobox(interface_controls,state='readonly')
        picker.grid(row=0,column=1,sticky='ew')
        picker.bind('<<ComboboxSelected>>',select_interface)
    def choose():
        path=filedialog.askdirectory(parent=window,title='选择原已绑定项目本身',mustexist=True)
        if path:variables['project_root'].set(path)
    choose_button=ttk.Button(parent,text='选择原已绑定项目…',command=choose)
    choose_button.grid(row=7,column=0,sticky='w',pady=5)
    notice=tk.StringVar(value='先载入原项目；此步不解密凭据、不访问设备。')
    ttk.Label(parent,textvariable=notice,wraplength=760).grid(row=8,column=0,columnspan=2,sticky='w',pady=8)
    output=tk.Text(parent,height=12,wrap='word');output.grid(row=9,column=0,columnspan=2,sticky='nsew')
    parent.rowconfigure(9,weight=1)
    controls=ttk.Frame(parent);controls.grid(row=10,column=0,columnspan=2,sticky='w',pady=8)
    def states():
        busy=pending is not None
        load.configure(state='normal' if not busy and checker.project is None else 'disabled')
        selected=not connect_mode or bool(variables['interface'].get())
        check.configure(state='normal' if not busy and checker.project is not None and not checker.used and selected else 'disabled')
        choose_button.configure(state='normal' if not busy and checker.project is None else 'disabled')
        if lifecycle_mode:stop.configure(state='normal' if checker.used else 'disabled')
        if lifecycle_mode:
            monitor_choice.configure(state='normal' if not busy and checker.project is None else 'disabled')
            admission_choice.configure(state='normal' if not busy and checker.project is None else 'disabled')
        for i,entry in enumerate(entries):
            editable=not busy and not checker.used and (i or checker.project is None)
            entry.configure(state=('readonly' if connect_mode and i else 'normal') if editable else 'disabled')
        if connect_mode:
            refresh_button.configure(state='normal' if not busy and not checker.used else 'disabled')
            picker.configure(state='readonly' if not busy and not checker.used else 'disabled')
        running=lifecycle_mode and checker.thread is not None and checker.thread.is_alive()
        new_observation.configure(state='normal' if not busy and checker.used and not running else 'disabled')
    def new_monitor():
        if admission.get():
            from .network_transport_admission import BoundAdmissionMonitor
            return (admission_factory or BoundAdmissionMonitor)()
        from .network_connection_monitor import BoundConnectionMonitor
        return (monitor_factory or BoundConnectionMonitor)()
    def prepare_new_observation():
        nonlocal checker,previous_observation
        if pending is not None or not checker.used:return
        if lifecycle_mode and not checker.wait(0):return
        raw=output.get('1.0','end').strip()
        previous_observation=json.loads(raw) if raw else None
        if previous_observation is not None:previous_observation.pop('previous_observation',None)
        checker.cancel()
        if lifecycle_mode:
            if continuous.get() or admission.get():
                checker=new_monitor()
            else:checker=(connector_factory or BoundConnectionLifecycle)()
        elif connect_mode:checker=(connector_factory or BoundNetworkConnect)()
        else:checker=BoundNetworkCheck(**({'transport_factory':transport_factory} if transport_factory else {}))
        if connect_mode:
            for name in ('interface','interface_ip','interface_cidr'):variables[name].set('')
            picker.set('')
        notice.set('旧观察已终止并保留；重新只读载入原绑定、选择当前网卡后，明确点击才发起新观察。不会恢复旧会话或重发旧事务。')
        output.delete('1.0','end');output.insert('1.0',json.dumps(dict(status='network_new_observation_prepared',
            network_requests=0,session_resumes=0,previous_observation=previous_observation,
            production_accepted=False),ensure_ascii=False,indent=2))
        states()
    def submit(kind):
        nonlocal pending,checker
        if pending is not None:return
        if kind=='load' and lifecycle_mode and (continuous.get() or admission.get()) and checker.project is None:
            checker.cancel()
            checker=new_monitor()
            check.configure(text='开始通道续签监视' if admission.get() else '开始持续后台监视')
        fields={name:value.get() for name,value in variables.items()}
        variables['project_root'].set(fields['project_root'].strip(chr(13)+chr(10)))
        pending=executor.submit(checker.load if kind=='load' else checker.check,fields)
        notice.set('正在只读载入本机绑定。' if kind=='load' else
            '正在启动独立通道续签；失败即停，不恢复旧业务。' if lifecycle_mode and admission.get() else
            '正在启动持续后台监视；失败即停，不重放旧会话。' if lifecycle_mode and continuous.get() else
            '正在启动有界连接监视；最多3周期，失败立即停止。' if lifecycle_mode else
            '正在同密钥续签证书；更新后验证mTLS/current，未知不补发。' if renewal_mode else
            '正在发现→原身份签名恢复→mTLS/current；总20秒，无自动重试。' if connect_mode else
            '正在单次HTTPS/current校验；10秒/最多1请求/无重试。')
        states();window.after(30,poll)
    def poll():
        nonlocal pending
        if closing:return
        if not pending.done():window.after(30,poll);return
        try:
            result=pending.result()
            notice.set('原绑定已载入；核对身份，读取并选择当前本机网卡后点击连接。' if result['status'] in ('bound_project_loaded_read_only','network_connect_project_loaded_read_only','network_lifecycle_project_loaded_read_only','network_monitor_project_loaded_read_only','certificate_renewal_project_loaded_read_only')
                else '原CA同密钥证书续签完成；原绑定保持，生产业务仍关闭。' if renewal_mode else
                '单次HTTPS/current候选校验通过；这是本次观察，不能持久当作生产准入。')
        except Exception as exc:
            code=str(exc) if isinstance(exc,Rejected) else 'NET_BOUND_CHECK_FAILED'
            result=dict(status=('certificate_renewal_failed' if renewal_mode else 'network_connect_candidate_failed' if connect_mode else 'https_current_candidate_failed') if checker.used else 'bound_project_load_failed',
                error=code,diagnostic=dict(checker.diagnostic),production_accepted=False)
            notice.set('未联网：'+code+'；请重新读取并选择本机网卡。'
                if code.startswith('NET_INTERFACE_') and not checker.used else
                '未通过：'+code+'；保留结果，不重复校验或重新配对。')
        pending=None;states()
        result['ui_state']=dict(project_loaded=checker.project is not None,check_used=checker.used,
            pending=False,check_button_state=str(check.cget('state')),
            source_file=str(Path(__file__).resolve()),python_executable=sys.executable)
        if previous_observation is not None:result['previous_observation']=previous_observation
        output.delete('1.0','end');output.insert('1.0',json.dumps(result,ensure_ascii=False,indent=2))
        if lifecycle_mode and checker.used:window.after(30,lambda observed=checker:watch(observed))
    def watch(observed):
        if closing or observed is not checker:return
        result=checker.status()
        states()
        stop.configure(state='normal' if result['running'] else 'disabled')
        result['ui_state']=dict(project_loaded=checker.project is not None,check_used=checker.used,
            pending=result['running'],check_button_state=str(check.cget('state')),
            source_file=str(Path(__file__).resolve()),python_executable=sys.executable)
        if previous_observation is not None:result['previous_observation']=previous_observation
        notice.set('正在独立通道续签；停止/断线取消旧会话，通道不授予业务权限。' if result['running'] and admission.get() else
            '正在持续后台监视；短证明到期取消订阅会话，后续成功不会恢复旧会话。' if result['running'] and continuous.get() else
            '正在有界连接监视；证明过期立即失效，不等于永久在线。' if result['running'] else
            '连接监视已结束；最后结果仅为历史观察。失败/未知不自动补发。')
        output.delete('1.0','end');output.insert('1.0',json.dumps(result,ensure_ascii=False,indent=2))
        if result['running']:window.after(100,lambda:watch(observed))
    load=ttk.Button(controls,text='只读载入原绑定',command=lambda:submit('load'));load.pack(side='left')
    check=ttk.Button(controls,text='原绑定同密钥续签（一次）' if renewal_mode else '开始连接监视（最多3周期）' if lifecycle_mode else '发现并自动恢复连接（一次）' if connect_mode else '校验 HTTPS/current（一次）',command=lambda:submit('check'));check.pack(side='left',padx=8)
    new_observation=ttk.Button(controls,text='准备新的连接观察',command=prepare_new_observation);new_observation.pack(side='left',padx=8)
    if lifecycle_mode:
        stop=ttk.Button(controls,text='停止连接监视',command=lambda:checker.cancel());stop.pack(side='left')
        choices=ttk.Frame(parent);choices.grid(row=11,column=0,columnspan=2,sticky='w')
        monitor_choice=ttk.Checkbutton(choices,text='持续后台监视（载入前选择）',variable=continuous)
        monitor_choice.pack(side='left')
        admission_choice=ttk.Checkbutton(choices,text='独立通道续签（需0.16.16，载入前选择）',variable=admission)
        admission_choice.pack(side='left',padx=8)
    states()
    def close():
        nonlocal closing
        closing=True;checker.cancel();executor.shutdown(wait=False,cancel_futures=False)
    return close


def _bound_time_tab(parent,window,*,channel_factory=None):
    import tkinter as tk
    from tkinter import ttk,filedialog
    from .network_time_recovery import BoundTimeRecovery
    recovery=BoundTimeRecovery(**({'channel_factory':channel_factory} if channel_factory else {}))
    executor=ThreadPoolExecutor(max_workers=1)
    pending=None;closing=False
    parent.columnconfigure(1,weight=1)
    ttk.Label(parent,text='原绑定签名授时与 HTTPS 恢复 · 固件候选',font=('Microsoft YaHei',13,'bold')).grid(
        row=0,column=0,columnspan=2,sticky='w',pady=8)
    ttk.Label(parent,text='仅适用于支持签名授时的新固件。载入只读本机记录；明确点击恢复才使用原主机身份，'
        '修改设备内存中的可信时间并启动HTTPS。全程10秒、最多3请求、不重试；不重新配对。'
        '旧0.16.8不支持，请先按本次验收文档核对构建与刷写条件。',wraplength=760).grid(
        row=1,column=0,columnspan=2,sticky='w',pady=8)
    variables={};entries=[]
    for row,(name,label) in enumerate((('project_root','原已绑定项目目录'),('port','明确选择的USB串口')),2):
        ttk.Label(parent,text=label).grid(row=row,column=0,sticky='w',pady=6)
        variables[name]=tk.StringVar()
        entry=ttk.Entry(parent,textvariable=variables[name]);entry.grid(row=row,column=1,sticky='ew',pady=6)
        entries.append(entry)
    def choose():
        path=filedialog.askdirectory(parent=window,title='选择原已绑定项目本身',mustexist=True)
        if path:variables['project_root'].set(path)
    choose_button=ttk.Button(parent,text='选择原已绑定项目…',command=choose)
    choose_button.grid(row=4,column=0,sticky='w',pady=6)
    notice=tk.StringVar(value='先只读载入原绑定；不访问设备或解密凭据。')
    ttk.Label(parent,textvariable=notice,wraplength=760).grid(row=5,column=0,columnspan=2,sticky='w',pady=8)
    output=tk.Text(parent,height=15,wrap='word');output.grid(row=6,column=0,columnspan=2,sticky='nsew')
    parent.rowconfigure(6,weight=1)
    controls=ttk.Frame(parent);controls.grid(row=7,column=0,columnspan=2,sticky='w',pady=8)
    def states():
        busy=pending is not None
        load.configure(state='normal' if not busy and recovery.project is None else 'disabled')
        restore.configure(state='normal' if not busy and recovery.project is not None and not recovery.used else 'disabled')
        choose_button.configure(state='normal' if not busy and recovery.project is None else 'disabled')
        for i,entry in enumerate(entries):
            entry.configure(state='normal' if not busy and not recovery.used and (i or recovery.project is None) else 'disabled')
    def submit(kind):
        nonlocal pending
        if pending is not None:return
        fields={name:value.get() for name,value in variables.items()}
        variables['project_root'].set(fields['project_root'].strip(chr(13)+chr(10)))
        pending=executor.submit(recovery.load if kind=='load' else recovery.restore,fields)
        notice.set('正在只读载入原绑定。' if kind=='load' else '正在验证原设备身份并签名授时；10秒/最多3请求/无重试。')
        states();window.after(30,poll)
    def poll():
        nonlocal pending
        if closing:return
        if not pending.done():window.after(30,poll);return
        try:
            result=pending.result()
            notice.set('原绑定已载入；确认已刷支持此功能的候选后，单独点击恢复。' if not recovery.used else
                '候选可信时间及监听已恢复；未访问HTTPS/current，也未开放生产或自动语音。')
        except Exception as exc:
            code=str(exc) if isinstance(exc,Rejected) else 'NET_TIME_RECOVERY_UNKNOWN'
            result=dict(status='signed_time_recovery_failed' if recovery.used else 'time_recovery_load_failed',
                error=code,diagnostic=dict(recovery.diagnostic),production_accepted=False)
            if recovery.diagnostic.get('stage')=='device_challenge' and not recovery.diagnostic.get('time_restore_sent'):
                notice.set('未通过：'+code+'；挑战未完成，本次未发送授时。保留结果，先不要校验HTTPS；不重试或重配。')
            else:
                notice.set('未通过：'+code+'；保留结果，不重试、重配或清除原绑定。')
        pending=None;states()
        result['ui_state']=dict(project_loaded=recovery.project is not None,recovery_used=recovery.used,
            pending=False,recovery_button_state=str(restore.cget('state')),
            source_file=str(Path(__file__).resolve()),python_executable=sys.executable)
        output.delete('1.0','end');output.insert('1.0',json.dumps(result,ensure_ascii=False,indent=2))
    load=ttk.Button(controls,text='只读载入原绑定',command=lambda:submit('load'));load.pack(side='left')
    restore=ttk.Button(controls,text='原身份签名授时并恢复 HTTPS（一次）',command=lambda:submit('restore'))
    restore.pack(side='left',padx=8);states()
    def close():
        nonlocal closing
        closing=True;recovery.cancel();executor.shutdown(wait=False,cancel_futures=False)
    return close


class SettingsModel:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.config = load_config(self.path) if self.path else default_config()

    def update(self, fields):
        document = to_document(self.config)
        for name in ('agent','profile','location','timezone','memory','network_profile_ref','asr_credentials_ref'):
            document[name] = fields[name]
        document['permissions']['read_only_tools'] = fields['read_only_tools']
        for name in document['agent_budget']:
            document['agent_budget'][name] = int(fields[name])
        self.config = parse_config(document)
        return self.config

    def save(self, path):
        config = replace(self.config, revision=self.config.revision+1)
        save_config(path,config)
        self.config, self.path = config, Path(path)

    def export(self, path):
        with Path(path).open('x',encoding='utf-8') as stream:
            json.dump(export_config(self.config),stream,ensure_ascii=False,indent=2)
            stream.write('\n')

    def import_candidate(self, path):
        from .agents.hermes import strict_json
        document = strict_json(Path(path).read_text(encoding='utf-8-sig'))
        self.config = migrate_document(document)
        self.path = None

    def status(self):
        return health(self.config,package_root=ROOT)


def open_connection_window(*,auto_close_ms=None):
    import tkinter as tk
    from tkinter import ttk
    window=tk.Tk();window.title('磁流体音响 · 独立连接观察');window.geometry('920x760')
    frame=ttk.Frame(window,padding=16);frame.pack(fill='both',expand=True)
    close_tab=_bound_network_tab(frame,window,connect_mode=True,lifecycle_mode=True)
    def close():close_tab();window.destroy()
    window.protocol('WM_DELETE_WINDOW',close)
    if auto_close_ms is not None:window.after(auto_close_ms,close)
    window.mainloop();return 'closed'


def open_window(path=None, *, auto_close_ms=None, pairing_channel_factory=None):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    model = SettingsModel(path)
    worker = FixtureLifecycle()
    window = tk.Tk()
    window.title('磁流体音响 · Agent集成设置（离线候选）')
    window.geometry('920x760')
    frame = ttk.Frame(window,padding=16)
    frame.pack(fill='both',expand=True)
    ttk.Label(frame,text='Agent集成设置',font=('Microsoft YaHei',18,'bold')).pack(anchor='w')
    ttk.Label(frame,text='生产自动唤醒尚未接通。首次配对需明确选择并开始；不读取原Agent密钥、个人记忆或设备token。').pack(anchor='w',pady=6)
    notebook = ttk.Notebook(frame)
    notebook.pack(fill='both',expand=True)
    preferences = ttk.Frame(notebook,padding=12)
    budget = ttk.Frame(notebook,padding=12)
    diagnostics = ttk.Frame(notebook,padding=12)
    pairing = ttk.Frame(notebook,padding=12)
    bound_network = ttk.Frame(notebook,padding=12)
    bound_time = ttk.Frame(notebook,padding=12)
    bound_connect = ttk.Frame(notebook,padding=12)
    bound_lifecycle = ttk.Frame(notebook,padding=12)
    bound_certificate = ttk.Frame(notebook,padding=12)
    bound_broker = ttk.Frame(notebook,padding=12)
    notebook.add(preferences,text='项目配置')
    notebook.add(budget,text='权限与预算')
    notebook.add(diagnostics,text='健康与离线启停')
    notebook.add(pairing,text='首次可信配对')
    notebook.add(bound_network,text='已绑定网络校验')
    notebook.add(bound_time,text='原绑定授时恢复')
    notebook.add(bound_connect,text='免串口连接候选')
    notebook.add(bound_lifecycle,text='连接监视候选')
    notebook.add(bound_certificate,text='原绑定证书续签')
    notebook.add(bound_broker,text='设备 Broker 接线')
    from .network_broker_ui import broker_tab
    close_bound_broker = broker_tab(bound_broker,window)
    close_pairing = _pairing_tab(pairing,window,channel_factory=pairing_channel_factory)
    close_bound_network = _bound_network_tab(bound_network,window)
    close_bound_time = _bound_time_tab(bound_time,window)
    close_bound_connect = _bound_network_tab(bound_connect,window,connect_mode=True)
    close_bound_lifecycle = _bound_network_tab(bound_lifecycle,window,connect_mode=True,lifecycle_mode=True)
    from .network_certificate_renewal import BoundCertificateRenewal
    close_bound_certificate = _bound_network_tab(bound_certificate,window,connect_mode=True,
        connector_factory=BoundCertificateRenewal,renewal_mode=True)
    def independent_connection():
        import os
        import subprocess
        subprocess.Popen([sys.executable,'-B','-m','gateway.integration_cli','--connection-window'],
            cwd=ROOT,env=dict(os.environ,PYTHONPATH=os.pathsep.join(sys.path)),
            creationflags=subprocess.CREATE_NO_WINDOW)
    ttk.Button(frame,text='打开独立连接窗口（主设置关闭后继续）',command=independent_connection).pack(anchor='w',pady=4)
    variables = {}
    for tab in (preferences,budget):
        tab.columnconfigure(1,weight=1)
    config = to_document(model.config)
    for row,(name,label,choices) in enumerate((
        ('agent','主Agent',('hermes','openclaw')),
        ('profile','独立项目profile',None), ('location','家庭地点',None),
        ('timezone','时区',None), ('memory','记忆范围',('public_only','disabled')),
        ('network_profile_ref','网络绑定引用（仅标签）',None),
        ('asr_credentials_ref','ASR凭据引用',('','local_settings')))):
        ttk.Label(preferences,text=label).grid(row=row,column=0,sticky='w',pady=7,padx=(0,12))
        value = tk.StringVar(value=config[name])
        variables[name] = value
        entry = ttk.Combobox(preferences,textvariable=value,values=choices,state='readonly') if choices else ttk.Entry(preferences,textvariable=value)
        entry.grid(row=row,column=1,sticky='ew',pady=7)
    ttk.Label(preferences,text='OpenClaw保留为替代选择，目前没有项目监督适配器。\n选择profile不创建、克隆或修改任何个人Agent实例。',wraplength=770).grid(row=7,column=0,columnspan=2,sticky='w',pady=12)
    variables['read_only_tools'] = tk.BooleanVar(value=config['permissions']['read_only_tools'])
    ttk.Checkbutton(budget,text='允许已注册的只读工具（候选偏好）',variable=variables['read_only_tools']).grid(row=0,column=0,columnspan=2,sticky='w')
    ttk.Label(budget,text='设备动作固定关闭；记忆写入仍需原可信明确意图，不由此处自动授权。').grid(row=1,column=0,columnspan=2,sticky='w',pady=8)
    labels = dict(model_requests='模型物理请求上限',tool_calls='工具调用上限',
        wall_seconds='Agent秒数',output_bytes='完整回答字节',output_tokens='输出token',events='事件上限')
    for row,(name,value) in enumerate(config['agent_budget'].items(),2):
        ttk.Label(budget,text=labels[name]).grid(row=row,column=0,sticky='w',pady=6)
        variables[name]=tk.StringVar(value=str(value))
        ttk.Entry(budget,textvariable=variables[name]).grid(row=row,column=1,sticky='ew',pady=6)
    ttk.Label(budget,text='会话最多5输入/150秒，ASR+Agent每输入50秒；播放最多16段/240秒。\n预算只是候选设置，不会在保存时运行Agent或播放。',wraplength=770).grid(row=8,column=0,columnspan=2,sticky='w',pady=10)
    output = tk.Text(diagnostics,wrap='word',height=22)
    output.pack(fill='both',expand=True)
    notice = tk.StringVar(value='尚未修改任何现有Agent配置。保存仅写你明确选择的公开候选JSON。')
    ttk.Label(frame,textvariable=notice,wraplength=870).pack(anchor='w',pady=8)

    def display(value):
        output.delete('1.0','end')
        output.insert('1.0',json.dumps(value,ensure_ascii=False,indent=2))

    def read_form():
        model.update({name:value.get() for name,value in variables.items()})

    def refresh_form():
        document = to_document(model.config)
        for name,value in variables.items():
            value.set(document['permissions']['read_only_tools'] if name=='read_only_tools'
                else document['agent_budget'][name] if name in document['agent_budget'] else document[name])

    def action(kind):
        try:
            if kind=='import':
                source=filedialog.askopenfilename(parent=window,filetypes=[('公开集成配置','*.json')])
                if source:
                    model.import_candidate(source)
                    refresh_form()
                    notice.set('候选已导入表单，尚未保存；没有导入凭据或实例状态。')
                return
            read_form()
            if kind=='status':
                display(model.status())
                return
            destination=filedialog.asksaveasfilename(parent=window,defaultextension='.json',initialfile='integration.public.json',filetypes=[('公开候选','*.json')])
            if destination:
                model.export(destination) if kind=='export' else model.save(destination)
                notice.set('脱敏候选已导出；绑定引用未导出。' if kind=='export' else '公开候选已保存；没有启动服务或应用到真实Agent。')
        except (ValueError,OSError):
            messagebox.showerror('未完成','候选配置或文件操作失败；请检查字段与目标文件权限。',parent=window)
        except AgentError as exc:
            messagebox.showerror('未保存',exc.code,parent=window)

    def lifecycle(start):
        try:
            result=worker.start() if start else worker.stop()
            display(diagnostic_event('fixture_start' if start else 'fixture_stop',result))
            notice.set('这只是本窗口创建的标准输入/输出子进程演示，真实Agent未启动。')
        except ValueError:
            notice.set('离线演示进程未就绪，已停止；未接触现有服务。')

    controls = ttk.Frame(diagnostics)
    controls.pack(fill='x',pady=8)
    ttk.Button(controls,text='刷新生产阻塞状态',command=lambda:action('status')).pack(side='left')
    ttk.Button(controls,text='启动离线进程演示',command=lambda:lifecycle(True)).pack(side='left',padx=8)
    ttk.Button(controls,text='停止本窗口演示',command=lambda:lifecycle(False)).pack(side='left')
    buttons = ttk.Frame(frame)
    buttons.pack(fill='x')
    ttk.Button(buttons,text='导入/迁移公开候选',command=lambda:action('import')).pack(side='left')
    ttk.Button(buttons,text='脱敏导出',command=lambda:action('export')).pack(side='left',padx=8)
    ttk.Button(buttons,text='另存公开候选',command=lambda:action('save')).pack(side='right')

    def close():
        close_bound_broker()
        close_bound_certificate()
        close_bound_lifecycle()
        close_bound_connect()
        close_bound_time()
        close_bound_network()
        close_pairing()
        worker.stop()
        window.destroy()

    ttk.Button(buttons,text='关闭',command=close).pack(side='right',padx=8)
    window.protocol('WM_DELETE_WINDOW',close)
    display(model.status())
    if auto_close_ms is not None:
        window.after(auto_close_ms,close)
    window.mainloop()
    return 0
