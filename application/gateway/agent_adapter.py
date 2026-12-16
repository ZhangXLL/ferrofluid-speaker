"""Agent contract v1. No device, credential-store, or Agent runtime imports."""
from dataclasses import dataclass, field
from typing import Iterator, Protocol
import hashlib
import json
import re


class AgentError(Exception):
    """Only fixed, public codes may cross this boundary."""
    def __init__(self, code: str, stage: str, *, submitted: str = "no"):
        super().__init__(code)
        self.code, self.stage, self.submitted = code, stage, submitted

    def public(self):
        return {"status": "failed", "reason": self.code, "stage": self.stage,
                "submitted": self.submitted, "retryable": False,
                "device_actions": 0}


def bounded_id(value: str):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value):
        raise AgentError("invalid_identifier", "input")
    return value


@dataclass(frozen=True)
class Scope:
    device: str
    gateway: str
    household: str
    member: str  # trusted identity or anonymous; never inferred from speaker-id
    conversation: str
    turn: str
    owner_epoch: int

    def __post_init__(self):
        for value in (self.device, self.gateway, self.household, self.member,
                      self.conversation, self.turn):
            bounded_id(value)
        if type(self.owner_epoch) is not int or self.owner_epoch < 1:
            raise AgentError("invalid_scope", "input")

    def key(self, *, memory=False):
        # No capture/token/firmware generation material enters the Agent.
        parts = [self.device, self.gateway, self.household, self.member]
        if not memory:
            parts += [self.conversation, self.owner_epoch]
        return "ff_" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()


@dataclass(frozen=True)
class Budget:
    model_requests: int = 3
    tool_calls: int = 2
    wall_seconds: int = 45
    output_bytes: int = 16384
    output_tokens: int = 2048
    events: int = 256
    # I3 owns segment/time budgets; I1 never starts playback.

    def __post_init__(self):
        limits = {"model_requests": (1, 32), "tool_calls": (0, 32),
                  "wall_seconds": (1, 300), "output_bytes": (256, 65536),
                  "output_tokens": (64, 16384), "events": (8, 2048)}
        for name, (low, high) in limits.items():
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise AgentError("invalid_budget", "config")


@dataclass(frozen=True)
class Event:
    kind: str
    run_id: str
    data: dict = field(default_factory=dict)


class AgentAdapter(Protocol):
    def capabilities(self) -> dict: ...
    def start_turn(self, scope: Scope, text: str, budget: Budget) -> str: ...
    def events(self, run_id: str) -> Iterator[Event]: ...
    def cancel(self, run_id: str) -> dict: ...
    def invalidate(self, scope: Scope) -> None: ...


class DeviceBridgeStub:
    """I2 seam only. Never import or construct a transport/executor."""
    def request(self, *_args, **_kwargs):
        return {"status": "rejected", "reason": "bridge_not_enabled_i1",
                "action_count": 0, "physical_state": "unknown",
                "request_id": None, "sent": False, "retryable": False}
