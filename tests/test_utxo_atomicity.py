"""Atomic selected-chain UTXO and reorganization regression tests."""

import copy
import os
import sys
import unittest


sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from node.blockdag import BlockDAG
from node.utxo_set import UTXOEntry, UTXOSet, TrackedUTXODict
from privacy.stealth_address import StealthKeyPair, _G, _point_mul, _pubkey_to_bytes
from privacy.wallet_engine import StealthTransaction, StealthWallet, TxInput, TxOutput, schnorr_sign
from tests.pow_helpers import mine_block


COINBASE_A = (bytes.fromhex("02" + "11" * 32), bytes.fromhex("03" + "22" * 32))
COINBASE_B = (bytes.fromhex("02" + "33" * 32), bytes.fromhex("03" + "44" * 32))


def make_two_conflicting_transactions():
    owner = StealthWallet.generate("owner")
    recipient_a = StealthWallet.generate("recipient-a")
    recipient_b = StealthWallet.generate("recipient-b")
    prev_txid = "ab" * 32
    amount = 1_000_000
    r_point, p_point = StealthKeyPair.generate_one_time_stealth_output(owner.address)
    owner.scan_chain_outputs([{
        "txid": prev_txid,
        "vout": 0,
        "amount_satk": amount,
        "R_ephem_hex": r_point.hex(),
        "P_onetime_hex": p_point.hex(),
        "height": 1,
    }])
    tx_a = owner.create_and_sign_transfer(recipient_a.address, 500_000, fee_satk=1_000)
    owner.utxos[0].spent = False
    tx_b = owner.create_and_sign_transfer(recipient_b.address, 400_000, fee_satk=1_000)
    entry = UTXOEntry(
        amount_satk=amount,
        P_onetime_hex=p_point.hex(),
        R_ephem_hex=r_point.hex(),
        block_height=1,
        is_coinbase=False,
    )
    return (prev_txid, 0), entry, tx_a, tx_b


