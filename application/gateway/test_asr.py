"""Offline production-adapter tests: fake HTTP / WebSocket, no physical devices."""
import asyncio
import base64
import contextlib
import datetime
import hashlib
import hmac
import io
import json
import os
import socket
import ssl
import http.server
import threading
import tempfile
import unittest
import urllib.parse
import urllib.error
from pathlib import Path
from unittest.mock import patch
from . import asr
from .core import Rejected

IDENTITY="a"*32
TOKEN="b"*32
CONFIG=dict(kind="xunfei_iat",app_id_env="TEST_ASR_APP",api_key_env="TEST_ASR_KEY",api_secret_env="TEST_ASR_SECRET")
ENV=dict(TEST_ASR_APP="fake-app",TEST_ASR_KEY="fake-key",TEST_ASR_SECRET="fake-secret")
PCM=bytes(6400)

def status(**changes):
    s=dict(schema=1,capture_id=IDENTITY,state="ready",bytes=6400,rate=16000,channels=1,bits=16,max_bytes=256000)
    s.update(changes);return json.dumps(s).encode()

class Response(io.BytesIO):
    def __init__(self,data,headers=None,hook=None):
        super().__init__(data);self.headers=headers or {};self.status=200;self.hook=hook
    def read(self,n=-1):
        if self.hook:self.hook()
        return super().read(n)
    def read1(self,n=-1):return self.read(n)

def audio(data=PCM,**changes):
    headers={"X-ASR-Capture":IDENTITY,"X-ASR-Bytes":"6400"};headers.update(changes)
    return Response(data,headers)

class Opener:
    def __init__(self,*responses):self.responses=list(responses);self.requests=[]
    def open(self,r,timeout):
        self.requests.append((r,timeout));result=self.responses.pop(0)
        if isinstance(result,BaseException):raise result
        return result

