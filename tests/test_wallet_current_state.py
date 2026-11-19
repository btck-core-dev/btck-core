"""Current UTXOs and incremental continuity without rebuilding wallet history."""
import asyncio
import copy
import json
import unittest
from unittest.mock import patch
from pathlib import Path

from tests import test_exchange_wallet_rpc as fixtures
from tests import test_wallet_node_pool as pool_fixtures
Switchable = pool_fixtures.Switchable
from node.rpc_client import InProcessNodeRPCClient, RPCError
from node.rpc_pool import WalletNodePool
from node.wallet_state import WalletStateSnapshots
from node.utxo_set import UTXOEntry
from privacy.wallet_engine import StealthWallet, transaction_to_dict
from exchange_wallet.wallet import ExchangeWallet, WalletError
from exchange_wallet.server import WalletRPCServer


class CurrentStateTests(unittest.IsolatedAsyncioTestCase):
    mine = fixtures.ExchangeWalletTests.mine
    deposit = fixtures.ExchangeWalletTests.deposit
    peer = pool_fixtures.NodePoolTests.peer

    async def asyncSetUp(self):
        await fixtures.ExchangeWalletTests.asyncSetUp(self)
        self.initial = copy.deepcopy(self.node.dag)
        self.peers = []

    async def asyncTearDown(self):
        for peer in self.peers:
            await peer.stop()
        await fixtures.ExchangeWalletTests.asyncTearDown(self)

    def filler(self, count=300):
        unrelated = StealthWallet.generate()
        r, p = fixtures.StealthKeyPair.generate_one_time_stealth_output(unrelated.address)
        for i in range(count):
            point = (f'{i+1:064x}', 0)
            entry = copy.copy(self.faucet_entry)
            entry.amount_satk = 1
            entry.R_ephem_hex, entry.P_onetime_hex = r.hex(), p.hex()
            self.node.dag.utxo_set.utxos[point] = entry
            self.node.dag.utxo_set._block_created_undo[self.node.dag.genesis_hash].append(point)
            self.node.dag.issued_supply_sats += 1

    async def fund(self, *, fill=False):
        if fill:
            self.filler()
        address = await self.wallet.call('getnewaddress', ['customer'])
        await self.deposit(address)
        return address

    async def ready(self, wallet=None):
        wallet = wallet or self.wallet
        for _ in range(30):
            try:
                return await wallet.call('getcurrentbalance')
            except WalletError as error:
                if error.code != -28:
                    raise
        self.fail('Current-state view did not finish bounded scan/catch-up')

    def history_untouched(self, wallet=None):
        wallet = wallet or self.wallet
        self.assertEqual(wallet._cursor(), {'height':0,'hash':''})
        for table in ('blocks', 'outputs', 'events', 'withdrawals', 'reservations'):
            self.assertEqual(wallet.db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0], 0, table)

    async def test_balance_uses_snapshot_and_recent_deltas_without_old_pages(self):
        await self.fund()
        rpc = self.rpc
        height = len(self.node.dag.virtual_blue_order)-1
        calls = []
        class RecentOnly:
            async def call(inner, method, params):
                calls.append((method, copy.deepcopy(params)))
                if method == 'getWalletSyncPage' and params['from_height'] <= height:
                    raise AssertionError('must not scan old history')
                return await rpc.call(method, params)
        self.wallet.node = WalletNodePool([RecentOnly()])
        result = await self.ready()
        self.assertEqual(str(result['balance']), '0.01')
        self.assertFalse(result['history_complete'])
        self.assertTrue(result['state_view_only'])
        self.assertTrue(result['does_not_release_financial_holds'])
        self.assertEqual(result['as_of']['height'], height)
        self.history_untouched()
        self.assertTrue(any(method == 'getWalletStatePage' for method,_ in calls))
        for _method, params in calls:
            self.assertNotIn(self.wallet.store.seed.hex(), json.dumps(params))
            self.assertFalse({'view_priv_scalar','spend_priv_scalar','address'} & set(params))

    async def test_fixed_cut_survives_spend_and_new_outputs_between_pages(self):
        await self.fund(fill=True)
        self.assertFalse(await self.wallet.synchronize_current_state(max_pages=1))
        view = self.wallet._state_view()
        old = dict(view._run())
        snapshot_id = old['snapshot_id']
        sender = StealthWallet(self.wallet.keys[1])
        sender.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        tx = sender.create_and_sign_transfer(StealthWallet.generate().address, 400000, 1000,
                         current_height=len(self.node.dag.virtual_blue_order)-1)
        await self.rpc.call('submitTransaction', {'transaction':transaction_to_dict(tx)})
        await self.mine()
        self.assertIn(snapshot_id, self.node._wallet_state_snapshots.sessions)
        result = await self.ready()
        self.assertEqual(str(result['balance']), '0.00599')
        self.assertEqual(result['as_of']['height'], 2)
        self.assertEqual(view._run()['id'], old['id'])
        self.history_untouched()
        self.assertEqual(self.node.dag.utxo_set.total_value_sats(), self.node.dag.issued_supply_sats)

    async def test_native_long_disconnect_replays_all_incremental_deposits(self):
        address = await self.fund()
        first = await self.ready()
        # Advance native block timestamps at the configured one-second target;
        # an unpaced fixture otherwise increases PoW difficulty exponentially.
        with patch('node.daemon.time',wraps=__import__('time')) as clock:
            clock.time.side_effect = lambda: self.node.dag.blocks[self.node.dag.selected_tip].timestamp+1
            for index in range(1001):
                if index in (12,998):
                    await self.deposit(address)
                else:
                    await self.mine()
        self.assertGreater(len(self.node.dag.virtual_blue_order)-1-first['as_of']['height'],1000)
        other = self.peer('long-gap-backup')
        primary = Switchable(self.rpc)
        primary.down = True
        self.wallet.node = WalletNodePool([primary,pool_fixtures.InProcessNodeRPCClient(other)])
        result = await self.ready()
        self.assertEqual(str(result['balance']),'0.03')
        self.assertEqual(result['as_of']['height'],len(other.dag.virtual_blue_order)-1)
        self.history_untouched()

    async def test_next_deposit_uses_only_incremental_state_update(self):
        address = await self.fund()
        await self.ready()
        rpc = self.rpc
        snapshot_calls = []
        class Track:
            async def call(inner, method, params):
                if method == 'getWalletStatePage':
                    snapshot_calls.append(method)
                return await rpc.call(method, params)
        self.wallet.node = Track()
        await self.deposit(address, 2000000)
        self.assertEqual(str((await self.ready())['balance']), '0.03')
        self.assertEqual(snapshot_calls, [])
        self.history_untouched()

    async def test_partial_scan_resumes_after_wallet_process_reopen(self):
        await self.fund(fill=True)
        self.assertFalse(await self.wallet.synchronize_current_state(max_pages=1))
        before = dict(self.wallet._state_view()._run())
        self.wallet.close()
        self.wallet = ExchangeWallet(self.path, fixtures.PASSWORD, self.rpc, network='simnet', min_confirmations=1)
        result = await self.ready()
        self.assertEqual(str(result['balance']), '0.01')
        self.assertEqual(self.wallet._state_view()._run()['id'], before['id'])
        self.history_untouched()

    async def test_lost_node_restarts_partial_snapshot_on_alternative_without_mixing(self):
        await self.fund(fill=True)
        other = self.peer('state-backup')
        a, b = Switchable(self.rpc), Switchable(InProcessNodeRPCClient(other))
        self.wallet.node = WalletNodePool([a,b])
        self.assertFalse(await self.wallet.synchronize_current_state(max_pages=1))
        old = dict(self.wallet._state_view()._run())
        a.down = True
        self.assertFalse(await self.wallet.synchronize_current_state(max_pages=1))
        self.assertEqual(self.wallet._state_view()._run()['status'], 'invalidated')
        result = await self.ready()
        self.assertEqual(str(result['balance']), '0.01')
        self.assertGreater(self.wallet._state_view()._run()['id'], old['id'])
        self.assertEqual(self.wallet._state_view().db.execute('SELECT position FROM runs WHERE id=?',(old['id'],)).fetchone()[0], old['position'])
        self.history_untouched()

    async def test_failover_cannot_regress_beyond_the_state_views_accepted_position(self):
        await self.fund()
        stale = self.peer('behind-state',current=False)
        a, b = Switchable(self.rpc), Switchable(InProcessNodeRPCClient(stale))
        self.wallet.node = WalletNodePool([a,b])
        self.assertEqual(str((await self.ready())['balance']),'0.01')
        before = dict(self.wallet._state_view()._run())
        self.history_untouched()
        a.down = True
        with self.assertRaises(RPCError):
            await self.wallet.call('getcurrentbalance')
        self.assertNotIn('getWalletStatePage',b.calls)
        self.assertEqual(dict(self.wallet._state_view()._run()),before)
        self.history_untouched()

    async def test_safe_mode_hold_does_not_invalidate_the_last_accepted_view(self):
        await self.fund()
        await self.ready()
        before = dict(self.wallet._state_view()._run())
        rpc = self.rpc
        class Unsafe:
            async def call(inner, method, params):
                value = await rpc.call(method,params)
                if method == 'getInfo':
                    value['safeguards']['safe_mode'] = True
                return value
        self.wallet.node = Unsafe()
        with self.assertRaises(WalletError) as error:
            await self.wallet.call('getcurrentbalance')
        self.assertEqual(error.exception.code,-28)
        self.assertEqual(dict(self.wallet._state_view()._run()),before)
        self.history_untouched()

    async def test_reorg_retains_old_view_and_rescans_without_touching_history(self):
        await self.fund()
        await self.ready()
        view = self.wallet._state_view()
        old_id = view._run()['id']
        fixtures.ExchangeWalletTests.rewind(self)
        with self.assertRaises(WalletError):
            await self.wallet.call('getcurrentbalance')
        self.assertEqual(str((await self.ready())['balance']), '0')
        self.assertGreater(view._run()['id'], old_id)
        self.assertEqual(view.db.execute('SELECT COUNT(*) FROM outputs WHERE run_id=?',(old_id,)).fetchone()[0], 1)
        self.history_untouched()

    async def test_snapshot_retries_are_idempotent_and_capacity_is_bounded(self):
        await self.fund()
        params = {'request_id':'first','offset':0,'limit':1}
        first = await self.rpc.call('getWalletStatePage',params)
        self.assertEqual(first, await self.rpc.call('getWalletStatePage',params))
        second = await self.rpc.call('getWalletStatePage',{'request_id':'second','limit':1})
        with self.assertRaisesRegex(RPCError,'capacity'):
            await self.rpc.call('getWalletStatePage',{'request_id':'third','limit':1})
        await self.rpc.call('releaseWalletStateSnapshot', {'snapshot_id':first['snapshot_id']})
        third = await self.rpc.call('getWalletStatePage',{'request_id':'third','limit':1})
        self.assertNotEqual(second['snapshot_id'],third['snapshot_id'])
        self.assertEqual(len(self.node._wallet_state_snapshots.sessions),2)

    async def test_snapshot_before_image_exhaustion_does_not_reject_a_valid_payment_block(self):
        address = await self.wallet.call('getnewaddress')
        first = await self.rpc.call('getWalletStatePage',{'request_id':'budget','limit':1})
        self.node._wallet_state_snapshots.max_before_images = 0
        await self.deposit(address)
        with self.assertRaisesRegex(RPCError,'unavailable'):
            await self.rpc.call('getWalletStatePage',{'snapshot_id':first['snapshot_id'],'offset':0,'limit':1})
        self.assertEqual(self.node.dag.utxo_set.total_value_sats(), self.node.dag.issued_supply_sats)

    async def test_broken_auxiliary_observer_cannot_reject_valid_block(self):
        first = await self.rpc.call('getWalletStatePage',{'request_id':'observer','limit':1})
        def broken(point, previous):
            raise RuntimeError('injected auxiliary failure')
        self.node.dag.utxo_set.utxos._snapshot_observer = broken
        await self.mine()
        with self.assertRaisesRegex(RPCError,'unavailable'):
            await self.rpc.call('getWalletStatePage',{'snapshot_id':first['snapshot_id'],'offset':0})
        self.assertEqual(self.node.dag.utxo_set.total_value_sats(), self.node.dag.issued_supply_sats)

    async def test_undo_transaction_preserves_frozen_snapshot(self):
        first = await self.rpc.call('getWalletStatePage',{'request_id':'undo','limit':1})
        entries = self.node.dag.utxo_set.utxos
        point = ('ab'*32,0)
        original = entries[point]
        entries.begin_undo()
        entries.pop(point)
        entries[('cd'*32,0)] = copy.copy(original)
        entries.finish_undo(rollback=True)
        retry = await self.rpc.call('getWalletStatePage',{'snapshot_id':first['snapshot_id'],'offset':0,'limit':1})
        self.assertEqual(first['outputs'],retry['outputs'])
        self.assertEqual(entries.total_satk,self.node.dag.issued_supply_sats)

    async def test_state_page_refuses_identity_or_secret_parameters(self):
        for params in ({'request_id':'a','address':'private'}, {'request_id':'a','view_priv_scalar':1},
                       {'request_id':'a','spend_priv_scalar':1}, {'request_id':'a','limit':True},
                       {'request_id':'a','offset':-1}, {'request_id':'a','minimum_height':100}):
            with self.assertRaises(RPCError):
                await self.rpc.call('getWalletStatePage',params)

    async def test_snapshot_map_replacement_requires_new_session(self):
        first = await self.rpc.call('getWalletStatePage',{'request_id':'map','limit':1})
        self.node.dag.utxo_set.utxos = dict(self.node.dag.utxo_set.utxos)
        with self.assertRaisesRegex(RPCError,'unavailable'):
            await self.rpc.call('getWalletStatePage',{'snapshot_id':first['snapshot_id'],'offset':0})

    async def test_node_state_scan_does_not_walk_historical_output_undo(self):
        await self.fund()
        class NoHistory(dict):
            def get(inner, *args):
                raise AssertionError('state scan must not walk historical outputs')
        self.node.dag.utxo_set._block_created_undo = NoHistory(self.node.dag.utxo_set._block_created_undo)
        self.assertEqual(str((await self.ready())['balance']), '0.01')
        self.history_untouched()

    async def test_reservations_and_reconciliation_holds_survive_state_balance_query(self):
        await self.fund()
        owned = next((point,entry) for point,entry in self.node.dag.utxo_set.utxos.items()
                     if entry.R_ephem_hex and self.wallet._owner({'R_ephem_hex':entry.R_ephem_hex,'P_onetime_hex':entry.P_onetime_hex}) == 1)
        self.wallet.db.execute('INSERT INTO reservations VALUES(?,?,?)', (*owned[0],'held-business'))
        self.wallet.store.set_meta('spend_hold',{'reason':'unreconciled-lab-intent'})
        result = await self.ready()
        self.assertEqual(str(result['confirmed_owned']), '0.01')
        self.assertEqual(str(result['balance']), '0')
        self.assertEqual(self.wallet.store.meta('spend_hold'),{'reason':'unreconciled-lab-intent'})
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM reservations').fetchone()[0],1)

    async def test_state_only_background_polling_does_not_run_full_history_scan(self):
        await self.fund()
        server = WalletRPCServer(self.wallet,fixtures.TOKEN,port=0,poll_mode='current-state')
        await server.start()
        try:
            for _ in range(200):
                if self.wallet._current_state is not None and self.wallet._current_state.status()['status'] == 'complete':
                    break
                await asyncio.sleep(0.01)
            else:
                self.fail('State-only background poll did not complete')
            self.history_untouched()
        finally:
            await server.stop()

    async def test_new_address_set_rebuilds_a_separate_retained_generation(self):
        await self.fund()
        await self.ready()
        view = self.wallet._state_view()
        old_id = view._run()['id']
        await self.wallet.call('getnewaddress',['second-customer'])
        self.assertEqual(str((await self.ready())['balance']), '0.01')
        self.assertGreater(view._run()['id'],old_id)
        self.assertEqual(view.db.execute('SELECT COUNT(*) FROM outputs WHERE run_id=?',(old_id,)).fetchone()[0],1)

    async def test_expired_partial_snapshot_restarts_without_deleting_old_progress(self):
        await self.fund(fill=True)
        await self.wallet.synchronize_current_state(max_pages=1)
        view = self.wallet._state_view()
        old = dict(view._run())
        manager = self.node._wallet_state_snapshots
        manager.sessions[old['snapshot_id']]['accessed'] -= manager.idle_seconds+1
        self.assertFalse(await self.wallet.synchronize_current_state(max_pages=1))
        self.assertEqual(str((await self.ready())['balance']), '0.01')
        self.assertEqual(view.db.execute('SELECT position FROM runs WHERE id=?',(old['id'],)).fetchone()[0],old['position'])

    async def test_current_balance_respects_confirmation_policy(self):
        await self.fund()
        self.assertEqual(str((await self.ready())['balance']), '0.01')
        self.assertEqual(str((await self.wallet.call('getcurrentbalance',[2]))['balance']), '0')

    async def test_native_backup_can_rebuild_state_but_cannot_resume_withdrawals(self):
        await self.fund()
        await self.wallet.call('backupwallet',['state-backup.db'])
        restored = ExchangeWallet(self.path.parent/'backups/state-backup.db',fixtures.PASSWORD,self.rpc,
                                  network='simnet',min_confirmations=1)
        try:
            self.assertEqual(str((await self.ready(restored))['balance']),'0.01')
            self.assertTrue(restored.recovery_held())
            with self.assertRaises(WalletError):
                await restored.call('sendtoaddress',[StealthWallet.generate().address,'0.004'],idempotency_key='still-held')
        finally:
            restored.close()

    async def test_http_state_snapshot_requires_configured_node_credentials(self):
        from node.rpc_client import HTTPNodeRPCClient
        token = 'state-node-test-only-token-at-least-32-characters'
        self.node.rpc_token = token
        await self.node.start()
        url = 'http://127.0.0.1:'+str(self.node.server.sockets[0].getsockname()[1])+'/rpc'
        try:
            with self.assertRaises(RPCError):
                await HTTPNodeRPCClient(url).call('getWalletStatePage',{'request_id':'auth','limit':1})
            page = await HTTPNodeRPCClient(url,token).call('getWalletStatePage',{'request_id':'auth','limit':1})
            self.assertEqual(page['network'],self.wallet.identity)
        finally:
            await self.node.stop()

    async def test_malformed_snapshot_is_not_credited_or_used_for_history(self):
        await self.fund()
        rpc = self.rpc
        class Bad:
            async def call(inner, method, params):
                value = await rpc.call(method,params)
                if method == 'getWalletStatePage':
                    value['anchor']['hash'] = 'x'*64
                return value
        self.wallet.node = Bad()
        with self.assertRaises(WalletError):
            await self.wallet.call('getcurrentbalance')
        self.history_untouched()
        self.assertEqual(self.wallet._state_view()._run()['status'],'invalidated')

    async def test_snapshot_start_can_skip_legacy_node_without_state_api(self):
        await self.fund()
        rpc = self.rpc
        class LegacyState:
            async def call(inner, method, params):
                if method == 'getWalletStatePage':
                    raise RPCError('Method not found', code=-32601)
                return await rpc.call(method, params)
        self.wallet.node = WalletNodePool([LegacyState(), self.rpc])
        self.assertEqual(str((await self.ready())['balance']),'0.01')
        self.assertEqual(self.wallet.node.wallet_backend_status()['active_index'],1)
        self.history_untouched()

    async def test_legacy_anchor_probe_only_falls_back_on_explicit_method_not_found(self):
        rpc = self.rpc
        calls = []
        class LegacyAnchor:
            async def call(inner, method, params):
                calls.append(method)
                if method == 'getWalletChainAnchor':
                    raise RPCError('Method not found', code=-32601)
                return await rpc.call(method, params)
        pool = WalletNodePool([LegacyAnchor()])
        pool.bind_wallet_anchor(self.wallet.identity,self.wallet._cursor())
        await pool.call('getInfo')
        self.assertIn('getWalletSyncPage',calls)
        calls.clear()
        class WrongAnchor:
            async def call(inner, method, params):
                calls.append(method)
                value = await rpc.call(method,params)
                if method == 'getWalletChainAnchor':
                    value['hash'] = 'ff'*32
                return value
        pool = WalletNodePool([WrongAnchor(),rpc])
        pool.bind_wallet_anchor(self.wallet.identity,self.wallet._cursor())
        await pool.call('getInfo')
        self.assertNotIn('getWalletSyncPage',calls)
        self.assertEqual(pool.wallet_backend_status()['active_index'],1)

    async def test_cache_symlink_is_rejected_without_changing_the_target(self):
        target = self.path.parent/'protected'
        target.write_text('preserved'); target.chmod(0o600)
        Path(str(self.path)+'.state.sqlite3').symlink_to(target)
        with self.assertRaises((ValueError,OSError)):
            await self.wallet.call('getcurrentbalance')
        self.assertEqual(target.read_text(),'preserved')
