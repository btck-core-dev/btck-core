"""Local exchange ledger over the node's bounded, canonical wallet pages.

All amounts are integer SatK. No production network is selected implicitly.
Withdrawal recovery always reuses the same persisted signed transaction.
"""
import asyncio
import hashlib
import hmac
import json
import secrets
import time
from decimal import Decimal, InvalidOperation, DecimalException

from config.network import load_network, require_feature
from consensus.pow import compact_to_target
from tokenomics.emission_schedule import SATK_PER_COIN
from node.rpc_client import RPCError
from privacy.stealth_address import (StealthKeyPair, _N, _G, _P, _point_mul,
                                    _point_add, _bytes_to_pubkey, _pubkey_to_bytes, sha256)
from privacy.wallet_engine import (StealthWallet, UTXO, StealthTransaction, TxInput,
                                  TxOutput, schnorr_sign, transaction_to_dict, transaction_from_dict)
from .store import WalletStore

SATK = SATK_PER_COIN


class WalletError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise WalletError(-32602, 'Expected an integer within the permitted range')
    return value


def amount_satk(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise WalletError(-3, 'Invalid amount')
    try:
        n = Decimal(str(value)) * SATK
        if not n.is_finite() or n != n.to_integral_value() or not 0 < n <= 2**63 - 1:
            raise InvalidOperation
        return int(n)
    except (DecimalException, ValueError):
        raise WalletError(-3, 'Amount must be positive with at most eight decimal places') from None


def coins(satk):
    return Decimal(satk) / SATK


def withdrawal_fee(default, options=None):
    """Explicit SatK policy: bounded, no automatic replacement of signed intents."""
    if options is None:
        return default
    if not isinstance(options, dict) or set(options) != {'fee_satk'}:
        raise WalletError(-32602, 'Expected options object with only fee_satk')
    fee = integer(options['fee_satk'], default)
    if fee > 2**63 - 1:
        raise WalletError(-32602, 'Fee exceeds integer accounting range')
    return fee


def select_inputs(available, target, limit=100):
    """Prefer a single covering output, then largest first within input limit."""
    single = min((o for o in available if o['amount'] >= target),
                 key=lambda o: (o['amount'], o['txid'], o['vout']), default=None)
    if single is not None:
        return [single], single['amount']
    selected, total = [], 0
    for output in sorted(available, key=lambda o: (-o['amount'], o['txid'], o['vout']))[:limit]:
        selected.append(output)
        total += output['amount']
        if total >= target:
            return selected, total
    if sum(o['amount'] for o in available) >= target:
        raise WalletError(-6, 'Balance requires consolidation beyond the transaction input limit')
    raise WalletError(-6, 'Insufficient spendable, confirmed, unreserved balance')


class ExchangeWallet:
    def __init__(self, path, password, node, *, network, min_confirmations, fee_satk=10_000,
                 create=False):
        self.network = load_network(network) if isinstance(network, str) else network
        if self.network.is_mainnet:
            # The retired in-node adapter is never a wallet permission.
            require_feature('standalone_exchange_wallet', self.network)
        self.identity = {'name': self.network.name, 'chain_id': self.network.chain_id,
                         'genesis_hash': self.network.genesis.expected_hash,
                         'consensus_fingerprint': self.network.consensus_fingerprint}
        self.min_conf = integer(min_confirmations, 1)
        self.fee = integer(fee_satk)
        self.node = node
        self._current_state = None
        self._custody_permit = False
        self._journal_hook = None
        self.lock = asyncio.Lock()
        self.store = WalletStore(path, password, self.identity,
                                 {'min_confirmations': self.min_conf, 'fee_satk': self.fee}, create=create)
        self.db = self.store.db
        self.keys = {}
        self.public_owners = {}
        self.synced = False
        self.tip_height = -1
        self.tip_hash = ''
        self.last_sync_error = None
        try:
            self.view = self._scalar(b'view', 0)
            for row in self.db.execute('SELECT * FROM addresses ORDER BY idx'):
                key = self._key(row['idx'])
                if key.get_public_stealth_address() != row['address']:
                    raise ValueError('Derived address does not match persisted wallet metadata')
                self._cache(row['idx'], key)
            if create:
                self._new_address('', internal=True)
            self._bind_node_anchor()
        except BaseException:
            self.store.close()
            raise

    def _bind_node_anchor(self):
        bind = getattr(self.node, 'bind_wallet_anchor', None)
        if callable(bind):
            bind(self.identity, self._cursor())

    def _scalar(self, domain, index):
        # BTCK-specific derivation, explicitly not BIP32/BIP39. Share the view
        # key so scanning many deposit addresses needs one ECDH per output.
        for attempt in range(256):
            message = (b'BTCK/exchange-address/v1\0' + self.identity['chain_id'].encode()
                       + b'\0' + domain + index.to_bytes(8, 'big') + bytes([attempt]))
            value = int.from_bytes(hmac.digest(self.store.seed, message, 'sha256'), 'big')
            if 0 < value < _N:
                return value
        raise WalletError(-4, 'Address derivation failed')

    def _key(self, index):
        return StealthKeyPair(spend_priv_scalar=self._scalar(b'spend', index), view_priv_scalar=self.view)

    def _cache(self, index, key):
        self.keys[index] = key
        self.public_owners[key.spend_pub_bytes] = index

    def _new_address(self, label, *, internal=False):
        if not isinstance(label, str) or len(label) > 256:
            raise WalletError(-32602, 'Invalid address label')
        with self.store.transaction():
            index = self.db.execute('SELECT COALESCE(MAX(idx),-1)+1 FROM addresses').fetchone()[0]
            key = self._key(index)
            address = key.get_public_stealth_address()
            self.db.execute('INSERT INTO addresses VALUES(?,?,?,?,?)',
                            (index, address, label, int(internal), time.time()))
            self.store.audit('address_allocated', {'index': index, 'address': address})
        self._cache(index, key)
        return address

    def _owner(self, output):
        try:
            r = _bytes_to_pubkey(bytes.fromhex(output['R_ephem_hex']))
            p = _bytes_to_pubkey(bytes.fromhex(output['P_onetime_hex']))
            if r is None or p is None:
                return None
            shared = _point_mul(self.view, r)
            if shared is None:
                return None
            c = int.from_bytes(sha256(b'BTCK_STEALTH_DH:' + _pubkey_to_bytes(shared)), 'big') % _N
            spend = _point_add(p, _point_mul((_N - c) % _N, _G))
            return self.public_owners.get(_pubkey_to_bytes(spend)) if spend is not None else None
        except (KeyError, TypeError, ValueError):
            raise WalletError(-4, 'Malformed node output') from None

    def _cursor(self):
        return self.store.meta('cursor')

    def _validate_page(self, page, cursor):
        if not isinstance(page, dict) or page.get('network') != self.identity:
            raise WalletError(-4, 'Node chain identity does not match the wallet')
        if page.get('format') != 'btck-wallet-sync-v1' or page.get('unspent_only') is not False:
            raise WalletError(-4, 'Node does not provide full canonical wallet deltas')
        if page.get('from_height') != cursor['height'] or len(page.get('blocks', [])) > 250:
            raise WalletError(-4, 'Invalid wallet page cursor or size')
        for i, block in enumerate(page['blocks'], cursor['height']):
            if block.get('height') != i or not isinstance(block.get('hash'), str) or len(block['hash']) != 64:
                raise WalletError(-4, 'Non-contiguous canonical wallet page')
            if i == 0 and block['hash'] != self.identity['genesis_hash']:
                raise WalletError(-4, 'Node page does not start at the expected genesis')
        end = cursor['height'] + len(page['blocks'])
        anchor = page['blocks'][-1]['hash'] if page['blocks'] else cursor['hash']
        if page.get('next_height') != end or page.get('anchor_hash') != anchor:
            raise WalletError(-4, 'Node wallet page anchor mismatch')
        integer(page['tip_height'])
        if end > page['tip_height'] + 1 or bool(page.get('done')) != (end == page['tip_height'] + 1):
            raise WalletError(-4, 'Node wallet page completion mismatch')
        return end, anchor

    async def _fetch(self, height, anchor, limit=250):
        return await self.node.call('getWalletSyncPage', {'from_height': height,
                                    'anchor_hash': anchor, 'limit': limit, 'unspent_only': False})

    @staticmethod
    def _reorg_error(error):
        return any(s in str(error) for s in ['cursor is stale after a canonical reorganization',
                                            'from_height is outside the canonical ledger'])

    async def _rollback(self):
        # Find the common canonical prefix in logarithmic, bounded requests.
        low, high = -1, self._cursor()['height'] - 1
        while low < high:
            mid = (low + high + 1) // 2
            row = self.db.execute('SELECT hash FROM blocks WHERE height=? AND canonical=1', (mid,)).fetchone()
            try:
                page = await self._fetch(mid + 1, row['hash'], limit=1)
                if page.get('network') != self.identity:
                    raise WalletError(-4, 'Node changed chain identity during reorganization')
                low = mid
            except RPCError as e:
                if not self._reorg_error(e):
                    raise
                high = mid - 1
        fork = low + 1
        if fork == 0:
            raise WalletError(-4, 'No common genesis; wallet synchronization stopped')
        with self.store.transaction():
            for event in self.db.execute('''SELECT e.*,b.height,a.address,a.label,a.internal,o.coinbase,o.timelock,o.kind
                FROM events e JOIN blocks b ON b.hash=e.block_hash
                JOIN outputs o ON o.txid=e.txid AND o.vout=e.vout
                JOIN addresses a ON a.idx=e.owner WHERE b.canonical=1 AND b.height>=?''', (fork,)).fetchall():
                if not event['internal']:
                    detail = self._receive_detail(event, removed=True)
                    self.db.execute('INSERT OR IGNORE INTO removed VALUES(?,?,?)',
                                    (event['block_hash']+event['txid']+str(event['vout']), event['height'],
                                     json.dumps(detail, default=str)))
            for row in self.db.execute('SELECT * FROM withdrawals WHERE height>=?', (fork,)).fetchall():
                self.db.execute('INSERT OR IGNORE INTO removed VALUES(?,?,?)',
                                (row['block_hash']+row['txid']+'send', row['height'],
                                 json.dumps(self._send_detail(row, removed=True), default=str)))
            self.db.execute('UPDATE blocks SET canonical=0,removed_fork=? WHERE canonical=1 AND height>=?', (fork, fork))
            self.db.execute('UPDATE outputs SET active=0 WHERE created_height>=?', (fork,))
            self.db.execute('UPDATE outputs SET spent_height=NULL,spent_hash=NULL WHERE spent_height>=?', (fork,))
            self.db.execute("UPDATE withdrawals SET state='unknown',height=NULL,block_hash=NULL WHERE height>=?", (fork,))
            anchor = self.db.execute('SELECT hash FROM blocks WHERE height=? AND canonical=1', (low,)).fetchone()[0]
            self.store.set_meta('cursor', {'height': fork, 'hash': anchor})
            self.store.audit('reorganization', {'fork_height': fork})
        self._bind_node_anchor()

    async def synchronize(self, max_pages=4):
        async with self.lock:
            return await self._sync(max_pages)

    def _state_view(self):
        if self._current_state is None:
            from .current_state import CurrentStateView
            self._current_state = CurrentStateView(self)
        return self._current_state

    async def synchronize_current_state(self, max_pages=4):
        async with self.lock:
            return await self._state_view().synchronize(max_pages)

    async def _sync(self, max_pages=4):
        self.synced = False
        try:
            self._bind_node_anchor()
            info = await self.node.call('getInfo', {})
            if any(info.get('network', {}).get(k) != v for k,v in self.identity.items()):
                raise WalletError(-4, 'Node chain identity does not match the wallet')
            if info.get('safeguards', {}).get('safe_mode') is not False:
                self.last_sync_error = 'Node safe-mode status is unavailable or active'
                return False
            if self.network.is_mainnet:
                relay = info.get('transaction_relay', {})
                peers = relay.get('capable_peers')
                if (relay.get('enabled') is not True or type(peers) is not int or peers < 1):
                    self.last_sync_error = 'Mainnet transaction relay path is unavailable; financial operations held'
                    return False
            for _ in range(max_pages):
                cursor = self._cursor()
                try:
                    page = await self._fetch(cursor['height'], cursor['hash'])
                except RPCError as e:
                    if self._reorg_error(e):
                        await self._rollback()
                        continue
                    raise
                end, anchor = self._validate_page(page, cursor)
                affected = set()
                with self.store.transaction():
                    for block in page['blocks']:
                        height, block_hash = block['height'], block['hash']
                        self.db.execute('''INSERT INTO blocks VALUES(?,?,1,NULL)
                            ON CONFLICT(hash) DO UPDATE SET height=excluded.height,canonical=1,removed_fork=NULL''',
                            (block_hash, height))
                        for output in block['created']:
                            owner = self._owner(output)
                            if owner is None:
                                continue
                            integer(output['amount_satk']);integer(output['vout'])
                            prior = self.db.execute('SELECT * FROM outputs WHERE txid=? AND vout=?',
                                                    (output['txid'], output['vout'])).fetchone()
                            if prior and (prior['amount'], prior['r'], prior['p'], prior['owner']) != (
                                    output['amount_satk'], output['R_ephem_hex'], output['P_onetime_hex'], owner):
                                raise WalletError(-4, 'Owned outpoint changed immutable contents')
                            self.db.execute('''INSERT INTO outputs VALUES(?,?,?,?,?,?,?,?,?,?,?,1,NULL,NULL)
                                ON CONFLICT(txid,vout) DO UPDATE SET active=1,
                                created_height=excluded.created_height,created_hash=excluded.created_hash,
                                spent_height=NULL,spent_hash=NULL''',
                                (output['txid'], output['vout'], owner, output['amount_satk'],
                                 output['R_ephem_hex'], output['P_onetime_hex'], height, block_hash,
                                 int(output['is_coinbase']), integer(output.get('timelock_until_height', 0)), output['kind']))
                            self.db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?)',
                                            (block_hash, output['txid'], output['vout'], owner, output['amount_satk'], time.time()))
                        for spent in block['spent']:
                            owned = self.db.execute('SELECT 1 FROM outputs WHERE txid=? AND vout=? AND active=1',
                                                    (spent['txid'], spent['vout'])).fetchone()
                            reserved = self.db.execute('SELECT 1 FROM reservations WHERE txid=? AND vout=?',
                                                       (spent['txid'], spent['vout'])).fetchone()
                            if owned and not reserved:
                                self.store.set_meta('spend_hold', {'reason': 'untracked_canonical_spend',
                                                                 'height': height, 'hash': block_hash})
                                self.store.audit('untracked_spend', {'outpoint': spent, 'height': height, 'hash': block_hash})
                            self.db.execute('UPDATE outputs SET spent_height=?,spent_hash=? WHERE txid=? AND vout=? AND active=1',
                                            (height, block_hash, spent['txid'], spent['vout']))
                            for row in self.db.execute('SELECT request_id FROM reservations WHERE txid=? AND vout=?',
                                                       (spent['txid'], spent['vout'])):
                                affected.add((row['request_id'], height, block_hash))
                    self.store.set_meta('cursor', {'height': end, 'hash': anchor})
                    self.store.audit('page_committed', {'from': cursor, 'next': end, 'anchor': anchor})
                self._bind_node_anchor()
                # Node acceptance receipts, not mere input disappearance, establish confirmation.
                # Reconcile all unresolved spent reservations too, including after a crash here.
                for row in self.db.execute('''SELECT DISTINCT w.request_id,o.spent_height,o.spent_hash
                    FROM withdrawals w JOIN reservations r ON r.request_id=w.request_id
                    JOIN outputs o ON o.txid=r.txid AND o.vout=r.vout
                    WHERE w.state!='confirmed' AND o.active=1 AND o.spent_hash IS NOT NULL'''):
                    affected.add(tuple(row))
                for request_id, height, block_hash in affected:
                    row = self.db.execute('SELECT * FROM withdrawals WHERE request_id=?', (request_id,)).fetchone()
                    result = await self.node.call('getTransaction', {'txid': row['txid'], 'height': height, 'block_hash': block_hash})
                    with self.store.transaction():
                        if result.get('status') == 'confirmed' and result.get('txid') == row['txid']:
                            self.db.execute("UPDATE withdrawals SET state='confirmed',height=?,block_hash=? WHERE request_id=?",
                                            (height, block_hash, request_id))
                            self.store.audit('withdrawal_confirmed', {'request_id': request_id, 'txid': row['txid'], 'height': height, 'hash': block_hash})
                        else:
                            self.db.execute("UPDATE withdrawals SET state='conflicted',height=?,block_hash=? WHERE request_id=?",
                                            (height, block_hash, request_id))
                            self.store.set_meta('spend_hold', {'reason': 'withdrawal_input_conflict',
                                                             'height': height, 'hash': block_hash})
                            if row['state'] != 'conflicted':
                                self.store.audit('withdrawal_conflict', {'request_id': request_id,
                                                                        'height': height, 'hash': block_hash})
                self.tip_height, self.tip_hash = page['tip_height'], page['tip_hash']
                if page['done']:
                    self.synced = True
                    self.last_sync_error = None
                    return True
            return False
        except Exception:
            self.last_sync_error = 'Synchronization unavailable; balances and withdrawals are held'
            raise

    def _available(self, minconf):
        rows = self.db.execute('''SELECT o.* FROM outputs o
            LEFT JOIN reservations r ON r.txid=o.txid AND r.vout=o.vout
            WHERE o.active=1 AND o.spent_hash IS NULL AND r.request_id IS NULL
            ORDER BY o.amount,o.txid,o.vout''').fetchall()
        result = []
        for row in rows:
            if self.tip_height - row['created_height'] + 1 < minconf:
                continue
            u = UTXO(row['txid'], row['vout'], row['amount'], row['r'], row['p'], row['created_height'],
                     bool(row['coinbase']), row['timelock'], row['kind'])
            if StealthWallet.is_utxo_spendable(u, self.tip_height):
                result.append(row)
        return result

    async def _require_synced(self):
        if not await self._sync():
            raise WalletError(-28, 'Wallet is still synchronizing; retry after catch-up')

    def financial_held(self):
        if self.store.meta('journal_required') and not (self._custody_permit and self._journal_hook is not None):
            return True
        hold = self.store.meta('spend_hold')
        return bool(hold and not (hold == {'reason': 'custody_authority_required'} and self._custody_permit and self._journal_hook is not None))

    def recovery_held(self):
        return bool(self.store.meta('recovery_source') or
                    (self.store.meta('backup_marker') and not self.store.meta('recovery_activation')))

    async def _send(self, destination, amount, comment, request_id, fee_satk=None):
        if self.recovery_held():
            raise WalletError(-4, 'Restored backup requires address and withdrawal accounting reconciliation before spending')
        if not isinstance(destination, str) or not StealthKeyPair.validate_stealth_address(destination):
            raise WalletError(-5, 'Invalid BTC-K stealth address')
        if self.financial_held():
            raise WalletError(-4, 'Unreconciled canonical spend detected; withdrawals held for operator reconciliation')
        amount = amount_satk(amount)
        fee = self.fee if fee_satk is None else fee_satk
        if amount + fee > 2**63 - 1:
            raise WalletError(-32602, 'Amount plus fee exceeds integer accounting range')
        if not isinstance(comment, str) or len(comment) > 1024:
            raise WalletError(-32602, 'Invalid comment')
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise WalletError(-32602, 'A persistent idempotency key is required')
        fingerprint = hashlib.sha256(json.dumps([destination, amount, comment, fee]).encode()).hexdigest()
        row = self.db.execute('SELECT * FROM withdrawals WHERE request_id=?', (request_id,)).fetchone()
        if row:
            if row['fingerprint'] != fingerprint:
                raise WalletError(-8, 'Idempotency key already belongs to a different withdrawal')
            return await self._broadcast(row)
        selected, total = select_inputs(self._available(self.min_conf), amount + fee)
        r, p = StealthKeyPair.generate_one_time_stealth_output(destination)
        outputs = [TxOutput(amount, r.hex(), p.hex())]
        if total > amount + fee:
            change = self.keys[0].get_public_stealth_address()
            r, p = StealthKeyPair.generate_one_time_stealth_output(change)
            outputs.append(TxOutput(total-amount-fee, r.hex(), p.hex()))
        tx = StealthTransaction(1, [TxInput(o['txid'], o['vout'], o['amount'], o['p']) for o in selected], outputs, 0)
        sighash = tx.compute_sighash()
        for inp, output in zip(tx.inputs, selected):
            secret = self.keys[output['owner']].derive_one_time_private_key(bytes.fromhex(output['r']))
            inp.signature_hex = schnorr_sign(secret, sighash).hex()
        tx.finalize()
        if not StealthWallet.verify_transaction(tx):
            raise WalletError(-4, 'Locally signed transaction failed verification')
        with self.store.transaction():
            self.db.execute('INSERT INTO withdrawals VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL)',
                            (request_id, fingerprint, tx.txid, json.dumps(transaction_to_dict(tx)),
                             destination, amount, fee, comment, 'prepared', time.time()))
            for output in selected:
                self.db.execute('INSERT INTO reservations VALUES(?,?,?)', (output['txid'], output['vout'], request_id))
            self.store.audit('withdrawal_prepared', {'request_id': request_id, 'txid': tx.txid})
        row = self.db.execute('SELECT * FROM withdrawals WHERE request_id=?', (request_id,)).fetchone()
        return await self._broadcast(row)

    async def _broadcast(self, row):
        if row['state'] == 'confirmed':
            return row['txid']
        if row['state'] == 'conflicted':
            raise WalletError(-4, 'Withdrawal has a conflicting canonical spend; operator review required')
        # Persist uncertainty BEFORE I/O, including process termination during submission.
        with self.store.transaction():
            self.db.execute("UPDATE withdrawals SET state='unknown' WHERE request_id=?", (row['request_id'],))
        if self._journal_hook is not None:
            await self._journal_hook()
        try:
            result = await self.node.call('submitTransaction', {'transaction': json.loads(row['raw'])})
            if (result.get('accepted') is not True or result.get('txid') != row['txid']
                    or result.get('status') not in {'mempool','already-in-mempool','confirmed'}):
                raise WalletError(-4, 'Node did not acknowledge this signed transaction')
        except Exception:
            raise WalletError(-4, 'Broadcast outcome is unknown; retain this request ID and retry the SAME signed withdrawal') from None
        with self.store.transaction():
            self.db.execute("UPDATE withdrawals SET state='submitted' WHERE request_id=?", (row['request_id'],))
            self.store.audit('withdrawal_submitted', {'request_id': row['request_id'], 'txid': row['txid']})
        return row['txid']

    def _confirmations(self, height, block_hash):
        if height is None:
            return 0
        row = self.db.execute('SELECT canonical,height FROM blocks WHERE hash=?', (block_hash,)).fetchone()
        return self.tip_height-row['height']+1 if row and row['canonical'] else -1

    def _mature_event(self, row):
        output = UTXO(row['txid'], row['vout'], row['amount'], '', '', row['height'],
                      bool(row['coinbase']), row['timelock'], row['kind'])
        return StealthWallet.is_utxo_spendable(output, self.tip_height)

    def _receive_detail(self, row, removed=False):
        return {'txid': row['txid'], 'address': row['address'], 'label': row['label'],
                'category': (('orphan' if removed else 'generate' if self._mature_event(row) else 'immature')
                             if row['coinbase'] else 'receive'),
                'amount': coins(row['amount']), 'vout': row['vout'], 'time': int(row['observed']),
                'blockhash': row['block_hash'], 'blockheight': row['height'],
                'confirmations': -1 if removed else self._confirmations(row['height'], row['block_hash'])}

    def _send_detail(self, row, removed=False):
        return {'txid': row['txid'], 'address': row['destination'], 'category': 'send',
                'amount': -coins(row['amount']), 'fee': -coins(row['fee']),
                'confirmations': (-1 if removed else
                    -max(1, self.tip_height-row['height']+1) if row['state']=='conflicted' and row['height'] is not None
                    else self._confirmations(row['height'], row['block_hash'])),
                'blockhash': row['block_hash'] if row['state']!='conflicted' else None,
                'blockheight': row['height'] if row['state']!='conflicted' else None,
                'time': int(row['created']),
                'withdrawal_state': row['state']}

    def _receives(self):
        return self.db.execute('''SELECT e.*,b.height,b.canonical,a.address,a.label,a.internal,o.coinbase,o.timelock,o.kind
            FROM events e JOIN blocks b ON b.hash=e.block_hash JOIN addresses a ON a.idx=e.owner
            JOIN outputs o ON o.txid=e.txid AND o.vout=e.vout
            WHERE b.canonical=1''').fetchall()

    async def call(self, method, params=None, *, idempotency_key=None):
        params = [] if params is None else params
        if not isinstance(params, list):
            raise WalletError(-32602, 'Positional params array required')
        async with self.lock:
            if method == 'getcurrentbalance':
                if len(params) > 1:
                    raise WalletError(-32602, 'Expected [minconf] for the read-only current-state view')
                minimum = integer(params[0]) if params else self.min_conf
                view = self._state_view()
                if not await view.synchronize():
                    raise WalletError(-28, 'Current-state scan is processing; original financial ledger retained')
                return view.balance(minimum)
            if method == 'getnewaddress':
                if self.financial_held() or self.recovery_held():
                    raise WalletError(-4, 'Address allocation held for wallet reconciliation')
                if len(params) > 1:
                    raise WalletError(-32602, 'Expected [label]')
                return self._new_address(params[0] if params else '')
            if method == 'backupwallet':
                if len(params) != 1:
                    raise WalletError(-32602, 'Expected [backup_filename]')
                self.store.backup(params[0])
                return None
            if method == 'getwalletinfo':
                return {'walletversion': 1, 'format': 'btck-exchange-wallet-v1',
                        'current_state':(self._current_state.status() if self._current_state is not None
                                         else {'status':'not_started','history_complete':False}),
                        **({'node_backend': self.node.wallet_backend_status()}
                           if callable(getattr(self.node, 'wallet_backend_status', None)) else {}),
                        'scanning': not self.synced,
                        'lastprocessedblock': {'height': self._cursor()['height']-1, 'hash': self._cursor()['hash']},
                        'btck_scan_cursor': self._cursor(), 'last_sync_error': self.last_sync_error,
                        'withdrawals_held': bool(self.store.meta('spend_hold') or self.recovery_held()),
                        'backup_restore_reconciliation_required': bool(self.store.meta('backup_marker') and not self.store.meta('recovery_activation')),
                        'recovery_source_fenced': bool(self.store.meta('recovery_source')),
                        'txcount': self.db.execute('SELECT COUNT(*) FROM (SELECT txid FROM events UNION SELECT txid FROM withdrawals)').fetchone()[0]}
            supported = {'getbalance','getblockchaininfo','getinfo','sendtoaddress','gettransaction',
                         'listsinceblock','getreceivedbyaddress'}
            if method not in supported:
                raise WalletError(-32601, 'Method not implemented')
            await self._require_synced()
            if method == 'getblockchaininfo' or method == 'getinfo':
                info = await self.node.call('getInfo', {})
                if any(info['network'].get(k) != v for k,v in self.identity.items()):
                    raise WalletError(-4, 'Node chain identity changed')
                return {'chain': 'main' if self.network.is_mainnet else self.network.name,
                        'blocks': self.tip_height, 'bestblockhash': self.tip_hash,
                        'difficulty': Decimal(compact_to_target(self.network.pow_limit_bits)) / compact_to_target(info['dag']['selected_bits']),
                        'btck_blue_score': info['dag']['max_blue_score'],
                        'btck_wallet_synced': True,
                        'btck_consensus_fingerprint': self.identity['consensus_fingerprint']}
            if method == 'getbalance':
                if len(params) > 2 or (params and params[0] not in ('', '*', None)):
                    raise WalletError(-32602, 'Only aggregate wallet balance ["*", minconf] is supported')
                minimum = integer(params[1]) if len(params) > 1 else self.min_conf
                return coins(sum(o['amount'] for o in self._available(minimum)))
            if method == 'sendtoaddress':
                if not 2 <= len(params) <= 4:
                    raise WalletError(-32602, 'Expected [address, amount, comment, fee_options] and business key')
                return await self._send(params[0], params[1], params[2] if len(params)>2 else '', idempotency_key,
                                        withdrawal_fee(self.fee, params[3] if len(params)>3 else None))
            if method == 'getreceivedbyaddress':
                if not 1 <= len(params) <= 3 or (len(params)>2 and type(params[2]) is not bool):
                    raise WalletError(-32602, 'Expected [address, minconf, include_immature_coinbase]')
                if not self.db.execute('SELECT 1 FROM addresses WHERE address=?', (params[0],)).fetchone():
                    raise WalletError(-5, 'Address does not belong to this wallet')
                minimum = integer(params[1]) if len(params)>1 else self.min_conf
                return coins(sum(r['amount'] for r in self._receives() if r['address']==params[0]
                                 and self._confirmations(r['height'],r['block_hash'])>=minimum
                                 and ((len(params)>2 and params[2] and r['coinbase']) or self._mature_event(r))))
            if method == 'gettransaction':
                if len(params)!=1 or not isinstance(params[0],str):
                    raise WalletError(-32602, 'Expected [txid]')
                row=self.db.execute('SELECT * FROM withdrawals WHERE txid=?',(params[0],)).fetchone()
                receives=[self._receive_detail(r) for r in self._receives() if r['txid']==params[0] and not r['internal']]
                details=([self._send_detail(row)] if row else [])+receives
                if not details:
                    raise WalletError(-5, 'Transaction is not present in the canonical wallet ledger')
                result={'txid':params[0], 'amount':sum((d['amount'] for d in details),Decimal(0)),
                        'confirmations':details[0]['confirmations'], 'details':details,
                        'time': min(d['time'] for d in details),
                        'timereceived': min(d['time'] for d in details)}
                if row:result.update(fee=-coins(row['fee']),btck_transaction=json.loads(row['raw']))
                if result['confirmations']>0 and details[0].get('blockhash'):
                    result.update(blockhash=details[0]['blockhash'],blockheight=details[0]['blockheight'])
                return result
            if method == 'listsinceblock':
                if len(params)>2:
                    raise WalletError(-32602, 'Expected [blockhash, target_confirmations]')
                target=integer(params[1],1) if len(params)>1 else 1
                since=-1
                if params and params[0]:
                    row=self.db.execute('SELECT * FROM blocks WHERE hash=?',(params[0],)).fetchone()
                    if row is None:raise WalletError(-5,'Unknown block hash')
                    since=row['height'] if row['canonical'] else row['removed_fork']-1
                transactions=[self._receive_detail(r)for r in self._receives()if not r['internal'] and r['height']>since]
                transactions.extend(self._send_detail(r)for r in self.db.execute('SELECT * FROM withdrawals')
                                    if r['height'] is None or r['height']>since)
                removed=[json.loads(r['detail'],parse_float=Decimal)for r in self.db.execute('SELECT * FROM removed WHERE height>?',(since,))]
                for detail in removed:
                    for field in ['amount','fee']:
                        if field in detail:detail[field]=Decimal(str(detail[field]))
                last=self.db.execute('SELECT hash FROM blocks WHERE canonical=1 AND height=?',
                                     (max(0,self.tip_height-target+1),)).fetchone()
                return {'transactions':transactions,'removed':removed,'lastblock':last[0] if last else '0'*64}

    def close(self):
        self.synced=False
        if self._current_state is not None:
            self._current_state.close()
            self._current_state = None
        self.store.close()
