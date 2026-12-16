"""Explicit desktop IR enrollment through the existing bound device worker."""
import json
import math
from pathlib import Path
import secrets
import time

from .core import Rejected,canonical,strict_json
from .dialog import name_value
from .network_identity import _load
from .personal_hermes import write_json


class ManualIRDevice:
    def __init__(self,controller,session,name,*,wall=None):
        self.controller,self.session,self.name=controller,session,name
        self.requests=0;self.wall=wall
        self.target_id=0;self.target_revision=0;self.transaction=0

    def request(self,op):
        c=self.controller;checker=c.wake_checker;t=checker.transcript
        with c.request_gate:
            if c.stopped.is_set() or not c.admission.maintain(reserve_seconds=4):raise Rejected('MANUAL_IR_CONNECTION_LOST')
            store,active=checker.project.open_bound_readonly()
            try:
                if active!=t or not checker.interface_current():raise Rejected('MANUAL_IR_BINDING_CHANGED')
                transport=checker.transport_factory(checker.transport.profile,
                    _load(checker.project.root/'identity/host-identity.dpapi'),
                    (checker.project.root/'identity/ca.pem').read_bytes(),verify_name=t.tls_name,
                    device_id=t.device_id,pinned_device_key=t.device_key,host_id=t.host_id,pinned_host_key=t.host_key,
                    deadline=time.monotonic()+3,max_requests=1,max_response_bytes=8192)
                transport.cancelled=c.stopped
                rid=secrets.token_hex(16)
                body=dict(schema=1,op=op,host_id=t.host_id,device_id=t.device_id,binding_epoch=t.binding_epoch,
                    transcript_sha256=t.digest(),boot_id=c.admission.boot_id,
                    session=self.session,name=self.name,request_id=rid,target_id=self.target_id,
                    target_revision=self.target_revision,transaction=self.transaction)
                def fresh_body():
                    now=checker.clock_ms() if self.wall is None else self.wall()
                    return canonical(dict(body,issued_ms=now-1000,expires_ms=now+2000)).encode()
                self.requests+=1
                response=transport.request('POST','/api/network/manual-ir',body_factory=fresh_body)
                value=strict_json(response.body,8192)
                if response.status!=200 or response.peer_spki!=t.device_key or not isinstance(value,dict):
                    raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
                if value.get('ok') is not True:
                    known={'MANUAL_IR_BUSY','MANUAL_IR_NAME_CONFLICT','MANUAL_IR_LIBRARY_FULL',
                        'MANUAL_IR_SESSION_CHANGED','MANUAL_IR_OPERATION_UNAVAILABLE','MANUAL_IR_BINDING_CHANGED',
                        'MANUAL_IR_SUBMIT_UNKNOWN','MANUAL_IR_REQUEST_INVALID'}
                    raise Rejected(value.get('error') if value.get('error') in known else 'MANUAL_IR_FIRMWARE_REQUIRED')
                validate_result(value,self.session,self.name)
                if op not in ('status','close') and (value['operation']!=op or value['request_id']!=rid):
                    raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
                if not store.current(t) or not checker.interface_current():raise Rejected('MANUAL_IR_BINDING_CHANGED')
                return value
            finally:store.close()

    def operation(self,op,stopping):
        if stopping():raise Rejected('MANUAL_IR_CANCELLED')
        result=self.request(op)
        end=time.monotonic()+11
        while result['pending']:
            if stopping():raise Rejected('MANUAL_IR_CANCELLED')
            if time.monotonic()>=end:raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
            time.sleep(.1);result=self.request('status')
        missing=op=='review' and result['library_error']==6 and result['library_state'] in (0,5,7)
        missing=missing or (op=='sample' and result['library_state']==6 and result['library_error'] in (1,8,9))
        if result['transport_error'] or (result['library_error'] and not missing):
            raise Rejected('MANUAL_IR_DEVICE_REJECTED')
        return result


def validate_result(value,session,name):
    expected={'ok','session','name','operation','request_id','pending','closed','capture_remaining_ms',
        'transport_error','tx','library_error','library_state','id','revision','crc','pulses','devices'}
    if (set(value) not in (expected,expected|{'capacity'}) or value['session']!=session or value['name']!=name
            or type(value['pending']) is not bool or type(value['closed']) is not bool
            or value['operation'] not in ('prepare','begin','sample','commit','cancel','review','rename','delete')
            or not isinstance(value['request_id'],str) or len(value['request_id'])!=32
            or any(type(value[k]) is not int for k in ('capture_remaining_ms','transport_error','tx','library_error',
                'library_state','id','revision','crc','pulses'))
            or not 0<=value['capture_remaining_ms']<=5000 or not 0<=value['library_state']<=7
            or not isinstance(value['devices'],list) or len(value['devices'])>16):
        raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
    if (type(value.get('capacity',4)) is not int or value.get('capacity',4) not in (0,4,16)
            or (not value['pending'] and not len(value['devices'])<=value.get('capacity',4))):
        raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
    for row in value['devices']:
        if (not isinstance(row,dict) or set(row)!={'id','state','revision','crc','name'}
                or any(type(row[k]) is not int for k in ('id','state','revision','crc'))
                or not 16<=row['id']<=254 or row['state'] not in (3,4)
                or not isinstance(row['name'],str) or not row['name'] or len(row['name'].encode())>24):
            raise Rejected('MANUAL_IR_RESULT_UNKNOWN')


