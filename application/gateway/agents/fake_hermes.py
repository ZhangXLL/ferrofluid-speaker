"""Owned ephemeral HTTP fixture. Does not import Hermes or call any provider.

Implements the PROPOSED supervised extension alongside Hermes-shaped runs.
Its success is evidence about the contract, not the installed Agent service.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import copy
import json
import secrets
import threading
import time
from .hermes import CONTRACT, REQUIRED

LONG_ANSWER = ("这是一段完整的离线长回答。音响中的通用助手负责理解问题、衔接上下文，"
               "并在需要时使用已授权的只读工具。项目网关独立管理设备权限与执行记录，"
               "因此一句自然语言不能直接成为设备动作。") * 4 + "末句核验：完整保留到这里。"


class FakeHermes:
    def __init__(self, scenario="normal"):
        self.scenario = scenario
        self.token = secrets.token_urlsafe(24)
        self.profile = "ferrofluid-i1"
        self.sessions, self.runs, self.requests = {}, {}, []
        self.model_requests = self.tool_calls = self.stop_calls = 0
        self.stock = False

    def capabilities(self):
        if self.stock:
            return {"object": "hermes.api_server.capabilities"}
        return {"ferrofluid": {"contract": CONTRACT, "profile": self.profile,
                **dict.fromkeys(REQUIRED, True), "cost_observable": False}}

    def start(self, body):
        ext = body["ferrofluid"]
        assert ext["contract"] == CONTRACT and ext["device_tools"] is False
        assert ext["profile"] == self.profile
        session, text, budget = body["session_id"], body["input"], ext["budget"]
        run_id = f"run_{len(self.runs) + 1}"
        history = self.sessions.setdefault(session, [])
        run = {"run_id": run_id, "status": "running", "text": text,
               "budget": budget, "history": history,
               "history_before": copy.deepcopy(history), "cancelled": False}
        self.runs[run_id] = run
        return {"run_id": run_id, "status": "started"}

    def events(self, run_id):
        run = self.runs[run_id]
        budget = run["budget"]
        models = tools = seq = 0

        def frame(kind, **kw):
            nonlocal seq
            seq += 1
            return {"event": kind, "run_id": run_id, "sequence": seq, **kw}

        def reserve_model():
            nonlocal models
            if models >= budget["model_requests"]:
                return False
            models += 1
            self.model_requests += 1
            return True

        if run["cancelled"]:
            if self.scenario == "late":
                yield frame("message.delta", delta="迟到内容不得输出")
                yield frame("tool.started", call_id="late", read_only=True)
                yield frame("run.completed", output="迟到完成")
            if self.scenario != "stop_unknown":
                run["status"] = "cancelled"
                yield frame("run.cancelled")
            return
        if self.scenario == "error":
            yield frame("run.failed", error="private exception text must not escape")
            return
        if not reserve_model():
            yield frame("run.failed")
            return
        yield frame("model.requested", request_kind="foreground")
        history = copy.deepcopy(run["history_before"])
        history.append({"role": "user", "content": run["text"]})
        if self.scenario == "approval":
            yield frame("approval.request", command="never expose raw command")
            run["status"] = "cancelled"
            yield frame("run.cancelled")
            return
        if self.scenario in ("tools", "unpaired"):
            for i in range(2):
                # Reserve tool BEFORE execution. Tests assert no over-budget dispatch.
                if tools >= budget["tool_calls"]:
                    yield frame("run.failed")
                    return
                tools += 1
                self.tool_calls += 1
                call_id = f"call_{i}"
                history.append({"role": "assistant", "content": None, "tool_calls": [
                    {"id": call_id, "type": "function", "function": {
                        "name": "fixture_read", "arguments": "{}"}}]})
                yield frame("tool.started", call_id=call_id, read_only=True)
                history.append({"role": "tool", "tool_call_id": call_id,
                                "content": json.dumps({"status": "ok", "fixture": i})})
                yield frame("tool.completed", call_id="wrong" if self.scenario == "unpaired" else call_id)
                if not reserve_model():
                    yield frame("run.failed")
                    return
                yield frame("model.requested", request_kind="foreground")
        output = LONG_ANSWER
        if self.scenario == "overflow":
            output *= 200
        elif self.scenario == "followup":
            # The fixture consults role-bearing history, not just a session ID.
            tools_in_history = sum(m["role"] == "tool" for m in history)
            output = f"上次助手完整回答末句是：{history[-2]['content'][-16:]}；工具结果数：{tools_in_history}。"
        if len(output.encode()) > budget["output_bytes"]:
            yield frame("run.failed", reason="output_budget_exceeded")
            return
        for start in range(0, len(output), 53):
            event = frame("message.delta", delta=output[start:start + 53])
            if self.scenario == "mismatch":
                event["run_id"] = "foreign"
            yield event
            if self.scenario == "duplicate":
                yield event
        history.append({"role": "assistant", "content": output})
        run["history"][:] = history
        run["status"] = "completed"
        yield frame("run.completed", output=output, history_committed=True,
                    usage={"model_requests": models, "tool_calls": tools,
                           "output_tokens": 600, "background_requests": 0})


@contextmanager
def fake_service(scenario="normal"):
    fixture = FakeHermes(scenario)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *_args):
            pass

        def send_json(self, status, value):
            raw = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def authorized(self):
            if self.headers.get("Authorization") != "Bearer " + fixture.token:
                self.send_json(401, {"error": "fixture secret must not escape"})
                return False
            fixture.requests.append((self.command, self.path))
            return True

        def do_GET(self):
            if not self.authorized():
                return
            if self.path == "/v1/capabilities":
                if fixture.scenario == "slow_headers":
                    try:
                        self.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
                        for _ in range(30):
                            self.wfile.write(b"x")
                            self.wfile.flush()
                            time.sleep(.1)
                        self.wfile.write(b"\r\n\r\n{}")
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass
                    return
                if fixture.scenario == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1884/")
                    self.end_headers()
                    return
                self.send_json(200, fixture.capabilities())
            elif self.path.endswith("/events"):
                run_id = self.path.split("/")[-2]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    if fixture.scenario == "malformed":
                        self.wfile.write(b'data: {"event":1,"event":2}\n\n')
                        self.wfile.flush()
                        return
                    if fixture.scenario == "slow":
                        # Keep bytes arriving below the socket idle timeout.
                        # Absolute deadline must still interrupt this stream.
                        for _ in range(30):
                            self.wfile.write(b":")
                            self.wfile.flush()
                            time.sleep(.1)
                        return
                    for event in fixture.events(run_id):
                        data = json.dumps(event, ensure_ascii=False).encode()
                        self.wfile.write(b"data: " + data + b"\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
            else:
                self.send_json(404, {})

        def do_POST(self):
            if not self.authorized():
                return
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 32768:
                self.send_json(400, {})
                return
            body = json.loads(self.rfile.read(length))
            if self.path == "/v1/runs":
                self.send_json(202, fixture.start(body))
            elif self.path.endswith("/stop"):
                run_id = self.path.split("/")[-2]
                fixture.stop_calls += 1
                fixture.runs[run_id]["cancelled"] = True
                self.send_json(200, {"run_id": run_id, "status": "stopping"})
            else:
                self.send_json(404, {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    fixture.endpoint = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fixture
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
