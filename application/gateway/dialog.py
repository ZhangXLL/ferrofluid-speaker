"""Stage 4, explicitly armed half-duplex dialog. No boot/restore replay.

Reuses stage-2 Gateway policy/ledger and stage-3 one-shot capture/ASR. The
device's private lease selects cloud instead of local MultiNet for each turn.
"""
from __future__ import annotations
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.request
import uuid
from .asr import CaptureClient, CaptureNotReady, HEX, MockASR, XunfeiASR, load_config, redact, capture_progress, safe_failure
from .core import Gateway, Ledger, MockProvider, Policy, Rejected, canonical, strict_json, validate_session
from .providers import CompatibleProvider, direct_opener, direct_url

def clean(text):
    if not isinstance(text,str) or not 0<len(text.encode())<=512 or any(ord(c)<32 for c in text):
        raise Rejected("dialog_text_limit")
    return text.strip().rstrip("。！？!?.").strip()

def name_value(text):
    text=clean(text)
    for prefix in ("命名为","名字叫","叫作"):
        if text.startswith(prefix):text=text[len(prefix):].strip();break
    # Names are data, never interpolated into a console/script/tool command.
    if not text or len(text.encode())>24 or any(c.isspace() for c in text) or any(c in text for c in ',，。！？!?;；:"{}[]'):
        raise Rejected("learning_name_limit")
    return text

class DialogOperationTimeout(Rejected):
    """Fixed diagnostics from a correlated, locally validated result only."""
    def __init__(self, elapsed_ms, last=None):
        super().__init__('dialog_result_timeout_no_replay')
        self.details={'operation_elapsed_ms':max(0,min(180000,int(elapsed_ms)))}
        if last:self.details['last_result']=dict(last)

def result_snapshot(result, status):
    """No text, reason, URL, token, or arbitrary upstream keys."""
    out={'finished':result['finished']}
    if -0x80000000<=result['error']<=0x7fffffff:out['error']=result['error']
    if result.get('status') in ('pending','accepted','acknowledged','rejected','error','timeout','unknown','played','cancelled'):
        out['status']=result['status']
    session=result.get('tts_session')
    if type(session) is int and 0<session<=0xffffffff:out['tts_session']=session
    for field in ('active','playback_guard'):
        if type(status.get(field)) is bool:out[field]=status[field]
    return out

