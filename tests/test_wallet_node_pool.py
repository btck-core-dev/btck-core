"""Native non-value wallet failover: data nodes change, signing intent does not."""
import asyncio
import copy
import json
import time
import unittest
from unittest.mock import patch

from tests import test_exchange_wallet_rpc as fixtures
from node.daemon import BTCKDaemon
from node.utxo_set import TrackedUTXODict
from node.rpc_client import InProcessNodeRPCClient, HTTPNodeRPCClient, RPCError, RPCTransportError
from node.rpc_pool import WalletNodePool
from exchange_wallet.wallet import WalletError
from exchange_wallet.server import configured_node_pool
from privacy.wallet_engine import StealthWallet, transaction_to_dict


class Switchable:
    def __init__(self, rpc):
        self.rpc = rpc
        self.down = False
        self.calls = []
        self.lose_submission_reply = False
        self.submitted = []
        self.reject_business = False

    async def call(self, method, params):
        self.calls.append(method)
        if self.down:
            raise RPCTransportError('isolated link down')
        if self.reject_business and method == 'getTransaction':
            raise RPCError('transaction business rejection')
        result = await self.rpc.call(method, params)
        if method == 'submitTransaction':
            self.submitted.append(copy.deepcopy(params))
            if self.lose_submission_reply:
                self.down = True
                raise RPCTransportError('isolated lost reply after native admission')
        return result


