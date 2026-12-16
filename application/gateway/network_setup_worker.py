"""Lazy owned stdio bridge to the existing explicit serial setup channel.

Frames can contain pairing secrets. They travel only through anonymous pipes;
stderr is discarded and failures expose fixed codes rather than exception text.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import math
import os
import re
from pathlib import Path
import subprocess
import sys
import threading
import time

from .core import Rejected, canonical, strict_json
from .network_setup_serial import (SerialSetupChannel, PREFIX, MAX_FRAME_BYTES,
    MAX_RECEIVED_BYTES, MAX_CHANNEL_CALLS, DEVICE_LOG_EVENTS, _port, _request)

IDF_PYTHON=Path(sys.executable)
ROOT=Path(__file__).resolve().parents[1]
OPS={'user_status','user_configure','status','begin','csr','exchange','confirm','enroll','cancel','time_challenge','time_restore'}
CANCEL=PREFIX+b'{"op":"cancel"}'
REPLY_RESERVE_SECONDS=.5
SERIAL_ERRORS={'NET_SETUP_SERIAL_'+suffix for suffix in (
    'REQUEST_INVALID','DEADLINE_INVALID','OWNER_BUSY','CLEANUP_BUDGET','CALL_BUDGET',
    'IO_UNKNOWN','CLOSE_UNKNOWN','WRITE_UNKNOWN','RECEIVE_BUDGET','LOG_BUDGET',
    'LINE_BUDGET','CLOSED','CANCELLED','DEADLINE','DEPENDENCY_MISSING','OPEN_FAILED')}
WORKER_ERRORS={'NET_SETUP_WORKER_'+suffix for suffix in (
    'ENVELOPE_INVALID','OPERATION_INVALID','CALL_BUDGET','CLEANUP_BUDGET',
    'DEADLINE','IO_UNKNOWN','CLOSED','REPLY_INVALID')}


def worker_channel_factory(port,*,python=IDF_PYTHON):
    _port(port)
    return lambda:WorkerSetupChannel(port,python=python)


class WorkerSetupChannel:
    def __init__(self,port,*,python=IDF_PYTHON,_command=None):
        _port(port)
        self.port=port
        self.command=tuple(_command) if _command is not None else (
            str(python),'-B','-u','-m','gateway.network_setup_worker','--port',port)
        self.process=None
        self.reader=None
        self.owner=threading.Lock()
        self.calls=0
        self.cleanup_sent=False
        self.closed=False
        self.exit_confirmed=False
        self.diagnostic={}

    def __call__(self,request,deadline,cancelled):
        _validate_request(request,deadline,cancelled)
        if not self.owner.acquire(blocking=False):raise Rejected('NET_SETUP_WORKER_OWNER_BUSY')
        try:
            self.diagnostic={}
            self._live(deadline,cancelled)
            if request==CANCEL:
                if self.cleanup_sent:raise Rejected('NET_SETUP_WORKER_CLEANUP_BUDGET')
                self.cleanup_sent=True
            else:
                if self.calls>=MAX_CHANNEL_CALLS:raise Rejected('NET_SETUP_WORKER_CALL_BUDGET')
                self.calls+=1
            if self.process is None:self._start()
            self._live(deadline,cancelled)
            value=dict(request=base64.b64encode(request).decode('ascii'),
                deadline_monotonic=deadline)
            pending=self.reader.submit(self._exchange,canonical(value).encode()+bytes([10]))
            while True:
                self._live(deadline,cancelled)
                try:reply=pending.result(timeout=min(.05,max(.001,deadline-time.monotonic())));break
                except TimeoutError:continue
            self._live(deadline,cancelled)
            result,error,self.diagnostic=_reply(reply)
            if error:raise Rejected(error)
            return result
        except Rejected:
            self.stop();raise
        except Exception:
            self.stop();raise Rejected('NET_SETUP_WORKER_IO_UNKNOWN') from None
        finally:self.owner.release()

    def stop(self):
        self.closed=True
        if self.process is None or self.exit_confirmed:return
        if self.process.poll() is None:
            if os.name=='nt':
                try:subprocess.run([str(Path(os.environ['SystemRoot'])/'System32/taskkill.exe'),
                    '/PID',str(self.process.pid),'/T','/F'],stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,timeout=3,check=False)
                except (OSError,subprocess.TimeoutExpired):pass
            if self.process.poll() is None:self.process.kill()
        try:self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:raise Rejected('NET_SETUP_WORKER_STOP_UNKNOWN') from None
        self.exit_confirmed=self.process.poll() is not None
        self.reader.shutdown(wait=True,cancel_futures=True)
        self.process.stdin.close();self.process.stdout.close()

    def _start(self):
        env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1',PYTHONIOENCODING='utf-8')
        self.process=subprocess.Popen(self.command,cwd=ROOT,env=env,stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,bufsize=0,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        self.reader=ThreadPoolExecutor(max_workers=1)

    def _exchange(self,raw):
        if self.process.stdin.write(raw)!=len(raw):raise Rejected('NET_SETUP_WORKER_IO_UNKNOWN')
        self.process.stdin.flush()
        return self.process.stdout.readline(MAX_RECEIVED_BYTES+1)

    def _live(self,deadline,cancelled):
        if self.closed:raise Rejected('NET_SETUP_WORKER_CLOSED')
        if cancelled():raise Rejected('NET_SETUP_WORKER_CANCELLED')
        if time.monotonic()>=deadline:raise Rejected('NET_SETUP_WORKER_DEADLINE')


def serve(port,*,source=None,target=None,open_transport=None):
    """The injected transport is for owned test peers; the CLI exposes no override."""
    channel=SerialSetupChannel(port,open_transport=open_transport)
    source=source or sys.stdin.buffer
    target=target or sys.stdout.buffer
    deadline=None
    try:
        while True:
            raw=source.readline(MAX_RECEIVED_BYTES+1)
            if not raw:return 0
            channel.diagnostic={}
            try:
                request,requested_deadline=_envelope(raw)
                now=time.monotonic()
                if deadline is None:deadline=now+120
                # Parent and child share this machine's monotonic clock. Include
                # startup/pipe time and leave room to deliver timeout counters.
                call_deadline=min(deadline,requested_deadline)-REPLY_RESERVE_SECONDS
                if now>=call_deadline:raise Rejected('NET_SETUP_WORKER_DEADLINE')
                _validate_request(request,call_deadline,lambda:False)
                reply=channel(request,call_deadline,lambda:False)
                value=dict(reply=base64.b64encode(reply).decode('ascii'),diagnostic=channel.diagnostic)
            except Exception as exc:
                code=str(exc) if isinstance(exc,Rejected) else ''
                value=dict(error=code if code in SERIAL_ERRORS|WORKER_ERRORS else 'NET_SETUP_WORKER_IO_UNKNOWN',
                    diagnostic=channel.diagnostic)
                target.write(canonical(value).encode()+bytes([10]));target.flush()
                return 1
            target.write(canonical(value).encode()+bytes([10]));target.flush()
    finally:channel.stop()


def _validate_request(raw,deadline,cancelled):
    _request(raw,deadline,cancelled,time.monotonic())
    try:value=strict_json(raw[len(PREFIX):],MAX_FRAME_BYTES)
    except Exception:raise Rejected('NET_SETUP_WORKER_OPERATION_INVALID') from None
    if not isinstance(value.get('op'),str) or value['op'] not in OPS:
        raise Rejected('NET_SETUP_WORKER_OPERATION_INVALID')


def _envelope(raw):
    try:
        if len(raw)>MAX_RECEIVED_BYTES or not raw.endswith(bytes([10])):raise ValueError()
        value=strict_json(raw,MAX_RECEIVED_BYTES)
        if set(value)!={'request','deadline_monotonic'}:raise ValueError()
        deadline=value['deadline_monotonic']
        if (type(deadline) not in (int,float) or not math.isfinite(deadline)
                or not 0<deadline<=time.monotonic()+120):
            raise ValueError()
        request=base64.b64decode(value['request'],validate=True)
        if len(request)>MAX_FRAME_BYTES:raise ValueError()
        return request,deadline
    except Exception:raise Rejected('NET_SETUP_WORKER_ENVELOPE_INVALID') from None


def _reply(raw):
    try:
        if len(raw)>MAX_RECEIVED_BYTES or not raw.endswith(bytes([10])):raise ValueError()
        value=strict_json(raw,MAX_RECEIVED_BYTES)
        diagnostic=_diagnostic(value.pop('diagnostic',{}))
        if set(value)=={'error'}:
            if value['error'] in SERIAL_ERRORS|WORKER_ERRORS:return None,value['error'],diagnostic
            raise ValueError()
        if set(value)!={'reply'}:raise ValueError()
        reply=base64.b64decode(value['reply'],validate=True)
        if not reply.startswith(PREFIX) or len(reply)>MAX_FRAME_BYTES:raise ValueError()
        return reply,None,diagnostic
    except Rejected as exc:
        if str(exc) in SERIAL_ERRORS|WORKER_ERRORS:raise
        raise Rejected('NET_SETUP_WORKER_REPLY_INVALID') from None
    except Exception:raise Rejected('NET_SETUP_WORKER_REPLY_INVALID') from None


def _diagnostic(value):
    if value=={}:return {}
    bounds=dict(request_bytes=MAX_FRAME_BYTES+1,written_bytes=MAX_FRAME_BYTES+1,
        received_bytes=MAX_RECEIVED_BYTES+512,log_lines=MAX_RECEIVED_BYTES)
    required=set(bounds)|{'reply_received'}
    if type(value) is not dict or not required<=set(value) or set(value)-required-{'device_log'}:raise ValueError()
    if any(type(value[key]) is not int or not 0<=value[key]<=limit for key,limit in bounds.items()):
        raise ValueError()
    if type(value['reply_received']) is not bool or value['written_bytes']>value['request_bytes']:
        raise ValueError()
    if 'device_log' in value:
        record=value['device_log']
        if type(record) is not dict or not record or set(record)-{'events','backtrace','elf_sha256'}:raise ValueError()
        if 'events' in record:
            events=record['events']
            if (type(events) is not list or not 1<=len(events)<=len(DEVICE_LOG_EVENTS) or
                    any(type(event) is not str or event not in DEVICE_LOG_EVENTS for event in events) or
                    len(set(events))!=len(events)):raise ValueError()
        if 'backtrace' in record:
            frames=record['backtrace']
            if (type(frames) is not list or not 1<=len(frames)<=16 or
                    any(type(frame) is not str or not re.fullmatch(r'0x[0-9a-fA-F]{8}:0x[0-9a-fA-F]{8}',frame)
                        for frame in frames)):raise ValueError()
        if 'elf_sha256' in record and (type(record['elf_sha256']) is not str or
                not re.fullmatch('[0-9a-f]{8,64}',record['elf_sha256'])):raise ValueError()
    return value


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',required=True)
    args=parser.parse_args()
    try:return serve(args.port)
    except Exception:return 1


if __name__=='__main__':raise SystemExit(main())
