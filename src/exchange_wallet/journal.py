"""Isolated witness for cooperating writers; not an HSM or HA quorum.

No time lease or automatic takeover: an unresolved operation blocks rotation.
The witness must live in a separate failure domain in any future deployment.
"""
import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from urllib.parse import quote

from .private_files import private_lock
from .authority_anchor import AuthorityAnchor
from .checkpoint_codec import encode_delta, apply_delta, MAX_IMAGE
from privacy.wallet_crypto import aead_encrypt, aead_decrypt
from .recovery import canonical, digest, wallet_id, _business_matches, _ledger_blockers
from .wallet import WalletError,amount_satk,withdrawal_fee
from privacy.stealth_address import StealthKeyPair


def held(message):
    raise WalletError(-4, message)


class JournalAuthority:
    """One durable authority. Never clone/rollback it or run competing copies."""
    def __init__(self, path, *, wallet=None, owner_secret=None, audit_secret=None, create=False, anchor_path=None):
        self.path = Path(path).absolute()
        self.db = None
        self.anchor = None
        self._digest_scheme=1
        self._seen_data_version=None
        self.lock = None
        self.gate = asyncio.Lock()
        if self.path.is_symlink() or self.path.parent.is_symlink() or self.path.parent.stat().st_mode & 0o077:
            raise ValueError('Witness needs a private directory and regular database')
        self.lock = private_lock(str(self.path)+'.lock')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if create:
                if (not isinstance(owner_secret,str) or len(owner_secret)<32 or not wallet
                        or not isinstance(audit_secret,str) or len(audit_secret)<32 or audit_secret==owner_secret):
                    raise ValueError('Explicit wallet and strong owner credential required')
                fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
            if not self.path.is_file() or self.path.stat().st_mode & 0o077:
                raise ValueError('Witness database must already exist and be private')
            self.db=sqlite3.connect(self.path,isolation_level=None)
            self.db.row_factory=sqlite3.Row
            self.db.execute('PRAGMA journal_mode=WAL');self.db.execute('PRAGMA synchronous=FULL')
            if create:
                self.db.executescript('''CREATE TABLE control(id INTEGER PRIMARY KEY CHECK(id=1),wallet TEXT NOT NULL,
                    epoch INTEGER NOT NULL,secret_hash TEXT NOT NULL,audit_hash TEXT NOT NULL,session TEXT,active_key TEXT);
                    CREATE TABLE operations(key TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,state TEXT NOT NULL);
                    CREATE TABLE records(seq INTEGER PRIMARY KEY,event TEXT UNIQUE NOT NULL,operation TEXT NOT NULL,
                    previous TEXT NOT NULL,hash TEXT UNIQUE NOT NULL,payload TEXT NOT NULL);
                    CREATE TABLE audit(id INTEGER PRIMARY KEY,event TEXT NOT NULL,payload TEXT NOT NULL);''')
                self.db.execute('INSERT INTO control VALUES(1,?,1,?,?,NULL,NULL)',(wallet,hashlib.sha256(owner_secret.encode()).hexdigest(),hashlib.sha256(audit_secret.encode()).hexdigest()))
            guarded=self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='authority_guard'").fetchone()
            if create and anchor_path is not None:
                if Path(anchor_path).absolute().parent.resolve()==self.path.parent.resolve():
                    raise ValueError('Anchor must use a separate private directory')
                self.db.execute('CREATE TABLE authority_guard(id INTEGER PRIMARY KEY CHECK(id=1), authority_id TEXT NOT NULL)')
                self.db.execute('INSERT INTO authority_guard VALUES(1,?)',(secrets.token_hex(32),))
                self.db.execute('CREATE TABLE authority_digest_scheme(id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL CHECK(version=2))')
                self.db.execute('INSERT INTO authority_digest_scheme VALUES(1,2)')
                guarded=True
            if guarded:
                scheme=self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='authority_digest_scheme'").fetchone()
                if scheme:
                    if self.db.execute('SELECT version FROM authority_digest_scheme WHERE id=1').fetchone()[0]!=2:
                        held('Unsupported authority digest scheme')
                    self._digest_scheme=2
                    self._verify_record_history()
                    self._seen_data_version=self.db.execute('PRAGMA data_version').fetchone()[0]
                if anchor_path is None:held('Trusted anchor required for this authority')
                identity=self.db.execute('SELECT authority_id FROM authority_guard WHERE id=1').fetchone()[0]
                self.anchor=AuthorityAnchor(anchor_path,identity,self.state_digest(),create=create)
            elif anchor_path is not None:
                held('Existing unanchored authority needs separately reviewed enrollment; not automatic')
            for suffix in ('','-wal','-shm'):
                p=Path(str(self.path)+suffix)
                if p.exists():os.chmod(p,0o600)
        except BaseException:
            self.close();raise

    def _verify_record_history(self):
        previous='0'*64;expected=1
        for row in self.db.execute('SELECT * FROM records ORDER BY seq'):
            payload=json.loads(row['payload'])
            content={key:row[key] for key in ('seq','event','operation','previous')}
            content['payload']=payload
            if row['seq']!=expected or row['previous']!=previous or digest(content)!=row['hash']:
                held('Authority record history is truncated or changed')
            previous=row['hash'];expected+=1

    def state_digest(self):
        # Legacy anchors keep their original full-row digest; no implicit upgrade.
        # New anchors commit the authenticated immutable record head, while
        # mutable control/operation/audit rows remain included in full.
        h=hashlib.sha256()
        tables=('control','operations','records','audit','authority_guard')
        if self._digest_scheme==2:
            version=self.db.execute('PRAGMA data_version').fetchone()[0]
            if version!=self._seen_data_version:
                self._verify_record_history()
                self._seen_data_version=version
            tables=('control','operations','audit','authority_guard','authority_digest_scheme')
            h.update(canonical({'authenticated_record_head':self.head()}))
        for table in tables:
            h.update(canonical(table))
            for row in self.db.execute('SELECT * FROM '+table+' ORDER BY 1'):
                data=canonical(list(row))
                h.update(len(data).to_bytes(8,'big'));h.update(data)
        return h.hexdigest()

    @contextmanager
    def transaction(self):
        if self.anchor is not None:self.anchor.reconcile(self.state_digest())
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            if self.anchor is not None:
                next_state=self.state_digest()
                self.anchor.prepare(next_state)
            self.db.execute('COMMIT')
            # No successful RPC return until the second durable commit.
            if self.anchor is not None:self.anchor.finish(next_state)
        except BaseException:
            if self.db.in_transaction:self.db.execute('ROLLBACK')
            raise

    def head(self):
        row=self.db.execute('SELECT seq,hash FROM records ORDER BY seq DESC LIMIT 1').fetchone()
        return dict(row) if row else {'seq':0,'hash':'0'*64}

    def rotate_offline(self, secret):
        """Only with the server stopped and its DB lock held, never remote RPC."""
        if not isinstance(secret,str) or len(secret)<32:raise ValueError('Strong new credential required')
        with self.transaction():
            c=self.db.execute('SELECT * FROM control').fetchone()
            if c['active_key']:held('Unresolved writer operation; rotation is blocked, never expired')
            if hmac.compare_digest(c['secret_hash'],hashlib.sha256(secret.encode()).hexdigest()):
                held('Rotation must replace the previous credential')
            self.db.execute('UPDATE control SET epoch=epoch+1,secret_hash=?,session=NULL WHERE id=1',
                            (hashlib.sha256(secret.encode()).hexdigest(),))
            self.db.execute('INSERT INTO audit(event,payload) VALUES(?,?)',('owner_rotated',canonical({'epoch':c['epoch']+1}).decode()))
            return c['epoch']+1

    def _owner(self, p):
        c=self.db.execute('SELECT * FROM control').fetchone()
        secret=p.get('owner_secret')
        if (not isinstance(secret,str) or p.get('epoch')!=c['epoch'] or p.get('wallet_id')!=c['wallet']
                or not hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(),c['secret_hash'])):
            held('Writer credential or generation is stale')
        session=p.get('session')
        if not isinstance(session,str) or len(session)!=64:held('A fresh runtime session is required')
        if c['session'] not in (None,session):held('Another runtime already owns this writer generation')
        if c['session'] is None:self.db.execute('UPDATE control SET session=? WHERE id=1',(session,))
        return c

    async def call(self, method, params=None, **unused):
        p=params or {}
        if not isinstance(p,dict):held('Witness requires object parameters')
        async with self.gate:
            with self.transaction():
                if method in {'head','records'} and 'audit_secret' in p:
                    c=self.db.execute('SELECT * FROM control').fetchone()
                    secret=p['audit_secret']
                    if (not isinstance(secret,str) or p.get('wallet_id')!=c['wallet']
                            or not hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(),c['audit_hash'])):
                        held('Read-only recovery credential does not match')
                else:
                    c=self._owner(p)
                if method=='head':return self.head()
                if method=='records':
                    start=p.get('from_seq',1)
                    if type(start)is not int or start<1:held('Invalid journal cursor')
                    return {'head':self.head(),'records':[dict(r) for r in self.db.execute('SELECT * FROM records WHERE seq>=? ORDER BY seq LIMIT 1',(start,))]}
                key=p.get('operation')
                if not isinstance(key,str) or not 1<=len(key)<=128:held('Persistent business operation key required')
                if method=='begin':
                    if p.get('head')!=self.head():held('Local wallet is behind the independent journal')
                    if c['active_key'] not in (None,key):held('Another operation is unresolved')
                    row=self.db.execute('SELECT * FROM operations WHERE key=?',(key,)).fetchone()
                    if row and row['fingerprint']!=p.get('fingerprint'):held('Business key has changed parameters')
                    if row and row['state']=='done':return {'done':True}
                    if not row:self.db.execute('INSERT INTO operations VALUES(?,?,?)',(key,p['fingerprint'],'open'))
                    self.db.execute('UPDATE control SET active_key=? WHERE id=1',(key,))
                    return {'done':False}
                if method=='append':
                    event=p.get('event');payload=p.get('payload')
                    if not isinstance(event,str) or len(event)!=64 or not isinstance(payload,dict):held('Invalid encrypted journal event')
                    existing=self.db.execute('SELECT * FROM records WHERE event=?',(event,)).fetchone()
                    if existing:
                        if existing['operation']!=key or existing['payload']!=canonical(payload).decode():held('Journal event changed')
                        return {'seq':existing['seq'],'hash':existing['hash']}
                    if c['active_key']!=key or p.get('head')!=self.head():held('Operation or predecessor no longer owns the journal')
                    if len(canonical(payload))>800_000:held('Checkpoint exceeds isolated HTTP candidate limit')
                    public=payload.get('public',{})
                    if (public.get('wallet_id')!=c['wallet'] or public.get('owner_epoch')!=c['epoch']
                            or public.get('identity',{}).get('name')=='mainnet'
                            or public.get('phase') not in {'prepared','completed','chunk'}):held('Journal checkpoint identity or phase is invalid')
                    previous=self.head();seq=previous['seq']+1
                    content={'seq':seq,'event':event,'operation':key,'previous':previous['hash'],'payload':payload}
                    value=digest(content)
                    self.db.execute('INSERT INTO records VALUES(?,?,?,?,?,?)',(seq,event,key,previous['hash'],value,canonical(payload).decode()))
                    return {'seq':seq,'hash':value}
                if method=='finish':
                    if c['active_key']!=key or p.get('head')!=self.head():held('Operation cannot finish under this predecessor')
                    latest=self.db.execute('SELECT payload FROM records WHERE operation=? ORDER BY seq DESC LIMIT 1',(key,)).fetchone()
                    if not latest or json.loads(latest[0])['public']['phase']!='completed':held('No durable completed operation checkpoint')
                    self.db.execute("UPDATE operations SET state='done' WHERE key=?",(key,))
                    self.db.execute('UPDATE control SET active_key=NULL WHERE id=1')
                    return {'done':True}
                held('Witness method is not exposed')

    async def synchronize(self, **unused):return True

    def close(self):
        if self.db is not None:self.db.close();self.db=None
        if self.lock is not None:self.lock.close();self.lock=None
        if self.anchor is not None:self.anchor.close();self.anchor=None


