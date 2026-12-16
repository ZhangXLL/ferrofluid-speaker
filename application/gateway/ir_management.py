"""Desktop CRUD and explicit recovery for the bound infrared library."""
import json
from pathlib import Path
import secrets
import time

from .core import Rejected,strict_json
from .dialog import name_value
from .local_settings import tool_config_path
from .personal_hermes import write_json


def unique_config_name(name,target_id=0):
    value=strict_json(tool_config_path().read_bytes(),65536)
    target='ir_'+str(target_id)
    if any(row['target']!=target and name in (row['name'],*row['aliases']) for row in value['devices']):
        raise Rejected('MANUAL_IR_CONFIG_NAME_CONFLICT')


def missing_mappings(records):
    value=strict_json(tool_config_path().read_bytes(),65536)
    present={'ir_'+str(row['id']) for row in records}
    return [dict(id=int(row['target'][3:]),name=row['name'],revision=row['ir_revision'],
        crc=row['ir_crc'],missing=True) for row in value['devices']
        if row['target'].startswith('ir_') and row['target'] not in present]


def catalog(device):
    from .manual_ir import ManualIRDevice
    fresh=ManualIRDevice(device.controller,secrets.token_hex(16),'红外目录',wall=device.wall)
    try:return fresh.operation('prepare',lambda:False)['devices']
    finally:fresh.request('close')


def sync_config(old,new,folder):
    path=tool_config_path();value=strict_json(path.read_bytes(),65536)
    target='ir_'+str(old['id'])
    configured=next((row for row in value['devices'] if row['target']==target),None)
    if configured is None:return
    if new is not None and configured['ir_revision']==new['revision'] and configured['ir_crc']==new['crc'] and configured['name']==new['name']:return
    if configured['ir_revision']!=old['revision'] or configured['ir_crc']!=old['crc']:
        raise Rejected('MANUAL_IR_CONFIG_REVIEW_REQUIRED')
    write_json(folder/'tool-config-before.json',value)
    if new is None:value['devices'].remove(configured)
    else:
        configured['name']=new['name']
        configured['aliases']=[new['name'] if alias==old['name'] else alias for alias in configured['aliases']]
        configured['ir_revision']=new['revision']
    write_json(path,value)


def reconcile_config(records,journal,folder):
    if not journal.exists():return
    value=strict_json(journal.read_bytes(),4096);old=value['old']
    current=next((row for row in records if row['id']==old['id']),None)
    if value['action']=='delete' and current is None:
        sync_config(old,None,folder)
    elif (value['action']=='rename' and current and current['crc']==old['crc']
            and current['revision']==old['revision']+1 and current['name']==value['name']):
        sync_config(old,current,folder)
    elif current!=old:raise Rejected('MANUAL_IR_CONFIG_REVIEW_REQUIRED')
    write_json(folder/'resolved-management.json',value);journal.unlink()


