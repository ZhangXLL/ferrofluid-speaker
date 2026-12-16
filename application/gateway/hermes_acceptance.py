"""One-shot I1 candidate acceptance. Import/check never resolves credentials.

Only the explicit CLI live branch constructs ProcessHTTPS. Native Hermes still
owns reasoning; this module only owns admission, budgets and provider transport.
"""
from dataclasses import asdict
import hashlib
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from .agent_adapter import AgentError, Budget, Scope, bounded_id
from .agent_supervisor import Supervisor, encoded
from .agents.hermes import strict_json

ROOT = Path(__file__).resolve().parents[1]
ENDPOINT = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-flash'
CREDENTIAL_ENV = 'FERRO_HERMES_ACCEPTANCE_DEEPSEEK_KEY'
AUTHORIZATION = 'I1-HERMES-2-RUNS-2-ATTEMPTS'
BUDGET = Budget(model_requests=1, tool_calls=0)
LIMITS = dict(runs=2, batch_model_attempts=2, **asdict(BUDGET))
PROMPTS = (
    '这是独立实例的文字验收。请用自然中文写至少300字，解释通用Agent、项目网关与固件的分工，'
    '不要使用工具或声称操作设备。最后单独写：验收标记：青松742。',
    '请引用上一轮的完整验收标记，并简述上一轮三层分工。不要使用工具。',
)


def load_config(path):
    path = Path(path)
    if path.stat().st_size > 8192:
        raise AgentError('acceptance_config_invalid', 'config')
    value = strict_json(path.read_bytes())
    expected_provider = dict(endpoint=ENDPOINT, model=MODEL, thinking='disabled',
                             token_parameter='max_tokens', credential_env=CREDENTIAL_ENV)
    if (not isinstance(value, dict) or set(value) != {'schema', 'instance', 'profile', 'provider', 'limits'}
            or type(value['schema']) is not int or value['schema'] != 1
            or value['provider'] != expected_provider or value['limits'] != LIMITS
            or any(type(v) is not int for v in value['limits'].values())):
        raise AgentError('acceptance_config_invalid', 'config')
    instance, profile = bounded_id(value['instance']), bounded_id(value['profile'])
    if not instance.startswith('hermes-i1-') or profile != 'ferrofluid-i1-' + instance[10:]:
        raise AgentError('acceptance_instance_invalid', 'config')
    return value, hashlib.sha256(encoded(value)).hexdigest()


def resolve_credential():
    """Called once, only after explicit permit and durable fresh instance claim."""
    return os.environ.get(CREDENTIAL_ENV)


def scope(config, index):
    return Scope('acceptance-device', 'acceptance-gateway', 'acceptance-household',
                 'anonymous', config['instance'], 'turn_' + str(index + 1), 1)


def wire_request(body):
    """An exact provider profile: no tools, reasoning, retry or arbitrary fields."""
    if (not isinstance(body, dict) or body.get('model') != MODEL
            or type(body.get('max_completion_tokens')) is not int
            or not 1 <= body['max_completion_tokens'] <= BUDGET.output_tokens
            or body.get('tools') or body.get('tool_choice') not in (None, 'none')):
        raise AgentError('candidate_request_invalid', 'provider', submitted='yes')
    return dict(model=MODEL, messages=body['messages'], max_tokens=body['max_completion_tokens'],
                thinking={'type': 'disabled'}, stream=False)


