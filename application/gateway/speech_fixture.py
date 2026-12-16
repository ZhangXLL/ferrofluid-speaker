"""Owned I3 fake synthesis/playback. No sound, provider or sockets."""
import time
from .agent_adapter import Scope
from .speech_queue import MediaGrant, CONTRACT

LONG_ANSWER=(
    '通用助手负责理解问题，保留完整上下文，并把复杂任务拆成清楚的步骤。'
    '项目网关核对权限、当前会话与执行记录，让自然语言提议经过检查后再进入原有链路。'
    '固件负责实时采音、音频传输和设备执行，已经发送的指令不会因为播报失败而重新发送。'
    '完整长回答先保留原文，再按句子与字符边界拆成短段，每一段都等待相关播放结果和尾音保护释放。'
    '播放期间保持半双工，不同时录音；遇到未知结果先停止，不整篇重播。'
    '文字超过本次播放预算时会明确说明并保留剩余内容，继续需要新的媒体许可。'
    '桌面停止会让后续段失效，只有确认播放终止和保护释放后，才可能接受下一轮有效输入。'
    '末句核验：青松长播终点742。')


class FakeClock:
    def __init__(self):self.now=1000.
    def __call__(self):return self.now
    def sleep(self,n):self.now+=n


class MediaAuthority:
    def __init__(self,clock=time.monotonic):
        self.clock=clock
        self.grant=MediaGrant(Scope('aabbccddeeff','fixture-gateway','home','anonymous','speech','turn1',1),
                              'answer_run','b'*32,'c'*32,'d'*32,clock()+600)
        self.changed=False;self.listen_allowed=True
    def __call__(self):
        g=self.grant
        return dict(scope=g.scope.key(),run_id=g.run_id,dialog_session=g.dialog_session,
            capture=g.capture,boot_id=g.boot_id,owner_epoch=g.scope.owner_epoch,
            owner='local' if self.changed else 'cloud',media_allowed=True,listen_allowed=self.listen_allowed)


class FakePlayback:
    def __init__(self,authority,clock,scenario='normal'):
        self.authority,self.clock,self.scenario=authority,clock,scenario
        self.calls=[];self.sends=[];self.polls=0;self.current=None
        self.on_submit=None;self.on_poll=None;self.closed=False
    def capabilities(self):
        self.calls.append('capabilities')
        return dict(contract=CONTRACT,independent_media_lifetime=True,stop_confirmed=True,
                    max_segments=16,segment_bytes=192,boot_id=self.authority.grant.boot_id)
    def begin(self,group,grant,count,duration):
        self.calls.append('begin');self.group=group
        self.clock.sleep(.01)
        return dict(group_id=group,status='accepted',boot_id=grant.boot_id)
    def submit(self,group,segment,index,text):
        self.calls.append('submit');self.sends.append(text);self.polls=0
        self.current=dict(group_id=group,segment_id=segment,index=index,tts_session=100+index,
                          boot_id=self.authority.grant.boot_id)
        if self.on_submit:self.on_submit()
        if self.scenario=='ambiguous' and index==1:raise TimeoutError('fixture')
        return dict(self.current,status='accepted')
    def poll(self,group):
        self.calls.append('poll');self.polls+=1;self.clock.sleep(.01)
        if self.on_poll:self.on_poll()
        value=dict(self.current,status='played',playback_guard=self.polls==1,
                   busy=False,pcm_bytes=32000)
        if self.scenario=='error' and self.current['index']==1:value['status']='error'
        if self.scenario=='late' and self.current['index']==1:value['segment_id']='old_segment'
        if self.scenario=='reboot' and self.current['index']==1:value['boot_id']='e'*32
        if self.scenario=='overflow':value['pcm_bytes']=640002
        if self.scenario=='guard':value['playback_guard']=True
        if self.scenario=='timeout':self.clock.sleep(61)
        return value
    def finish(self,group):
        self.calls.append('finish');self.closed=True
        return dict(group_id=group,status='completed',boot_id=self.authority.grant.boot_id,
                    playback_guard=False,busy=False)
    def stop(self,group):
        self.calls.append('stop');self.closed=True
        return dict(group_id=group,status='cancelled',boot_id=self.authority.grant.boot_id,
                    playback_guard=self.scenario=='stop_unknown',busy=self.scenario=='stop_unknown')
