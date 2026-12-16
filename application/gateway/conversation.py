"""5B-2 bounded context coordinator, with no cloud/device calls by itself."""
from dataclasses import dataclass
import re

from .assistant import checked_decision, semantic_check
from .assistant_provider import AssistantFailure, AssistantResult
from .chat_provider import valid_text
from .conversation_context import Context, Question
from .conversation_provider import Intent
from .core import ON_OFF
from .conversation_words import spoken_request,ACTION_LABEL,named_targets

PRONOUN = re.compile(r"刚才那个|之前那个|那盏灯|那台音响|那台|那个|那盏|它|刚才的|之前的|\b(?:it|that|previous)\b", re.I)
UNSAFE = re.compile(r"不|别|没|未|无需|禁止|勿|取消|do\s+not|don['’]?t|never|[?？]|是什么意思|什么含义|为何|为什么|如何|怎么|能否|可否|是否|吗|么|并且|然后|同时|以及|并|和|另外|顺便|接着|[；;“”‘’\"']|如果|假如|假设|例如|比如|提到|意思|解释|说|确认|同意|\b(?:what|why|how|can|could|would|and|then|also|if|unless|example|quote|confirm)\b", re.I)
REPORT = re.compile(r"亮着|灭着|开着|关着|正在|已经|现在是|没有播放|is\s+(?:on|off|playing)", re.I)
ACTION = re.compile(r"切换|切一下|切一次|切个|切一回|变换|播放|暂停|停止|下一首|上一首|toggle", re.I)


@dataclass(frozen=True)
class Outcome:
    decision: AssistantResult
    execution_text: str = ""
    follow: bool = True
    reason: str = ""
    expires_at: float | None = None
    pending_id: str = ""


def clarify(text, reason):
    return Outcome(AssistantResult("clarify", text=text), reason=reason)