class CaptureTests(unittest.TestCase):
    def client(self,o,**kw):return asr.CaptureClient("http://127.0.0.1",TOKEN,IDENTITY,True,opener=o,**kw)
    def test_explicit_plaintext_and_origin_and_identity(self):
        for url in ("http://localhost","https://u:p@localhost","https://localhost/?t=x","https://localhost/api","https://localhost/#fragment"):
            with self.subTest(url=url),self.assertRaises(Rejected):asr.CaptureClient(url,TOKEN,IDENTITY)
        for bad in (None,123,"A"*32,"a"*31,"a"*33):
            with self.subTest(bad=bad),self.assertRaises(Rejected):asr.CaptureClient("https://localhost",bad,IDENTITY)
    def test_wait_then_exact_single_download(self):
        o=Opener(Response(status(state="armed")),Response(status(state="recording")),Response(status()),audio())
        with patch.object(asr.time,"sleep"):result=self.client(o).fetch_once()
        self.assertEqual(result,PCM);self.assertIsInstance(result,bytearray)
        self.assertEqual(len(o.requests),4)
        for r,t in o.requests:self.assertEqual(r.get_header("Authorization"),"Bearer "+TOKEN);self.assertNotIn(TOKEN,r.full_url)
        self.assertEqual(o.requests[-1][0].get_header("X-asr-capture"),IDENTITY)
    def test_terminal_reason_reported_without_download_or_retry(self):
        for state,reason in (("idle","wake_timeout"),("clearing","local_busy"),("idle","no_speech"),("idle","consumed"),("idle","recording_expired"),("reading","downloading"),
                ("idle","audio_queue_drop"),("idle","audio_feed_error"),("idle","prompt_buffer_limit")):
            o=Opener(Response(status(state=state,reason=reason)))
            with self.subTest(state=state,reason=reason),self.assertRaises(asr.CaptureNotReady) as raised:self.client(o).fetch_once()
            self.assertEqual(str(raised.exception),'capture_not_ready')
            self.assertEqual(raised.exception.capture_state,state);self.assertEqual(raised.exception.capture_reason,reason)
            self.assertEqual(len(o.requests),1)
    def test_untrusted_reason_not_echoed_and_invalid_state_rejected(self):
        for reason in (TOKEN,{'token':TOKEN},None,['cancelled']):
            with self.subTest(reason=reason),self.assertRaises(asr.CaptureNotReady) as raised:self.client(Opener(Response(status(state='idle',reason=reason)))).fetch_once()
            self.assertEqual(raised.exception.capture_reason,'unknown')
        for state in (None,{},[],TOKEN):
            with self.subTest(state=state),self.assertRaisesRegex(Rejected,'capture_format'):self.client(Opener(Response(status(state=state)))).fetch_once()
    def test_progress_state_changes_once_without_identity_or_secrets(self):
        o=Opener(*(Response(status(state=s)) for s in ('armed','armed','prompt','recording','ready')),audio())
        states=[]
        with patch.object(asr.time,'sleep'):self.client(o,progress=states.append).fetch_once()
        self.assertEqual(states,['armed','prompt','recording','ready'])
        out=io.StringIO()
        with contextlib.redirect_stderr(out):
            for state in states:asr.capture_progress(state)
        self.assertNotIn(TOKEN,out.getvalue());self.assertNotIn(IDENTITY,out.getvalue());self.assertIn('30秒',out.getvalue())
    def test_status_malformed_changed_session_or_terminal(self):
        for change in ({"capture_id":"c"*32},{"rate":8000},{"schema":True},{"channels":True},{"max_bytes":999},{"state":"idle"},{"bytes":6401},{"bytes":True},{"bytes":256002}):
            o=Opener(Response(status(**change)))
            with self.subTest(change=change),self.assertRaises(Rejected):self.client(o).fetch_once()
            self.assertEqual(len(o.requests),1)
        for data in (b'{}',b'{"x":1,"x":2}',b'x'*1025,b'[]'):
            with self.subTest(data=data[:20]),self.assertRaises(Rejected):self.client(Opener(Response(data))).fetch_once()
    def test_truncation_extra_data_and_wrong_headers_no_retry(self):
        for r in (audio(PCM[:-2]),audio(PCM+b'xx'),audio(**{"X-ASR-Capture":"c"*32}),audio(**{"X-ASR-Bytes":"6398"})):
            o=Opener(Response(status()),r)
            with self.assertRaises(Rejected):self.client(o).fetch_once()
            self.assertEqual(len(o.requests),2)
    def test_network_failures_do_not_retry(self):
        for o in (Opener(OSError("sensitive test error")),Opener(Response(status()),OSError("sensitive test error"))):
            with self.assertRaises(OSError):self.client(o).fetch_once()
            self.assertFalse(o.responses)
    def test_wait_and_download_deadlines(self):
        clock=iter((0,46))
        with self.assertRaisesRegex(Rejected,"capture_wait_timeout"):self.client(Opener(),clock=lambda:next(clock)).fetch_once()
        clock=iter((0,0,0,11,11))
        with self.assertRaisesRegex(Rejected,"download_timeout"):self.client(Opener(Response(status()),audio()),clock=lambda:next(clock)).fetch_once()
    def test_partial_buffer_wiped_on_keyboard_interrupt(self):
        saved=[];real_bytearray=bytearray
        def make(*a):b=real_bytearray(*a);saved.append(b);return b
        n=0
        def interrupt():
            nonlocal n
            n+=1
            if n==2:raise KeyboardInterrupt
        r=audio(bytes([7])*6400);r.hook=interrupt
        with patch.object(asr,"bytearray",make,create=True),self.assertRaises(KeyboardInterrupt):self.client(Opener(Response(status()),r)).fetch_once()
        self.assertEqual(saved[0],bytes(4096))
    def test_download_failure_counts_headers_body_and_terminal_without_retry(self):
        for phase,received in (('headers',0),('body',2048),('terminal',6400)):
            with self.subTest(phase=phase):
                class Stalled(Response):
                    def __init__(self):super().__init__(PCM,{'X-ASR-Capture':IDENTITY,'X-ASR-Bytes':'6400'})
                    def read1(self,n=-1):
                        if self.tell()<received:return super().read(min(n,received-self.tell()))
                        raise TimeoutError('private '+TOKEN)
                opener=Opener(Response(status()),TimeoutError(TOKEN) if phase=='headers' else Stalled())
                client=self.client(opener)
                with self.assertRaises(TimeoutError):client.fetch_once()
                self.assertEqual(client.download_info,dict(download_phase=phase,audio_bytes_expected=6400,audio_bytes_received=received,download_elapsed_ms=client.download_info['download_elapsed_ms']))
                self.assertIsInstance(client.download_info['download_elapsed_ms'],int);self.assertEqual(len(opener.requests),2)
                self.assertNotIn(TOKEN,json.dumps(client.download_info))
    def test_partial_download_timeout_wipes_received_bytes(self):
        buffers=[];real_bytearray=bytearray
        def make(*args):b=real_bytearray(*args);buffers.append(b);return b
        class Partial(Response):
            def read1(self,n=-1):
                if self.tell():raise TimeoutError(TOKEN)
                return super().read(2048)
        client=self.client(Opener(Response(status()),Partial(bytes([9])*6400,{'X-ASR-Capture':IDENTITY,'X-ASR-Bytes':'6400'})))
        with patch.object(asr,'bytearray',make,create=True),self.assertRaises(TimeoutError):client.fetch_once()
        self.assertEqual(buffers[0],bytes(2048));self.assertEqual(client.download_info['audio_bytes_received'],2048)
    def test_mock_and_redaction(self):
        self.assertIn("不是实际语音识别",asr.MockASR().transcribe(PCM))
        self.assertEqual(asr.redact("邮箱 a.b@example.com 13800138000 １２３４"),"邮箱 [邮箱已隐去] [数字已隐去] [数字已隐去]")
        for bad in (b'xx',bytes(6401),bytes(256002)):
            with self.assertRaises(Rejected):asr.validate_pcm(bad)
        for text in ("x\n", "中"*342):
            with self.assertRaises(Rejected):asr.redact(text)
    def test_pcm_diagnostic_signed_little_endian_without_retaining_audio(self):
        pcm=asr.struct.pack('<hhhh',0,-32768,32767,4)*800
        self.assertEqual(asr.pcm_diagnostic(pcm),dict(duration_ms=200,peak=32768,rms=23170,nonzero_samples=2400))
        self.assertEqual(asr.pcm_diagnostic(PCM),dict(duration_ms=200,peak=0,rms=0,nonzero_samples=0))
    def test_real_loopback_http_single_lease_and_truncated_chunk_framing(self):
        for truncated in (False,True):
            calls=[]
            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self,*a):pass
                def do_GET(self):
                    calls.append(self.path)
                    if self.headers.get('Authorization')!='Bearer '+TOKEN:self.send_error(403);return
                    self.send_response(200)
                    if self.path=='/api/asr/status':
                        body=status();self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
                    else:
                        self.send_header('Transfer-Encoding','chunked');self.send_header('X-ASR-Capture',IDENTITY);self.send_header('X-ASR-Bytes','6400');self.end_headers()
                        self.wfile.write(b'1900\r\n'+PCM+b'\r\n')
                        if not truncated:self.wfile.write(b'0\r\n\r\n')
                        self.close_connection=True
            with http.server.HTTPServer(('127.0.0.1',0),Handler) as server:
                thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                try:
                    client=asr.CaptureClient('http://127.0.0.1:'+str(server.server_port),TOKEN,IDENTITY,True)
                    if truncated:
                        with self.assertRaises(Exception):client.fetch_once()
                    else:self.assertEqual(client.fetch_once(),PCM)
                finally:server.shutdown();thread.join(timeout=2)
            self.assertEqual(calls,['/api/asr/status','/api/asr/pcm'])
    def test_real_loopback_fragmented_max_pcm_requires_terminal(self):
        # Match the board's 2KiB HTTP chunks and verify read1 handles the full
        # 8s payload plus framing. Receiving all PCM alone is insufficient.
        for terminal in (False,True):
            calls=[];payload=bytes([7])*asr.MAX_PCM
            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self,*args):pass
                def do_GET(self):
                    calls.append(self.path)
                    self.send_response(200)
                    if self.path=='/api/asr/status':
                        body=status(bytes=len(payload));self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
                    else:
                        self.send_header('Transfer-Encoding','chunked');self.send_header('X-ASR-Capture',IDENTITY);self.send_header('X-ASR-Bytes',str(len(payload)));self.end_headers()
                        for at in range(0,len(payload),2048):
                            chunk=payload[at:at+2048];self.wfile.write(('%x\r\n'%len(chunk)).encode()+chunk+b'\r\n')
                        if terminal:self.wfile.write(b'0\r\n\r\n')
                        self.close_connection=True
            with http.server.HTTPServer(('127.0.0.1',0),Handler) as server:
                thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                try:
                    client=asr.CaptureClient('http://127.0.0.1:'+str(server.server_port),TOKEN,IDENTITY,True)
                    if terminal:self.assertEqual(client.fetch_once(),payload)
                    else:
                        with self.assertRaises(Exception):client.fetch_once()
                        self.assertEqual(client.download_info['download_phase'],'terminal')
                        self.assertEqual(client.download_info['audio_bytes_received'],len(payload))
                finally:server.shutdown();thread.join(timeout=2)
            self.assertEqual(calls,['/api/asr/status','/api/asr/pcm'])

