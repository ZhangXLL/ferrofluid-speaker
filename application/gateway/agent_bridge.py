"""I2 trusted-host bridge. No device/service constructors or credential loading.

Only the host binds a run to an already owned, consumed input and authority.
Model arguments cannot provide scope, capture, endpoint, token or confirmation.
Execution reuses Conversation -> Policy -> Gateway -> Ledger -> existing
transport. The bridge owns no alternate firmware/MQTT execution protocol.
"""
from dataclasses import dataclass, field
import copy
import hashlib
import sqlite3
import secrets
import threading
import time
from .agent_adapter import AgentError, Scope, bounded_id
from .agent_tools import CAPABILITIES, REQUEST
from .assistant import AcceptedProposal, capability_snapshot, result_speech
from .assistant_provider import AssistantFailure, AssistantResult
from .conversation import Conversation, spoken_request
from .conversation_context import Context, Scope as ConversationScope
from .conversation_provider import Intent
from .core import Gateway, Ledger, Policy, Rejected, canonical, validate_session

CONFIRM = {'确认', '确认发送一次切换指令', '确认切换一次', '确认执行', '确定执行', '确认发送'}


def outcome(status, reason, *, action_count=0, sent=False, request_id=None, **extra):
    return dict(status=status, reason=reason, action_count=action_count,
                physical_state='unknown', request_id=request_id, sent=sent,
                retryable=False, **extra)


@dataclass(frozen=True)
class HostTurn:
    scope: Scope
    sequence: int
    text: str
    origin: str
    dialog_session: str
    capture: str
    deadline: float
    execute: bool = False

    def __post_init__(self):
        import math
        import re
        if (not isinstance(self.scope, Scope) or type(self.sequence) is not int
                or not 1 <= self.sequence <= 8 or self.origin not in ('text', 'voice')
                or type(self.execute) is not bool
                or not isinstance(self.text, str) or not self.text.strip()
                or len(self.text.encode()) > 8192 or '\0' in self.text
                or type(self.deadline) not in (int, float) or not math.isfinite(self.deadline)
                or any(not isinstance(v, str) or not re.fullmatch('[0-9a-f]{32}', v)
                       for v in (self.dialog_session, self.capture))):
            raise AgentError('bridge_host_turn_invalid', 'bridge')


@dataclass
class Binding:
    turn: HostTurn
    authority: object
    transport_factory: object
    snapshot: dict
    conversation: Conversation
    cancelled: threading.Event = field(default_factory=threading.Event)
    processed: bool = False
    attempted: bool = False
    closed: bool = False
    uncertain: bool = False
    gate: object = field(default_factory=threading.Lock)
    calls: dict = field(default_factory=dict)
    results: list = field(default_factory=list)


class _Draft:
    value = None
    def decide_context(self, *_args, **_kwargs):
        return self.value