class DialogClient:
    def __init__(self,url,token,session_id,capture_id,*,allow_plaintext=False,opener=None,clock=time.monotonic,sleep=time.sleep):
        p=direct_url(url,("http","https"))
        if p.path not in ("","/") or (p.scheme=="http" and not allow_plaintext):raise Rejected("dialog_requires_tls_or_explicit_lan")
        if any(not isinstance(v,str) or not HEX.fullmatch(v) for v in (token,session_id,capture_id)):raise Rejected("dialog_identity")
        self.base=url.rstrip('/');self.token=token;self.session_id=session_id;self.capture_id=capture_id
        self.allow_plaintext=allow_plaintext;self.opener=opener or direct_opener();self.clock=clock;self.sleep=sleep
        self.posts=0
    def _http(self,path,body=None,private=True):
        headers={"Accept":"application/json"}
        if private:headers["Authorization"]="Bearer "+self.token
        data=None if body is None else canonical(body).encode()
        if data is not None:
            if len(data)>768:raise Rejected("dialog_payload_size")
            headers["Content-Type"]="application/json"
        request=urllib.request.Request(self.base+path,data,headers)
        with self.opener.open(request,timeout=3) as response:
            if response.status!=200:raise Rejected("dialog_http")
            result=strict_json(response.read(16385),16384)
        return result
    def _validate(self,s):
        if type(s.get("schema")) is not int or s["schema"]!=1 or s.get("session_id")!=self.session_id:
            raise Rejected("dialog_session_changed")
        if type(s.get("active")) is not bool or not isinstance(s.get("capture_id"),str) or not HEX.fullmatch(s["capture_id"]):raise Rejected("dialog_status")
        if type(s.get("turn")) is not int or not 1<=s["turn"]<=8 or not isinstance(s.get("steps"),list) or len(s["steps"])>8:raise Rejected("dialog_status")
        return s
    def status(self):return self._validate(self._http("/api/dialog/status"))
    def call(self,op,*,request_id=None,timeout=15,**payload):
        rid=request_id or "dlg-"+uuid.uuid4().hex
        body=dict(schema=1,session_id=self.session_id,capture_id=self.capture_id,request_id=rid,op=op,**payload)
        started=self.clock();deadline=started+timeout
        last=None
        def expired():
            if self.clock()>=deadline:raise DialogOperationTimeout((self.clock()-started)*1000,last)
        expired()  # Do not submit an operation whose local budget is already gone.
        # Exactly one POST. A missing reply is UNKNOWN; never auto-retry it.
        self.posts+=1
        s=self._validate(self._http("/api/dialog",body))
        while True:
            matches=[v for v in s["steps"] if isinstance(v,dict) and v.get("request_id")==rid]
            if len(matches)!=1:raise Rejected("dialog_result_missing_or_duplicate")
            r=matches[0]
            if r.get("op")!=op or type(r.get("finished")) is not bool or type(r.get("error")) is not int:raise Rejected("dialog_result_identity")
            if s['capture_id']!=self.capture_id and not (op=='listen' and r['finished'] and r.get('status')=='acknowledged'):
                raise Rejected('dialog_capture_changed')
            last=result_snapshot(r,s)
            expired()  # A late played response is evidence, never on-time success.
            if r["finished"]:
                if not isinstance(r.get("status"),str) or r["status"] not in ("acknowledged","rejected","error","timeout","unknown","played","cancelled"):raise Rejected("dialog_terminal")
                if op=="listen" and r["status"]=="acknowledged":
                    if s["capture_id"]==self.capture_id:raise Rejected("dialog_capture_not_advanced")
                    self.capture_id=s["capture_id"]
                elif s["capture_id"]!=self.capture_id:raise Rejected("dialog_capture_changed")
                return r
            if not s["active"]:raise Rejected("dialog_closed")
            self.sleep(min(.15,max(0,deadline-self.clock())));expired();s=self.status()
    def wait_guard(self,timeout=4):
        end=self.clock()+timeout
        while self.clock()<end:
            s=self.status()
            if s["capture_id"]!=self.capture_id or not s["active"]:raise Rejected("dialog_closed_or_changed")
            if s.get("playback_guard") is False:return
            self.sleep(.1)
        raise Rejected("playback_guard_not_cleared")

class DialogCommandTransport:
    """Stage-2 transport contract using the private capture-bound ingress.

    Execution still uses S3's original MQTT-source dispatcher, generation,
    deadline, revision/CRC authorization and existing result consumer.
    """
    def __init__(self,client,device_id):self.client=client;self.device_id=device_id;self.sent=False
    def prepare(self):
        s=self.client._http('/api/status',private=False).get('mqtt')
        validate_session(s,int(time.time()*1000))
        if s["device_id"]!=self.device_id:raise Rejected("device_identity_changed")
        return s
    def send_once(self,body,session):
        if self.sent:raise Rejected("single_send_only")
        self.sent=True
        remaining=(body["expires_at_unix_ms"]-int(time.time()*1000))/1000
        if not 0<remaining<=5:raise Rejected("execution_expired_before_send")
        r=self.client.call("execute",timeout=remaining,request_id=body["request_id"],target=body["target"],action=body["action"],
            revision=body["args"].get("ir_revision",0),crc=body["args"].get("ir_crc",0),
            generation=session["generation"],mqtt_session=session["session_id"],expires_at_unix_ms=body["expires_at_unix_ms"])
        if r.get("mqtt_session")!=session["session_id"]:raise Rejected("execution_session_changed")
        return {**r,"schema":1,"device_id":self.device_id,"session_id":r["mqtt_session"]}