def enroll(device,progress,stopping):
    progress('preparing','正在核对设备连接、已有名称和码库空间，请暂时不要按遥控器。')
    before=device.operation('prepare',stopping)
    if any(row['name']==device.name for row in before['devices']):raise Rejected('MANUAL_IR_NAME_CONFLICT')
    if len(before['devices'])>=before.get('capacity',4):raise Rejected('MANUAL_IR_LIBRARY_FULL')
    progress('arming','名称已确认。正在开启红外接收，请等待倒计时。')
    if stopping():raise Rejected('MANUAL_IR_CANCELLED')
    result=device.operation('begin',lambda:False)
    if result['library_state']!=1 or not result['tx']:raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
    end=time.monotonic()+result['capture_remaining_ms']/1000
    while True:
        remaining=max(0,end-time.monotonic())
        progress('capturing','请将遥控器对准音响，按一次要录入的按键。',remaining_ms=round(remaining*1000),tx=result['tx'])
        if stopping() or remaining<=0:
            progress('cancelling','采集已取消，正在确认设备状态。' if stopping() else '5 秒内未确认有效红外信号，正在结束本次采集。')
            device.operation('cancel',lambda:False)
            raise Rejected('MANUAL_IR_CANCELLED' if stopping() else 'MANUAL_IR_CAPTURE_TIMEOUT')
        result=device.operation('sample',lambda:False)
        if result['library_state']==2:
            if stopping():
                progress('cancelling','已请求取消，正在丢弃本次临时信号。')
                device.operation('cancel',lambda:False)
                raise Rejected('MANUAL_IR_CANCELLED')
            break
        if result['library_state']==6:
            progress('cancelling','未留下兼容的完整信号，正在结束本次采集。')
            device.operation('cancel',lambda:False)
            raise Rejected('MANUAL_IR_CAPTURE_INVALID')
        if result['library_state']!=1:raise Rejected('MANUAL_IR_DEVICE_REJECTED')
        time.sleep(min(.1,max(0,end-time.monotonic())))
    progress('saving','已采集到红外信号，正在按“'+device.name+'”保存并绑定，请勿重复点击。')
    result=device.operation('commit',lambda:False)
    if result['library_state']!=4 or result['id']<16 or not result['revision']:
        raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
    record=dict(id=result['id'],state=4,revision=result['revision'],crc=result['crc'],name=device.name)
    if record not in result['devices'] or any(row not in result['devices'] for row in before['devices']):
        raise Rejected('MANUAL_IR_DIRECTORY_CHANGED')
    progress('saved','录入成功：“'+device.name+'”已保存并可供语音调用。',record=record)
    return result