class DeviceBridge:
    """One owner of an existing Ledger path; caller supplies live authority.

    All SQLite connections are created/closed on the invoking thread. BEGIN
    IMMEDIATE in the original Ledger is the interprocess side-effect arbiter.
    Session/capture/voice keys deliberately match the legacy voice path.
    Pending confirmations are ephemeral; restart never restores them.
    """
    def __init__(self, ledger_path, *, clock=time.monotonic, wall=lambda: int(time.time()*1000)):
        self.ledger_path, self.clock, self.wall = ledger_path, clock, wall
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.bindings, self.sessions = {}, {}

    def _snapshot(self, turn, authority):
        value = authority()
        if not isinstance(value, dict) or set(value) != {'base_policy', 'records', 'mqtt',
                'dialog_session', 'capture', 'turn', 'owner_epoch', 'owner',
                'active', 'playback_guard', 'capture_consumed', 'endpoint_revision'}:
            raise AgentError('bridge_authority_invalid', 'bridge')
        if (value['dialog_session'] != turn.dialog_session or value['capture'] != turn.capture
                or type(value['turn']) is not int or value['turn'] != turn.sequence
                or type(value['owner_epoch']) is not int or value['owner_epoch'] != turn.scope.owner_epoch
                or value['owner'] != 'cloud' or value['active'] is not True
                or value['playback_guard'] is not False
                or (turn.origin == 'voice' and value['capture_consumed'] is not True)
                or not isinstance(value['endpoint_revision'], str) or not value['endpoint_revision']
                or len(value['endpoint_revision']) > 128 or self.clock() >= turn.deadline):
            raise AgentError('bridge_owner_capture_or_deadline_invalid', 'bridge')
        if not isinstance(value['base_policy'], Policy):
            raise AgentError('bridge_authority_invalid', 'bridge')
        validate_session(value['mqtt'], self.wall())
        if value['mqtt']['device_id'] != turn.scope.device:
            raise AgentError('bridge_device_identity_changed', 'bridge')
        policy, identity = capability_snapshot(value['base_policy'], value['records'])
        return dict(policy=policy, directory=identity,
                    mqtt={k: value['mqtt'][k] for k in ('device_id', 'session_id', 'generation')},
                    endpoint_revision=value['endpoint_revision'])

    def _check(self, binding):
        if binding.cancelled.is_set() or binding.closed:
            raise AgentError('bridge_run_invalidated', 'bridge')
        current = self._snapshot(binding.turn, binding.authority)
        if (current['directory'] != binding.snapshot['directory']
                or current['mqtt'] != binding.snapshot['mqtt']
                or current['endpoint_revision'] != binding.snapshot['endpoint_revision']):
            binding.cancelled.set()
            raise AgentError('bridge_snapshot_changed', 'bridge')
        return current['policy']

    def bind(self, run_id, turn, authority, *, transport_factory=None):
        """Trusted parent API only. Never exposed as an Agent tool/RPC route."""
        bounded_id(run_id)
        if not isinstance(turn, HostTurn):
            raise AgentError('bridge_host_turn_invalid', 'bridge')
        with self.lock:
            if run_id in self.bindings or len(self.bindings) >= 128:
                raise AgentError('bridge_run_claimed_or_capacity', 'bridge')
            snapshot = self._snapshot(turn, authority)
            session_key = turn.scope.key()
            state = self.sessions.get(session_key)
            if state and (state['dialog'] != turn.dialog_session or turn.sequence != state['sequence'] + 1
                          or state['binding'].turn.origin != turn.origin
                          or state['binding'].uncertain or not state['binding'].closed):
                raise AgentError('bridge_session_not_fresh', 'bridge')
            if not state and turn.sequence != 1:
                raise AgentError('bridge_session_not_fresh', 'bridge')
            # Claim legacy session AND capture before model/tool proposals. Text
            # diagnostics never claim a physical lease or acquire execution power.
            if turn.origin == 'voice':
                ledger = None
                try:
                    ledger = Ledger(self.ledger_path)
                    if state is None:
                        old = ledger.claim('dialog-' + turn.dialog_session, hashlib.sha256(canonical(
                            dict(mode='agent-bridge-i2', scope=session_key)).encode()).hexdigest())
                        if old:
                            raise AgentError('bridge_lease_already_claimed', 'bridge')
                    old = ledger.claim('dialog-capture-' + turn.capture, hashlib.sha256(canonical(
                        dict(mode='agent-bridge-i2', session=turn.dialog_session,
                             sequence=turn.sequence, scope=session_key, text=turn.text)).encode()).hexdigest())
                    if old:
                        raise AgentError('bridge_capture_already_claimed', 'bridge')
                except sqlite3.Error:
                    raise AgentError('bridge_ledger_unavailable_no_replay', 'bridge') from None
                finally:
                    if ledger:
                        ledger.close()
            if state:
                conversation = state['conversation']
                if not state['binding'].processed:
                    # An intervening ordinary answer cannot carry a confirmation
                    # or missing-parameter draft to a later input.
                    conversation.context.clear()
                    conversation.last_turn = turn.sequence - 1
                if spoken_request(turn.text) not in CONFIRM:
                    conversation.context.pending = None
            else:
                conversation = Conversation(_Draft(), context=Context(clock=self.clock))
                context_scope = ConversationScope(turn.scope.device, turn.scope.key(memory=True)[:64], turn.dialog_session)
                conversation.context.bind(context_scope)
                conversation.last_scope = context_scope
                conversation.session_started = self.clock()
            binding = Binding(turn, authority, transport_factory, snapshot, conversation)
            self.bindings[run_id] = binding
            self.sessions[session_key] = dict(dialog=turn.dialog_session, sequence=turn.sequence,
                                             binding=binding, conversation=conversation)

    def invalidate(self, run_id):
        # Set cancellation without waiting for an in-flight send/SQLite lock.
        binding = self.bindings.get(run_id)
        if binding:
            with binding.gate:
                binding.cancelled.set()

    def finish(self, run_id, *, completed):
        with self.lock:
            binding = self.bindings.get(run_id)
            if not binding or binding.closed:
                return
            binding.closed = True
            if not completed or binding.cancelled.is_set():
                binding.conversation.context.clear()
                if binding.attempted:
                    binding.uncertain = True
            if binding.turn.origin == 'voice':
                ledger = None
                try:
                    ledger = Ledger(self.ledger_path)
                    ledger.save('dialog-capture-' + binding.turn.capture,
                        dict(status='completed' if completed else 'cancelled',
                             device_actions=int(binding.attempted)))
                except sqlite3.Error:
                    binding.uncertain = True
                finally:
                    if ledger:
                        ledger.close()

    def _execute(self, binding, decision, text, expires_at):
        owner = self
        class Checked:
            def prepare(self):
                owner._check(binding)
                if binding.transport_factory is None:
                    raise Rejected('bridge_transport_not_configured')
                self.inner = binding.transport_factory()
                session = self.inner.prepare()
                # Complete the live directory/owner read before Gateway starts
                # the five-second command budget; HTTPS can take seconds.
                owner._check(binding)
                if any(session.get(k) != v for k, v in binding.snapshot['mqtt'].items()):
                    raise Rejected('bridge_execution_identity_changed')
                return session
            def send_once(self, body, session):
                deadline = min(binding.turn.deadline, expires_at or binding.turn.deadline)
                remaining = deadline - owner.clock()
                if remaining <= 0 or binding.cancelled.is_set():
                    raise Rejected('bridge_execution_expired')
                body['expires_at_unix_ms'] = min(body['expires_at_unix_ms'], owner.wall() + int(remaining*1000))
                with binding.gate:
                    if binding.attempted or binding.cancelled.is_set():
                        raise Rejected('bridge_single_effect_or_cancelled')
                    binding.attempted = True  # Attempt boundary, including unknown.
                return self.inner.send_once(body, session)
        ledger = Ledger(self.ledger_path)
        try:
            return Gateway(binding.snapshot['policy'], AcceptedProposal(decision), ledger,
                clock=self.wall).run(text, 'voice-' + binding.turn.capture, execute=True, transport=Checked())
        finally:
            ledger.close()

    def call(self, token, run_id, call_id, name, arguments):
        if (not isinstance(token, str) or not token.isascii()
                or not secrets.compare_digest(token, self.token)):
            raise AgentError('bridge_authentication_failed', 'bridge')
        bounded_id(run_id)
        bounded_id(call_id)
        with self.lock:
            binding = self.bindings.get(run_id)
            if binding is None:
                raise AgentError('bridge_run_unknown', 'bridge')
            policy = self._check(binding)
            if not isinstance(arguments, dict) or len(canonical(arguments).encode()) > 1024:
                return outcome('rejected', 'bridge_arguments_invalid')
            signature = canonical(dict(name=name, arguments=arguments))
            if call_id in binding.calls:
                previous, result = binding.calls[call_id]
                if signature != previous:
                    return outcome('rejected', 'bridge_call_id_conflict')
                return dict(result, action_count=0, duplicate=True)
            if len(binding.calls) >= 32:
                return outcome('rejected', 'bridge_call_capacity')
            if name == CAPABILITIES and not arguments:
                result = outcome('ok', 'active_capabilities',
                    capabilities=[dict(target=d['target'], name=d['name'], actions=d['actions'])
                                  for d in policy.devices.values()],
                    catalog_revision=binding.snapshot['directory'], policy_revision=policy.revision)
            elif name == REQUEST:
                result = self._request(binding, policy, call_id, arguments)
            else:
                result = outcome('rejected', 'bridge_tool_or_arguments_invalid')
            binding.calls[call_id] = signature, copy.deepcopy(result)
            binding.results.append(copy.deepcopy(result))
            return result

    def _request(self, binding, policy, call_id, args):
        if set(args) - {'target', 'action', 'desired_state'}:
            return outcome('rejected', 'bridge_arguments_invalid')
        if binding.processed:
            return outcome('rejected', 'bridge_single_proposal_only')
        binding.processed = True
        if args.get('target') is not None and (not isinstance(args['target'],str) or args['target'] not in policy.devices):
            return outcome('rejected', 'bridge_target_identifier_required',
                message='设备编号不正确，本次没有发送指令。请从当前设备目录的target字段选择编号。')
        if len(binding.turn.text.encode()) > 512:
            return outcome('clarify', 'bridge_device_input_too_long', message='请单独说明一个设备操作。')
        try:
            draft = Intent(args.get('target'), args.get('action'), args.get('desired_state', 'unknown'), call_id)
            binding.conversation.provider.value = draft
            selected = binding.turn.scope
            context_scope = ConversationScope(selected.device, selected.key(memory=True)[:64], binding.turn.dialog_session)
            decision = binding.conversation.decide(binding.turn.text, policy, binding.snapshot['directory'],
                context_scope, binding.turn.sequence, timeout=max(.001, binding.turn.deadline-self.clock()))
            if decision.decision.kind != 'tool_call':
                status = 'awaiting_confirmation' if decision.pending_id else 'clarify'
                return outcome(status, decision.reason or 'clarification_required', message=decision.decision.text)
            accepted = decision.decision
            if (draft.target is not None and draft.target != accepted.target
                    or draft.action is not None and draft.action != accepted.action):
                return outcome('rejected', 'bridge_proposal_confirmation_mismatch')
            # Physical authority comes only from this trusted host binding.
            if binding.turn.origin != 'voice' or not binding.turn.execute:
                return outcome('dry_run', 'bridge_text_or_execution_not_authorized',
                               proposal=dict(target=accepted.target, action=accepted.action))
            raw = self._execute(binding, accepted, decision.execution_text, decision.expires_at)
            status = raw['status']
            sent = binding.attempted
            binding.uncertain = status == 'unknown'
            return outcome(status, raw.get('reason', 'bridge_execution_not_confirmed'),
                action_count=int(sent), sent=sent, request_id=raw.get('request_id'),
                duplicate=raw.get('duplicate', False), message=result_speech(raw),
                target=accepted.target, action=accepted.action)
        except (Rejected, AssistantFailure, AgentError, sqlite3.Error, OSError):
            binding.uncertain = binding.attempted
            return outcome('unknown' if binding.attempted else 'rejected',
                           'bridge_validation_or_execution_failed', action_count=int(binding.attempted),
                           sent=binding.attempted)


