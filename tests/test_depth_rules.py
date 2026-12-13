"""Depth rules (docs/279): merge depth and finality depth.

usage: (cd btck-core && PYTHONPATH=<src>:. python3 <this file>)

Real low-difficulty simnet PoW.  Depths are shrunk via dataclasses.replace so
short chains reach the boundaries (the manifest loader enforces production
ranges separately, tested below).
"""
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from config.network import NetworkConfigurationError, load_network
from node.blockdag import BlockDAG
from tests.pow_helpers import mine_block

COINBASE = (bytes.fromhex("02" + "11" * 32), bytes.fromhex("03" + "22" * 32))
# DEPTH_TEST_DISK=1 runs every DAG on the disk-backed working state (as on B).
DISK = os.environ.get("DEPTH_TEST_DISK") == "1"


def new_dag():
    dag = BlockDAG(network="simnet")
    if DISK:
        from node import disk_state as ds
        dag.enable_disk_state(ds.WorkingStore(Path(tempfile.mkdtemp()) / "working.sqlite3", None))
    return dag


class Chain:
    def __init__(self, merge_depth=None, finality_depth=None, activation=None):
        self.dag = new_dag()
        if activation is not None:
            self.dag.network = replace(self.dag.network, merge_depth=merge_depth,
                                       finality_depth=finality_depth,
                                       depth_rules_activation_blue_score=activation)
        self.t = self.dag.blocks[self.dag.genesis_hash].timestamp
        self.nonce = 0

    def mine(self, parents):
        self.t += 1
        block = mine_block(self.dag, parents=list(parents), timestamp=self.t,
                           coinbase_output=COINBASE, nonce=self.nonce)
        self.nonce = block.nonce + 1
        return block

    def add(self, parents):
        block = self.mine(parents)
        self.assert_added(block)
        return block

    def assert_added(self, block):
        if not self.dag.add_block(block):
            raise AssertionError("block not added")

    def extend(self, tip, n):
        for _ in range(n):
            tip = self.add([tip]).hash
        return tip

    def score(self, h):
        return self.dag.blocks[h].blue_score

    def snapshot(self):
        return (self.dag.state_root(), self.dag.selected_tip, len(self.dag.blocks), set(self.dag.tips))


