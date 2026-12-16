"""Explicit, single-owner FFPAIR1 local channel. Import never opens a port."""
import math
import re
import threading
import time

from .core import Rejected

PREFIX=b'FFPAIR1 '
MAX_FRAME_BYTES=12288
MAX_RECEIVED_BYTES=32768
MAX_CHANNEL_CALLS=16
POLL_SECONDS=.05
WRITE_CHUNK_BYTES=64
WRITE_INTERVAL_SECONDS=.04
DEVICE_LOG_EVENTS=('boot_banner','application_start','panic','stack_canary','stack_overflow','task_watchdog',
    'abort','allocation_failed','reboot')


def serial_channel_factory(port):
    """UI calls the returned factory only after selecting the local setup port."""
    _port(port)
    return lambda:SerialSetupChannel(port)


class SerialSetupChannel:
    def __init__(self,port,*,open_transport=None,clock=time.monotonic,sleep=time.sleep):
        _port(port)
        self.port=port
        self.open_transport=open_transport or _open_serial
        self.clock=clock
        self.sleep=sleep
        self.stream=None
        self.closed=False
        self.owner=threading.Lock()
        self.calls=0
        self.cleanup_sent=False
        self.diagnostic={}

    def __call__(self,request,deadline,cancelled):
        _request(request,deadline,cancelled,self.clock())
        if not self.owner.acquire(blocking=False):raise Rejected('NET_SETUP_SERIAL_OWNER_BUSY')
        try:
            self.diagnostic={}
            self._live(deadline,cancelled)
            cleanup=request==b'FFPAIR1 {"op":"cancel"}'
            if cleanup:
                if self.cleanup_sent:raise Rejected('NET_SETUP_SERIAL_CLEANUP_BUDGET')
                self.cleanup_sent=True
            else:
                if self.calls>=MAX_CHANNEL_CALLS:raise Rejected('NET_SETUP_SERIAL_CALL_BUDGET')
                self.calls+=1
            if self.stream is None:self.stream=self.open_transport(self.port)
            self._live(deadline,cancelled)
            self.diagnostic=dict(request_bytes=len(request)+1,written_bytes=0,
                received_bytes=0,log_lines=0,reply_received=False)
            self._write(request+bytes([10]),deadline,cancelled)
            return self._reply(deadline,cancelled)
        except Rejected:
            self.stop();raise
        except Exception:
            self.stop();raise Rejected('NET_SETUP_SERIAL_IO_UNKNOWN') from None
        finally:self.owner.release()

    def stop(self):
        self.closed=True
        stream,self.stream=self.stream,None
        if stream is not None:
            try:stream.close()
            except Exception:raise Rejected('NET_SETUP_SERIAL_CLOSE_UNKNOWN') from None

    def _write(self,raw,deadline,cancelled):
        for offset in range(0,len(raw),WRITE_CHUNK_BYTES):
            self._live(deadline,cancelled)
            chunk=raw[offset:offset+WRITE_CHUNK_BYTES]
            timeout=min(POLL_SECONDS,max(.001,deadline-self.clock()))
            # pyserial's setter reconfigures the Windows DCB even if unchanged.
            if self.stream.write_timeout!=timeout:self.stream.write_timeout=timeout
            # A short write leaves an unknown request prefix; never resend it.
            if self.stream.write(chunk)!=len(chunk):raise Rejected('NET_SETUP_SERIAL_WRITE_UNKNOWN')
            self.diagnostic['written_bytes']+=len(chunk)
            self._live(deadline,cancelled)
            # The installed console polls a 128-byte UART FIFO every 20 ms.
            # Consecutive writes without pacing still form one oversized burst.
            if offset+len(chunk)<len(raw):
                until=self.clock()+WRITE_INTERVAL_SECONDS
                while True:
                    self._live(deadline,cancelled)
                    remaining=until-self.clock()
                    if remaining<=0:break
                    self.sleep(min(.01,remaining))

    def _reply(self,deadline,cancelled):
        line=bytearray()
        while True:
            self._live(deadline,cancelled)
            chunk=self.stream.read(512)
            self._live(deadline,cancelled)
            if not chunk:
                self.sleep(min(.01,max(.001,deadline-self.clock())))
                continue
            self.diagnostic['received_bytes']+=len(chunk)
            if self.diagnostic['received_bytes']>MAX_RECEIVED_BYTES:raise Rejected('NET_SETUP_SERIAL_RECEIVE_BUDGET')
            for byte in chunk:
                if byte==10:
                    value=bytes(line).rstrip(bytes([13]));line.clear()
                    if value.startswith(PREFIX):
                        self.diagnostic['reply_received']=True
                        return value
                    self.diagnostic['log_lines']+=1
                    _device_log(value,self.diagnostic)
                else:
                    line.append(byte)
                    if len(line)>MAX_FRAME_BYTES:raise Rejected('NET_SETUP_SERIAL_LINE_BUDGET')

    def _live(self,deadline,cancelled):
        if self.closed:raise Rejected('NET_SETUP_SERIAL_CLOSED')
        if cancelled():raise Rejected('NET_SETUP_SERIAL_CANCELLED')
        if self.clock()>=deadline:raise Rejected('NET_SETUP_SERIAL_DEADLINE')


