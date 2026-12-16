"""Human-facing local API settings. Saving never performs a cloud/device call."""
import argparse
import copy
import json
import os
from pathlib import Path

from .core import Rejected
from .local_settings import (LocalSettings, SettingsFailure, ROOT, credential_id,
    credential_specs, save_profiles, valid_secret)


def initial_values(doc):
    """Read legacy config locally for form defaults only; never save on open."""
    from .assistant_provider import load_assistant_config
    from .asr import load_config
    old = ROOT.parents[2] / '21c2' / ROOT.parent.name / 'gateway'
    assistant = doc['profiles'].get('assistant')
    if assistant is None:
        path = ROOT/'assistant.config.local.json'
        assistant = load_assistant_config(path if path.is_file() else ROOT/'assistant.config.example.json')
    asr = doc['profiles'].get('asr')
    if asr is None:
        paths = [ROOT/'asr.config.local.json', old/'asr.config.local.json']
        path = next((p for p in paths if p.is_file()), None)
        asr = load_config(path)['provider'] if path else dict(kind='xunfei_iat',
            app_id_env='FERRO_ASR_APP_ID', api_key_env='FERRO_ASR_API_KEY', api_secret_env='FERRO_ASR_API_SECRET')
    tool = doc['tool_config']
    if not tool:
        tool = str(next((p for p in [ROOT/'config.local.json', old/'config.local.json'] if p.is_file()), ''))
    return copy.deepcopy(assistant), copy.deepcopy(asr), tool