def expect_library(r,*,state=None,tx=None):
    if r.get("status")!="acknowledged" or r.get("error")!=0 or type(r.get("library_error")) is not int or r["library_error"]!=0:raise Rejected("learning_result_unknown_or_failed")
    if tx is not None and r.get("tx")!=tx:raise Rejected("learning_transaction_changed")
    if state is not None and r.get("library_state")!=state:raise Rejected("learning_state")
    return r

def active_policy(base,records):
    """Only explicit ACTIVE bindings add exact names, never model proposals.

    Existing configured references retain their revision/CRC pin. A changed
    pin needs manual review instead of silently retargeting an old alias.
    """
    devices=[dict(d) for d in base.devices.values()]
    by_target={d["target"]:d for d in devices}
    for record in records:
        if record["state"]!=4:continue
        target="ir_"+str(record["id"])
        if target in by_target:
            old=by_target[target]
            if old["ir_revision"]!=record["revision"] or old["ir_crc"]!=record["crc"]:raise Rejected("directory_policy_stale")
            continue
        if any(record["name"] in (d["name"],*d["aliases"]) for d in devices):raise Rejected("directory_alias_conflict")
        d=dict(target=target,name=record["name"],aliases=[record["name"]],actions=["toggle"],ir_revision=record["revision"],ir_crc=record["crc"])
        devices.append(d);by_target[target]=d
    return Policy(devices)

