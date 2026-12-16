"""First-time local setup controller; injected transport never opens serial."""
import hashlib
import re
import secrets
import threading
import time
from cryptography.hazmat.primitives import serialization
from .core import Rejected, canonical, strict_json
from .network_enrollment import parse_device_csr
from .network_pairing_contract import parse_transcript
from .network_security2 import Security2Client,IDF_PATH
from .network_security2_compat import compatible_security2

PREFIX=b'FFPAIR1 '
MAX_LOCAL_BYTES=12288
MAX_LOCAL_CALLS=16


class NetworkSetup:
    """channel(request_bytes, deadline, cancelled)->reply_bytes, plus stop().

    The UI supplies a locally selected channel. Discovery or a model tool does
    not authorize confirm_local, which is a distinct user confirmation step.
    """
    def __init__(self,channel,store,authority,*,clock=time.monotonic,
            clock_ms=lambda:int(time.time()*1000),max_local_calls=MAX_LOCAL_CALLS):
        self.channel,self.store,self.authority=channel,store,authority
        self.clock,self.clock_ms=clock,clock_ms
        self.cancelled=threading.Event()
        self.deadline=clock()+120
        self.client=None
        self.transcript=None
        self.csr=None
        self.status='idle'
        self.local_calls=0
        self.max_local_calls=max_local_calls
        self.started=False
        self.cleanup_sent=False
        self.last_operation=None
        self.last_error=None
        self.status_request_sha256=None

    def begin(self,*,expected_device_id,broker_id,broker_key,require_unbound=False):
        if self.status!='idle':raise Rejected('NET_SETUP_ALREADY_STARTED')
        if not _hex(expected_device_id,12) or not _hex(broker_id,32) or not _hex(broker_key,64):
            raise Rejected('NET_SETUP_EXPECTED_IDENTITY_INVALID')
        self.deadline=self.clock()+120
        self.status='preparing'
        try:
            status=self._request({'op':'status'})
            _status(status,expected_device_id)
            if require_unbound and (status['binding_state']!=0 or status['binding_epoch']!=0
                    or status['https_started']):
                raise Rejected('NET_SETUP_FIRST_PAIRING_REQUIRES_UNBOUND_DEVICE')
            host=self.authority.host_identity(host_id=self.store.identity(),create=True)
            now=self.clock_ms();pairing=secrets.token_hex(16)
            self.store.window(pairing,now,now+120000,authorized_local=True)
            self.pairing_id=pairing
            username='gateway-'+self.store.identity()
            password=secrets.token_urlsafe(24)
            _,generate=compatible_security2(IDF_PATH)
            salt,verifier=generate(username,password,len_s=16)
            authority=self.authority.certificate.public_bytes(serialization.Encoding.DER)
            self.started=True
            begun=self._request(dict(op='begin',host_id=self.store.identity(),host_key=host.spki_sha256,
                pairing_id=pairing,issued_ms=now,expires_ms=now+120000,session_id=secrets.randbelow(0xffffffff)+1,
                salt=salt.hex(),verifier=verifier.hex(),ca_sha256=hashlib.sha256(authority).hexdigest()))
            if (set(begun)!={'ok','production_accepted','device_spki','tls_name','device_nonce'} or
                    not _hex(begun['device_spki'],64) or not _hex(begun['device_nonce'],32) or
                    begun['tls_name']!=status['tls_name']):raise Rejected('NET_SETUP_BEGIN_REPLY_INVALID')
            csr=self._request({'op':'csr'})
            if (set(csr)!={'ok','production_accepted','csr','device_spki'} or
                    csr['device_spki']!=begun['device_spki'] or not _hex_bytes(csr['csr'],2048)):
                raise Rejected('NET_SETUP_CSR_REPLY_INVALID')
            self.csr=parse_device_csr(bytes.fromhex(csr['csr']),device_id=expected_device_id,
                tls_name=status['tls_name'],expected_spki=begun['device_spki'])
            self.client=Security2Client(self._exchange,username,password,deadline=self.deadline,
                cancel=self.cancelled.is_set,stop=self.channel.stop,clock=self.clock,max_exchanges=5)
            password=None
            self.client.handshake()
            epoch=max(status['binding_epoch'],self.store.public_status()['binding_epoch'])+1
            self.transcript=parse_transcript(canonical(dict(schema=1,pairing_id=pairing,device_id=expected_device_id,
                host_id=self.store.identity(),broker_id=broker_id,binding_epoch=epoch,
                device_key=begun['device_spki'],host_key=host.spki_sha256,broker_key=broker_key,
                device_nonce=begun['device_nonce'],host_nonce=secrets.token_hex(16),tls_name=status['tls_name'],
                issued_unix_ms=now,expires_unix_ms=now+120000,permission='configure_connect')).encode())
            digest=self.client.prepare(self.transcript)
            self.store.prepare(self.transcript,authenticated=True)
            self.status='awaiting_confirmation'
            return dict(status=self.status,device_id=expected_device_id,host_id=self.store.identity(),
                transcript_sha256=digest,expires_ms=now+120000,
                seconds_remaining=max(0,int(self.deadline-self.clock())),
                max_local_calls=MAX_LOCAL_CALLS,max_security2_exchanges=5,
                device_actions=0,production_accepted=False)
        except BaseException:
            self._failed()
            raise

    def confirm_local(self):
        if self.status!='awaiting_confirmation':raise Rejected('NET_SETUP_CONFIRMATION_NOT_PENDING')
        try:
            self._live()
            self._request({'op':'confirm'})
            t=self.transcript
            host_receipt=self.store.confirm_local(t.pairing_id,t.digest(),authorized_local=True)
            device_receipt=self.client.commit(host_receipt)
            self.store.confirm_peer(device_receipt,authenticated=True)
            bound=self.client.query(t.pairing_id)
            if bound['state']!='bound' or bound['digest']!=t.digest() or not self.store.current(t):
                raise Rejected('NET_SETUP_BINDING_NOT_CURRENT')
            issued=self.authority.issue(self.csr,authenticated_device_id=t.device_id,
                authenticated_spki=t.device_key,local_confirmation=True)
            enrollment=self._request(dict(op='enroll',certificate=issued.certificate_der.hex(),authority=issued.authority_der.hex()))
            status=self._request({'op':'status'});_status(status,t.device_id)
            if not status['https_started']:raise Rejected('NET_SETUP_LISTENER_NOT_STARTED')
            self.status='paired_candidate'
            result=dict(status=self.status,device_id=t.device_id,host_id=t.host_id,
                pairing_id=t.pairing_id,transcript_sha256=t.digest(),security2_exchanges=self.client.exchanges,
                local_calls=self.local_calls,device_status=status,device_actions=0,production_accepted=False)
            if type(enrollment.get('network_bootstrap_started')) is bool:
                result['network_bootstrap_started']=enrollment['network_bootstrap_started']
                if enrollment.get('network_bootstrap_error')=='NET_DISCOVERY_START_FAILED':
                    result['network_bootstrap_error']='NET_DISCOVERY_START_FAILED'
            return result
        except BaseException:
            self._failed()
            raise
        finally:
            if self.status=='paired_candidate':self.close()

    def device_status(self):
        return self._request({'op':'status'},allow_terminal=True)

    def resume(self):
        self._request({'op':'resume'},allow_terminal=True)
        return dict(status='candidate_listener_resumed',production_accepted=False)

    def revoke_local(self):
        self._request({'op':'revoke'},allow_terminal=True)
        epoch=self.store.revoke(authorized_local=True)
        self.status='revoked';self.close()
        return dict(status=self.status,binding_epoch=epoch,production_accepted=False)

    def cancel(self):
        self.cancelled.set()
        remote='not_started'
        if self.started and not self.cleanup_sent:
            self.cleanup_sent=True
            try:self._request({'op':'cancel'},allow_terminal=True,cleanup=True);remote='confirmed'
            except Rejected:remote='unknown'
        if hasattr(self,'pairing_id'):
            self.store.cancel(self.pairing_id,authorized_local=True)
        self.status='cancelled';self.close()
        return dict(status='cancelled',remote_stop=remote,production_accepted=False)

    def close(self):
        if self.client:self.client.close()
        else:self.channel.stop()

    def _exchange(self,phase,payload,deadline,cancelled):
        result=self._request(dict(op='exchange',endpoint='session' if phase=='handshake' else 'pairing',payload=payload.hex()))
        if set(result)!={'ok','production_accepted','payload'} or not _hex_bytes(result['payload'],4096):
            raise Rejected('NET_SETUP_EXCHANGE_REPLY_INVALID')
        return bytes.fromhex(result['payload'])

    def _request(self,value,*,allow_terminal=False,cleanup=False):
        if not allow_terminal:self._live()
        deadline=self.clock()+10 if allow_terminal else self.deadline
        raw=PREFIX+canonical(value).encode()
        self.last_operation=value['op']
        if value=={'op':'status'}:
            self.status_request_sha256=hashlib.sha256(raw).hexdigest()
        if len(raw)>MAX_LOCAL_BYTES:raise Rejected('NET_SETUP_LOCAL_SIZE')
        if not cleanup:
            if self.local_calls>=self.max_local_calls:raise Rejected('NET_SETUP_LOCAL_CALL_BUDGET')
            self.local_calls+=1
        try:reply=self.channel(raw,deadline,self.cancelled.is_set if not allow_terminal else lambda:False)
        except Rejected:raise
        except Exception:raise Rejected('NET_SETUP_LOCAL_UNKNOWN') from None
        if self.clock()>=deadline:raise Rejected('NET_SETUP_LOCAL_LATE')
        if not allow_terminal:self._live()
        if not isinstance(reply,bytes) or not reply.startswith(PREFIX) or len(reply)>MAX_LOCAL_BYTES:
            raise Rejected('NET_SETUP_LOCAL_REPLY_INVALID')
        result=strict_json(reply[len(PREFIX):].rstrip(),MAX_LOCAL_BYTES)
        if type(result) is not dict or type(result.get('ok')) is not bool or result.get('production_accepted') is not False:
            raise Rejected('NET_SETUP_LOCAL_REPLY_INVALID')
        if not result['ok']:
            error=result.get('error')
            if not isinstance(error,str) or not re.fullmatch('NET_[A-Z0-9_]{1,80}',error):
                raise Rejected('NET_SETUP_LOCAL_ERROR_INVALID')
            self.last_error=error
            raise Rejected(error)
        return result

    def failure_summary(self):
        return dict(operation=self.last_operation,local_calls=self.local_calls,
            begin_sent=self.started,transaction_created=hasattr(self,'pairing_id'),
            security2_exchanges=self.client.exchanges if self.client else 0,
            device_error=self.last_error,
            status_request_sha256=self.status_request_sha256,
            serial_transport=dict(getattr(self.channel,'diagnostic',{})),
            serial_worker_exit_confirmed=getattr(self.channel,'exit_confirmed',None))

    def _live(self):
        if self.cancelled.is_set():raise Rejected('NET_SETUP_CANCELLED')
        if self.clock()>=self.deadline:raise Rejected('NET_SETUP_DEADLINE')

    def _failed(self):
        self.status='unknown' if self.started else 'failed'
        self.close()


def _hex(value,length):
    return isinstance(value,str) and re.fullmatch('[0-9a-f]{'+str(length)+'}',value) is not None


def _hex_bytes(value,maximum):
    return isinstance(value,str) and 0<len(value)<=maximum*2 and len(value)%2==0 and re.fullmatch('[0-9a-f]+',value) is not None


def _status(value,device):
    if (value.get('device_id')!=device or not isinstance(value.get('tls_name'),str) or
            type(value.get('binding_state')) is not int or type(value.get('binding_epoch')) is not int or
            not 0<=value['binding_epoch']<=0xffffffff or type(value.get('https_started')) is not bool):
        raise Rejected('NET_SETUP_DEVICE_STATUS_INVALID')