def manage(device,action,pending_path,folder,progress,stopping):
    released=False
    pending=strict_json(pending_path.read_bytes(),4096) if pending_path.exists() else None
    if action in ('review','save','cancel'):
        if not pending:raise Rejected('MANUAL_IR_NO_PENDING')
        device.name=name_value(pending['name']);device.transaction=pending.get('tx',0)
    progress('preparing','正在读取音响红外目录和待处理状态，请等待。')
    before=device.operation('prepare',stopping)
    journal=pending_path.parent.parent/'ir-management-pending.json'
    reconcile_config(before['devices'],journal,folder)
    if action=='forget':
        old=next((row for row in missing_mappings(before['devices']) if row['id']==device.target_id
            and row['revision']==device.target_revision),None)
        if old is None or old['name']!=device.name:raise Rejected('MANUAL_IR_RECORD_CHANGED')
        if stopping():raise Rejected('MANUAL_IR_CANCELLED')
        sync_config(old,None,folder)
        records=before['devices'];message='已备份并移除这条失效的电脑映射，可以重新录入该名称；设备码库未改动。'
    elif action in ('rename','delete'):
        old=next((row for row in before['devices'] if row['id']==device.target_id
            and row['revision']==device.target_revision),None)
        if old is None:raise Rejected('MANUAL_IR_RECORD_CHANGED')
        if action=='rename':unique_config_name(device.name,old['id'])
        if action=='rename' and any(row['id']!=old['id'] and row['name']==device.name for row in before['devices']):
            raise Rejected('MANUAL_IR_NAME_CONFLICT')
        if stopping():raise Rejected('MANUAL_IR_CANCELLED')
        write_json(journal,dict(action=action,old=old,name=device.name))
        progress('saving','正在重命名所选记录并核验。' if action=='rename' else '正在删除所选记录并核验；不会发送红外。')
        device.operation(action,lambda:False)
        device.request('close');records=catalog(device);released=True
        if any(row not in records for row in before['devices'] if row!=old):raise Rejected('MANUAL_IR_DIRECTORY_CHANGED')
        reconcile_config(records,journal,folder)
        current=next((row for row in records if row['id']==old['id']),None)
        if (action=='delete' and current is not None) or (action=='rename' and
                (not current or current['name']!=device.name or current['revision']!=old['revision']+1)):
            raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
        message='重命名成功。' if action=='rename' else '已删除所选红外记录，其余记录保留。'
    elif action in ('review','save','cancel'):
        progress('checking','正在检查上次学习的实际结果，不会重新采集。')
        result=device.operation('review',stopping);state=result['library_state']
        pending.update(tx=result['tx']);write_json(pending_path,pending)
        if state in (0,5,7):
            message='本次临时学习已不存在，待处理记录已解除。'
            write_json(folder/'resolved-learning.json',dict(pending=pending,evidence=result));pending_path.unlink()
        elif state==4:
            if not any(row['id']==result['id'] and row['name']==pending['name'] for row in before['devices']):
                raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
            message='已核对：该按键已经保存，没有重复保存。'
            write_json(folder/'resolved-learning.json',dict(pending=pending,evidence=result));pending_path.unlink()
        elif action=='save' and state in (2,3):
            progress('saving','已确认保存，正在保存 / 完成绑定并核验。')
            result=device.operation('commit',lambda:False)
            if result['library_state']!=4:raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
            if not any(row['id']==result['id'] and row['name']==pending['name'] for row in result['devices']):
                raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
            write_json(folder/'resolved-learning.json',dict(pending=pending,evidence=result));pending_path.unlink()
            message='待处理学习已保存并绑定。'
        elif action=='cancel' and state in (1,2,6):
            progress('cancelling','正在放弃本次临时学习，已保存的设备保留。')
            result=device.operation('cancel',lambda:False)
            if result['library_state']!=5:raise Rejected('MANUAL_IR_RESULT_UNKNOWN')
            write_json(folder/'resolved-learning.json',dict(pending=pending,evidence=result));pending_path.unlink()
            message='本次临时学习已放弃，可以重新新增。'
        elif action=='save':raise Rejected('MANUAL_IR_NO_VALID_CAPTURE')
        else:
            message={1:'仍在采集，可等待后再检查，或放弃本次学习。',2:'已采到临时信号，请点击“保存待处理”或“放弃待处理”。',
                3:'已入库但尚未绑定；请点击“保存待处理”完成绑定，不能作为临时采集丢弃。',
                6:'没有有效采集（可能超时或不兼容的长码 / 多帧），请点击“放弃待处理”解除后再新增。'}[state]
        device.request('close');records=catalog(device);released=True
    else:
        records=before['devices'];message='红外目录已刷新。'
    if not released:device.request('close')
    missing=missing_mappings(records)
    if missing:message+=f' 有 {len(missing)} 条电脑映射在设备中没有信号，请选择后清理或核对设备。'
    progress('saved',message,devices=records,missing_mappings=missing,capacity=before.get('capacity',4),pending_learning=(strict_json(pending_path.read_bytes(),4096)
        if pending_path.exists() else None))
    return dict(devices=records)


