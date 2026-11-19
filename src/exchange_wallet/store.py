"""Durable wallet state. Keys are encrypted; signed intents precede network I/O."""
from contextlib import contextmanager
from pathlib import Path
import fcntl
import json
import os
import sqlite3
import time

from .private_files import private_lock
from privacy.wallet_crypto import encrypt_wallet_payload, decrypt_wallet_payload


class WalletStore:
    def __init__(self, path, password, identity, policy, *, create=False):
        self.path = Path(path).expanduser().absolute()
        if self.path.is_symlink():
            raise ValueError("Wallet database must not be a symlink")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.parent.stat().st_mode & 0o077:
            raise ValueError("Wallet directory must be private (mode 0700)")
        self.lock = private_lock(str(self.path) + '.lock')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise ValueError("Wallet is already open by another process") from None
        self.db = None
        try:
            if create:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            elif not self.path.is_file():
                raise FileNotFoundError("Wallet does not exist; creation must be explicit")
            if self.path.stat().st_mode & 0o077:
                raise ValueError("Wallet database must be private (mode 0600)")
            self.db = sqlite3.connect(self.path, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            public = {'schema': 'btck-exchange-wallet-v1', 'identity': identity,
                      'policy': policy, 'derivation': 'btck-shared-view-hmac-sha256-v1'}
            if not create:
                sealed = json.loads(self.db.execute("SELECT value FROM meta WHERE key='seed'").fetchone()[0])
                private, actual = decrypt_wallet_payload(sealed, password)
                if actual != public:
                    raise ValueError("Wallet network, format or policy does not match configuration")
                self.seed = bytes.fromhex(private['seed_hex'])
                if len(self.seed) != 32:
                    raise ValueError("Invalid wallet seed")
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA foreign_keys=ON')
            if create:
                self._schema()
                self.seed = os.urandom(32)
                envelope = encrypt_wallet_payload({'seed_hex': self.seed.hex()}, public, password)
                with self.transaction():
                    self.set_meta('seed', envelope)
                    self.set_meta('cursor', {'height': 0, 'hash': ''})
            for suffix in ['', '-wal', '-shm']:
                p = Path(str(self.path) + suffix)
                if p.exists():
                    os.chmod(p, 0o600)
        except BaseException:
            self.close()
            raise

    def _schema(self):
        self.db.executescript('''
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE addresses(idx INTEGER PRIMARY KEY, address TEXT UNIQUE NOT NULL,
          label TEXT NOT NULL, internal INTEGER NOT NULL, created REAL NOT NULL);
        CREATE TABLE blocks(hash TEXT PRIMARY KEY, height INTEGER NOT NULL,
          canonical INTEGER NOT NULL, removed_fork INTEGER);
        CREATE UNIQUE INDEX canonical_height ON blocks(height) WHERE canonical=1;
        CREATE TABLE outputs(txid TEXT, vout INTEGER, owner INTEGER NOT NULL,
          amount INTEGER NOT NULL, r TEXT NOT NULL, p TEXT NOT NULL,
          created_height INTEGER NOT NULL, created_hash TEXT NOT NULL,
          coinbase INTEGER NOT NULL, timelock INTEGER NOT NULL, kind TEXT NOT NULL,
          active INTEGER NOT NULL, spent_height INTEGER, spent_hash TEXT,
          PRIMARY KEY(txid,vout));
        CREATE TABLE events(block_hash TEXT, txid TEXT, vout INTEGER, owner INTEGER,
          amount INTEGER, observed REAL NOT NULL, PRIMARY KEY(block_hash,txid,vout));
        CREATE TABLE withdrawals(request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
          txid TEXT UNIQUE NOT NULL, raw TEXT NOT NULL, destination TEXT NOT NULL,
          amount INTEGER NOT NULL, fee INTEGER NOT NULL, comment TEXT NOT NULL,
          state TEXT NOT NULL, created REAL NOT NULL, height INTEGER, block_hash TEXT);
        CREATE TABLE reservations(txid TEXT, vout INTEGER, request_id TEXT NOT NULL,
          PRIMARY KEY(txid,vout));
        CREATE TABLE removed(event_key TEXT PRIMARY KEY, height INTEGER NOT NULL, detail TEXT NOT NULL);
        CREATE TABLE audit(id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL,
          payload TEXT NOT NULL);
        ''')

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def meta(self, key):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def set_meta(self, key, value):
        self.db.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                        (key, json.dumps(value, separators=(',', ':'))))

    def audit(self, kind, payload):
        self.db.execute('INSERT INTO audit(at,kind,payload) VALUES(?,?,?)',
                        (time.time(), kind, json.dumps(payload, separators=(',', ':'))))

    def backup(self, filename):
        if not isinstance(filename, str) or not filename or Path(filename).name != filename or filename in {'.', '..'}:
            raise ValueError("Backup filename must be a single basename")
        folder = self.path.parent / 'backups'
        if folder.is_symlink():
            raise ValueError("Backup directory must not be a symlink")
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.stat().st_mode & 0o077:
            raise ValueError("Backup directory must be private")
        destination = folder / filename
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        target = sqlite3.connect(destination)
        try:
            self.db.backup(target)
            target.execute("INSERT INTO meta VALUES('backup_marker',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (json.dumps({'created_at': time.time(), 'cursor': self.meta('cursor'),
                                        'requires_external_accounting_reconciliation': True}),))
            # A previous recovery approval must NEVER make a new backup active.
            # Preserve its history, but each restored snapshot needs fresh proof.
            for key in ('recovery_activation', 'recovery_import'):
                previous = self.meta(key)
                if previous is not None:
                    target.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                   ('backup_prior_'+key, json.dumps(previous)))
                target.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                               (key, 'null'))
            target.commit()
            if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError("Backup integrity check failed; evidence retained")
        finally:
            target.close()
        with destination.open('rb') as f:
            os.fsync(f.fileno())
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return str(destination)

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if not self.lock.closed:
            self.lock.close()
