"""Old-computer export dialog; importing is part of the installation wizard."""
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from .core import Rejected
from .computer_migration import export_computer


def run(root):
    window = tk.Tk()
    window.title('已有音响换电脑 · 导出迁移文件')
    window.geometry('640x420')
    page = ttk.Frame(window, padding=24); page.pack(fill='both', expand=True)
    ttk.Label(page, text='把这台音响迁移到新电脑', font=('Microsoft YaHei UI', 17, 'bold')).pack(anchor='w')
    ttk.Label(page, text='导出会安全停止本机语音服务。新电脑导入后沿用音响身份、红外记录和语音凭据。\nHermes 的模型、人格和记忆请使用 Hermes 自己的迁移方式；这里不会复制它们。\n迁移完成后请保持原电脑的语音服务停止，关闭原电脑的登录自启。',
              wraplength=580, justify='left').pack(anchor='w', pady=18)
    password = tk.StringVar(); repeated = tk.StringVar()
    for label, variable in [('迁移密码（至少12位）', password), ('再次输入密码', repeated)]:
        ttk.Label(page, text=label).pack(anchor='w')
        ttk.Entry(page, textvariable=variable, show='●', width=60).pack(fill='x', pady=5)
    status = tk.StringVar(value='密码只用于此迁移文件。请通过另一种方式告知新电脑使用者。')
    ttk.Label(page, textvariable=status, wraplength=580).pack(fill='x', pady=12)
    pending = queue.Queue(); busy = False

    def export():
        nonlocal busy
        if password.get() != repeated.get() or len(password.get()) < 12:
            status.set('两次密码须一致且至少12位。'); return
        destination = filedialog.asksaveasfilename(parent=window, title='保存加密迁移文件',
            defaultextension='.fftransfer', filetypes=[('音响加密迁移文件', '*.fftransfer')])
        if not destination: return
        secret = password.get(); busy = True; button.configure(state='disabled')
        status.set('正在停止服务、核对身份并加密导出，请等待…')
        def work():
            try: pending.put((True, export_computer(root, destination, secret)))
            except Exception as error:
                pending.put((False, str(error) if isinstance(error, (Rejected, ValueError)) else 'MIGRATION_EXPORT_FAILED'))
        threading.Thread(target=work, daemon=True).start()

    def poll():
        nonlocal busy
        try:
            ok, result = pending.get_nowait(); busy = False; button.configure(state='normal')
            password.set(''); repeated.set('')
            status.set('导出完成，原电脑服务已停止。把文件带到新电脑，在安装向导选择“已有音响换电脑”。'
                       if ok else '导出未完成 [' + result + ']。请先核对状态，原服务可能已停止。')
        except queue.Empty: pass
        window.after(100, poll)
    button = ttk.Button(page, text='停止本机服务并导出迁移文件', command=export); button.pack(anchor='w')
    window.protocol('WM_DELETE_WINDOW', lambda: status.set('正在导出，请等待完成。') if busy else window.destroy())
    window.after(100, poll); window.mainloop()