def handle_request(controller,folder,*,stopping=lambda:False,device_factory=ManualIRDevice):
    folder=Path(folder);request=folder/'request.json';accepted=folder/'accepted.json'
    request.rename(accepted)
    history=[]
    def progress(phase,message,**fields):
        if not history or history[-1]!=message:history.append(message)
        write_json(folder/'status.json',dict(phase=phase,message=message,history=list(history),updated_unix_ms=int(time.time()*1000),**fields))
        if phase=='capturing':
            pending.update(tx=fields['tx']);write_json(pending_path,pending)
        elif phase=='arming':write_json(pending_path,pending)
    device=None;prepared=False;result=None
    pending_path=folder.parent.parent/'personal-hermes/pending-ir.json';pending=None
    pending_path.parent.mkdir(parents=True,exist_ok=True)
    try:
        value=strict_json(accepted.read_bytes(),2048)
        base={'schema','session','name','created_unix_ms'}
        if (set(value) not in (base,base|{'action','target_id','target_revision'}) or value['schema']!=1
                or value['session']!=folder.name or len(folder.name)!=32
                or any(c not in '0123456789abcdef' for c in folder.name)
                or type(value['created_unix_ms']) is not int
                or not 0<=int(time.time()*1000)-value['created_unix_ms']<15000):
            raise Rejected('MANUAL_IR_REQUEST_EXPIRED')
        name=name_value(value['name'])
        action=value.get('action','learn')
        if (action not in ('learn','directory','rename','delete','review','save','cancel','forget')
                or type(value.get('target_id',0)) is not int or not 0<=value.get('target_id',0)<=254
                or type(value.get('target_revision',0)) is not int or not 0<=value.get('target_revision',0)<=0xffffffff):
            raise Rejected('MANUAL_IR_REQUEST_EXPIRED')
        if pending_path.exists() and action in ('learn','rename','delete','forget'):raise Rejected('MANUAL_IR_PENDING_LEARNING')
        with controller.wake_gate,controller.request_gate:
            state=controller.capture.status()
            if state['running'] or state['used']:raise Rejected('MANUAL_IR_BUSY')
            controller.manual_ir_active=True
            progress('preparing','正在暂停语音唤醒，为本次红外录入准备设备。')
            stopped=controller.wake.control('stop')
            if not stopped.get('capture_idle'):raise Rejected('MANUAL_IR_BUSY')
            controller.capture.close();controller.capture=None;prepared=True
        device=device_factory(controller,value['session'],name)
        if action=='learn':
            from .ir_management import unique_config_name
            unique_config_name(name)
            pending=dict(status='unknown',name=name,boot_id=controller.admission.boot_id,operation='learn',capture=value['session'])
            result=enroll(device,progress,lambda:stopping() or (folder/'cancel.request').exists())
            pending_path.unlink(missing_ok=True)
        else:
            from .ir_management import manage
            device.target_id=value['target_id'];device.target_revision=value['target_revision']
            result=manage(device,action,pending_path,folder,progress,lambda:stopping() or (folder/'cancel.request').exists())
    except Exception as error:
        code=str(error) if isinstance(error,Rejected) else 'MANUAL_IR_RESULT_UNKNOWN'
        messages=dict(MANUAL_IR_BUSY='音响正在处理语音，请等本轮结束后再录入。',
            MANUAL_IR_NAME_CONFLICT='这个名称已存在，请换一个名称。原记录保留。',
            MANUAL_IR_CONFIG_NAME_CONFLICT='电脑上已有同名语音映射，不代表设备仍保存红外信号。请打开“红外设备管理”刷新核对；若显示“仅电脑映射”，可备份清理后重新录入。',
            MANUAL_IR_LIBRARY_FULL='红外码库已满，本次未开始采集。请在“红外设备管理”查看容量并删除不需要的按键。',
            MANUAL_IR_CAPTURE_TIMEOUT='5 秒内没有确认有效信号，本次未保存。可重新点击确认录入。',
            MANUAL_IR_CAPTURE_INVALID='没有采到兼容的完整红外信号，本次未保存。可检查方向、电池，或改用普通单帧遥控器；空调长码 / 多帧暂不支持。',
            MANUAL_IR_CANCELLED='本次录入已取消。',MANUAL_IR_REQUEST_EXPIRED='本次请求已过期，未自动执行。请重新确认。',
            MANUAL_IR_PENDING_LEARNING='还有一条学习记录待处理，请打开“红外设备管理”，检查后保存或放弃原学习。',
            MANUAL_IR_NO_PENDING='当前没有待处理学习记录。',
            MANUAL_IR_NO_VALID_CAPTURE='没有可保存的有效采集，请在“红外设备管理”放弃该条学习后再新增。',
            MANUAL_IR_RECORD_CHANGED='所选记录已变化，请刷新列表后重新选择。',
            MANUAL_IR_CONFIG_REVIEW_REQUIRED='设备记录与本地语音引用不一致，已保留操作记录。请刷新目录核对，不要重复修改。',
            learning_name_limit='名称不能为空，最多 24 个 UTF-8 字节（通常 8 个汉字），不含空格或标点。',
            MANUAL_IR_FIRMWARE_REQUIRED='当前音响版本不支持手动录入，请先更新音响应用。')
        progress('cancelled' if code=='MANUAL_IR_CANCELLED' else 'failed',messages.get(code,
            '本次结果尚未确认，请保留记录并检查连接；可刷新列表或检查待处理学习，没有自动重发本次操作。'),error=code)
    finally:
        if device is not None and result is None:
            # A read confirms pending/saved state; never retry BEGIN/COMMIT.
            try:
                evidence=device.request('status');write_json(folder/'device-evidence.json',evidence)
                if not evidence['pending']:
                    if pending is not None and (evidence['library_state'] in (0,5,7) or evidence['operation']=='prepare'):
                        pending_path.unlink(missing_ok=True)
                    device.request('close')
            except Exception:pass
        controller.manual_ir_active=False
        controller.ha_catalog_dirty=True
    return prepared


