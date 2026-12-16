"""An owned voice job outlives the device lease, using the installed Hermes."""
import json
import os
from pathlib import Path
import sys
import threading
import time
import secrets

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from gateway.personal_hermes import PersonalHermes,write_json


def main():
    path=Path(sys.argv[1]);request=json.loads(path.read_text(encoding='utf-8'))
    state_path=path.parent/'status.json';stop=threading.Event();finished=threading.Event()
    state=dict(phase='running',pid=os.getpid(),task_id=path.parent.name,stage='starting',started_unix_ms=int(time.time()*1000))
    lock=threading.RLock()
    def publish(**fields):
        with lock:
            state.update(fields,updated_unix_ms=int(time.time()*1000));write_json(state_path,state)
    publish()
    def monitor():
        while not finished.wait(1):
            if (path.parent/'cancel.request').exists():stop.set()
            publish()
    threading.Thread(target=monitor,daemon=True).start()
    def notify():
        descriptor=os.environ.get('FERROFLUID_RUNTIME_CONFIG')
        entry=(Path(descriptor).parent/'日常语音管理.lnk' if descriptor
            else Path(__file__).resolve().parents[1]/'日常语音管理.lnk')
        if os.name=='nt' and entry.is_file():os.startfile(str(entry))
    def progress(item):
        fields={key:item[key] for key in ('reason','attempt','max_attempts','model_requests') if key in item}
        publish(stage=item.get('stage','model_wait'),session_id=item.get('session_id',backend.session),**fields)
    try:
        backend=PersonalHermes(request['settings'],request['root'],notify=notify)
        def device_tool(name,arguments,call_id):
            identity=secrets.token_hex(16)
            write_json(path.parent/'device-request.json',dict(id=identity,name=name,arguments=arguments))
            end=time.monotonic()+75
            try:
                while time.monotonic()<end and not stop.is_set():
                    response=path.parent/'device-response.json'
                    if response.exists():
                        value=json.loads(response.read_text(encoding='utf-8'))
                        if value.get('id')==identity:return value['answer']
                    if (path.parent/'device-revoked').exists():break
                    stop.wait(.1)
                return dict(status='rejected',reason='device_turn_closed_or_expired',retryable=False)
            finally:(path.parent/'device-request.json').unlink(missing_ok=True)
        result=backend.run(request['text'],stop,lambda:True,float('inf'),
            device_tool=device_tool if request.get('device_tools') else None,
            progress=progress)
        write_json(path.parent/'result.json',result)
        publish(phase='completed',stage='complete',session_id=result['session_id'])
        return 0
    except Exception as error:
        publish(phase='cancelled' if stop.is_set() else 'failed',
            error=getattr(error,'code','personal_hermes_job_failed'),error_type=type(error).__name__)
        return 2
    finally:finished.set()


if __name__=='__main__':raise SystemExit(main())
