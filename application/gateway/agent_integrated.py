"""I5 composition of existing I2 bridge + I4 native tools, no new executor."""
import threading
from .agent_adapter import AgentError,Event
from .agent_bridge_supervisor import BridgeSupervisor,BridgeHermesAdapter,BRIDGE_CONTRACT
from .agent_native import NativeToolsSupervisor,NativeHermesAdapter,NativeGrant,TOOLS,definitions
from .agent_tools import tool_definitions,CAPABILITIES,REQUEST


class IntegratedSupervisor(NativeToolsSupervisor):
    def __init__(self,runtime,provider,weather,bridge,**kwargs):
        self.bridge,self.host_inputs=bridge,{}
        super().__init__(runtime,provider,weather,**kwargs)

    def authorize_session_turn(self,host,grant,authority,*,transport_factory=None):
        if not isinstance(grant,NativeGrant) or host.scope!=grant.scope or host.text!=grant.text:
            raise AgentError('integrated_host_grant_mismatch','admission')
        # Trusted method only, never a remote bind endpoint. Both consumers
        # use the exact same Scope/text/turn, and original ledger arbitrates.
        with self.lock:
            super().authorize_turn(grant)
            try:BridgeSupervisor.authorize_turn(self,host,authority,transport_factory=transport_factory)
            except Exception:
                self.grants.pop((grant.scope.key(),grant.scope.turn),None);raise

    def _created(self,control,body):
        super()._created(control,body)
        BridgeSupervisor._created(self,control,body)

    def capabilities(self):
        result=super().capabilities()
        result['project_bridge']=dict(contract=BRIDGE_CONTRACT,authority='trusted_host',max_effects_per_input=1,remote_bind=False)
        return result

    def _system(self):return super()._system().replace('本I4候选没有设备/宿主执行/发消息工具，不声称动作已执行。',
        '设备仅通过受控项目桥提议；Policy/Ledger核验，同输入最多一次设备副作用。toggle状态unknown，unknown不重发；无宿主执行/发消息权限。')
    def _tool_schemas(self):return definitions()+tool_definitions()
    def _allowed_tool(self,name):return name in (*TOOLS,CAPABILITIES,REQUEST)

    def _dispatch(self,control,item):
        if item.get('kind')=='tool' and item.get('name') in (CAPABILITIES,REQUEST):
            self.runtime.profiles.check_snapshot_expiry(control)
            return BridgeSupervisor._dispatch(self,control,item)
        return super()._dispatch(control,item)

    def _completion_extra(self,control):
        return dict(super()._completion_extra(control),**BridgeSupervisor._completion_extra(self,control))
    def _validate_final(self,control,output):
        super()._validate_final(control,output);BridgeSupervisor._validate_final(self,control,output)
    def _settled(self,control,*,completed):self.bridge.finish(control.id,completed=completed)
    def stop_run(self,run_id):
        self.bridge.invalidate(run_id);return super().stop_run(run_id)


class IntegratedHermesAdapter(NativeHermesAdapter):
    def _capability_extra(self,raw):
        return dict(super()._capability_extra(raw),**BridgeHermesAdapter._capability_extra(self,raw))
    def _tool_observation_allowed(self,raw):
        return super()._tool_observation_allowed(raw) or BridgeHermesAdapter._tool_observation_allowed(self,raw)
    def _completion_extra(self,raw):
        return dict(super()._completion_extra(raw),**BridgeHermesAdapter._completion_extra(self,raw))


class SupervisedSessionAgent:
    """One adapter/supervisor owner; true native loop behind owned HTTP fixture.

    authority_factory is trusted host code. Device credentials never enter
    model input. This I5 implementation intentionally has no live admission.
    """
    mode='owned_fixture'
    def __init__(self,supervisor,adapter,authority_factory):
        if getattr(supervisor.provider,'mode',None)!='owned_fixture':raise AgentError('integrated_real_admission_closed','admission')
        self.supervisor,self.adapter,self.authority_factory=supervisor,adapter,authority_factory
        self.lock=threading.RLock();self.current=None;self.stopped=False;self.runs=[]
    def ready(self):
        if self.stopped:return False
        try:self.adapter.capabilities();return True
        except AgentError:return False
    def run(self,host,budget,stop):
        # Host and supervisor use monotonic clock; native supervisor separately
        # clamps its deadline to HostTurn through the unchanged I2 hook.
        with self.lock:
            if self.stopped or stop.is_set():raise AgentError('auto_cancelled','service')
            authority,factory=self.authority_factory(host)
            grant=NativeGrant(host.scope,host.text)
            self.supervisor.authorize_session_turn(host,grant,authority,transport_factory=factory)
            rid=self.adapter.start_turn(host.scope,host.text,budget)
            self.current=rid;self.runs.append(rid)
        try:
            final=None
            for event in self.adapter.events(rid):
                if stop.is_set():self.adapter.cancel(rid)
                final=event
            if stop.is_set():raise AgentError('auto_cancelled','service')
            control=self.supervisor.get(rid)
            if not control.done.wait(3) or not getattr(control,'worker_exit_confirmed',False):
                raise AgentError('auto_agent_stop_unknown','service')
            if not isinstance(final,Event) or final.kind!='completed':
                reason=control.events[-1].get('reason') if control.events else None
                raise AgentError('auto_agent_'+reason if reason in ('approval_required','model_budget_exceeded') else 'auto_agent_failed_no_retry','service')
            return Event(final.kind,final.run_id,dict(final.data,model_requests=control.models,tool_calls=control.tools))
        finally:
            with self.lock:self.current=None
    def cancel(self):
        with self.lock:
            self.stopped=True;rid=self.current
        if rid:
            self.adapter.cancel(rid)
            control=self.supervisor.get(rid)
            if (not control.done.wait(3) or control.state=='quarantined'
                    or not getattr(control,'worker_exit_confirmed',False)
                    or getattr(control,'provider_exit_confirmed',True) is not True):
                raise AgentError('auto_agent_stop_unknown','service')
