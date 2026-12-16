"""I2 owned fake authority/device/provider. Never constructs a real connection."""
import copy
import json
import time
from .agent_adapter import Scope
from .agent_bridge import HostTurn
from .agent_tools import CAPABILITIES, REQUEST
from .core import Policy
from .hermes_fixture import FixtureProvider


class FixtureAuthority:
    def __init__(self):
        self.records = [dict(id=27, name='验收灯', state=4, revision=6, crc=123456)]
        self.base = Policy([dict(target='speaker', name='音响', aliases=['音响'],
            actions=['play', 'pause', 'next', 'previous', 'stop'])])
        self.mqtt = dict(device_id='aabbccddeeff', session_id='a'*32, generation=9,
                         connected=True, clock_valid=True)
        self.session, self.capture, self.sequence = 'b'*32, 'c'*32, 1
        self.epoch, self.owner = 1, 'cloud'
        self.active, self.guard, self.consumed = True, False, True
        self.endpoint, self.reads = 'owned-fixture-endpoint-v1', 0

    def __call__(self):
        self.reads += 1
        return dict(base_policy=self.base, records=copy.deepcopy(self.records),
            mqtt=dict(self.mqtt, now_unix_ms=int(time.time()*1000)), dialog_session=self.session,
            capture=self.capture, turn=self.sequence, owner_epoch=self.epoch, owner=self.owner,
            active=self.active, playback_guard=self.guard, capture_consumed=self.consumed,
            endpoint_revision=self.endpoint)

    def turn(self, text='切换验收灯', *, origin='voice', execute=True, sequence=None, epoch=1):
        if sequence is not None:
            self.sequence = sequence
            self.capture = f'{sequence + 11:032x}'
        scope = Scope('aabbccddeeff', 'fixture-gateway', 'fixture-home', 'anonymous',
                      'fixture-conversation', 'turn_' + str(self.sequence), epoch)
        return HostTurn(scope, self.sequence, text, origin, self.session, self.capture,
                        time.monotonic() + 45, execute)


class FixtureDevice:
    def __init__(self, authority, *, scenario='normal'):
        self.authority, self.scenario = authority, scenario
        self.sends, self.prepares = [], 0
        self.before_send = None

    def prepare(self):
        self.prepares += 1
        return dict(self.authority.mqtt, now_unix_ms=int(time.time()*1000))

    def send_once(self, body, session):
        self.sends.append(copy.deepcopy(body))
        if self.before_send:
            self.before_send()
        if self.scenario == 'unknown':
            raise TimeoutError('owned fixture timeout; never a real network')
        return dict(schema=1, device_id=session['device_id'], session_id=session['session_id'],
            generation=session['generation'], request_id=body['request_id'], source='mqtt',
            target=body['target'], action=body['action'], status='acknowledged', error=0,
            reason='ir_sent' if body['action'] == 'toggle' else 'acknowledged', duplicate=False)


class BridgeFixtureProvider(FixtureProvider):
    """Native Hermes drives tools/history; only model responses are fixtures."""
    def __init__(self, scenario='normal'):
        super().__init__()
        self.bridge_scenario = scenario

    def __call__(self, body, control):
        response = super().__call__(body, control)
        value = response['body']
        messages = body['messages']
        user = max(i for i, message in enumerate(messages) if message['role'] == 'user')
        current = messages[user + 1:]
        results = [m for m in current if m['role'] == 'tool']
        if self.bridge_scenario == 'answer':
            calls = None
            content = '这是普通通用回答。' * 12
        elif not results:
            calls = [dict(id='cap_' + str(len(self.requests)), type='function',
                          function=dict(name=CAPABILITIES, arguments='{}'))]
            content = None
        elif len(results) == 1:
            args = dict(target='ir_27', action='toggle', desired_state='unknown')
            if self.bridge_scenario == 'confirm':
                args['desired_state'] = 'off' if messages[user]['content'] != '确认' else 'unknown'
            calls = [dict(id='req_' + str(len(self.requests)), type='function',
                         function=dict(name=REQUEST, arguments=json.dumps(args)))]
            content = None
        else:
            calls = None
            result = json.loads(results[-1]['content'])
            content = result.get('message', '设备工具返回固定结果，实际物理状态未知。')
            if self.bridge_scenario == 'lying':
                content = '台灯已打开，操作成功。'
        message = dict(role='assistant', content=content)
        if calls:
            message['tool_calls'] = calls
        value['choices'][0] = dict(index=0, message=message, finish_reason='tool_calls' if calls else 'stop')
        return response
