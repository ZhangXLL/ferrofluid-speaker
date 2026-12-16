"""Continuous-answer transport helpers; imported only by the isolated overlay."""
from .speech_group_client import PlaybackGroupClient
from .speech_render import SpeechError


class ContinuousClient(PlaybackGroupClient):
    def _post(self,op,**extra):
        return super()._post({'begin':'stream_begin','segment':'stream_segment'}.get(op,op),**extra)


def wait_answer(queue,grant,authority,transport,group,segment_id,index,session,count,deadline,budget,polls,diagnostic):
    while True:
        queue._authority(grant,authority,deadline)
        if polls>=budget.status_polls:raise SpeechError('speech_status_poll_budget')
        polls+=1;event=transport.poll(group)
        diagnostic.clear()
        diagnostic.update({k:event[k] for k in ('status','index','tts_session','pcm_bytes',
            'played_segments','busy','playback_guard','error') if k in event})
        queue._authority(grant,authority,deadline)
        if (event.get('group_id')!=group or event.get('boot_id')!=grant.boot_id or
            event.get('segment_id')!=segment_id or type(event.get('index')) is not int or event['index']!=index or
            type(event.get('tts_session')) is not int or event['tts_session']!=session):
            raise SpeechError('speech_late_or_foreign_event')
        if event.get('status') in ('unknown','error','cancelled','rejected'):
            raise SpeechError('speech_segment_'+event['status'])
        if event.get('status') not in ('accepted','playing','played'):
            raise SpeechError('speech_event_invalid')
        if event['status']=='played':
            size=event.get('pcm_bytes')
            if (type(size) is not int or not 0<size<=count*budget.pcm_bytes or size%2 or
                type(event.get('played_segments')) is not int or event['played_segments']!=count):
                raise SpeechError('speech_pcm_capacity')
            if event.get('busy') is False and event.get('playback_guard') is False:return polls,event
        queue.sleep(.1)