class DialogAuthority:
    """Explicit adapter for an initialized existing dialog owner, not a daemon.

    Construct only after the trusted host has acquired its lease/capture and
    consumed ASR. Does not arm, listen, record or acquire credentials. Caller
    still needs independent authorization before using a real owner.
    """
    def __init__(self, owner, scope, *, endpoint_revision, capture_consumed):
        self.owner, self.scope = owner, scope
        self.endpoint_revision, self.capture_consumed = endpoint_revision, capture_consumed

    def __call__(self):
        owner = self.owner
        live = owner.live()
        # One bounded directory operation, not owner.recheck() followed by a
        # second redundant directory. Preserve the owner's original revision,
        # step/turn tracking and session checks. Reserve cleanup capacity in
        # the firmware's 32-operation lease before touching the directory.
        if len(owner.steps) >= 26:
            raise AgentError('bridge_dialog_step_capacity', 'bridge')
        rid = 'i2dir-' + secrets.token_hex(12)
        records = owner.directory(request_id=rid, timeout=min(5, owner.remaining()))
        owner.steps[rid] = 'directory'
        if hasattr(owner, 'step_turns'):
            owner.step_turns[rid] = owner.turn
        policy, identity = capability_snapshot(owner.policy, records)
        if identity != owner.snapshot_id:
            raise AgentError('bridge_snapshot_changed', 'bridge')
        return dict(base_policy=policy, records=records, mqtt=owner.identity(),
            dialog_session=owner.client.session_id, capture=owner.client.capture_id,
            turn=live['turn'], owner_epoch=self.scope.owner_epoch, owner='cloud',
            active=live['active'], playback_guard=live['playback_guard'],
            capture_consumed=self.capture_consumed, endpoint_revision=self.endpoint_revision)

    def transport(self):
        from .assistant import CheckedTransport
        owner = self.owner
        if hasattr(owner, 'step_turns'):
            class Tracked(CheckedTransport):
                def send_once(self, body, session):
                    owner.step_turns[body['request_id']] = owner.turn
                    return super().send_once(body, session)
            return Tracked(owner)
        return CheckedTransport(owner)
