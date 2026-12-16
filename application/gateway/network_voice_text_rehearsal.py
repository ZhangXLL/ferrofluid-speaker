"""Synthetic PCM and owned ASR/provider replies through the real native loop."""
import asyncio
import base64
import json
import threading
import time
from types import SimpleNamespace

from .asr import XunfeiASR
from .core import Rejected
from .hermes_acceptance import RehearsalTransport
from .network_voice_text import VoiceTextTurn


class RehearsalSocket:
    def __init__(self):
        self.ended=asyncio.Event();self.audio=bytearray();self.closed=False

    async def send(self,raw):
        data=json.loads(raw)['data']
        self.audio.extend(base64.b64decode(data['audio']))
        if data['status']==2:self.ended.set()

    def __aiter__(self):return self.receive()

    async def receive(self):
        await self.ended.wait()
        yield json.dumps(dict(code=0,sid='owned-voice-rehearsal',data=dict(status=2,
            result=dict(sn=0,ws=[dict(cw=[dict(w='请解释网关和固件的分工。')])]))))


class RehearsalConnection:
    def __init__(self):self.socket=RehearsalSocket();self.calls=0
    def __call__(self,url,**kwargs):self.calls+=1;return self
    async def __aenter__(self):return self.socket
    async def __aexit__(self,*args):self.socket.closed=True


class RehearsalASR(XunfeiASR):
    def credentials(self):return 'owned-app','owned-key','owned-secret'


def rehearse(runtime,database):
    connection=RehearsalConnection()
    asr=RehearsalASR(dict(kind='xunfei_iat',app_id_env='OWNED_APP',api_key_env='OWNED_KEY',
                        api_secret_env='OWNED_SECRET'),connection)
    provider=RehearsalTransport()
    turn=VoiceTextTurn(asr,runtime,provider,database=database,profile='voice-text-owned-rehearsal')
    pcm=bytearray([7]*6400)
    try:
        result=turn.run(SimpleNamespace(device_id='owned-device',host_id='owned-host',wake_id='owned-wake'),
            SimpleNamespace(turn=1,session_id='a'*32,capture_id='b'*32,deadline=time.monotonic()+60),
            1,pcm,threading.Event(),lambda:True)
        if (connection.calls!=1 or not connection.socket.closed or connection.socket.audio!=pcm
                or not result['text'].endswith('验收标记：青松742。') or result['truncated']):
            raise Rejected('voice_text_rehearsal_invalid')
        return dict(status='voice_text_native_rehearsal_passed',input_mode='synthetic_pcm',result=result,
            diagnostic=turn.diagnostic,real_asr_calls=0,real_agent_calls=0,paid_calls=0,
            device_actions=0,tts_calls=0,production_accepted=False)
    finally:
        pcm[:]=bytes(len(pcm));connection.socket.audio[:]=bytes(len(connection.socket.audio))
