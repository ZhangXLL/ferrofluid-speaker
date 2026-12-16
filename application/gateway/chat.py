"""5A explicit single-turn text/voice chat. Never executes device tools."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid

from .asr import ASRSessionInvalid, CaptureNotReady, MockASR, XunfeiASR, load_config, safe_failure
from .chat_provider import ChatFailure, CompatibleChatProvider, load_chat_config
from .core import Ledger, Rejected, canonical
from .dialog import Dialog, DialogClient


# Fixed production ASR rejection codes only. Never expose arbitrary exception
# messages, signed URLs, credentials or provider response bodies.
ASR_REJECTION_REASONS = frozenset((
    "pcm_size", "asr_credentials_missing_or_invalid", "asr_after_final",
    "asr_text_frame", "asr_response_budget", "asr_service_error", "asr_session",
    "asr_session_changed", "asr_status", "asr_result", "asr_segment",
    "asr_word", "asr_text", "asr_segment_conflict", "asr_out_of_order",
    "asr_segment_mode", "asr_replacement", "transcript_limit", "asr_no_final",
    "asr_early_final", "asr_empty"))


class ChatDialog(Dialog):
    """Reuses capture + real played/guard gate; never uses Dialog.run/tools."""
    def __init__(self, client, provider, ledger, asr, device_id, **kwargs):
        super().__init__(client, None, provider, ledger, asr, device_id, **kwargs)
        self.request_id = "chat-" + uuid.uuid4().hex
        self.speak_sent = False

    def live(self):
        if self.clock() >= self.deadline:
            raise ChatFailure("chat_turn_expired")
        s = self.client.status()
        if (s.get("session_id") != self.client.session_id or s.get("capture_id") != self.client.capture_id
                or s.get("active") is not True or type(s.get("turn")) is not int or s["turn"] != 1
                or s.get("playback_guard") is not False or s.get("steps") != []):
            raise ChatFailure("chat_session_not_fresh_or_cancelled")
        if self.clock() >= self.deadline:
            raise ChatFailure("chat_turn_expired")
        return s

    def run(self, *, tts=False):
        if not tts or isinstance(self.asr, MockASR):
            raise ChatFailure("chat_voice_requires_real_asr_and_explicit_tts")
        # Same session namespace as stage 4: changing modes cannot replay it.
        key = "dialog-" + self.client.session_id
        fingerprint = hashlib.sha256(canonical(dict(mode="chat", schema=1, device=self.device_id,
            capture=self.client.capture_id)).encode()).hexdigest()
        old = self.ledger.claim(key, fingerprint)
        if old:
            return {**old, "status": "unknown" if old["status"] in ("pending", "dispatching") else old["status"],
                    "reason": "session_already_claimed_no_replay", "duplicate": True, "device_actions": 0}
        self.speak_sent = False
        self.request_id = "chat-" + uuid.uuid4().hex
        self.deadline = self.clock() + 50  # conservative local bound; S3 enforces actual arm+60s/lease+180s
        result = dict(status="rejected", reason="chat_incomplete")
        try:
            self.failure_stage = "dialog_status"
            self.live()
            identity = self.client._http("/api/status", private=False).get("mqtt", {})
            if identity.get("device_id") != self.device_id:
                raise ChatFailure("device_identity_changed")
            self.client.wait_guard()
            text = self.capture()
            self.failure_stage = "llm"
            self.live()
            answer = self.provider.reply(text)
            self.live()  # cancelled/expired/new capture while model was running -> discard
            self.failure_stage = "tts"
            self.ledger.save(key, dict(status="dispatching", request_id=self.request_id, device_actions=0))
            self.live()  # no model text is ever sent to Gateway/Policy/execute
            self.speak_sent = True
            # Reuse the existing terminal and playback-tail checks exactly.
            completion = self.speak(answer["text"], request_id=self.request_id)
            result = dict(status="played", reply=answer["text"], truncated=answer["truncated"],
                          tts_session=completion["tts_session"])
        except KeyboardInterrupt:
            result = dict(status="cancelled", reason="chat_cancelled")
        except Exception as error:
            known_reasons = {"tts_not_played_no_followup", "playback_guard_not_cleared",
                "dialog_closed_or_changed", "dialog_result_timeout_no_replay", "dialog_closed",
                "dialog_session_changed", "capture_wait_timeout", "capture_not_ready"}
            if self.failure_stage == "asr":
                known_reasons.update(ASR_REJECTION_REASONS)
            result = dict(status="unknown" if self.speak_sent else "rejected",
                reason=str(error) if isinstance(error, ChatFailure) or isinstance(error, Rejected) and str(error) in known_reasons else "chat_voice_failure",
                failure_stage=self.failure_stage)
            if isinstance(error, CaptureNotReady):
                result.update(capture_state=error.capture_state, capture_reason=error.capture_reason)
            if isinstance(error, ASRSessionInvalid):
                result["asr_session_issue"] = error.session_issue
            if isinstance(error, ChatFailure):
                result.update(error.details)
            if not isinstance(error, Rejected):
                result.update(safe_failure(error))
        finally:
            # One best-effort close, never repost a missing speak, never re-arm.
            # Revalidate identity first; never close a replacement session.
            cleanup = "unconfirmed"
            try:
                state = self.client.status()
                if (state.get("session_id") == self.client.session_id and state.get("capture_id") == self.client.capture_id):
                    if state.get("active") is False:
                        cleanup = "already_closed"
                    elif state.get("active") is True:
                        closed = self.client.call("close", request_id=self.request_id + "-close")
                        if closed.get("status") == "acknowledged" and closed.get("error") == 0:
                            cleanup = "closed"
            except Exception:
                pass
            result.update(mode="chat", session_id=self.client.session_id, capture_id=self.client.capture_id,
                request_id=self.request_id, device_actions=0, cleanup=cleanup)
            if self.speak_sent and result["status"] != "played":
                result["recovery"] = "check_tts_status_then_dialog_cancel_no_replay"
            # Deduplication metadata only; no transcript, reply or history in DB.
            self.ledger.save(key, {k: v for k, v in result.items() if k != "reply"})
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="5A单轮聊天；文字和语音均需显式允许云调用，无设备工具。")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--text")
    source.add_argument("--voice", action="store_true")
    parser.add_argument("--chat-config", type=Path, default=Path(__file__).with_name("chat.config.example.json"))
    parser.add_argument("--allow-cloud", action="store_true")
    parser.add_argument("--device-url");parser.add_argument("--device-id")
    parser.add_argument("--session-id");parser.add_argument("--capture-id")
    parser.add_argument("--token-env", default="FERRO_ASR_TOKEN")
    parser.add_argument("--allow-plaintext-lan", action="store_true")
    parser.add_argument("--allow-device-tts", action="store_true")
    parser.add_argument("--asr-config", type=Path, default=None)
    parser.add_argument("--ledger", type=Path, default=Path(__file__).with_name(".state") / "dialog.sqlite3")
    args = parser.parse_args(argv)
    ledger = None
    emit = lambda value: print(json.dumps(value, ensure_ascii=False), flush=True)
    try:
        if not args.allow_cloud:
            raise ChatFailure("chat_cloud_not_enabled")
        provider = CompatibleChatProvider(load_chat_config(args.chat_config))
        provider.credentials()  # before consuming any device capture
        if args.text is not None:
            answer = provider.reply(args.text)
            emit(dict(status="answered", reply=answer["text"], truncated=answer["truncated"], mode="chat", device_actions=0))
            return 0
        if (not args.allow_device_tts or not isinstance(args.device_id, str)
                or not re.fullmatch(r"[0-9a-f]{12}", args.device_id)):
            raise ChatFailure("chat_voice_requires_device_identity_and_explicit_tts")
        config = load_config(args.asr_config)
        if set(config) != {"schema", "provider"} or type(config["schema"]) is not int or config["schema"] != 1 or config["provider"] == {"kind": "mock"}:
            raise ChatFailure("chat_voice_requires_real_asr")
        asr = XunfeiASR(config["provider"])
        asr.credentials()
        from websockets.asyncio.client import connect  # fail before fetching PCM
        token = os.environ.get(args.token_env) or getpass.getpass("本轮dialog token（输入隐藏）: ")
        client = DialogClient(args.device_url, token, args.session_id, args.capture_id, allow_plaintext=args.allow_plaintext_lan)
        ledger = Ledger(args.ledger)
        result = ChatDialog(client, provider, ledger, asr, args.device_id, emit=emit).run(tts=True)
        emit(result)
        return 0 if result["status"] == "played" and result["cleanup"] in ("closed", "already_closed") else 2
    except KeyboardInterrupt:
        emit(dict(status="cancelled", reason="chat_cancelled", device_actions=0));return 2
    except Exception as error:
        emit(dict(status="rejected", reason=str(error) if isinstance(error, ChatFailure) else "chat_configuration_or_runtime_failure",
                  device_actions=0, **(error.details if isinstance(error, ChatFailure) else {} if isinstance(error, Rejected) else safe_failure(error))))
        return 2
    finally:
        if ledger:
            ledger.close()


if __name__ == "__main__":
    raise SystemExit(main())
