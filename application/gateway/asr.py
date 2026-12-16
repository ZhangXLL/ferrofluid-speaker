"""Stage 3 only: explicitly fetch one temporary recording and print redacted ASR.
This module does not import Gateway or any command publishing transport.
"""
import argparse
import asyncio
import base64
import datetime
import email.utils
import getpass
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import sys
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
from .core import Rejected, strict_json, canonical
from .providers import direct_opener, direct_url

MAX_PCM=256000
HEX=re.compile(r"[0-9a-f]{32}\Z")
CAPTURE_STATES=frozenset(("idle","armed","prompt","recording","ready","reading","clearing"))
CAPTURE_REASONS=frozenset(("idle","waiting_wake","waiting_prompt","recording","no_speech","vad_end","sample_limit","time_limit","wake_timeout","prompt_timeout","prompt_failed","prompt_unavailable","recording_expired","download_expired","downloading","consumed","cancelled","local_busy","tts_guard","afe_fetch_error","audio_frame_invalid","audio_gap","audio_queue_drop","audio_feed_error","prompt_buffer_limit"))

class CaptureNotReady(Rejected):
    def __init__(self,state,reason):
        super().__init__("capture_not_ready")
        # Only fixed protocol values are safe to print. Never echo response
        # bodies, arbitrary reason text, credentials or the temporary token.
        self.capture_state=state if state in CAPTURE_STATES else "unknown"
        self.capture_reason=reason if isinstance(reason,str) and reason in CAPTURE_REASONS else "unknown"

class ASRSessionInvalid(Rejected):
    def __init__(self,issue):
        super().__init__("asr_session")
        self.session_issue=issue if issue in ("missing_initial","not_string","empty","too_long","nonprintable_or_space","invalid_encoding") else "unknown"

def capture_progress(state):
    messages={"armed":"设备已armed，现在说：你好小智（arm后30秒内）",
              "prompt":"已唤醒，等待原我在完整播完",
              "recording":"正在采音，请说测试短句，随后停说",
              "ready":"录音已就绪，正在单次下载"}
    print("ASR: "+messages[state],file=sys.stderr,flush=True)

def load_config(path):
    if path is None:
        from .local_settings import managed_profile, default_asr_path
        profile = managed_profile('asr')
        if profile is not None:return dict(schema=1, provider=profile)
        path = default_asr_path()
    try:
        # Windows PowerShell 5 writes UTF-8 files with a BOM. Accept it only
        # for this local file; keep the network strict_json contract intact.
        with path.open("rb") as source:raw=source.read(4097)
    except FileNotFoundError:raise Rejected("asr_config_not_found") from None
    except OSError:raise Rejected("asr_config_read_failed") from None
    if not 0<len(raw)<=4096:raise Rejected("asr_config_size")
    if raw.startswith(b"\xef\xbb\xbf"):raw=raw[3:]
    try:return strict_json(raw,4096)
    except (ValueError,UnicodeError):raise Rejected("asr_config_json") from None

def safe_failure(error):
    # Never stringify transport exceptions: they may contain a token,
    # response body or the complete signed cloud URL.
    if isinstance(error,urllib.error.HTTPError):
        result={"failure_kind":"http_error"}
        if type(error.code) is int and 100<=error.code<=599:result["http_status"]=error.code
        return result
    if isinstance(error,urllib.error.URLError):error=error.reason
    if isinstance(error,ssl.SSLError):kind="tls_error"
    elif isinstance(error,socket.gaierror):kind="dns_error"
    elif isinstance(error,TimeoutError):kind="timeout"
    elif isinstance(error,ConnectionError):kind="connection_error"
    elif isinstance(error,ImportError):kind="dependency_missing"
    elif isinstance(error,EOFError):kind="input_unavailable"
    elif isinstance(error,OSError):kind="io_error"
    else:kind="unexpected_error"
    return {"failure_kind":kind}

def validate_pcm(pcm):
    if not isinstance(pcm,(bytes,bytearray)) or not 6400<=len(pcm)<=MAX_PCM or len(pcm)%2:
        raise Rejected("pcm_size")

