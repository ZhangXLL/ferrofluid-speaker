"""Run from the extracted public bundle, using its new verifier for old installs."""
import json
import os
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import ttk,filedialog,messagebox


def main():
    bundle=Path(__file__).resolve().parent
    sys.path.insert(0,str(bundle/'application'))
    sys.path.insert(0,str(bundle))
    from hermes_dependency_repair import repair
    from gateway.daily_deployment import owned,activate,health,PackageError
    from gateway.first_install import verify_bundle
    app=tk.Tk();app.title('磁流体音响 · 升级已有安装');app.geometry('680x400')
    frame=ttk.Frame(app,padding=24);frame.pack(fill='both',expand=True)
    ttk.Label(frame,text='升级已有安装，保留自己的数据',font=('Microsoft YaHei UI',16,'bold')).pack(anchor='w')
    ttk.Label(frame,text='选择原安装目录（里面有 launch.py、runtime、app、data）。\n升级会等待当前语音结束、停止本应用、备份 data、切换新版本并确认健康。\n保留原 Hermes、配对身份和红外库；本步骤不刷设备固件。',wraplength=620).pack(anchor='w',pady=16)
    install_base=Path(os.environ['LOCALAPPDATA'])/'FerrofluidSpeaker'
    existing=[p for p in install_base.glob('*') if (p/'.ferrofluid-daily-install.json').is_file()
        and (p/'data/gateway/voice.daily.local.json').is_file()]
    chosen=tk.StringVar(value=str(existing[0] if len(existing)==1 else install_base/'音响'))
    ttk.Entry(frame,textvariable=chosen).pack(fill='x',pady=5)
    buttons=[];pending=queue.Queue();busy=False
    def browse():
        folder=filedialog.askdirectory(parent=app,title='选择原安装目录')
        if folder:chosen.set(folder)
    b=ttk.Button(frame,text='选择原安装目录',command=browse);b.pack(anchor='w',pady=5);buttons.append(b)
    status=tk.StringVar(value='首次安装请关闭本窗口，运行 Setup.cmd。')
    ttk.Label(frame,textvariable=status,wraplength=620).pack(anchor='w',pady=15)
    def start():
        nonlocal busy
        if busy:return
        try:
            root=owned(chosen.get())
            if not (root/'data/gateway/voice.daily.local.json').is_file():raise PackageError('configured_install_required')
        except Exception:
            messagebox.showerror('需要原安装目录','未找到已完成配置的本项目安装。请重新选择；不复制或覆盖原 data。',parent=app);return
        busy=True
        for button in buttons:button.configure(state='disabled')
        status.set('正在校验安装包、备份并升级，请保持网络与设备供电，等待结果。')
        def work():
            try:
                verify_bundle(bundle)
                os.environ['FERROFLUID_RUNTIME_CONFIG']=str(root/'runtime.json')
                repair(root,bundle,notify=lambda _:None)
                result=activate(bundle/'application',root,timeout=150)
                ready=health(root)
                pending.put((True,'升级已完成，当前状态：'+ready['phase']+'。请重新打开日常语音管理。'))
            except Exception as error:
                code=str(error) if isinstance(error,PackageError) else 'UPGRADE_FAILED'
                pending.put((False,'升级未完成 ['+code+']。原数据保留；请检查安装目录 last-upgrade.json 和日常管理状态，勿重新配对或清库。'))
        threading.Thread(target=work,daemon=True).start()
    b=ttk.Button(frame,text='升级这个已有安装',command=start);b.pack(anchor='w',pady=5);buttons.append(b)
    def poll():
        nonlocal busy
        try:
            ok,message=pending.get_nowait();busy=False;status.set(message)
            for button in buttons:button.configure(state='normal')
        except queue.Empty:pass
        app.after(200,poll)
    app.protocol('WM_DELETE_WINDOW',lambda:status.set('请等待升级完成后关闭。') if busy else app.destroy())
    poll();app.mainloop()


if __name__=='__main__':main()
