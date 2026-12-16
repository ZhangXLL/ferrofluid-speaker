"""I3 client seam using an injected existing DialogClient. No live CLI."""
import time
from .speech_queue import CONTRACT
from .speech_render import SpeechError


class PlaybackGroupClient:
    def __init__(self,dialog,*,clock=time.monotonic,sleep=time.sleep,capabilities=None):
        self.dialog,self.clock,self.sleep=dialog,clock,sleep
        self.group=self.run=None
        self.verified_capabilities=capabilities

    @property
    def diagnostic(self):
        return getattr(self.dialog,'diagnostic',{})

    def capabilities(self):
        if self.verified_capabilities is not None:return dict(self.verified_capabilities)
        value=self.dialog._http('/api/dialog/media/status')
        if value.get('contract')!=CONTRACT:
            raise SpeechError('speech_group_firmware_required')
        return value

    def _post(self,op,**extra):
        # Existing HTTP origin/auth/no-redirect and 768-byte cap are reused.
        return self.dialog._http('/api/dialog/media',dict(schema=1,
            session_id=self.dialog.session_id,capture_id=self.dialog.capture_id,
            group_id=self.group,run_id=self.run,op=op,**extra))

    def begin(self,group,grant,count,duration_ms):
        if self.dialog.session_id!=grant.dialog_session or self.dialog.capture_id!=grant.capture:
            raise SpeechError('speech_client_scope_changed')
        self.group,self.run=group,grant.run_id
        return self._post('begin',segments=count,duration_ms=duration_ms)

    def submit(self,group,segment_id,index,text):
        if group!=self.group:raise SpeechError('speech_client_group_changed')
        value=self._post('segment',segment_id=segment_id,index=index,text=text)
        if value.get('status')=='playing':
            value=dict(value,status='accepted')
        return value

    def poll(self,group):
        if group!=self.group:raise SpeechError('speech_client_group_changed')
        return self.dialog._http('/api/dialog/media/status')

    def finish(self,group):
        if group!=self.group:raise SpeechError('speech_client_group_changed')
        return self._post('finish')

    def stop(self,group):
        if group!=self.group:raise SpeechError('speech_client_group_changed')
        # One stop POST. Poll only within a separate three-second cleanup
        # budget; never retry submission or issue listen to clear a guard.
        end=self.clock()+3
        value=self._post('stop')
        for _ in range(30):
            if value.get('status')=='cancelled' or self.clock()>=end:return value
            self.sleep(.1)
            value=self.poll(group)
        return value
