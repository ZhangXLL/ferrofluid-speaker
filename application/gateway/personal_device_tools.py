"""Installed Hermes schemas and trusted, current-lease project device adapter."""
import secrets
import time
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

from .agent_adapter import AgentError,Scope
from .agent_bridge import DeviceBridge,HostTurn
from .agent_tools import tool_definitions as execution_tools
from .core import Policy,Rejected,validate_session,Ledger,canonical
from .dialog import Dialog,DialogClient,DialogCommandTransport,clean,expect_library
from .personal_hermes import write_json


LIBRARY='ferrofluid_ir_library'


def tool_definitions():
    return execution_tools()+[dict(type='function',function=dict(name=LIBRARY,
        description='查询音响原红外库，或按用户自然语言学习、保存、恢复一个实体遥控按键。operation: directory查目录，learn开始学习，review检查上次学习实际状态，save保存并绑定，cancel放弃本次未完成学习。结果未知、过期或重启后先review，再等待新一段明确保存授权；cancel可直接查询并清除未完成采集，绝不删除已保存遥控。用户说检查上次学习、重新确认、放弃这次学习、清除失败学习等均可处理，不要求固定口令，不要求电脑核对。learn的name必须是用户本段实际说出的名称；缺名称先用语音追问。采集完成后等待新一段语音明确保存或取消。保存不发送红外，不自动补发未知动作。',
        parameters=dict(type='object',properties=dict(operation=dict(type='string',enum=['directory','learn','review','save','cancel']),
            name=dict(type='string',maxLength=24)),required=['operation'],additionalProperties=False)))]


class BoundDialogClient(DialogClient):
    def __init__(self,device,lease,snapshot):
        self.device,self.lease,self.snapshot=device,lease,snapshot
        self.session_id,self.capture_id=lease.session_id,lease.capture_id
        self.clock,self.sleep=time.monotonic,time.sleep
        self.posts=0
        self.last_state=None

    def _http(self,path,body=None,private=True):
        if path not in ('/api/dialog','/api/dialog/status','/api/status'):raise Rejected('bound_dialog_path')
        result=self.device._call('device',self.device._lease_scope(self.lease),self.snapshot,
            deadline=self.lease.deadline,device=body)
        if result.get('status')=='rejected':raise Rejected(result.get('reason','bound_dialog_rejected'))
        if isinstance(result.get('mqtt'),dict):
            result['mqtt']=dict(result['mqtt'],device_id=self.snapshot.device_id)
        self.last_state=result
        return result


