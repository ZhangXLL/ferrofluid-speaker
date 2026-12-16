"""Fourth-stage explicit broker delivery panel, using the existing Tk worker."""
from concurrent.futures import ThreadPoolExecutor
import json

from .core import Rejected
from .network_broker_controller import BoundBrokerController


def broker_tab(parent, window):
    import tkinter as tk
    from tkinter import ttk, filedialog
    controller = BoundBrokerController()
    executor = ThreadPoolExecutor(max_workers=1)
    pending = None
    closing = False
    interfaces = ()
    parent.columnconfigure(1,weight=1)
    ttk.Label(parent,text='连接与录音检查（不会生成回答）',font=('Microsoft YaHei',13,'bold')).grid(row=0,column=0,columnspan=2,sticky='w',pady=8)
    ttk.Label(parent,text='本页仅检查原设备连接和录音，不进行语音识别、Hermes 回答或语音播报。录音通过后无需重复本页检查；完整问答请使用完整语音启动入口。载入只读，启动的服务随本窗口停止。',wraplength=760).grid(row=1,column=0,columnspan=2,sticky='w',pady=8)
    root = tk.StringVar()
    ttk.Label(parent,text='原已绑定项目目录').grid(row=2,column=0,sticky='w')
    entry = ttk.Entry(parent,textvariable=root)
    entry.grid(row=2,column=1,sticky='ew')
    def choose():
        selected = filedialog.askdirectory(parent=window,title='选择原已绑定项目本身',mustexist=True)
        if selected:root.set(selected)
    choose_button = ttk.Button(parent,text='选择原项目…',command=choose)
    choose_button.grid(row=3,column=0,sticky='w',pady=6)
    def refresh():
        nonlocal interfaces
        try:
            interfaces = controller.connector.interface_provider()
            picker.configure(values=[row.label() for row in interfaces]);picker.set('')
            notice.set('选择 Windows 实际网卡；启动时自动读取当前IPv4并同步设备连接地址。')
        except Rejected as error:notice.set(str(error))
        states()
    refresh_button = ttk.Button(parent,text='读取本机网卡',command=refresh)
    refresh_button.grid(row=4,column=0,sticky='w')
    picker = ttk.Combobox(parent,state='readonly')
    picker.grid(row=4,column=1,sticky='ew')
    picker.bind('<<ComboboxSelected>>',lambda event:states())
    restore_legacy=tk.BooleanVar(value=True)
    legacy_option=ttk.Checkbutton(parent,text='同时恢复原1884 MQTT（沿用原账号；关窗停止本窗口启动的进程）',variable=restore_legacy)
    legacy_option.grid(row=11,column=0,columnspan=2,sticky='w')
    notice = tk.StringVar(value='先只读载入；启动时同步当前地址。不会修改已有服务；关窗停止本窗口启动的 Broker。')
    ttk.Label(parent,textvariable=notice,wraplength=760).grid(row=5,column=0,columnspan=2,sticky='w',pady=8)
    output = tk.Text(parent,height=16,wrap='word')
    output.grid(row=6,column=0,columnspan=2,sticky='nsew');parent.rowconfigure(6,weight=1)
    controls = ttk.Frame(parent);controls.grid(row=7,column=0,columnspan=2,sticky='w',pady=8)
    def states():
        busy = pending is not None
        load.configure(state='normal' if not busy and controller.project is None else 'disabled')
        start.configure(state='normal' if not busy and controller.project is not None and not controller.used and picker.current()>=0 else 'disabled')
        observe.configure(state='normal' if not busy and controller.delivery is not None and not controller.stopped.is_set() else 'disabled')
        wake.configure(state='normal' if not busy and controller.last_device is not None and
            controller.last_device['connected'] and not controller.stopped.is_set() and
            not (controller.capture and controller.capture.status()['running']) else 'disabled')
        wake_read.configure(state='normal' if not busy and controller.wake is not None else 'disabled')
        capture.configure(state=str(wake.cget('state')))
        capture_read.configure(state='normal' if not busy and controller.capture is not None else 'disabled')
        review=controller.owner_review_state(pending=busy)
        owner_review.configure(state=review['button_state'])
        owner_notice.set(review['notice'])
        stop.configure(state='normal' if not busy and controller.used and not controller.stopped.is_set() else 'disabled')
        entry.configure(state='normal' if not busy and controller.project is None else 'disabled')
        choose_button.configure(state='normal' if not busy and controller.project is None else 'disabled')
        refresh_button.configure(state='normal' if not busy and not controller.used else 'disabled')
        picker.configure(state='readonly' if not busy and not controller.used else 'disabled')
        legacy_option.configure(state='normal' if not busy and not controller.used else 'disabled')
    def fields():
        value = dict(project_root=root.get(),restore_legacy_mqtt=restore_legacy.get())
        if picker.current()>=0:
            selected = interfaces[picker.current()].interface
            value.update(interface=selected.identifier,interface_ip=selected.address,interface_cidr=selected.subnet)
            value['adapter_id']=interfaces[picker.current()].adapter_id
        return value
    def submit(operation):
        nonlocal pending
        if pending is not None:return
        values = fields()
        method = getattr(controller,operation)
        pending = executor.submit(method,values) if operation in ('load','start') else executor.submit(method)
        notice.set('操作中；设备写入丢回执保持未知，不自动补发。')
        states();window.after(100,poll)
    def poll():
        nonlocal pending
        if closing:return
        if not pending.done():window.after(100,poll);return
        try:result = pending.result()
        except Exception as error:
            result = controller.status()
            result.update(status='broker_session_failed',error=str(error) if isinstance(error,Rejected) else 'NET_BROKER_UI_FAILED')
        pending = None
        review=controller.owner_review_state()
        result['ui_state'] = dict(project_loaded=controller.project is not None,used=controller.used,pending=False,
            owner_review_button_state=review['button_state'],owner_review_blocker=review['blocker'],
            owner_review_notice=review['notice'],device_boot_id=review['device_boot_id'])
        output.delete('1.0','end');output.insert('end',json.dumps(result,ensure_ascii=False,indent=2))
        recording=result.get('capture') or {}
        if recording.get('status')=='bound_capture_candidate_verified':
            notice.set('本轮录音检查已通过，可再次开启一轮。本页不会识别或回答；完整问答请使用完整语音启动入口。')
        elif recording.get('error'):
            notice.set('本轮录音检查未通过，结果已保留。清理完成后可再次点击录音，开启新一轮。')
        elif recording.get('running'):
            notice.set('正在进行录音检查；本页不会识别或回答。稍后点“读取录音检查结果（本地）”查看。')
        elif result.get('status')=='broker_session_stopped':
            notice.set('本窗口连接已停止，结果已保留。')
        else:
            notice.set('结果已保留。本页仅做连接与录音检查，不会生成回答；已通过的录音无需重复。')
        states()
    load = ttk.Button(controls,text='只读载入原绑定',command=lambda:submit('load'));load.pack(side='left')
    start = ttk.Button(controls,text='启动独立 Broker 并接线（一次）',command=lambda:submit('start'));start.pack(side='left',padx=6)
    observe = ttk.Button(controls,text='读取设备 MQTT 状态',command=lambda:submit('device_status'));observe.pack(side='left')
    wake_controls = ttk.Frame(parent);wake_controls.grid(row=8,column=0,columnspan=2,sticky='w',pady=4)
    wake = ttk.Button(wake_controls,text='观察一次签名唤醒（不采音）',command=lambda:submit('observe_wake'));wake.pack(side='left')
    wake_read = ttk.Button(wake_controls,text='读取唤醒观察结果（本地）',command=lambda:submit('wake_result'));wake_read.pack(side='left',padx=6)
    capture_controls = ttk.Frame(parent);capture_controls.grid(row=9,column=0,columnspan=2,sticky='w',pady=4)
    capture = ttk.Button(capture_controls,text='仅检查一次录音（不识别、不回答）',command=lambda:submit('capture_once'));capture.pack(side='left')
    capture_read = ttk.Button(capture_controls,text='读取录音检查结果（本地）',command=lambda:submit('wake_result'));capture_read.pack(side='left',padx=6)
    owner_review = ttk.Button(capture_controls,text='复核旧 boot 采音 owner（一次）',command=lambda:submit('reconcile_capture_owner'));owner_review.pack(side='left',padx=6)
    owner_notice=tk.StringVar()
    ttk.Label(parent,textvariable=owner_notice,wraplength=760).grid(row=10,column=0,columnspan=2,sticky='w',pady=4)
    stop = ttk.Button(controls,text='停止本窗口 Broker',command=lambda:submit('stop'));stop.pack(side='left',padx=6)
    states()
    def close():
        nonlocal closing
        closing = True
        executor.submit(controller.stop)
        executor.shutdown(wait=False,cancel_futures=False)
    return close
