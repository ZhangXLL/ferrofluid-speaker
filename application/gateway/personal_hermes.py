"""Installed personal Hermes process boundary; no replacement tool executor."""
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import threading
import time

from .agent_adapter import AgentError
from .core import Rejected


VOICE_INSTRUCTION=('当前输入来自用户在自己音响上的语音，使用本 Hermes 配置中已有工具、技能及记忆完成请求。'
    '需要查询或操作时实际调用工具，以真实结果回答；不要声称未执行的操作已完成。'
    '最终回答使用自然中文，优先简短，适合音响播报；长内容保留在会话和文件中并说明位置。'
    '图片、视频、文件由电脑展示，音响只播报结果说明。需要澄清或权限时使用原生交互。'
    '语音转写若只是噪声、含糊语气音或无法理解的零碎内容，不猜测请求、不调用工具，简短回答“没听清，请再说一遍。”。有意义的短回答应结合上下文理解。'
    '音响设备与红外操作只使用 ferrofluid 工具；已有红外从实时目录读取，只有切换能力时不声称已开或已关。'
    '按日常中文理解红外学习意图，不要求用户背固定口令。比如“帮我添加一个红外遥控”“学一下风扇遥控器的开关键”“新增遥控，叫台灯白光”，均可表示新增学习。'
    '新红外学习用 ferrofluid_ir_library(operation=learn,name=用户给的名称)。只有用户确实要求新增或学习时才调用；询问方法、否定、假设和举例不代表要求执行。'
    '用户没有给名称时，直接用最终中文回答追问“这个遥控按键叫什么名字？”，等下一段语音，不使用电脑clarify弹窗。'
    '随后“叫风扇开关吧”“就叫台灯白光”等是对刚才命名问题的补充，要保留上下文，用用户本段实际说出的名称发起学习；不能自己编名字。'
    '按键名称是一个遥控按键，不是已知真实开关状态。引导用户准备实体遥控器，学习工具会播放按键时机提示。'
    '采集后等待下一段独立录音中的保存或取消意图；“保存吧”“可以，存下来”“就按这个名字保存”等明确保存表达可调用save，“取消这次学习”可调用cancel。'
    '只有“嗯”、含糊附和、沉默、询问“保存了吗”或否定都不算保存授权；不代用户确认、不自动保存。'
    '当前语音已支持恢复未完成红外学习，覆盖历史对话里的“必须电脑核对”。用户说检查上次学习、重新确认或结果未知时调用review，读取设备实际状态。'
    'review若发现有效采集会重新开放五分钟确认，播报名称后等待下一段独立语音再save；已经保存则只核对结果，不重复写入。'
    '“放弃这次学习”“清除失败的红外学习记录”等明确放弃意图调用cancel，工具先查询再取消未完成采集；不删除已保存遥控。放弃成功后用户可直接重新学习，无需电脑确认。'
    '若无有效采集，说明原因并让用户选择放弃重学；连接未恢复时保留记录，提示恢复后用语音再次检查，不编造成功、不自动重试。'
    '需要改名字、改已保存记录、接入HA实体等超出当前工具能力时如实说明，不用终端绕过设备桥。保存成功只代表入库并绑定，不能声称已发射或电器已改变状态。'
    'HA设备使用原生 ha_* 工具；先查实体和服务，操作后读取实际状态。不把发送成功当作实体状态已改变。'
    '如所需工具被延迟加载，使用原生tool_search、tool_describe和tool_call发现并调用，不用终端绕过音响设备桥。'
    '先前任务中结果未知的操作不要自动重新执行，需要先查询实际状态。')


def validate_settings(value):
    if (not isinstance(value,dict) or set(value)!={'kind','source','python','home','cwd'}
            or value['kind']!='personal_hermes'
            or any(not isinstance(value[k],str) or not Path(value[k]).is_absolute()
                for k in ('source','python','home','cwd'))):
        raise AgentError('personal_hermes_config_invalid','config')
    source,python,home,cwd=(Path(value[k]) for k in ('source','python','home','cwd'))
    if (not (source/'cli.py').is_file() or not (source/'hermes_cli/main.py').is_file()
            or not python.is_file() or not (home/'config.yaml').is_file() or not cwd.is_dir()):
        raise AgentError('personal_hermes_installation_missing','config')
    return value