class PersonalDeviceTurn:
    def __init__(self,device,snapshot,wake,lease,epoch,text,stop,current,*,ledger_path,task_root,learn=None,policy=None,bridge=None):
        self.device,self.snapshot,self.wake,self.lease=device,snapshot,wake,lease
        self.text,self.stop,self.current=text,stop,current
        self.task_root=Path(task_root);self.learn=learn or self.learning
        self.ledger_path=ledger_path;self.pending_path=self.task_root/'pending-ir.json'
        self.clock,self.sleep=time.monotonic,time.sleep
        self.emit=lambda item:None
        self.client=BoundDialogClient(device,lease,snapshot)
        self.bridge=bridge or DeviceBridge(ledger_path);self.run_id='personal_'+wake.wake_id+'_t'+str(lease.turn)
        self.scope=Scope(wake.device_id,wake.host_id,'ferrofluid-local','anonymous',wake.wake_id,'turn_'+str(lease.turn),epoch)
        if policy is None:
            from .assistant import load_policy
            from .local_settings import tool_config_path
            path=tool_config_path()
            policy=load_policy(path)[1]
            if path.name=='config.example.json':
                policy=Policy([policy.devices['speaker']])
        self.policy=policy
        self.bound=False;self.closed=False;self.library_used=False;self.results={};self.task_id=None
        self.local_batch=False;self.local_authority=None
        self.diagnostic=dict(device_actions=0,library_operations=0,authority_reads=0,stage='available')

    def _current(self):
        if self.closed or self.stop.is_set() or not self.current() or time.monotonic()>=self.lease.deadline:
            raise AgentError('device_turn_closed_or_expired','bridge')

    @contextmanager
    def local_commands(self):
        self.local_batch=True
        try:yield
        finally:self.local_batch=False;self.local_authority=None

    def authority(self,*,refresh=False):
        self._current()
        if self.local_batch and self.local_authority is not None and not refresh:return self.local_authority
        records=Dialog.directory(self)
        self.diagnostic['authority_reads']+=1
        state=self.client.last_state
        if state['capture_id']!=self.lease.capture_id or state['turn']!=self.lease.turn:
            raise AgentError('device_capture_changed','bridge')
        mqtt=state['mqtt'];validate_session(mqtt,int(time.time()*1000))
        value=dict(base_policy=self.policy,records=records,mqtt=mqtt,
            dialog_session=self.lease.session_id,capture=self.lease.capture_id,turn=self.lease.turn,
            owner_epoch=self.scope.owner_epoch,owner='cloud',active=state['active'],
            playback_guard=state['playback_guard'],capture_consumed=True,endpoint_revision=self.snapshot.key())
        if self.local_batch:self.local_authority=value
        return value

    def transport(self):
        if not self.local_batch:return DialogCommandTransport(self.client,self.wake.device_id)
        owner=self
        class LocalTransport(DialogCommandTransport):
            def prepare(self):
                # One fresh directory+owner+MQTT snapshot immediately before
                # dispatch. Intermediate proposal checks share this capture's
                # initial snapshot and cannot themselves send anything.
                return owner.authority(refresh=True)['mqtt']
        return LocalTransport(self.client,self.wake.device_id)

    def _bind(self):
        if not self.bound:
            turn=HostTurn(self.scope,self.lease.turn,self.text,'voice',self.lease.session_id,
                self.lease.capture_id,min(self.lease.deadline,time.monotonic()+55),execute=True)
            self.bridge.bind(self.run_id,turn,self.authority,
                transport_factory=self.transport)
            self.bound=True

    def call(self,name,arguments,call_id):
        signature=canonical(dict(name=name,arguments=arguments))
        if call_id in self.results:
            previous,result=self.results[call_id]
            if signature!=previous:return dict(status='rejected',reason='bridge_call_id_conflict',retryable=False)
            return dict(result,duplicate=True,action_count=0)
        try:
            self._current()
            if name==LIBRARY:
                if not isinstance(arguments,dict) or set(arguments)-{'operation','name'}:
                    raise Rejected('ir_library_arguments')
                if arguments.get('operation')=='directory':
                    result=dict(status='ok',records=Dialog.directory(self),physical_state='unknown')
                elif arguments.get('operation') in ('learn','review','save','cancel') and not self.library_used:
                    self._bind();self.library_used=True
                    if self.bridge.bindings[self.run_id].attempted:raise Rejected('capture_already_executed')
                    result=self.learn(arguments)
                    self.diagnostic['library_operations']+=1
                else:raise Rejected('ir_library_operation_used_or_invalid')
            else:
                if self.library_used:raise Rejected('learning_capture_not_execution_permission')
                self._bind()
                result=self.bridge.call(self.bridge.token,self.run_id,call_id,name,arguments)
                self.diagnostic['device_actions']+=result.get('action_count',0)
            self.results[call_id]=signature,result
            return result
        except (AgentError,Rejected) as error:
            reason=getattr(error,'code',str(error))
            messages=dict(learning_confirmation_expired='这次红外采集已超过确认期限，未保存。请说“检查红外学习”，听取实际状态后再决定保存或放弃重学。',
                learning_independent_confirmation_required='还没有明确的保存确认，尚未保存。要保存还是取消这次学习？',
                learning_requires_explicit_voice_name='未开始学习。请告诉我你要新增的遥控按键名称。',
                learning_explicit_cancel_required='没有听到明确的取消要求，这次学习记录保持不变。',
                learning_name_limit='名称过长或包含空格、标点，请换一个简短名称。',
                learning_name_conflict='已经有这个名称了，请给新按键换一个名字。',
                learning_library_full='红外库已满，最多保存四条动态记录，本次没有开始学习。',
                learning_recovery_unavailable='这次还没查到红外板的实际状态，记录已保留，没有补发操作。连接恢复后说“检查红外学习”或“放弃这次学习”即可，不需要到电脑确认。',
                learning_recovery_metadata_required='设备尚未提供学习恢复信息，本次没有修改记录。需要更新音响的学习恢复固件。',
                learning_fresh_confirmation_required='已核对采集记录。请在这句播报结束后，再明确说“确认保存红外”；本段录音不会同时核对和保存。',
                learning_capture_failed='没有得到有效的红外采集。请说“放弃这次学习”后重学，或说“检查红外学习”查询，不需要电脑确认。',
                learning_capture_timeout_no_replay='本次学习没有及时得到采集结果，没有重试。请说“检查红外学习”，也可以说“放弃这次学习”后重学。',
                learning_result_unknown_or_failed='本次学习结果还未确认，没有重试。请说“检查红外学习”或“放弃这次学习”，可直接在音响上处理。',
                learning_pending_review_required='还有一条红外记录等待处理，请先确认保存或取消红外学习。',
                learning_pending_missing_unknown_or_rebooted='没有可确认的红外采集记录，请重新发起学习。')
            result=dict(status='rejected',reason=reason,retryable=False)
            if reason in messages:result['message']=messages[reason]
            self.results[call_id]=signature,result
            return result
        except OSError:
            if name!=LIBRARY:raise
            result=dict(status='unknown',reason='learning_transport_unknown',retryable=False,sent=False,
                message='这次没有收到设备确认，记录已保留，没有补发。连接恢复后说“检查红外学习”或“放弃这次学习”，不需要到电脑确认。')
            self.results[call_id]=signature,result
            return result

    def learning(self,arguments):
        import re
        from .dialog import name_value
        from .conversation_words import spoken_request,ir_confirmation
        operation=arguments['operation'];text=spoken_request(self.text)
        pending=json.loads(self.pending_path.read_text(encoding='utf-8')) if self.pending_path.exists() else None
        if operation=='review':return self.review_learning(pending)[0]
        if operation=='cancel' and not ir_confirmation(self.text,'cancel'):
            raise Rejected('learning_explicit_cancel_required')
        if pending and (pending['status']=='unknown' or pending['boot_id']!=self.wake.boot_id) and operation!='learn':
            review,pending=self.review_learning(pending)
            if operation!='cancel' or not pending or review['status'] not in ('awaiting_confirmation','learning','capture_lost'):
                return review
        if pending and pending['status']=='unknown':return self.review_learning(pending)[0]
        if operation=='learn':
            if not arguments.get('name'):
                return dict(status='needs_name',message='这个遥控按键叫什么名字？',sent=False)
            name=name_value(arguments['name'])
            if name not in text or re.search(r'不要|不用|不想|不需要|别|先不|暂不|什么意思|怎么|如何|举例|假如|如果|查询|查看|列出|解释|介绍',text):
                raise Rejected('learning_requires_explicit_voice_name')
            if pending and pending['boot_id']!=self.wake.boot_id:
                return self.review_learning(pending)[0]
            if pending:raise Rejected('learning_pending_review_required')
            records=Dialog.directory(self)
            if len(records)>=self.ir_capacity:raise Rejected('learning_library_full')
            name=Dialog.unique_name(self,name,records)
        else:
            if not pending or pending['status'] not in ('temporary','staged','learning','lost') or pending['boot_id']!=self.wake.boot_id:
                raise Rejected('learning_pending_missing_unknown_or_rebooted')
            if operation=='save' and pending.get('expires_unix_ms',0)<=int(time.time()*1000):raise Rejected('learning_confirmation_expired')
            if operation=='save' and pending.get('capture')==self.lease.capture_id:
                raise Rejected('learning_fresh_confirmation_required')
            if operation=='save' and not ir_confirmation(self.text,'save'):
                raise Rejected('learning_independent_confirmation_required')
            if operation=='cancel' and not ir_confirmation(self.text,'cancel'):
                raise Rejected('learning_explicit_cancel_required')
            name=pending['name']
        ledger=Ledger(self.ledger_path)
        key='voice-'+self.lease.capture_id;claimed=False
        try:
            if ledger.claim(key,hashlib.sha256(canonical(dict(operation=operation,name=name)).encode()).hexdigest()):
                raise Rejected('learning_capture_already_used')
            claimed=True
            self._current()
            if operation=='learn':
                # Use the original tracked speak before BEGIN's ten-second
                # receive window. No new media group consumes this capture.
                Dialog.speak(self,'请准备遥控器，播报结束两秒后，按一次遥控按键。',timeout=40)
                write_json(self.pending_path,dict(status='unknown',name=name,boot_id=self.wake.boot_id,operation='learn',
                    capture=self.lease.capture_id))
                begin=expect_library(self.client.call('learn'),state=1)
                tx=begin['tx'];end=time.monotonic()+10
                write_json(self.pending_path,dict(status='unknown',name=name,tx=tx,boot_id=self.wake.boot_id,
                    operation='learn',capture=self.lease.capture_id))
                record=None
                while time.monotonic()<end:
                    self._current()
                    record=expect_library(self.client.call('learn_status',tx=tx),tx=tx)
                    if record['library_state']==2:break
                    if record['library_state']!=1:raise Rejected('learning_capture_failed')
                    self.stop.wait(.5)
                if record is None or record['library_state']!=2:raise Rejected('learning_capture_timeout_no_replay')
                write_json(self.pending_path,dict(status='temporary',name=name,tx=tx,boot_id=self.wake.boot_id,
                    capture=self.lease.capture_id,expires_unix_ms=int(time.time()*1000)+300000))
                result=dict(status='awaiting_confirmation',name=name,tx=tx,
                    message='已采集，尚未保存。播报结束后请直接说“确认保存红外”或“取消红外学习”。',sent=False)
            else:
                record=self.learning_state(pending['tx'])
                state=record['library_state']
                if state==4:
                    return self.finish_learning(pending,record,'saved','设备已保存这条遥控，没有重复保存，也没有发送红外。')
                if operation=='save' and state not in (2,3):return self.review_learning(pending,record)[0]
                if operation=='cancel' and state not in (1,2,6):return self.review_learning(pending,record)[0]
                if state==3 and record.get('name')!=name:raise Rejected('learning_transaction_changed')
                if operation=='save' and state==2:Dialog.unique_name(self,name,Dialog.directory(self))
                write_json(self.pending_path,dict(pending,status='unknown',operation=operation))
                self._current()
                result=expect_library(self.client.call('commit' if operation=='save' else 'cancel',tx=pending['tx'],
                    **(dict(text=name,confirm=True) if operation=='save' else {})),
                    state=4 if operation=='save' else None,tx=pending['tx'])
                if operation=='cancel' and result.get('library_state')!=5:raise Rejected('learning_state')
                result=self.finish_learning(pending,result,'saved' if operation=='save' else 'cancelled',
                    '已保存，没有发送红外指令。' if operation=='save' else '已放弃这次学习，可以重新录入。原有遥控记录保留。')
            ledger.save(key,dict(status=result['status'],name=name,device_actions=0))
            return result
        except Exception:
            if claimed:ledger.save(key,dict(status='unknown',device_actions=0))
            raise
        finally:ledger.close()

    def learning_state(self,tx):
        record=self.client.call('learn_status',tx=tx)
        if (record.get('status') not in ('acknowledged','rejected') or record.get('error')!=0
                or record.get('tx')!=tx or record.get('library_error') not in (0,6,8,9)
                or record.get('library_state') not in range(8)
                or record['library_error']==6 and record['library_state'] not in (0,5,7)
                or record['library_error'] in (8,9) and record['library_state']!=6):
            raise Rejected('learning_recovery_unavailable')
        return record

    def finish_learning(self,pending,record,status,message):
        archive=self.task_root/('resolved-ir-'+secrets.token_hex(8)+'.json')
        write_json(archive,dict(status=status,pending=pending,evidence=record))
        self.pending_path.unlink()
        write_json(self.task_root.parent/'ha-catalog.request',dict(reason='learning_finished'))
        return dict(status=status,name=pending['name'],tx=record.get('tx'),sent=False,message=message)

    def review_learning(self,pending,record=None):
        if not pending:return dict(status='no_pending',sent=False,message='当前没有待处理的红外学习，可以直接新增遥控按键。'),None
        try:
            if record is None:
                tx=pending.get('tx')
                if tx is None:
                    info=expect_library(self.client.call('directory'))
                    tx=info.get('high_tx')
                    if type(tx) is not int or not 0<=tx<=0xffffffff:
                        raise Rejected('learning_recovery_metadata_required')
                    if not tx:
                        return self.finish_learning(pending,info,'cancelled','设备上没有开始过红外学习。已清除这次失败记录，可以重新学习。'),None
                record=self.learning_state(tx)
            state=record['library_state'];name=pending['name']
            if state in (0,5,7) or state in (3,4) and record.get('name')!=name:
                return self.finish_learning(pending,record,'cancelled','这次采集已不存在，失败记录已清除，可以重新学习。已保存的遥控保持不变。'),None
            if state==4:
                return self.finish_learning(pending,record,'saved','已核对，'+name+'已经保存并可使用，没有重复保存或发送红外。'),None
            pending=dict(pending,tx=record['tx'],boot_id=self.wake.boot_id,capture=self.lease.capture_id,
                status={1:'learning',2:'temporary',3:'staged',6:'lost'}[state],
                expires_unix_ms=int(time.time()*1000)+300000)
            write_json(self.pending_path,pending)
            if state in (2,3):
                message=('的采集还在，尚未保存。' if state==2 else '已入库，但还没有完成绑定。')
                return dict(status='awaiting_confirmation',name=name,tx=record['tx'],sent=False,
                    message='已核对，'+name+message+('播报结束后可说“确认保存红外”，或说“放弃这次学习”。' if state==2 else
                        '播报结束后说“确认保存红外”可完成绑定。这条已入库记录不会作为失败采集删除。')),pending
            return dict(status='learning' if state==1 else 'capture_lost',name=name,tx=record['tx'],sent=False,
                message=(name+'还在采集，请按一次实体遥控按键，之后说“检查红外学习”。' if state==1 else
                    name+'没有留下有效采集，不能直接保存。请说“放弃这次学习”，再重新学习。')),pending
        except (OSError,TimeoutError):
            raise Rejected('learning_recovery_unavailable')

    def close(self):
        if self.closed:return
        self.closed=True
        if self.bound:
            binding=self.bridge.bindings[self.run_id]
            self.bridge.finish(self.run_id,completed=not binding.uncertain and not self.stop.is_set() and self.current())
        if self.task_id:
            (self.task_root/'tasks'/self.task_id/'device-revoked').touch()
        self.diagnostic['stage']='closed'
