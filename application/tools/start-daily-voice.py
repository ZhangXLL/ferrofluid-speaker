"""Background daily speech and current-user login management."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
if __name__=='__main__' and (ROOT/'.daily-installed.json').is_file():
    installed=json.loads((ROOT/'.daily-installed.json').read_bytes())
    args=sys.argv[1:]
    if '--config' in args:
        index=args.index('--config')
        if index+1>=len(args) or Path(args[index+1]).resolve()!=Path(installed['old_config']).resolve():
            raise SystemExit('DAILY_OLD_CONFIG_RETIRED')
        del args[index:index+2]
    target=Path(installed['root'])
    background=any(mode in args for mode in ('--panel','--run','--ha-settings'))
    raise SystemExit(subprocess.call(
        [str(target/'runtime/python'/('pythonw.exe' if background else 'python.exe')),
         '-I','-B',str(target/'launch.py'),*args],
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0) if background else 0))
sys.path.insert(0,str(ROOT))
if not os.environ.get('FERROFLUID_RUNTIME_CONFIG'):
    for name in ('ferrofluid-broker-python-20261031','ferrofluid-discovery-python-20261030'):
        path=Path.home()/'.codex/agent-staging'/name
        if path.is_dir():sys.path.append(str(path))

from gateway.agent_adapter import AgentError
from gateway.agent_supervisor import NativeHermes,encoded
from gateway.asr import XunfeiASR
from gateway.core import Rejected,strict_json
from gateway.daily_voice_startup import NAME,shortcut,startup_folder
from gateway.hermes_acceptance import MODEL
from gateway.local_settings import credential
from gateway.network_broker_mqtt import pinned_mqtt
from gateway.network_daily_voice import DailyVoice
from gateway.network_voice_speech_cli import load_plan
from gateway.personal_hermes import PersonalHermesTasks,validate_settings,write_json

from gateway.runtime_paths import runtime_root, data_root
STATE=runtime_root()/'daily-voice'


def configuration(path):
    value=strict_json(Path(path).read_bytes().removeprefix(b'\xef\xbb\xbf'),8192)
    if (not isinstance(value,dict) or set(value) not in ({'schema','plan_path','adapter_id'},
            {'schema','plan_path','adapter_id','agent'})
            or type(value['schema']) is not int or value['schema']!=1
            or not isinstance(value['adapter_id'],str) or not value['adapter_id']
            or not isinstance(value['plan_path'],str) or not Path(value['plan_path']).is_absolute()):
        raise Rejected('DAILY_CONFIG_INVALID')
    if 'agent' in value:validate_settings(value['agent'])
    plan,_=load_plan(value['plan_path'])
    return value,plan


def status():
    try:value=json.loads((STATE/'status.json').read_bytes())
    except FileNotFoundError:return dict(phase='not_started')
    value['heartbeat_stale']=int(time.time()*1000)-value['updated_unix_ms']>90000
    return value


def launch(config):
    target=Path(sys.executable).with_name('pythonw.exe')
    if not target.is_file():raise Rejected('DAILY_BACKGROUND_PYTHON_MISSING')
    descriptor=os.environ.get('FERROFLUID_RUNTIME_CONFIG')
    entry=Path(descriptor).parent/'launch.py' if descriptor else Path(__file__).resolve()
    command=[str(target),'-I','-B',str(entry),'--run','--config',str(Path(config).resolve())]
    STATE.mkdir(parents=True,exist_ok=True)
    with (STATE/'background.log').open('ab') as log:
        process=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=log,stderr=log,
            cwd=str(ROOT),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    return dict(status='daily_background_dispatched',pid=process.pid)


def login_shortcut(config,*,remove=False):
    descriptor=os.environ.get('FERROFLUID_RUNTIME_CONFIG')
    entry=Path(descriptor).parent/'launch.py' if descriptor else Path(__file__).resolve()
    args=subprocess.list2cmdline(['-I','-B',str(entry),'--run'] if descriptor else
        ['-B',str(entry),'--run','--config',str(Path(config).resolve())])
    return shortcut(startup_folder()/NAME,Path(sys.executable).with_name('pythonw.exe'),args,remove=remove)


def panel(config):
    import tkinter as tk
    from tkinter import messagebox
    config_value,_=configuration(config)
    tasks=PersonalHermesTasks(config_value['agent'],STATE/'personal-hermes') if config_value.get('agent') else None
    window=tk.Tk();window.title('磁流体音响 · 日常语音');window.geometry('620x740')
    canvas=tk.Canvas(window,highlightthickness=0);scroll=tk.Scrollbar(window,orient='vertical',command=canvas.yview)
    scroll.pack(side='right',fill='y');canvas.pack(side='left',fill='both',expand=True);canvas.configure(yscrollcommand=scroll.set)
    app=tk.Frame(canvas);item=canvas.create_window((0,0),window=app,anchor='nw')
    app.bind('<Configure>',lambda e:canvas.configure(scrollregion=canvas.bbox('all')))
    canvas.bind('<Configure>',lambda e:canvas.itemconfigure(item,width=e.width))
    text=tk.StringVar();tk.Label(app,textvariable=text,justify='left',wraplength=460,padx=18,pady=18).pack()
    interaction_text=tk.StringVar();interaction_id=None
    tk.Label(app,textvariable=interaction_text,justify='left',wraplength=510).pack(padx=16)
    answer=tk.Entry(app,width=66);answer.pack(padx=16,pady=5)
    choices=tk.Frame(app);choices.pack()
    pending_file=STATE/'personal-hermes/interaction.json'
    response_file=STATE/'personal-hermes/interaction-answer.json'
    labels=dict(once='允许本次',session='允许本会话',always='始终允许',deny='拒绝')
    def respond(value):
        if interaction_id:write_json(response_file,dict(id=interaction_id,answer=value))
        answer.delete(0,tk.END)
    tk.Button(app,text='提交补充信息',command=lambda:respond(answer.get())).pack(pady=3)
    tk.Button(app,text='取消本次交互',command=lambda:respond(None)).pack(pady=3)
    phases=dict(ready='已就绪，可以说“小宇同学”',responding='正在听取问题或准备回答',
        connecting='正在连接音响',starting='正在启动',waiting_network='等待无线网络',
        waiting_reconnect='等待重新连接音响',turn_completed='本轮处理完成，正在准备下一轮',
        turn_failed='本轮未完成，正在准备新连接',stopped='已停止',blocked='已停止，需要检查',not_started='尚未启动',
        manual_ir='正在手动录入红外设备，暂时暂停语音唤醒')
    reasons=dict(asr_empty='没有识别到问题，请等提示音结束后再讲话',
        NET_BOOTSTRAP_DEADLINE='等待音响连接服务响应超时；只读状态查询超时会自动等待重连。',
        NET_DISCOVERY_NOT_FOUND='暂时找不到音响，请确认连接同一热点',
        NET_HTTPS_CERTIFICATE_REJECTED='设备身份验证未通过，请检查证书',
        NET_TIME_DEVICE_CERTIFICATE_EXPIRED='设备证书已过期，需要原绑定同密钥续签；无需重新配对。',
        NET_TIME_DEVICE_CERTIFICATE_NOT_YET_VALID='设备证书尚未生效，请检查电脑日期和时间。',
        NET_TIME_DEVICE_REJECTED='设备证书或签名校验未通过，请查看运行记录。',
        NET_BOOTSTRAP_DEVICE_REJECTED='设备连接恢复被拒绝，请查看运行记录中的具体错误；不要重复配对。',
        NET_LEGACY_MQTT_READDRESS_FAILED='设备 MQTT 地址切换失败，需要检查设备启动日志。',
        owner_ledger_full='会话历史已满，需要维护',DAILY_ALREADY_RUNNING='日常语音已经运行')
    def refresh():
        nonlocal interaction_id
        s=status();last=s.get('last_turn') or {}
        label='状态未更新，请重新启动' if s.get('heartbeat_stale') and s['phase'] not in ('stopped','blocked') else phases.get(s['phase'],s['phase'])
        if s['phase']=='connecting' and s.get('connection_reason')=='planned_scope_renewal':
            label='正在更新受信会话，请稍候（无需切换 Wi-Fi）'
        if s['phase']=='renewing_session':
            label='正在更新空闲语音会话，MQTT / HA 连接保持；完成后可唤醒'
        event=s.get('last_connection_event') or {}
        if s['phase']=='connecting' and event.get('error'):
            label='正在尝试重新连接音响；上次原因：'+reasons.get(event['error'],event['error'])
        network=s.get('connection_network') or {}
        if s['phase'] in ('connecting','waiting_reconnect') and network.get('changed_since_device_seen'):
            label='电脑已切换网段，请确认与音响连接同一 Wi-Fi'
        if s['phase']=='waiting_reconnect' and event.get('device_error') in ('NET_TLS_CURRENT_NOT_YET_VALID','NET_TLS_CURRENT_EXPIRED'):
            label='设备与电脑的请求时间窗口未对齐，正在重新认证连接'
        if s.get('stage')=='waiting_user':label='Hermes 等待你补充信息或确认，请看下方'
        if s.get('stage')=='followup_listening':label='回答已播完，可直接继续说话；静音会结束本次对话'
        task=tasks.status() if tasks else dict(phase='none')
        from gateway.personal_hermes import task_description
        text.set(label+'\n本次运行已处理问题：'+str(s.get('turns',0))+'\n'+
            ('当前电脑：'+network['interface_ip']+'；上次设备：'+str(network.get('last_device_ip'))+'\n'
                if network.get('changed_since_device_seen') else '')+
            ('最近一轮：'+(('本地请求已处理' if last.get('speech_suppressed') else '完整播出') if last['completed'] else '未完成') if last else '')+
            ('\n本轮由本地命令直接处理，未调用模型或 TTS。' if last.get('speech_suppressed') else '')+
            ('\n'+last['local_message'] if last.get('local_message') else '')+
            ('\n'+reasons.get(s['error'],'请查看运行记录，排除问题后重新启动。')+'\n错误码：'+s['error'] if s.get('error') else '')+
            ('\n明确本地命令优先，其余请求使用个人 Hermes 的模型、工具和记忆。' if s.get('agent_backend')=='personal_hermes' else '')+
            ('\nHermes 任务：'+task_description(task)
                if task['phase']!='none' else '')+
            '\n先说“小宇同学”；回答播完可直接接着说。静音约3秒结束后，再唤醒。')
        try:pending=json.loads(pending_file.read_text(encoding='utf-8'))
        except FileNotFoundError:pending=None
        if pending and pending['expires_unix_ms']<=int(time.time()*1000):pending=None
        if (pending or {}).get('id')!=interaction_id:
            interaction_id=(pending or {}).get('id')
            for widget in choices.winfo_children():widget.destroy()
            answer.delete(0,tk.END)
            answer.configure(show='*' if pending and pending['interaction'] in ('password','secret') else '')
            interaction_text.set(('Hermes 需要你补充：\n'+pending.get('question','')+
                ('\n'+pending['command'] if pending.get('command') else '')+
                ('\n可选：'+str(pending['choices']) if pending.get('choices') and pending['interaction']=='clarify' else '')) if pending else '')
            if pending and pending['interaction']=='approval':
                for value in pending['choices']:
                    tk.Button(choices,text=labels.get(value,value),command=lambda value=value:respond(value)).pack(side='left',padx=3)
        app.after(1000,refresh)
    def action(fn):
        try:fn()
        except Exception:messagebox.showerror('操作未完成','请查看后台运行记录。')
    def show_result():
        task=tasks.status() if tasks else dict(phase='none')
        if task['phase']!='completed':
            messagebox.showinfo('Hermes 任务','当前状态：'+task['phase']);return
        result=tasks.result(task)
        window=tk.Toplevel(app);window.title('Hermes 任务结果');window.geometry('760x560')
        body=tk.Text(window,wrap='word');body.pack(expand=True,fill='both')
        body.insert('1.0',result['text']+'\n\nHermes 会话：'+result['session_id']+'\n完整记录：'+task['path'])
        body.configure(state='disabled')
    for label,fn in [('启动日常语音',lambda:launch(config)),('停止日常语音',request_stop),
                     ('启用登录自启',lambda:login_shortcut(config)),('取消登录自启',lambda:login_shortcut(config,remove=True))]:
        tk.Button(app,text=label,command=lambda fn=fn:action(fn),width=24).pack(pady=3)
    from gateway.manual_ir import open_window
    ir_window=None
    def manual_ir():
        nonlocal ir_window
        if ir_window is not None and ir_window.winfo_exists():ir_window.lift();ir_window.focus_force();return
        ir_window=open_window(app,STATE)
    tk.Button(app,text='手动录入红外设备',command=lambda:action(manual_ir),width=24).pack(pady=3)
    from gateway.ir_management import open_manager
    ir_manager=None
    def manage_ir():
        nonlocal ir_manager
        if ir_manager is not None and ir_manager.winfo_exists():ir_manager.lift();ir_manager.focus_force();return
        ir_manager=open_manager(app,STATE)
    tk.Button(app,text='红外设备管理',command=lambda:action(manage_ir),width=24).pack(pady=3)
    from gateway.ha_integration_ui import open_window as open_ha
    ha_window=None
    def configure_ha():
        nonlocal ha_window
        if ha_window is not None and ha_window.winfo_exists():ha_window.lift();return
        ha_window=open_ha(app,STATE,config_value)
    tk.Button(app,text='HA / MQTT / 红外按钮同步',command=lambda:action(configure_ha),width=28).pack(pady=3)
    from gateway.fluid_modes import open_page
    tk.Button(app,text='磁流体模式（网页滑块）',command=lambda:action(open_page),width=28).pack(pady=3)
    from gateway.runtime_paths import data_root
    install_root=lambda:data_root().parent
    tk.Button(app,text='已有音响换电脑（导出）',command=lambda:subprocess.Popen(
        [str(install_root()/'runtime/python/pythonw.exe'),'-I','-B',str(install_root()/'launch.py'),'--migration'],
        cwd=install_root()),width=28).pack(pady=3)
    from gateway.first_install_ui import open_guide
    tk.Button(app,text='开箱上手 / 使用帮助',command=open_guide,width=28).pack(pady=3)
    if tasks:
        tk.Button(app,text='查看 Hermes 任务结果',command=lambda:action(show_result),width=24).pack(pady=3)
        tk.Button(app,text='停止 Hermes 任务',command=lambda:action(tasks.cancel),width=24).pack(pady=3)
    refresh();app.mainloop()


def request_stop():
    STATE.mkdir(parents=True,exist_ok=True)
    (STATE/'stop.request').write_text('stop',encoding='ascii')
    return dict(status='daily_stop_requested')


def main(argv=None):
    p=argparse.ArgumentParser(description='磁流体音响日常语音')
    modes=p.add_mutually_exclusive_group(required=True)
    for name in ('check','run','start','status','stop','panel','ha-settings','fluid-modes','install-autostart','remove-autostart'):
        modes.add_argument('--'+name,action='store_true')
    p.add_argument('--config',default=str(data_root()/'gateway/voice.daily.local.json'))
    p.add_argument('--max-turns',type=int);p.add_argument('--max-seconds',type=int)
    args=p.parse_args(argv)
    try:
        if args.max_turns is not None and args.max_turns<1 or args.max_seconds is not None and args.max_seconds<1:
            raise Rejected('DAILY_LIMIT_INVALID')
        if args.status:result=status()
        elif args.stop:result=request_stop()
        elif args.fluid_modes:
            from gateway.fluid_modes import run
            run();return 0
        else:
            config,plan=configuration(args.config)
            if args.check:
                personal='agent' in config
                result=dict(status='daily_offline_config_valid',adapter_id=config['adapter_id'],
                    device_id=plan['device_id'],credentials_read=False,state_created=False,network_requests=0,
                    fresh_wake_per_turn=not personal,max_turns_per_wake=5 if personal else 1,
                    followup_silence_ms=3000 if personal else None,history_idle_seconds=None if personal else 120,
                    history_max_pairs=None if personal else 6,
                    agent_backend='personal_hermes' if personal else 'isolated_text',
                    asr_per_turn=1,model_per_turn='native_personal_config' if personal else 1,
                    tools='native_personal_config' if personal else 'disabled',
                    history_policy='native_personal_session' if personal else 'recent_successful_pairs',
                    tts_per_turn=16,automatic_turn_retries=0,production_accepted=False)
            elif args.panel:panel(args.config);return 0
            elif args.ha_settings:
                import tkinter as tk
                from gateway.ha_integration_ui import open_window
                app=tk.Tk();app.withdraw();window=open_window(app,STATE,config)
                app.wait_window(window);app.destroy();return 0
            elif args.install_autostart or args.remove_autostart:
                result=login_shortcut(args.config,remove=args.remove_autostart)
            elif args.start:result=launch(args.config)
            else:
                pinned_mqtt();XunfeiASR(plan['asr']).credentials()
                personal=config.get('agent');runtime=None;key=None
                if not personal:
                    runtime=NativeHermes(ROOT/'.agent-runtime/hermes-source',
                        str(Path.home()/'AppData/Local/hermes/hermes-agent/venv/Scripts/python.exe'),model=MODEL)
                    key=credential('FERRO_ASSISTANT_API_KEY','https://api.deepseek.com/chat/completions')
                result=DailyVoice(plan,config['adapter_id'],STATE,runtime,key,personal_hermes=personal).run(
                    max_turns=args.max_turns,max_seconds=args.max_seconds)
                key=None
        if sys.stdout:print(json.dumps(result,ensure_ascii=False))
        return 0
    except (Exception,KeyboardInterrupt) as error:
        code=error.code if isinstance(error,AgentError) else str(error) if isinstance(error,Rejected) else 'DAILY_LAUNCH_FAILED'
        if args.run and code!='DAILY_ALREADY_RUNNING':
            STATE.mkdir(parents=True,exist_ok=True)
            # Service failures already published a more precise terminal state.
            current=status()
            if current.get('phase')!='blocked':
                (STATE/'status.json').write_bytes(encoded(dict(phase='blocked',error=code,
                    updated_unix_ms=int(time.time()*1000),production_accepted=False)))
        if sys.stdout:print(json.dumps(dict(status='daily_not_started',error=code),ensure_ascii=False))
        return 2


if __name__=='__main__':raise SystemExit(main())