def write_json(path,value):
    path=Path(path);temporary=path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
    # Windows readers can briefly deny replacement of an open status file.
    # Retry only the already-written rename, never the job or tool invocation.
    for attempt in range(8):
        try:os.replace(temporary,path);return
        except PermissionError:
            if attempt==7:raise
            time.sleep(.01*(attempt+1))


class PersonalHermes:
    def __init__(self,settings,state_root,*,notify=None):
        self.settings=validate_settings(settings);self.root=Path(state_root)
        self.root.mkdir(parents=True,exist_ok=True)
        self.session_path=self.root/'personal-session.json'
        self.pending_path=self.root/'interaction.json'
        self.response_path=self.root/'interaction-answer.json'
        self.used=False;self.session=None;self.last_result=None
        self.notify=notify or (lambda:None)
        if self.session_path.exists():
            saved=json.loads(self.session_path.read_text(encoding='utf-8'))
            if saved.get('home')==self.settings['home']:self.session=saved.get('session_id')

    def _session(self,value):
        self.session=value
        write_json(self.session_path,dict(home=self.settings['home'],session_id=value))

    def _interaction(self,item,stop,current,deadline):
        identity=secrets.token_hex(16)
        self.response_path.unlink(missing_ok=True)
        # The native agent can outlive a device lease; interaction remains local.
        expires=int((time.time()+min(300,deadline-time.monotonic()))*1000)
        write_json(self.pending_path,dict(item,id=identity,expires_unix_ms=expires))
        try:
            self.notify()
            while time.monotonic()<deadline and int(time.time()*1000)<expires and not stop.is_set() and current():
                if self.response_path.exists():
                    answer=json.loads(self.response_path.read_text(encoding='utf-8'))
                    if answer.get('id')==identity:return dict(answer=answer.get('answer'))
                stop.wait(.1)
            raise AgentError('personal_hermes_interaction_cancelled','agent',submitted='unknown')
        finally:
            self.pending_path.unlink(missing_ok=True);self.response_path.unlink(missing_ok=True)

    def run(self,text,stop,current,deadline,*,progress=None,device_tool=None):
        if self.used:raise AgentError('personal_hermes_turn_already_used','agent')
        self.used=True;progress=progress or (lambda item:None)
        began=time.monotonic();native_started=None
        if time.monotonic()>=deadline or stop.is_set() or not current():
            raise AgentError('personal_hermes_cancelled_or_expired','agent')
        settings=self.settings
        env=dict(os.environ,HERMES_HOME=settings['home'],HERMES_SESSION_SOURCE='ferrofluid_voice',
                 PYTHONIOENCODING='utf-8')
        command=[settings['python'],'-I','-B',str(Path(__file__).with_name('personal_hermes_worker.py'))]
        process=subprocess.Popen(command,cwd=settings['cwd'],env=env,stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,encoding='utf-8',bufsize=1,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        incoming=queue.Queue()
        def read():
            try:
                for line in process.stdout:
                    incoming.put(json.loads(line))
            except Exception:incoming.put(dict(kind='error',error='personal_hermes_protocol_invalid'))
            finally:incoming.put(None)
        threading.Thread(target=read,daemon=True).start()
        request=dict(source=settings['source'],log=str(self.root/'personal-worker.log'),text=text,
                     session_id=self.session,voice_instruction=VOICE_INSTRUCTION,
                     device_tools=device_tool is not None)
        if device_tool:
            from .personal_device_tools import tool_definitions
            request['device_definitions']=tool_definitions()
        result=None;error=None
        try:
            process.stdin.write(json.dumps(request,ensure_ascii=False)+'\n');process.stdin.flush()
            while time.monotonic()<deadline and not stop.is_set() and current():
                try:item=incoming.get(timeout=.1)
                except queue.Empty:continue
                if item is None:break
                kind=item.get('kind')
                if kind=='session':
                    native_started=time.monotonic()
                    self._session(item['session_id'])
                    write_json(self.root/'capabilities.json',item)
                    progress(item)
                elif kind=='interaction':
                    progress(dict(stage='waiting_user'))
                    response=self._interaction(item,stop,current,deadline)
                    process.stdin.write(json.dumps(response,ensure_ascii=False)+'\n');process.stdin.flush()
                    progress(dict(stage='agent'))
                elif kind=='device_tool':
                    response=device_tool(item['name'],item['arguments'],item['call_id'])
                    process.stdin.write(json.dumps(dict(answer=response),ensure_ascii=False)+'\n');process.stdin.flush()
                elif kind=='progress':progress(item)
                elif kind=='result':result=item;self._session(item['session_id'])
                elif kind=='error':error=item['error']
            else:raise AgentError('personal_hermes_cancelled_or_expired','agent',submitted='unknown')
            if process.wait(timeout=max(.1,min(10,deadline-time.monotonic())))!=0 or error or not result:
                raise AgentError(error or 'personal_hermes_result_unknown','agent',submitted='unknown')
            self.last_result=result
            result['timings']=dict(worker_total_ms=round((time.monotonic()-began)*1000),
                worker_startup_ms=round((native_started-began)*1000) if native_started is not None else None,
                native_turn_ms=round((time.monotonic()-native_started)*1000) if native_started is not None else None)
            return result
        finally:
            if process.poll() is None:
                # Only the process tree created for this turn; never personal CLI/gateway peers.
                if os.name=='nt':
                    subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'],
                        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),timeout=10)
                else:process.kill()
                process.wait(timeout=10)
            process.stdin.close();process.stdout.close()


