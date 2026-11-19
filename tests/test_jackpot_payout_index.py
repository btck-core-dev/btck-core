"""Pool settlement must preserve consensus without traversing unrelated UTXOs."""
import unittest
import copy
import tempfile
from unittest.mock import patch

from node.utxo_set import TrackedUTXODict, UTXOEntry, UTXOSet


def entry(amount=10, height=1, kind='jackpot_pool'):
    return UTXOEntry(amount, '', '', height, kind=kind)


def payout(owner, amount, name='settlement', deposit=0):
    return owner.apply_block(
        name, 100, (bytes(33), bytes(33)), 0, [],
        pool_deposit_sats=deposit, pool_payout_sats=amount,
        vesting_outputs=[{'tranche_index': 0, 'amount_satk': amount,
                          'unlock_block_height': 200}] if amount else [],
    )


class JackpotPayoutIndexTests(unittest.TestCase):
    def test_snapshot_reload_rebuilds_pool_index_for_settlement(self):
        from node.daemon import BTCKDaemon
        from tests.pow_helpers import mine_block
        with tempfile.TemporaryDirectory() as root:
            source = BTCKDaemon(network='simnet', host='127.0.0.1',
                                persistent=True, data_root=root)
            tick = source.dag.blocks[source.dag.genesis_hash].timestamp
            coinbase = (bytes.fromhex('02' + '11' * 32),
                        bytes.fromhex('03' + '22' * 32))
            for i in range(3):
                block = mine_block(source.dag, parents=[source.dag.selected_tip],
                                   timestamp=tick + i + 1, coinbase_output=coinbase)
                self.assertTrue(source.accept_block(block))
            expected = source.dag.state_root()
            sequence, block_hash = source.chain_store.seal_latest_checkpoint(expected)
            source.chain_store.write_snapshot_v2(source.dag, sequence, block_hash, expected)
            restored = BTCKDaemon(network='simnet', host='127.0.0.1',
                                  persistent=True, data_root=root)
            self.assertEqual(restored.chain_store.loaded_snapshot_sequence, sequence)
            pools = list(restored.dag.utxo_set.utxos.jackpot_items())
            first = min(pools, key=lambda item: (item[1].block_height, item[0]))
            def forbidden(*args, **kwargs):
                raise AssertionError('reloaded settlement walked all UTXOs')
            with patch.object(TrackedUTXODict, 'items', forbidden), \
                    patch.object(TrackedUTXODict, '__iter__', forbidden):
                self.assertTrue(payout(restored.dag.utxo_set, first[1].amount_satk)[0])
                restored.dag.utxo_set.revert_block('settlement')
            self.assertEqual(restored.dag.state_root(), expected)

    def test_copied_pool_mapping_does_not_change_the_original(self):
        for duplicate in (copy.copy, copy.deepcopy):
            owner = UTXOSet()
            owner.utxos = {('old', 0): entry()}
            other = duplicate(owner.utxos)
            self.assertEqual(other.total_satk, 10)
            other[('old', 0)] = entry(7, kind='miner')
            self.assertTrue(payout(owner, 10)[0])
            self.assertEqual(other.total_satk, 7)

    def test_settlement_does_not_enumerate_unrelated_history(self):
        class NoHistoryWalk(TrackedUTXODict):
            def __iter__(self):
                raise AssertionError('settlement walked all UTXOs')

            def items(self):
                raise AssertionError('settlement walked all UTXOs')

            def keys(self):
                raise AssertionError('settlement copied all UTXOs')

        owner = UTXOSet()
        owner.utxos = NoHistoryWalk()
        for i in range(100000):
            owner.utxos[(str(i), 0)] = entry(1, kind='miner')
        for i in range(10):
            owner.utxos[('pool-' + str(i), 0)] = entry(height=i)
        before = owner.total_value_sats()
        self.assertTrue(payout(owner, 100)[0])
        self.assertEqual(owner.total_value_sats(), before)
        self.assertEqual(owner.value_by_kind_sats('jackpot_pool'), 0)
        owner.revert_block('settlement')
        self.assertEqual(owner.total_value_sats(), before)
        self.assertEqual(owner.value_by_kind_sats('jackpot_pool'), 100)
        self.assertTrue(payout(owner, 100, 'next')[0])

    def test_height_then_outpoint_order_preserves_partial_pool(self):
        owner = UTXOSet()
        owner.utxos = {('z', 0): entry(height=2), ('b', 0): entry(),
                       ('a', 0): entry()}
        self.assertTrue(payout(owner, 10)[0])
        self.assertNotIn(('a', 0), owner.utxos)
        self.assertIn(('b', 0), owner.utxos)
        self.assertIn(('z', 0), owner.utxos)

    def test_same_block_deposit_is_available_for_settlement(self):
        owner = UTXOSet()
        owner.utxos[('old', 0)] = entry(5)
        self.assertTrue(payout(owner, 15, deposit=10)[0])
        self.assertEqual(owner.total_value_sats(), 15)
        self.assertEqual(owner.value_by_kind_sats('jackpot_pool'), 0)
        owner.revert_block('settlement')
        self.assertEqual(dict(owner.utxos), {('old', 0): entry(5)})

    def test_rejected_settlements_leave_state_and_future_payout_intact(self):
        for amount in (5, 11):
            owner = UTXOSet()
            owner.utxos[('old', 0)] = entry()
            before = dict(owner.utxos)
            self.assertFalse(payout(owner, amount)[0])
            self.assertEqual(dict(owner.utxos), before)
            self.assertEqual(owner.total_value_sats(), 10)
            self.assertTrue(payout(owner, 10)[0])

    def test_replacement_deletion_and_import_do_not_leave_stale_inputs(self):
        owner = UTXOSet()
        owner.utxos = {('old', 0): entry()}
        owner.utxos[('old', 0)] = entry(7, kind='miner')
        owner.utxos.setdefault(('new', 0), entry(20))
        owner.utxos.setdefault(('new', 0), entry(999))
        owner.utxos |= {('last', 0): entry(50)}
        self.assertEqual(owner.utxos.popitem()[0], ('last', 0))
        self.assertTrue(payout(owner, 20)[0])
        self.assertEqual(owner.value_by_kind_sats('miner'), 7)
        self.assertEqual(owner.value_by_kind_sats('jackpot_pool'), 0)

    def test_atomic_commit_failure_restores_pool_inputs(self):
        class FailOnce(TrackedUTXODict):
            fail = True

            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                if key[0].startswith('vesting_') and self.fail:
                    self.fail = False
                    raise RuntimeError('injected commit failure')

        owner = UTXOSet()
        owner.utxos = FailOnce({('old', 0): entry()})
        with self.assertRaisesRegex(RuntimeError, 'injected commit failure'):
            payout(owner, 10)
        self.assertEqual(dict(owner.utxos), {('old', 0): entry()})
        self.assertEqual(owner.total_value_sats(), 10)
        self.assertTrue(payout(owner, 10)[0])

    def test_durable_rollback_restores_settlement_and_allows_reapply(self):
        owner = UTXOSet()
        owner.utxos = {('old', 0): entry()}
        owner.begin_rollback()
        self.assertTrue(payout(owner, 10)[0])
        owner.finish_rollback(rollback=True)
        self.assertEqual(dict(owner.utxos), {('old', 0): entry()})
        self.assertTrue(payout(owner, 10)[0])

    def test_clear_with_and_without_undo_keeps_future_settlement_correct(self):
        for undo in (False, True):
            owner = UTXOSet()
            owner.utxos = {('old', 0): entry()}
            if undo:
                owner.utxos.begin_undo()
            owner.utxos.clear()
            if undo:
                owner.utxos.finish_undo(rollback=True)
                self.assertTrue(payout(owner, 10)[0])
            else:
                self.assertFalse(payout(owner, 10)[0])
                owner.utxos[('new', 0)] = entry()
                self.assertTrue(payout(owner, 10)[0])
