"""I1 supervised Hermes service. Native Agent runs in an owned isolated worker.

No import of the installed Agent and no default live provider/service endpoint.
Provider dispatch, role history, cancellation and HTTP share one authority.
"""
from dataclasses import asdict
import copy
import json
import os
from pathlib import Path
import queue
import secrets
import sqlite3
import socket
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .agent_adapter import AgentError, Budget, bounded_id
from .agents.hermes import CONTRACT, REQUIRED, strict_json


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


class HistoryStore:
    """Lossless native message JSON; atomic turn claim and history commit.

    Restart quarantines unfinished runs. It never retries or resumes them.
    """
    def __init__(self, path, profile='ferrofluid-i1'):
        self.lock = threading.RLock()
        self.file_lock = None
        if path != ':memory:':
            self.file_lock = open(str(path) + '.lock', 'a+b')
            try:
                if self.file_lock.seek(0, os.SEEK_END) == 0:
                    self.file_lock.write(b'1')
                    self.file_lock.flush()
                self.file_lock.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(self.file_lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.file_lock.close()
                raise AgentError('database_already_owned', 'config') from None
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute('CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        row = self.db.execute("SELECT value FROM metadata WHERE key='profile'").fetchone()
        if row and row[0] != profile:
            self.close()
            raise AgentError('database_profile_mismatch', 'config')
        self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('profile',?)", (profile,))
        self.db.execute('CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, memory TEXT, history TEXT NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, session TEXT, turn TEXT, state TEXT, UNIQUE(session,turn))')
        self.db.execute("UPDATE runs SET state='quarantined' WHERE state IN ('running','stopping')")
        self.db.commit()

    def claim(self, session, memory, turn):
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM runs WHERE session=? AND state IN ('running','stopping','quarantined')", (session,)).fetchone():
                raise AgentError('session_quarantined_or_active', 'admission')
            row = self.db.execute('SELECT memory,history FROM sessions WHERE key=?', (session,)).fetchone()
            if row and row[0] != memory:
                raise AgentError('scope_mismatch', 'admission')
            run_id = 'run_' + secrets.token_hex(16)
            try:
                self.db.execute('INSERT INTO runs VALUES (?,?,?,?)', (run_id, session, turn, 'running'))
            except sqlite3.IntegrityError:
                raise AgentError('turn_already_claimed', 'admission') from None
            if row is None:
                self.db.execute('INSERT INTO sessions VALUES (?,?,?)', (session, memory, '[]'))
            return run_id, strict_json(row[1]) if row else []

    def finish(self, run_id, state, history=None):
        with self.lock, self.db:
            row = self.db.execute('SELECT session,state FROM runs WHERE id=?', (run_id,)).fetchone()
            if not row or row[1] not in ('running', 'stopping'):
                raise AgentError('run_state_invalid', 'store')
            if history is not None:
                self.db.execute('UPDATE sessions SET history=? WHERE key=?', (encoded(history).decode(), row[0]))
            self.db.execute('UPDATE runs SET state=? WHERE id=?', (state, run_id))

    def history(self, session):
        with self.lock:
            row = self.db.execute('SELECT history FROM sessions WHERE key=?', (session,)).fetchone()
            return strict_json(row[0]) if row else []

    def close(self):
        self.db.close()
        if self.file_lock:
            self.file_lock.close()
            self.file_lock = None

    def batch_state(self, limit):
        with self.lock, self.db:
            row = self.db.execute("SELECT value FROM metadata WHERE key='batch_limit'").fetchone()
            if row and int(row[0]) != limit:
                raise AgentError('batch_limit_changed', 'config')
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('batch_limit',?)", (str(limit),))
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('batch_models','0')")
            return int(self.db.execute("SELECT value FROM metadata WHERE key='batch_models'").fetchone()[0])

    def reserve_batch(self, limit):
        with self.lock, self.db:
            count = int(self.db.execute("SELECT value FROM metadata WHERE key='batch_models'").fetchone()[0])
            if count >= limit:
                raise AgentError('model_budget_exceeded', 'supervisor', submitted='yes')
            self.db.execute("UPDATE metadata SET value=? WHERE key='batch_models'", (str(count + 1),))
            return count + 1


class RunControl:
    def __init__(self, run_id, budget, batch, clock=time.monotonic):
        self.id, self.budget, self.batch, self.clock = run_id, budget, batch, clock
        self.deadline = clock() + budget.wall_seconds
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.done = threading.Event()
        self.events = []
        self.models = self.tools = self.tokens = 0
        self.calls, self.results = set(), set()
        self.violation = None
        self.worker = None
        self.stream_claimed = False
        self.state = 'running'

    def check(self):
        if self.stop.is_set():
            raise AgentError('run_cancelled', 'supervisor', submitted='yes')
        if self.clock() >= self.deadline:
            self.fail('wall_budget_exceeded')
        if self.violation:
            raise AgentError(self.violation, 'supervisor', submitted='yes')

    def fail(self, code):
        self.violation = code
        raise AgentError(code, 'supervisor', submitted='yes')

    def emit(self, kind, **fields):
        with self.lock:
            terminal = kind in ('run.failed', 'run.cancelled', 'run.completed')
            if len(self.events) >= self.budget.events - (0 if terminal else 1):
                self.fail('event_budget_exceeded')
            self.events.append(dict(event=kind, run_id=self.id, sequence=len(self.events)+1, **fields))

    def reserve_model(self):
        with self.lock, self.batch.lock:
            self.check()
            if self.models >= self.budget.model_requests or self.batch.models >= self.batch.limit:
                self.fail('model_budget_exceeded')
            if self.tokens >= self.budget.output_tokens:
                self.fail('token_budget_exceeded')
            # Persist before even emitting the reservation; failures never
            # regain a spent slot after a server/process restart.
            if len(self.events) >= self.budget.events - 1:
                self.fail('event_budget_exceeded')
            if self.batch.store:
                self.batch.models = self.batch.store.reserve_batch(self.batch.limit)
            else:
                self.batch.models += 1
            self.emit('model.requested', request_kind='foreground')
            self.models += 1
            return self.budget.output_tokens - self.tokens


class BatchBudget:
    def __init__(self, model_requests=2, store=None):
        if type(model_requests) is not int or not 1 <= model_requests <= 32:
            raise AgentError('batch_budget_invalid', 'config')
        self.limit, self.models, self.lock = model_requests, 0, threading.RLock()
        self.store = store
        if store:
            self.models = store.batch_state(self.limit)


def validate_history(history):
    if not isinstance(history, list) or len(encoded(history)) > 65536:
        raise AgentError('history_capacity_exceeded', 'history')
    pending, seen = set(), set()
    for message in history:
        if not isinstance(message, dict) or message.get('role') not in ('system', 'user', 'assistant', 'tool'):
            raise AgentError('history_invalid', 'history')
        role = message['role']
        if role == 'tool':
            call = message.get('tool_call_id')
            if call not in pending:
                raise AgentError('history_tool_unpaired', 'history')
            pending.remove(call)
        elif pending:
            raise AgentError('history_tool_unpaired', 'history')
        if role == 'assistant':
            for call in message.get('tool_calls', []):
                call_id = bounded_id(call.get('id'))
                fn = call.get('function', {})
                if call_id in seen or not isinstance(fn.get('name'), str) or not isinstance(fn.get('arguments'), str):
                    raise AgentError('history_tool_invalid', 'history')
                strict_json(fn['arguments'])
                pending.add(call_id)
                seen.add(call_id)
    if pending:
        raise AgentError('history_tool_unpaired', 'history')


class NativeHermes:
    """Launch only a pinned source export and an explicit dependency interpreter.

    -I -S skips user site, .pth/editable installations and inherited Python paths.
    A worker has no network, subprocesses or personal home. Every SDK transport
    attempt (even a retry) crosses the parent's pre-dispatch gate.
    """
    def __init__(self, stage, python, *, model='fixture-model'):
        from .hermes_stage import verify
        self.stage, self.python = Path(stage).resolve(), Path(python).resolve()
        if (not isinstance(model, str) or not model.strip() or len(model) > 128
                or any(ord(c) < 33 or ord(c) > 126 for c in model)):
            raise AgentError('model_invalid', 'config')
        self.model = model
        verify(self.stage)
        self.dependencies = self.python.parent.parent / 'Lib' / 'site-packages'
        if not self.python.is_file() or not self.dependencies.is_dir():
            raise AgentError('hermes_dependencies_missing', 'config')
        self.script = Path(__file__).with_name('hermes_worker.py').resolve()
        self.profile_root = self.script.parents[1] / 'agent-profile' / 'hermes'

    def _home(self, control):
        return tempfile.TemporaryDirectory(prefix='ff-hermes-worker-')

    def _prepare_home(self, control, home):
        (home / 'SOUL.md').write_bytes((self.profile_root / 'SOUL.md').read_bytes())
        (home / 'config.yaml').write_bytes((self.profile_root / 'config.yaml.example').read_bytes())

    def _init_options(self, control):
        return {}

    def execute(self, control, payload, dispatch):
        from .hermes_stage import verify
        with control.lock:
            control.check()
        verify(self.stage)
        with self._home(control) as temp:
            home = Path(temp)
            self._prepare_home(control, home)
            env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR') if key in os.environ}
            env.update(HERMES_HOME=temp, LOCALAPPDATA=temp, APPDATA=temp, USERPROFILE=temp,
                       HOME=temp, TMP=temp, TEMP=temp, HERMES_SKIP_UPDATE_CHECK='1',
                       HERMES_STREAM_RETRIES='0', PYTHONIOENCODING='utf-8')
            with control.lock:
                control.check()
                worker = subprocess.Popen([str(self.python), '-I', '-S', '-X', 'utf8', str(self.script)],
                    cwd=temp, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, encoding='utf-8', bufsize=1,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                control.worker = worker
            control.worker_exit_confirmed = False
            incoming = queue.Queue(maxsize=2)
            reader_done = threading.Event()
            reader_fault = []
            started = control.clock()
            trace = control.native_diagnostic = dict(version=1, phases=[], frames=0,
                result_seen=False, exit_observed=False, reader_done=False,
                reader_fault=None, worker_code=None, exit_wait_polls=0)

            def phase(name):
                # Fixed labels and relative timings only: no input, paths,
                # provider output, environment or exception values.
                if len(trace['phases']) < 16:
                    trace['phases'].append(dict(phase=name,
                        milliseconds=round(max(0, control.clock()-started)*1000)))

            def failed(reason):
                trace['failure'] = reason
                raise AgentError('native_worker_failed', 'worker', submitted='yes')

            def read():
                try:
                    while True:
                        line = worker.stdout.readline(1048577)
                        if not line:
                            break
                        if len(line.encode()) > 1048576 or not line.endswith('\n'):
                            reader_fault.append('worker_frame_invalid')
                            break
                        item = strict_json(line)
                        if not isinstance(item, dict):
                            reader_fault.append('worker_frame_invalid')
                            break
                        incoming.put_nowait(item)
                except queue.Full:
                    reader_fault.append('worker_queue_overflow')
                except Exception:
                    reader_fault.append('worker_reader_failed')
                finally:
                    # Separate signal cannot displace the final frame or be
                    # lost when the bounded queue is full. Never blocks on put.
                    reader_done.set()

            def reply(value):
                worker.stdin.write(encoded(value).decode() + '\n')
                worker.stdin.flush()

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            phase('spawned')
            result = None
            try:
                reply(dict(payload, **self._init_options(control), stage=str(self.stage), home=temp,
                           dependencies=str(self.dependencies)))
                phase('init_sent')
                while True:
                    with control.lock:
                        control.check()
                    if reader_fault:
                        failed(reader_fault[0])
                    try:
                        item = incoming.get(timeout=.025)
                    except queue.Empty:
                        if worker.poll() is not None:
                            trace['exit_observed'] = True
                        # OS exit does not mean the reader has drained stdout.
                        # Only EOF + an empty queue is a missing-result proof.
                        if reader_done.is_set() and incoming.empty():
                            if reader_fault:
                                failed(reader_fault[0])
                            failed('worker_eof_before_result')
                        continue
                    trace['frames'] += 1
                    if trace['frames'] > control.budget.events:
                        failed('worker_frame_budget_exceeded')
                    if item.get('kind') == 'result':
                        result = item.get('result')
                        if not isinstance(result, dict):
                            failed('worker_result_invalid')
                        trace['result_seen'] = True
                        phase('result_received')
                        reply({})
                        phase('result_acknowledged')
                        break
                    if item.get('kind') in ('eof', 'crash'):
                        control.diagnostic = item
                        failed('worker_crash' if item['kind'] == 'crash' else 'worker_eof_before_result')
                    if item.get('kind') in ('ready', 'provider', 'tool', 'native.permit', 'native.result'):
                        phase('dispatch_' + item['kind'].replace('.', '_'))
                    reply(dispatch(item))
                # Poll normal teardown within the original run deadline. A
                # poll timeout is not a business failure; cancel remains checked
                # between every wait. No model request/turn is retried here.
                while True:
                    with control.lock:
                        control.check()
                    try:
                        worker.wait(timeout=max(.001, min(.025, control.deadline-control.clock())))
                        break
                    except subprocess.TimeoutExpired:
                        trace['exit_wait_polls'] += 1
                trace['exit_observed'] = True
                phase('worker_exited')
                while not reader_done.wait(.025):
                    with control.lock:
                        control.check()
                if reader_fault:
                    failed(reader_fault[0])
                if not incoming.empty():
                    failed('worker_trailing_frame')
                with control.lock:
                    control.check()
                if worker.returncode != 0 or result is None:
                    failed('worker_exit_nonzero' if worker.returncode != 0 else 'worker_eof_before_result')
                return result
            finally:
                try:
                    if worker.poll() is None:
                        worker.kill()
                    worker.wait(timeout=2)
                    control.worker_exit_confirmed = True
                    worker.stdin.close()
                    worker.stdout.close()
                    reader.join(timeout=.2)
                finally:
                    trace.update(reader_done=reader_done.is_set(),
                        reader_fault=reader_fault[0] if reader_fault else None,
                        worker_code=worker.poll())
                    phase('cleanup_finished')


class Supervisor:
    def __init__(self, runtime, provider, *, database=':memory:', token=None,
                 profile='ferrofluid-i1', batch_limit=2, tools=False):
        self.runtime, self.provider, self.tools = runtime, provider, tools
        self.token = token or secrets.token_urlsafe(32)
        if (not isinstance(self.token, str) or not 24 <= len(self.token) <= 512
                or any(not 33 <= ord(c) <= 126 for c in self.token)):
            raise AgentError('authentication_config_invalid', 'config')
        self.profile = bounded_id(profile)
        self.store = HistoryStore(database, self.profile)
        try:
            self.batch = BatchBudget(batch_limit, self.store)
        except Exception:
            self.store.close()
            raise
        self.runs, self.lock = {}, threading.RLock()

    def capabilities(self):
        accepted = self._provider_admitted()
        return {'ferrofluid': dict(contract=CONTRACT, profile=self.profile,
                    cost_observable=False, **{key: accepted for key in REQUIRED}),
                'runtime': 'native_hermes_mediated', 'device_tools': False,
                'provider_mode': getattr(self.provider, 'mode', 'owned_fixture'),
                'batch_model_requests': self.batch.limit, 'batch_models_used': self.batch.models}

    def _provider_admitted(self):
        return getattr(self.provider, 'mode', 'owned_fixture') == 'owned_fixture'

    def _admit(self, body, budget):
        """Additional scoped candidate admission; the stock service stays closed."""

    def _system(self):
        return '你是磁流体音响的通用助手。自然中文回答，完整保留长回答。设备动作未启用；只读夹具不是实际状态。'

    def _created(self, control, body):
        """Trusted specialization hook; never an HTTP/model authorization API."""

    def _tool_schemas(self):
        return None

    def _allowed_tool(self, name):
        return self.tools and name == 'fixture_read'

    def _completion_extra(self, control):
        return {}

    def _settled(self, control, *, completed):
        """Trusted lifecycle notification before the terminal event is visible."""

    def _validate_final(self, control, output):
        """Optional domain fact-boundary check; never truncates an answer."""

    def start(self, body):
        if not self._provider_admitted():
            raise AgentError('provider_acceptance_required', 'admission')
        if not isinstance(body, dict) or set(body) != {'input', 'session_id', 'ferrofluid'}:
            raise AgentError('request_invalid', 'input')
        text, session, ext = body['input'], bounded_id(body['session_id']), body['ferrofluid']
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > 8192 or '\x00' in text:
            raise AgentError('input_invalid', 'input')
        if not isinstance(ext, dict) or set(ext) != {'contract', 'profile', 'turn_id', 'memory_scope', 'budget', 'device_tools'}:
            raise AgentError('request_invalid', 'input')
        if ext['contract'] != CONTRACT or ext['profile'] != self.profile or ext['device_tools'] is not False:
            raise AgentError('scope_or_contract_denied', 'admission')
        turn, memory = bounded_id(ext['turn_id']), bounded_id(ext['memory_scope'])
        if not isinstance(ext['budget'], dict) or set(ext['budget']) != set(asdict(Budget())):
            raise AgentError('budget_invalid', 'input')
        try:
            budget = Budget(**ext['budget'])
        except TypeError:
            raise AgentError('budget_invalid', 'input') from None
        with self.lock:
            if len(self.runs) >= 128:
                raise AgentError('service_capacity_reached', 'admission')
            if sum(not r.done.is_set() for r in self.runs.values()) >= 2:
                raise AgentError('service_active_capacity_reached', 'admission')
            if self.batch.models >= self.batch.limit:
                raise AgentError('batch_budget_exceeded', 'admission')
            history = self.store.history(session)
            validate_history(history)
            if len(encoded(history + [{'role': 'user', 'content': text}])) > 65536:
                raise AgentError('history_capacity_exceeded', 'admission')
            self._admit(body, budget)
            run_id, history = self.store.claim(session, memory, turn)
            control = RunControl(run_id, budget, self.batch)
            self.runs[run_id] = control
            try:
                self._created(control, body)
            except Exception:
                self.store.finish(run_id, 'failed')
                self.runs.pop(run_id, None)
                raise
            thread = threading.Thread(target=self._work, args=(control, session, text, history), daemon=True)
            control.thread = thread
            thread.start()
            return {'run_id': run_id}

    def _dispatch(self, control, item):
        with control.lock:
            control.check()
        if item.get('kind') == 'ready':
            if (item.get('native_class') != 'run_agent.AIAgent'
                    or item.get('checks') != dict(network=True, private_read=True,
                                                 outside_write=True, process=True)):
                control.fail('isolation_unverified')
            control.isolation = item['checks']
            return {}
        if item.get('kind') == 'provider':
            if item.get('foreground') is not True:
                control.diagnostic = {'frames': item.get('frames')}
                control.fail('background_request_denied')
            body = item.get('body')
            if (not isinstance(body, dict) or body.get('model') != getattr(self.runtime, 'model', 'fixture-model')):
                control.fail('provider_request_invalid')
            validate_history(body.get('messages'))
            remaining = control.reserve_model()
            body = copy.deepcopy(body)
            body.pop('stream', None)
            body.pop('stream_options', None)
            # Override *both* aliases, never allow an SDK/helper to enlarge the cap.
            body.pop('max_tokens', None)
            body['max_completion_tokens'] = remaining
            response = self.provider(body, control)
            with control.lock:
                control.check()
                if not isinstance(response, dict) or len(encoded(response)) > 262144:
                    control.fail('provider_response_invalid')
                if response.get('status', 200) != 200:
                    control.fail('provider_attempt_failed')
                value = response.get('body')
                usage = value.get('usage', {}) if isinstance(value, dict) else {}
                tokens = usage.get('completion_tokens')
                if type(tokens) is not int or not 0 <= tokens <= remaining:
                    control.fail('provider_usage_unverified')
                control.tokens += tokens
                choices = value.get('choices')
                if not isinstance(choices, list) or len(choices) != 1:
                    control.fail('provider_response_invalid')
                message = choices[0].get('message', {})
                if choices[0].get('finish_reason') not in ('stop', 'tool_calls'):
                    control.fail('provider_output_incomplete')
                if len(encoded(message)) > control.budget.output_bytes + 16384:
                    control.fail('output_budget_exceeded')
                proposed = message.get('tool_calls', [])
                if not isinstance(proposed, list) or len(proposed) > 32:
                    control.fail('provider_tools_invalid')
                unauthorized = any(not isinstance(c, dict)
                    or not self._allowed_tool(c.get('function', {}).get('name')) for c in proposed)
                if unauthorized:
                    control.emit('approval.request', trusted_desktop_required=True)
            if unauthorized:
                # No tool enters Hermes dispatch and no approval-grant endpoint
                # exists. Give the consuming gateway the chance to stop the run.
                control.stop.wait(max(0, control.deadline - control.clock()))
                with control.lock:
                    control.check()
                    control.fail('tool_not_authorized_i1')
            return response
        if item.get('kind') == 'tool':
            with control.lock:
                control.check()
                name, args, call = item.get('name'), item.get('arguments'), bounded_id(item.get('call_id'))
                if not self.tools or name != 'fixture_read':
                    control.emit('approval.request', trusted_desktop_required=True)
                    control.fail('tool_not_authorized_i1')
                if (not isinstance(args, dict) or set(args) != {'key'}
                        or args['key'] not in ('project', 'answer_tail')):
                    control.fail('tool_arguments_invalid')
                if control.tools >= control.budget.tool_calls or call in control.calls:
                    control.fail('tool_budget_or_duplicate')
                control.tools += 1
                control.calls.add(call)
                control.emit('tool.started', call_id=call, read_only=True)
                result = {'status': 'ok', 'fixture': args['key'], 'value': '离线夹具事实；无设备状态。'}
                control.results.add(call)
                control.emit('tool.completed', call_id=call)
                return {'result': result}
        control.fail('worker_protocol_invalid')

    def _work(self, control, session, text, history):
        try:
            result = self.runtime.execute(control, {
                'input': text, 'session': session, 'history': history,
                'system': self._system(),
                'tools': self.tools, 'tool_schemas': self._tool_schemas(),
                'max_iterations': control.budget.model_requests + 2,
                'model': getattr(self.runtime, 'model', 'fixture-model'),
                'output_tokens': control.budget.output_tokens},
                lambda item: self._dispatch(control, item))
            with control.lock:
                control.check()
                output, messages = result.get('final_response'), result.get('messages')
                if (result.get('completed') is not True or result.get('failed')
                        or result.get('interrupted') or control.models < 1
                        or not isinstance(output, str) or not output.strip()
                        or len(output.encode()) > control.budget.output_bytes
                        or control.calls != control.results):
                    control.fail('native_result_unverified')
                validate_history(messages)
                # Hermes may prepend a system message on the initial turn.
                clean = [m for m in messages if m.get('role') != 'system']
                previous = [m for m in history if m.get('role') != 'system']
                if (len(clean) < len(previous) + 2 or clean[:len(previous)] != previous
                        or clean[len(previous)].get('role') != 'user'
                        or clean[len(previous)].get('content') != text):
                    control.fail('history_continuity_invalid')
                if clean[-1].get('role') != 'assistant' or clean[-1].get('content') != output:
                    control.fail('history_output_invalid')
                self._validate_final(control, output)
                # Reserve event space before atomic commit; stop shares this lock.
                chunks = [output[i:i+1024] for i in range(0, len(output), 1024)]
                if len(control.events) + len(chunks) + 1 > control.budget.events:
                    control.fail('event_budget_exceeded')
                terminal = dict(event='run.completed', run_id=control.id,
                    sequence=len(control.events) + len(chunks) + 1, output=output,
                    history_committed=True, usage={'model_requests': control.models,
                    'tool_calls': control.tools, 'output_tokens': control.tokens, 'background_requests': 0},
                    **self._completion_extra(control))
                if len(encoded(terminal)) + 7 > 65536:
                    control.fail('event_frame_too_large')
                self.store.finish(control.id, 'completed', messages)
                self._settled(control, completed=True)
                for chunk in chunks:
                    control.emit('message.delta', delta=chunk)
                control.emit('run.completed', output=output, history_committed=True,
                    usage={'model_requests': control.models, 'tool_calls': control.tools,
                           'output_tokens': control.tokens, 'background_requests': 0},
                    **self._completion_extra(control))
                control.state = 'completed'
                control.done.set()
        except Exception as exc:
            with control.lock:
                control.failure_diagnostic = dict(
                    exception_type=type(exc).__name__ if type(exc) in (
                        AgentError, OSError, TimeoutError, subprocess.TimeoutExpired,
                        BrokenPipeError, ValueError, KeyError, TypeError, RuntimeError) else 'Exception',
                    code=exc.code if isinstance(exc, AgentError) else 'native_worker_failed',
                    stage=exc.stage if isinstance(exc, AgentError) else 'worker')
                confirmed = (control.worker is None or (
                    control.worker.poll() is not None and getattr(control, 'worker_exit_confirmed', False)))
                confirmed = confirmed and getattr(control, 'provider_exit_confirmed', True)
                cancelled = control.stop.is_set() and confirmed
                state = 'cancelled' if cancelled else 'failed' if confirmed else 'quarantined'
                self.store.finish(control.id, state)
                self._settled(control, completed=False)
                control.state = state
                if confirmed:
                    control.emit('run.' + ('cancelled' if cancelled else 'failed'), reason=(
                        'run_cancelled' if cancelled else exc.code if isinstance(exc, AgentError) else 'native_worker_failed'),
                        **self._completion_extra(control))
                # A cleanup failure never emits a trusted terminal event.
                # SSE ends incomplete, retaining client + persistent quarantine.
                control.done.set()
        finally:
            control.done.set()

    def get(self, run_id):
        with self.lock:
            if run_id not in self.runs:
                raise AgentError('run_unknown', 'input')
            return self.runs[run_id]

    def stop_run(self, run_id):
        control = self.get(run_id)
        with control.lock:
            if control.done.is_set():
                state = 'stopping' if control.state == 'quarantined' else control.state
                return {'run_id': run_id, 'status': state}
            control.stop.set()
            cancel_provider = getattr(self.provider, 'cancel', None)
            if cancel_provider:
                cancel_provider(run_id)
            if control.worker is not None and control.worker.poll() is None:
                try:
                    control.worker.kill()
                except OSError:
                    pass
            return {'run_id': run_id, 'status': 'stopping'}

    def close(self):
        for run_id in list(self.runs):
            self.stop_run(run_id)
        for control in self.runs.values():
            control.thread.join(timeout=3)
            if not control.done.is_set() or control.state == 'quarantined':
                raise AgentError('worker_stop_unconfirmed', 'shutdown', submitted='yes')
        self.store.close()


class SupervisorHTTP(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, supervisor):
        self.supervisor = supervisor
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(('127.0.0.1', 0), SupervisorHandler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class SupervisorHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(3)
        self.timer = threading.Timer(3, self.expire)
        self.timer.daemon = True
        self.timer.start()

    def expire(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def finish(self):
        self.timer.cancel()
        super().finish()

    def send_json(self, status, body):
        data = encoded(body)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (OSError, ValueError):
            self.close_connection = True

    def do_GET(self):
        self.route(False)

    def do_POST(self):
        self.route(True)

    def route(self, post):
        s = self.server.supervisor
        supplied = self.headers.get('Authorization', '')
        if (len(self.headers.get_all('Authorization', [])) != 1
                or not supplied.isascii()
                or not secrets.compare_digest(supplied, 'Bearer ' + s.token)):
            return self.send_json(401, AgentError('authentication_failed', 'auth').public())
        try:
            body = None
            if post:
                lengths = self.headers.get_all('Content-Length', [])
                if self.headers.get('Transfer-Encoding') or len(lengths) != 1 or not lengths[0].isdigit():
                    raise AgentError('request_invalid', 'input')
                length = int(lengths[0])
                if length > 32768:
                    raise AgentError('request_too_large', 'input')
                body = strict_json(self.rfile.read(length))
            if self.path == '/v1/capabilities' and not post:
                return self.send_json(200, s.capabilities())
            if self.path == '/v1/runs' and post:
                return self.send_json(202, s.start(body))
            parts = self.path.split('/')
            if len(parts) != 5 or parts[:3] != ['', 'v1', 'runs']:
                return self.send_json(404, {'reason': 'route_unknown'})
            run_id = bounded_id(parts[3])
            if parts[4] == 'stop' and post and body == {}:
                return self.send_json(200, s.stop_run(run_id))
            if parts[4] != 'events' or post:
                return self.send_json(404, {'reason': 'route_unknown'})
            control, index = s.get(run_id), 0
            with control.lock:
                if control.stream_claimed:
                    raise AgentError('events_already_consumed', 'admission')
                control.stream_claimed = True
            self.timer.cancel()
            self.timer = threading.Timer(max(.01, control.deadline - control.clock() + 3), self.expire)
            self.timer.daemon = True
            self.timer.start()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            while True:
                with control.lock:
                    events = control.events[index:]
                    done = control.done.is_set()
                for event in events:
                    self.wfile.write(b'data: ' + encoded(event) + b'\n\n')
                    self.wfile.flush()
                    index += 1
                if done:
                    return
                control.done.wait(.025)
        except AgentError as exc:
            status = 409 if exc.stage == 'admission' or exc.code == 'run_unknown' else 400
            return self.send_json(status, exc.public())
        except (ValueError, TypeError, KeyError, UnicodeError):
            return self.send_json(400, AgentError('request_invalid', 'input').public())
        except OSError:
            if not post and self.path.endswith('/events') and 'control' in locals():
                s.stop_run(control.id)
            self.close_connection = True


@contextmanager
def supervised_service(supervisor):
    server = SupervisorHTTP(supervisor)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
    thread.start()
    try:
        yield 'http://127.0.0.1:' + str(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        supervisor.close()
