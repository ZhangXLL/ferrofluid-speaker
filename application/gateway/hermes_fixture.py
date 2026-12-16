"""Provider fixture, not an Agent. Native Hermes chooses/executes its own loop."""
import copy
import threading

LONG_ANSWER = ('这是一段由原生Hermes收到假provider响应后完整返回的离线长回答。'
               '上层助手维护角色历史，项目监督服务控制请求与工具预算，设备执行仍未启用。') * 8 + '末句核验：完整保留到这里。'


class FixtureProvider:
    mode = 'owned_fixture'

    def __init__(self, scenario='normal'):
        self.scenario, self.requests, self.lock = scenario, [], threading.Lock()
        self.entered = threading.Event()

    def __call__(self, body, control):
        with self.lock:
            self.requests.append(copy.deepcopy(body))
            index = len(self.requests)
        self.entered.set()
        if self.scenario == 'late':
            # Cooperatively bounded fixture; a real provider must enforce a
            # transport deadline and close its owned in-flight request too.
            control.stop.wait(min(2, max(0, control.deadline - control.clock())))
        content, calls = LONG_ANSWER, None
        if self.scenario in ('tools', 'write', 'tool_repeat'):
            if body['messages'][-1]['role'] != 'tool' or self.scenario == 'tool_repeat':
                name = 'fixture_read' if self.scenario != 'write' else 'terminal'
                calls = [{'id': 'call_fixture_' + str(index), 'type': 'function',
                          'function': {'name': name, 'arguments': '{"key":"project"}'}}]
                content = None
        if self.scenario == 'continuity' and sum(m['role'] == 'user' for m in body['messages']) > 1:
            content = '前轮原文末句是：末句核验：完整保留到这里。前轮提到监督服务控制请求与工具预算。'
        message = {'role': 'assistant', 'content': content}
        if calls:
            message['tool_calls'] = calls
        result = {'id': 'chatcmpl_owned_' + str(index), 'object': 'chat.completion',
                  'created': 0, 'model': 'fixture-model',
                  'choices': [{'index': 0, 'message': message,
                               'finish_reason': 'tool_calls' if calls else 'stop'}],
                  'usage': {'prompt_tokens': 40, 'completion_tokens': 100, 'total_tokens': 140}}
        if self.scenario == 'missing_usage':
            result.pop('usage')
        if self.scenario == 'excess_tokens':
            result['usage']['completion_tokens'] = body['max_completion_tokens'] + 1
        if self.scenario == 'length':
            result['choices'][0]['finish_reason'] = 'length'
        if self.scenario == 'provider_error':
            return {'status': 503, 'body': {'error': {'message': 'owned fixture error'}}}
        return {'status': 200, 'body': result}
