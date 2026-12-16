"""Hermes runs + explicit project supervision extension (not stock Hermes).

Stock 0.20.0 lacks pre-dispatch budgets and lossless runs continuation.
Fail closed BEFORE POST /v1/runs when the extension is absent. See ADR-001.
"""
from dataclasses import asdict, dataclass, field
import http.client
import json
import socket
import threading
import time
from urllib.parse import urlsplit
from ..agent_adapter import AgentError, Budget, Event, Scope, bounded_id


CONTRACT = "ferrofluid.hermes.supervised.v1"
REQUIRED = {"pre_dispatch_budget", "complete_role_history", "run_stop",
            "tool_correlation", "no_background_requests"}


def strict_json(raw):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate")
            obj[key] = value
        return obj
    def invalid(_value):
        raise ValueError("constant")
    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)


class LoopbackHTTP:
    """Fixed loopback endpoint, no redirects/proxy/retry, bounded JSON/SSE."""
    def __init__(self, endpoint, token):
        u = urlsplit(endpoint)
        if (u.scheme != "http" or u.hostname != "127.0.0.1" or not u.port
                or endpoint != f"http://127.0.0.1:{u.port}"):
            raise AgentError("endpoint_forbidden", "config")
        if not isinstance(token, str) or not 8 <= len(token) <= 512 or any(
                ord(c) < 33 or ord(c) > 126 for c in token):
            raise AgentError("authentication_missing", "config")
        self.port, self._token = u.port, token

    def _open(self, method, path, body=None, timeout=3):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        deadline = time.monotonic() + timeout
        timer = None
        try:
            conn.connect()
            def expire():
                try:
                    conn._deadline_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            conn._deadline_socket = conn.sock
            timer = threading.Timer(max(.001, deadline-time.monotonic()), expire)
            timer.daemon = True
            timer.start()
            payload = None if body is None else json.dumps(body, ensure_ascii=False).encode()
            conn.request(method, path, payload, {"Authorization": "Bearer " + self._token,
                         "Content-Type": "application/json"})
            conn._deadline_socket = conn.sock
            response = conn.getresponse()
            if response.status not in (200, 202):
                code = {401: "authentication_failed", 403: "permission_denied",
                        409: "run_conflict", 429: "rate_limited"}.get(response.status, "agent_http_error")
                raise AgentError(code, "http", submitted="unknown" if method == "POST" else "no")
            return conn, response
        except AgentError:
            conn.close()
            raise
        except (OSError, http.client.HTTPException):
            conn.close()
            raise AgentError("transport_failed", "http", submitted="unknown" if method == "POST" else "no") from None
        finally:
            if timer is not None:
                timer.cancel()

    def request(self, method, path, body=None, timeout=3):
        deadline = time.monotonic() + timeout
        conn, response = self._open(method, path, body, timeout)
        try:
            raw = b""
            while True:
                if response.isclosed():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("deadline")
                conn._deadline_socket.settimeout(remaining)
                chunk = response.read1(min(65536, 262145-len(raw)))
                if not chunk:
                    break
                raw += chunk
                if len(raw) > 262144:
                    raise ValueError("size")
            value = strict_json(raw)
            if not isinstance(value, dict):
                raise ValueError("shape")
            return value
        except (ValueError, OSError, http.client.HTTPException):
            raise AgentError("response_invalid", "http", submitted="unknown" if method == "POST" else "no") from None
        finally:
            conn.close()

    def stream(self, path, deadline):
        conn, response = self._open("GET", path, timeout=max(.01, deadline - time.monotonic()))
        try:
            if response.getheader("Content-Type", "").split(";")[0] != "text/event-stream":
                raise AgentError("event_stream_invalid", "events")
            frame, total, pending = [], 0, b""
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AgentError("wall_budget_exceeded", "events")
                conn._deadline_socket.settimeout(remaining)
                chunk = response.read1(65536)
                total += len(chunk)
                if total > 1048576:
                    raise ValueError("size")
                if not chunk:
                    if frame or pending:
                        raise ValueError("incomplete_frame")
                    return
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    if len(line) > 65536:
                        raise ValueError("line_size")
                    line = line.decode("utf-8").rstrip("\r")
                    if not line:
                        if frame:
                            value = strict_json("\n".join(frame))
                            if not isinstance(value, dict):
                                raise ValueError("shape")
                            yield value
                            frame = []
                    elif line.startswith("data:"):
                        frame.append(line[5:].lstrip(" "))
                    elif line.startswith(":") or line.startswith(("event:", "id:")):
                        continue
                    else:
                        raise ValueError("sse")
                if len(pending) > 65536:
                    raise ValueError("line_size")
        except (ValueError, UnicodeError, OSError, http.client.HTTPException):
            raise AgentError("event_stream_invalid", "events", submitted="yes") from None
        finally:
            conn.close()


@dataclass
class _Run:
    scope: Scope
    budget: Budget
    deadline: float
    state: str = "running"
    stop_sent: bool = False
    seen: set = field(default_factory=set)
    models: int = 0
    tools: int = 0
    text: str = ""
    calls: set = field(default_factory=set)
    results: set = field(default_factory=set)
    consuming: bool = False