def open_manager(parent,state_root):
    import tkinter as tk
    from tkinter import ttk,simpledialog,messagebox
    from .manual_ir import open_window
    root=Path(state_root);window=tk.Toplevel(parent);window.title('红外设备管理');window.geometry('740x600')
    window.minsize(700,560)
    frame=ttk.Frame(window,padding=18);frame.pack(fill='both',expand=True)
    ttk.Label(frame,text='红外设备管理',font=('Microsoft YaHei UI',16,'bold')).pack(anchor='w')
    ttk.Label(frame,text='查看、添加、重命名或删除遥控按键；录入不会发送控制信号。').pack(anchor='w',pady=8)
    capacity_text=tk.StringVar(value='容量：刷新后读取音响实际容量')
    ttk.Label(frame,textvariable=capacity_text).pack(anchor='w',pady=(0,8))
    tree=ttk.Treeview(frame,columns=('name','state'),show='headings',height=7,selectmode='browse')
    tree.heading('name',text='设备 / 按键名称');tree.heading('state',text='状态')
    tree.column('name',width=430);tree.column('state',width=170);tree.pack(fill='x')
    info=tk.StringVar(value='点击“刷新列表”读取设备，原记录保留。')
    ttk.Label(frame,textvariable=info,wraplength=665,justify='left').pack(anchor='w',pady=10)
    log=tk.Text(frame,height=5,wrap='word',state='disabled');log.pack(fill='both',expand=True,pady=8)
    rows={};folder=None;active=False;shown=0;buttons=[];enrollment=None;submitted_at=0
    def request(action,name='红外目录',record=None):
        nonlocal folder,active,shown,submitted_at
        if active:return
        try:
            state=json.loads((root/'status.json').read_bytes())
            if state.get('phase')!='ready' or int(time.time()*1000)-state['updated_unix_ms']>10000:
                raise Rejected('请等待日常语音显示“已就绪”后再操作。')
            session=secrets.token_hex(16);folder=root/'manual-ir'/session;folder.mkdir(parents=True)
            submitted_at=int(time.time()*1000)
            write_json(folder/'request.json',dict(schema=1,session=session,name=name_value(name),action=action,
                target_id=record['id'] if record else 0,target_revision=record['revision'] if record else 0,
                created_unix_ms=submitted_at))
            active=True;shown=0
            for button in buttons:button.configure(state='disabled')
            info.set('请求已提交，正在等待设备核对。请勿重复操作。')
        except Exception as error:messagebox.showinfo('尚未执行',str(error) if isinstance(error,Rejected) else '无法提交，请检查日常语音状态。',parent=window)
    def selected():
        choice=tree.selection()
        if not choice:messagebox.showinfo('请选择','请先选择一条红外记录。',parent=window);return None
        return rows[choice[0]]
    def add():
        nonlocal enrollment
        if enrollment is not None and enrollment.winfo_exists():enrollment.lift();return
        enrollment=open_window(window,root)
    def rename():
        row=selected()
        if row is None:return
        if row.get('missing'):messagebox.showinfo('设备缺少信号','这条记录仅在电脑上有名称映射，不能重命名设备信号。请核对设备，或先清理失效映射再录入。',parent=window);return
        name=simpledialog.askstring('重命名红外设备','填写新名称（最多约 8 个汉字）：',initialvalue=row['name'],parent=window)
        if name is not None:request('rename',name,row)
    def delete():
        row=selected()
        if row is not None and row.get('missing'):
            messagebox.showinfo('仅电脑映射','设备中没有这条信号。请使用“清理失效映射”，不会删除设备红外。',parent=window);return
        if row is not None and messagebox.askyesno('删除红外设备','确认删除“'+row['name']+'”？\n该按键的已保存信号将移除，需要重新录入才能恢复。',parent=window):
            request('delete',row['name'],row)
    def forget():
        row=selected()
        if row is None:return
        if not row.get('missing'):
            messagebox.showinfo('无需清理','所选记录在设备中存在，不属于失效的电脑映射。',parent=window);return
        if messagebox.askyesno('清理失效电脑映射','设备当前没有“'+row['name']+'”的红外信号。\n仅备份并移除电脑上的名称和语音引用，设备码库不改动。\n若换过板，请先确认连接了正确设备；清理后需重新录入。是否继续？',parent=window):
            request('forget',row['name'],row)
    def recover(action):
        try:pending=json.loads((root/'personal-hermes/pending-ir.json').read_bytes())
        except FileNotFoundError:messagebox.showinfo('待处理学习','当前没有待处理学习。',parent=window);return
        if action in ('save','cancel') and not messagebox.askyesno('确认处理',
                ('保存并绑定' if action=='save' else '放弃临时学习')+'“'+pending['name']+'”？',parent=window):return
        request(action,pending['name'])
    bar=ttk.Frame(frame);bar.pack(fill='x',pady=4)
    for title,command in [('刷新列表',lambda:request('directory')),('新增',add),('重命名',rename),('删除',delete)]:
        button=ttk.Button(bar,text=title,command=command);button.pack(side='left',padx=(0,8));buttons.append(button)
    recovery=ttk.Frame(frame);recovery.pack(fill='x',pady=6)
    for title,action in [('检查待处理学习','review'),('保存待处理','save'),('放弃待处理','cancel')]:
        button=ttk.Button(recovery,text=title,command=lambda a=action:recover(a));button.pack(side='left',padx=(0,8));buttons.append(button)
    button=ttk.Button(recovery,text='清理失效映射',command=forget);button.pack(side='left',padx=(0,8));buttons.append(button)
    def poll():
        nonlocal active,shown,rows
        if folder:
            try:value=json.loads((folder/'status.json').read_bytes())
            except FileNotFoundError:value=None
            if value:
                pending=value.get('pending_learning')
                info.set(value['message']+ ('\n待处理学习：'+pending['name']+'。可检查、保存或放弃。' if pending else ''))
                history=value.get('history',[])
                log.configure(state='normal')
                for line in history[shown:]:log.insert('end',line+'\n')
                shown=len(history);log.see('end');log.configure(state='disabled')
                if active and value['phase'] in ('saved','failed','cancelled'):
                    active=False
                    for button in buttons:button.configure(state='normal')
                    if 'devices' in value:
                        capacity=value.get('capacity',4)
                        missing=value.get('missing_mappings',[])
                        capacity_text.set(f'设备已保存 {len(value["devices"])} / {capacity} 条；仅电脑映射 {len(missing)} 条')
                        tree.delete(*tree.get_children());rows={str(r['id']):r for r in value['devices']+missing}
                        for key,row in rows.items():tree.insert('',tk.END,iid=key,values=(row['name'],
                            '仅电脑映射，需重新录入' if row.get('missing') else '可使用' if row['state']==4 else '待绑定'))
            elif active and int(time.time()*1000)-submitted_at>15000 and (folder/'request.json').exists():
                active=False;info.set('后台尚未接纳，请检查日常语音状态。本次过期请求不会自动执行。')
                for button in buttons:button.configure(state='normal')
        window.after(150,poll)
    def close():
        if active:messagebox.showinfo('正在处理','请等待当前操作结束，结果会显示在此窗口。',parent=window)
        else:window.destroy()
    window.protocol('WM_DELETE_WINDOW',close);poll();return window
