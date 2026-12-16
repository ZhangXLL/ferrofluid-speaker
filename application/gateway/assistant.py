"""5B-1 bounded semantic round. No memory, re-arm, replay or tool loop."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid
import warnings

from .asr import ASRSessionInvalid, CaptureNotReady, MockASR, XunfeiASR, load_config, safe_failure
from .assistant_provider import AssistantFailure, AssistantResult, CompatibleAssistantProvider, load_assistant_config
from .chat import ASR_REJECTION_REASONS
from .chat_provider import ChatFailure, valid_text
from .core import Gateway, Ledger, ON_OFF, Policy, Rejected, canonical, strict_json
from .dialog import Dialog, DialogClient, DialogCommandTransport, DialogOperationTimeout, active_policy
from .providers import direct_url
from .conversation_words import MUSIC_SHORT


def capability_snapshot(base, records):
    """Configured dynamic IR pins must still exist and be ACTIVE this round."""
    if len({r["id"] for r in records}) != len(records):
        raise AssistantFailure("assistant_directory_duplicate")
    active = {"ir_" + str(r["id"]): r for r in records if r["state"] == 4}
    for target in base.devices:
        if target.startswith("ir_") and target not in active:
            raise AssistantFailure("assistant_directory_not_active")
    policy = active_policy(base, sorted(records, key=lambda r: r["id"]))
    identity = hashlib.sha256(canonical(dict(policy=policy.revision,
        records=sorted(records, key=lambda r: r["id"]))).encode()).hexdigest()
    return policy, identity


def semantic_check(text, policy, decision):
    """Conservative veto after model understanding; never routes by keywords.

    This only denies tool proposals. It never creates an action or upgrades a
    user statement to telemetry. Novel natural expressions still rely on the
    configured model, with Policy remaining the execution authority.
    """
    if decision.kind != "tool_call":
        return decision
    plan = policy.validate(decision.proposal())
    if (re.search(r"不|别|没|未|无需|禁止|勿|取消|do\s+not|don['’]?t|never", text, re.I)
            or re.search(r"[?？]|是什么意思|什么含义|为何|为什么|如何|怎么|能否|可否|是否|吗|么|\b(?:what|why|how|can|could|would)\b", text, re.I)
            or re.search(r"并且|然后|同时|以及|再|并|和|另外|顺便|接着|\b(?:and|then|also)\b", text, re.I)
            or re.search(r"那盏|那台|那个|它|刚才|之前|\b(?:it|that|previous)\b", text, re.I)
            or re.search(r"亮着|灭着|开着|关着|正在|已经|现在是|没有播放|is\s+(?:on|off|playing)", text, re.I)):
        return AssistantResult("clarify", text="请单独说出明确的一个操作，本轮不会执行。")
    if re.search(r"[，,；;“”‘’\"']|如果|假如|假设|例如|比如|提到|意思|说|确认|同意|\b(?:if|unless|example|quote|confirm)\b", text, re.I):
        return AssistantResult("clarify", text="请单独说出明确的一个操作，本轮不会执行。")
    operations = re.findall(r"切换|切一下|切一次|切个|切一回|变换|播放|暂停|停止|下一首|上一首|toggle", text, re.I)
    if len(operations) > 1:
        return AssistantResult("clarify", text="请一次只提出一个操作，本轮不会执行。")
    if plan["action"] == "toggle" and ON_OFF.search(text):
        return AssistantResult("clarify", text="台灯目前只能切换，无法保证开关状态，请明确说切换。")
    # A named authorized target must be present in this single utterance. No
    # cross-round pronoun resolution, arbitrary target selection or hallucination.
    from .conversation_words import named_targets
    mentioned = named_targets(text,policy.devices.values())
    device = policy.devices[plan["target"]]
    names = (device["name"], *device["aliases"])
    normalized = text.strip().rstrip("。.!！")
    if plan["target"] == "speaker":
        named = any(n in text for n in (*names, "音乐", "这首", "歌曲", "一首"))
        action_words = {"play": r"播放|放一首|放首|播一首|开始音乐",
                        "pause": r"暂停|停一下|停一停", "next": r"下一首|换一首|换首",
                        "previous": r"上一首", "stop": r"停止|停掉"}
        if not re.search(action_words[plan["action"]], text):named = False
        if normalized in MUSIC_SHORT and MUSIC_SHORT[normalized] != plan["action"]:
            named = False
    else:
        named = plan["target"] in mentioned
        if not re.search(r"切换|切一下|切一次|切个|切一回|变换|toggle|switch", text, re.I):
            named = False
    other_targets = mentioned - {plan["target"]}
    if not named or other_targets:
        return AssistantResult("clarify", text="请明确当前授权设备和一个操作，本轮不会执行。")
    return decision


def checked_decision(provider, text, policy, *, timeout=None):
    text = valid_text(text, 512, "assistant_input_invalid")
    result = provider.decide(text, policy, timeout=timeout)
    if not isinstance(result, AssistantResult):
        raise AssistantFailure("assistant_result_invalid")
    if result.kind != "tool_call" and re.search(
            r"已经|已(?:经)?(?:打开|关闭|开灯|关灯|切换|播放|暂停|停止|发送)|操作成功|执行成功|\b(?:turned|switched|sent|executed)\b",
            result.text, re.I):
        return AssistantResult("clarify", text="本轮尚未执行设备操作，无法确认设备状态。")
    return semantic_check(text, policy, result)


def result_speech(result):
    if result["status"] == "acknowledged":
        return ("已发送一次切换指令，请确认设备状态。" if result["plan"]["action"] == "toggle"
                else "音乐命令已获执行端确认，实际播放状态请观察。")
    if result["status"] == "unknown":
        return "执行结果未知，请先核对设备，不会自动重发。"
    return "这次指令未获执行确认，不会自动重发。"


class AcceptedProposal:
    def __init__(self, decision):self.decision = decision
    def propose(self, text, policy):return self.decision.proposal()


class CheckedTransport(DialogCommandTransport):
    def __init__(self, owner):
        super().__init__(owner.client, owner.device_id)
        self.owner = owner

    def prepare(self):
        self.owner.recheck()
        return self.owner.identity()

    def send_once(self, body, session):
        # Last possible host-side boundary, after Gateway's ledger commit.
        self.owner.recheck()
        current = self.owner.identity()
        if any(current[k] != session[k] for k in ("device_id", "session_id", "generation")):
            raise AssistantFailure("assistant_mqtt_session_changed")
        self.owner.live()
        self.owner.remaining()
        body["expires_at_unix_ms"] = min(body["expires_at_unix_ms"],
            int(time.time()*1000 + self.owner.remaining()*1000))
        self.owner.steps[body["request_id"]] = "execute"
        self.owner.effect_attempted = True
        return super().send_once(body, session)


class AssistantDialog(Dialog):
    def mark_phase(self, name):
        now=self.clock()
        if self.phase is not None:
            self.phase_ms[self.phase]=self.phase_ms.get(self.phase,0)+max(0,min(180000,int((now-self.phase_started)*1000)))
        self.phase,self.phase_started=name,now

    def capture_stage(self, phase):
        self.mark_phase(phase)

    def remaining(self):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise AssistantFailure("assistant_turn_expired")
        return remaining

    def live(self):
        self.remaining()
        s = self.client.status()
        if (s.get("session_id") != self.session_id or self.client.session_id != self.session_id
                or s.get("capture_id") != self.capture_id or self.client.capture_id != self.capture_id
                or s.get("active") is not True or type(s.get("turn")) is not int or s["turn"] != 1
                or s.get("playback_guard") is not False or not isinstance(s.get("steps"), list)):
            raise AssistantFailure("assistant_session_not_fresh_or_cancelled")
        # Production GET returns only the latest step; accept only owned,
        # completed operations. A fresh round must have an empty step list.
        for step in s["steps"]:
            if (not isinstance(step, dict) or step.get("request_id") not in self.steps
                    or self.steps[step["request_id"]] != step.get("op")
                    or step.get("finished") is not True):
                raise AssistantFailure("assistant_foreign_or_pending_step")
        self.remaining()
        return s

    def identity(self):
        self.live()
        identity = DialogCommandTransport(self.client, self.device_id).prepare()
        selected = {k: identity[k] for k in ("device_id", "session_id", "generation")}
        if self.mqtt_identity is not None and selected != self.mqtt_identity:
            raise AssistantFailure("assistant_mqtt_session_changed")
        self.remaining()
        return identity

    def snapshot(self):
        self.live()
        self.failure_stage = "directory"
        rid = "dir-" + uuid.uuid4().hex
        records = self.directory(request_id=rid, timeout=min(12, self.remaining()))
        self.steps[rid] = "directory"
        self.live()
        return capability_snapshot(self.policy, records)

    def recheck(self):
        self.live()
        policy, identity = self.snapshot()
        if identity != self.snapshot_id:
            raise AssistantFailure("assistant_directory_changed")
        self.identity()
        return policy

    def run(self, *, execute=False, tts=False, text=None):
        if not tts or (text is None and isinstance(self.asr, MockASR)) or (execute and text is not None):
            raise AssistantFailure("assistant_voice_requires_real_asr_and_explicit_tts")
        self.session_id, self.capture_id = self.client.session_id, self.client.capture_id
        key = "dialog-" + self.session_id
        fp = hashlib.sha256(canonical(dict(schema=1, mode="assistant", device=self.device_id,
            capture=self.capture_id, policy=self.policy.revision, execute=execute, tts=tts)).encode()).hexdigest()
        old = self.ledger.claim(key, fp)
        if old:
            return {**old, "status": "unknown" if old["status"] in ("pending", "dispatching") else old["status"],
                    "reason": "session_already_claimed_no_replay", "duplicate": True}
        started=self.clock();self.deadline = started + 50
        self.phase=None;self.phase_started=started;self.phase_ms={};tts_budget_ms=None
        self.steps = {};self.mqtt_identity = None;self.effect_attempted = False;self.speak_sent = False
        self.failure_stage = "dialog_status";self.effect_result = None
        self.request_id = "assistant-" + uuid.uuid4().hex
        result = dict(status="rejected", reason="assistant_incomplete")
        try:
            self.mark_phase('initial_status')
            initial = self.identity()
            self.mqtt_identity = {k: initial[k] for k in ("device_id", "session_id", "generation")}
            if text is None:
                self.mark_phase('capture')
                text = self.capture(preserve_punctuation=True)
            self.mark_phase('initial_directory')
            self.live()
            current, self.snapshot_id = self.snapshot()
            self.failure_stage = "llm"
            self.mark_phase('llm')
            decision = checked_decision(self.provider, text, current, timeout=self.remaining())
            self.mark_phase('post_model_validation')
            self.recheck()
            result = dict(status="ready", kind=decision.kind, truncated=decision.truncated)
            speech = decision.text
            if decision.kind == "tool_call":
                if not execute:
                    result.update(status="dry_run", plan=current.validate(decision.proposal()))
                    return result  # no execute, TTS or summary in proposal-only voice mode
                self.failure_stage = "command"
                self.mark_phase('command')
                self.ledger.save(key, dict(status="dispatching", request_id=self.request_id))
                command = Gateway(current, AcceptedProposal(decision), self.ledger).run(
                    text, "voice-" + self.capture_id, execute=True, transport=CheckedTransport(self))
                self.effect_result = command
                result["tool_result"] = command
                self.live()
                speech = result_speech(command)
                if self.provider.summarize_result:
                    self.failure_stage = "summary"
                    self.mark_phase('summary')
                    try:
                        self.recheck()
                        self.provider.summarize(text, current, decision, command, timeout=self.remaining())
                        result["summary"] = "received_template_authoritative"
                    except (Exception, KeyboardInterrupt) as error:
                        if isinstance(error, KeyboardInterrupt):raise
                        result["summary"] = "failed_template_authoritative"
                    # Summary never replaces true-result speech or reaches Gateway.
                    self.live()
            self.mark_phase('pre_speech_validation')
            self.recheck()
            # Deterministic result templates retain their full fact boundary.
            # Model text has already passed configured UTF-8/character limits.
            if len(speech.encode()) > 192:
                raise AssistantFailure("assistant_speech_limit")
            self.failure_stage = "tts"
            self.ledger.save(key, dict(status="dispatching", request_id=self.request_id,
                device_actions=int(self.effect_attempted)))
            self.live()
            remaining = self.remaining()
            tts_budget_ms=max(0,int(remaining*1000))
            self.mark_phase('tts')
            self.steps[self.request_id] = "speak"
            self.speak_sent = True
            completion = self.speak(speech, request_id=self.request_id, timeout=remaining, deadline=self.deadline)
            self.remaining()
            result.update(status="played", reply=speech, tts_session=completion["tts_session"])
        except KeyboardInterrupt:
            result.update(status="unknown" if self.effect_attempted or self.speak_sent else "cancelled",
                          reason="assistant_cancelled")
        except Exception as error:
            # Only known local codes escape; arbitrary exception text stays private.
            code = str(error) if isinstance(error, (AssistantFailure, ChatFailure)) else "assistant_round_failure"
            if self.failure_stage == "asr" and isinstance(error, Rejected) and str(error) in ASR_REJECTION_REASONS:
                code = str(error)
            if isinstance(error, Rejected) and str(error) in {"device_offline_or_clock", "device_identity_changed",
                "device_clock_skew", "directory_policy_stale", "tts_not_played_no_followup",
                "playback_guard_not_cleared", "dialog_result_timeout_no_replay"}:code = str(error)
            result.update(status="unknown" if self.effect_attempted or self.speak_sent else "rejected",
                          reason=code, failure_stage=self.failure_stage)
            if isinstance(error, ChatFailure):result.update(error.details)
            if isinstance(error, DialogOperationTimeout):result['operation_diagnostic']=error.details
            if isinstance(error, CaptureNotReady):result.update(capture_state=error.capture_state, capture_reason=error.capture_reason)
            if isinstance(error, ASRSessionInvalid):result["asr_session_issue"] = error.session_issue
            if not isinstance(error, Rejected):result.update(safe_failure(error))
        finally:
            work_finished=self.clock();self.mark_phase('cleanup')
            cleanup = "unconfirmed"
            try:
                s = self.client.status()
                if (s.get("session_id") == self.session_id and s.get("capture_id") == self.capture_id
                        and self.client.session_id == self.session_id and self.client.capture_id == self.capture_id):
                    if s.get("active") is False:cleanup = "already_closed"
                    elif s.get("active") is True:
                        closed = self.client.call("close", request_id=self.request_id + "-close")
                        if closed.get("status") == "acknowledged" and closed.get("error") == 0:cleanup = "closed"
            except Exception:pass
            cleanup_finished=self.clock();self.mark_phase(None)
            result['timing']={'turn_budget_ms':50000,'work_elapsed_ms':max(0,min(180000,int((work_finished-started)*1000))),
                'cleanup_elapsed_ms':max(0,min(180000,int((cleanup_finished-work_finished)*1000))),
                'budget_exhausted':work_finished>=self.deadline,'phases_ms':dict(self.phase_ms)}
            if tts_budget_ms is not None:result['timing']['tts_budget_ms']=tts_budget_ms
            result.update(mode="assistant", session_id=self.session_id, capture_id=self.capture_id,
                          request_id=self.request_id, device_actions=int(self.effect_attempted), cleanup=cleanup)
            if self.speak_sent and result["status"] != "played":
                result["recovery"] = "check_tts_status_then_dialog_cancel_no_replay"
            elif self.effect_attempted and result["status"] != "played":
                result["recovery"] = "check_device_result_no_replay"
            # Identifiers/outcomes only. No transcript, reply, model history or tool-body.
            saved = {k: result[k] for k in ("status", "kind", "request_id", "session_id",
                "capture_id", "device_actions", "cleanup") if k in result}
            self.ledger.save(key, saved)
        return result


def load_policy(path):
    try:
        with path.open("rb") as source:raw = source.read(16385)
        if not 0 < len(raw) <= 16384:raise ValueError()
        config = strict_json(raw.removeprefix(b"\xef\xbb\xbf"), 16384)
    except (OSError, ValueError, UnicodeError):
        raise AssistantFailure("assistant_policy_config") from None
    if (set(config) != {"schema", "provider", "device", "mqtt", "devices"}
            or type(config["schema"]) is not int or config["schema"] != 1):
        raise AssistantFailure("assistant_policy_config")
    return config, Policy(config["devices"])


def parse_dialog_arm(line):
    """Parse one console line as data; never echo or persist its token."""
    if not isinstance(line, str) or len(line) > 1024:
        raise AssistantFailure("assistant_arm_input_invalid")
    line = line.strip()
    match = re.fullmatch(
        r"DIALOG ARMED[ \t]+session_id=([0-9a-f]{32})[ \t]+"
        r"capture_id=([0-9a-f]{32})[ \t]+token=([0-9a-f]{32})"
        r"(?:[ \t]+lease_ms=[0-9]{1,6}; next wake selects cloud, no local replay)?", line)
    if not match:
        raise AssistantFailure("assistant_arm_input_invalid")
    return match.groups()


def read_dialog_arm():
    # Refuse getpass's echoed-input fallback if the terminal cannot hide input.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            line = getpass.getpass("准备就绪。请在串口执行一次dialog_arm，再粘贴整行DIALOG ARMED（输入隐藏）: ")
    except getpass.GetPassWarning:
        raise AssistantFailure("assistant_arm_hidden_input_unavailable") from None
    except EOFError:
        raise AssistantFailure("assistant_arm_input_missing") from None
    return parse_dialog_arm(line)


def main(argv=None):
    p = argparse.ArgumentParser(description="5B-1单轮语义；文字只dry-run，真实语音需独立授权。")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--text");source.add_argument("--voice", action="store_true");source.add_argument("--check-config", action="store_true")
    source.add_argument("--check-voice-config", action="store_true", help="离线检查语音配置/进程凭据/依赖；不提示token、不连接设备或云")
    p.add_argument("--assistant-config", type=Path, default=None)
    p.add_argument("--config", type=Path, default=None)
    p.add_argument("--asr-config", type=Path, default=None)
    p.add_argument("--allow-cloud", action="store_true");p.add_argument("--execute", action="store_true")
    p.add_argument("--verify-tool-contract", action="store_true", help="文字模式回传模拟dry_run结果，仅验证供应商合同，无设备")
    p.add_argument("--allow-device-tts", action="store_true");p.add_argument("--allow-plaintext-lan", action="store_true")
    p.add_argument("--device-url");p.add_argument("--session-id");p.add_argument("--capture-id")
    p.add_argument("--token-env", default="FERRO_ASR_TOKEN")
    p.add_argument("--paste-arm", action="store_true", help="先预检并等待隐藏粘贴整行DIALOG ARMED，自动读取本轮ID/token")
    p.add_argument("--conversation", action="store_true", help="5B-2显式有界多轮；无自动arm")
    p.add_argument("--speaker-id", help="显式所属音响/会话作用域，不是声纹认证")
    p.add_argument("--context-config", type=Path, help="5B-2有界上下文配置；不保存聊天")
    p.add_argument("--ledger", type=Path, default=Path(__file__).with_name(".state") / "dialog.sqlite3")
    args = p.parse_args(argv);ledger = None
    emit = lambda r: print(json.dumps(r, ensure_ascii=False), flush=True)
    startup_stage = "policy_config"
    try:
        if args.paste_arm and (not args.voice or args.session_id is not None or args.capture_id is not None):
            raise AssistantFailure("assistant_arm_input_mode_invalid")
        from .local_settings import tool_config_path
        config, policy = load_policy(args.config if args.config is not None else tool_config_path())
        startup_stage = "assistant_config"
        provider_type = CompatibleAssistantProvider
        if args.conversation:
            from .conversation_provider import ConversationProvider
            from .conversation_context import load_limits
            limits = load_limits(args.context_config)
            provider_type = ConversationProvider
            if args.verify_tool_contract or not (args.text is not None or args.voice or args.check_config or args.check_voice_config):
                raise AssistantFailure("conversation_mode_invalid")
            if args.text is not None or args.voice:
                from .conversation_context import Scope
                Scope(config["device"]["device_id"], args.speaker_id, "preflight")
        elif args.context_config is not None or args.speaker_id is not None:
            raise AssistantFailure("conversation_mode_required")
        provider = provider_type(load_assistant_config(args.assistant_config))
        if args.check_config:
            emit(dict(status="configuration_valid", mode="assistant", device_actions=0, cloud_calls=0));return 0
        if args.verify_tool_contract and args.text is None:
            raise AssistantFailure("assistant_contract_check_requires_text")
        if not args.check_voice_config and not args.allow_cloud:raise AssistantFailure("assistant_cloud_not_enabled")
        if args.text is not None and (args.execute or args.allow_device_tts):
            raise AssistantFailure("assistant_text_dry_run_only")
        startup_stage = "llm_credentials"
        provider.credentials()
        if args.text is not None:
            startup_stage = "llm_proposal"
            if args.conversation:
                from .conversation import Conversation
                from .conversation_context import Context, Scope
                conversation = Conversation(provider, context=Context(limits))
                scope = Scope(config["device"]["device_id"], args.speaker_id, uuid.uuid4().hex)
                text = args.text
                try:
                    for turn in range(1, limits.max_turns + 1):
                        outcome = conversation.decide(text, policy, policy.revision, scope, turn)
                        decision = outcome.decision
                        result = dict(status="dry_run", mode="conversation", turn=turn, kind=decision.kind,
                            device_actions=0, capability_source="configured_snapshot_not_live")
                        if decision.kind == "tool_call":result["plan"] = policy.validate(decision.proposal())
                        else:result.update(reply=decision.text, reason=outcome.reason)
                        emit(result)
                        if not outcome.follow or turn == limits.max_turns:break
                        try:text = input("下一句（确认/取消/清除历史；Ctrl+Z结束）: ")
                        except EOFError:break
                finally:conversation.context.clear()
                return 0
            decision = checked_decision(provider, args.text, policy)
            result = dict(status="dry_run", mode="assistant", kind=decision.kind, device_actions=0,
                          capability_source="configured_snapshot_not_live")
            if decision.kind == "tool_call":
                result["plan"] = policy.validate(decision.proposal())
                if args.verify_tool_contract:
                    facts = dict(status="dry_run", plan=result["plan"], physical_state="unknown")
                    provider.summarize(args.text, policy, decision, facts)
                    result["tool_contract"] = "proposal_and_simulated_result_returned"
            else:result.update(reply=decision.text, truncated=decision.truncated)
            if args.verify_tool_contract and decision.kind != "tool_call":
                raise AssistantFailure("assistant_contract_check_no_tool_proposed")
            emit(result);return 0
        startup_stage = "voice_permissions"
        if not args.check_voice_config and not args.allow_device_tts:raise AssistantFailure("assistant_explicit_tts_required")
        startup_stage = "device_config"
        device = config["device"]
        if (not isinstance(device, dict) or set(device) != {"device_id", "status_url"}
                or not isinstance(device["device_id"], str) or not re.fullmatch(r"[0-9a-f]{12}", device["device_id"])):
            raise AssistantFailure("assistant_device_config")
        configured = direct_url(device["status_url"], ("http", "https"))
        device_url = args.device_url
        if device_url is None:
            device_url = configured._replace(path='', query='', fragment='').geturl()
        actual = direct_url(device_url, ("http", "https"))
        if (configured.scheme, configured.hostname, configured.port, configured.path) != (actual.scheme, actual.hostname, actual.port, "/api/status"):
            raise AssistantFailure("assistant_device_config_mismatch")
        startup_stage = "asr_config"
        asr_config = load_config(args.asr_config)
        if (set(asr_config) != {"schema", "provider"} or type(asr_config["schema"]) is not int
                or asr_config["schema"] != 1 or asr_config["provider"] == {"kind": "mock"}):
            raise AssistantFailure("assistant_real_asr_required")
        startup_stage = "asr_provider"
        asr = XunfeiASR(asr_config["provider"])
        startup_stage = "asr_credentials"
        asr.credentials()
        startup_stage = "dependency"
        from websockets.asyncio.client import connect
        if args.check_voice_config:
            emit(dict(status="voice_configuration_valid", mode="assistant", cloud_calls=0, device_actions=0))
            return 0
        if args.paste_arm:
            startup_stage = "arm_input"
            args.session_id, args.capture_id, token = read_dialog_arm()
        else:
            startup_stage = "token_input"
            token = os.environ.get(args.token_env) or getpass.getpass("本轮dialog token（输入隐藏）: ")
        startup_stage = "dialog_client"
        client = DialogClient(device_url, token, args.session_id, args.capture_id, allow_plaintext=args.allow_plaintext_lan)
        startup_stage = "ledger"
        ledger = Ledger(args.ledger)
        startup_stage = "dialog_round"
        if args.conversation:
            from .conversation_dialog import ConversationDialog
            dialog = ConversationDialog(client, policy, provider, ledger, asr, device["device_id"],
                emit=emit, speaker_id=args.speaker_id, limits=limits)
        else:dialog = AssistantDialog(client, policy, provider, ledger, asr, device["device_id"], emit=emit)
        result = dialog.run(execute=args.execute, tts=True)
        emit(result)
        ok = result["status"] in ("played", "dry_run") and result["cleanup"] in ("closed", "already_closed")
        if "tool_result" in result and result["tool_result"]["status"] != "acknowledged":ok = False
        if any(t.get("tool_result", {}).get("status", "acknowledged") != "acknowledged" for t in result.get("turns", [])):ok = False
        return 0 if ok else 2
    except KeyboardInterrupt:
        emit(dict(status="cancelled", reason="assistant_cancelled", device_actions=0));return 2
    except Exception as error:
        # Preserve only known local ASR configuration codes. Arbitrary
        # exceptions may include credentials, URLs or a response body.
        asr_codes = {"asr_config_not_found", "asr_config_read_failed", "asr_config_size", "asr_config_json",
                     "asr_provider_config", "asr_env_name", "asr_credentials_missing_or_invalid"}
        reason = (str(error) if isinstance(error, ChatFailure) or
                  isinstance(error, Rejected) and str(error) in asr_codes
                  else "assistant_configuration_or_runtime_failure")
        result = dict(status="rejected", reason=reason, device_actions=0, failure_stage=startup_stage)
        if isinstance(error, ChatFailure):result.update(error.details)
        elif not isinstance(error, Rejected):result.update(safe_failure(error))
        if args.check_voice_config:result["cloud_calls"] = 0
        emit(result);return 2
    finally:
        if ledger:ledger.close()


if __name__ == "__main__":
    raise SystemExit(main())
