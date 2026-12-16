"""Shared HA/MQTT configuration window for installation and daily management."""
import json
from pathlib import Path
import queue
import subprocess
import threading
import tkinter as tk
from tkinter import ttk,messagebox
from urllib.parse import urlsplit

from .core import Rejected
from .ha_integration import load,save,HAClient,verify_mqtt,bridge_status
from .personal_hermes import write_json


def open_window(parent,state_root,config):
    root=Path(state_root);window=tk.Toplevel(parent);window.title('Home Assistant 与红外按钮');window.geometry('760x740')
    canvas=tk.Canvas(window,highlightthickness=0);scroll=ttk.Scrollbar(window,orient='vertical',command=canvas.yview)
    scroll.pack(side='right',fill='y');canvas.pack(side='left',fill='both',expand=True);canvas.configure(yscrollcommand=scroll.set)
    frame=ttk.Frame(canvas,padding=20);item=canvas.create_window((0,0),window=frame,anchor='nw')
    frame.bind('<Configure>',lambda e:canvas.configure(scrollregion=canvas.bbox('all')))
    canvas.bind('<Configure>',lambda e:canvas.itemconfigure(item,width=e.width))
    ttk.Label(frame,text='连接你自己的 Home Assistant',font=('Microsoft YaHei UI',16,'bold')).pack(anchor='w')
    ttk.Label(frame,text='保存后自动同步已学红外为按钮。点击按钮只发一次；不推测家电开关状态。',wraplength=670).pack(anchor='w',pady=10)
    try:old=load()
    except (ValueError,OSError):
        messagebox.showerror('HA 配置无法读取','本机 HA 加密配置无法读取。请通过备份恢复；原语音与红外库仍保留。',parent=window)
        window.destroy();return window
    fields={};jobs=queue.Queue();busy=False
    plan=json.loads(Path(config['plan_path']).read_bytes())
    from .network_interfaces import local_interfaces
    rows=[r for r in local_interfaces() if r.adapter_id==config.get('adapter_id')]
    local_ip=rows[0].interface.address if len(rows)==1 else plan['interface_ip']
    defaults=dict(ha_url='',ha_token='',mqtt_host=local_ip,mqtt_port='1883',mqtt_username='',mqtt_password='')
    for key,label,secret in [('ha_url','HA 地址（例如 http://192.168.1.50:8123）',False),('ha_token','HA 长期访问令牌（留空保留已存令牌）',True),
                            ('mqtt_host','MQTT 服务器地址',False),('mqtt_port','MQTT 端口（本机模式自动为1884）',False),
                            ('mqtt_username','已有 MQTT 用户名',False),('mqtt_password','已有 MQTT 密码（留空保留）',True)]:
        ttk.Label(frame,text=label).pack(anchor='w')
        value='' if secret else str(old.get(key,defaults[key]) if old else defaults[key])
        fields[key]=tk.StringVar(value=value)
        ttk.Entry(frame,textvariable=fields[key],show='●' if secret else '').pack(fill='x',pady=(2,6))
    mode=tk.StringVar(value=old['mqtt_mode'] if old else 'builtin')
    ttk.Radiobutton(frame,text='使用随音响安装的本机 MQTT（自动生成专用账号，无需另装服务器）',variable=mode,value='builtin').pack(anchor='w')
    ttk.Radiobutton(frame,text='使用 HA 已有的 MQTT 服务器（填写上面的地址、端口和账号）',variable=mode,value='external').pack(anchor='w')
    tls=tk.BooleanVar(value=old['mqtt_tls'] if old else False)
    ttk.Checkbutton(frame,text='已有 MQTT 使用 TLS（系统信任的证书）',variable=tls).pack(anchor='w',pady=4)
    ttk.Label(frame,text='本机模式：HA 必须能访问这台 Windows 电脑；保留电脑开机及日常服务运行。\n已有 HA MQTT 时选“已有服务器”，不会覆盖原集成。令牌在 HA 用户资料→安全中创建。',wraplength=660).pack(anchor='w',pady=8)
    status=tk.StringVar(value='填写自己的 HA 信息；令牌和密码仅保存在本机加密文件中。')
    ttk.Label(frame,textvariable=status,wraplength=660).pack(anchor='w',pady=6)
    buttons=[]
    def submit(operation):
        nonlocal busy
        if busy:return
        try:
            current=load();values={k:v.get().strip() for k,v in fields.items()}
            if not values['ha_token'] and current:values['ha_token']=current['ha_token']
            if not values['mqtt_password'] and current:values['mqtt_password']=current['mqtt_password']
            if operation=='save':
                values.update(enabled=True,mqtt_tls=tls.get(),mqtt_mode=mode.get(),mqtt_port=int(values['mqtt_port']))
                if values['mqtt_mode']=='builtin':values.update(mqtt_host=local_ip,mqtt_port=1884,mqtt_tls=False)
                parsed=urlsplit(values['ha_url'])
                if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or not values['ha_token']:
                    raise ValueError('invalid_url')
                endpoint=('mqtt_mode','mqtt_host','mqtt_port','mqtt_tls') if values['mqtt_mode']=='builtin' else ('mqtt_mode','mqtt_host','mqtt_port','mqtt_username','mqtt_tls')
                if current and any(values[k]!=current[k] for k in endpoint if k!='mqtt_port' or values['mqtt_mode']=='external'):
                    if current['enabled'] or bridge_status(root).get('phase')!='disabled':
                        messagebox.showinfo('先移除旧按钮','更换 MQTT 服务器前，请先停用并等待状态显示 disabled，再保存新连接。这样能清除旧服务器上的按钮。',parent=window);return
            elif current is None:raise Rejected('HA_SAVE_FIRST')
        except (ValueError,TypeError):messagebox.showinfo('请核对输入','请先填写完整地址、令牌及有效端口。',parent=window);return
        busy=True
        for b in buttons:b.configure(state='disabled')
        status.set('正在处理，请等待；不会试发红外。')
        def work():
            try:
                if operation=='save':
                    HAClient(values['ha_url'],values['ha_token']).verify()
                    if values['mqtt_mode']=='external':verify_mqtt(values)
                    save(values)
                    write_json(root/'ha-refresh.request',dict(reason='configuration_saved'))
                    message='连接已保存。后台将在当前语音结束后自动重连并同步。首次接入再点击“配置 HA 的 MQTT”。'
                elif operation=='mqtt':
                    HAClient(current['ha_url'],current['ha_token']).configure_mqtt(current)
                    message='HA MQTT 集成已创建。后台运行后将自动出现红外按钮。'
                elif operation=='hermes':
                    agent=config.get('agent')
                    if not agent:raise Rejected('HA_HERMES_NOT_CONFIGURED')
                    path=Path(__file__).resolve().with_name('personal_ha.py')
                    r=subprocess.run([agent['python'],'-I','-B',str(path),'--source',agent['source'],'--home',agent['home'],'--save-stdin'],
                        input=json.dumps(dict(url=current['ha_url'],token=current['ha_token'])).encode(),
                        cwd=agent['cwd'],capture_output=True,timeout=35,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    if r.returncode:raise Rejected('HA_HERMES_SAVE_FAILED')
                    message='已验证并保存到你的 Hermes，保留原模型、人格及其他工具。'
                elif operation=='refresh':
                    write_json(root/'ha-catalog.request',dict(reason='user_refresh'))
                    message='已请求重新读取目录并同步。请保持日常服务运行，等待本轮语音结束。'
                else:
                    disabled_values={k:current[k] for k in ('enabled','ha_url','ha_token','mqtt_mode','mqtt_host','mqtt_port','mqtt_username','mqtt_password','mqtt_tls')}
                    disabled_values['enabled']=False;save(disabled_values)
                    write_json(root/'ha-refresh.request',dict(reason='disabled'))
                    message='已停用。后台将在当前轮结束后移除本安装发布的红外按钮，原 HA 设备不变。'
                jobs.put((True,message))
            except Exception as exc:
                code=str(exc) if isinstance(exc,Rejected) else 'HA_OPERATION_FAILED'
                messages=dict(HA_MQTT_ALREADY_CONFIGURED='HA 已有 MQTT 集成。请选择其服务器信息，或在 HA 中明确调整；本次未覆盖。',
                    HA_MQTT_TLS_USE_HA_UI='TLS MQTT 请在 HA 设置→设备与服务→MQTT 中配置；本机连接支持 TLS。',
                    HA_MQTT_CONNECTION_FAILED='MQTT 验证失败，请检查地址、端口和账号。',HA_HTTP_401='HA 令牌无效，请重新创建并填写。',
                    HA_SAVE_FIRST='请先验证并保存连接。')
                jobs.put((False,messages.get(code,'操作未完成，请检查网络、地址和服务。')+' ['+code+']'))
        threading.Thread(target=work,daemon=True).start()
    row=ttk.Frame(frame);row.pack(fill='x',pady=5)
    for title,op in [('验证并保存连接','save'),('配置 HA 的 MQTT','mqtt'),('同时连接 Hermes','hermes'),('立即同步','refresh')]:
        b=ttk.Button(row,text=title,command=lambda op=op:submit(op));b.pack(side='left',padx=3);buttons.append(b)
    def disable():
        if messagebox.askyesno('停用红外同步','停用并移除本安装发布的红外按钮？不会删除音响里的学习记录。',parent=window):submit('disable')
    b=ttk.Button(frame,text='停用并移除本安装按钮',command=disable);b.pack(anchor='w',pady=5);buttons.append(b)
    observed=tk.StringVar();ttk.Label(frame,textvariable=observed,wraplength=660).pack(anchor='w',pady=6)
    def poll():
        nonlocal busy
        if not window.winfo_exists():return
        try:
            ok,message=jobs.get_nowait();status.set(message);busy=False
            for b in buttons:b.configure(state='normal')
            if ok:
                fields['ha_token'].set('');fields['mqtt_password'].set('')
        except queue.Empty:pass
        value=bridge_status(root);last=value.get('last_result') or {}
        observed.set('同步状态：'+value.get('phase','未知')+'；按钮：'+str(value.get('buttons',0))+
            '；最近错误：'+str(value.get('error') or '无')+
            ('\n实际 MQTT：'+str(value['mqtt_host'])+':'+str(value.get('mqtt_port','')) if value.get('mqtt_host') else '')+
            ('\n最近执行：'+str(last.get('status',''))+'；'+str(last.get('reason','')) if last else ''))
        window.after(500,poll)
    window.protocol('WM_DELETE_WINDOW',lambda:None if busy else window.destroy());poll();return window