def open_window():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    store = LocalSettings()
    window = tk.Tk()
    window.title('磁流体音响 · 接口与密钥设置')
    window.geometry('850x730');window.minsize(780, 670)
    try:
        doc, revision = store.load()
        assistant, asr, tool = initial_values(doc)
    except Exception:
        messagebox.showerror('无法读取设置', '本机设置无法读取或解密。未覆盖任何文件，请保留原文件并检查当前Windows账户。', parent=window)
        window.destroy();return 2
    frame = ttk.Frame(window, padding=20);frame.pack(fill='both', expand=True)
    ttk.Label(frame, text='接口与密钥设置', font=('Microsoft YaHei', 18, 'bold')).pack(anchor='w')
    ttk.Label(frame, text='保存一次，网关自动读取。保存与检查均不联网、不录音、不控制设备。').pack(anchor='w', pady=(5,12))
    notebook = ttk.Notebook(frame);notebook.pack(fill='both', expand=True)
    model_tab = ttk.Frame(notebook, padding=15);asr_tab = ttk.Frame(notebook,padding=15)
    notebook.add(model_tab, text='  模型接口  ');notebook.add(asr_tab, text='  讯飞语音识别  ')
    for tab in (model_tab,asr_tab):tab.columnconfigure(1, weight=1)
    variables = {}
    def field(tab, row, name, label, value, secret=False):
        ttk.Label(tab,text=label).grid(row=row,column=0,sticky='w',padx=(0,12),pady=8)
        var = tk.StringVar(value=value);variables[name] = var
        entry=ttk.Entry(tab,textvariable=var,show='●' if secret else '')
        entry.grid(row=row,column=1,sticky='ew',pady=8)
        return entry
    field(model_tab,0,'endpoint','完整接口地址',assistant.get('endpoint',''))
    field(model_tab,1,'model','模型名称',assistant.get('model',''))
    field(model_tab,2,'model_env','Key 变量名',assistant.get('api_key_env','FERRO_ASSISTANT_API_KEY'))
    field(model_tab,3,'model_key','API Key（隐藏）','',True)
    saved_model=tk.StringVar();ttk.Label(model_tab,textvariable=saved_model).grid(row=4,column=1,sticky='w')
    disabled=tk.BooleanVar(value=assistant.get('thinking')=='disabled')
    ttk.Checkbutton(model_tab,text='显式关闭思考（供应商须支持 thinking 参数）',variable=disabled).grid(row=5,column=1,sticky='w',pady=10)
    ttk.Label(model_tab,text='接口变化后，请为新地址重新输入Key。已保存的Key不会自动发送到另一地址。',wraplength=650).grid(row=6,column=0,columnspan=2,sticky='w',pady=10)
    secret_fields=[('model_key','model_env','模型 API Key')]
    for index,(title,env_field,value_field) in enumerate([
        ('APPID','app_id_env','asr_app'),('APIKey','api_key_env','asr_key'),('APISecret','api_secret_env','asr_secret')]):
        field(asr_tab,index*2,env_field,title+' 变量名',asr.get(env_field,''))
        field(asr_tab,index*2+1,value_field,title+'（隐藏）','',True)
        secret_fields.append((value_field,env_field,'讯飞 '+title))
    saved_asr=tk.StringVar();ttk.Label(asr_tab,textvariable=saved_asr).grid(row=6,column=0,columnspan=2,sticky='w',pady=10)
    ttk.Label(asr_tab,text='ASR沿用讯飞 v2/iat 固定接口，三个值来自同一语音听写应用。\n不修改板端TTS配置，不保存dialog token或旧会话ID。').grid(row=7,column=0,columnspan=2,sticky='w',pady=10)
    path_row=ttk.Frame(frame);path_row.pack(fill='x',pady=(14,5))
    ttk.Label(path_row,text='设备/授权配置文件').pack(side='left',padx=(0,8))
    tool_var=tk.StringVar(value=tool)
    ttk.Entry(path_row,textvariable=tool_var).pack(side='left',fill='x',expand=True)
    def choose():
        path=filedialog.askopenfilename(parent=window,title='选择原设备授权配置（不改变其中权限）',filetypes=[('JSON','*.json')])
        if path:tool_var.set(path)
    ttk.Button(path_row,text='选择…',command=choose).pack(side='left',padx=(8,0))
    ttk.Label(frame,text='密码栏留空：保留已保存值。输入新值后点“保存设置”才会更改。').pack(anchor='w',pady=5)
    status=tk.StringVar(value=('已读取本机加密设置。' if revision else '尚未保存。')+'Key/Secret仅以Windows当前用户加密形式存入本机。')
    ttk.Label(frame,textvariable=status,wraplength=790,foreground='#225477').pack(anchor='w',pady=7)
    ttk.Label(frame,text='存储位置：'+str(store.path),wraplength=790).pack(anchor='w',pady=(0,8))

    def profiles():
        a=copy.deepcopy(assistant)
        a.update(endpoint=variables['endpoint'].get().strip(),model=variables['model'].get().strip(),api_key_env=variables['model_env'].get().strip())
        if disabled.get():a['thinking']='disabled'
        else:a.pop('thinking',None)
        r=copy.deepcopy(asr)
        for key in ('app_id_env','api_key_env','api_secret_env'):r[key]=variables[key].get().strip()
        return a,r

    def refresh(*_):
        a,r=profiles()
        available=[credential_id(name,binding) in doc['credentials'] for _,name,binding,_ in credential_specs(a,r)]
        saved_model.set('已保存（隐藏）；留空可保留' if available[0] else '当前接口尚未保存Key')
        saved_asr.set('已保存：'+str(sum(available[1:]))+'/3 项。留空可保留已保存值。')
    for name in ('endpoint','model_env','app_id_env','api_key_env','api_secret_env'):variables[name].trace_add('write',refresh)
    refresh()

    def import_env():
        found=0
        for value_name,env_field,_ in secret_fields:
            value=os.environ.get(variables[env_field].get().strip(),'')
            if value:
                variables[value_name].set(value);found+=1
        status.set('已从启动本窗口的进程环境填入 '+str(found)+' 项（隐藏）。请点保存。环境值未打印、未写入配置。')

    def save():
        nonlocal doc,revision
        try:
            a,r=profiles();updates={}
            for (value_name,_,_),(_,name,_,maximum) in zip(secret_fields,credential_specs(a,r)):
                value=variables[value_name].get()
                if value:
                    if not valid_secret(value,maximum):raise SettingsFailure('settings_credential_invalid')
                    updates[name]=value
            revision=save_profiles(store,a,r,tool_var.get().strip(),updates,revision)
            doc,_=store.load()
            for name,_,_ in secret_fields:variables[name].set('')
            refresh()
            a,r=profiles()
            missing=[label for label,name,binding,_ in credential_specs(a,r) if credential_id(name,binding) not in doc['credentials']]
            status.set('已加密保存。'+('仍未设置：'+'、'.join(missing) if missing else '四项凭据齐备；以后无需在每个终端重复输入。')+' 未进行云端或设备调用。')
        except Exception as error:
            known={'settings_changed_reload':'另一窗口已更新，请关闭后重新打开，未覆盖。',
                'settings_busy':'设置正被另一窗口保存，稍后再试。',
                'settings_credential_invalid':'凭据格式不正确，请勿包含空格或换行。',
                'settings_session_token_forbidden':'dialog token仅供当轮使用，不能存入长期设置。请使用独立的API凭据变量名。',
                'settings_credential_names_must_differ':'模型Key和讯飞三项凭据需要四个不同的变量名。',
                'settings_windows_required':'安全保存仅支持Windows。'}
            messagebox.showerror('未保存',known.get(str(error),'请检查接口、模型、变量名和设备配置路径。原设置未覆盖；不输出凭据。'),parent=window)

    buttons=ttk.Frame(frame);buttons.pack(fill='x')
    def integration_settings():
        from .integration_ui import open_window as integration_window
        integration_window()
    ttk.Button(buttons,text='Agent集成候选…',command=integration_settings).pack(side='left',padx=(0,8))
    ttk.Button(buttons,text='从当前窗口环境填入',command=import_env).pack(side='left')
    ttk.Button(buttons,text='保存设置',command=save).pack(side='right',padx=10)
    def closing():
        for name,_,_ in secret_fields:variables[name].set('')
        window.destroy()
    window.protocol('WM_DELETE_WINDOW',closing)
    ttk.Button(buttons,text='关闭',command=closing).pack(side='right')
    window.mainloop()
    return 0


def main(argv=None):
    p=argparse.ArgumentParser(description='本机接口与加密凭据设置；默认打开窗口，不联网')
    p.add_argument('--status',action='store_true',help='仅显示是否已保存，不输出任何凭据')
    p.add_argument('--integration',action='store_true',help='打开公开Agent集成候选，不读原加密设置')
    p.add_argument('--integration-config',help='显式公开集成候选JSON')
    args=p.parse_args(argv)
    if args.integration:
        from .integration_ui import open_window as integration_window
        return integration_window(args.integration_config)
    if args.integration_config:p.error('--integration-config requires --integration')
    if not args.status:return open_window()
    try:
        doc,_=LocalSettings().load()
        a=doc['profiles'].get('assistant');r=doc['profiles'].get('asr')
        ready=bool(a and r and all(credential_id(n,b) in doc['credentials'] for _,n,b,_ in credential_specs(a,r)))
        print(json.dumps(dict(status='settings_ready' if ready else 'settings_incomplete',cloud_calls=0,device_actions=0)))
        return 0 if ready else 2
    except Exception:
        print(json.dumps(dict(status='settings_unavailable',cloud_calls=0,device_actions=0)));return 2


if __name__=='__main__':raise SystemExit(main())