class TestUTXOAtomicity(unittest.TestCase):
    def transaction_fixture_without_history_iteration(self):
        class NoHistoryWalk(TrackedUTXODict):
            def __iter__(self):
                raise AssertionError('ordinary transfer enumerated lifetime UTXOs')

            def keys(self):
                raise AssertionError('ordinary transfer copied lifetime UTXOs')

            def items(self):
                raise AssertionError('ordinary transfer enumerated lifetime UTXOs')

        utxos = UTXOSet()
        outpoint, entry, tx, _ = make_two_conflicting_transactions()
        utxos._utxos = NoHistoryWalk({outpoint: entry})
        return utxos, outpoint, entry, tx

    def test_nonempty_preview_apply_and_revert_never_copy_history(self):
        utxos, outpoint, entry, tx = self.transaction_fixture_without_history_iteration()
        mapping = utxos.utxos
        self.assertEqual(utxos.preview_block_fees([tx], 10), 1000)
        self.assertIs(utxos.get_utxo(*outpoint), entry)
        applied, error = utxos.apply_block('de' * 32, 10, COINBASE_A, 123, [tx])
        self.assertTrue(applied, error)
        self.assertIs(utxos.utxos, mapping)
        self.assertEqual(utxos.total_value_sats(), entry.amount_satk + 123)
        utxos.revert_block('de' * 32)
        self.assertIs(utxos.get_utxo(*outpoint), entry)
        self.assertEqual(utxos.total_value_sats(), entry.amount_satk)

    def test_late_fee_failure_discards_only_staged_changes(self):
        utxos, outpoint, entry, tx = self.transaction_fixture_without_history_iteration()
        applied, error = utxos.apply_block(
            'df' * 32, 10, COINBASE_A, 123, [tx], expected_miner_fee_sats=1001)
        self.assertFalse(applied)
        self.assertIn('fee split', error)
        self.assertIs(utxos.get_utxo(*outpoint), entry)
        self.assertFalse(utxos.has_utxo(tx.txid, 0))
        self.assertEqual(utxos.total_value_sats(), entry.amount_satk)

    def test_nonempty_delta_respects_outer_durable_commit_rollback(self):
        utxos, outpoint, entry, tx = self.transaction_fixture_without_history_iteration()
        mapping = utxos.utxos
        utxos.begin_rollback()
        applied, error = utxos.apply_block('e0' * 32, 10, COINBASE_A, 123, [tx])
        self.assertTrue(applied, error)
        utxos.finish_rollback(rollback=True)
        self.assertIs(utxos.utxos, mapping)
        self.assertIs(utxos.get_utxo(*outpoint), entry)
        self.assertEqual(utxos.total_value_sats(), entry.amount_satk)
        self.assertEqual(utxos.get_block_accepted_txids('e0' * 32), [])

    def test_partial_delta_commit_failure_restores_touched_outpoints(self):
        utxos = UTXOSet()
        outpoint, entry, tx, _ = make_two_conflicting_transactions()
        class FailOnce(TrackedUTXODict):
            armed = False

            def __setitem__(self, key, value):
                if self.armed and key == ('cb_' + 'e1' * 32, 0):
                    self.armed = False
                    raise OSError('injected delta write failure')
                super().__setitem__(key, value)

        utxos._utxos = FailOnce({outpoint: entry})
        utxos.utxos.armed = True
        with self.assertRaisesRegex(OSError, 'injected delta'):
            utxos.apply_block('e1' * 32, 10, COINBASE_A, 123, [tx])
        self.assertEqual(dict(utxos.utxos), {outpoint: entry})
        self.assertEqual(utxos.total_value_sats(), entry.amount_satk)
        self.assertEqual(utxos._block_created_undo, {})

    def test_empty_mining_block_updates_utxos_in_place(self):
        utxos = UTXOSet()
        mapping_id = id(utxos.utxos)
        applied, error = utxos.apply_block(
            block_hash="ab" * 32,
            block_height=1,
            coinbase_output=(bytes.fromhex("02" + "11" * 32), bytes.fromhex("03" + "22" * 32)),
            reward_sats=100,
            transactions=[],
            eco_output=(20, bytes.fromhex("02" + "33" * 32), bytes.fromhex("03" + "44" * 32)),
            pool_deposit_sats=30,
        )
        self.assertTrue(applied, error)
        self.assertEqual(id(utxos.utxos), mapping_id)
        self.assertEqual(utxos.total_value_sats(), 150)
        self.assertEqual(utxos.value_by_kind_sats("jackpot_pool"), 30)

    def test_cross_transaction_double_spend_leaves_no_partial_state(self):
        utxos = UTXOSet()
        outpoint, entry, tx_a, tx_b = make_two_conflicting_transactions()
        utxos.utxos[outpoint] = entry
        before = copy.deepcopy(utxos.utxos)

        applied, error = utxos.apply_block(
            block_hash="ff" * 32,
            block_height=10,
            coinbase_output=COINBASE_A,
            reward_sats=123,
            transactions=[tx_a, tx_b],
        )

        self.assertFalse(applied)
        self.assertIn("already spent", error)
        self.assertEqual(utxos.utxos, before)
        self.assertEqual(utxos._block_spent_undo, {})
        self.assertEqual(utxos._block_created_undo, {})

    def test_virtual_merge_acceptance_skips_later_conflict_deterministically(self):
        utxos = UTXOSet()
        outpoint, entry, tx_a, tx_b = make_two_conflicting_transactions()
        utxos.utxos[outpoint] = entry

        applied, error = utxos.apply_block(
            block_hash="fd" * 32,
            block_height=10,
            coinbase_output=COINBASE_A,
            reward_sats=0,
            transactions=[tx_a, tx_b],
            allow_transaction_skips=True,
        )

        self.assertTrue(applied, error)
        self.assertEqual(utxos.get_block_accepted_txids("fd" * 32), [tx_a.txid])
        self.assertTrue(utxos.has_utxo(tx_a.txid, 0))
        self.assertFalse(utxos.has_utxo(tx_b.txid, 0))

    def test_dag_merge_records_transaction_acceptance_data(self):
        dag = BlockDAG(network="simnet")
        outpoint, entry, tx_a, tx_b = make_two_conflicting_transactions()
        dag.utxo_set.utxos[outpoint] = entry
        dag.issued_supply_sats += entry.amount_satk
        genesis_time = dag.blocks[dag.genesis_hash].timestamp

        branch_a = mine_block(
            dag,
            parents=[dag.genesis_hash],
            timestamp=genesis_time + 1,
            coinbase_output=COINBASE_A,
            transactions=[tx_a],
        )
        branch_b = mine_block(
            dag,
            parents=[dag.genesis_hash],
            timestamp=genesis_time + 1,
            coinbase_output=COINBASE_B,
            transactions=[tx_b],
            nonce=branch_a.nonce + 1,
        )
        selected, side = max((branch_a, branch_b), key=lambda b: b.hash), min(
            (branch_a, branch_b), key=lambda b: b.hash
        )
        dag.add_block(selected)
        dag.add_block(side)
        merge = mine_block(
            dag,
            parents=[selected.hash, side.hash],
            timestamp=genesis_time + 2,
            coinbase_output=COINBASE_A,
            nonce=branch_b.nonce + 1,
        )
        dag.add_block(merge)

        self.assertEqual(
            dag.utxo_set.get_block_accepted_txids(selected.hash),
            [selected.transactions[0].txid],
        )
        self.assertEqual(dag.utxo_set.get_block_accepted_txids(side.hash), [])
        self.assertIn(side.hash, dag.virtual_blue_order)

    def test_side_branch_does_not_touch_selected_utxo_view(self):
        dag = BlockDAG(network="simnet")
        genesis_time = dag.blocks[dag.genesis_hash].timestamp
        branch_a = mine_block(
            dag,
            parents=[dag.genesis_hash],
            timestamp=genesis_time + 1,
            coinbase_output=COINBASE_A,
        )
        branch_b = mine_block(
            dag,
            parents=[dag.genesis_hash],
            timestamp=genesis_time + 2,
            coinbase_output=COINBASE_B,
            nonce=100,
        )
        selected, side = max((branch_a, branch_b), key=lambda b: b.hash), min(
            (branch_a, branch_b), key=lambda b: b.hash
        )
        dag.add_block(selected)
        before_utxos = copy.deepcopy(dag.utxo_set.utxos)
        before_undo = copy.deepcopy(dag.utxo_set._block_created_undo)

        dag.add_block(side)

        self.assertEqual(dag.selected_tip, selected.hash)
        self.assertEqual(dag.utxo_set.utxos, before_utxos)
        self.assertEqual(dag.utxo_set._block_created_undo, before_undo)

    def test_failed_linear_commit_hook_restores_growing_consensus_views(self):
        dag = BlockDAG(network="simnet")
        genesis_time = dag.blocks[dag.genesis_hash].timestamp
        child = mine_block(
            dag,
            parents=[dag.genesis_hash],
            timestamp=genesis_time + 1,
            coinbase_output=COINBASE_A,
        )
        before = (
            set(dag.blocks),
            set(dag.tips),
            dag.selected_tip,
            dag.issued_supply_sats,
            dag.pool_balance_sats,
            list(dag.virtual_selected_parent_chain),
            list(dag.virtual_blue_order),
            copy.deepcopy(dag.combo_machine.__dict__),
        )

        def fail_commit(_block):
            raise RuntimeError("durable commit failed")

        with self.assertRaisesRegex(RuntimeError, "durable commit failed"):
            dag.add_block(child, commit_hook=fail_commit)

        after = (
            set(dag.blocks),
            set(dag.tips),
            dag.selected_tip,
            dag.issued_supply_sats,
            dag.pool_balance_sats,
            dag.virtual_selected_parent_chain,
            dag.virtual_blue_order,
            dag.combo_machine.__dict__,
        )
        self.assertEqual(after, before)

    def test_failed_reorg_restores_every_consensus_view(self):
        dag = BlockDAG(network="simnet")
        genesis_time = dag.blocks[dag.genesis_hash].timestamp
        # Correctly signed (blocks with bad signatures are refused before
        # storage since internal review J1), but it spends an output that
        # does not exist, so applying the side branch fails mid-reorg.
        spend_key = 0x2468ACE
        invalid_tx = StealthTransaction(
            version=1,
            inputs=[TxInput(
                prev_txid="ee" * 32,
                prev_vout=0,
                amount_satk=100,
                P_onetime_hex=_pubkey_to_bytes(_point_mul(spend_key, _G)).hex(),
            )],
            outputs=[TxOutput(
                amount_satk=90,
                R_ephem_hex=COINBASE_B[0].hex(),
                P_onetime_hex=COINBASE_B[1].hex(),
            )],
            lock_time=0,
        )
        invalid_tx.inputs[0].signature_hex = schnorr_sign(
            spend_key, invalid_tx.compute_sighash(), b"\x03" * 32
        ).hex()
        invalid_tx.finalize()
        side = mine_block(
            dag,
            parents=[dag.genesis_hash],
            timestamp=genesis_time + 2,
            coinbase_output=COINBASE_B,
            transactions=[invalid_tx],
            nonce=100,
        )
        selected = mine_block(
            dag,
            parents=[dag.genesis_hash],
            timestamp=genesis_time + 1,
            coinbase_output=COINBASE_A,
        )
        nonce = selected.nonce + 1
        while selected.hash <= side.hash:
            selected = mine_block(
                dag,
                parents=[dag.genesis_hash],
                timestamp=genesis_time + 1,
                coinbase_output=COINBASE_A,
                nonce=nonce,
            )
            nonce = selected.nonce + 1
        dag.add_block(selected)
        dag.add_block(side)
        before = (
            set(dag.blocks),
            set(dag.tips),
            dag.selected_tip,
            dag.issued_supply_sats,
            copy.deepcopy(dag.utxo_set.utxos),
        )

        child = mine_block(
            dag,
            parents=[side.hash],
            timestamp=genesis_time + 3,
            coinbase_output=COINBASE_B,
            nonce=200,
        )
        with self.assertRaisesRegex(ValueError, "invalid transaction"):
            dag.add_block(child)

        after = (
            set(dag.blocks),
            set(dag.tips),
            dag.selected_tip,
            dag.issued_supply_sats,
            dag.utxo_set.utxos,
        )
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