class PersonalHermesTasks:
    def __init__(self,settings,state_root):
        self.settings=validate_settings(settings);self.root=Path(state_root)
        self.root.mkdir(parents=True,exist_ok=True)
        self.task_path=self.root/'current-task.json'

    def status(self):
        if not self.task_path.exists():return dict(phase='none')
        ref=json.loads(self.task_path.read_text(encoding='utf-8'))
        path=self.root/'tasks'/ref['task_id']
        try:
            try:state=json.loads((path/'status.json').read_text(encoding='utf-8'))
            except PermissionError:
                # Windows can briefly refuse an open while the writer replaces
                # this exact status file. Retry only this read, never a job.
                time.sleep(.02)
                state=json.loads((path/'status.json').read_text(encoding='utf-8'))
        except FileNotFoundError:state=dict(phase='starting',pid=ref['pid'],task_id=ref['task_id'])
        if state['phase'] in ('starting','running') and not process_running(ref['pid']):
            state.update(phase='interrupted',error='personal_hermes_job_interrupted')
        return dict(state,path=str(path))

    def submit(self,text,*,device_tools=False):
        state=self.status()
        if state['phase'] in ('starting','running'):return state
        task_id='task_'+secrets.token_hex(12);path=self.root/'tasks'/task_id;path.mkdir(parents=True)
        write_json(path/'request.json',dict(settings=self.settings,root=str(self.root),text=text,device_tools=device_tools))
        python=Path(sys.executable)
        if os.name=='nt' and python.with_name('pythonw.exe').is_file():python=python.with_name('pythonw.exe')
        with (path/'job.log').open('ab') as log:
            child=subprocess.Popen([str(python),'-B',str(Path(__file__).with_name('personal_hermes_job.py')),str(path/'request.json')],
                cwd=self.settings['cwd'],stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        threading.Thread(target=child.wait,daemon=True).start()
        write_json(self.task_path,dict(task_id=task_id,pid=child.pid))
        return self.status()

    def cancel(self):
        state=self.status()
        if state['phase'] in ('starting','running'):
            (Path(state['path'])/'cancel.request').write_text('cancel',encoding='ascii')
        return state

    def result(self,state):
        return json.loads((Path(state['path'])/'result.json').read_text(encoding='utf-8'))

    def service_device(self,state,handler):
        path=Path(state['path']);request=path/'device-request.json';response=path/'device-response.json'
        if not request.exists():return
        item=json.loads(request.read_text(encoding='utf-8'))
        if response.exists() and json.loads(response.read_text(encoding='utf-8')).get('id')==item['id']:return
        result=handler(item['name'],item['arguments'],item['id'])
        write_json(response,dict(id=item['id'],answer=result))


def process_running(pid):
    if os.name=='nt':
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.restype=wintypes.HANDLE
        handle=kernel.OpenProcess(0x100000,False,pid)
        if not handle:return False
        try:
            kernel.WaitForSingleObject.argtypes=[wintypes.HANDLE,wintypes.DWORD]
            return kernel.WaitForSingleObject(handle,0)==258
        finally:
            kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle(handle)
    try:os.kill(pid,0);return True
    except OSError:return False


def task_description(state):
    phase=state['phase']
    if phase=='failed':
        return dict(personal_hermes_model_connect_timeout='连接模型接口超时，请检查网络或代理',
            personal_hermes_model_connection_failed='无法连接模型接口，请检查网络或代理',
            personal_hermes_model_response_timeout='等待模型接口响应超时',
            personal_hermes_model_request_failed='模型接口请求失败，请查看记录').get(state.get('error'),'未完成，请查看记录')
    if phase!='running':
        return dict(starting='启动中',completed='已完成，可查看结果',cancelled='已停止',
            interrupted='进程中断，未自动重发').get(phase,phase)
    stage=state.get('stage','agent')
    label=dict(starting='正在启动原生 Hermes',agent='等待模型响应',model_wait='等待模型响应',
        model_connecting='正在连接模型接口',model_retry='模型请求失败，等待重试',model_generating='模型正在生成回答',
        tool='正在执行工具',waiting_user='等待你补充信息或确认',complete='正在保存结果').get(stage,'处理中')
    reason=state.get('reason')
    if reason and stage in ('model_connecting','model_retry'):
        label+='（'+dict(model_connect_timeout='上次连接超时',model_connection_failed='上次连接失败',
            model_response_timeout='上次响应超时',model_request_failed='上次请求失败').get(reason,'请求未成功')+'）'
    if stage=='model_retry' and state.get('attempt'):
        label+=f"，第 {state['attempt']}/{state['max_attempts']} 次"
    if state.get('started_unix_ms'):
        label+=' · 已用 '+str(max(0,(int(time.time()*1000)-state['started_unix_ms'])//1000))+' 秒'
    return label


class PersonalVoiceTurn:
    def __init__(self,asr,backend,*,device_factory=None,followup=False):
        self.asr,self.backend=asr,backend
        self.device_factory=device_factory
        self.followup=followup
        self.completed_history=None
        self.used=False
        self.diagnostic=dict(asr_calls=0,agent_calls=0,model_requests=None,tool_calls=None,
            stage='waiting_pcm',backend='personal_hermes',worker_exit_confirmed=None)

    def fresh(self):
        return PersonalVoiceTurn(self.asr,self.backend,device_factory=self.device_factory,followup=True)

    def run(self,wake,lease,epoch,pcm,stop,current):
        import asyncio
        from .network_voice_text import VoiceTextTurn
        from .asr import redact
        if self.used:raise AgentError('personal_hermes_turn_already_used','agent')
        self.used=True
        self.round_number=lease.turn
        self.diagnostic.update(stage='asr',asr_calls=1)
        device=None
        started=time.monotonic()
        try:
            try:text=asyncio.run(VoiceTextTurn._recognize(self,pcm,stop,min(lease.deadline,time.monotonic()+21)))
            except Rejected as error:
                if str(error)!='asr_empty':raise
                text=''
        finally:
            self.diagnostic.update(asr_transport=dict(self.asr.diagnostic),asr_ms=round((time.monotonic()-started)*1000))
        pcm[:]=b'\x00'*len(pcm)
        if stop.is_set() or not current():raise AgentError('personal_hermes_cancelled_or_expired','agent')
        self.diagnostic.update(stage='routing',transcript_redacted=redact(text))
        import re
        value=re.sub(r'[\W_]+','',text)
        if not value and self.followup:
            self.diagnostic.update(stage='complete',model_requests=0,tool_calls=0)
            return dict(followup_end=True,speech_required=False)
        if not value or re.fullmatch(r'[嗯啊呃额哦唔]+',value) or value in ('噪音','杂音','unk'):
            return dict(self._local_answer(wake,'没听清，请再说一遍。',speech=True),
                unrecognized_speech=True)
        started=time.monotonic()
        try:
            from .conversation_words import spoken_request,ACTION_LABEL,MUSIC_SHORT,local_command
            from .agent_tools import CAPABILITIES,REQUEST
            value=spoken_request(text)
            if self.device_factory:
                import re
                from .personal_device_tools import LIBRARY
                match=re.fullmatch(r'记录红外[，,]?命名为(.+)',value)
                library=(dict(operation='learn',name=match[1]) if match else
                    dict(operation='save') if value=='确认保存红外' else
                    dict(operation='cancel') if value in ('取消学习','取消红外学习','放弃这次学习','清除失败的红外学习记录','删除未成功的红外学习记录') else
                    dict(operation='review') if value in ('检查红外学习','检查上次学习','重新确认红外学习') else None)
                if library:
                    device=self.device_factory(wake,lease,epoch,text,stop,current)
                    result=device.call(LIBRARY,library,'local_library')
                    return self._local_answer(wake,result.get('message') or '本次红外操作未得到确认，没有自动重试。',result,speech=True)
            if value=='音乐':
                return self._local_answer(wake,'只听到“音乐”。请说“播放音乐”或“暂停音乐”等完整指令。')
            if self.device_factory and value in MUSIC_SHORT:
                device=self.device_factory(wake,lease,epoch,text,stop,current)
                with device.local_commands():
                    result=device.call(REQUEST,dict(target='speaker',action=MUSIC_SHORT[value]),'local_execute')
                spoken=result.get('message') or ('本次执行结果尚未确认，请先查看设备状态，不要重复操作。'
                    if result['status']=='unknown' else '本次指令未执行，请在电脑上查看错误信息。')
                return self._local_answer(wake,spoken,result)
            if self.device_factory and value.startswith(tuple(ACTION_LABEL.values())):
                device=self.device_factory(wake,lease,epoch,text,stop,current)
                with device.local_commands():
                    catalog=device.call(CAPABILITIES,{},'local_capabilities')
                    if catalog['status']!='ok':
                        return self._local_answer(wake,'本次未能读取音响能力，没有发送指令。',catalog)
                    command=local_command(text,catalog['capabilities']) if catalog['status']=='ok' else None
                    if command:
                        result=device.call(REQUEST,command,'local_execute')
                        spoken=result.get('message') or ('本次执行结果尚未确认，请先查看设备状态，不要重复操作。'
                            if result['status']=='unknown' else '本次指令未执行，请在电脑上查看错误信息。')
                        return self._local_answer(wake,spoken,result)
            self.diagnostic.update(stage='agent',agent_calls=1)
            state=self.backend.status()
            query_result=text.strip(' \t\r\n。！？,.!?') in (
                '查看任务结果','查询任务结果','查看任务进度','查询任务进度','查看任务状态','查询任务状态')
            retrieved=query_result and state['phase']=='completed'
            if retrieved:result=self.backend.result(state)
            else:
                if query_result:
                    return self._notice(wake,text,'任务仍在电脑上处理。请稍后唤醒说“查看任务结果”，也可以打开日常语音管理查看。'
                        if state['phase'] in ('starting','running') else '目前没有运行中的任务，可在日常语音管理查看上次任务记录。',state)
                if state['phase'] in ('starting','running'):
                    return self._notice(wake,text,'上一个任务仍在电脑上处理，本次问题尚未提交。请等完成后再提问，或在日常语音管理停止该任务。',state)
                if stop.is_set() or not current():raise AgentError('personal_hermes_cancelled_or_expired','agent')
                if self.device_factory and device is None:device=self.device_factory(wake,lease,epoch,text,stop,current)
                state=self.backend.submit(text,device_tools=True) if device else self.backend.submit(text)
                if device:device.task_id=state['task_id']
                end=min(lease.deadline-8,lease.media_deadline-45)
                while time.monotonic()<end and not stop.is_set() and current():
                    state=self.backend.status()
                    if device:self.backend.service_device(state,device.call)
                    self.diagnostic.update(stage=state.get('stage','agent'),task_id=state['task_id'])
                    if state['phase']=='completed':break
                    if state['phase'] not in ('starting','running'):
                        self.diagnostic['job_error_type']=state.get('error_type')
                        raise AgentError(state.get('error','personal_hermes_job_failed'),'agent',submitted='unknown')
                    stop.wait(.2)
                else:
                    if stop.is_set() or not current():raise AgentError('personal_hermes_cancelled_or_expired','agent',submitted='unknown')
                    return self._notice(wake,text,'任务正在电脑上继续处理。完成后请唤醒说“查看任务结果”，也可以打开日常语音管理查看。',state)
                result=self.backend.result(state)
            self.diagnostic.update(stage='complete',model_requests=0 if retrieved else result['model_requests'],
                tool_calls=0 if retrieved else result['tool_calls'],retrieved_existing_result=retrieved,
                tool_names=result['tool_names'],session_id=result['session_id'],model=result['model'],
                provider=result['provider'],worker_exit_confirmed=True,
                project_catalog_prefetched=result.get('project_catalog_prefetched'),
                catalog_lookup_ms=result.get('catalog_lookup_ms'))
            self.diagnostic['hermes_timings']=result.get('timings',{})
            from .speech_render import render
            spoken=result['text'];in_computer=False
            try:
                if len(render('personal_'+wake.wake_id,spoken).segments)>16:in_computer=True
            except AgentError:in_computer=True
            if in_computer:
                spoken='任务已完成。完整结果已保存在电脑的 Hermes 会话中，请打开日常语音管理，点击“查看 Hermes 任务结果”。'
            return dict(status='personal_hermes_completed',error=None,run_id='personal_'+wake.wake_id+'_t'+str(lease.turn),
                transcript_redacted=redact(text),text=spoken,truncated=False,full_result_in_computer=in_computer,
                personal_session_id=result['session_id'],task_id=state.get('task_id'))
        finally:
            if device:
                device.close()
                self.diagnostic['device_bridge']=device.diagnostic
            self.diagnostic['agent_ms']=round((time.monotonic()-started)*1000)

    def _local_answer(self,wake,spoken,result=None,*,speech=False):
        self.diagnostic.update(stage='complete',backend='local_device',routing='local_first',
            agent_calls=0,model_requests=0,tool_calls=0,local_result=result,
            worker_exit_confirmed=None)
        return dict(status='local_voice_completed',error=None,run_id='local_'+wake.wake_id+'_t'+str(self.round_number),
            transcript_redacted=self.diagnostic['transcript_redacted'],text=spoken,truncated=False,
            speech_required=speech)

    def _notice(self,wake,text,notice,state):
        self.diagnostic.update(stage='task_background',task_id=state.get('task_id'),task_phase=state['phase'],
            model_requests=None,tool_calls=None)
        return dict(status='personal_hermes_task_pending',error=None,run_id='personal_'+wake.wake_id,
            transcript_redacted=self.diagnostic.get('transcript_redacted'),text=notice,truncated=False,task_pending=True)
