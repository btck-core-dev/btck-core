"""Single trusted, non-rolled-back laboratory anchor; not a quorum or HSM."""
import fcntl
import os
from pathlib import Path
import sqlite3
from .private_files import private_lock


class AuthorityAnchor:
    def __init__(self, path, authority_id, state, *, create=False):
        self.db = self.lock = None
        self.path = Path(path).absolute()
        try:
            if self.path.is_symlink() or self.path.parent.is_symlink() or self.path.parent.stat().st_mode & 0o077:
                raise ValueError('Anchor requires a private directory and regular database')
            self.lock = private_lock(str(self.path)+'.lock')
            fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if create:
                fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
                os.close(fd)
            if not self.path.is_file() or self.path.stat().st_mode & 0o077:
                raise ValueError('Existing private anchor required')
            self.db=sqlite3.connect(self.path,isolation_level=None)
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            if create:
                self.db.execute('CREATE TABLE anchor(id INTEGER PRIMARY KEY CHECK(id=1), authority_id TEXT NOT NULL, committed TEXT NOT NULL, pending TEXT)')
                self.db.execute('INSERT INTO anchor VALUES(1,?,?,NULL)',(authority_id,state))
                fd=os.open(self.path.parent,os.O_RDONLY)
                try:os.fsync(fd)
                finally:os.close(fd)
            row=self.db.execute('SELECT authority_id FROM anchor WHERE id=1').fetchone()
            if row is None or row[0]!=authority_id:
                raise ValueError('Anchor belongs to another authority')
            for suffix in ('','-wal','-shm'):
                p=Path(str(self.path)+suffix)
                if p.exists():os.chmod(p,0o600)
            self.reconcile(state)
        except BaseException:
            self.close()
            raise

    def reconcile(self, actual):
        committed,pending=self.db.execute('SELECT committed,pending FROM anchor WHERE id=1').fetchone()
        if actual==committed:
            # No authority commit occurred. No success was acknowledged.
            self.db.execute('UPDATE anchor SET pending=NULL WHERE id=1')
        elif pending is not None and actual==pending:
            self.finish(actual)
        else:
            raise ValueError('Authority differs from trusted anchor; rollback or loss suspected')

    def prepare(self, state):
        self.db.execute('UPDATE anchor SET pending=? WHERE id=1',(state,))

    def finish(self, state):
        row=self.db.execute('SELECT pending FROM anchor WHERE id=1').fetchone()
        if row[0]!=state:
            raise ValueError('Anchor transition does not match authority commit')
        self.db.execute('UPDATE anchor SET committed=?,pending=NULL WHERE id=1',(state,))

    def close(self):
        if self.db is not None:self.db.close();self.db=None
        if self.lock is not None:self.lock.close();self.lock=None
