"""Dedicated SQLite configure/connect pairing state; no key storage or I/O."""
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
import re
import secrets
import sqlite3
import time
from .core import Rejected,canonical
from .network_pairing_contract import (Transcript,CommitReceipt,WINDOW_MS,
    FAILURES_PER_WINDOW,COOLDOWN_MS)


class PairingStore:
    @classmethod
    def open_readonly(cls,path,role):
        if role not in ('host','device'):raise Rejected('NET_PAIRING_ROLE_INVALID')
        store=cls.__new__(cls)
        store.role,store.clock_ms=role,lambda:int(time.time()*1000)
        store.db=sqlite3.connect(Path(path).as_uri()+'?mode=ro',uri=True,isolation_level=None)
        store.db.row_factory=sqlite3.Row
        try:
            if store._meta('role')!=role:raise Rejected('NET_PAIRING_ROLE_CHANGED')
        except BaseException:store.db.close();raise
        return store

    def __init__(self,path,role,clock_ms=lambda:int(time.time()*1000),*,preserve_expired_windows=False):
        if role not in ('host','device'):raise Rejected('NET_PAIRING_ROLE_INVALID')
        self.role,self.clock_ms=role,clock_ms
        self.db=sqlite3.connect(Path(path),isolation_level=None)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        try:
            with self._transaction():
                tables={r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if tables and tables!={'pairing_meta','pairing_transactions'}:
                    raise Rejected('NET_PAIRING_DATABASE_NOT_DEDICATED')
                self.db.execute('CREATE TABLE IF NOT EXISTS pairing_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
                self.db.execute('CREATE TABLE IF NOT EXISTS pairing_transactions (pairing_id TEXT PRIMARY KEY,issued INTEGER NOT NULL,expires INTEGER NOT NULL,state TEXT NOT NULL,digest TEXT,transcript TEXT,epoch INTEGER,failures INTEGER NOT NULL DEFAULT 0,local_confirmed INTEGER NOT NULL DEFAULT 0,peer_confirmed INTEGER NOT NULL DEFAULT 0)')
                existing=self._meta('role')
                if existing and existing!=role:raise Rejected('NET_PAIRING_ROLE_CHANGED')
                for key,value in (('role',role),('identity',secrets.token_hex(16)),('epoch','0'),('cooldown','0')):
                    self.db.execute('INSERT OR IGNORE INTO pairing_meta VALUES (?,?)',(key,value))
                # Explicit project recovery keeps expired, unprepared history verbatim.
                self.db.execute("UPDATE pairing_transactions SET state='interrupted' WHERE state IN ('window','pending','committed') "
                    "AND NOT (? AND state='window' AND expires<=? AND digest IS NULL AND transcript IS NULL "
                    "AND epoch IS NULL AND local_confirmed=0 AND peer_confirmed=0 AND failures=0)",
                    (preserve_expired_windows,self.clock_ms()))
        except BaseException:self.db.close();raise

    def identity(self):return self._meta('identity')

    def window(self,pairing_id,issued,expires,authorized_local=False):
        _hex(pairing_id,32)
        if authorized_local is not True:raise Rejected('NET_PAIRING_LOCAL_AUTHORIZATION_REQUIRED')
        now=self.clock_ms()
        if (type(issued) is not int or type(expires) is not int
                or not issued<=now<expires or not 0<expires-issued<=WINDOW_MS):
            raise Rejected('NET_PAIRING_WINDOW_INVALID')
        with self._transaction():
            old=self._row(pairing_id,required=False)
            if old:
                if (old['issued'],old['expires'])!=(issued,expires):raise Rejected('NET_PAIRING_WINDOW_CONFLICT')
            else:
                self._cooldown(now)
                active=self.db.execute("SELECT 1 FROM pairing_transactions WHERE state IN ('window','pending','committed') AND expires>?",(now,)).fetchone()
                if active:raise Rejected('NET_PAIRING_WINDOW_BUSY')
                self.db.execute("INSERT INTO pairing_transactions(pairing_id,issued,expires,state) VALUES (?,?,?,'window')",(pairing_id,issued,expires))
        return self.query(pairing_id)

    def prepare(self,transcript,authenticated=False):
        if not isinstance(transcript,Transcript):raise Rejected('NET_PAIRING_TYPED_TRANSCRIPT_REQUIRED')
        pairing_id=transcript.pairing_id
        try:
            with self._transaction():
                row=self._row(pairing_id);digest=transcript.digest()
                if authenticated is not True:raise Rejected('NET_PAIRING_AUTHENTICATION_REQUIRED')
                if row['digest']:
                    if row['digest']!=digest:raise Rejected('NET_PAIRING_TRANSCRIPT_CONFLICT')
                    if row['state']=='bound':return digest
                    if row['state'] in ('pending','committed'):
                        self._live(row);return digest
                self._live(row)
                if (row['issued'],row['expires'])!=(transcript.issued_unix_ms,transcript.expires_unix_ms):
                    raise Rejected('NET_PAIRING_WINDOW_MISMATCH')
                if not int(self._meta('epoch'))<transcript.binding_epoch<=0xffffffff:
                    raise Rejected('NET_PAIRING_EPOCH_STALE')
                if self.role=='host' and transcript.host_id!=self.identity():raise Rejected('NET_PAIRING_IDENTITY_MISMATCH')
                device=self._meta('device_id')
                if self.role=='device':
                    if device and device!=transcript.device_id:raise Rejected('NET_PAIRING_IDENTITY_MISMATCH')
                    self.db.execute('INSERT OR IGNORE INTO pairing_meta VALUES (?,?)',('device_id',transcript.device_id))
                self.db.execute("UPDATE pairing_transactions SET state='pending',digest=?,transcript=?,epoch=? WHERE pairing_id=?",
                    (digest,canonical(asdict(transcript)),transcript.binding_epoch,pairing_id))
                return digest
        except Rejected:
            self.failure(pairing_id)
            raise

    def confirm_local(self,pairing_id,digest,authorized_local=False):
        _hex(pairing_id,32);_hex(digest,64)
        if authorized_local is not True:raise Rejected('NET_PAIRING_LOCAL_CONFIRMATION_REQUIRED')
        with self._transaction():
            row=self._matching(pairing_id,digest)
            if row['state']=='bound':return CommitReceipt(self.role,pairing_id,digest,row['epoch'])
            self._live(row)
            if not row['transcript']:raise Rejected('NET_PAIRING_NOT_PREPARED')
            self.db.execute("UPDATE pairing_transactions SET local_confirmed=1,state='committed' WHERE pairing_id=?",(pairing_id,))
            if row['peer_confirmed']:self._bind(pairing_id,row['epoch'])
            return CommitReceipt(self.role,pairing_id,digest,row['epoch'])

    def confirm_peer(self,receipt,authenticated=False):
        _receipt(receipt)
        try:
            with self._transaction():
                if authenticated is not True:raise Rejected('NET_PAIRING_AUTHENTICATION_REQUIRED')
                if receipt.role==self.role:raise Rejected('NET_PAIRING_PEER_ROLE_INVALID')
                row=self._matching(receipt.pairing_id,receipt.transcript_sha256)
                if row['epoch']!=receipt.binding_epoch:raise Rejected('NET_PAIRING_EPOCH_MISMATCH')
                if row['state']=='bound':return self.public_status()
                self._live(row)
                if not row['transcript']:raise Rejected('NET_PAIRING_NOT_PREPARED')
                self.db.execute('UPDATE pairing_transactions SET peer_confirmed=1 WHERE pairing_id=?',(receipt.pairing_id,))
                if row['local_confirmed']:self._bind(receipt.pairing_id,row['epoch'])
            return self.public_status()
        except Rejected:
            self.failure(receipt.pairing_id)
            raise

    def cancel(self,pairing_id,authorized_local=False):
        _hex(pairing_id,32)
        if authorized_local is not True:raise Rejected('NET_PAIRING_LOCAL_AUTHORIZATION_REQUIRED')
        with self._transaction():
            row=self._row(pairing_id)
            if row['state'] in ('window','pending','committed'):
                self.db.execute("UPDATE pairing_transactions SET state='cancelled' WHERE pairing_id=?",(pairing_id,))
        return self.query(pairing_id)

    def failure(self,pairing_id):
        _hex(pairing_id,32)
        with self._transaction():
            row=self._row(pairing_id,required=False)
            if row is None or row['state'] not in ('window','pending','committed'):return
            count=min(FAILURES_PER_WINDOW,row['failures']+1)
            self.db.execute('UPDATE pairing_transactions SET failures=? WHERE pairing_id=?',(count,pairing_id))
            if count==FAILURES_PER_WINDOW:
                self._set('cooldown',str(max(int(self._meta('cooldown')),self.clock_ms()+COOLDOWN_MS)))
                self.db.execute("UPDATE pairing_transactions SET state='failed' WHERE pairing_id=?",(pairing_id,))

    def revoke(self,authorized_local=False):
        if authorized_local is not True:raise Rejected('NET_PAIRING_LOCAL_AUTHORIZATION_REQUIRED')
        with self._transaction():
            epoch=int(self._meta('epoch'))+1
            if epoch>0xffffffff:raise Rejected('NET_PAIRING_EPOCH_EXHAUSTED')
            self._set('epoch',str(epoch));self._set('active','')
            self.db.execute("UPDATE pairing_transactions SET state='revoked' WHERE state IN ('bound','window','pending','committed')")
        return epoch

    def current(self,transcript):
        if not isinstance(transcript,Transcript):return False
        row=self._row(transcript.pairing_id,required=False)
        return bool(row and row['state']=='bound' and row['digest']==transcript.digest()
            and row['epoch']==int(self._meta('epoch')) and self._meta('active')==transcript.pairing_id)

    def query(self,pairing_id):
        _hex(pairing_id,32);row=self._row(pairing_id)
        return dict(pairing_id=pairing_id,state=row['state'],digest=row['digest'],binding_epoch=row['epoch'],
            issued_unix_ms=row['issued'],expires_unix_ms=row['expires'],failures=row['failures'],
            local_confirmed=bool(row['local_confirmed']),peer_confirmed=bool(row['peer_confirmed']))

    def public_status(self):
        pairing_id=self._meta('active') or None
        row=self._row(pairing_id,required=False) if pairing_id else None
        return dict(role=self.role,host_id=self.identity(),binding_epoch=int(self._meta('epoch')),
            bound=bool(row and row['state']=='bound'),active_pairing_id=pairing_id,
            active_digest=row['digest'] if row else None,cooldown_until_ms=int(self._meta('cooldown')))

    def close(self):self.db.close()

    @contextmanager
    def _transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:yield
        except BaseException:self.db.rollback();raise
        else:self.db.commit()

    def _meta(self,key):
        row=self.db.execute('SELECT value FROM pairing_meta WHERE key=?',(key,)).fetchone()
        return row[0] if row else None

    def _set(self,key,value):self.db.execute('INSERT OR REPLACE INTO pairing_meta VALUES (?,?)',(key,value))

    def _row(self,pairing_id,required=True):
        row=self.db.execute('SELECT * FROM pairing_transactions WHERE pairing_id=?',(pairing_id,)).fetchone()
        if row is None and required:raise Rejected('NET_PAIRING_WINDOW_UNKNOWN')
        return row

    def _matching(self,pairing_id,digest):
        row=self._row(pairing_id)
        if row['digest']!=digest:raise Rejected('NET_PAIRING_TRANSCRIPT_CONFLICT')
        return row

    def _cooldown(self,now):
        if now<int(self._meta('cooldown')):raise Rejected('NET_PAIRING_COOLDOWN')

    def _live(self,row):
        self._cooldown(self.clock_ms())
        if row['state'] not in ('window','pending','committed'):raise Rejected('NET_PAIRING_TRANSACTION_CLOSED')
        if not row['issued']<=self.clock_ms()<row['expires']:raise Rejected('NET_PAIRING_WINDOW_EXPIRED')

    def _bind(self,pairing_id,epoch):
        if not int(self._meta('epoch'))<epoch<=0xffffffff:raise Rejected('NET_PAIRING_EPOCH_STALE')
        old=self._meta('active')
        if old:self.db.execute("UPDATE pairing_transactions SET state='superseded' WHERE pairing_id=?",(old,))
        self.db.execute("UPDATE pairing_transactions SET state='bound' WHERE pairing_id=?",(pairing_id,))
        self._set('active',pairing_id);self._set('epoch',str(epoch))


def _hex(value,length):
    if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{'+str(length)+'}',value):
        raise Rejected('NET_PAIRING_IDENTIFIER_INVALID')


def _receipt(value):
    if not isinstance(value,CommitReceipt) or value.role not in ('host','device'):
        raise Rejected('NET_PAIRING_RECEIPT_INVALID')
    _hex(value.pairing_id,32);_hex(value.transcript_sha256,64)
    if type(value.binding_epoch) is not int or not 1<=value.binding_epoch<=0xffffffff:
        raise Rejected('NET_PAIRING_RECEIPT_INVALID')
