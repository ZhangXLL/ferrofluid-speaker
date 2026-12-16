"""Current-user Tk onboarding; device writes require separate local actions."""
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import tkinter as tk
import webbrowser
from tkinter import ttk, filedialog, messagebox

from .core import Rejected
from .first_install import FirstInstall, install_bundle, install_shortcuts
from .personal_hermes import write_json


class InstallWizard:
    def __init__(self,window,*,root=None,bundle=None):
        self.window=window;self.root=Path(root) if root else None;self.bundle=Path(bundle) if bundle else None
        self.controller=FirstInstall(root) if root else None;self.pending=queue.Queue();self.busy=False;self.buttons=[]
        window.title('磁流体音响 · 首次安装向导');window.geometry('900x740');window.minsize(820,680)
        style=ttk.Style();style.configure('Title.TLabel',font=('Microsoft YaHei UI',19,'bold'))
        style.configure('TButton',padding=(12,7));style.configure('TNotebook.Tab',padding=(8,8))
        head=ttk.Frame(window,padding=(24,18));head.pack(fill='x')
        ttk.Label(head,text='从开箱到第一次使用',style='Title.TLabel').pack(anchor='w')
        self.step_text=tk.StringVar(value='')
        ttk.Label(head,textvariable=self.step_text).pack(anchor='w',pady=(7,0))
        ttk.Button(head,text='查看整机开箱指南 / 常见问题',command=open_guide).pack(anchor='e')
        self.tabs=ttk.Notebook(window);self.tabs.pack(fill='both',expand=True,padx=24)
        self.pages=[]
        for name in ('1 安装','2 Hermes','3 语音与配网','4 配对','5 开始使用','6 HA（可选）','7 模式（可选）'):
            holder=ttk.Frame(self.tabs);self.tabs.add(holder,text=name)
            canvas=tk.Canvas(holder,highlightthickness=0);scroll=ttk.Scrollbar(holder,orient='vertical',command=canvas.yview)
            scroll.pack(side='right',fill='y');canvas.pack(side='left',fill='both',expand=True);canvas.configure(yscrollcommand=scroll.set)
            f=ttk.Frame(canvas,padding=20);item=canvas.create_window((0,0),window=f,anchor='nw')
            f.bind('<Configure>',lambda e,c=canvas:c.configure(scrollregion=c.bbox('all')))
            canvas.bind('<Configure>',lambda e,c=canvas,i=item:c.itemconfigure(i,width=e.width))
            self.pages.append(f)
        self.vars={};self.status=tk.StringVar(value='先完成前五步，再按需接入 HA 与红外。可以关闭后继续。')
        self.install_page();self.hermes_page();self.voice_page();self.pair_page();self.acceptance_page();self.ha_page()
        self.text(self.pages[6],'让电脑与音响连接同一网络，日常服务就绪后打开模式网页。拖动占空比和节奏滑块，选择固定、随机、平滑或脉冲模式。运行环境由本安装包提供，无需 ESP-IDF 或开发目录。')
        self.button(self.pages[6],'打开磁流体模式网页',lambda:self.job('打开磁流体模式',lambda:self.command('--fluid-modes')))
        nav=ttk.Frame(window,padding=(24,8));nav.pack(fill='x')
        self.previous=ttk.Button(nav,text='上一步',command=lambda:self.navigate(-1));self.previous.pack(side='left')
        self.next=ttk.Button(nav,text='下一步',command=lambda:self.navigate(1));self.next.pack(side='right')
        self.buttons.extend((self.previous,self.next))
        self.tabs.bind('<<NotebookTabChanged>>',self.update_step)
        ttk.Label(window,textvariable=self.status,wraplength=840,padding=(24,15)).pack(fill='x')
        window.protocol('WM_DELETE_WINDOW',self.close);window.after(100,self.poll)
        if self.controller:
            self.sync_hermes();self.tabs.select(1)
            self.route.set(self.controller.state.get('route','new'));self.route_changed()
        self.update_step()

    def update_step(self,*_):
        index=self.tabs.index(self.tabs.select())
        goals=('安装软件，不需要开发工具','准备自己的模型与账号','通过热点配置新音响，或导入已有音响',
               '核对设备编号并确认绑定','启动到ready，以后从日常管理使用','可选：接入自己的HA及遥控按键','可选：选择磁流体行为')
        self.step_text.set(f'第 {index+1} / 7 步 · '+goals[index])
        self.previous.configure(state='disabled' if index==0 or self.busy else 'normal')
        self.next.configure(state='disabled' if index==6 or self.busy else 'normal',text='下一步（可选功能）' if index==4 else '下一步')

    def navigate(self,direction):
        if self.busy:return
        index=self.tabs.index(self.tabs.select())
        if direction>0 and index==0 and not self.root:
            self.status.set('先点击“安装并继续”，安装完成后会自动进入第2步。');return
        target=index+direction
        if 0<=target<len(self.pages):self.tabs.select(target)

    def text(self,page,value):ttk.Label(page,text=value,wraplength=800,justify='left').pack(anchor='w',pady=(0,12))

    def field(self,page,label,key,value='',secret=False):
        frame=ttk.Frame(page);frame.pack(fill='x',pady=4)
        ttk.Label(frame,text=label,width=20).pack(side='left')
        v=tk.StringVar(value=value);self.vars[key]=v
        entry=ttk.Entry(frame,textvariable=v,show='●' if secret else '')
        entry.pack(side='left',fill='x',expand=True)
        return entry

    def button(self,page,label,action):
        b=ttk.Button(page,text=label,command=action);b.pack(anchor='w',pady=7);self.buttons.append(b);return b

    def job(self,label,work,done=None):
        if self.busy:return
        self.busy=True;self.status.set(label+'…')
        for b in self.buttons:b.configure(state='disabled')
        def run():
            try:self.pending.put((True,work(),done))
            except Exception as e:
                code=str(e) if isinstance(e,(Rejected,ValueError)) and str(e).replace('_','').isalnum() else 'INSTALL_OPERATION_FAILED'
                self.pending.put((False,code,None))
        threading.Thread(target=run,daemon=True).start()

    def poll(self):
        try:
            ok,result,done=self.pending.get_nowait();self.busy=False
            for b in self.buttons:b.configure(state='normal')
            if ok:
                self.status.set('本步已完成。请继续下一步。')
                if done:done(result)
            else:
                explanations=dict(INSTALL_BOUND_DEVICE_PRESERVED='设备已经绑定。请选择“已有音响换电脑”，导入原电脑导出的加密迁移文件。',
                    INSTALL_DEVICE_OTHER_SETUP_PRESERVED='设备已有另一份首次配置，已保留。请联系交付方核对，不要重复配对。',
                    NET_LOCAL_OPERATION_INVALID='设备固件不支持首次配置。请联系交付方提供出厂配置版固件。',
                    INSTALL_ALREADY_CONFIGURED='这份安装已经配置完成，请打开“日常语音管理”。',
                    INSTALL_DEVICE_WRITE_UNRESOLVED_QUERY_STATUS_FIRST='上次写入结果尚未核实。请重启设备，然后点击“只读识别”查询；不要重发。',
                    INSTALL_DEVICE_REBOOT_REQUIRED='请给音响断电重启，电脑重新连接音响热点后再识别。',
                    NET_SETUP_AP_UNREACHABLE='请在 Windows Wi-Fi 中连接机身标签上的 Ferrofluid 热点，保持连接（即使提示无 Internet），再重试只读识别。',
                    NET_SETUP_AP_SESSION_REQUIRED='热点会话已过期或固件不支持无线初始设置。重启音响重新连接热点；旧固件请联系交付方升级。',
                    MIGRATION_PASSWORD_OR_FILE_INVALID='迁移密码错误或文件已损坏，请核对原文件和密码。',
                    INSTALL_HERMES_DEPENDENCIES_MISSING='Hermes 导入失败，请检查所选解释器及 Hermes 安装。')
                message=explanations.get(result,'本步未完成。请核对输入或查看随包“首次使用说明”。结果未知时先核对状态，不重复操作。')
                self.status.set(message+' ['+result+']')
                messagebox.showerror('需要处理',message+'\n\n错误码：'+result,parent=self.window)
        except queue.Empty:pass
        self.update_step()
        self.window.after(100,self.poll)

    def require(self):
        if not self.controller:raise Rejected('INSTALL_FIRST_STEP_REQUIRED')
        return self.controller

    def install_page(self):
        p=self.pages[0]
        self.text(p,'开箱先做两件事：①按机身标注接好随设备提供的电源，USB数据线不代替整机供电；②手机蓝牙连接“Ferrofluid Speaker”（若交付标签另有名称，以标签为准），低音量播放音乐。只听蓝牙音乐可以先到这里。')
        self.text(p,'安装运行环境、网关与管理入口。无需先安装 Python、Git、Mosquitto 或 ESP-IDF。建议保留默认目录，约需 2 GB 空间。')
        default=str(self.root or Path(os.environ['LOCALAPPDATA'])/'FerrofluidSpeaker/音响')
        self.field(p,'安装目录','root',default)
        self.button(p,'选择目录',lambda:self.choose('root'))
        self.button(p,'安装并继续',self.install)
        self.route=tk.StringVar(value=self.controller.state.get('route','new') if self.controller else 'new')
        ttk.Radiobutton(p,text='新音响 · 无线首次设置',variable=self.route,value='new',command=self.route_changed).pack(anchor='w',pady=6)
        ttk.Radiobutton(p,text='已有音响换电脑 · 导入迁移文件（免 USB）',variable=self.route,value='migration',command=self.route_changed).pack(anchor='w',pady=6)
        self.text(p,'换电脑：先在原电脑的日常语音管理中点击“已有音响换电脑（导出）”。新电脑先安装并配置自己的 Hermes，再在第3步导入迁移文件；不用重填音响的 Wi-Fi 或发音人。原电脑不可用时，请联系交付方恢复身份，不要恢复出厂。')

    def route_changed(self):
        if self.controller:self.controller.remember(route=self.route.get())
        if hasattr(self,'new_voice'):
            self.new_voice.pack_forget();self.transfer.pack_forget()
            (self.transfer if self.route.get()=='migration' else self.new_voice).pack(fill='x')


    def choose(self,key):
        value=filedialog.askdirectory(parent=self.window,initialdir=self.vars[key].get() or None)
        if value:self.vars[key].set(value)

    def install(self):
        target=Path(self.vars['root'].get()).resolve()
        def work():
            if target.drive.lower()!='c:':raise Rejected('INSTALL_CURRENT_C_USER_DIRECTORY_REQUIRED')
            if self.root:
                if target!=self.root:raise Rejected('INSTALL_USE_ORIGINAL_DIRECTORY')
                return target
            return install_bundle(self.bundle,target)
        def done(root):
            self.root=root
            state_path=root/'first-install.json'
            state=json.loads(state_path.read_bytes());state['route']=self.route.get();write_json(state_path,state)
            # All dependency imports occur in the installed process, after its descriptor is set.
            if not self.controller:
                subprocess.Popen([str(root/'runtime/python/pythonw.exe'),'-I','-B',str(root/'launch.py'),'--setup'],cwd=root)
                self.window.destroy()
            else:self.tabs.select(1)
        self.job('校验安装包并安装',work,done)

    def hermes_page(self):
        p=self.pages[1]
        self.text(p,'选择自己的 Hermes，或安装随包公共版本。模型、账号、人格、工具和授权均由原生 Hermes 设置界面管理。模型服务通常需要你自己的账号或 API Key。')
        self.text(p,'第一次使用：按顺序点击下方三个按钮。安装会自动填写目录，不用理解或手工选择 Python。Hermes 模型与讯飞识别/合成是分别配置的账号；账号和密钥均由你自己提供，云服务可能收费。')
        self.button(p,'① 安装随包 Hermes（推荐）',lambda:self.job('安装公共 Hermes',lambda:self.require().hermes_install(),lambda _:self.sync_hermes()))
        advanced=ttk.LabelFrame(p,text='已有 Hermes 的用户：手动选择路径',padding=8)
        self.advanced_hermes=tk.BooleanVar(value=False)
        ttk.Checkbutton(p,text='我已有 Hermes，显示高级路径选项',variable=self.advanced_hermes,
            command=lambda:advanced.pack(fill='x',pady=8) if self.advanced_hermes.get() else advanced.pack_forget()).pack(anchor='w')
        self.field(advanced,'Hermes 源码目录','source');self.field(advanced,'Hermes python.exe','python')
        self.field(advanced,'Hermes 用户目录','home');self.field(advanced,'工作目录','cwd')
        self.button(p,'② 打开原生 Hermes 设置',self.hermes_setup)
        self.button(p,'③ 验证并继续',self.hermes_validate)

    def sync_hermes(self):
        for k,v in self.controller.state.get('agent',{}).items():
            if k in self.vars:self.vars[k].set(v)

    def hermes_validate(self):
        values=[self.vars[k].get() for k in ('source','python','home','cwd')]
        self.job('验证 Hermes 原生环境',lambda:self.require().hermes_select(*values),lambda _:self.tabs.select(2))

    def hermes_setup(self):
        values={k:self.vars[k].get() for k in ('source','python','home','cwd')}
        def work():
            controller=self.require()
            if any(controller.state.get('agent',{}).get(k)!=v for k,v in values.items()):
                controller.hermes_select(*(values[k] for k in ('source','python','home','cwd')))
            return controller.hermes_setup()
        self.job('打开 Hermes 设置',work,
            lambda _:self.status.set('请在 Hermes 窗口配置模型与账号，完成后回到这里点击“验证并继续”。'))

    def voice_page(self):
        p=self.pages[2]
        self.network=ttk.Combobox(p,state='readonly');self.network.pack(fill='x',pady=4);self.interfaces=[]
        self.button(p,'刷新当前家庭网络网卡',self.networks)
        self.button(p,'记住家庭网卡（连接音响热点之前点击）',self.remember_home)
        self.transfer=ttk.Frame(p)
        self.text(self.transfer,'已有音响换电脑：电脑与音响保持在同一家庭网络，选择上方网卡。选择原电脑导出的 .fftransfer 文件并输入迁移密码。将保留设备绑定、发音人、识别凭据、红外库和历史账本；不写入音响，不重新配对。')
        self.field(self.transfer,'迁移文件','transfer_file')
        self.button(self.transfer,'选择加密迁移文件',self.choose_transfer)
        self.field(self.transfer,'迁移密码','transfer_password',secret=True)
        self.button(self.transfer,'导入并跳过设备配置与配对',self.import_transfer)
        self.new_voice=ttk.Frame(p)
        self.text(self.new_voice,'新音响无线设置：①电脑先连接家庭网络，记住上方家庭网卡。②音响上电后10分钟内，电脑连接机身标签上的 Ferrofluid 热点，密码见标签；提示无 Internet 时仍保持连接。③点击只读识别，再填写自己的语音服务账号和2.4 GHz家庭 Wi-Fi。无需连接 USB。')
        self.port=tk.StringVar(value='speaker-ap')
        self.button(self.new_voice,'通过音响热点只读识别设备',lambda:self.job('识别热点上的音响',lambda:self.require().probe('speaker-ap'),
            lambda r:self.status.set('设备 '+r['device_id']+' · '+('已确认本次配置' if r['configured'] else '可进行首次配置'))))
        self.field(self.new_voice,'家庭2.4 GHz Wi-Fi','ssid');self.field(self.new_voice,'Wi-Fi 密码','wifi_password',secret=True)
        self.field(self.new_voice,'合成 APPID','tts_app_id',secret=True);self.field(self.new_voice,'合成 APIKey','tts_api_key',secret=True)
        self.field(self.new_voice,'合成 APISecret','tts_api_secret',secret=True);self.field(self.new_voice,'发音人','tts_voice','xiaoyan')
        self.field(self.new_voice,'识别 APPID','asr_app_id',secret=True);self.field(self.new_voice,'识别 APIKey','asr_api_key',secret=True)
        self.field(self.new_voice,'识别 APISecret','asr_api_secret',secret=True)
        self.button(self.new_voice,'通过热点写入未绑定音响',self.configure)
        self.route_changed()

    def remember_home(self):
        index=self.network.current()
        if index<0:self.status.set('先连接家庭网络，刷新并选择当前网卡。');return
        selected=self.interfaces[index]
        self.job('保存家庭网卡',lambda:self.require().select_home(selected),
            lambda _:self.status.set('家庭网卡已记住。新音响可切到机身热点；换电脑可直接导入。'))

    def choose_transfer(self):
        path=filedialog.askopenfilename(parent=self.window,filetypes=[('音响加密迁移文件','*.fftransfer')])
        if path:self.vars['transfer_file'].set(path)

    def import_transfer(self):
        index=self.network.current()
        if index<0:self.status.set('请连接家庭网络并选择上方网卡。');return
        selected=self.interfaces[index];path=self.vars['transfer_file'].get();password=self.vars['transfer_password'].get()
        def done(_):
            self.vars['transfer_password'].set('');self.tabs.select(4)
            self.status.set('迁移完成：原设备身份与配置已保留。直接检查并启动服务；不要再次点击完成首次配置。请保持原电脑服务停止。')
        self.job('解密导入并核对设备身份',lambda:self.require().migrate_computer(path,password,selected),done)

    def home_selection(self):
        from .network_interfaces import LocalInterface
        from .network_discovery import Interface
        state=self.require().state
        if not state.get('interface_ip'):raise Rejected('INSTALL_HOME_NETWORK_REQUIRED')
        return LocalInterface(Interface(state['interface'],state['interface_ip'],state['interface_cidr']),state['adapter_id'],0)

    def configure(self):
        try:selected=self.home_selection()
        except Rejected:self.status.set('请先连接家庭网络并点击“记住家庭网卡”，再切到音响热点。');return
        values={k:v.get() for k,v in self.vars.items()}
        tts={k:values['tts_'+k] for k in ('app_id','api_key','api_secret','voice')}
        asr={k:values['asr_'+k] for k in ('app_id','api_key','api_secret')}
        def done(_):
            for k in ('wifi_password','tts_app_id','tts_api_key','tts_api_secret','asr_app_id','asr_api_key','asr_api_secret'):self.vars[k].set('')
            self.tabs.select(3);self.status.set('配置已写入。请给音响断电重启，电脑重新连接音响热点，然后准备配对。')
        self.job('通过热点写入首次配置',lambda:self.require().configure_device('speaker-ap',values['ssid'],values['wifi_password'],tts,asr,selected),done)

    def pair_page(self):
        p=self.pages[3]
        self.text(p,'新音响：写入后给音响断电重启，电脑重新连接音响热点（不是家庭 Wi-Fi）。点击准备配对，核对机身设备编号后单独确认。配对完成再让电脑连接回家庭 Wi-Fi。换电脑导入的用户会自动跳过本步。')
        self.text(p,'家庭网卡沿用第3步记住的选择，不要把音响热点网卡保存为家庭网卡。热点会在上电10分钟后关闭；过期时给音响断电重启再连接。')
        self.button(p,'准备配对',self.pair)
        self.review=tk.StringVar(value='尚未准备配对')
        ttk.Label(p,textvariable=self.review,wraplength=780).pack(anchor='w',pady=14)
        self.button(p,'确认绑定这台音响与本机',lambda:self.job('提交独立确认',lambda:self.require().confirm_pairing(),
            lambda _:self.tabs.select(4)))
        self.text(p,'配对确认窗口约 120 秒。失败或关闭后保留事务与身份；结果未知时不要重新开始或恢复出厂，请携带错误码联系交付方。')

    def networks(self):
        from .network_interfaces import local_interfaces
        self.interfaces=list(local_interfaces());self.network['values']=[i.label() for i in self.interfaces];self.network.set('')

    def pair(self):
        try:selected=self.home_selection()
        except Rejected:self.status.set('请先在第3步记住家庭网卡。');return
        def done(result):self.review.set('请核对设备编号：'+result['device_id']+'\n主机编号：'+result['host_id']+'\n核对无误后，点击下方独立确认按钮。')
        self.job('通过热点准备安全配对',lambda:self.require().prepare_pairing('speaker-ap',selected),done)

    def acceptance_page(self):
        p=self.pages[4]
        self.text(p,'完成配置后先做离线检查，再启动日常服务。显示“ready”只代表连接就绪；实际听音需要你完成下面的一轮新问答。')
        self.text(p,'新音响配对完成后，电脑先连接回家庭 Wi-Fi，再完成配置并启动。换电脑已导入的用户直接检查并启动。若家庭 IP 发生变化，回到第3步刷新并记住当前家庭网卡即可，不要重复写入设备。')
        self.button(p,'新音响：完成配置并创建管理入口',lambda:self.job('保存日常配置',lambda:self.require().finish(),
            lambda _:self.status.set('配置已保存，下一步检查并启动服务。')))
        self.button(p,'检查配置并启动服务',self.start)
        self.button(p,'查看真实连接状态',self.health)
        self.text(p,'听音验收：\n1. 说唤醒词，再问一个新问题，确认第一段完整。\n2. 直接追问一句，确认第二段完整。\n3. 保持安静，确认没有多余播报。\n4. 关闭向导，从开始菜单打开“日常语音管理”，验证停止与再次启动。')
        self.accepted=tk.BooleanVar(value=False)
        ttk.Checkbutton(p,text='我实际听到了两段完整回答，静音后没有多余播报',variable=self.accepted).pack(anchor='w',pady=10)
        self.button(p,'保存我的听音记录',self.save_acceptance)
        self.button(p,'打开日常语音管理',lambda:self.command('--panel'))
        self.text(p,'可选：在日常管理中启用登录自启、接入 Home Assistant。语音、红外、HA 和磁流体模式均通过网络使用，无需 USB。升级与回退保留用户数据，详情见随包说明。')

    def ha_page(self):
        p=self.pages[5]
        self.text(p,'可选：把音响中已学的遥控按键自动显示在你自己的 Home Assistant 中。HA 需先安装并创建你自己的账户。')
        self.text(p,'1. 先在第 5 步完成配置并启动服务。\n2. 打开下方配置窗口，填写 HA 地址与长期访问令牌。\n3. 选择随音响运行的本机 MQTT，或填写 HA 已有 MQTT 的地址与账号。\n4. 验证保存；新 HA 再点“配置 HA 的 MQTT”。\n5. 在日常管理的“手动录入红外设备”录入并保存遥控按键；后台自动发布 HA 按钮。')
        self.text(p,'HA 中打开 设置 → 设备与服务 → MQTT → 磁流体互联音响。按钮仅表示发一次遥控信号，不表示家电当前开关状态。电脑与日常服务须持续运行，HA 必须能访问电脑所选网卡。')
        def configure():
            path=self.root/'data/gateway/voice.daily.local.json' if self.root else None
            if not path or not path.exists():
                messagebox.showinfo('先完成配置','请先在第 5 步完成配置并启动服务。',parent=self.window);return
            self.command('--ha-settings')
        self.button(p,'配置 HA / MQTT / 红外按钮同步',configure)
        self.text(p,'验收：先核对已学按键名称和数量；对准家电后仅点击一个按钮一次，观察实物；改名与删除也应自动同步。断网时按钮不可用；恢复后不会补发断网期间的点击。详见随包说明。')

    def command(self,*args):
        if not self.root:raise Rejected('INSTALL_FIRST_STEP_REQUIRED')
        return subprocess.Popen([str(self.root/'runtime/python/pythonw.exe'),'-I','-B',str(self.root/'launch.py'),*args],cwd=self.root)

    def start(self):
        def work():
            r=subprocess.run([str(self.root/'runtime/python/python.exe'),'-I','-B',str(self.root/'launch.py'),'--check'],cwd=self.root,capture_output=True,timeout=40)
            if r.returncode:raise Rejected('INSTALL_OFFLINE_CHECK_FAILED')
            return self.command('--start')
        self.job('离线检查并启动',work,lambda _:self.status.set('已请求启动。点击“查看真实连接状态”，等待 ready 后再听音。'))

    def health(self):
        path=self.root/'data/.agent-runtime/daily-voice/status.json' if self.root else None
        if not path or not path.exists():self.status.set('服务尚未启动。');return
        from .daily_deployment import health
        self.job('查询连接与进程状态',lambda:health(self.root),lambda s:self.status.set(
            '连接状态：'+s['phase']+'；实时就绪：'+('是' if s['healthy'] else '否')+'；错误码：'+str(s.get('error') or '无')+'。请在实时就绪后进行听音验收。'))

    def save_acceptance(self):
        if not self.root or not self.accepted.get():self.status.set('请完成实际听音后再勾选。');return
        from .daily_deployment import health
        try:ready=health(self.root)['healthy']
        except (OSError,ValueError,KeyError):ready=False
        if not ready:self.status.set('服务当前尚未实时就绪，请先核对连接状态，再完成听音验收。');return
        write_json(self.root/'data/user-acceptance.json',dict(schema=1,source='user_observation',two_complete_answers=True,
            silent_end=True,clean_windows_tested=False,production_accepted=False))
        self.status.set('已记录本机用户听音结果；完整验收步骤见随包说明。')

    def close(self):
        if self.busy:self.status.set('当前步骤进行中，请等待结果后关闭，避免中断事务。');return
        if self.controller:self.controller.close()
        self.window.destroy()


def open_guide():
    webbrowser.open((Path(__file__).parent/'onboarding.html').resolve().as_uri())


def run(root=None,*,bundle=None):
    window=tk.Tk()
    if root and (Path(root)/'data/gateway/voice.daily.local.json').exists():
        subprocess.Popen([str(Path(root)/'runtime/python/pythonw.exe'),'-I','-B',str(Path(root)/'launch.py'),'--panel'],cwd=root)
        window.destroy();return
    InstallWizard(window,root=root,bundle=bundle);window.mainloop()
