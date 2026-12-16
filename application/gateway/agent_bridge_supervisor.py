"""I2 tool registration for native Hermes; only host-bound runs may use it.

No live provider acceptance bypass: stock Supervisor provider gate still applies.
The I1 real acceptance instance/config is not reused or broadened by this class.
"""
from .agent_adapter import AgentError, bounded_id
from .agent_supervisor import Supervisor
from .agent_tools import CAPABILITIES, REQUEST, tool_definitions
from .agents.hermes import HermesAdapter

BRIDGE_CONTRACT = 'ferrofluid.bridge.v1'


class BridgeSupervisor(Supervisor):
    def __init__(self, runtime, provider, bridge, **kwargs):
        self.bridge, self.host_inputs = bridge, {}
        super().__init__(runtime, provider, tools=False, **kwargs)

    def authorize_turn(self, turn, authority, *, transport_factory=None):
        """Trusted parent only. RPC/model never has an authorize/bind endpoint."""
        with self.lock:
            key = (turn.scope.key(), turn.scope.turn)
            if key in self.host_inputs or len(self.host_inputs) >= 128:
                raise AgentError('bridge_host_turn_already_claimed', 'bridge')
            self.host_inputs[key] = (turn, authority, transport_factory)

    def _created(self, control, body):
        key = body['session_id'], body['ferrofluid']['turn_id']
        grant = self.host_inputs.pop(key, None)
        if grant is None:
            raise AgentError('bridge_trusted_turn_required', 'bridge')
        turn, authority, factory = grant
        if (turn.text != body['input'] or body['ferrofluid']['memory_scope'] != turn.scope.key(memory=True)
                or turn.deadline <= control.clock()):
            raise AgentError('bridge_host_turn_mismatch', 'bridge')
        control.deadline = min(control.deadline, turn.deadline)
        self.bridge.bind(control.id, turn, authority, transport_factory=factory)

    def _system(self):
        return ('你是家庭音响的通用助手。完整保留回答和历史。项目设备能力通过ferrofluid工具读取，'
                '只提议一个设备操作；用户确认由可信网关核验。工具status/reason/sent是权威事实，'
                'toggle物理状态unknown，未知结果不重试。工具未确认不能声称已执行。')

    def capabilities(self):
        value = super().capabilities()
        value['project_bridge'] = dict(contract=BRIDGE_CONTRACT, authority='trusted_host',
                                       max_effects_per_input=1, remote_bind=False)
        return value

    def _tool_schemas(self):
        return tool_definitions()

    def _allowed_tool(self, name):
        return name in (CAPABILITIES, REQUEST)

    def _dispatch(self, control, item):
        if item.get('kind') != 'tool':
            return super()._dispatch(control, item)
        with control.lock:
            control.check()
            name, args, call = item.get('name'), item.get('arguments'), bounded_id(item.get('call_id'))
            if not self._allowed_tool(name) or control.tools >= control.budget.tool_calls or call in control.calls:
                control.fail('bridge_tool_budget_duplicate_or_denied')
            control.tools += 1
            control.calls.add(call)
            # This event observes a proposal. Actual side-effect authority lives
            # entirely inside the host binding, never in the event consumer.
            control.emit('tool.started', call_id=call, read_only=name == CAPABILITIES,
                         project_bridge=BRIDGE_CONTRACT)
        # Never hold the run lock over device I/O: stop must invalidate the
        # trusted binding while a response is still in flight.
        result = self.bridge.call(self.bridge.token, control.id, call, name, args)
        with control.lock:
            control.bridge_results = getattr(control, 'bridge_results', []) + [dict(call_id=call, **result)]
            control.check()
            control.results.add(call)
            control.emit('tool.completed', call_id=call)
            return {'result': result}

    def _completion_extra(self, control):
        return dict(project_bridge=BRIDGE_CONTRACT,
                    device_results=getattr(control, 'bridge_results', []))

    def _validate_final(self, control, output):
        import re
        results = getattr(control, 'bridge_results', [])
        acknowledged = any(r.get('status') == 'acknowledged' for r in results)
        # Device facts remain structured and authoritative. Reject obvious
        # invented success/physical-state assertions, never silently rewrite
        # or shorten a model answer. This is a conservative extra guard, not
        # a general natural-language proof checker.
        if (re.search(r'(?:已(?:经)?(?:打开|关闭|开灯|关灯)|台灯(?:现在)?(?:亮着|灭着)|实际状态为(?:开|关))', output)
                or not acknowledged and re.search(r'已(?:经)?(?:发送|执行|切换|播放|暂停)|执行成功|操作成功', output)):
            control.fail('bridge_answer_fact_conflict')

    def _settled(self, control, *, completed):
        self.bridge.finish(control.id, completed=completed)

    def stop_run(self, run_id):
        self.bridge.invalidate(run_id)
        return super().stop_run(run_id)


class BridgeHermesAdapter(HermesAdapter):
    """Explicit I2 observations; consuming an event never authorizes an action."""
    def _capability_extra(self, raw):
        value = raw.get('project_bridge', {})
        if (not isinstance(value, dict)
                or value.get('contract') != BRIDGE_CONTRACT or value.get('authority') != 'trusted_host'
                or type(value.get('max_effects_per_input')) is not int or value['max_effects_per_input'] != 1
                or value.get('remote_bind') is not False):
            raise AgentError('bridge_supervision_contract_missing', 'preflight')
        return dict(project_bridge=BRIDGE_CONTRACT)

    def _failure_extra(self, raw):
        return self._completion_extra(raw)

    def _tool_observation_allowed(self, raw):
        return (type(raw.get('read_only')) is bool
                and raw.get('project_bridge') == BRIDGE_CONTRACT)

    def _completion_extra(self, raw):
        results = raw.get('device_results')
        if (raw.get('project_bridge') != BRIDGE_CONTRACT or not isinstance(results, list)
                or len(results) > 32):
            raise AgentError('bridge_result_contract_invalid', 'events', submitted='yes')
        count = 0
        for result in results:
            if (not isinstance(result, dict) or type(result.get('action_count')) is not int
                    or not 0 <= result['action_count'] <= 1
                    or type(result.get('sent')) is not bool or result.get('retryable') is not False
                    or result.get('physical_state') != 'unknown'):
                raise AgentError('bridge_result_contract_invalid', 'events', submitted='yes')
            count += result['action_count']
        if count > 1:
            raise AgentError('bridge_single_effect_violated', 'events', submitted='yes')
        return dict(device_results=results, project_bridge=BRIDGE_CONTRACT)