def pcm_diagnostic(pcm):
    samples=len(pcm)//2;peak=energy=nonzero=0
    for (value,) in struct.iter_unpack('<h',pcm):
        peak=max(peak,abs(value));energy+=value*value;nonzero+=value!=0
    return dict(duration_ms=samples*1000//16000,peak=peak,
                rms=math.isqrt(energy//samples),nonzero_samples=nonzero)
def redact(text):
    if not isinstance(text,str) or len(text.encode())>1024 or any(ord(c)<32 for c in text):
        raise Rejected("transcript_limit")
    text=re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}","[邮箱已隐去]",text)
    text=re.sub(r"[0-9０-９]{3,}","[数字已隐去]",text)
    return text

class CaptureClient:
    def __init__(self,url,token,capture_id,allow_plaintext=False,opener=None,clock=time.monotonic,progress=None):
        p=direct_url(url,("http","https"))
        if p.path not in ("","/") or (p.scheme=="http" and not allow_plaintext):raise Rejected("capture_requires_tls_or_explicit_lan")
        if not isinstance(token,str) or not isinstance(capture_id,str) or not HEX.fullmatch(token) or not HEX.fullmatch(capture_id):raise Rejected("capture_identity")
        self.base=url.rstrip("/");self.token=token;self.capture_id=capture_id
        self.opener=opener or direct_opener();self.clock=clock
        self.progress=progress;self.stage="capture_status";self.download_info={}
    def request(self,path,**headers):
        return urllib.request.Request(self.base+path,headers={"Authorization":"Bearer "+self.token,**headers})
    def fetch_once(self):
        self.stage="capture_status"
        deadline=self.clock()+45;previous=None
        while self.clock()<deadline:
            with self.opener.open(self.request("/api/asr/status"),timeout=3) as r:
                if r.status!=200:raise Rejected("capture_http")
                s=strict_json(r.read(1025),1024)
            if s.get("capture_id")!=self.capture_id:raise Rejected("capture_changed")
            if type(s.get("schema")) is not int or s["schema"]!=1 or any(type(s.get(k)) is not int or s[k]!=v for k,v in {"rate":16000,"channels":1,"bits":16,"max_bytes":MAX_PCM}.items()):raise Rejected("capture_format")
            state=s.get("state")
            if not isinstance(state,str) or state not in CAPTURE_STATES:raise Rejected("capture_format")
            if state not in ("armed","prompt","recording","ready"):raise CaptureNotReady(state,s.get("reason"))
            if self.progress and state!=previous:self.progress(state)
            previous=state
            if state=="ready":break
            time.sleep(.25)
        else:raise Rejected("capture_wait_timeout")
        size=s.get("bytes")
        if type(size) is not int or not 6400<=size<=MAX_PCM or size%2:raise Rejected("capture_size")
        # A single HTTP lease. Failure does not retry or create another capture.
        self.stage="capture_download"
        started=self.clock();end=started+10;pcm=bytearray()
        self.download_info=dict(download_phase="headers",audio_bytes_expected=size,audio_bytes_received=0,download_elapsed_ms=0)
        try:
            with self.opener.open(self.request("/api/asr/pcm",**{"X-ASR-Capture":self.capture_id}),timeout=2) as r:
                if r.status!=200 or r.headers.get("X-ASR-Capture")!=self.capture_id or r.headers.get("X-ASR-Bytes")!=str(size):raise Rejected("download_identity")
                self.download_info["download_phase"]="body"
                while True:
                    # Return available HTTP chunks without hiding partial
                    # progress inside read(4096); still require the terminal
                    # chunk and reject truncated framing.
                    chunk=r.read1(min(4096,size-len(pcm)+1))
                    if self.clock()>=end:raise Rejected("download_timeout")
                    if not chunk:break
                    pcm.extend(chunk)
                    self.download_info["audio_bytes_received"]=len(pcm)
                    if len(pcm)>size:raise Rejected("download_oversize")
                    if len(pcm)==size:self.download_info["download_phase"]="terminal"
            if len(pcm)!=size:raise Rejected("download_truncated")
            validate_pcm(pcm);return pcm
        except BaseException:
            pcm[:]=bytes(len(pcm));raise
        finally:
            self.download_info["download_elapsed_ms"]=max(0,min(60000,int((self.clock()-started)*1000)))

class MockASR:
    def transcribe(self,pcm):
        validate_pcm(pcm)
        return "模拟转写：台灯测试（不是实际语音识别）"

class IATResults:
    def __init__(self):self.parts={};self.sid=None;self.final=False;self.messages=0;self.total_bytes=0;self.seen={}
    def accept(self,raw):
        if self.final:raise Rejected("asr_after_final")
        if not isinstance(raw,str):raise Rejected("asr_text_frame")
        self.messages+=1;self.total_bytes+=len(raw.encode())
        if self.messages>256 or self.total_bytes>262144:raise Rejected("asr_response_budget")
        r=strict_json(raw.encode(),16384)
        if type(r.get("code")) is not int or r["code"]!=0:raise Rejected("asr_service_error")
        # The service SID is opaque, not our capture ID or a URL component.
        # v2/iat documents SID on the initial response only. Later messages
        # belong to this same WebSocket and may omit it; an explicit new or
        # malformed SID still fails closed. Never print its contents.
        if "sid" not in r:
            if self.sid is None:raise ASRSessionInvalid("missing_initial")
        else:
            sid=r["sid"]
            if not isinstance(sid,str):raise ASRSessionInvalid("not_string")
            if not sid:raise ASRSessionInvalid("empty")
            try:sid_bytes=sid.encode("utf-8")
            except UnicodeError:raise ASRSessionInvalid("invalid_encoding") from None
            if len(sid_bytes)>256:raise ASRSessionInvalid("too_long")
            if not sid.isprintable() or any(c.isspace() for c in sid):raise ASRSessionInvalid("nonprintable_or_space")
            if self.sid is not None and sid!=self.sid:raise Rejected("asr_session_changed")
            self.sid=sid
        d=r.get("data")
        if not isinstance(d,dict) or type(d.get("status")) is not int or d["status"] not in (0,1,2):raise Rejected("asr_status")
        result=d.get("result")
        if result is not None:
            if not isinstance(result,dict):raise Rejected("asr_result")
            sn=result.get("sn");ws=result.get("ws")
            if type(sn) is not int or not 0<=sn<256 or not isinstance(ws,list) or len(ws)>128:raise Rejected("asr_segment")
            words=[]
            for part in ws:
                choices=part.get("cw") if isinstance(part,dict) else None
                if not isinstance(choices,list) or not choices or not isinstance(choices[0],dict) or not isinstance(choices[0].get("w"),str):raise Rejected("asr_word")
                words.append(choices[0]["w"])
            text="".join(words)
            if len(text.encode())>1024 or any(ord(c)<32 for c in text):raise Rejected("asr_text")
            fingerprint=canonical(result)
            if sn in self.seen:
                if self.seen[sn]!=fingerprint:raise Rejected("asr_segment_conflict")
            else:
                if self.seen and sn<=max(self.seen):raise Rejected("asr_out_of_order")
                mode=result.get("pgs","apd")
                if mode=="rpl":
                    rg=result.get("rg")
                    if not isinstance(rg,list) or len(rg)!=2 or any(type(n) is not int for n in rg) or not 0<=rg[0]<=rg[1]<sn:raise Rejected("asr_replacement")
                    for key in list(self.parts):
                        if rg[0]<=key<=rg[1]:del self.parts[key]
                elif mode!="apd":raise Rejected("asr_segment_mode")
                self.parts[sn]=text;self.seen[sn]=fingerprint
                if len(self.text().encode())>1024:raise Rejected("transcript_limit")
        self.final=d["status"]==2
        return self.final
    def text(self):return "".join(self.parts[n] for n in sorted(self.parts))

class XunfeiASR:
    def __init__(self,config,connector=None):
        if not isinstance(config,dict) or set(config)!={"kind","app_id_env","api_key_env","api_secret_env"} or config["kind"]!="xunfei_iat":raise Rejected("asr_provider_config")
        if any(not isinstance(config[k],str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}",config[k]) for k in ("app_id_env","api_key_env","api_secret_env")):raise Rejected("asr_env_name")
        self.config=config;self.connector=connector;self.diagnostic={};self.clock=time.monotonic
    def credentials(self):
        from .local_settings import credential
        values=tuple(credential(self.config[k], 'xunfei_iat:v2/iat') for k in ("app_id_env","api_key_env","api_secret_env"))
        if any(not v or len(v)>256 or any(ord(c)<=32 or ord(c)>126 for c in v) for v in values):raise Rejected("asr_credentials_missing_or_invalid")
        return values
    def signed_url(self,key,secret,now=None):
        date=email.utils.format_datetime(now or datetime.datetime.now(datetime.timezone.utc),usegmt=True)
        source=f"host: iat-api.xfyun.cn\ndate: {date}\nGET /v2/iat HTTP/1.1"
        signature=base64.b64encode(hmac.new(secret.encode(),source.encode(),hashlib.sha256).digest()).decode()
        origin=f'api_key="{key}",algorithm="hmac-sha256",headers="host date request-line",signature="{signature}"'
        return "wss://iat-api.xfyun.cn/v2/iat?"+urllib.parse.urlencode(dict(authorization=base64.b64encode(origin.encode()).decode(),date=date,host="iat-api.xfyun.cn"))
    async def recognize(self,pcm):
        validate_pcm(pcm)
        async def frames():
            for at in range(0,len(pcm),1280):yield pcm[at:at+1280]
        return await self._recognize_frames(frames(),len(pcm))

    async def recognize_stream(self,frames):
        return await self._recognize_frames(frames,0)

    async def _recognize_frames(self,frames,pcm_bytes):
        self.diagnostic=dict(pcm_bytes=pcm_bytes,sent_pcm_bytes=0,audio_frames_sent=0,
            end_frame_sent=False,response_frames=0,response_bytes=0,final_received=False,
            result_segments=0,transcript_bytes=0)
        app,key,secret=self.credentials()
        connector=self.connector
        if connector is None:
            from websockets.asyncio.client import connect
            connector=connect
        result=IATResults()
        # One connection, system TLS validation, no system proxy, no retry.
        async with asyncio.timeout(20):
            async with connector(self.signed_url(key,secret),open_timeout=5,close_timeout=1,max_size=16384,max_queue=4,proxy=None) as ws:
                async def send():
                    upload_started=started=self.clock()
                    async for chunk in frames:
                        at=self.diagnostic['sent_pcm_bytes']
                        if not isinstance(chunk,(bytes,bytearray)) or not 0<len(chunk)<=1280 or len(chunk)%2 or at+len(chunk)>MAX_PCM:
                            raise Rejected('asr_stream_frame')
                        # A delayed capture chunk must not trigger a burst of
                        # queued frames. Keep the official realtime cadence.
                        if self.clock()>started+at/32000+.04:started=self.clock()-at/32000
                        message={"data":{"status":0 if at==0 else 1,"format":"audio/L16;rate=16000","encoding":"raw","audio":base64.b64encode(chunk).decode()}}
                        # The device already ends this bounded (<=8s) recording.
                        # v2/iat uses eos; let the explicit end frame finish upload.
                        if at==0:message.update(common={"app_id":app},business={"language":"zh_cn","domain":"iat","accent":"mandarin","dwa":"wpgs","eos":10000})
                        await ws.send(canonical(message))
                        self.diagnostic['sent_pcm_bytes']+=len(chunk)
                        self.diagnostic['audio_frames_sent']+=1
                        # Absolute realtime pacing avoids accumulating Windows
                        # timer overshoot on every 40ms prerecorded frame.
                        await asyncio.sleep(max(0,started+self.diagnostic['sent_pcm_bytes']/32000-self.clock()))
                    if self.diagnostic['sent_pcm_bytes']<6400:raise Rejected('pcm_size')
                    self.diagnostic['pcm_bytes']=self.diagnostic['sent_pcm_bytes']
                    await ws.send(canonical({"data":{"status":2,"format":"audio/L16;rate=16000","encoding":"raw","audio":""}}))
                    self.diagnostic['end_frame_sent']=True
                    self.diagnostic['upload_ms']=round((self.clock()-upload_started)*1000)
                async def receive():
                    async for message in ws:
                        if result.accept(message):break
                    if not result.final:raise Rejected("asr_no_final")
                sender=asyncio.create_task(send());receiver=asyncio.create_task(receive())
                try:
                    done,_=await asyncio.wait((sender,receiver),return_when=asyncio.FIRST_COMPLETED)
                    if sender in done:await sender
                    await receiver
                    # Never act on a partial transcript or a send task failure.
                    if not sender.done():raise Rejected("asr_early_final")
                    await sender
                    text=result.text()
                    if not text:raise Rejected("asr_empty")
                    return text
                finally:
                    sender.cancel();receiver.cancel()
                    await asyncio.gather(sender,receiver,return_exceptions=True)
                    self.diagnostic.update(response_frames=result.messages,response_bytes=result.total_bytes,
                        final_received=result.final,result_segments=len(result.parts),
                        transcript_bytes=len(result.text().encode()))
    def transcribe(self,pcm):return asyncio.run(self.recognize(pcm))


class LiveASR:
    """One recording upload, finalized only against the consumed PCM lease."""
    def __init__(self,provider,stop,deadline):
        self.provider,self.stop,self.deadline=provider,stop,deadline
        self.lock=threading.Lock();self.pcm=bytearray();self.complete=False
        self.cancelled=threading.Event();self.done=threading.Event()
        self.text=None;self.error=None;self.started=time.monotonic();self.finished=None
        self.thread=threading.Thread(target=self._run,daemon=True);self.thread.start()

    def feed(self,chunk):
        with self.lock:self.pcm.extend(chunk)

    def finish(self,pcm):
        with self.lock:
            if self.pcm!=pcm[:len(self.pcm)]:raise Rejected('asr_stream_pcm_changed')
            self.pcm.extend(pcm[len(self.pcm):]);self.complete=True

    async def frames(self):
        at=0
        while True:
            if self.cancelled.is_set() or self.stop.is_set() or time.monotonic()>=self.deadline:
                raise Rejected('asr_stream_cancelled')
            with self.lock:
                available=len(self.pcm)-at;complete=self.complete
                chunk=bytes(self.pcm[at:at+1280]) if available>=1280 or complete and available else None
            if chunk:at+=len(chunk);yield chunk
            elif complete:return
            else:await asyncio.sleep(.02)

    def _run(self):
        try:self.text=asyncio.run(self.provider.recognize_stream(self.frames()))
        except BaseException as error:self.error=error
        finally:
            self.finished=time.monotonic();self.done.set()

    async def result(self):
        while not self.done.is_set():
            if self.stop.is_set() or time.monotonic()>=self.deadline:raise Rejected('asr_stream_cancelled')
            await asyncio.sleep(.02)
        if self.error:raise self.error
        return self.text

    def close(self):
        self.cancelled.set();self.thread.join(7)
        with self.lock:self.pcm[:]=bytes(len(self.pcm))

def main(argv=None):
    p=argparse.ArgumentParser(description="第3项：单次临时录音ASR；只打印脱敏转写，不执行动作")
    p.add_argument("--device-url",required=True);p.add_argument("--capture-id",required=True)
    p.add_argument("--token-env",default="FERRO_ASR_TOKEN");p.add_argument("--allow-plaintext-lan",action="store_true")
    p.add_argument("--config",type=Path,default=None);p.add_argument("--allow-cloud",action="store_true")
    a=p.parse_args(argv);pcm=None;client=None;stage="config"
    try:
        c=load_config(a.config)
        if set(c)!={"schema","provider"} or type(c["schema"]) is not int or c["schema"]!=1:raise Rejected("asr_config")
        stage="provider_setup"
        if c["provider"]=={"kind":"mock"}:provider=MockASR();kind="mock"
        else:
            if not a.allow_cloud:raise Rejected("asr_cloud_not_enabled")
            provider=XunfeiASR(c["provider"]);provider.credentials();kind="xunfei_iat"
            from websockets.asyncio.client import connect  # fail before consuming the one-shot recording
        stage="token_input"
        token=os.environ.get(a.token_env) or getpass.getpass("本次ASR token（输入隐藏）: ")
        stage="capture_setup"
        client=CaptureClient(a.device_url,token,a.capture_id,a.allow_plaintext_lan,progress=capture_progress)
        stage="capture"
        pcm=client.fetch_once()
        stage="asr"
        text=provider.transcribe(pcm)
        stage="output"
        print(json.dumps(dict(status="transcribed",capture_id=a.capture_id,provider=kind,mock=kind=="mock",transcript_redacted=redact(text),audio_bytes=len(pcm),device_actions=0),ensure_ascii=False))
        return 0
    except KeyboardInterrupt:
        print('{"status":"cancelled","device_actions":0}');return 2
    except Exception as e:
        reason=str(e) if isinstance(e,Rejected) else "asr_or_transport_failure"
        result=dict(status="rejected",reason=reason,device_actions=0,failure_stage=client.stage if stage=="capture" else stage)
        if not isinstance(e,Rejected):result.update(safe_failure(e))
        if stage=="capture" and client.stage=="capture_download":result.update(client.download_info)
        if isinstance(e,CaptureNotReady):result.update(capture_state=e.capture_state,capture_reason=e.capture_reason)
        if isinstance(e,ASRSessionInvalid):result["asr_session_issue"]=e.session_issue
        print(json.dumps(result));return 2
    finally:
        if pcm is not None:pcm[:]=bytes(len(pcm))

if __name__=="__main__":raise SystemExit(main())