def frame(sn=0,text="台灯",status=1,**result):
    return json.dumps(dict(code=0,sid="fake-session",data=dict(status=status,result=dict(sn=sn,ws=[dict(cw=[dict(w=text)])],**result))))

class ResultTests(unittest.TestCase):
    def test_opaque_sid_punctuation_and_optional_later_sid(self):
        for sid in ('iat-test@region.node-1_2:3/+==','x'*256,'会话@测试'):
            with self.subTest(synthetic_sid=sid):
                first=json.loads(frame(0,'今天'));first['sid']=sid
                middle=json.loads(frame(1,'天起'));middle.pop('sid')
                replacement=json.loads(frame(2,'天气',pgs='rpl',rg=[1,1]));replacement.pop('sid')
                final=json.loads(frame(3,'很好',status=2));final.pop('sid')
                r=asr.IATResults()
                for item in (first,middle,replacement):self.assertFalse(r.accept(json.dumps(item)))
                self.assertTrue(r.accept(json.dumps(final)));self.assertEqual(r.text(),'今天天气很好');self.assertEqual(r.sid,sid)
    def test_invalid_sid_fails_on_initial_and_later_response(self):
        cases=((None,'not_string'),(True,'not_string'),(17,'not_string'),({},'not_string'),([],'not_string'),('','empty'),('x'*257,'too_long'),('中'*86,'too_long'),('bad sid','nonprintable_or_space'),('bad\n','nonprintable_or_space'),('bad\x7f','nonprintable_or_space'),('bad\u200b','nonprintable_or_space'),('\ud800','invalid_encoding'))
        for later in (False,True):
            for sid,issue in cases:
                with self.subTest(later=later,issue=issue):
                    r=asr.IATResults()
                    if later:r.accept(frame(0))
                    item=json.loads(frame(1 if later else 0));item['sid']=sid
                    with self.assertRaises(asr.ASRSessionInvalid) as raised:r.accept(json.dumps(item))
                    self.assertEqual(str(raised.exception),'asr_session');self.assertEqual(raised.exception.session_issue,issue);self.assertFalse(r.final)
        item=json.loads(frame());item.pop('sid')
        with self.assertRaises(asr.ASRSessionInvalid) as raised:asr.IATResults().accept(json.dumps(item))
        self.assertEqual(raised.exception.session_issue,'missing_initial')
    def test_sid_stays_exact_across_omitted_and_repeated_frames(self):
        r=asr.IATResults();first=json.loads(frame(0));first['sid']='iat-case@Test.node';r.accept(json.dumps(first))
        later=json.loads(frame(1));later.pop('sid');r.accept(json.dumps(later))
        repeated=json.loads(frame(2));repeated['sid']=first['sid'];r.accept(json.dumps(repeated))
        changed=json.loads(frame(3,status=2));changed['sid']='iat-case@test.node'
        with self.assertRaisesRegex(Rejected,'asr_session_changed'):r.accept(json.dumps(changed))
        self.assertFalse(r.final);self.assertEqual(r.sid,first['sid'])
    def test_append_replace_duplicate_and_final(self):
        r=asr.IATResults();r.accept(frame(0,"今天"));r.accept(frame(1,"天起"));r.accept(frame(2,"天气",pgs="rpl",rg=[1,1]));r.accept(frame(2,"天气",pgs="rpl",rg=[1,1]));
        self.assertTrue(r.accept(frame(3,"很好",status=2)));self.assertEqual(r.text(),"今天天气很好")
        with self.assertRaisesRegex(Rejected,"after_final"):r.accept(frame(4))
    def test_reject_conflict_order_range_session_and_codes(self):
        for bad in (frame(0,"different"),frame(1,pgs="rpl",rg=[1,1]),frame(1,pgs="unknown"),frame(1).replace('fake-session','other'),frame(1).replace('"code": 0','"code": 4'),frame(-1),frame(1,status=3),frame(1,text="bad\n")):
            r=asr.IATResults();r.accept(frame(0))
            with self.subTest(bad=bad),self.assertRaises(Rejected):r.accept(bad)
        r=asr.IATResults();r.accept(frame(2))
        with self.assertRaisesRegex(Rejected,"out_of_order"):r.accept(frame(1))
    def test_budgets_and_invalid_shapes(self):
        for bad in (b'{}','[]','{"code":0,"code":0}',frame(text="x"*1025),frame().replace('"cw": [{"w": "', '"cw": [{"bad": "')):
            with self.subTest(bad=str(bad)[:40]),self.assertRaises(Rejected):asr.IATResults().accept(bad)
        r=asr.IATResults();r.messages=256
        with self.assertRaisesRegex(Rejected,"budget"):r.accept(frame())
        r=asr.IATResults();r.total_bytes=262144
        with self.assertRaisesRegex(Rejected,"budget"):r.accept(frame())