class MergeDepth(unittest.TestCase):
    def test_disabled_accepts_old_parent(self):
        c = Chain()
        g = c.dag.genesis_hash
        old = c.add([g]).hash
        tip = c.extend(old, 12)
        c.add([tip, c.add([g]).hash])  # very old side parent: accepted without depth rules
        self.assertFalse(c.dag.network.depth_rules_enabled)

    def test_boundary_floor_accepted_floor_minus_one_rejected(self):
        c = Chain(merge_depth=3, finality_depth=6, activation=0)
        g = c.dag.genesis_hash
        a = c.add([g]).hash
        side_old = c.add([a]).hash        # blue_score 2, side tip
        main = c.extend(a, 5)              # tip blue_score 6
        side_ok = c.add([c.dag.blocks[main].selected_parent]).hash  # side tip blue score 6 - 0
        sp_score = c.score(main)
        # parent with blue_score == sp_score - 3 is exactly at the floor
        chain = c.dag.get_selected_parent_chain(main)
        # A side tip's blue score is its parent's + 1: hang tips so that one
        # sits exactly at the floor (sp - 3) and one just below it (sp - 4).
        tip_at_floor = c.add([next(h for h in chain if c.score(h) == sp_score - 4)]).hash
        tip_below = c.add([next(h for h in chain if c.score(h) == sp_score - 5)]).hash
        self.assertEqual(c.score(tip_at_floor), sp_score - 3)
        self.assertEqual(c.score(tip_below), sp_score - 4)
        before = c.snapshot()
        bad = c.mine([main, tip_below])
        with self.assertRaisesRegex(ValueError, "merge depth"):
            c.dag.add_block(bad)
        self.assertEqual(c.snapshot(), before)
        self.assertNotIn(bad.hash, c.dag.blocks)
        c.add([main, tip_at_floor])
        del side_old, side_ok

    def test_old_member_in_merge_set_rejected_even_with_recent_parents(self):
        c = Chain(merge_depth=3, finality_depth=6, activation=10**9)  # inactive while building
        g = c.dag.genesis_hash
        a = c.add([g]).hash
        old_side = c.add([a]).hash                       # blue_score 2
        main = c.extend(a, 6)                            # blue_score 7
        chain = c.dag.get_selected_parent_chain(main)
        lower = next(h for h in chain if c.score(h) == c.score(main) - 3)
        recent = c.add([lower, old_side]).hash  # merges old_side (allowed: inactive); less work than main
        self.assertEqual(c.dag.selected_tip, main)
        c.dag.network = replace(c.dag.network, depth_rules_activation_blue_score=0)
        self.assertGreaterEqual(c.score(recent), c.score(main) - 3)  # the parent itself is recent
        before = c.snapshot()
        bad = c.mine([main, recent])
        with self.assertRaisesRegex(ValueError, "merge depth"):
            c.dag.add_block(bad)
        self.assertEqual(c.snapshot(), before)

    def test_activation_boundary(self):
        c = Chain(merge_depth=3, finality_depth=6, activation=10**9)
        g = c.dag.genesis_hash
        a = c.add([g]).hash
        old = c.add([a]).hash
        main = c.extend(a, 7)
        act = c.score(main)
        # selected parent blue score one below activation: rule not applied
        c.dag.network = replace(c.dag.network, depth_rules_activation_blue_score=act + 1)
        c.add([main, old])
        main2 = c.dag.selected_tip
        old2 = c.add([a]).hash
        # selected parent at activation: rule applies
        c.dag.network = replace(c.dag.network, depth_rules_activation_blue_score=c.score(main2))
        with self.assertRaisesRegex(ValueError, "merge depth"):
            c.dag.add_block(c.mine([main2, old2]))


class Finality(unittest.TestCase):
    def build(self, fork_back, side_len, main_len=10):
        c = Chain(merge_depth=3, finality_depth=6, activation=0)
        g = c.dag.genesis_hash
        base = c.extend(g, 2)
        main = c.extend(base, main_len)
        chain = c.dag.get_selected_parent_chain(main)
        fork = chain[-1 - fork_back]
        return c, main, fork

    def test_deep_reorg_rejected_state_unchanged(self):
        c, main, fork = self.build(fork_back=8, side_len=0)
        # side chain from 8 back; as it grows it stays a side branch until it
        # would overtake; that overtaking block must be refused (8 > 6).
        tip = fork
        rejected = None
        for _ in range(12):
            block = c.mine([tip])
            before = c.snapshot()
            try:
                c.dag.add_block(block)
            except ValueError as exc:
                self.assertIn("finality", str(exc))
                self.assertEqual(c.snapshot(), before)
                rejected = block
                break
            tip = block.hash
        self.assertIsNotNone(rejected)
        self.assertEqual(c.dag.selected_tip, main)

    def test_reorg_within_finality_accepted(self):
        c, main, fork = self.build(fork_back=2, side_len=0)
        tip = fork
        for _ in range(4):
            tip = c.add([tip]).hash
        self.assertEqual(c.dag.selected_tip, tip)  # switched to the longer side chain

    def test_replay_applies_same_decision(self):
        c, main, fork = self.build(fork_back=8, side_len=0)
        blocks_in_order = []
        tip = fork
        for _ in range(12):
            block = c.mine([tip])
            try:
                c.dag.add_block(block)
            except ValueError:
                blocks_in_order.append(block)
                break
            tip = block.hash
        # Fresh DAG with the same network: replay every stored block in
        # acceptance-compatible order (by blue score / timestamp), then the
        # rejected one must also be refused on the replay path.
        r = new_dag()
        r.network = c.dag.network
        stored = sorted((b for h, b in c.dag.blocks.items() if h != c.dag.genesis_hash),
                        key=lambda b: (b.timestamp, b.hash))
        for b in stored:
            fresh = type(b)(parents=b.parents, timestamp=b.timestamp, bits=b.bits, nonce=b.nonce,
                            coinbase_output=b.coinbase_output, transactions=b.transactions,
                            version=b.version, chain_id=b.chain_id)
            r.replay_block(fresh)
        self.assertEqual(r.selected_tip, c.dag.selected_tip)
        bad = blocks_in_order[-1]
        fresh = type(bad)(parents=bad.parents, timestamp=bad.timestamp, bits=bad.bits, nonce=bad.nonce,
                          coinbase_output=bad.coinbase_output, transactions=bad.transactions,
                          version=bad.version, chain_id=bad.chain_id)
        with self.assertRaisesRegex(ValueError, "finality"):
            r.replay_block(fresh)


