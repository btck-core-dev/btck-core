"""M1 (core audit 2026-12-14): a template must never contain a mempool
transaction that its merge set already holds or spends, nor a descendant of
one.  Otherwise the node rejects the block it asked the pool to mine.

usage: (cd <tree> && PYTHONPATH=src:. python3 -m unittest tests.test_template_merge_conflicts)
"""
import asyncio
import logging
import tempfile
import unittest
from dataclasses import replace

from node import utxo_set as utxo_module
from node import daemon as daemon_module
from privacy.stealth_address import _G, _point_mul, _pubkey_to_bytes
from privacy.wallet_engine import (
    StealthTransaction, TxInput, TxOutput, schnorr_sign, transaction_from_dict,
)
from tests.pow_helpers import mine_block

logging.disable(logging.CRITICAL)
PRIV = 0x1234567
P = _pubkey_to_bytes(_point_mul(PRIV, _G))
R = bytes.fromhex("02" + "11" * 32)
CB = (R, P)
OTHER = (bytes.fromhex("03" + "22" * 32), bytes.fromhex("02" + "33" * 32))
OTHER2 = (bytes.fromhex("03" + "44" * 32), bytes.fromhex("02" + "55" * 32))


def spend(prev_txid, vout, amount, fee=1000):
    tx = StealthTransaction(
        version=1,
        inputs=[TxInput(prev_txid=prev_txid, prev_vout=vout, amount_satk=amount,
                        P_onetime_hex=P.hex())],
        outputs=[TxOutput(amount_satk=amount - fee, R_ephem_hex=R.hex(), P_onetime_hex=P.hex())],
        lock_time=0,
    )
    tx.inputs[0].signature_hex = schnorr_sign(PRIV, tx.compute_sighash(), b"\x01" * 32).hex()
    tx.finalize()
    return tx


class TemplateMergeConflicts(unittest.TestCase):
    def setUp(self):
        self._maturity = utxo_module.get_regular_coinbase_maturity_blocks
        utxo_module.get_regular_coinbase_maturity_blocks = lambda height: 1
        self._tmp = tempfile.TemporaryDirectory()
        self.node = daemon_module.BTCKDaemon(network="simnet", data_dir=self._tmp.name) \
            if "data_dir" in daemon_module.BTCKDaemon.__init__.__code__.co_varnames \
            else daemon_module.BTCKDaemon(network="simnet")
        self.dag = self.node.dag
        self.dag.network = replace(self.dag.network, merge_depth=3600, finality_depth=86400,
                                   depth_rules_activation_blue_score=0)
        self.clock = self.dag.blocks[self.dag.genesis_hash].timestamp
        self.funding = []
        for _ in range(3):
            b = self.mine([self.dag.selected_tip], cb=CB)
            self.assertTrue(self.node.accept_block(b))
            self.funding.append((f"cb_{b.hash}", self.dag.utxo_set.get_utxo(f"cb_{b.hash}", 0).amount_satk))
        for _ in range(3):
            self.assertTrue(self.node.accept_block(self.mine([self.dag.selected_tip])))

    def tearDown(self):
        utxo_module.get_regular_coinbase_maturity_blocks = self._maturity
        self._tmp.cleanup()

    def mine(self, parents, txs=None, cb=OTHER):
        self.clock += 1
        return mine_block(self.dag, parents=list(parents), timestamp=self.clock,
                          coinbase_output=cb, transactions=txs)

    def side_block(self, txs):
        """Siblings E (empty, wins) and S (txs) on the current tip; S stays a side tip."""
        tip = self.dag.selected_tip
        E = self.mine([tip])
        S = self.mine([tip], txs=txs, cb=OTHER2)
        while S.hash > E.hash:
            S = self.mine([tip], txs=txs, cb=OTHER2)
        self.assertTrue(self.node.accept_block(E))
        self.assertTrue(self.node.accept_block(S))
        self.assertEqual(self.dag.selected_tip, E.hash)
        return S

    def template(self):
        return asyncio.run(self.node.process_rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "getBlockTemplate", "params": {}}))["result"]

    def mine_template(self, tpl):
        txs = [transaction_from_dict(raw) for raw in tpl["transactions"]]
        blk = mine_block(self.dag, parents=tpl["parents"], timestamp=tpl["timestamp"],
                         coinbase_output=OTHER, transactions=txs)
        self.assertEqual(blk.bits, tpl["target_bits"])
        return blk

    def assert_template_accepted(self, merged):
        tpl = self.template()
        self.assertIn(merged.hash, tpl["parents"])
        self.assertTrue(self.node.accept_block(self.mine_template(tpl)))
        return tpl

    def test_same_tx_in_merged_side_block(self):
        (fid, amt), (gid, gamt), _ = self.funding
        tx = spend(fid, 0, amt)
        other = spend(gid, 0, gamt)
        self.node.submit_transaction(tx)
        self.node.submit_transaction(other)
        S = self.side_block([tx])
        self.assertIn(tx.txid, self.node.mempool)
        tpl = self.assert_template_accepted(S)
        ids = [t["txid"] for t in tpl["transactions"]]
        self.assertNotIn(tx.txid, ids)
        self.assertIn(other.txid, ids)  # unrelated mempool tx still mined
        self.assertNotIn(tx.txid, self.node.mempool)

    def test_conflicting_spend_in_merged_side_block(self):
        (fid, amt), _, _ = self.funding
        mine = spend(fid, 0, amt, fee=1000)
        rival = spend(fid, 0, amt, fee=2000)
        self.node.submit_transaction(mine)
        S = self.side_block([rival])
        tpl = self.assert_template_accepted(S)
        self.assertEqual(tpl["transactions"], [])
        self.assertNotIn(mine.txid, self.node.mempool)

    def test_descendant_of_merged_tx_is_deferred(self):
        (fid, amt), _, _ = self.funding
        parent = spend(fid, 0, amt)
        self.node.submit_transaction(parent)
        child = spend(parent.txid, 0, amt - 1000)
        self.assertEqual(self.node.submit_transaction(child)["status"], "mempool")
        rival = spend(fid, 0, amt, fee=2000)
        S = self.side_block([rival])
        tpl = self.assert_template_accepted(S)
        self.assertEqual(tpl["transactions"], [])
        self.assertNotIn(parent.txid, self.node.mempool)
        self.assertNotIn(child.txid, self.node.mempool)

    def test_no_side_tip_keeps_mempool_order(self):
        (fid, amt), (gid, gamt), _ = self.funding
        a, b = spend(fid, 0, amt), spend(gid, 0, gamt)
        self.node.submit_transaction(a)
        self.node.submit_transaction(b)
        tpl = self.template()
        self.assertEqual(len(tpl["parents"]), 1)
        self.assertEqual([t["txid"] for t in tpl["transactions"]], [a.txid, b.txid])
        self.assertTrue(self.node.accept_block(self.mine_template(tpl)))
        self.assertEqual(self.node.mempool, {})


if __name__ == "__main__":
    unittest.main()