async def _offloop(function, *args):
    task=asyncio.create_task(asyncio.to_thread(function,*args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Keep one bounded worker owned until completion, rather than allowing
        # disconnect/retry to accumulate detached crypto/snapshot workers.
        await asyncio.shield(task)
        raise


def _snapshot_live_image(path):
    staging=tempfile.TemporaryDirectory(prefix='btck-journal-stage-')
    stage=Path(staging.name)/'checkpoint.db'
    fd=os.open(stage,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    source=sqlite3.connect('file:'+quote(str(path))+'?mode=ro',uri=True)
    source.row_factory=sqlite3.Row
    memory=sqlite3.connect(stage)
    try:
        source.execute('BEGIN')
        schema=source.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
        for item in schema:
            if item['type']=='table':
                memory.execute(item['sql'])
                name='"'+item['name'].replace('"','""')+'"'
                if item['name']!='journal_outbox_records':
                    cursor=source.execute('SELECT * FROM '+name)
                    while True:
                        rows=cursor.fetchmany(1024)
                        if not rows:break
                        memory.executemany('INSERT INTO '+name+' VALUES('+','.join('?'for _ in rows[0])+')',[tuple(r)for r in rows])
        for item in schema:
            if item['type']!='table':memory.execute(item['sql'])
        memory.execute("INSERT INTO meta VALUES('backup_marker',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (json.dumps({'requires_external_accounting_reconciliation':True,'journal_restore':True}),))
        memory.execute("INSERT INTO meta VALUES('recovery_activation','null') ON CONFLICT(key) DO UPDATE SET value='null'")
        memory.commit()
        return memory.serialize()
    finally:
        source.close();memory.close();staging.cleanup()


class JournalBroker:
    """Key-holding wallet service; frontends use RPC and receive no private keys.

    Runtime ownership is pinned, not renewed by time. A crashed open operation
    deliberately blocks replacement. No production activation is implemented.
    """
    def __init__(self,wallet,authority,owner_secret,epoch):
        if wallet.network.is_mainnet:held('Mainnet journal broker is not qualified')
        if wallet.store.meta('spend_hold') not in (None,{'reason':'custody_authority_required'}):
            held('Existing financial hold cannot be bypassed by broker enrollment')
        self.wallet,self.authority=wallet,authority
        self.auth={'wallet_id':wallet_id(wallet),'owner_secret':owner_secret,'epoch':epoch,'session':secrets.token_hex(32)}
        self.lock=asyncio.Lock();self.current=None
        self._checkpoint_image=None;self._checkpoint_image_head=None
        wallet.db.execute('''CREATE TABLE IF NOT EXISTS broker_operations(key TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL,method TEXT NOT NULL,result TEXT,state TEXT NOT NULL)''')
        wallet.db.execute('CREATE TABLE IF NOT EXISTS journal_outbox_records(batch TEXT NOT NULL, ordinal INTEGER NOT NULL, record TEXT NOT NULL, PRIMARY KEY(batch,ordinal))')
        with wallet.store.transaction():
            wallet.store.set_meta('journal_required',True)
            wallet.store.set_meta('spend_hold',{'reason':'custody_authority_required'})
        wallet._journal_hook=self.checkpoint

    async def request(self,method,**p):
        return await self.authority.call(method,{**self.auth,**p})

    async def flush(self):
        box=self.wallet.store.meta('journal_outbox')
        # Legacy single-record outboxes remain replayable byte-for-byte.
        while box:
            batch = box.get('format') == 'btck-journal-outbox-v2'
            indexed = box.get('format') == 'btck-journal-outbox-v3'
            if indexed:
                row=self.wallet.db.execute('SELECT record FROM journal_outbox_records WHERE batch=? AND ordinal=?',(box['batch'],box['next'])).fetchone()
                if row is None:held('Durable outbox record is missing')
                record=json.loads(row[0])
            else:
                record = box['pending'][0] if batch else box
            if batch or indexed:
                record = {**record, 'head': self.wallet.store.meta('journal_head') or {'seq':0,'hash':'0'*64}}
            ack=await self.request('append',**record)
            with self.wallet.store.transaction():
                self.wallet.store.set_meta('journal_head',ack)
                if indexed and box['next']+1 < box['count']:
                    box = {**box, 'next':box['next']+1}
                elif batch and len(box['pending']) > 1:
                    box = {**box, 'pending':box['pending'][1:]}
                else:
                    box = None
                self.wallet.store.set_meta('journal_outbox',box)
            await asyncio.sleep(0)

    async def checkpoint(self,phase='prepared'):
        await self.flush()
        raw=await _offloop(_snapshot_live_image,self.wallet.store.path)
        image=raw
        if len(image)>MAX_IMAGE:held('Snapshot exceeds 256 MiB isolated candidate bound')
        image_codec='sqlite-full-v1';base_head=None
        current_head=self.wallet.store.meta('journal_head')
        if self._checkpoint_image is not None and self._checkpoint_image_head==current_head:
            delta=encode_delta(self._checkpoint_image,image)
            if len(delta)<len(image):
                raw=delta;image_codec='sqlite-block-delta-v1';base_head=current_head
        public={'format':'btck-journal-snapshot-v2','wallet_id':wallet_id(self.wallet),'identity':self.wallet.identity,
                'phase':phase,'owner_epoch':self.auth['epoch'],
                'snapshot_id':secrets.token_hex(32),'chunks':(len(raw)*2+199999)//200000,
                'image_codec':image_codec,'base_head':base_head,'image_sha256':hashlib.sha256(image).hexdigest()}
        nonce=secrets.token_bytes(12)
        key=hmac.digest(self.wallet.store.seed,b'BTCK/journal-checkpoint/v1','sha256')
        ciphertext,tag=await _offloop(aead_encrypt,key,nonce,raw,canonical(public))
        if len(raw) > MAX_IMAGE:
            held('Snapshot exceeds 256 MiB isolated candidate bound')
        encoded = ciphertext.hex()
        pending = []
        for index in range(public['chunks']):
            chunk_public = {**public, 'format':'btck-journal-chunk-v2', 'phase':'chunk', 'index':index}
            pending.append({'operation':self.current, 'event':secrets.token_hex(32),
                            'payload':{'public':chunk_public,'data':encoded[index*200000:(index+1)*200000]}})
        manifest = {'public':public,'nonce':nonce.hex(),'tag':tag.hex(),
                    'ciphertext_sha256':hashlib.sha256(ciphertext).hexdigest()}
        pending.append({'operation':self.current,'event':secrets.token_hex(32),'payload':manifest})
        batch=secrets.token_hex(32)
        with self.wallet.store.transaction():
            self.wallet.db.executemany('INSERT INTO journal_outbox_records VALUES(?,?,?)',
                ((batch,index,json.dumps(record)) for index,record in enumerate(pending)))
            self.wallet.store.set_meta('journal_outbox',{'format':'btck-journal-outbox-v3','batch':batch,'next':0,'count':len(pending)})
        await self.flush()
        self._checkpoint_image=image
        self._checkpoint_image_head=self.wallet.store.meta('journal_head')

    async def call(self,method,params=None,*,idempotency_key=None):
        if method not in {'getnewaddress','sendtoaddress'}:
            return await self.wallet.call(method,params)
        if not isinstance(idempotency_key,str) or not 1<=len(idempotency_key)<=128:held('Journal address allocation and withdrawal both require a stable business key')
        params=[] if params is None else params
        if not isinstance(params,list):raise WalletError(-32602,'Positional parameters required')
        if method=='getnewaddress':
            if len(params)>1 or (params and (not isinstance(params[0],str) or len(params[0])>256)):
                raise WalletError(-32602,'Expected a bounded address label')
            normalized=[params[0] if params else '']
        else:
            if not 2<=len(params)<=4 or not isinstance(params[0],str) or not StealthKeyPair.validate_stealth_address(params[0]):
                raise WalletError(-32602,'Expected valid destination, amount and optional comment')
            comment=params[2] if len(params)>2 else ''
            if not isinstance(comment,str) or len(comment)>1024:raise WalletError(-32602,'Invalid comment')
            normalized=[params[0],amount_satk(params[1]),comment,withdrawal_fee(self.wallet.fee, params[3] if len(params)>3 else None)]
        async with self.lock:
            self.current=idempotency_key
            try:
                await self.flush()
                local=self.wallet.store.meta('journal_head') or {'seq':0,'hash':'0'*64}
                fingerprint=digest({'method':method,'params':normalized})
                row=self.wallet.db.execute('SELECT * FROM broker_operations WHERE key=?',(idempotency_key,)).fetchone()
                if row and row['fingerprint']!=fingerprint:held('Business operation key has changed parameters')
                begun=await self.request('begin',operation=idempotency_key,fingerprint=fingerprint,head=local)
                if begun['done']:
                    if not row or row['state']!='done':held('Local operation result is behind the journal; recover before retry')
                    return self.outcome(json.loads(row['result']))
                if not row:
                    self.wallet.db.execute('INSERT INTO broker_operations VALUES(?,?,?,NULL,?)',
                                           (idempotency_key,fingerprint,method,'open'))
                if row and row['state']=='done':
                    result=json.loads(row['result'])
                else:
                    self.wallet._custody_permit=True
                    try:
                        result={'ok':True,'value':await self.wallet.call(method,params,idempotency_key=idempotency_key)}
                    except WalletError as error:
                        if method=='sendtoaddress' and self.wallet.db.execute('SELECT 1 FROM withdrawals WHERE request_id=?',(idempotency_key,)).fetchone():
                            raise  # Signed/unknown payments must never become a failed new attempt.
                        result={'ok':False,'error':{'code':error.code,'message':str(error)}}
                    finally:self.wallet._custody_permit=False
                self.wallet.db.execute("UPDATE broker_operations SET result=?,state='done' WHERE key=?",(json.dumps(result),idempotency_key))
                await self.checkpoint('completed')
                await self.request('finish',operation=idempotency_key,head=self.wallet.store.meta('journal_head'))
                return self.outcome(result)
            finally:self.current=None

    @staticmethod
    def outcome(result):
        if not result['ok']:raise WalletError(result['error']['code'],result['error']['message'])
        return result['value']

    async def synchronize(self,**kwargs):
        async with self.lock:return await self.wallet.synchronize(**kwargs)


def _decode_checkpoint_image(payload, seed, identity, previous_image, previous_head):
    public=payload['public']
    expected_id=hmac.digest(seed,b'BTCK/recovery-wallet-id/v1','sha256').hex()
    if (public.get('format') not in {'btck-journal-snapshot-v1','btck-journal-snapshot-v2'}
            or public.get('wallet_id')!=expected_id or public.get('identity')!=identity
            or public.get('phase') not in {'prepared','completed'}
            or type(public.get('owner_epoch')) is not int or public['owner_epoch']<1):
        held('Journal belongs to another wallet, chain or phase')
    key=hmac.digest(seed,b'BTCK/journal-checkpoint/v1','sha256')
    raw=aead_decrypt(key,bytes.fromhex(payload['nonce']),bytes.fromhex(payload['ciphertext']),bytes.fromhex(payload['tag']),canonical(public))
    codec=public.get('image_codec','sqlite-full-v1')
    if codec=='sqlite-block-delta-v1':
        if previous_image is None or public.get('base_head')!=previous_head:
            held('Checkpoint delta base is missing or has changed')
        raw=apply_delta(previous_image,raw)
    elif codec!='sqlite-full-v1':
        held('Unsupported checkpoint image codec')
    if len(raw)>MAX_IMAGE:held('Recovered image exceeds size bound')
    if 'image_codec' in public and hashlib.sha256(raw).hexdigest()!=public.get('image_sha256'):
        held('Checkpoint image digest differs')
    return raw


async def restore_latest(backup_seed,wallet_identity,authority,auth,output):
    """Restore to a NEW private file; auditing only, never silently enable it."""
    first=await authority.call('head',auth);previous='0'*64;seq=1;latest=None
    chunks=[]; chunk_public=None
    previous_image=None;previous_image_head=None
    while seq<=first['seq']:
        page=await authority.call('records',{**auth,'from_seq':seq})
        if page['head']!=first or not page['records']:held('Journal head changed or history is missing')
        for row in page['records']:
            payload=json.loads(row['payload'])
            content={k:row[k] for k in ('seq','event','operation','previous')};content['payload']=payload
            if row['seq']!=seq or row['previous']!=previous or digest(content)!=row['hash']:held('Journal history is truncated or changed')
            previous=row['hash'];seq+=1
            public=payload.get('public',{})
            if public.get('format')=='btck-journal-chunk-v2':
                if public.get('index')==0:
                    chunks=[];chunk_public=public
                expected={**(chunk_public or {}),'index':len(chunks)}
                if (public!=expected or type(public.get('chunks')) is not int
                        or not 1<=public['chunks']<=(MAX_IMAGE*2+199999)//200000 or len(chunks)>=public['chunks']
                        or not isinstance(payload.get('data'),str) or not 0<len(payload['data'])<=200000):
                    held('Snapshot chunk identity, order or size is invalid')
                try: bytes.fromhex(payload['data'])
                except ValueError: held('Snapshot chunk encoding is invalid')
                chunks.append(payload['data'])
                latest=None  # Never silently restore an earlier completed snapshot.
            elif public.get('format')=='btck-journal-snapshot-v2':
                expected={**public,'format':'btck-journal-chunk-v2','phase':'chunk','index':0}
                if chunk_public!=expected or len(chunks)!=public.get('chunks'):
                    held('Snapshot manifest is missing chunks or changed identity')
                encoded=''.join(chunks)
                if len(encoded)>MAX_IMAGE*2:held('Snapshot exceeds qualified restore size bound')
                if hashlib.sha256(bytes.fromhex(encoded)).hexdigest()!=payload.get('ciphertext_sha256'):
                    held('Snapshot ciphertext digest does not match manifest')
                latest={**payload,'ciphertext':encoded}
                chunks=[];chunk_public=None
            else:
                if chunks:held('Snapshot chunk sequence was interrupted')
                latest=payload
            if latest is not None:
                previous_image=await _offloop(_decode_checkpoint_image,latest,backup_seed,wallet_identity,previous_image,previous_image_head)
                previous_image_head={'seq':row['seq'],'hash':row['hash']}
    if latest is None or previous!=first['hash']:held('No complete journal checkpoint')
    public=latest['public']
    expected_id=hmac.digest(backup_seed,b'BTCK/recovery-wallet-id/v1','sha256').hex()
    if (public.get('format') not in {'btck-journal-snapshot-v1','btck-journal-snapshot-v2'} or public.get('wallet_id')!=expected_id
            or public.get('identity')!=wallet_identity or public.get('phase') not in {'prepared','completed'}
            or type(public.get('owner_epoch')) is not int or public['owner_epoch']<1):held('Journal belongs to another wallet or chain')
    raw=previous_image
    memory=sqlite3.connect(':memory:')
    try:
        memory.deserialize(raw)
        if memory.execute('PRAGMA integrity_check').fetchone()[0]!='ok':held('Recovered checkpoint is corrupt')
        cursor=json.loads(memory.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()[0])
        imported={'digest':first['hash'],'fence_id':'journal:'+first['hash'],
                  'target_id':secrets.token_hex(32),'source_cursor':cursor,'source_owner_epoch':public['owner_epoch']}
        memory.execute("INSERT INTO meta VALUES('recovery_import',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(imported),))
        memory.execute("INSERT INTO meta VALUES('journal_head',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(first),))
        memory.execute("INSERT INTO meta VALUES('journal_outbox','null') ON CONFLICT(key) DO UPDATE SET value='null'")
        memory.commit();raw=memory.serialize()
    finally:memory.close()
    p=Path(output)
    if p.parent.is_symlink() or p.parent.stat().st_mode&0o077:raise ValueError('Recovery destination must be private')
    fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'wb')as f:f.write(raw);f.flush();os.fsync(f.fileno())
    fd=os.open(p.parent,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)
    return {'journal_head':first,'restored_audit_only':True}


async def activate_recovered(broker,business):
    """Controlled Simnet recovery under a NEW, administratively rotated owner.

    No override for an unresolved witness operation, missing history or financial
    discrepancy. Mainnet and nonconforming signers are outside this prototype.
    """
    wallet=broker.wallet
    if wallet.network.is_mainnet:held('Mainnet journal recovery is not qualified')
    async with broker.lock:
        async with wallet.lock:
            imported=wallet.store.meta('recovery_import');head=wallet.store.meta('journal_head')
            if (not wallet.store.meta('backup_marker') or not imported or not head
                    or not imported['fence_id'].startswith('journal:')):held('An independently restored journal checkpoint is required')
            if broker.auth['epoch']<=imported['source_owner_epoch']:held('Recovery requires a strictly newer authorized writer generation')
            if not await wallet._sync(max_pages=4):held('Recovery scan has not caught up')
            if not _business_matches(wallet,business):held('External business ledger does not match journal recovery')
            blockers=_ledger_blockers(wallet)
            if wallet.store.meta('spend_hold')=={'reason':'custody_authority_required'}:
                blockers=[p for p in blockers if p!='unrecognized_existing_hold']
            cursor=imported['source_cursor']
            if cursor['height']:
                row=wallet.db.execute('SELECT hash FROM blocks WHERE canonical=1 AND height=?',(cursor['height']-1,)).fetchone()
                if not row or row['hash']!=cursor['hash']:blockers.append('checkpoint_chain_prefix_mismatch')
            if blockers:held('Recovery financial evidence is unresolved: '+', '.join(sorted(set(blockers))))
            key='recovery:'+imported['digest'];fingerprint=digest(business)
            await broker.flush()
            begun=await broker.request('begin',operation=key,fingerprint=fingerprint,head=wallet.store.meta('journal_head'))
            if begun['done']:held('This checkpoint was already activated; recover the newer authority head')
            broker.current=key
            try:
                evidence={'scope':'journal-simnet','business_sha256':fingerprint,'restored_head':head,'owner_epoch':broker.auth['epoch']}
                with wallet.store.transaction():
                    wallet.store.set_meta('recovery_activation',evidence)
                    wallet.store.set_meta('recovery_business_ledger',business)
                    wallet.store.audit('journal_recovery_approved',evidence)
                await broker.checkpoint('completed')
                await broker.request('finish',operation=key,head=wallet.store.meta('journal_head'))
                return {'activated_simnet':True,'new_owner_epoch':broker.auth['epoch']}
            finally:broker.current=None