class Templates(unittest.TestCase):
    def test_template_skips_too_old_tips_and_mines_valid_block(self):
        c = Chain(merge_depth=3, finality_depth=6, activation=0)
        g = c.dag.genesis_hash
        a = c.add([g]).hash
        old_tip = c.add([a]).hash
        main = c.extend(a, 6)
        fresh_tip = c.add([c.dag.blocks[main].selected_parent]).hash
        parents = c.dag.get_mining_parents()
        self.assertEqual(parents[0], c.dag.selected_tip)
        self.assertNotIn(old_tip, parents)
        self.assertIn(fresh_tip, parents)
        self.assertEqual(set(c.dag.get_tips()), set(parents))
        c.add(parents)


class Manifest(unittest.TestCase):
    def write(self, depth):
        base = json.loads(Path("params/networks/simnet.json").read_text())
        if depth is not None:
            base["consensus"]["depth_rules"] = depth
        d = tempfile.mkdtemp()
        p = Path(d) / "simnet.json"
        p.write_text(json.dumps(base))
        return p

    def test_valid_and_fingerprint_changes(self):
        plain = load_network("simnet", self.write(None))
        net = load_network("simnet", self.write({"merge_depth": 3600, "finality_depth": 86400,
                                                 "activation_blue_score": 5}))
        self.assertEqual((net.merge_depth, net.finality_depth, net.depth_rules_activation_blue_score),
                         (3600, 86400, 5))
        self.assertTrue(net.depth_rules_enabled)
        self.assertFalse(plain.depth_rules_enabled)
        self.assertNotEqual(plain.consensus_fingerprint, net.consensus_fingerprint)

    def test_invalid_rejected(self):
        for bad in ({"merge_depth": 3600, "finality_depth": 3600, "activation_blue_score": 0},
                    {"merge_depth": 10, "finality_depth": 86400, "activation_blue_score": 0},
                    {"merge_depth": 3600, "finality_depth": 86400, "activation_blue_score": -1},
                    {"merge_depth": 3600, "finality_depth": 86400},
                    {"merge_depth": "3600", "finality_depth": 86400, "activation_blue_score": 0}):
            with self.assertRaises(NetworkConfigurationError):
                load_network("simnet", self.write(bad))

    def test_mainnet_upgrade_20261213(self):
        net = load_network("mainnet", Path("params/networks/mainnet.json"))
        self.assertTrue(net.depth_rules_enabled)
        self.assertEqual((net.merge_depth, net.finality_depth, net.depth_rules_activation_blue_score),
                         (3600, 86400, 3497594))
        self.assertEqual(net.consensus_fingerprint,
                         "a050895ab227f67bffd2d495468b3d2f9763ff5a352b8c3fdf7392f6d78ec792")


if __name__ == "__main__":
    unittest.main(verbosity=2)
