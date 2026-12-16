"""I5 persistent wake ownership. No sockets, device/Agent construction or replay."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import sqlite3
import threading
from .agent_adapter import AgentError,bounded_id


def refuse(code):raise AgentError(code,'session_owner')


class SessionOwner:
    """One process owns a new dedicated DB; unfinished cloud wakes quarantine.

    A claim is consumed before lease exchange, including ambiguous failures.
    Local/cloud decisions are immutable. Restart changes epoch, never resumes.
    """
    def __init__(self,path,*,capacity=256):
        if type(capacity) is not int or not 1<=capacity<=4096:refuse('owner_capacity_invalid')
        self.path=Path(path).absolute();self.lock=threading.RLock();self.capacity=capacity
        sidecars=[Path(str(self.path)+suffix) for suffix in ('.lock','-journal','-wal','-shm')]
        for part in (self.path,*self.path.parents,*sidecars):
            if part.is_symlink() or getattr(part,'is_junction',lambda:False)():refuse('owner_path_invalid')
            if part.is_file() and part.stat().st_nlink>1:refuse('owner_path_invalid')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        lockpath=Path(str(self.path)+'.lock')
        if lockpath.is_symlink() or getattr(lockpath,'is_junction',lambda:False)():refuse('owner_path_invalid')
        self.owner=open(lockpath,'a+b');self.closed=False
        try:
            if self.owner.seek(0,2)==0:self.owner.write(b'1');self.owner.flush()
            self.owner.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self.owner.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:self.owner.close();refuse('owner_already_running')
        try:
            self.db=sqlite3.connect(self.path,check_same_thread=False,timeout=1,isolation_level=None)
            self.db.execute('PRAGMA synchronous=FULL')
            with self.transaction():
                existing={r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if existing and existing!={'owner_meta','wake_claims','capture_claims'}:refuse('owner_database_not_dedicated')
                self.db.execute('CREATE TABLE IF NOT EXISTS owner_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
                self.db.execute('CREATE TABLE IF NOT EXISTS wake_claims (wake TEXT PRIMARY KEY,device TEXT NOT NULL,boot TEXT NOT NULL,sequence INTEGER NOT NULL,owner TEXT NOT NULL,state TEXT NOT NULL,epoch INTEGER NOT NULL,request TEXT NOT NULL, UNIQUE(device,boot,sequence))')
                self.db.execute('CREATE TABLE IF NOT EXISTS capture_claims (device TEXT,boot TEXT,capture TEXT,wake TEXT,PRIMARY KEY(device,boot,capture))')
                contract=self.db.execute("SELECT value FROM owner_meta WHERE key='contract'").fetchone()
                if contract and contract[0]!='ferrofluid.session.owner.v1':refuse('owner_schema_invalid')
                self.db.execute("INSERT OR IGNORE INTO owner_meta VALUES ('contract','ferrofluid.session.owner.v1')")
                row=self.db.execute("SELECT value FROM owner_meta WHERE key='epoch'").fetchone()
                self.epoch=int(row[0])+1 if row else 1
                if not 1<=self.epoch<=0x7fffffff:refuse('owner_epoch_exhausted')
                self.db.execute("INSERT OR REPLACE INTO owner_meta VALUES ('epoch',?)",(str(self.epoch),))
                self.db.execute("UPDATE wake_claims SET state='unknown' WHERE state NOT IN ('closed','local','unknown')")
        except Exception:
            if hasattr(self,'db'):self.db.close()
            self.owner.close();raise

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:yield
        except BaseException:self.db.rollback();raise
        else:self.db.commit()

    def close(self):
        with self.lock:
            if not self.closed:self.db.close();self.owner.close();self.closed=True

    def claim(self,wake,owner):
        if owner not in ('local','cloud'):refuse('owner_choice_invalid')
        # Trusted Wake type validation occurs before this durable allocation.
        for value in (wake.wake_id,wake.device_id,wake.boot_id):bounded_id(value)
        if type(wake.sequence) is not int or not 1<=wake.sequence<=0x7fffffff:refuse('wake_sequence_invalid')
        request='lease_'+secrets.token_hex(12)
        with self.lock,self.transaction():
            count=self.db.execute('SELECT COUNT(*) FROM wake_claims').fetchone()[0]
            if count>=self.capacity:refuse('owner_ledger_full')
            if self.db.execute('SELECT 1 FROM wake_claims WHERE wake=? OR (device=? AND boot=? AND sequence>=?)',
                    (wake.wake_id,wake.device_id,wake.boot_id,wake.sequence)).fetchone():refuse('wake_replayed_or_stale')
            if self.db.execute("SELECT 1 FROM wake_claims WHERE device=? AND state NOT IN ('closed','local')",(wake.device_id,)).fetchone():refuse('owner_busy_or_unknown')
            self.db.execute('INSERT INTO wake_claims VALUES (?,?,?,?,?,?,?,?)',
                (wake.wake_id,wake.device_id,wake.boot_id,wake.sequence,owner,'opening' if owner=='cloud' else 'local_pending',self.epoch,request))
        return request

    def settle_local(self,wake_id,confirmed):
        with self.lock,self.transaction():
            row=self.db.execute('SELECT owner,state,epoch FROM wake_claims WHERE wake=?',(wake_id,)).fetchone()
            if row!=('local','local_pending',self.epoch):refuse('owner_local_transition_invalid')
            self.db.execute('UPDATE wake_claims SET state=? WHERE wake=?',('local' if confirmed else 'unknown',wake_id))

    def transition(self,wake_id,state):
        transitions={'opening':{'capturing','closing','unknown'},'capturing':{'thinking','closing','unknown'},
            'thinking':{'playing','closing','unknown'},'playing':{'listening','closing','unknown'},
            'listening':{'capturing','closing','unknown'},'closing':{'closed','unknown'}}
        with self.lock,self.transaction():
            row=self.db.execute('SELECT owner,state,epoch FROM wake_claims WHERE wake=?',(wake_id,)).fetchone()
            if not row or row[0]!='cloud' or row[2]!=self.epoch or state not in transitions.get(row[1],set()):refuse('owner_transition_invalid')
            self.db.execute('UPDATE wake_claims SET state=? WHERE wake=?',(state,wake_id))

    def claim_capture(self,wake,capture):
        with self.lock,self.transaction():
            state=self.state(wake.wake_id)
            if not state or state!=dict(owner='cloud',state='capturing',epoch=self.epoch):refuse('owner_capture_state_invalid')
            if self.db.execute('SELECT COUNT(*) FROM capture_claims').fetchone()[0]>=self.capacity*5:refuse('owner_capture_capacity')
            try:self.db.execute('INSERT INTO capture_claims VALUES (?,?,?,?)',(wake.device_id,wake.boot_id,capture.capture_id,wake.wake_id))
            except sqlite3.IntegrityError:refuse('owner_capture_replayed')

    def state(self,wake_id):
        with self.lock:
            row=self.db.execute('SELECT owner,state,epoch FROM wake_claims WHERE wake=?',(wake_id,)).fetchone()
        return None if row is None else dict(owner=row[0],state=row[1],epoch=row[2])

    def reconcile(self,wake_id,*,verifier):
        """Explicit trusted idle/revocation evidence; never runs on restart.

        A new process cannot release an unknown cloud owner just by waiting.
        The injected verifier must reauthenticate the device and certify idle.
        """
        with self.lock:
            old=self.state(wake_id)
            if not old or old['state']!='unknown':refuse('owner_reconcile_not_unknown')
        if verifier(wake_id,old['epoch']) is not True:refuse('owner_reconcile_unverified')
        with self.lock,self.transaction():
            current=self.state(wake_id)
            if current!=old:refuse('owner_reconcile_changed')
            self.db.execute("UPDATE wake_claims SET state='closed' WHERE wake=?",(wake_id,))

    def unresolved(self,device_id):
        with self.lock:
            rows=self.db.execute("SELECT wake,boot,owner,state,epoch,sequence FROM wake_claims WHERE device=? AND state NOT IN ('closed','local')",
                (device_id,)).fetchall()
        return [dict(wake_id=w,boot_id=b,owner=o,state=s,epoch=e,sequence=q) for w,b,o,s,e,q in rows]

    def public(self):
        with self.lock:
            rows=self.db.execute('SELECT owner,state,COUNT(*) FROM wake_claims GROUP BY owner,state').fetchall()
        return dict(contract='ferrofluid.session.owner.v1',epoch=self.epoch,
            counts=[dict(owner=o,state=s,count=n) for o,s,n in rows])
