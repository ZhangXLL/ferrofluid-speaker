"""Official Security2 client and bounded injectable pairing application port.

OwnedSecurity2Host uses the existing C protocol implementation over pipes. Its
application endpoint is a PC SQLite device substitute, not device acceptance.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import asdict, dataclass
import importlib
import importlib.util
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time

from .core import Rejected, canonical, strict_json
from .network_pairing_contract import CommitReceipt, parse_transcript

IDF_PATH = Path(__file__).resolve().parents[1]/'third_party/esp-idf-security2'
MAX_FRAME = 8192
MAX_PLAINTEXT = 4096
MAX_EXCHANGES = 6
MAX_SECONDS = 120


@dataclass(frozen=True)
class PrepareReceipt:
    transcript_sha256: str
    device_key: str
    host_key: str
    device_nonce: str
    host_nonce: str


class Security2Client:
    def __init__(self, exchange=None, username=None, password=None, *, deadline,
            cancel=lambda:False, stop=None, clock=time.monotonic,
            idf_path=IDF_PATH, max_exchanges=5):
        if type(max_exchanges) is not int or not 2<=max_exchanges<=MAX_EXCHANGES:
            raise Rejected('NET_SECURITY2_BUDGET_INVALID')
        if not callable(clock):raise Rejected('NET_SECURITY2_TRANSPORT_BLOCKED')
        now=clock()
        if (type(deadline) not in (int,float) or not math.isfinite(deadline)
                or not now<deadline<=now+MAX_SECONDS):
            raise Rejected('NET_SECURITY2_DEADLINE_INVALID')
        self.exchange,self.stop,self.clock=exchange,stop,clock
        self.deadline,self.cancel,self.max_exchanges=deadline,cancel,max_exchanges
        self.username,self.password,self.idf_path=username,password,idf_path
        self.exchanges=0
        self.handshake_exchanges=0
        self.security=None
        self.ready=False
        self.closed=False
        self.stop_called=False
        self.prepare_receipt=None

    def handshake(self):
        self._check()
        if self.security is not None:raise Rejected('NET_SECURITY2_HANDSHAKE_ALREADY_USED')
        try:
            from .network_security2_compat import compatible_security2
            security,_=compatible_security2(self.idf_path)
            self.security=security(sec_patch_ver=1,username=self.username,
                password=self.password,verbose=False)
            request=self.security.security2_session(None)
            for _ in range(2):
                response=self._exchange('handshake',request.encode('latin-1'))
                self.handshake_exchanges+=1
                request=self.security.security2_session(response.decode('latin-1'))
            if request is not None:raise Rejected('NET_SECURITY2_HANDSHAKE_INVALID')
            self._check()
            self.ready=True
        except Rejected:
            self._stop();raise
        except Exception:
            self._stop();raise Rejected('NET_SECURITY2_HANDSHAKE_FAILED') from None
        return self

    def prepare(self, transcript):
        value=self._request(b'P'+canonical(asdict(transcript)).encode())
        expected=asdict(PrepareReceipt(transcript.digest(),transcript.device_key,
            transcript.host_key,transcript.device_nonce,transcript.host_nonce))
        if value!=expected:
            self._stop();raise Rejected('NET_SECURITY2_PREPARE_RECEIPT_INVALID')
        self.prepare_receipt=PrepareReceipt(**value)
        return self.prepare_receipt.transcript_sha256

    def commit(self, host_receipt):
        value=self._request(b'C'+canonical(asdict(host_receipt)).encode())
        try:receipt=parse_receipt(value)
        except Rejected:
            self._stop();raise
        if (receipt.role!='device' or receipt.pairing_id!=host_receipt.pairing_id
                or receipt.transcript_sha256!=host_receipt.transcript_sha256
                or receipt.binding_epoch!=host_receipt.binding_epoch):
            self._stop();raise Rejected('NET_SECURITY2_COMMIT_RECEIPT_INVALID')
        return receipt

    def query(self, pairing_id):
        value=self._request(b'Q'+pairing_id.encode('ascii'))
        if (set(value)!={'pairing_id','state','digest','binding_epoch','issued_unix_ms',
                'expires_unix_ms','failures','local_confirmed','peer_confirmed'}
                or value['pairing_id']!=pairing_id
                or value['state'] not in ('window','pending','committed','bound',
                    'interrupted','cancelled','failed','revoked','superseded')
                or type(value['local_confirmed']) is not bool
                or type(value['peer_confirmed']) is not bool
                or type(value['failures']) is not int or not 0<=value['failures']<=5
                or any(type(value[k]) is not int for k in ('issued_unix_ms','expires_unix_ms'))
                or (value['digest'] is not None and not _hex(value['digest'],64))
                or (value['binding_epoch'] is not None and
                    (type(value['binding_epoch']) is not int or not 1<=value['binding_epoch']<=0xffffffff))):
            self._stop();raise Rejected('NET_SECURITY2_QUERY_INVALID')
        return value

    def close(self):
        self._stop()

    def _request(self, plaintext):
        self._check()
        if not self.ready:raise Rejected('NET_SECURITY2_HANDSHAKE_REQUIRED')
        if not 0<len(plaintext)<=MAX_PLAINTEXT:raise Rejected('NET_SECURITY2_PAYLOAD_LIMIT')
        try:
            reply=self._exchange('protected',self.security.encrypt_data(plaintext))
            value=strict_json(self.security.decrypt_data(reply),MAX_PLAINTEXT)
        except Rejected:
            self._stop();raise
        except Exception:
            self._stop();raise Rejected('NET_SECURITY2_PROTECTED_UNKNOWN') from None
        if set(value)=={'error'}:
            self._stop()
            error=value['error']
            if not isinstance(error,str) or not re.fullmatch(r'NET_[A-Z0-9_]{1,80}',error):
                raise Rejected('NET_SECURITY2_ERROR_INVALID')
            raise Rejected(error)
        return value

    def _exchange(self, phase, payload):
        self._check()
        if self.exchanges>=self.max_exchanges:
            self._stop();raise Rejected('NET_SECURITY2_EXCHANGE_LIMIT')
        if not 0<len(payload)<MAX_FRAME:raise Rejected('NET_SECURITY2_FRAME_LIMIT')
        self.exchanges+=1
        try:response=self.exchange(phase,payload,self.deadline,self.cancel)
        except Rejected:
            self._stop();raise
        except Exception:
            self._stop();raise Rejected('NET_SECURITY2_EXCHANGE_UNKNOWN') from None
        self._check()
        if not isinstance(response,bytes) or not 0<len(response)<MAX_FRAME:
            self._stop();raise Rejected('NET_SECURITY2_FRAME_INVALID')
        return response

    def _check(self):
        if not all(callable(port) for port in (self.exchange,self.stop,self.clock,self.cancel)):
            raise Rejected('NET_SECURITY2_TRANSPORT_BLOCKED')
        if self.closed:raise Rejected('NET_SECURITY2_CLOSED')
        if self.cancel():
            self._stop();raise Rejected('NET_SECURITY2_CANCELLED')
        if self.clock()>=self.deadline:
            self._stop();raise Rejected('NET_SECURITY2_LATE')

    def _stop(self):
        self.closed=True
        try:
            if not self.stop_called:
                self.stop_called=True
                if callable(self.stop):self.stop()
        except Exception:
            raise Rejected('NET_SECURITY2_STOP_UNCONFIRMED') from None
        finally:
            self.password=None
            self.username=None
            self.security=None
            self.ready=False


class PairingEndpoint:
    def __init__(self, device_store, local_confirmation, *, expected_device_key,
            expected_host_key):
        self.store=device_store
        self.local_confirmation=local_confirmation
        self.device_key=expected_device_key
        self.host_key=expected_host_key

    def dispatch(self, plaintext, *, authenticated=False):
        try:
            if authenticated is not True:
                raise Rejected('NET_SECURITY2_AUTHENTICATION_REQUIRED')
            if not isinstance(plaintext,bytes) or not 1<len(plaintext)<=MAX_PLAINTEXT:
                raise Rejected('NET_SECURITY2_PAYLOAD_LIMIT')
            op,payload=plaintext[:1],plaintext[1:]
            if op==b'P':
                transcript=parse_transcript(payload)
                if (not _hex(self.device_key,64) or not _hex(self.host_key,64)
                        or transcript.device_key!=self.device_key
                        or transcript.host_key!=self.host_key):
                    raise Rejected('NET_SECURITY2_IDENTITY_MISMATCH')
                digest=self.store.prepare(transcript,authenticated=True)
                result=asdict(PrepareReceipt(digest,self.device_key,self.host_key,
                    transcript.device_nonce,transcript.host_nonce))
            elif op==b'C':
                receipt=parse_receipt(strict_json(payload,MAX_PLAINTEXT))
                if receipt.role!='host':raise Rejected('NET_SECURITY2_PEER_ROLE_INVALID')
                if self.local_confirmation is not True:
                    raise Rejected('NET_PAIRING_LOCAL_CONFIRMATION_REQUIRED')
                self.store.confirm_peer(receipt,authenticated=True)
                result=asdict(self.store.confirm_local(receipt.pairing_id,
                    receipt.transcript_sha256,authorized_local=True))
            elif op==b'Q':
                try:pairing_id=payload.decode('ascii')
                except UnicodeError:raise Rejected('NET_SECURITY2_QUERY_INVALID') from None
                if not _hex(pairing_id,32):raise Rejected('NET_SECURITY2_QUERY_INVALID')
                result=self.store.query(pairing_id)
            else:raise Rejected('NET_SECURITY2_OPERATION_INVALID')
            return canonical(result).encode()
        except Rejected as exc:
            return canonical({'error':str(exc)}).encode()
        except (ValueError,TypeError,UnicodeError):
            return b'{"error":"NET_SECURITY2_REQUEST_INVALID"}'


class OwnedSecurity2Host:
    """Public-fixture C peer. No sockets; stop kills/waits only its own process."""
    def __init__(self, endpoint, username, password, *, exe=None,
            idf_path=IDF_PATH, deadline=None, clock=time.monotonic, max_frames=11,
            public_test_b=None):
        if type(max_frames) is not int or not 1<=max_frames<=11:
            raise Rejected('NET_SECURITY2_PIPE_BUDGET_INVALID')
        self.endpoint,self.clock,self.max_frames=endpoint,clock,max_frames
        self.deadline=deadline if deadline is not None else clock()+15
        self.frames=0
        self.exit_confirmed=False
        from .network_security2_compat import compatible_security2
        _,generate=compatible_security2(idf_path)
        salt,verifier=generate(username,password,len_s=16)
        if not 1<=len(salt)<=16 or not 1<=len(verifier)<=384:
            raise Rejected('NET_SECURITY2_FIXTURE_PARAMETER_LENGTH')
        if public_test_b is not None and not _hex(public_test_b,64):
            raise Rejected('NET_SECURITY2_PUBLIC_VECTOR_INVALID')
        exe=Path(exe or os.environ.get('FERRO_SECURITY2_CANDIDATE',''))
        if not exe.is_file():raise Rejected('NET_SECURITY2_CANDIDATE_REQUIRED')
        command=[str(exe)]+(['--public-test-b',public_test_b] if public_test_b is not None else [])
        self.process=subprocess.Popen(command,stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        self.reader=ThreadPoolExecutor(max_workers=1)
        try:
            self._frame(b'FFS2'+struct.pack('<HH',len(salt),len(verifier))+salt+verifier,
                self.deadline,lambda:False)
        except Exception:
            self.stop();raise

    def exchange(self, phase, payload, deadline, cancelled):
        deadline=min(deadline,self.deadline)
        if phase=='handshake':return self._frame(b'S'+payload,deadline,cancelled)
        if phase!='protected':raise Rejected('NET_SECURITY2_OPERATION_INVALID')
        plaintext=self._frame(b'D'+payload,deadline,cancelled)
        self._available(deadline,cancelled)
        response=self.endpoint.dispatch(plaintext,authenticated=True)
        self._available(deadline,cancelled)
        return self._frame(b'E'+response,deadline,cancelled)

    def _frame(self, payload, deadline, cancelled):
        self._available(deadline,cancelled)
        if self.frames>=self.max_frames:
            self.stop();raise Rejected('NET_SECURITY2_PIPE_FRAME_LIMIT')
        if not isinstance(payload,bytes) or not 0<len(payload)<=MAX_FRAME:
            self.stop();raise Rejected('NET_SECURITY2_FRAME_LIMIT')
        self.frames+=1
        def io():
            self.process.stdin.write(struct.pack('<I',len(payload))+payload)
            self.process.stdin.flush()
            header=self._exact(8)
            error,length=struct.unpack('<iI',header)
            if length>MAX_FRAME:raise Rejected('NET_SECURITY2_FRAME_LIMIT')
            response=self._exact(length)
            if error:raise Rejected('NET_SECURITY2_PEER_REJECTED')
            return response
        pending=self.reader.submit(io)
        try:
            while True:
                self._available(deadline,cancelled)
                try:return pending.result(timeout=min(.05,max(.001,deadline-self.clock())))
                except FutureTimeout:continue
        except BaseException:
            self.stop();raise

    def _available(self, deadline, cancelled):
        if cancelled():
            self.stop();raise Rejected('NET_SECURITY2_CANCELLED')
        if self.clock()>=deadline:
            self.stop();raise Rejected('NET_SECURITY2_LATE')
        if self.exit_confirmed:raise Rejected('NET_SECURITY2_CLOSED')

    def _exact(self, length):
        data=bytearray()
        while len(data)<length:
            chunk=self.process.stdout.read(length-len(data))
            if not chunk:raise Rejected('NET_SECURITY2_PIPE_CLOSED')
            data.extend(chunk)
        return bytes(data)

    def stop(self):
        if self.exit_confirmed:return
        if self.process.poll() is None:self.process.kill()
        self.process.wait(timeout=3)
        self.exit_confirmed=self.process.poll() is not None
        self.reader.shutdown(wait=True,cancel_futures=True)
        self.process.stdin.close()
        self.process.stdout.close()


def official_security2(idf_path=IDF_PATH):
    scripts=Path(idf_path)/'examples/protocols/esp_local_ctrl/scripts'
    name='_ferrofluid_official_security'
    if name not in sys.modules:
        package=importlib.util.module_from_spec(importlib.util.spec_from_loader(name,loader=None,is_package=True))
        package.__path__=[str(scripts/'security')]
        sys.modules[name]=package
        sys.path.insert(0,str(scripts))
    previous=os.environ.get('IDF_PATH')
    os.environ['IDF_PATH']=str(idf_path)
    try:module=importlib.import_module(name+'.security2')
    finally:
        if previous is None:os.environ.pop('IDF_PATH',None)
        else:os.environ['IDF_PATH']=previous
    return module.Security2,module.generate_salt_and_verifier


def parse_receipt(value):
    if (set(value)!={'role','pairing_id','transcript_sha256','binding_epoch'}
            or value['role'] not in ('host','device')
            or not _hex(value['pairing_id'],32) or not _hex(value['transcript_sha256'],64)
            or type(value['binding_epoch']) is not int or not 1<=value['binding_epoch']<=0xffffffff):
        raise Rejected('NET_SECURITY2_COMMIT_RECEIPT_INVALID')
    return CommitReceipt(**value)


def _hex(value,length):
    return isinstance(value,str) and re.fullmatch('[0-9a-f]{'+str(length)+'}',value) is not None