class FakeSocket:
    def __init__(self,mode="success"):
        self.mode=mode;self.sent=[];self.ended=asyncio.Event();self.closed=False
    async def send(self,raw):
        if self.mode=="send_error":self.ended.set();raise OSError("fake-secret")
        message=json.loads(raw);self.sent.append(message)
        if message['data']['status']==2:self.ended.set()
    def __aiter__(self):return self.receive()
    async def receive(self):
        if self.mode!="early":await self.ended.wait()
        await asyncio.sleep(0)
        if self.mode=="no_final":yield frame(status=1);return
        if self.mode=="error":yield frame().replace('"code": 0','"code": 10');return
        if self.mode=="empty":yield frame(0,'',status=2);return
        if self.mode=="empty_replacement":
            yield frame(0,'private partial transcript')
            yield frame(1,'',status=2,pgs='rpl',rg=[0,0]);return
        if self.mode=="opaque_sid":
            first=json.loads(frame(0,'测试'));first['sid']='iat-test@region.node-1_2:3/+=='
            yield json.dumps(first)
            final=json.loads(frame(1,'13800138000',status=2));final.pop('sid')
            yield json.dumps(final);return
        yield frame(0,"测试13800138000",status=2)

class Connection:
    def __init__(self,mode="success"):self.socket=FakeSocket(mode);self.calls=[]
    def __call__(self,url,**kw):self.calls.append((url,kw));return self
    async def __aenter__(self):return self.socket
    async def __aexit__(self,*args):self.socket.closed=True

class CloudTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_upload_waits_for_final_pcm_and_wipes_on_close(self):
        import threading,time
        c=Connection();provider=asr.XunfeiASR(CONFIG,c)
        with patch.dict(os.environ,ENV),patch('gateway.local_settings._store',return_value=None):
            live=asr.LiveASR(provider,threading.Event(),time.monotonic()+5)
            try:
                live.feed(b'\x01\x00'*1600)
                end=time.monotonic()+2
                while not c.socket.sent and time.monotonic()<end:await asyncio.sleep(.01)
                self.assertTrue(c.socket.sent);self.assertFalse(live.done.is_set())
                self.assertFalse(c.socket.ended.is_set())
                live.finish(bytearray(b'\x01\x00'*1600+bytes(3200)))
                self.assertEqual(await live.result(),'测试13800138000')
                self.assertEqual(b''.join(base64.b64decode(f['data']['audio']) for f in c.socket.sent),b'\x01\x00'*1600+bytes(3200))
            finally:live.close()
        self.assertFalse(live.thread.is_alive());self.assertEqual(live.pcm,bytes(6400))
        self.assertTrue(c.socket.closed);self.assertEqual(len(c.calls),1)

    async def test_live_mismatched_final_or_stop_never_sends_end_or_retries(self):
        import threading,time
        for mismatch in (False,True):
            c=Connection();stop=threading.Event()
            with patch.dict(os.environ,ENV),patch('gateway.local_settings._store',return_value=None):
                live=asr.LiveASR(asr.XunfeiASR(CONFIG,c),stop,time.monotonic()+5)
                try:
                    live.feed(b'\x02\x00'*1600)
                    end=time.monotonic()+2
                    while not c.socket.sent and time.monotonic()<end:await asyncio.sleep(.01)
                    if mismatch:
                        with self.assertRaisesRegex(Rejected,'pcm_changed'):live.finish(bytearray(6400))
                    else:stop.set()
                finally:live.close()
            self.assertFalse(live.thread.is_alive());self.assertTrue(c.socket.closed)
            self.assertFalse(c.socket.ended.is_set());self.assertEqual(len(c.calls),1)

    async def test_timer_overshoot_does_not_accumulate_across_audio_frames(self):
        c=Connection();provider=asr.XunfeiASR(CONFIG,c);elapsed=[0.0]
        provider.clock=lambda:elapsed[0]
        sleep=asyncio.sleep
        async def delayed_sleep(seconds):
            elapsed[0]+=seconds+.015
            await sleep(0)
        with patch.dict(os.environ,ENV),patch.object(asr.asyncio,'sleep',side_effect=delayed_sleep):
            await provider.recognize(PCM)
        self.assertLess(elapsed[0],.24)
        self.assertEqual(provider.diagnostic['sent_pcm_bytes'],len(PCM))
        self.assertTrue(provider.diagnostic['end_frame_sent'])

    async def test_bounded_recording_pause_uploads_tail_before_service_final(self):
        class EndpointSocket(FakeSocket):
            def __init__(self):
                super().__init__();self.silence_ms=0;self.eos_ms=2000
                self.bytes_sent=0
            async def send(self,raw):
                await super().send(raw)
                m=json.loads(raw)
                if m['data']['status']==0:self.eos_ms=m['business'].get('eos',2000)
                audio=base64.b64decode(m['data']['audio']);self.bytes_sent+=len(audio)
                self.silence_ms=self.silence_ms+len(audio)*1000//32000 if not any(audio) else 0
                if self.silence_ms>=self.eos_ms:self.ended.set()
            async def receive(self):
                await self.ended.wait()
                yield frame(0,'完整问题',status=2)
        c=Connection();c.socket=EndpointSocket();provider=asr.XunfeiASR(CONFIG,c)
        pcm=b'\x01\x00'*16000+bytes(76800)+b'\x02\x00'*16000
        with patch.dict(os.environ,ENV):
            self.assertEqual(await provider.recognize(pcm),'完整问题')
        self.assertEqual(provider.diagnostic['sent_pcm_bytes'],len(pcm))
        self.assertTrue(provider.diagnostic['end_frame_sent'])
        self.assertEqual(c.socket.sent[-1]['data']['status'],2)
        self.assertEqual(len(c.calls),1);self.assertTrue(c.socket.closed)

    async def test_empty_final_keeps_send_and_response_evidence_without_partial_text_or_retry(self):
        for mode in ('empty','empty_replacement'):
            with self.subTest(mode=mode):
                c=Connection(mode);provider=asr.XunfeiASR(CONFIG,c)
                with patch.dict(os.environ,ENV),self.assertRaisesRegex(Rejected,'^asr_empty$'):
                    await provider.recognize(PCM)
                d=provider.diagnostic
                self.assertEqual((d['pcm_bytes'],d['sent_pcm_bytes'],d['audio_frames_sent']),(6400,6400,5))
                self.assertTrue(d['end_frame_sent']);self.assertTrue(d['final_received'])
                self.assertEqual(d['response_frames'],2 if mode=='empty_replacement' else 1)
                self.assertGreater(d['response_bytes'],0);self.assertEqual(d['transcript_bytes'],0)
                self.assertEqual(d['result_segments'],1);self.assertEqual(len(c.calls),1);self.assertTrue(c.socket.closed)
                for private in ('private partial transcript','fake-session','fake-secret','authorization='):
                    self.assertNotIn(private,json.dumps(d))
    async def test_real_adapter_accepts_opaque_first_sid_and_sidless_final(self):
        c=Connection('opaque_sid')
        with patch.dict(os.environ,ENV):self.assertEqual(await asr.XunfeiASR(CONFIG,c).recognize(PCM),'测试13800138000')
        self.assertTrue(c.socket.closed);self.assertEqual(len(c.calls),1);self.assertEqual(c.socket.sent[-1]['data']['status'],2)
    async def test_stalled_transport_has_overall_deadline(self):
        class Stalled(Connection):
            async def __aenter__(self):await asyncio.Event().wait()
        timeout=asyncio.timeout
        with patch.dict(os.environ,ENV),patch.object(asr.asyncio,'timeout',side_effect=lambda _:timeout(.01)),self.assertRaises(TimeoutError):
            await asr.XunfeiASR(CONFIG,Stalled()).recognize(PCM)
    async def test_production_sender_format_pacing_and_final(self):
        c=Connection();provider=asr.XunfeiASR(CONFIG,c)
        with patch.dict(os.environ,ENV),patch.object(asr.asyncio,"sleep",wraps=asyncio.sleep) as sleep:
            self.assertEqual(await provider.recognize(PCM),"测试13800138000")
        self.assertEqual(len(c.calls),1);self.assertTrue(c.socket.closed)
        self.assertEqual([m['data']['status'] for m in c.socket.sent],[0,1,1,1,1,2])
        self.assertEqual(c.socket.sent[0]['business']['dwa'],'wpgs')
        self.assertEqual(c.socket.sent[0]['common'],{'app_id':'fake-app'})
        for m in c.socket.sent[1:]:self.assertNotIn('common',m);self.assertNotIn('business',m)
        self.assertEqual(b''.join(base64.b64decode(m['data']['audio']) for m in c.socket.sent),PCM)
        self.assertEqual(sleep.call_count,6)
        self.assertEqual(c.calls[0][1],dict(open_timeout=5,close_timeout=1,max_size=16384,max_queue=4,proxy=None))
    async def test_no_final_error_early_final_send_failure(self):
        for mode in ("no_final","error","early","send_error"):
            c=Connection(mode)
            with self.subTest(mode=mode),patch.dict(os.environ,ENV),self.assertRaises((Rejected,OSError)):await asr.XunfeiASR(CONFIG,c).recognize(PCM)
            self.assertTrue(c.socket.closed);self.assertEqual(len(c.calls),1)
    async def test_cancellation_closes_connection(self):
        c=Connection()
        with patch.dict(os.environ,ENV):
            task=asyncio.create_task(asr.XunfeiASR(CONFIG,c).recognize(bytes(256000)))
            await asyncio.sleep(.01);task.cancel()
            with self.assertRaises(asyncio.CancelledError):await task
        self.assertTrue(c.socket.closed)
    async def test_missing_credentials_before_connect(self):
        c=Connection()
        with patch.dict(os.environ,{},clear=True),self.assertRaises(Rejected):await asr.XunfeiASR(CONFIG,c).recognize(PCM)
        self.assertFalse(c.calls)

