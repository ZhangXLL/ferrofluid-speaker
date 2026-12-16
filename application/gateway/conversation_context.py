"""5B-2 ephemeral context. Never a permission source or a replay ledger."""
from dataclasses import dataclass
import time
import uuid

from .assistant_provider import AssistantFailure
from .core import ID, canonical, strict_json


@dataclass(frozen=True)
class Limits:
    history_turns: int = 5
    reference_seconds: int = 60
    context_bytes: int = 8192
    max_turns: int = 5
    session_seconds: int = 150

    def __post_init__(self):
        for value, low, high in ((self.history_turns, 1, 5), (self.reference_seconds, 1, 60),
                (self.context_bytes, 1024, 8192), (self.max_turns, 1, 5), (self.session_seconds, 1, 150)):
            if type(value) is not int or not low <= value <= high:
                raise AssistantFailure("conversation_limits_invalid")


def load_limits(path=None):
    if path is None:return Limits()
    try:
        with path.open("rb") as source:raw = source.read(2049)
        obj = strict_json(raw.removeprefix(b"\xef\xbb\xbf"), 2048)
        if set(obj) != {"schema", *vars(Limits())} or type(obj["schema"]) is not int or obj.pop("schema") != 1:
            raise ValueError()
        return Limits(**obj)
    except (OSError, ValueError, TypeError):
        raise AssistantFailure("conversation_limits_invalid") from None


@dataclass(frozen=True)
class Scope:
    device: str
    speaker: str
    session: str

    def __post_init__(self):
        if any(not isinstance(v, str) or not ID.fullmatch(v) for v in (self.device, self.speaker, self.session)):
            raise AssistantFailure("conversation_scope_invalid")


@dataclass(frozen=True)
class Fact:
    value: str
    source: str
    observed_at: float
    expires_at: float


@dataclass(frozen=True)
class Entry:
    text: str
    targets: tuple
    observed_at: float
    expires_at: float

    @property
    def source(self):return "user"


@dataclass(frozen=True)
class Pending:
    pending_id: str
    proposal_tool_call_id: str
    original_intent: str
    target: str
    action: str
    desired_state: str
    plan_json: str
    policy_revision: str
    directory_identity: str
    scope: Scope
    turn: int
    expires_at: float


@dataclass(frozen=True)
class Question:
    original_intent: str
    target: str | None
    action: str | None
    desired_state: str
    directory_identity: str
    scope: Scope
    turn: int
    expires_at: float


class Context:
    """One explicit owner only. Changing any scope component clears everything.

    No disk API, credential store, ledger reference, or physical-state inference.
    Timestamps are process monotonic values and cannot survive a restart.
    """
    def __init__(self, limits=None, clock=time.monotonic):
        self.limits = limits or Limits()
        self.clock = clock
        self.scope = None
        self.clear()

    def clear(self):
        self.epoch = getattr(self, "epoch", 0) + 1
        self.history = []
        self.reports = {}
        self.pending = None
        self.question = None

    def bind(self, scope):
        if not isinstance(scope, Scope):raise AssistantFailure("conversation_scope_invalid")
        if scope != self.scope:
            self.clear()
            self.scope = scope
        self.prune()

    def prune(self):
        now = self.clock()
        self.history = [e for e in self.history if now < e.expires_at][-self.limits.history_turns:]
        self.reports = {k: v for k, v in self.reports.items() if now < v.expires_at}
        if self.pending and now >= self.pending.expires_at:self.pending = None
        if self.question and now >= self.question.expires_at:self.question = None
        while len(canonical(self.view()).encode()) > self.limits.context_bytes:
            if self.history:self.history.pop(0)
            elif self.reports:self.reports.pop(next(iter(self.reports)))
            else:
                self.pending = None
                self.question = None
                break

    def view(self):
        # Pending is never sent to the model as an instruction/permission.
        return dict(history=[dict(text=e.text, targets=list(e.targets), source=e.source,
                observed_at=e.observed_at, expires_at=e.expires_at) for e in self.history],
            reported_state={k: vars(v) for k, v in self.reports.items()}, physical_state="unknown",
            pending=vars(self.pending) | {"scope": vars(self.pending.scope)} if self.pending else None,
            question=vars(self.question) | {"scope": vars(self.question.scope)} if self.question else None)

    def model_view(self):
        self.prune()
        return {k: v for k, v in self.view().items() if k not in ("pending", "question")}

    def remember(self, text, targets, *, report=None):
        if not isinstance(text, str) or not 0 < len(text.encode()) <= 512:
            raise AssistantFailure("assistant_input_invalid")
        now = self.clock()
        expires = now + self.limits.reference_seconds
        self.history.append(Entry(text, tuple(sorted(set(targets))), now, expires))
        if report is not None:
            for target in targets:self.reports[target] = Fact(report, "user_report", now, expires)
        self.prune()

    def candidates(self, policy):
        self.prune()
        # The most recent explicit/resolved referent group wins, never guess
        # among a group of two or reuse an older target after removal.
        for entry in reversed(self.history):
            if entry.targets:return tuple(t for t in entry.targets if t in policy.devices)
        return ()

    def invalidate_directory(self, identity):
        if self.pending and self.pending.directory_identity != identity:self.pending = None
        if self.question and self.question.directory_identity != identity:self.question = None

    def make_pending(self, original, target, action, desired, policy, identity, scope, turn, call_id="local-draft"):
        if len(original.encode()) > 1024:raise AssistantFailure("assistant_input_invalid")
        tool = "music_control" if target == "speaker" else "device_execute"
        plan = policy.validate(dict(tool=tool, arguments=dict(target=target, action=action)))
        self.question = None
        self.pending = Pending("pending-" + uuid.uuid4().hex, call_id, original, target, action, desired, canonical(plan), policy.revision,
            identity, scope, turn, self.clock() + self.limits.reference_seconds)
        self.prune()

    def consume(self, policy, identity, scope, turn):
        self.prune()
        pending, self.pending = self.pending, None  # burn before all checks/send
        self.question = None
        if (pending is None or pending.scope != scope or pending.turn + 1 != turn
                or pending.directory_identity != identity or pending.policy_revision != policy.revision):
            return None
        tool = "music_control" if pending.target == "speaker" else "device_execute"
        plan = policy.validate(dict(tool=tool, arguments=dict(target=pending.target, action=pending.action)))
        return pending if canonical(plan) == pending.plan_json else None