class Dialog:
    def __init__(self,client,policy,provider,ledger,asr,device_id,*,capture_factory=CaptureClient,clock=time.monotonic,sleep=time.sleep,emit=None):
        self.client=client;self.policy=policy;self.provider=provider;self.ledger=ledger;self.asr=asr;self.device_id=device_id
        self.capture_factory=capture_factory;self.clock=clock;self.sleep=sleep;self.emit=emit or (lambda r:None)
        self.last_effect="none";self.effect_result=None;self.failure_stage="dialog_status"
    def capture_stage(self, phase):
        """Optional fixed-phase timing hook; no audio or transcript argument."""
        pass
    def capture(self,*,preserve_punctuation=False):
        client=self.capture_factory(self.client.base,self.client.token,self.client.capture_id,self.client.allow_plaintext,progress=capture_progress)
        pcm=None
        try:
            self.failure_stage="capture_status"
            self.capture_stage('capture')
            try:pcm=client.fetch_once()
            except Exception:
                self.failure_stage=getattr(client,"stage","capture_status")
                if self.failure_stage not in ("capture_status","capture_download"):self.failure_stage="capture_status"
                raise
            self.failure_stage="asr"
            self.capture_stage('asr')
            raw=self.asr.transcribe(pcm)
            text=clean(raw)
            if preserve_punctuation:text=raw.strip()
            self.emit(dict(status="transcribed",transcript_redacted=redact(text),capture_id=self.client.capture_id))
            return text
        finally:
            if pcm is not None:pcm[:]=bytes(len(pcm))
    def speak(self,text,*,follow=False,request_id=None,timeout=62,guard_timeout=None,deadline=None):
        self.failure_stage="tts"
        identity={} if request_id is None else {"request_id":request_id}
        r=self.client.call("speak",text=text,timeout=timeout,**identity)
        if r.get("status")!="played" or r.get("error")!=0 or type(r.get("tts_session")) is not int or not r["tts_session"]:
            # Only fixed protocol enums/integers, never arbitrary cloud text.
            self.emit(dict(status="tts_failed",tts_status=r.get("status") if r.get("status") in ("rejected","error","timeout","unknown","cancelled","played") else "invalid",
                tts_error=r.get("error") if type(r.get("error")) is int else None,
                tts_session=r.get("tts_session") if type(r.get("tts_session")) is int else None))
            raise Rejected("tts_not_played_no_followup")
        if deadline is not None:
            guard_timeout=min(4,deadline-self.clock())
            if guard_timeout<=0:raise Rejected("dialog_result_timeout_no_replay")
        if guard_timeout is None:self.client.wait_guard()
        else:self.client.wait_guard(timeout=guard_timeout)
        self.emit(dict(status="played",tts_session=r["tts_session"]))
        if follow:
            n=self.client.call("listen")
            if n.get("status")!="acknowledged":raise Rejected("followup_not_started")
        return r
    def directory(self,*,request_id=None,timeout=15):
        identity={} if request_id is None else {"request_id":request_id,"timeout":timeout}
        r=expect_library(self.client.call("directory",**identity))
        ds=r.get("devices")
        if not isinstance(ds,list) or len(ds)>16:raise Rejected("directory_unavailable")
        self.ir_capacity=r.get("capacity",4)
        if type(self.ir_capacity) is not int or self.ir_capacity not in (4,16) or len(ds)>self.ir_capacity:raise Rejected("directory_unavailable")
        for d in ds:
            if not isinstance(d,dict) or type(d.get("id")) is not int or not 16<=d["id"]<=254 or type(d.get("revision")) is not int or not 1<=d["revision"]<=0xffffffff or type(d.get("crc")) is not int or not 0<=d["crc"]<=0xffffffff or d.get("state") not in (3,4):raise Rejected("directory_record")
            name_value(d.get("name"))
        return ds
    def unique_name(self,name,records):
        name=name_value(name)
        aliases={word for d in self.policy.devices.values() for word in (d["name"],*d["aliases"])}
        if name in aliases or any(name==d["name"] for d in records):raise Rejected("learning_name_conflict")
        return name
    def learning(self,initial):
        records=self.directory()
        if len(records)>=self.ir_capacity:raise Rejected("learning_library_full")
        proposed=None
        match=re.fullmatch(r"记录红外[，,]?命名为(.+)",initial)
        if match:proposed=self.unique_name(match[1],records)
        # Prepare before starting the existing ten-second IR worker window.
        # Starting BEGIN before a network TTS could consume the entire window.
        self.speak("请准备遥控器，播报结束两秒后，按一次遥控按键。")
        begin=expect_library(self.client.call("learn"),state=1)
        tx=begin.get("tx")
        if type(tx) is not int or not 1<=tx<=0xffffffff:raise Rejected("learning_tx")
        self.last_effect="learning_started";self.effect_result=dict(tx=tx)
        # BEGIN persists a waterline; it never transmits IR. Ask only after its
        # actual reply. Failure leaves TEMP/LOST for explicit status/cancel.
        end=self.clock()+10;record=None
        for _ in range(8):
            if self.clock()>=end:break
            r=expect_library(self.client.call("learn_status",tx=tx),tx=tx)
            if r.get("library_state")==2:record=r;break
            if r.get("library_state")!=1:raise Rejected("learning_capture_failed")
            self.sleep(1)
        if record is None:raise Rejected("learning_capture_timeout")
        if proposed is None:
            self.speak("已采集红外，请说命名为，加上名称。",follow=True)
            answer=self.capture()
            if answer in ("取消","取消学习"):
                expect_library(self.client.call("cancel",tx=tx),tx=tx);self.speak("已取消学习，原有记录保留。");return dict(status="cancelled",tx=tx)
            proposed=self.unique_name(answer,records)
            self.speak(f"命名为{proposed}。确认保存并授权切换吗？请说确认或取消。",follow=True)
            answer=self.capture()
        else:
            self.speak(f"命名为{proposed}。确认保存并授权切换吗？请说确认或取消。",follow=True)
            answer=self.capture()
        if answer in ("取消","取消学习"):
            expect_library(self.client.call("cancel",tx=tx),tx=tx);self.speak("已取消学习，原有记录保留。");return dict(status="cancelled",tx=tx)
        if answer not in ("确认","确认保存","确认保存并授权切换"):raise Rejected("learning_confirmation_required")
        # Exactly one COMMIT performs SAVE then BIND on the existing worker.
        # A partial/unknown result never retries, deletes or rewrites the record.
        committed=expect_library(self.client.call("commit",tx=tx,text=proposed,confirm=True),state=4,tx=tx)
        if committed.get("name")!=proposed or type(committed.get("id")) is not int or not 16<=committed["id"]<=254 or type(committed.get("revision")) is not int or not 1<=committed["revision"]<=0xffffffff or type(committed.get("crc")) is not int or not 0<=committed["crc"]<=0xffffffff:raise Rejected("learning_commit_identity")
        self.last_effect="saved";self.effect_result={k:committed[k] for k in ("tx","id","revision","crc","name")}
        self.speak("已保存并授权切换，没有发送红外指令。")
        return dict(status="saved",**self.effect_result)
    def run(self,*,execute=False,tts=False):
        key="dialog-"+self.client.session_id
        fp=hashlib.sha256(canonical(dict(schema=1,device=self.device_id,capture=self.client.capture_id,policy=self.policy.revision,execute=execute,tts=tts)).encode()).hexdigest()
        old=self.ledger.claim(key,fp)
        if old:
            return {**old,"status":"unknown" if old["status"] in ("pending","dispatching") else old["status"],"reason":"session_already_claimed_no_replay","duplicate":True}
        result=dict(status="rejected",session_id=self.client.session_id)
        try:
            s=self.client.status()
            if not s["active"] or s["capture_id"]!=self.client.capture_id or s["turn"]!=1:raise Rejected("dialog_fresh_session_required")
            text=self.capture()
            if not execute:
                # Dry mode never POSTs, speaks, learns, saves or arms a followup.
                result=Gateway(self.policy,self.provider,self.ledger).run(text,"voice-"+self.client.capture_id)
            elif not tts:raise Rejected("dialog_tts_explicit_permission_required")
            else:
                self.ledger.save(key,dict(status="dispatching",session_id=self.client.session_id))
                self.failure_stage="device_status"
                identity=self.client._http('/api/status',private=False).get('mqtt',{})
                if identity.get("device_id")!=self.device_id:raise Rejected("device_identity_changed")
                if text=="记录红外" or re.fullmatch(r"记录红外[，,]?命名为.+",text):result=self.learning(text)
                elif text in ("取消","结束对话"):
                    self.speak("对话已结束。");result=dict(status="cancelled")
                else:
                    self.failure_stage="directory"
                    current_policy=active_policy(self.policy,self.directory())
                    self.failure_stage="command"
                    r=Gateway(current_policy,self.provider,self.ledger).run(text,"voice-"+self.client.capture_id,execute=True,transport=DialogCommandTransport(self.client,self.device_id))
                    self.effect_result=r;self.last_effect="command_"+r["status"]
                    if r["status"]=="acknowledged":speech="已发送切换指令，设备实际状态未知。" if r["plan"]["action"]=="toggle" else "音乐命令已获执行端确认。"
                    elif r["status"]=="unknown":speech="执行结果未知，请先核对设备，不会自动重发。"
                    else:speech="这次指令未获执行确认，请核对后重试。"
                    self.speak(speech);result=r
                # Successful close is itself correlated, no recorder is rearmed.
                self.failure_stage="close"
                self.client.call("close")
        except Exception as error:
            result=dict(status="unknown" if self.last_effect!="none" else "rejected",reason=str(error) if isinstance(error,Rejected) else "dialog_runtime_failure",
                effect=self.last_effect,effect_result=self.effect_result)
            if not isinstance(error,Rejected):
                result.update(failure_stage=self.failure_stage,**safe_failure(error))
            elif isinstance(error,CaptureNotReady):
                result.update(failure_stage=self.failure_stage,capture_state=error.capture_state,capture_reason=error.capture_reason)
            # No cleanup POST after unknown transport: user uses dialog_cancel.
        result["session_id"]=self.client.session_id
        self.ledger.save(key,result)
        return result