class NodePoolTests(unittest.IsolatedAsyncioTestCase):
    mine = fixtures.ExchangeWalletTests.mine
    deposit = fixtures.ExchangeWalletTests.deposit

    async def asyncSetUp(self):
        await fixtures.ExchangeWalletTests.asyncSetUp(self)
        self.initial = copy.deepcopy(self.node.dag)
        self.peers = []

    async def asyncTearDown(self):
        for peer in self.peers:
            await peer.stop()
        await self.node.stop()
        await fixtures.ExchangeWalletTests.asyncTearDown(self)

    def peer(self, name, *, current=True):
        node = BTCKDaemon(network='simnet', host='127.0.0.1', port=0, p2p_port=0,
                          seed_peers=[], data_root=str(self.path.parent/name))
        node.dag = copy.deepcopy(self.node.dag if current else self.initial)
        # Rebuild tracked-map caches from fixture entries; deepcopy of a dict
        # subclass can otherwise copy and then increment cached totals twice.
        node.dag.utxo_set.utxos = TrackedUTXODict(node.dag.utxo_set.utxos.items())
        self.assertEqual(node.dag.utxo_set.total_value_sats(), node.dag.issued_supply_sats)
        node.p2p.dag = node.dag
        self.peers.append(node)
        return node

    def use_pool(self, clients, **kwargs):
        pool = WalletNodePool(clients, **kwargs)
        self.wallet.node = pool
        self.wallet._bind_node_anchor()
        return pool

    async def fund(self):
        address = await self.wallet.call('getnewaddress', ['customer'])
        await self.deposit(address)
        return address

    async def test_real_http_node_stop_switches_and_retains_deposit_ledger(self):
        address = await self.fund()
        other = self.peer('backup')
        await self.node.start()
        await other.start()
        clients = [HTTPNodeRPCClient('http://127.0.0.1:'+str(n.server.sockets[0].getsockname()[1])+'/rpc')
                   for n in (self.node, other)]
        pool = self.use_pool(clients)
        self.assertEqual(str(await self.wallet.call('getbalance')), '0.01')
        count = self.wallet.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        cursor = self.wallet._cursor()
        await self.node.stop()
        self.assertEqual(str(await self.wallet.call('getbalance')), '0.01')
        self.assertEqual(pool.wallet_backend_status()['active_index'], 1)
        self.assertEqual(pool.wallet_backend_status()['switches'], 1)
        self.assertEqual(cursor, self.wallet._cursor())
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], count)
        self.assertEqual(str(await self.wallet.call('getreceivedbyaddress', [address])), '0.01')

    async def test_lost_reply_retries_exact_signature_and_pays_only_once(self):
        await self.fund()
        other = self.peer('backup')
        a = Switchable(self.rpc)
        b = Switchable(InProcessNodeRPCClient(other))
        pool = self.use_pool([a, b])
        await self.wallet.call('getbalance')
        a.lose_submission_reply = True
        recipient = StealthWallet.generate()
        txid = await self.wallet.call('sendtoaddress', [recipient.address, '0.004'], idempotency_key='same-payment')
        self.assertEqual(a.submitted, b.submitted)
        self.assertEqual(a.submitted[0]['transaction']['txid'], txid)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0], 1)
        with patch('exchange_wallet.wallet.schnorr_sign', side_effect=AssertionError('must not sign again')):
            self.assertEqual(await self.wallet.call('sendtoaddress', [recipient.address, '0.004'],
                                                 idempotency_key='same-payment'), txid)
        self.assertEqual(pool.wallet_backend_status()['active_index'], 1)
        await self.mine(other)
        self.assertEqual((await self.wallet.call('gettransaction', [txid]))['confirmations'], 1)
        recipient.scan_chain_outputs((await InProcessNodeRPCClient(other).call('getUTXOSet'))['outputs'])
        self.assertEqual(recipient.get_balance_satk(), 400000)
        self.assertEqual(other.dag.utxo_set.total_value_sats(), other.dag.issued_supply_sats)

    async def test_stale_and_divergent_backends_are_skipped_without_rollback(self):
        await self.fund()
        good = self.peer('good')
        stale = self.peer('stale', current=False)
        fork = self.peer('fork', current=False)
        await self.mine(fork)
        a = Switchable(self.rpc)
        pool = self.use_pool([a, InProcessNodeRPCClient(stale), InProcessNodeRPCClient(fork),
                              InProcessNodeRPCClient(good)])
        await self.wallet.call('getbalance')
        cursor = self.wallet._cursor()
        a.down = True
        self.assertEqual(str(await self.wallet.call('getbalance')), '0.01')
        self.assertEqual(self.wallet._cursor(), cursor)
        self.assertEqual(pool.wallet_backend_status()['rejected_backends'], 2)
        self.assertEqual(pool.wallet_backend_status()['active_index'], 3)

    async def test_foreign_identity_is_rejected_before_requesting_wallet_data(self):
        rpc = self.rpc
        class Foreign:
            calls = []
            async def call(inner, method, params):
                inner.calls.append(method)
                result = await rpc.call(method, params)
                if method == 'getInfo':
                    result['network']['chain_id'] = 'not-the-wallet-chain'
                return result
        bad = Foreign()
        pool = self.use_pool([bad, self.rpc])
        await self.wallet.call('getbalance')
        self.assertEqual(bad.calls, ['getInfo'])
        self.assertEqual(pool.wallet_backend_status()['active_index'], 1)

    async def test_business_rejection_is_not_retried_against_another_node(self):
        a = Switchable(self.rpc)
        b = Switchable(self.rpc)
        pool = self.use_pool([a, b])
        await pool.call('getInfo')
        a.reject_business = True
        with self.assertRaisesRegex(RPCError, 'business rejection'):
            await pool.call('getTransaction', {'txid':'ab'*32})
        self.assertEqual(b.calls, [])
        self.assertEqual(pool.wallet_backend_status()['active_index'], 0)

    async def test_all_links_down_hold_balance_and_preserve_private_state(self):
        await self.fund()
        a, b = Switchable(self.rpc), Switchable(self.rpc)
        pool = self.use_pool([a, b])
        await self.wallet.call('getbalance')
        before = {t:[tuple(r) for r in self.wallet.db.execute('SELECT * FROM '+t)]
                  for t in ('addresses', 'outputs', 'withdrawals', 'reservations')}
        a.down = b.down = True
        with self.assertRaises(RPCError):
            await self.wallet.call('getbalance')
        for table, rows in before.items():
            self.assertEqual([tuple(r) for r in self.wallet.db.execute('SELECT * FROM '+table)], rows)
        self.assertFalse(self.wallet.synced)
        self.assertIsNone(pool.wallet_backend_status()['active_index'])

    async def test_total_outage_after_admission_preserves_unknown_intent_then_resumes(self):
        await self.fund()
        other = self.peer('outage-backup')
        a = Switchable(self.rpc)
        b = Switchable(InProcessNodeRPCClient(other))
        pool = self.use_pool([a, b])
        await self.wallet.call('getbalance')
        a.lose_submission_reply = True
        b.down = True
        recipient = StealthWallet.generate().address
        with self.assertRaises(WalletError):
            await self.wallet.call('sendtoaddress', [recipient, '0.004'], idempotency_key='outage-payment')
        row = dict(self.wallet.db.execute('SELECT * FROM withdrawals').fetchone())
        self.assertEqual(row['state'], 'unknown')
        reservations = [tuple(r) for r in self.wallet.db.execute('SELECT * FROM reservations')]
        self.assertTrue(reservations)
        b.down = False
        with patch('exchange_wallet.wallet.schnorr_sign', side_effect=AssertionError('must reuse raw intent')):
            txid = await self.wallet.call('sendtoaddress', [recipient, '0.004'], idempotency_key='outage-payment')
        self.assertEqual(row['txid'], txid)
        self.assertEqual(json.loads(row['raw']), b.submitted[0]['transaction'])
        self.assertEqual([tuple(r) for r in self.wallet.db.execute('SELECT * FROM reservations')], reservations)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0], 1)

    async def test_wallet_restart_with_primary_absent_retains_addresses_and_receipts(self):
        from exchange_wallet.wallet import ExchangeWallet
        address = await self.fund()
        other = self.peer('restart-backup')
        a, b = Switchable(self.rpc), Switchable(InProcessNodeRPCClient(other))
        self.use_pool([a, b])
        await self.wallet.call('getbalance')
        cursor = self.wallet._cursor()
        self.wallet.close()
        a.down = True
        self.wallet = ExchangeWallet(self.path, fixtures.PASSWORD, WalletNodePool([a, b]),
                                     network='simnet', min_confirmations=1)
        self.assertEqual(str(await self.wallet.call('getbalance')), '0.01')
        self.assertEqual(cursor, self.wallet._cursor())
        self.assertEqual(str(await self.wallet.call('getreceivedbyaddress', [address])), '0.01')
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0], 2)

    async def test_native_backup_can_read_on_another_node_but_cannot_unlock_spending(self):
        from exchange_wallet.wallet import ExchangeWallet
        await self.fund()
        other = self.peer('restore-backup')
        self.use_pool([self.rpc])
        await self.wallet.call('getbalance')
        await self.wallet.call('backupwallet', ['restore.db'])
        down = Switchable(self.rpc)
        down.down = True
        restored = ExchangeWallet(self.path.parent/'backups/restore.db', fixtures.PASSWORD,
                                  WalletNodePool([down, InProcessNodeRPCClient(other)]),
                                  network='simnet', min_confirmations=1)
        try:
            self.assertEqual(str(await restored.call('getbalance')), '0.01')
            self.assertTrue((await restored.call('getwalletinfo'))['backup_restore_reconciliation_required'])
            with self.assertRaises(WalletError):
                await restored.call('sendtoaddress', [StealthWallet.generate().address, '0.004'],
                                    idempotency_key='not-reconciled')
        finally:
            restored.close()
        self.assertEqual(other.mempool, {})

    async def test_active_node_reorg_uses_existing_rollback_without_peer_switch(self):
        await self.fund()
        old = self.peer('old-view')
        pool = self.use_pool([self.rpc, InProcessNodeRPCClient(old)])
        await self.wallet.call('getbalance')
        # Native fixture rewinds to the common genesis. The active node's stale
        # cursor error must reach wallet rollback, not switch to the stale peer.
        fixtures.ExchangeWalletTests.rewind(self)
        self.assertEqual(await self.wallet.call('getbalance'), 0)
        self.assertEqual(pool.wallet_backend_status()['active_index'], 0)
        self.assertEqual(pool.wallet_backend_status()['switches'], 0)
        self.assertTrue((await self.wallet.call('listsinceblock'))['removed'])

    async def test_slow_node_does_not_consume_the_entire_failover_deadline(self):
        class Slow:
            async def call(inner, method, params):
                await asyncio.sleep(5)
        pool = self.use_pool([Slow(), self.rpc], timeout_seconds=0.4)
        start = time.monotonic()
        await pool.call('getInfo')
        self.assertLess(time.monotonic()-start, 0.4)
        self.assertEqual(pool.wallet_backend_status()['active_index'], 1)

    async def test_pool_refuses_unbound_use_and_arbitrary_mutations(self):
        pool = WalletNodePool([self.rpc])
        with self.assertRaises(RPCError):
            await pool.call('getInfo')
        pool.bind_wallet_anchor(self.wallet.identity, self.wallet._cursor())
        with self.assertRaises(RPCError):
            await pool.call('submitBlock', {})
        with self.assertRaises((RPCError, ValueError, KeyError)):
            await pool.call('submitTransaction', {'transaction':{'txid':'a'*64}})
        self.assertEqual(self.node.mempool, {})

    async def test_http_unavailable_can_fail_over_but_auth_error_is_not_transport(self):
        status = 503
        async def handler(reader, writer):
            try:
                headers = await reader.readuntil(b'\r\n\r\n')
                size = next(int(line.split(b':', 1)[1]) for line in headers.split(b'\r\n')
                            if line.lower().startswith(b'content-length:'))
                await reader.readexactly(size)
                writer.write(('HTTP/1.1 '+str(status)+' Response\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}').encode())
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(handler, '127.0.0.1', 0)
        client = HTTPNodeRPCClient('http://127.0.0.1:'+str(server.sockets[0].getsockname()[1])+'/rpc')
        try:
            pool = self.use_pool([client, self.rpc])
            await pool.call('getInfo')
            self.assertEqual(pool.wallet_backend_status()['active_index'], 1)
            status = 401
            with self.assertRaises(RPCError) as error:
                await client.call('getInfo')
            self.assertNotIsInstance(error.exception, RPCTransportError)
        finally:
            server.close()
            await server.wait_closed()

    async def test_status_contains_no_endpoint_or_credentials(self):
        pool = self.use_pool([HTTPNodeRPCClient('http://127.0.0.1:19399/private', 'private-token-value')])
        status = json.dumps(pool.wallet_backend_status())
        for secret in ('127.0.0.1', '19399', '/private', 'private-token-value'):
            self.assertNotIn(secret, status)

    def test_explicit_backend_configuration_does_not_share_credentials(self):
        one = self.path.parent/'one'
        two = self.path.parent/'two'
        one.write_text('first-private-token-value'); one.chmod(0o600)
        two.write_text('second-private-token-value'); two.chmod(0o600)
        pool = configured_node_pool(['http://127.0.0.1:19398/rpc','http://127.0.0.1:19399/rpc'], [str(one), str(two)])
        self.assertEqual([c.token for c in pool.clients], ['first-private-token-value','second-private-token-value'])
        for urls, files in [(['http://127.0.0.1:1/rpc']*2, []),
                            (['http://192.0.2.1:1/rpc'], []),
                            (['http://user:secret@127.0.0.1:1/rpc'], []),
                            (['http://127.0.0.1:1/rpc?secret=value'], []),
                            (['http://127.0.0.1:1/rpc','http://127.0.0.1:2/rpc'], [str(one)])]:
            with self.assertRaises(ValueError):
                configured_node_pool(urls, files)