def _device_log(line,diagnostic):
    text=line.decode('ascii',errors='ignore')
    events=[]
    for event,marker in (('boot_banner','ESP-ROM:esp32s3'),('application_start','app_init: App version:'),
            ('panic','Guru Meditation Error:'),('stack_canary','Stack canary watchpoint triggered'),
            ('stack_overflow','***ERROR*** A stack overflow in task '),
            ('task_watchdog','Task watchdog got triggered'),('abort','abort() was called at PC'),
            ('allocation_failed','Memory allocation failed'),
            ('allocation_failed','Mem alloc fail. size 0x'),('reboot','Rebooting...')):
        if marker in text:events.append(event)
    addresses=[]
    if text.startswith('Backtrace:'):
        addresses=re.findall(r'0x[0-9a-fA-F]{8}:0x[0-9a-fA-F]{8}',text)[:16]
    elf=re.search(r'ELF file SHA256: ([0-9a-fA-F]{8,64})(?:[ .]|$)',text)
    if not events and not addresses and not elf:return
    # Only fixed event names, numeric frames and image digests leave the worker.
    record=diagnostic.setdefault('device_log',{})
    for event in events:
        current=record.setdefault('events',[])
        if event not in current:current.append(event)
    if addresses:record['backtrace']=addresses
    if elf:record['elf_sha256']=elf[1].lower()


def _open_serial(port):
    try:import serial
    except ImportError:raise Rejected('NET_SETUP_SERIAL_DEPENDENCY_MISSING') from None
    stream=serial.Serial(port=None,baudrate=115200,timeout=0,write_timeout=POLL_SECONDS,
        xonxoff=False,rtscts=False,dsrdtr=False,exclusive=True)
    stream.dtr=False;stream.rts=False;stream.port=port
    try:stream.open()
    except Exception:
        stream.close();raise Rejected('NET_SETUP_SERIAL_OPEN_FAILED') from None
    return stream


def _port(port):
    if not isinstance(port,str) or not re.fullmatch(r'COM[1-9][0-9]{0,3}',port):
        raise Rejected('NET_SETUP_SERIAL_EXPLICIT_COM_REQUIRED')


def _request(raw,deadline,cancelled,now):
    if (not isinstance(raw,bytes) or not raw.startswith(PREFIX) or len(raw)>MAX_FRAME_BYTES or
            len(raw)<=len(PREFIX) or bytes([10]) in raw or bytes([13]) in raw):
        raise Rejected('NET_SETUP_SERIAL_REQUEST_INVALID')
    if (type(deadline) not in (int,float) or not math.isfinite(deadline) or not now<deadline<=now+120 or
            not callable(cancelled)):
        raise Rejected('NET_SETUP_SERIAL_DEADLINE_INVALID')