def main(argv=None):
    p=argparse.ArgumentParser(description="第4项；默认只采音/ASR/受限提议，不连接执行入口。先在S3 dialog_arm。")
    p.add_argument("--device-url",required=True);p.add_argument("--session-id",required=True);p.add_argument("--capture-id",required=True)
    p.add_argument("--token-env",default="FERRO_ASR_TOKEN");p.add_argument("--allow-plaintext-lan",action="store_true")
    p.add_argument("--config",type=Path,default=Path(__file__).with_name("config.example.json"))
    p.add_argument("--asr-config",type=Path,default=None)
    p.add_argument("--ledger",type=Path,default=Path(__file__).with_name(".state")/"dialog.sqlite3")
    p.add_argument("--execute",action="store_true");p.add_argument("--allow-cloud",action="store_true");p.add_argument("--allow-device-tts",action="store_true",help="显式允许原板上讯飞TTS，可能计费")
    a=p.parse_args(argv);ledger=None
    try:
        config=strict_json(a.config.read_bytes(),16384)
        if set(config)!={"schema","provider","device","mqtt","devices"} or type(config["schema"]) is not int or config["schema"]!=1:raise Rejected("config_schema")
        policy=Policy(config["devices"])
        pc=config["provider"]
        if pc=={"kind":"mock"}:provider=MockProvider()
        elif isinstance(pc,dict) and pc.get("kind")=="compatible" and a.allow_cloud:provider=CompatibleProvider(pc)
        else:raise Rejected("provider_not_explicitly_enabled")
        c=load_config(a.asr_config)
        if set(c)!={"schema","provider"} or type(c["schema"]) is not int or c["schema"]!=1:raise Rejected("asr_config")
        if c["provider"]=={"kind":"mock"}:asr=MockASR()
        elif a.allow_cloud:asr=XunfeiASR(c["provider"]);asr.credentials()
        else:raise Rejected("asr_cloud_not_enabled")
        if a.execute and (not a.allow_device_tts or isinstance(asr,MockASR)):raise Rejected("real_execution_requires_real_asr_and_explicit_tts")
        if a.execute and not isinstance(asr,MockASR):
            from websockets.asyncio.client import connect  # verify dependency before consuming PCM
        device=config["device"]
        if not isinstance(device,dict) or set(device)!={"device_id","status_url"} or not isinstance(device["device_id"],str) or not re.fullmatch(r"[0-9a-f]{12}",device["device_id"]):raise Rejected("configure_device_identity")
        configured=direct_url(device["status_url"],("http","https"));actual=direct_url(a.device_url,("http","https"))
        if (configured.scheme,configured.hostname,configured.port,configured.path)!=(actual.scheme,actual.hostname,actual.port,"/api/status"):raise Rejected("dialog_device_config_mismatch")
        token=os.environ.get(a.token_env) or getpass.getpass("本轮dialog token（输入隐藏）: ")
        client=DialogClient(a.device_url,token,a.session_id,a.capture_id,allow_plaintext=a.allow_plaintext_lan)
        ledger=Ledger(a.ledger)
        emit=lambda r:print(json.dumps(r,ensure_ascii=False),flush=True)
        r=Dialog(client,policy,provider,ledger,asr,config["device"]["device_id"],emit=emit).run(execute=a.execute,tts=a.allow_device_tts)
        emit(r);return 0 if r["status"] in ("dry_run","acknowledged","saved","cancelled") else 2
    except KeyboardInterrupt:
        print('{"status":"cancelled","reason":"use_dialog_cancel_on_device"}');return 2
    except Exception as error:
        print(json.dumps(dict(status="rejected",reason=str(error) if isinstance(error,Rejected) else "dialog_configuration_or_transport_failure",**({} if isinstance(error,Rejected) else safe_failure(error))),ensure_ascii=False));return 2
    finally:
        if ledger:ledger.close()

if __name__=="__main__":raise SystemExit(main())