def open_window(parent,state_root):
    import tkinter as tk
    from tkinter import ttk,messagebox
    root=Path(state_root);window=tk.Toplevel(parent);window.title('手动录入红外设备');window.geometry('620x460')
    window.minsize(570,440)
    frame=ttk.Frame(window,padding=22);frame.pack(fill='both',expand=True)
    ttk.Label(frame,text='手动录入红外设备',font=('Microsoft YaHei UI',16,'bold')).pack(anchor='w')
    ttk.Label(frame,text='为一个遥控按键命名。确认后等待设备就绪，再在 5 秒内按一次遥控器。',wraplength=550).pack(anchor='w',pady=(10,18))
    ttk.Label(frame,text='设备 / 按键名称（例如：风扇开关）').pack(anchor='w')
    name=tk.StringVar();entry=ttk.Entry(frame,textvariable=name,font=('Microsoft YaHei UI',12));entry.pack(fill='x',pady=8)
    stage=tk.StringVar(value='等待填写名称并确认。');countdown=tk.StringVar(value='')
    ttk.Label(frame,textvariable=stage,wraplength=550,justify='left').pack(anchor='w',pady=(12,4))
    ttk.Label(frame,textvariable=countdown,font=('Microsoft YaHei UI',20,'bold')).pack(anchor='w')
    log=tk.Text(frame,height=5,wrap='word',state='disabled');log.pack(fill='both',expand=True,pady=12)
    buttons=ttk.Frame(frame);buttons.pack(fill='x')
    folder=None;last=None;active=False;end=None;submitted_at=0;shown=0
    def append(message):
        log.configure(state='normal');log.insert('end',message+'\n');log.see('end');log.configure(state='disabled')
    def confirm():
        nonlocal folder,active,last,end,submitted_at,shown
        try:
            chosen=name_value(name.get())
            status=json.loads((root/'status.json').read_bytes())
            if status.get('phase')!='ready' or int(time.time()*1000)-status['updated_unix_ms']>10000:
                raise Rejected('音响尚未就绪，请在日常语音管理中启动并等待已就绪。')
            if (root/'personal-hermes/pending-ir.json').exists():
                raise Rejected('还有一次红外学习待处理，请打开“红外设备管理”，检查后保存或放弃该次学习。')
            session=secrets.token_hex(16);folder=root/'manual-ir'/session;folder.mkdir(parents=True)
            submitted_at=int(time.time()*1000)
            write_json(folder/'request.json',dict(schema=1,session=session,name=chosen,created_unix_ms=submitted_at))
            active=True;last=None;end=None;shown=0;entry.configure(state='disabled');confirm_button.configure(state='disabled')
            stage.set('已确认名称，正在请求设备准备。请等待采集倒计时。');append(stage.get())
        except Exception as error:
            message=str(error) if isinstance(error,Rejected) else '无法提交，请确认日常语音已启动。'
            if message in ('learning_name_limit','dialog_text_limit'):message='请输入有效名称：最多 24 个 UTF-8 字节（通常 8 个汉字），不含空格或标点。'
            messagebox.showinfo('尚未开始录入',message,parent=window)
    def cancel():
        if active and folder:
            (folder/'cancel.request').touch();stage.set('已请求取消，等待设备确认；请暂时不要重复操作。')
        else:window.destroy()
    confirm_button=ttk.Button(buttons,text='确认录入',command=confirm);confirm_button.pack(side='left')
    ttk.Button(buttons,text='取消 / 关闭',command=cancel).pack(side='right')
    def poll():
        nonlocal active,last,end,shown
        if folder:
            try:value=json.loads((folder/'status.json').read_bytes())
            except FileNotFoundError:value=None
            if value:
                phase=value['phase'];message=value['message']
                if (phase,message)!=last:
                    stage.set(message);last=(phase,message)
                for line in value.get('history',[message])[shown:]:append(line)
                shown=len(value.get('history',[message]))
                if phase=='capturing':
                    end=time.monotonic()+max(0,(value['updated_unix_ms']+value['remaining_ms']-int(time.time()*1000))/1000)
                else:end=None
                if phase in ('saved','failed','cancelled'):
                    active=False;entry.configure(state='normal');confirm_button.configure(state='normal')
            elif active and int(time.time()*1000)-submitted_at>15000:
                stage.set('后台尚未接纳，请关闭本窗口并检查日常语音状态。本次过期请求不会执行。')
                if (folder/'request.json').exists():
                    active=False;entry.configure(state='normal');confirm_button.configure(state='normal')
        countdown.set(('剩余 '+str(max(0,math.ceil(end-time.monotonic())))+' 秒') if end is not None else '')
        window.after(100,poll)
    window.protocol('WM_DELETE_WINDOW',cancel);entry.focus_set();poll();return window
