"""Rebuildable read-only state cache; never activates custody or edits history.

Partial and superseded generations are retained. A complete snapshot is followed
by canonical deltas from its exact anchor before a current balance is returned.
"""
import asyncio
from contextlib import contextmanager
import hmac
import json
import os
import secrets
import sqlite3

from node.rpc_client import RPCError
from privacy.wallet_engine import StealthWallet, UTXO
from .private_files import private_fd, private_lock
from .wallet import WalletError, coins, integer


class CurrentStateView:
    def __init__(self, wallet):
        self.wallet = wallet
        self.path = wallet.store.path.with_name(wallet.store.path.name+'.state.sqlite3')
        self.lock = private_lock(str(self.path)+'.lock')
        import fcntl
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.lock.close()
            raise
        self.db = None
        try:
            existed = self.path.exists()
            fd = private_fd(self.path, os.O_RDWR | (0 if existed else os.O_EXCL), create=not existed)
            os.close(fd)
            self.db = sqlite3.connect(self.path, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            binding = json.dumps({'identity':wallet.identity,
                'wallet_binding':hmac.digest(wallet.store.seed,b'BTCK/current-state-view/v1','sha256').hex()}, sort_keys=True)
            if existed:
                saved = self.db.execute("SELECT value FROM meta WHERE key='binding'").fetchone()
                if saved is None or saved[0] != binding:
                    raise ValueError('Current-state cache belongs to another wallet or network')
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            if not existed:
                self.db.executescript('''
                    CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                    CREATE TABLE runs(id INTEGER PRIMARY KEY AUTOINCREMENT,request_id TEXT NOT NULL,
                      addresses INTEGER NOT NULL,minimum_height INTEGER NOT NULL,status TEXT NOT NULL,snapshot_id TEXT,
                      anchor_height INTEGER,anchor_hash TEXT,position INTEGER NOT NULL DEFAULT 0,total INTEGER,
                      delta_height INTEGER,delta_hash TEXT,error TEXT);
                    CREATE TABLE outputs(run_id INTEGER,txid TEXT,vout INTEGER,owner INTEGER,amount INTEGER,
                      r TEXT,p TEXT,height INTEGER,coinbase INTEGER,timelock INTEGER,kind TEXT,active INTEGER,
                      PRIMARY KEY(run_id,txid,vout));
                    CREATE INDEX current_outputs ON outputs(run_id,active,height);
                ''')
                self.db.execute("INSERT INTO meta VALUES('binding',?)",(binding,))
            for suffix in ('','-wal','-shm'):
                path = type(self.path)(str(self.path)+suffix)
                if path.exists():
                    os.chmod(path,0o600)
        except BaseException:
            self.close()
            raise

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def _run(self):
        return self.db.execute('SELECT * FROM runs ORDER BY id DESC LIMIT 1').fetchone()

    def _invalidate(self, run, reason):
        self.db.execute("UPDATE runs SET status='invalidated',error=? WHERE id=?",(reason,run['id']))

    def _new_run(self, cursor):
        self.db.execute('''INSERT INTO runs(request_id,addresses,minimum_height,status,delta_height,delta_hash)
                        VALUES(?,?,?,'starting',?,?)''',
                        (secrets.token_hex(16),len(self.wallet.keys),max(0,cursor['height']-1),cursor['height'],cursor['hash']))
        return self._run()

    def _bind(self, cursor):
        financial = self.wallet._cursor()
        if financial['height'] > cursor['height']:
            cursor = financial
        bind = getattr(self.wallet.node,'bind_wallet_anchor',None)
        if callable(bind):
            bind(self.wallet.identity,cursor)

    def status(self):
        run = self._run()
        if run is None:
            return {'status':'not_started','history_complete':False}
        return {'status':run['status'],'scanned_keys':run['position'],'total_keys':run['total'],
                'as_of':({'height':run['delta_height']-1,'hash':run['delta_hash']}
                         if run['delta_height'] is not None else None),
                'history_complete':False,'last_error':run['error']}

    async def _owned(self, outputs):
        owned = []
        seen = set()
        for index, out in enumerate(outputs):
            if (not isinstance(out,dict) or not isinstance(out.get('txid'),str)
                    or not 1 <= len(out['txid']) <= 128 or type(out.get('is_coinbase')) is not bool
                    or not isinstance(out.get('kind'),str) or len(out['kind']) > 64):
                raise WalletError(-4,'Malformed current-state output')
            for key in ('vout','amount_satk','height','timelock_until_height'):
                integer(out.get(key))
            if out['amount_satk'] > 2**63-1:
                raise WalletError(-4,'Current-state amount exceeds accounting range')
            point = (out['txid'],out['vout'])
            if point in seen:
                raise WalletError(-4,'Duplicate output in a current-state page')
            seen.add(point)
            owner = self.wallet._owner(out)
            if owner is not None:
                owned.append((out,owner))
            if index % 32 == 31:
                await asyncio.sleep(0)
        return owned

    async def _snapshot_page(self, run):
        if run['status'] == 'starting':
            params = {'request_id':run['request_id'],'offset':0,'limit':250,
                      'minimum_height':run['minimum_height']}
            self._bind({'height':run['delta_height'],'hash':run['delta_hash']})
        else:
            params = {'snapshot_id':run['snapshot_id'],'offset':run['position'],'limit':250}
            self._bind({'height':run['anchor_height']+1,'hash':run['anchor_hash']})
        page = await self.wallet.node.call('getWalletStatePage',params)
        anchor = page.get('anchor') if isinstance(page,dict) else None
        if (not isinstance(page,dict) or page.get('format') != 'btck-wallet-state-v1'
                or page.get('network') != self.wallet.identity or not isinstance(anchor,dict)
                or type(anchor.get('height')) is not int or anchor['height'] < params.get('minimum_height',0)
                or not isinstance(anchor.get('hash'),str) or len(anchor['hash']) != 64
                or any(c not in '0123456789abcdef' for c in anchor['hash'])
                or not isinstance(page.get('snapshot_id'),str) or len(page['snapshot_id']) != 32
                or any(c not in '0123456789abcdef' for c in page['snapshot_id'])
                or type(page.get('offset')) is not int or page['offset'] != run['position']
                or type(page.get('next_offset')) is not int
                or type(page.get('total_keys')) is not int or not 0 <= page['total_keys'] <= 2**63-1
                or not run['position'] <= page['next_offset'] <= min(page['total_keys'],run['position']+250)
                or (page['next_offset'] == run['position'] and not page.get('done'))
                or type(page.get('done')) is not bool or page['done'] != (page['next_offset'] == page['total_keys'])
                or not isinstance(page.get('outputs'),list)
                or len(page['outputs']) > page['next_offset']-run['position']):
            raise WalletError(-4,'Invalid current-state snapshot page')
        if run['status'] != 'starting' and (page['snapshot_id'] != run['snapshot_id']
                or anchor != {'height':run['anchor_height'],'hash':run['anchor_hash']}
                or page['total_keys'] != run['total']):
            raise WalletError(-4,'Current-state snapshot changed during pagination')
        if anchor['height'] == 0 and anchor['hash'] != self.wallet.identity['genesis_hash']:
            raise WalletError(-4,'Current-state genesis differs from the wallet')
        owned = await self._owned(page['outputs'])
        if any(out['height'] > anchor['height'] for out,_owner in owned):
            raise WalletError(-4,'Output was created beyond the state snapshot anchor')
        with self.transaction():
            for out,owner in owned:
                self.db.execute('INSERT INTO outputs VALUES(?,?,?,?,?,?,?,?,?,?,?,1)',
                    (run['id'],out['txid'],out['vout'],owner,out['amount_satk'],out['R_ephem_hex'],
                     out['P_onetime_hex'],out['height'],int(out['is_coinbase']),out['timelock_until_height'],out['kind']))
            self.db.execute('''UPDATE runs SET snapshot_id=?,anchor_height=?,anchor_hash=?,position=?,total=?,
                status=?,delta_height=?,delta_hash=?,error=NULL WHERE id=?''',
                (page['snapshot_id'],anchor['height'],anchor['hash'],page['next_offset'],page['total_keys'],
                 'catching_up' if page['done'] else 'scanning',anchor['height']+1,anchor['hash'],run['id']))
        if page['done']:
            self._bind({'height':anchor['height']+1,'hash':anchor['hash']})
            try:
                await self.wallet.node.call('releaseWalletStateSnapshot',{'snapshot_id':page['snapshot_id']})
            except (RPCError,OSError):
                pass  # Read-session TTL bounds a lost cleanup; no funds involved.

    async def _delta_page(self, run):
        cursor = {'height':run['delta_height'],'hash':run['delta_hash']}
        self._bind(cursor)
        page = await self.wallet.node.call('getWalletSyncPage',{
            'from_height':cursor['height'],'anchor_hash':cursor['hash'],'limit':250,'unspent_only':False})
        end, anchor = self.wallet._validate_page(page,cursor)
        prepared = []
        for block in page['blocks']:
            if not isinstance(block.get('created'),list) or not isinstance(block.get('spent'),list):
                raise WalletError(-4,'Malformed current-state delta')
            owned = await self._owned(block['created'])
            if any(out['height'] != block['height'] for out,_owner in owned):
                raise WalletError(-4,'Current-state output height differs from its canonical delta')
            prepared.append((owned,block['spent']))
        with self.transaction():
            for owned,spent in prepared:
                for out,owner in owned:
                    prior = self.db.execute('SELECT * FROM outputs WHERE run_id=? AND txid=? AND vout=?',
                        (run['id'],out['txid'],out['vout'])).fetchone()
                    if prior and (prior['amount'],prior['r'],prior['p'],prior['owner']) != (
                            out['amount_satk'],out['R_ephem_hex'],out['P_onetime_hex'],owner):
                        raise WalletError(-4,'Current-state outpoint changed immutable contents')
                    self.db.execute('''INSERT INTO outputs VALUES(?,?,?,?,?,?,?,?,?,?,?,1)
                        ON CONFLICT(run_id,txid,vout) DO UPDATE SET active=1,height=excluded.height''',
                        (run['id'],out['txid'],out['vout'],owner,out['amount_satk'],out['R_ephem_hex'],
                         out['P_onetime_hex'],out['height'],int(out['is_coinbase']),out['timelock_until_height'],out['kind']))
                for point in spent:
                    if not isinstance(point,dict) or not isinstance(point.get('txid'),str):
                        raise WalletError(-4,'Malformed current-state spend')
                    integer(point.get('vout'))
                    self.db.execute('UPDATE outputs SET active=0 WHERE run_id=? AND txid=? AND vout=?',
                                    (run['id'],point['txid'],point['vout']))
            self.db.execute('UPDATE runs SET delta_height=?,delta_hash=?,status=?,error=NULL WHERE id=?',
                            (end,anchor,'complete' if page['done'] else 'catching_up',run['id']))
        return page['done']

    async def synchronize(self, max_pages=4):
        try:
            run = self._run()
            cursor = self.wallet._cursor()
            if run is not None and run['delta_height'] is not None and run['delta_height'] > cursor['height']:
                cursor = {'height':run['delta_height'],'hash':run['delta_hash']}
            if (run is not None and run['status'] == 'invalidated'
                    and (run['error'] or '').startswith('Canonical reorganization acknowledged')):
                # The already-selected trusted node explicitly reported a
                # reorg. New peers still face the financial-cursor floor.
                cursor = {'height':0,'hash':''}
            self._bind(cursor)
            info = await self.wallet.node.call('getInfo',{})
            if (not isinstance(info,dict) or any(info.get('network',{}).get(k) != v for k,v in self.wallet.identity.items())
                    or info.get('safeguards',{}).get('safe_mode') is not False):
                raise WalletError(-28,'Current-state backend identity or safe-mode status is unavailable')
            if run is not None and run['addresses'] != len(self.wallet.keys):
                self._invalidate(run,'Address set changed; retained old state generation')
                run = None
            if run is None or run['status'] == 'invalidated':
                run = self._new_run(cursor)
            for _ in range(max_pages):
                if run['status'] in ('starting','scanning'):
                    await self._snapshot_page(run)
                elif await self._delta_page(run):
                    return True
                run = self._run()
            return False
        except RPCError as error:
            run = self._run()
            if run is not None and self.wallet._reorg_error(error):
                self._invalidate(run,'Canonical reorganization acknowledged; retained old state generation')
                return False
            if run is not None and 'Wallet state snapshot is unavailable' in str(error):
                self._invalidate(run,'Snapshot unavailable; retained partial generation and chain position')
                return False
            raise
        except WalletError as error:
            if error.code == -28:
                raise
            run = self._run()
            if run is not None:
                self._invalidate(run,'State response rejected; retained partial generation')
            raise WalletError(-4,'Current-state data failed validation; original wallet ledger retained') from None
        except sqlite3.IntegrityError:
            run = self._run()
            if run is not None:
                self._invalidate(run,'State output uniqueness failed; retained partial generation')
            raise WalletError(-4,'Current-state data failed validation; original wallet ledger retained') from None
        finally:
            self.wallet._bind_node_anchor()

    def balance(self, minimum):
        run = self._run()
        if run is None or run['status'] != 'complete':
            raise WalletError(-28,'Current-state scan is not complete')
        height = run['delta_height']-1
        total, available = 0, 0
        for out in self.db.execute('SELECT * FROM outputs WHERE run_id=? AND active=1',(run['id'],)):
            utxo = UTXO(out['txid'],out['vout'],out['amount'],out['r'],out['p'],out['height'],
                        bool(out['coinbase']),out['timelock'],out['kind'])
            if height-out['height']+1 < minimum or not StealthWallet.is_utxo_spendable(utxo,height):
                continue
            total += out['amount']
            if not self.wallet.db.execute('SELECT 1 FROM reservations WHERE txid=? AND vout=?',
                                          (out['txid'],out['vout'])).fetchone():
                available += out['amount']
        return {'balance':coins(available),'confirmed_owned':coins(total),
                'as_of':{'height':height,'hash':run['delta_hash']},'history_complete':False,
                'state_view_only':True,'does_not_release_financial_holds':True}

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if not self.lock.closed:
            self.lock.close()