class ProcessHTTPS:
    """One physical POST in an owned killable process, including DNS/TLS.

    Secret goes over stdin, never argv/env or the native Agent worker. No
    connection reuse, retry, proxy, redirect, provider fallback or usage probe.
    """
    def __init__(self, key):
        if (not isinstance(key, str) or not 8 <= len(key) <= 4096
                or any(not 33 <= ord(c) <= 126 for c in key)):
            raise AgentError('acceptance_key_invalid', 'config')
        self._key = key
        self.active, self.lock = {}, threading.RLock()
        self.attempts = 0

    def cancel(self, run_id):
        with self.lock:
            worker = self.active.get(run_id)
            if worker is not None and worker.poll() is None:
                try:
                    worker.kill()
                except OSError:
                    pass

    def __call__(self, body, control):
        env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
        # This worker imports stdlib only and has no personal cwd/profile/env.
        script = Path(__file__).with_name('hermes_https_worker.py')
        import sys
        with control.lock:
            control.check()
            worker = subprocess.Popen([sys.executable, '-I', '-S', '-X', 'utf8', str(script)],
                cwd=str(script.parent), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            with self.lock:
                self.active[control.id] = worker
                self.attempts += 1  # Conservative: failures before POST also consume this permit.
        control.provider_exit_confirmed = False
        timer = threading.Timer(max(.01, control.deadline - control.clock()), self.cancel, (control.id,))
        timer.daemon = True
        timer.start()
        replies = queue.Queue(maxsize=2)

        def read():
            try:
                raw = worker.stdout.read(524289)
                replies.put_nowait(raw)
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            with control.lock:
                control.check()
                # Persistent reservation was made before entering this callable.
                # Sending the sole permit is serialized against stop.
                worker.stdin.write(encoded(dict(key=self._key, body=body,
                    timeout=max(.01, control.deadline - control.clock()))))
                worker.stdin.close()
            while True:
                control.check()
                try:
                    raw = replies.get(timeout=.025)
                    break
                except queue.Empty:
                    continue
            worker.wait(timeout=.5)
            control.check()
            if worker.returncode or len(raw) > 524288:
                raise AgentError('provider_attempt_failed', 'provider', submitted='yes')
            result = strict_json(raw)
            if not isinstance(result, dict) or result.get('status') != 200:
                raise AgentError('provider_attempt_failed', 'provider', submitted='yes')
            return result
        except AgentError:
            raise
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise AgentError('provider_attempt_failed', 'provider', submitted='yes') from None
        finally:
            timer.cancel()
            if worker.poll() is None:
                worker.kill()
            try:
                worker.wait(timeout=.5)
                control.provider_exit_confirmed = True
            finally:
                worker.stdout.close()
                if not worker.stdin.closed:
                    worker.stdin.close()
                reader.join(timeout=.1)
                with self.lock:
                    self.active.pop(control.id, None)


class CandidateProvider:
    mode = 'controlled_candidate_not_production_accepted'

    def __init__(self, transport):
        self.transport = transport

    def cancel(self, run_id):
        cancel = getattr(self.transport, 'cancel', None)
        if cancel:
            cancel(run_id)

    def __call__(self, body, control):
        result = self.transport(wire_request(body), control)
        value = result.get('body', {}) if isinstance(result, dict) else {}
        if isinstance(value, dict) and result.get('status') == 200:
            if value.get('model') != MODEL:
                control.fail('candidate_response_model_mismatch')
            for choice in value.get('choices', []):
                message = choice.get('message', {})
                if message.get('reasoning_content'):
                    control.fail('candidate_unexpected_reasoning')
            details = value.get('usage', {}).get('completion_tokens_details', {})
            if details.get('reasoning_tokens', 0) != 0:
                control.fail('candidate_unexpected_reasoning')
        return result


class AcceptanceSupervisor(Supervisor):
    """Only the exact instance/session/two prompts and fixed budget may run.

    Stock Supervisor remains closed to this provider. This class advertises
    controlled candidate mechanics, never a production acceptance verdict.
    """
    def __init__(self, runtime, provider, config, database):
        if (type(provider) is not CandidateProvider or runtime.model != MODEL
                or type(provider.transport) not in (ProcessHTTPS, RehearsalTransport)):
            raise AgentError('candidate_assembly_invalid', 'config')
        self.config, self.admitted = config, 0
        self.batch_started = time.monotonic()
        super().__init__(runtime, provider, database=database, profile=config['profile'],
                         batch_limit=2, tools=False)
        if self.store.db.execute("SELECT 1 FROM metadata WHERE key='acceptance_config'").fetchone():
            self.store.close()
            raise AgentError('acceptance_instance_consumed', 'admission')
        with self.store.db:
            self.store.db.execute("INSERT INTO metadata VALUES ('acceptance_config',?)",
                (hashlib.sha256(encoded(config)).hexdigest(),))

    def _provider_admitted(self):
        return type(self.provider) is CandidateProvider

    def _system(self):
        return ('你是磁流体音响的通用助手。自然中文回答，完整保留长回答。'
                '这是隔离实例的纯文字验收，不具备设备状态或设备执行权限。禁止工具及后台请求。')

    def _work(self, control, session, text, history):
        control.deadline = min(control.deadline, self.batch_started + 93)
        super()._work(control, session, text, history)

    def capabilities(self):
        result = super().capabilities()
        result.update(production_accepted=False, acceptance_only=True, instance=self.config['instance'])
        return result

    def _admit(self, body, budget):
        index = self.admitted
        if index >= 2 or time.monotonic() - self.batch_started >= 96:
            raise AgentError('acceptance_batch_consumed', 'admission')
        s = scope(self.config, index)
        if (budget != BUDGET or body['session_id'] != s.key() or body['input'] != PROMPTS[index]
                or body['ferrofluid']['turn_id'] != s.turn
                or body['ferrofluid']['memory_scope'] != s.key(memory=True)):
            raise AgentError('acceptance_scope_or_budget_denied', 'admission')
        if index and (len(self.runs) != 1 or next(iter(self.runs.values())).state != 'completed'):
            raise AgentError('acceptance_previous_not_completed', 'admission')
        if index:
            output = next(iter(self.runs.values())).events[-1].get('output', '')
            if len(output) < 300 or not output.rstrip().endswith('验收标记：青松742。'):
                raise AgentError('acceptance_previous_semantic_failed', 'admission')
        self.admitted += 1


class RehearsalTransport:
    """Owned fixture behind the identical candidate request profile; no network."""
    def __init__(self, scenario='continuity'):
        from .hermes_fixture import FixtureProvider
        self.fixture = FixtureProvider(scenario)
        self.requests = []

    def __call__(self, body, control):
        import copy
        self.requests.append(copy.deepcopy(body))
        internal = dict(body, max_completion_tokens=body['max_tokens'])
        result = self.fixture(internal, control)
        if result['status'] == 200:
            result['body']['model'] = MODEL
            message = result['body']['choices'][0]['message']
            if isinstance(message.get('content'), str):
                if sum(m['role'] == 'user' for m in body['messages']) == 1:
                    message['content'] += '\n验收标记：青松742。'
                else:
                    message['content'] = '上一轮完整验收标记：青松742。通用Agent理解上下文，网关监督权限与结果，固件负责实时链路。'
        return result


def claim_instance(config, digest):
    """Fresh directory is the durable one-shot claim; even failed runs consume it.

    No resume/reset option exists. A new instance requires a deliberate new
    config and new user authorization. Never search for an unused state path.
    """
    root = ROOT / '.agent-runtime' / 'acceptance'
    root.mkdir(parents=True, exist_ok=True)
    if root.resolve() != root.absolute():
        raise AgentError('acceptance_state_redirected', 'config')
    path = root / config['instance']
    try:
        path.mkdir()
    except FileExistsError:
        raise AgentError('acceptance_instance_consumed', 'admission') from None
    manifest = dict(instance=config['instance'], profile=config['profile'], config_sha256=digest,
                    model=MODEL, endpoint=ENDPOINT, limits=LIMITS, state='claimed_no_resume')
    (path / 'manifest.json').write_bytes(encoded(manifest))
    return path