class HermesAdapter:
    def __init__(self, transport, profile="ferrofluid-i1", clock=time.monotonic):
        self.http, self.profile, self.clock = transport, profile, clock
        self._runs, self._claims, self._active, self._invalidated = {}, set(), set(), set()
        self._lock = threading.RLock()

    def _tool_observation_allowed(self, raw):
        return raw.get('read_only') is True

    def _completion_extra(self, raw):
        return {}

    def _capability_extra(self, raw):
        return {}

    def _failure_extra(self, raw):
        return {}

    def capabilities(self, timeout=3):
        value = self.http.request("GET", "/v1/capabilities", timeout=timeout)
        ext = value.get("ferrofluid", {})
        if (not isinstance(ext, dict) or ext.get("contract") != CONTRACT
                or ext.get("profile") != self.profile
                or any(ext.get(name) is not True for name in REQUIRED)):
            raise AgentError("supervision_contract_missing", "preflight")
        return {"agent": "hermes", "contract": CONTRACT, "profile": self.profile,
                "history_owner": "agent", "cost_observable": ext.get("cost_observable") is True,
                **self._capability_extra(value)}

    def start_turn(self, scope, text, budget):
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > 8192 or "\x00" in text:
            raise AgentError("input_invalid", "input")
        key, claim = scope.key(), (scope.key(), scope.turn)
        with self._lock:
            if key in self._invalidated:
                raise AgentError("scope_invalidated", "admission")
            if len(self._claims) >= 128:
                raise AgentError("adapter_capacity_reached", "admission")
            if claim in self._claims or key in self._active:
                raise AgentError("turn_already_claimed", "admission")
            # Consume before HTTP: ambiguous POST outcome never gains a retry.
            self._claims.add(claim)
            self._active.add(key)
        deadline = self.clock() + budget.wall_seconds
        submitted = False
        try:
            self.capabilities(timeout=max(.01, deadline - self.clock()))
            if self.clock() >= deadline:
                raise AgentError("wall_budget_exceeded", "preflight")
            submitted = True
            value = self.http.request("POST", "/v1/runs", {
                "input": text, "session_id": key,
                "ferrofluid": {"contract": CONTRACT, "profile": self.profile,
                               "turn_id": scope.turn, "memory_scope": scope.key(memory=True),
                               "budget": asdict(budget), "device_tools": False}},
                timeout=max(.01, deadline - self.clock()))
            try:
                run_id = bounded_id(value.get("run_id"))
            except AgentError:
                raise AgentError("run_response_invalid", "start", submitted="unknown") from None
            with self._lock:
                if run_id in self._runs:
                    raise AgentError("run_id_reused", "start", submitted="unknown")
                self._runs[run_id] = _Run(scope, budget, deadline)
                invalidated = key in self._invalidated or self.clock() >= deadline
            if invalidated:
                self.cancel(run_id)
            return run_id
        except Exception:
            with self._lock:
                if not submitted:
                    self._active.discard(key)
            raise

    def _run(self, run_id):
        try:
            return self._runs[run_id]
        except KeyError:
            raise AgentError("run_unknown", "input") from None

    def _finish(self, run, state):
        with self._lock:
            if run.state == "invalidated" and state != "cancelled":
                return False
            run.state = state
            self._active.discard(run.scope.key())
            return True

    def cancel(self, run_id):
        with self._lock:
            run = self._run(run_id)
            if run.state in ("completed", "failed", "cancelled"):
                return {"status": run.state, "remote_stop": "not_requested"}
            if run.stop_sent:
                return {"status": "invalidated", "remote_stop": "unknown"}
            # Invalidate output immediately; stopping is NOT a proven terminal.
            run.state, run.stop_sent = "invalidated", True
        try:
            value = self.http.request("POST", f"/v1/runs/{run_id}/stop", {})
            if value.get("run_id") != run_id or value.get("status") not in ("stopping", "cancelled"):
                raise AgentError("stop_invalid", "cancel", submitted="yes")
            return {"status": "invalidated", "remote_stop": value["status"]}
        except AgentError:
            return {"status": "invalidated", "remote_stop": "unknown"}

    def invalidate(self, scope):
        with self._lock:
            self._invalidated.add(scope.key())
        for run_id, run in list(self._runs.items()):
            if run.scope.key() == scope.key() and run.state == "running":
                self.cancel(run_id)

    def events(self, run_id):
        run = self._run(run_id)
        with self._lock:
            if run.consuming:
                raise AgentError("events_already_consumed", "events")
            run.consuming = True
        wire_events = 0
        try:
            yield Event("started", run_id)
            for raw in self.http.stream(f"/v1/runs/{run_id}/events", run.deadline):
                wire_events += 1
                if wire_events > run.budget.events:
                    raise AgentError("event_budget_exceeded", "events", submitted="yes")
                if raw.get("run_id") != run_id:
                    raise AgentError("event_run_mismatch", "events", submitted="yes")
                seq = raw.get("sequence")  # required supervision extension, stock SSE has none
                if type(seq) is not int or seq < 1:
                    raise AgentError("event_sequence_invalid", "events", submitted="yes")
                if seq in run.seen:
                    continue
                if seq != len(run.seen) + 1:
                    raise AgentError("event_sequence_gap", "events", submitted="yes")
                run.seen.add(seq)
                if len(run.seen) > run.budget.events:
                    raise AgentError("event_budget_exceeded", "events", submitted="yes")
                kind = raw.get("event")
                if run.state == "invalidated":
                    if kind == "run.cancelled":
                        extra = self._failure_extra(raw)
                        self._finish(run, "cancelled")
                        yield Event("cancelled", run_id, {"remote_stop": "confirmed", **extra})
                        return
                    # All late text/tool/results/completed are invalid after cancellation.
                    continue
                if self.clock() >= run.deadline:
                    raise AgentError("wall_budget_exceeded", "events", submitted="yes")
                if kind == "model.requested":
                    run.models += 1
                    if run.models > run.budget.model_requests:
                        raise AgentError("model_budget_exceeded", "events", submitted="yes")
                    yield Event("usage", run_id, {"model_requests": run.models, "cost_usd": None})
                elif kind == "message.delta":
                    delta = raw.get("delta")
                    if not isinstance(delta, str):
                        raise AgentError("text_invalid", "events", submitted="yes")
                    run.text += delta
                    if len(run.text.encode()) > run.budget.output_bytes:
                        raise AgentError("output_budget_exceeded", "events", submitted="yes")
                    yield Event("text_delta", run_id, {"text": delta, "provisional": True})
                elif kind in ("tool.started", "tool.completed"):
                    try:
                        call_id = bounded_id(raw.get("call_id"))
                    except AgentError:
                        raise AgentError("tool_call_invalid", "events", submitted="yes") from None
                    if kind == "tool.started":
                        run.tools += 1
                        if run.tools > run.budget.tool_calls or call_id in run.calls:
                            raise AgentError("tool_budget_or_duplicate", "events", submitted="yes")
                        if not self._tool_observation_allowed(raw):
                            raise AgentError("device_or_write_tool_forbidden_i1", "events", submitted="yes")
                        run.calls.add(call_id)
                    else:
                        if call_id not in run.calls or call_id in run.results:
                            raise AgentError("tool_result_unpaired", "events", submitted="yes")
                        run.results.add(call_id)
                    # These are observations, never execution authorization.
                    yield Event("tool_requested" if kind == "tool.started" else "tool_result",
                                run_id, {"call_id": call_id, "observed": True})
                elif kind == "approval.request":
                    self.cancel(run_id)  # voice text cannot approve host operations
                    yield Event("approval_required", run_id, {"trusted_desktop_required": True})
                elif kind == "run.completed":
                    output, usage = raw.get("output"), raw.get("usage")
                    if (not isinstance(output, str) or not output.strip()
                            or len(output.encode()) > run.budget.output_bytes
                            or (run.text and run.text != output)
                            or run.calls != run.results or not isinstance(usage, dict)):
                        raise AgentError("completion_invalid", "events", submitted="yes")
                    if (type(usage.get("model_requests")) is not int
                            or usage["model_requests"] != run.models or run.models < 1
                            or type(usage.get("tool_calls")) is not int
                            or usage["tool_calls"] != run.tools
                            or type(usage.get("output_tokens")) is not int
                            or not 0 <= usage["output_tokens"] <= run.budget.output_tokens
                            or type(usage.get("background_requests")) is not int
                            or usage["background_requests"] != 0
                            or raw.get("history_committed") is not True):
                        raise AgentError("usage_or_history_unverified", "events", submitted="yes")
                    extra = self._completion_extra(raw)
                    if not self._finish(run, "completed"):
                        continue
                    yield Event("usage", run_id, {"model_requests": run.models,
                                "tool_calls": run.tools, "output_tokens": usage["output_tokens"],
                                "cost_usd": None})
                    yield Event("completed", run_id, {"text": output, "truncated": False,
                                                       **extra})
                    return
                elif kind in ("run.cancelled", "run.failed"):
                    state = "cancelled" if kind == "run.cancelled" else "failed"
                    extra = self._failure_extra(raw)
                    if not self._finish(run, state):
                        continue
                    yield Event(state, run_id, {"reason": "agent_cancelled" if state == "cancelled" else "agent_failed",
                                               **extra})
                    return
                else:
                    raise AgentError("event_unsupported", "events", submitted="yes")
            raise AgentError("stop_unconfirmed" if run.state == "invalidated" else "stream_incomplete", "events", submitted="yes")
        except AgentError as exc:
            self.cancel(run_id)
            # Keep the session quarantined: unknown remote work must not overlap a new turn.
            yield Event("failed", run_id, exc.public())
        except (UnicodeError, ValueError, TypeError, KeyError):
            self.cancel(run_id)
            yield Event("failed", run_id, AgentError("event_payload_invalid", "events", submitted="yes").public())
        finally:
            if run.state == "running":
                self.cancel(run_id)
