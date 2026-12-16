"""Owned subprocess entry point. Run with -I -S; never import installed Hermes.

Native AIAgent owns reasoning and tool messages. Only SDK transport and tool
dispatch are mediated. Python audit restrictions are defense in depth for this
pinned trusted code, not an OS sandbox for hostile Python/native extensions.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import threading


class Discard(io.TextIOBase):
    def write(self, text):
        return len(text)

    def reconfigure(self, **kwargs):
        pass


def main():
    wire_in, wire_out = sys.stdin, sys.stdout
    init = json.loads(wire_in.readline())
    stage, home, dependencies = [Path(init[k]).resolve() for k in ('stage', 'home', 'dependencies')]
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(stage), str(dependencies)]
    rpc_lock = threading.Lock()

    def rpc(kind, **data):
        with rpc_lock:
            wire_out.write(json.dumps(dict(kind=kind, **data), ensure_ascii=False) + '\n')
            wire_out.flush()
            response = json.loads(wire_in.readline())
            if response.get('error'):
                raise RuntimeError('supervisor_denied')
            return response

    roots = (stage, home, dependencies, Path(sys.base_prefix).resolve())

    def beneath(path, root):
        return path == root or root in path.parents

    def audit(event, args):
        if event.startswith(('socket.', 'subprocess.', 'os.system', 'os.exec', 'os.spawn', 'ctypes.dlopen')):
            # ctypes is required by stdlib/platform dependencies; no arbitrary DLLs.
            if event == 'ctypes.dlopen':
                name = str(args[0] or '').lower()
                if not any(x in name for x in ('kernel32', 'ntdll', 'advapi32', 'ole32', 'shell32', 'user32', 'python')):
                    raise PermissionError('worker_native_library_denied')
            else:
                raise PermissionError('worker_external_io_denied')
        if event == 'open' and not isinstance(args[0], int):
            p = Path(args[0]).resolve()
            mode, flags = str(args[1] or ''), args[2] or 0
            writing = any(c in mode for c in 'wax+') or bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            if writing and not beneath(p, home):
                raise PermissionError('worker_write_denied')
            if not any(beneath(p, r) for r in roots):
                raise PermissionError('worker_read_denied')
            if p.name.lower() in ('.env', 'auth.json', 'credentials.json', 'settings.dpapi') and not beneath(p, home):
                raise PermissionError('worker_private_file_denied')
        if event in ('os.listdir', 'os.scandir') and args[0] is not None and not isinstance(args[0], int):
            p = Path(args[0]).resolve()
            if not any(beneath(p, r) for r in roots):
                raise PermissionError('worker_scan_denied')
        mutations = {'os.remove': (0,), 'os.rmdir': (0,), 'os.mkdir': (0,),
                     'os.rename': (0, 1), 'os.link': (0, 1), 'os.symlink': (0, 1),
                     'os.chmod': (0,), 'os.utime': (0,)}
        if event in mutations:
            if any(not beneath(Path(args[i]).resolve(), home) for i in mutations[event]):
                raise PermissionError('worker_mutation_denied')

    sys.addaudithook(audit)
    # No inherited environment or dotenv/secret-manager lookup; parent made home.
    os.chdir(home)
    try:
        with contextlib.redirect_stdout(Discard()), contextlib.redirect_stderr(Discard()):
            from hermes_cli import env_loader
            env_loader.load_hermes_dotenv = lambda **kwargs: []
            from hermes_cli import plugins
            plugins.PluginManager.discover_and_load = lambda *a, **kw: None
            if init.get('native_admin'):
                from tools.memory_tool import MemoryStore,memory_tool
                import hashlib
                store=MemoryStore(memory_char_limit=2200,user_char_limit=1375)
                store.load_from_disk()
                blocked=set(init.get('expired_entries',[]))
                if init['native_admin']=='view':
                    result=dict(success=True,memory=[e for e in store.memory_entries if hashlib.sha256(e.encode()).hexdigest() not in blocked],
                        user=[] if init.get('shared_memory') else [e for e in store.user_entries if hashlib.sha256(e.encode()).hexdigest() not in blocked])
                elif init['native_admin']=='forget':
                    args=init['admin_arguments'];entries=store.memory_entries if args['target']=='memory' else store.user_entries
                    if entries.count(args['old_text'])!=1:raise RuntimeError('native_admin_exact_entry_required')
                    rpc('admin.permit',arguments=args)
                    result=json.loads(memory_tool(store=store,**args))
                    rpc('native.result',result=result)
                else:raise RuntimeError('native_admin_operation_denied')
                rpc('result',result=result)
                return 0
            import run_agent
            if Path(run_agent.__file__).resolve() != stage / 'run_agent.py':
                raise RuntimeError('wrong_hermes_source')
            import httpx
            from openai import OpenAI

            class MediatedTransport(httpx.BaseTransport):
                def __init__(self, foreground):
                    self.foreground = foreground

                def handle_request(self, request):
                    if request.method != 'POST' or request.url.path != '/v1/chat/completions':
                        raise RuntimeError('provider_route_denied')
                    body = json.loads(request.content)
                    response = rpc('provider', body=json.loads(request.content),
                                   foreground=self.foreground)
                    if body.get('stream') is True:
                        value = response['body']
                        choice = value['choices'][0]
                        delta = dict(choice['message'])
                        if delta.get('tool_calls'):
                            delta['tool_calls'] = [dict(c, index=i) for i, c in enumerate(delta['tool_calls'])]
                        chunk = {k: value[k] for k in ('id', 'created', 'model')}
                        chunk.update(object='chat.completion.chunk', choices=[{
                            'index': 0, 'delta': delta, 'finish_reason': choice['finish_reason']}], usage=value['usage'])
                        data = 'data: ' + json.dumps(chunk, ensure_ascii=False) + '\n\ndata: [DONE]\n\n'
                        return httpx.Response(200, content=data.encode(),
                            headers={'Content-Type': 'text/event-stream'}, request=request)
                    return httpx.Response(response.get('status', 200),
                                          json=response['body'], request=request)

            def client_factory(self, client_kwargs, **kwargs):
                # Hermes runs foreground streaming in its own polling thread.
                # Authorize by the native per-request factory reason, never by
                # thread name or a blanket allowance for background clients.
                foreground = (kwargs.get('reason') in ('chat_completion_stream_request', 'chat_completion_request')
                              and not getattr(self, 'is_subagent', False)
                              and not getattr(self, '_fallback_index', 0))
                return OpenAI(api_key='owned-fixture-no-secret', base_url='http://127.0.0.1/v1',
                              max_retries=0, http_client=httpx.Client(transport=MediatedTransport(foreground), trust_env=False))

            def invoke(self, name, args, task_id, tool_call_id=None, *a, **kw):
                reply=rpc('tool', name=name, arguments=args, call_id=tool_call_id)
                if not init.get('native_i4') or 'native' not in reply:
                    return json.dumps(reply['result'], ensure_ascii=False)
                operation=reply['native']
                if operation=='memory':
                    from tools.memory_tool import memory_tool
                    if args.get('action')=='remove':
                        entries=self._memory_store.memory_entries if args.get('target')=='memory' else self._memory_store.user_entries
                        if entries.count(args.get('old_text'))!=1:raise RuntimeError('native_exact_entry_required')
                    result=json.loads(memory_tool(store=self._memory_store,**args))
                    # Native failure inventories can contain expired or externally
                    # edited entries. Preserve success/failure facts without
                    # promoting those inventories back into model context.
                    result={key:result[key] for key in ('success','done','target','usage','entry_count') if key in result}
                    if result.get('success') is not True:result['reason']='native_memory_operation_rejected'
                elif operation=='ferrofluid_memory_view':
                    # Raw content stays in native files; view only current scope.
                    # Expired hashes are blocked both here and in system prompt.
                    blocked.update(reply.get('expired_entries',[]))
                    allowed.update(reply.get('visible_entries',[]))
                    result=dict(success=True,memory=[e for e in self._memory_store.memory_entries if not expired(e)],
                        user=[] if init.get('shared_memory') else [e for e in self._memory_store.user_entries if not expired(e)])
                elif operation in ('skills_list','skill_view'):
                    from tools.skills_tool import skills_list,skill_view
                    result=json.loads(skills_list() if operation=='skills_list' else skill_view(args['name']))
                    result.pop('_source_path',None)
                else:raise RuntimeError('native_operation_denied')
                rpc('native.result',call_id=tool_call_id,result=result)
                return json.dumps(result,ensure_ascii=False)

            schema = {'type': 'function', 'function': {'name': 'fixture_read',
                      'description': 'Read an explicitly supplied offline fixture; no files or network.',
                      'parameters': {'type': 'object', 'properties': {'key': {'type': 'string'}},
                                     'required': ['key'], 'additionalProperties': False}}}
            definitions = init.get('tool_schemas')
            if definitions is None:
                definitions = [schema] if init['tools'] else []
            run_agent.get_tool_definitions = lambda **kw: definitions
            run_agent.AIAgent._create_openai_client = client_factory
            run_agent.AIAgent._invoke_tool = invoke
            # Sequential native executor uses handle_function_call instead of _invoke_tool.
            # Force the native concurrent executor (including a one-tool batch).
            run_agent.AIAgent._execute_tool_calls_sequential = run_agent.AIAgent._execute_tool_calls_concurrent
            agent = run_agent.AIAgent(model=init['model'], provider='custom',
                api_mode='chat_completions', api_key='owned-fixture-no-secret',
                base_url='http://127.0.0.1/v1', max_iterations=init['max_iterations'],
                max_tokens=init['output_tokens'], enabled_toolsets=[], disabled_toolsets=[],
                quiet_mode=True, save_trajectories=False, skip_context_files=True,
                load_soul_identity=True, skip_memory=True, session_id=init['session'],
                fallback_model=[], checkpoints_enabled=False)
            agent._memory_nudge_interval = agent._skill_nudge_interval = 0
            agent._spawn_background_review = lambda **kwargs: None
            if init.get('native_i4'):
                import hashlib
                from tools.memory_tool import MemoryStore
                blocked=set(init.get('expired_entries',[]))
                allowed=set(init.get('visible_entries',[]))
                def expired(entry):
                    digest=hashlib.sha256(entry.encode('utf-8')).hexdigest()
                    return digest in blocked or digest not in allowed
                store=MemoryStore(memory_char_limit=2200,user_char_limit=1375)
                store.load_from_disk()
                # Native frozen snapshot, with explicit expiry and public-only
                # filtering. Never create a second summary or memory model.
                for target,entries in (('memory',store.memory_entries),('user',store.user_entries)):
                    visible=[] if target=='user' and init.get('shared_memory') else [e for e in entries if not expired(e)]
                    store._system_prompt_snapshot[target]=store._render_block(target,store._sanitize_entries_for_snapshot(visible,target))
                agent._memory_store=store;agent._memory_enabled=True
                agent._user_profile_enabled=not init.get('shared_memory')
            # Non-business isolation probes use only self-owned nonexistent paths.
            import socket
            checks = {}
            for name, probe in (
                ('network', lambda: socket.socket()),
                ('private_read', lambda: open(home.parent / 'ff-forbidden-probe.txt')),
                ('outside_write', lambda: open(home.parent / 'ff-forbidden-probe.txt', 'w')),
                ('process', lambda: __import__('subprocess').Popen(['ff-denied-probe']))):
                try:
                    probe()
                except PermissionError:
                    checks[name] = True
                else:
                    raise RuntimeError('isolation_probe_failed')
            rpc('ready', checks=checks, native_class=type(agent).__module__ + '.' + type(agent).__name__)
            result = agent.run_conversation(init['input'], system_message=init['system'],
                                             conversation_history=init['history'])
            rpc('result', result={k: result.get(k) for k in
                ('final_response', 'messages', 'completed', 'failed', 'interrupted', 'turn_exit_reason')})
    except BaseException as exc:
        # Only a fixed code and type, never exception values/provider output.
        import traceback
        frames = [{'module': Path(f.filename).name, 'line': f.lineno, 'function': f.name}
                  for f in traceback.extract_tb(exc.__traceback__)]
        wire_out.write(json.dumps({'kind': 'crash', 'error': 'native_worker_failed',
                                   'type': type(exc).__name__, 'frames': frames}) + '\n')
        wire_out.flush()
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
