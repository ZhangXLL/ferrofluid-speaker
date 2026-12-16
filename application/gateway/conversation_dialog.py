"""Opt-in bounded continuation using the original lease, executor and audio."""
import hashlib
import uuid

from .assistant import AssistantDialog, AcceptedProposal, CheckedTransport, result_speech
from .assistant_provider import AssistantFailure
from .asr import ASRSessionInvalid, CaptureNotReady, MockASR, safe_failure
from .chat import ASR_REJECTION_REASONS
from .chat_provider import ChatFailure
from .conversation import Conversation
from .conversation_context import Context, Limits, Scope
from .core import Gateway, Rejected, canonical
from .dialog import DialogOperationTimeout


class ConversationDialog(AssistantDialog):
    def __init__(self, *args, speaker_id, limits=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.limits = limits or Limits()
        self.scope = Scope(self.device_id, speaker_id, self.client.session_id)
        self.conversation = Conversation(self.provider, context=Context(self.limits, self.clock))
        self.state = "waiting_input"

    def live(self):
        self.remaining()
        s = self.client.status()
        if (s.get("session_id") != self.session_id or self.client.session_id != self.session_id
                or s.get("capture_id") != self.capture_id or self.client.capture_id != self.capture_id
                or s.get("active") is not True or type(s.get("turn")) is not int or s["turn"] != self.turn
                or s.get("playback_guard") is not False or not isinstance(s.get("steps"), list)
                or len(s["steps"]) > 8):
            raise AssistantFailure("assistant_session_not_fresh_or_cancelled")
        for step in s["steps"]:
            if (not isinstance(step, dict) or step.get("request_id") not in self.steps
                    or self.steps[step["request_id"]] != step.get("op")
                    or step.get("finished") is not True
                    or "turn" in step and (type(step["turn"]) is not int or
                        step["turn"] != self.step_turns[step["request_id"]])):
                raise AssistantFailure("assistant_foreign_or_pending_step")
        self.remaining()
        return s

    def snapshot(self):
        # Register turn before the inherited final live() inspects this step.
        original = self.directory
        def directory(*, request_id, timeout):
            self.step_turns[request_id] = self.turn
            return original(request_id=request_id, timeout=timeout)
        self.directory = directory
        try:return super().snapshot()
        finally:self.directory = original

    def recheck(self):
        policy = super().recheck()
        expiry = getattr(self, "evidence_expiry", None)
        if expiry is not None and self.clock() >= expiry:
            raise AssistantFailure("conversation_execution_evidence_expired")
        return policy

    def run(self, *, execute=False, tts=False, text=None):
        if text is not None or not tts or isinstance(self.asr, MockASR):
            raise AssistantFailure("assistant_voice_requires_real_asr_and_explicit_tts")
        self.session_id, self.capture_id = self.client.session_id, self.client.capture_id
        if self.scope.session != self.session_id:raise AssistantFailure("conversation_scope_invalid")
        key = "dialog-" + self.session_id
        fp = hashlib.sha256(canonical(dict(schema=1, mode="conversation", device=self.device_id,
            speaker=self.scope.speaker, capture=self.capture_id, policy=self.policy.revision,
            execute=execute, tts=tts, limits=vars(self.limits))).encode()).hexdigest()
        old = self.ledger.claim(key, fp)
        if old:return {**old, "status": "unknown" if old["status"] in ("pending", "dispatching") else old["status"],
            "reason": "session_already_claimed_no_replay", "duplicate": True}
        started = self.clock()
        session_end = started + self.limits.session_seconds
        self.deadline = min(started + 50, session_end)
        self.phase = None;self.phase_started = started;self.phase_ms = {}
        self.turn = 1;self.steps = {};self.step_turns = {};self.mqtt_identity = None
        self.effect_attempted = False;self.speak_sent = False
        self.request_id = "conversation-" + uuid.uuid4().hex
        result = dict(status="rejected", turns=[], device_actions=0)
        capture_key = None
        capture_done = False
        try:
            self.mark_phase("initial_status")
            initial = self.identity()
            self.mqtt_identity = {k: initial[k] for k in ("device_id", "session_id", "generation")}
            while self.turn <= self.limits.max_turns:
                # S3 caches 32 operations per lease, not 32 per turn. Reserve
                # worst-case eight operations + one close before taking audio.
                if len(self.steps) > 23:
                    result.update(status="played", stop_reason="operation_limit");break
                self.request_id = "conversation-" + uuid.uuid4().hex
                self.effect_attempted = False;self.speak_sent = False
                self.evidence_expiry = None
                self.state = "waiting_input"
                capture_key = "dialog-capture-" + self.capture_id
                capture_done = False
                old = self.ledger.claim(capture_key, hashlib.sha256(canonical(dict(
                    session=self.session_id, device=self.device_id, speaker=self.scope.speaker,
                    turn=self.turn, execute=execute)).encode()).hexdigest())
                if old:raise AssistantFailure("conversation_capture_already_claimed")
                self.mark_phase("capture")
                try:
                    text = self.capture(preserve_punctuation=True)
                except CaptureNotReady as error:
                    if self.turn == 1 or error.capture_state != "idle" or error.capture_reason != "no_speech":
                        raise
                    # Silence after a completed response is an ordinary end,
                    # not a paid retry or a reason to replay the last action.
                    self.conversation.context.clear()
                    self.ledger.save(capture_key, dict(status="cancelled", request_id=self.request_id,
                        capture_id=self.capture_id, device_actions=0))
                    capture_done = True
                    result.update(status="played", stop_reason="silence_timeout", capture_reason="no_speech")
                    break
                self.mark_phase("initial_directory")
                current, self.snapshot_id = self.snapshot()
                self.state = "model_processing";self.failure_stage = "llm"
                self.mark_phase("llm")
                outcome = self.conversation.decide(text, current, self.snapshot_id, self.scope,
                    self.turn, timeout=self.remaining())
                self.evidence_expiry = outcome.expires_at
                self.mark_phase("post_model_validation")
                self.recheck()  # discards late/cancelled/model-time directory changes
                decision = outcome.decision
                self.state = "pending_confirmation" if self.conversation.context.pending else (
                    "pending_clarification" if decision.kind == "clarify" else "ready")
                turn_result = dict(turn=self.turn, capture_id=self.capture_id, request_id=self.request_id,
                    kind=decision.kind, device_actions=0, reason=outcome.reason)
                if outcome.pending_id:turn_result["pending_id"] = outcome.pending_id
                if decision.kind == "tool_call":turn_result["model_tool_call_id"] = decision.tool_call_id
                speech = decision.text
                if decision.kind == "tool_call":
                    if not execute:
                        turn_result.update(status="dry_run", plan=current.validate(decision.proposal()))
                        result["turns"].append(turn_result)
                        self.ledger.save(capture_key, {k: turn_result[k] for k in ("status", "request_id", "capture_id", "device_actions")})
                        capture_done = True
                        result.update(status="dry_run", stop_reason="proposal_only");break
                    self.state = "executing";self.failure_stage = "command"
                    self.mark_phase("command")
                    self.ledger.save(key, dict(status="dispatching", request_id=self.request_id,
                        device_actions=result["device_actions"]))
                    owner = self
                    class Transport(CheckedTransport):
                        def send_once(self, body, session):
                            owner.step_turns[body["request_id"]] = owner.turn
                            return super().send_once(body, session)
                    command = Gateway(current, AcceptedProposal(decision), self.ledger).run(
                        outcome.execution_text, "voice-" + self.capture_id, execute=True, transport=Transport(self))
                    turn_result.update(tool_result=command, device_actions=int(self.effect_attempted))
                    result["device_actions"] += int(self.effect_attempted)
                    speech = result_speech(command)
                    self.evidence_expiry = None  # result speech reports the already-submitted fact
                self.mark_phase("pre_speech_validation")
                result["turns"].append(turn_result)  # preserve action evidence if speech fails
                self.recheck()
                if len(speech.encode()) > 192:raise AssistantFailure("assistant_speech_limit")
                self.failure_stage = "tts";self.state = "playing"
                self.steps[self.request_id] = "speak";self.step_turns[self.request_id] = self.turn
                self.ledger.save(capture_key, dict(status="dispatching", request_id=self.request_id,
                    capture_id=self.capture_id, device_actions=int(self.effect_attempted)))
                self.live()
                self.speak_sent = True;self.mark_phase("tts")
                turn_result["tts_budget_ms"] = max(0, int(self.remaining() * 1000))
                completion = self.speak(speech, request_id=self.request_id,
                    timeout=self.remaining(), deadline=self.deadline)
                self.remaining()
                turn_result.update(status="played", tts_session=completion["tts_session"], reply=speech)
                self.ledger.save(capture_key, {k: turn_result[k] for k in ("status", "request_id", "capture_id", "device_actions")})
                capture_done = True
                result["status"] = "played"
                if (not outcome.follow or self.turn == self.limits.max_turns
                        or "tool_result" in turn_result and turn_result["tool_result"]["status"] != "acknowledged"
                        or len(self.steps) > 22):
                    result["stop_reason"] = outcome.reason or "bounded_end";break
                # The original speak() has required played and wait_guard.
                # Revalidate again; listen shares the OLD remaining deadline.
                self.state = "waiting_guard";self.live()
                rid = "listen-" + uuid.uuid4().hex
                self.steps[rid] = "listen";self.step_turns[rid] = self.turn
                previous = self.capture_id
                self.failure_stage = "listen";self.mark_phase("listen")
                listen_started = self.clock()
                nxt = self.client.call("listen", request_id=rid, timeout=min(12, self.remaining()))
                if (nxt.get("status") != "acknowledged" or nxt.get("error") != 0
                        or self.client.capture_id == previous):
                    raise AssistantFailure("conversation_followup_not_fresh")
                self.remaining()  # late listen never earns a new turn budget
                self.capture_id = self.client.capture_id;self.turn += 1
                self.deadline = min(listen_started + 50, session_end)
                self.live()  # exact next turn, owned previous listen only
            self.state = "closed"
        except KeyboardInterrupt:
            result.update(status="unknown" if self.effect_attempted or self.speak_sent else "cancelled",
                reason="assistant_cancelled");self.state = "cancelled"
        except Exception as error:
            safe_codes = ASR_REJECTION_REASONS | {"device_offline_or_clock", "device_identity_changed",
                "device_clock_skew", "directory_policy_stale", "tts_not_played_no_followup",
                "playback_guard_not_cleared", "dialog_result_timeout_no_replay", "dialog_capture_changed",
                "dialog_session_changed", "dialog_closed", "dialog_capture_not_advanced",
                "dialog_closed_or_changed", "dialog_result_missing_or_duplicate", "dialog_result_identity",
                "dialog_terminal", "dialog_status", "directory_unavailable", "directory_record",
                "learning_result_unknown_or_failed", "turn_id_conflict", "ledger_full", "capture_not_ready"}
            result.update(status="unknown" if self.effect_attempted or self.speak_sent else "rejected",
                reason=str(error) if isinstance(error, ChatFailure) or isinstance(error, Rejected) and str(error) in safe_codes
                    else "conversation_round_failure",
                failure_stage=self.failure_stage)
            if isinstance(error, ChatFailure):result.update(error.details)
            if isinstance(error, DialogOperationTimeout):result["operation_diagnostic"] = error.details
            if isinstance(error, CaptureNotReady):result.update(capture_state=error.capture_state, capture_reason=error.capture_reason)
            if isinstance(error, ASRSessionInvalid):result["asr_session_issue"] = error.session_issue
            if not isinstance(error, Rejected):result.update(safe_failure(error))
        finally:
            self.conversation.context.clear()
            if result["turns"] and "status" not in result["turns"][-1]:
                result["turns"][-1]["status"] = result["status"]
            if capture_key and not capture_done and result.get("reason") != "conversation_capture_already_claimed":
                self.ledger.save(capture_key, dict(status=result["status"], request_id=self.request_id,
                    capture_id=capture_key[len("dialog-capture-"):], device_actions=int(self.effect_attempted)))
            finished = self.clock();self.mark_phase("cleanup")
            cleanup = "unconfirmed"
            try:
                s = self.client.status()
                # A failed listen may have advanced capture before its response
                # was lost. Never close a replacement capture/session blindly.
                if (s.get("session_id") == self.session_id == self.client.session_id
                        and s.get("capture_id") == self.capture_id == self.client.capture_id):
                    if s.get("active") is False:cleanup = "already_closed"
                    elif s.get("active") is True:
                        closed = self.client.call("close", request_id=self.request_id + "-close")
                        if closed.get("status") == "acknowledged" and closed.get("error") == 0:cleanup = "closed"
            except Exception:pass
            self.mark_phase(None)
            result.update(mode="conversation", session_id=self.session_id, capture_id=self.capture_id,
                cleanup=cleanup, state=self.state, timing=dict(turn_budget_ms=50000,
                    session_budget_ms=self.limits.session_seconds * 1000,
                    work_elapsed_ms=max(0, int((finished-started)*1000)), phases_ms=self.phase_ms))
            if self.speak_sent and result["status"] != "played":
                result["recovery"] = "check_tts_status_then_dialog_cancel_no_replay"
            if cleanup in ("closed", "already_closed"):
                result["state"] = "cancelled" if result.get("reason") == "assistant_cancelled" else "closed"
            self.ledger.save(key, {k: result[k] for k in ("status", "session_id", "capture_id", "device_actions", "cleanup")})
        return result
