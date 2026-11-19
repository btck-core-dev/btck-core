"""Local encrypted signed-payment intents; independent of the rebuildable cache.

One wallet operation lock covers scan/sign/submit/cache writes across processes.
Only an explicit same request ID can replay stored bytes. Unknown intents retain
input reservations until the canonical full delta identifies the exact payment.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading

from privacy.private_files import is_private_path, restrict_private_path
from privacy.wallet_crypto import encrypt_wallet_payload, decrypt_wallet_payload
from privacy.wallet_engine import transaction_from_dict


class PaymentHeld(RuntimeError):
    pass


_local = threading.local()


def _private_open(path, flags, *, create=False):
    fd = os.open(path, flags | getattr(os,'O_NOFOLLOW',0) | getattr(os,'O_NONBLOCK',0)
                 | (os.O_CREAT if create else 0), 0o600)
    if os.name == 'nt' and create:
        restrict_private_path(Path(path),descriptor=fd)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_mode & 0o077 if os.name != 'nt' else not is_private_path(Path(path)))
            or hasattr(os,'geteuid') and info.st_uid != os.geteuid()):
        os.close(fd)
        raise PaymentHeld('Wallet payment file must be private, owned and single-link')
    return fd


@contextmanager
def operation_lock(wallet):
    source = getattr(wallet,'_source_path',None)
    if source is None:
        yield  # In-memory read-only/test wallets have no shared cache.
        return
    path = str(Path(source).resolve())+'.operation.lock'
    locks = getattr(_local,'locks',None)
    if locks is None:
        locks = _local.locks = {}
    if path in locks:
        yield
        return
    fd = _private_open(path,os.O_RDWR,create=True)
    locked = False
    try:
        if os.name == 'nt':
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd,b'\0');os.fsync(fd)
            os.lseek(fd,0,os.SEEK_SET)
            msvcrt.locking(fd,msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
        locks[path] = fd
        yield
    except (BlockingIOError,PermissionError) as error:
        raise PaymentHeld('Wallet is busy in another process; keep the same payment request ID') from error
    finally:
        if locked:
            locks.pop(path,None)
            if os.name == 'nt':
                import msvcrt
                os.lseek(fd,0,os.SEEK_SET);msvcrt.locking(fd,msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(fd,fcntl.LOCK_UN)
        os.close(fd)


class PaymentJournal:
    def __init__(self,wallet,*,create=False):
        source = getattr(wallet,'_source_path',None)
        self.password = getattr(wallet,'_unlock_password',None)
        if source is None or not isinstance(self.password,str) or not self.password:
            raise PaymentHeld('Online signing requires a saved encrypted wallet and durable payment journal')
        self.wallet = wallet
        self.path = Path(str(Path(source).resolve())+'.payments.sqlite3')
        existed = self.path.exists() or self.path.is_symlink()
        fd = _private_open(self.path,os.O_RDWR | (os.O_EXCL if create and not existed else 0),
                           create=create and not existed)
        os.close(fd)
        self.db = None
        try:
            self.db = sqlite3.connect(self.path,isolation_level=None,timeout=0)
            self.db.row_factory = sqlite3.Row
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            if not existed:
                if not create:
                    raise PaymentHeld('Payment journal does not exist')
                self.db.executescript('''
                    CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                    CREATE TABLE intents(request_hash TEXT PRIMARY KEY,txid TEXT UNIQUE NOT NULL,
                        sealed TEXT NOT NULL,status TEXT NOT NULL,height INTEGER,block_hash TEXT);
                    CREATE INDEX confirmations ON intents(height,status);
                    CREATE TABLE audit(id INTEGER PRIMARY KEY,event TEXT NOT NULL,request_hash TEXT,detail TEXT);
                ''')
            if not existed:
                binding=encrypt_wallet_payload({'address':wallet.address},self._public(),self.password)
                self.db.execute("INSERT INTO meta VALUES('binding',?)",(json.dumps(binding),))
            # Verify one binding; individual records authenticate on access.
            binding=self.db.execute("SELECT value FROM meta WHERE key='binding'").fetchone()
            if binding is None:raise PaymentHeld('Payment journal binding is missing')
            private,public=decrypt_wallet_payload(json.loads(binding[0]),self.password)
            if private != {'address':wallet.address} or public != self._public():
                raise PaymentHeld('Payment journal belongs to another wallet')
            for suffix in ('','-wal','-shm'):
                p=Path(str(self.path)+suffix)
                if p.exists():
                    fd=_private_open(p,os.O_RDONLY);os.close(fd)
        except BaseException:
            self.close();raise

    @staticmethod
    def exists(wallet):
        source=getattr(wallet,'_source_path',None)
        if source is None:return False
        path=Path(str(Path(source).resolve())+'.payments.sqlite3')
        return path.exists() or path.is_symlink()

    @staticmethod
    def key(request_id):
        if not isinstance(request_id,str) or not 1 <= len(request_id) <= 128:
            raise PaymentHeld('Payment request ID must contain 1 to 128 characters')
        return hashlib.sha256(request_id.encode()).hexdigest()

    def _public(self):
        return {'format':'btck-client-payment-v1','wallet_address':self.wallet.address}

    def _decode(self,row):
        value,public=decrypt_wallet_payload(json.loads(row['sealed']),self.password)
        tx=transaction_from_dict(value['package']['transaction'])
        if (public != self._public() or self.key(value['request_id']) != row['request_hash']
                or tx.txid != row['txid']):
            raise PaymentHeld('Payment journal identity or signed transaction does not match')
        return {**value,'txid':row['txid'],'status':row['status'],
                'height':row['height'],'block_hash':row['block_hash']}

    def get(self,request_id):
        row=self.db.execute('SELECT * FROM intents WHERE request_hash=?',(self.key(request_id),)).fetchone()
        return self._decode(row) if row else None

    def pending(self):
        return [self._decode(row) for row in self.db.execute("SELECT * FROM intents WHERE status='pending'")]

    def prepare(self,request_id,policy,factory):
        key=self.key(request_id)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            previous=self.get(request_id)
            if previous:
                if previous['policy'] != policy:
                    raise PaymentHeld('Payment request ID already belongs to different payment parameters')
                self.db.execute('COMMIT');return previous
            pending=self.pending()
            if pending:
                raise PaymentHeld('Unresolved payment '+pending[0]['request_id']+'; retry that original request')
            package=factory()
            tx=transaction_from_dict(package['transaction'])
            value={'request_id':request_id,'policy':policy,'package':package}
            sealed=encrypt_wallet_payload(value,self._public(),self.password)
            self.db.execute("INSERT INTO intents VALUES(?,?,?,'pending',NULL,NULL)",
                            (key,tx.txid,json.dumps(sealed,separators=(',',':'))))
            self.db.execute("INSERT INTO audit(event,request_hash) VALUES('signed_intent_persisted',?)",(key,))
            self.db.execute('COMMIT')
            return {**value,'txid':tx.txid,'status':'pending','height':None,'block_hash':None}
        except BaseException:
            if self.db.in_transaction:self.db.execute('ROLLBACK')
            raise

    def attempt(self,record):
        self.db.execute("INSERT INTO audit(event,request_hash) VALUES('original_submit_attempt',?)",
                        (self.key(record['request_id']),))

    def mask_pending(self):
        points={(i['prev_txid'],i['prev_vout']) for r in self.pending()
                for i in r['package']['transaction']['inputs']}
        for utxo in self.wallet.utxos:
            if (utxo.txid,utxo.vout) in points:utxo.spent=True

    def rewind(self,first_removed_height):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self.db.execute("INSERT INTO audit(event,detail) VALUES('canonical_rewind',?)",(str(first_removed_height),))
            self.db.execute("UPDATE intents SET status='pending' WHERE status='confirmed' AND height>=?",(first_removed_height,))
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK');raise

    def observe(self,page):
        # A journal confirmation can commit before its cache checkpoint. On
        # restart a shorter canonical chain may yield only an empty done page.
        if page.get('done') is True:
            beyond=self.db.execute("SELECT 1 FROM intents WHERE status='confirmed' AND height>?",
                                   (page['tip_height'],)).fetchone()
            if beyond:self.rewind(page['tip_height']+1)
        # Only full canonical deltas can settle local input reservations.
        if page.get('unspent_only') is not False:return
        for block in page['blocks']:
            mismatch=self.db.execute("SELECT 1 FROM intents WHERE status='confirmed' AND height=? AND block_hash!=?",
                                     (block['height'],block['hash'])).fetchone()
            if mismatch:self.rewind(block['height'])
            created={(o['txid'],o['vout']):o for o in block['created']}
            spent={(o['txid'],o['vout']) for o in block['spent']}
            for record in self.pending():
                tx=transaction_from_dict(record['package']['transaction'])
                if not all((i.prev_txid,i.prev_vout) in spent for i in tx.inputs):continue
                valid=True
                for index,out in enumerate(tx.outputs):
                    observed=created.get((tx.txid,index))
                    if (not observed or (observed['amount_satk'],observed['R_ephem_hex'],observed['P_onetime_hex'])
                            != (out.amount_satk,out.R_ephem_hex,out.P_onetime_hex)):
                        valid=False;break
                if valid:
                    self.db.execute("UPDATE intents SET status='confirmed',height=?,block_hash=? WHERE request_hash=?",
                                    (block['height'],block['hash'],self.key(record['request_id'])))
                    self.db.execute("INSERT INTO audit(event,request_hash,detail) VALUES('canonical_confirmation',?,?)",
                                    (self.key(record['request_id']),block['hash']))

    def backup(self,path):
        path=Path(path)
        fd=_private_open(path,os.O_RDWR | os.O_EXCL,create=True)
        os.close(fd)
        target=sqlite3.connect(path)
        try:self.db.backup(target)
        finally:target.close()
        fd=_private_open(path,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)
        if os.name!='nt':
            fd=os.open(path.parent,os.O_RDONLY)
            try:os.fsync(fd)
            finally:os.close(fd)

    def close(self):
        if self.db is not None:self.db.close();self.db=None

    def __enter__(self):return self
    def __exit__(self,*_):self.close()
