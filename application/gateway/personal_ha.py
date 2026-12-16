"""Personal Hermes HA setup, run with its own interpreter and secret store."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from urllib.parse import urlsplit


def enable_tools(config,save):
    from hermes_cli.tools_config import _get_platform_tools
    enabled=sorted(_get_platform_tools(config,'cli')|{'homeassistant'})
    config.setdefault('platform_toolsets',{})['cli']=enabled
    save(config)


def backup(home):
    destination=home/'backups'/('ferrofluid-ha-'+time.strftime('%Y%m%d-%H%M%S'))
    destination.mkdir(parents=True,exist_ok=False)
    for name in ('config.yaml','.env'):
        if (home/name).is_file():shutil.copy2(home/name,destination/name)


def main():
    p=argparse.ArgumentParser();p.add_argument('--source',required=True);p.add_argument('--home',required=True)
    p.add_argument('--url',default='http://127.0.0.1:18080');p.add_argument('--enable-only',action='store_true')
    p.add_argument('--probe',action='store_true');p.add_argument('--save-stdin',action='store_true');args=p.parse_args()
    os.environ['HERMES_HOME']=args.home
    sys.path.insert(0,args.source)
    from hermes_cli.config import load_config,save_config,save_env_value_secure,load_env
    for key,value in load_env().items():os.environ.setdefault(key,value)
    import tools.homeassistant_tool as ha
    if args.save_stdin:
        value=json.loads(sys.stdin.buffer.read(16385))
        address=value['url'].rstrip('/');secret=value['token'];parsed=urlsplit(address)
        if (set(value)!={'url','token'} or parsed.scheme not in ('http','https') or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment or not secret):
            raise ValueError('HA_INPUT_INVALID')
        ha._HASS_URL,ha._HASS_TOKEN=address,secret
        result=json.loads(ha._handle_list_entities({}))
        if 'error' in result:raise ValueError('HA_VERIFY_FAILED')
        backup(Path(args.home))
        save_env_value_secure('HASS_URL',address);save_env_value_secure('HASS_TOKEN',secret)
        enable_tools(load_config(),save_config)
        print(json.dumps(dict(status='connected',device_actions=0)));return
    if args.enable_only:
        config=load_config();backup(Path(args.home));enable_tools(config,save_config)
        save_env_value_secure('HASS_URL',args.url.rstrip('/'))
        print(json.dumps(dict(status='ha_tools_enabled',token_present=bool(ha._get_config()[1]))));return
    if args.probe:
        result=json.loads(ha._handle_list_entities({})) if ha._check_ha_available() else dict(error='ha_credentials_missing')
        print(json.dumps(result,ensure_ascii=False));return
    import tkinter as tk
    from tkinter import messagebox
    app=tk.Tk();app.title('连接 Home Assistant · 使用个人 Hermes');app.geometry('540x330')
    tk.Label(app,text='Home Assistant 地址').pack(pady=(18,3))
    url=tk.Entry(app,width=62);url.pack();url.insert(0,ha._get_config()[0] or args.url)
    tk.Label(app,text='长期访问令牌（隐藏输入；留空可使用已保存的令牌）').pack(pady=(14,3))
    token=tk.Entry(app,width=62,show='*');token.pack()
    tk.Label(app,text='在 HA 用户资料 → 安全 → 长期访问令牌 中创建。\n只读验证成功后保存到 Hermes；不会发设备控制命令。',justify='left').pack(pady=12)
    status=tk.StringVar();tk.Label(app,textvariable=status,wraplength=500).pack()
    def connect():
        address=url.get().strip().rstrip('/');secret=token.get().strip() or ha._get_config()[1]
        parsed=urlsplit(address)
        if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            messagebox.showerror('地址不正确','请输入完整的 HA 访问地址。');return
        if not secret:messagebox.showinfo('需要令牌','请在隐藏输入框中填写 HA 长期访问令牌。');return
        button.configure(state='disabled');status.set('正在使用 Hermes 原生工具查询设备……')
        def work():
            stage='connect'
            try:
                ha._HASS_URL,ha._HASS_TOKEN=address,secret
                reply=json.loads(ha._handle_list_entities({}))
                if 'error' in reply:raise RuntimeError()
                result=reply['result']
                stage='save'
                backup(Path(args.home))
                save_env_value_secure('HASS_URL',address);save_env_value_secure('HASS_TOKEN',secret)
                enable_tools(load_config(),save_config)
                output=dict(status='connected',entity_count=result['count'],entity_ids=[e['entity_id'] for e in result['entities']],
                    checked_unix_ms=int(time.time()*1000),device_actions=0)
                sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
                from gateway.runtime_paths import runtime_root
                evidence=runtime_root()/'daily-voice/ha-status.json'
                evidence.parent.mkdir(parents=True,exist_ok=True)
                evidence.write_text(json.dumps(output,ensure_ascii=False),encoding='utf-8')
                app.after(0,lambda:status.set('已连接，发现 '+str(result['count'])+' 个实体。令牌已安全保存，下一次语音会自动加载 HA 工具。'))
                app.after(0,lambda:token.delete(0,tk.END))
            except Exception:
                message=('连接未完成。请检查 HA 地址、令牌及服务是否已启动；未保存本次配置。' if stage=='connect' else
                    'HA 已连通，但配置保存或工具启用未完成。已保留配置备份；请再次验证，令牌无需发到聊天里。')
                app.after(0,lambda:status.set(message))
            finally:
                ha._HASS_URL=ha._HASS_TOKEN=''
                app.after(0,lambda:button.configure(state='normal'))
        threading.Thread(target=work,daemon=True).start()
    button=tk.Button(app,text='验证并保存',command=connect,width=22);button.pack(pady=10)
    if ha._get_config()[1]:app.after(150,connect)
    app.mainloop()


if __name__=='__main__':main()