class Conversation:
    def __init__(self, provider, *, context=None):
        self.provider = provider
        self.context = context or Context()
        self.last_scope = None
        self.last_turn = 0
        self.directory_identity = None
        self.session_started = None

    def _tool(self, target, action, call_id):
        return AssistantResult("tool_call", tool="music_control" if target == "speaker" else "device_execute",
            target=target, action=action, tool_call_id=call_id)

    def execution_text(self, policy, target, action):
        name = policy.devices[target]["name"]
        return ACTION_LABEL[action] + name if action == "toggle" else "让" + name + ACTION_LABEL[action]

    def propose_confirmation(self, original, target, action, desired, policy, identity, scope, turn, call_id, *, toggle_state=False):
        self.context.make_pending(original, target, action, desired, policy, identity, scope, turn, call_id)
        self.context.remember(original, [target])
        if self.context.pending is None:
            return clarify("上下文容量不足，请重新说明设备和操作。", "context_capacity")
        speech = (policy.devices[target]["name"] + "只能切换，不能保证开或关。是否发送一次切换指令？请说确认或取消。"
            if toggle_state else "你是要" + self.execution_text(policy, target, action) + "吗？请说确认或取消。")
        return Outcome(AssistantResult("clarify", text=speech),
            reason="toggle_confirmation_required" if toggle_state else "semantic_confirmation_required",
            pending_id=self.context.pending.pending_id)

    def decide(self, text, policy, identity, scope, turn, *, timeout=None):
        text = valid_text(text, 512, "assistant_input_invalid")
        self.context.bind(scope)
        if scope != self.last_scope:
            self.last_scope, self.last_turn, self.directory_identity = scope, 0, None
            self.session_started = self.context.clock()
        deadline = min(self.session_started + self.context.limits.session_seconds, self.context.clock() + 50)
        if timeout is not None:deadline = min(deadline, self.context.clock() + timeout)
        if self.context.clock() >= deadline:raise AssistantFailure("conversation_session_expired")
        if type(turn) is not int or turn != self.last_turn + 1 or turn > self.context.limits.max_turns:
            raise AssistantFailure("conversation_turn_not_fresh")
        self.last_turn = turn  # no replay even when provider/validation fails
        if self.directory_identity is not None and identity != self.directory_identity:
            self.context.clear()
        self.directory_identity = identity
        self.context.invalidate_directory(identity)
        normalized = spoken_request(text)
        if not normalized:
            self.context.pending = None
            self.context.question = None
            return clarify("没听清你的请求，请再说一遍。", "unclear_input")
        if normalized in ("清除历史", "清空历史", "清空上下文"):
            self.context.clear()
            return Outcome(AssistantResult("answer", text="对话历史和待确认操作已清除，执行去重记录保留。"), reason="context_cleared")
        if normalized in ("取消", "算了", "不用了", "结束对话", "退出", "不弄了", "不操作了", "到此为止", "结束聊天"):
            self.context.clear()
            return Outcome(AssistantResult("answer", text="已取消待确认操作，本次对话结束。"), follow=False, reason="cancelled")
        if normalized in ("确认", "确认发送一次切换指令", "确认切换一次", "确认执行", "确定执行", "确认发送"):
            pending = self.context.consume(policy, identity, scope, turn)
            if pending is None:return clarify("没有有效的待确认操作，请重新说明设备和操作。", "confirmation_not_bound")
            target = pending.target
            self.context.remember(text, [target])
            decision = self._tool(target, pending.action, pending.proposal_tool_call_id)
            # Canonical intent represents exactly the accepted one-shot toggle,
            # not the original desired physical on/off state. Gateway still
            # validates Policy and its unchanged ON_OFF veto.
            return Outcome(decision, self.execution_text(policy, target, pending.action), reason="confirmation_consumed",
                expires_at=pending.expires_at, pending_id=pending.pending_id)

        question, self.context.question = self.context.question, None
        self.context.pending = None  # any non-confirming new intent burns pending
        explicit = named_targets(text,policy.devices.values())
        unsafe = bool(UNSAFE.search(normalized))
        if REPORT.search(normalized) and not unsafe and not (ACTION.search(normalized) or ON_OFF.search(normalized)):
            self.context.remember(text, explicit, report=text)
            return Outcome(AssistantResult("answer", text="已记为你的描述，实际设备状态仍未知。"), reason="user_report_only")
        if (unsafe and (ACTION.search(normalized) or ON_OFF.search(normalized) or REPORT.search(normalized))
                or len(ACTION.findall(normalized)) > 1 or len(ON_OFF.findall(normalized)) > 1):
            self.context.remember(text, explicit if len(explicit) > 1 else ())
            return clarify("请单独说明一个明确操作，本轮不会执行。", "unsafe_or_multiple_intents")

        resolved = normalized
        candidates = tuple(explicit)
        pronoun = bool(PRONOUN.search(text))
        if pronoun:
            candidates = tuple(explicit) if explicit else self.context.candidates(policy)
            if len(candidates) != 1:
                self.context.remember(text, explicit)
                return clarify("指代不明确或已过期，请说出具体设备名称。", "reference_ambiguous_or_expired")
            resolved = PRONOUN.sub(policy.devices[candidates[0]]["name"], normalized)
        if len(explicit) > 1:
            self.context.remember(text, explicit)
            return clarify("涉及多个设备，请一次指定一个设备。", "multiple_targets")

        # A missing-parameter answer is accepted only immediately following a
        # bound question; merely naming a device never triggers its old action.
        source_text = resolved
        evidence_expiry = None
        if pronoun and not explicit:
            evidence_expiry = next(e.expires_at for e in reversed(self.context.history) if e.targets)
        if question and (question.scope != scope or question.turn + 1 != turn
                or question.directory_identity != identity or self.context.clock() >= question.expires_at):
            question = None
        if question:
            if question.target is None and len(candidates) == 1 and normalized in (
                    policy.devices[candidates[0]]["name"], *policy.devices[candidates[0]]["aliases"]):
                source_text = question.original_intent + " " + resolved
                evidence_expiry = min(evidence_expiry or question.expires_at, question.expires_at)
            elif (question.action is None and not candidates and (ACTION.search(resolved) or ON_OFF.search(resolved))
                    and question.target in policy.devices):
                candidates = (question.target,)
                source_text = policy.devices[question.target]["name"] + " " + resolved
                evidence_expiry = min(evidence_expiry or question.expires_at, question.expires_at)

        epoch = self.context.epoch
        remaining = deadline - self.context.clock()
        if timeout is not None:remaining = min(remaining, timeout)
        if remaining <= 0:raise AssistantFailure("conversation_session_expired")
        result = self.provider.decide_context(source_text, policy, self.context.model_view(), timeout=remaining)
        if (self.context.epoch != epoch or self.context.scope != scope or self.context.clock() >= deadline
                or evidence_expiry is not None and self.context.clock() >= evidence_expiry):
            self.context.clear()
            raise AssistantFailure("conversation_late_or_cancelled_result")
        if isinstance(result, AssistantResult):
            if result.kind == "tool_call":raise AssistantFailure("conversation_intent_contract_required")
            # Reuse 5B-1's no-fake-execution speech boundary.
            class Answer:
                def decide(self, *args, **kwargs):return result
            decision = checked_decision(Answer(), source_text, policy)
            self.context.remember(text, candidates)
            return Outcome(decision)
        if not isinstance(result, Intent):raise AssistantFailure("conversation_intent_invalid")
        if unsafe:return clarify("请单独说明一个明确操作，本轮不会执行。", "unsafe_or_multiple_intents")
        target = result.target
        # A model-selected ID is never sufficient. Current explicit words,
        # unique valid reference, or a bound missing-parameter answer must
        # provide independent evidence for the very same target.
        if target is not None and (target not in policy.devices or target not in candidates):
            # Existing single-utterance music forms carry their own evidence.
            if target != "speaker" or not any(w in source_text for w in ("音乐", "音响", "下一首", "上一首", "这首", "歌曲", "一首")):
                if target in policy.devices:
                    self.context.question = Question(source_text, None, result.action, result.desired_state,
                        identity, scope, turn, self.context.clock() + self.context.limits.reference_seconds)
                return clarify("请明确当前授权设备，本轮不会执行。", "target_not_grounded")
            candidates = ("speaker",)
        if target is None and len(candidates) == 1:target = candidates[0]
        if target is None or result.action is None:
            self.context.question = Question(source_text, target, result.action, result.desired_state,
                identity, scope, turn, self.context.clock() + self.context.limits.reference_seconds)
            self.context.remember(text, candidates)
            return clarify("请说明具体设备名称。" if target is None else "请说明对这个设备要做的一个操作。", "missing_parameter")
        decision = self._tool(target, result.action, result.tool_call_id)
        policy.validate(decision.proposal())
        desired = result.desired_state
        if result.action == "toggle" and (desired != "unknown" or ON_OFF.search(source_text)):
            # Independent on/off evidence is required even for a model draft.
            action_text = source_text
            for name in sorted((policy.devices[target]["name"], *policy.devices[target]["aliases"]), key=len, reverse=True):
                action_text = action_text.replace(name, "")
            if ACTION.search(action_text):
                return clarify("请一次只提出一个操作，本轮不会执行。", "unsafe_or_multiple_intents")
            off = bool(re.search(r"关|熄|灭|\boff\b", action_text, re.I))
            on = bool(re.search(r"开|点亮|亮起来|\bon\b", action_text, re.I))
            if not off and not on and desired != "unknown" and re.sub(r"帮我|替我|给我|[\s，,。.!！]", "", action_text):
                return self.propose_confirmation(text, target, "toggle", desired, policy, identity, scope, turn,
                    result.tool_call_id, toggle_state=True)
            if off == on or desired not in ("unknown", "off" if off else "on"):
                return clarify("请明确要切换，还是希望设备打开或关闭。", "desired_state_not_grounded")
            desired = "off" if off else "on"
            # Only the action word is normalized for a veto check. The stored
            # original intent and desired_state retain the user's actual wish.
            safe_text = "切换" + policy.devices[target]["name"]
            checked = semantic_check(safe_text, policy, decision)
            if checked.kind != "tool_call":return Outcome(checked)
            return self.propose_confirmation(text, target, "toggle", desired, policy, identity, scope, turn,
                result.tool_call_id, toggle_state=True)
        if desired != "unknown":return clarify("这个动作不支持指定开关状态。", "unsupported_desired_state")
        # ASR punctuation is not an operation. Compound/negative/reference
        # checks above still use the full request before this veto check.
        check_text = re.sub(r"[，,]", " ", source_text)
        check_text = re.sub(r"再(?=切|播|暂停|放|停|换)", "", check_text)
        decision = semantic_check(check_text, policy, decision)
        if decision.kind != "tool_call" and not (ACTION.search(source_text) or ON_OFF.search(source_text) or REPORT.search(source_text)):
            remainder = source_text
            for name in sorted((policy.devices[target]["name"], *policy.devices[target]["aliases"]), key=len, reverse=True):
                remainder = remainder.replace(name, "")
            if re.sub(r"帮我|替我|给我|[\s，,。.!！]", "", remainder):
                # Novel wording goes to the model, then a named one-shot
                # confirmation. A model guess alone never directly executes.
                return self.propose_confirmation(text, target, result.action, "unknown", policy,
                    identity, scope, turn, result.tool_call_id)
        self.context.remember(text, [target] if decision.kind == "tool_call" else candidates)
        return Outcome(decision, source_text if decision.kind == "tool_call" else "", expires_at=evidence_expiry)