class CLITests(unittest.TestCase):
    def setUp(self):
        # CLI fixtures must not inherit the user's real managed ASR profile.
        store=patch('gateway.local_settings._store',return_value=None)
        store.start();self.addCleanup(store.stop)

    def test_cloud_cli_opaque_first_sid_and_sidless_final_redacts_and_wipes(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'config.json';path.write_text(json.dumps(dict(schema=1,provider=CONFIG)))
            pcm=bytearray([8]*6400);out=io.StringIO();connection=Connection('opaque_sid')
            with patch.dict(os.environ,{**ENV,'FERRO_ASR_TOKEN':TOKEN}),patch.object(asr.CaptureClient,'fetch_once',return_value=pcm),patch('websockets.asyncio.client.connect',connection),contextlib.redirect_stdout(out):
                self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--allow-plaintext-lan','--config',str(path),'--allow-cloud']),0)
            r=json.loads(out.getvalue());self.assertEqual(r['status'],'transcribed');self.assertEqual(r['provider'],'xunfei_iat');self.assertFalse(r['mock']);self.assertEqual(r['transcript_redacted'],'测试[数字已隐去]');self.assertEqual(r['audio_bytes'],6400);self.assertEqual(r['device_actions'],0)
            self.assertEqual(len(connection.calls),1);self.assertTrue(connection.socket.closed);self.assertEqual(pcm,PCM)
            for secret in (TOKEN,'iat-test@region.node-1_2:3/+==','fake-secret','13800138000','authorization='):self.assertNotIn(secret,out.getvalue())
    def test_sid_failure_prints_only_fixed_issue_and_wipes_pcm(self):
        out=io.StringIO();pcm=bytearray([8]*6400)
        with patch.dict(os.environ,FERRO_ASR_TOKEN=TOKEN),patch.object(asr.CaptureClient,'fetch_once',return_value=pcm),patch.object(asr.MockASR,'transcribe',side_effect=asr.ASRSessionInvalid('missing_initial')),contextlib.redirect_stdout(out):
            self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--allow-plaintext-lan']),2)
        r=json.loads(out.getvalue());self.assertEqual(r['reason'],'asr_session');self.assertEqual(r['asr_session_issue'],'missing_initial');self.assertEqual(r['failure_stage'],'asr');self.assertEqual(r['device_actions'],0);self.assertNotIn(TOKEN,out.getvalue());self.assertEqual(pcm,PCM)
        self.assertEqual(asr.ASRSessionInvalid(TOKEN).session_issue,'unknown')
    def test_bom_and_plain_local_cloud_config_reach_capture_without_network(self):
        for prefix in (b'',b'\xef\xbb\xbf'):
            with self.subTest(bom=bool(prefix)),tempfile.TemporaryDirectory() as t:
                path=Path(t)/'config.json';path.write_bytes(prefix+json.dumps(dict(schema=1,provider=CONFIG)).encode())
                out=io.StringIO()
                with patch.dict(os.environ,{**ENV,'FERRO_ASR_TOKEN':TOKEN}),patch.object(asr.CaptureClient,'fetch_once',side_effect=asr.CaptureNotReady('idle','cancelled')) as fetch,patch.object(asr.XunfeiASR,'transcribe') as transcribe,contextlib.redirect_stdout(out):
                    self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--allow-plaintext-lan','--config',str(path),'--allow-cloud']),2)
                fetch.assert_called_once();transcribe.assert_not_called()
                r=json.loads(out.getvalue());self.assertEqual(r['reason'],'capture_not_ready');self.assertEqual(r['failure_stage'],'capture_status')
    def test_local_config_errors_are_safe_and_do_not_prompt_or_fetch(self):
        for raw,reason in ((None,'asr_config_not_found'),(b'','asr_config_size'),(b'x'*4097,'asr_config_size'),(b'{"secret":"fake-secret",','asr_config_json'),(b'\xff','asr_config_json'),(b'{"schema":1,"schema":1}','asr_config_json'),(b'\xef\xbb\xbf','asr_config_json'),(b'[]','asr_config_json'),(b'{}','asr_config')):
            with self.subTest(reason=reason,raw_length=None if raw is None else len(raw)),tempfile.TemporaryDirectory() as t:
                path=Path(t)/'config.json'
                if raw is not None:path.write_bytes(raw)
                out=io.StringIO()
                with patch.object(asr.getpass,'getpass') as prompt,patch.object(asr.CaptureClient,'fetch_once') as fetch,patch.object(asr.XunfeiASR,'transcribe') as transcribe,contextlib.redirect_stdout(out):
                    self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--config',str(path),'--allow-cloud']),2)
                prompt.assert_not_called();fetch.assert_not_called();transcribe.assert_not_called()
                r=json.loads(out.getvalue());self.assertEqual(r['reason'],reason);self.assertEqual(r['failure_stage'],'config');self.assertEqual(r['device_actions'],0);self.assertNotIn('fake-secret',out.getvalue())
        with patch.object(Path,'open',side_effect=PermissionError('fake-secret')),self.assertRaisesRegex(Rejected,'asr_config_read_failed'):asr.load_config(Path('ignored'))
    def test_bom_exception_is_local_only_and_size_includes_bom(self):
        with self.assertRaises(ValueError):asr.strict_json(b'\xef\xbb\xbf{}')
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'config.json';path.write_bytes(b'\xef\xbb\xbf{}'+b' '*4092)
            with self.assertRaisesRegex(Rejected,'asr_config_size'):asr.load_config(path)
    def test_transport_failures_report_safe_stage_and_never_call_cloud_or_retry(self):
        secret='wss://invalid.test/?authorization='+TOKEN
        cases=(
            (urllib.error.HTTPError(secret,403,secret,{},None),'http_error',403),
            (urllib.error.URLError(socket.gaierror(11001,secret)),'dns_error',None),
            (urllib.error.URLError(TimeoutError(secret)),'timeout',None),
            (urllib.error.URLError(ssl.SSLError(secret)),'tls_error',None),
            (urllib.error.URLError(ConnectionRefusedError(secret)),'connection_error',None),
            (OSError(secret),'io_error',None),
        )
        for download in (False,True):
            for error,kind,http_status in cases:
                with self.subTest(download=download,kind=kind),tempfile.TemporaryDirectory() as t:
                    path=Path(t)/'config.json';path.write_text(json.dumps(dict(schema=1,provider=CONFIG)))
                    opener=Opener(*([Response(status())] if download else []),error);out=io.StringIO()
                    with patch.dict(os.environ,{**ENV,'FERRO_ASR_TOKEN':TOKEN}),patch.object(asr,'direct_opener',return_value=opener),patch.object(asr.XunfeiASR,'transcribe') as transcribe,contextlib.redirect_stdout(out),contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--allow-plaintext-lan','--config',str(path),'--allow-cloud']),2)
                    transcribe.assert_not_called();self.assertEqual(len(opener.requests),2 if download else 1)
                    r=json.loads(out.getvalue());self.assertEqual(r['reason'],'asr_or_transport_failure');self.assertEqual(r['failure_stage'],'capture_download' if download else 'capture_status');self.assertEqual(r['failure_kind'],kind);self.assertEqual(r.get('http_status'),http_status);self.assertEqual(r['device_actions'],0)
                    self.assertNotIn(TOKEN,out.getvalue());self.assertNotIn(secret,out.getvalue())
                    if download:
                        self.assertEqual(r['download_phase'],'headers');self.assertEqual(r['audio_bytes_received'],0);self.assertEqual(r['audio_bytes_expected'],6400);self.assertIsInstance(r['download_elapsed_ms'],int)
                    else:self.assertNotIn('download_phase',r)
    def test_cloud_failure_reports_asr_and_wipes_pcm_without_signed_url(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'config.json';path.write_text(json.dumps(dict(schema=1,provider=CONFIG)))
            pcm=bytearray([9]*6400);out=io.StringIO()
            with patch.dict(os.environ,{**ENV,'FERRO_ASR_TOKEN':TOKEN}),patch.object(asr.CaptureClient,'fetch_once',return_value=pcm),patch.object(asr.XunfeiASR,'transcribe',side_effect=OSError('wss://invalid.test/?authorization='+TOKEN)) as transcribe,contextlib.redirect_stdout(out):
                self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--allow-plaintext-lan','--config',str(path),'--allow-cloud']),2)
            transcribe.assert_called_once();self.assertEqual(pcm,PCM)
            r=json.loads(out.getvalue());self.assertEqual(r['failure_stage'],'asr');self.assertEqual(r['failure_kind'],'io_error');self.assertNotIn(TOKEN,out.getvalue())
    def test_dependency_and_hidden_input_failures_before_capture(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'config.json';path.write_text(json.dumps(dict(schema=1,provider=CONFIG)))
            out=io.StringIO()
            with patch.dict(os.environ,ENV),patch.dict(asr.sys.modules,{'websockets.asyncio.client':None}),patch.object(asr.CaptureClient,'fetch_once') as fetch,contextlib.redirect_stdout(out):
                self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--config',str(path),'--allow-cloud']),2)
            fetch.assert_not_called();r=json.loads(out.getvalue());self.assertEqual(r['failure_stage'],'provider_setup');self.assertEqual(r['failure_kind'],'dependency_missing')
        out=io.StringIO()
        with patch.dict(os.environ,{},clear=True),patch.object(asr.getpass,'getpass',side_effect=EOFError(TOKEN)),patch.object(asr.CaptureClient,'fetch_once') as fetch,contextlib.redirect_stdout(out):
            self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY]),2)
        fetch.assert_not_called();r=json.loads(out.getvalue());self.assertEqual(r['failure_stage'],'token_input');self.assertEqual(r['failure_kind'],'input_unavailable');self.assertNotIn(TOKEN,out.getvalue())
    def test_capture_terminal_never_calls_provider_and_prints_safe_detail(self):
        for reason in ('wake_timeout',TOKEN):
            out=io.StringIO()
            with patch.dict(os.environ,FERRO_ASR_TOKEN=TOKEN),patch.object(asr.CaptureClient,'fetch_once',side_effect=asr.CaptureNotReady('idle',reason)),patch.object(asr.MockASR,'transcribe') as transcribe,contextlib.redirect_stdout(out):
                self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--allow-plaintext-lan']),2)
            transcribe.assert_not_called();r=json.loads(out.getvalue());self.assertEqual(r['capture_state'],'idle');self.assertEqual(r['capture_reason'],reason if reason=='wake_timeout' else 'unknown');self.assertEqual(r['device_actions'],0);self.assertNotIn(TOKEN,out.getvalue())
    def test_signature_matches_official_canonical_string(self):
        now=datetime.datetime(2026,10,26,tzinfo=datetime.timezone.utc)
        url=asr.XunfeiASR(CONFIG).signed_url('fake-key','fake-secret',now)
        query=urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        expected=base64.b64encode(hmac.new(b'fake-secret',b'host: iat-api.xfyun.cn\ndate: Mon, 26 Oct 2026 00:00:00 GMT\nGET /v2/iat HTTP/1.1',hashlib.sha256).digest()).decode()
        self.assertIn('signature="'+expected+'"',base64.b64decode(query['authorization'][0]).decode())
    def test_mock_cli_only_redacted_output_and_buffer_wiped(self):
        pcm=bytearray([1]*6400);out=io.StringIO()
        with patch.dict(os.environ,FERRO_ASR_TOKEN=TOKEN),patch.object(asr.CaptureClient,'fetch_once',return_value=pcm),contextlib.redirect_stdout(out):
            self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--allow-plaintext-lan']),0)
        result=json.loads(out.getvalue());self.assertEqual(result['device_actions'],0);self.assertTrue(result['mock']);self.assertNotIn(TOKEN,out.getvalue());self.assertEqual(pcm,PCM)
    def test_cloud_requires_opt_in_before_fetch(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'config.json';path.write_text(json.dumps(dict(schema=1,provider=CONFIG)))
            with patch.object(asr.CaptureClient,'fetch_once') as fetch,contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--config',str(path)]),2)
            fetch.assert_not_called()
    def test_exception_output_cannot_leak_token_or_signed_url(self):
        out=io.StringIO()
        with patch.dict(os.environ,FERRO_ASR_TOKEN=TOKEN),patch.object(asr.CaptureClient,'fetch_once',side_effect=OSError(TOKEN)),contextlib.redirect_stdout(out):
            self.assertEqual(asr.main(['--device-url','http://localhost','--capture-id',IDENTITY,'--allow-plaintext-lan']),2)
        self.assertNotIn(TOKEN,out.getvalue());self.assertEqual(json.loads(out.getvalue())['reason'],'asr_or_transport_failure')

if __name__=='__main__':unittest.main()
