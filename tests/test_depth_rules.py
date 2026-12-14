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
        c = Chain()  # depth rules not configured while building
        g = c.dag.genesis_hash
        a = c.add([g]).hash
        old_side = c.add([a]).hash                       # blue_score 2
        main = c.extend(a, 6)                            # blue_score 7
        chain = c.dag.get_selected_parent_chain(main)
        lower = next(h for h in chain if c.score(h) == c.score(main) - 3)
        recent = c.add([lower, old_side]).hash  # merges old_side (no rules yet); less work than main
        self.assertEqual(c.dag.selected_tip, main)
        c.dag.network = replace(c.dag.network, merge_depth=3, finality_depth=6,
                                depth_rules_activation_blue_score=0)
        self.assertGreaterEqual(c.score(recent), c.score(main) - 3)  # the parent itself is recent
        before = c.snapshot()
        bad = c.mine([main, recent])
        with self.assertRaisesRegex(ValueError, "merge depth"):
            c.dag.add_block(bad)
        self.assertEqual(c.snapshot(), before)

    def test_merge_depth_applies_whatever_the_selected_parent(self):
        # r5 (internal audit F2): R1 applies to every block once configured,
        # including a NEW block built on a pre-activation selected parent.
        c = Chain(merge_depth=3, finality_depth=6, activation=20)
        g = c.dag.genesis_hash
        main = [g]
        for _ in range(30):
            main.append(c.add([main[-1]]).hash)
        self.assertLess(c.score(main[15]), 20)
        before = c.snapshot()
        with self.assertRaisesRegex(ValueError, "merge depth"):
            c.dag.add_block(c.mine([main[15], main[2]]))
        self.assertEqual(c.snapshot(), before)
        with self.assertRaisesRegex(ValueError, "merge depth"):
            c.dag.add_block(c.mine([c.dag.selected_tip, main[5]]))
        side = c.add([main[15]]).hash  # a plain pre-activation fork is still a valid block
        self.assertIn(side, c.dag.tips)
        self.assertNotIn(side, c.dag.get_mining_parents())  # but never merged by templates

    def test_full_history_with_rules_equals_activation(self):
        # Blocks that satisfy R1 are unaffected by where activation lies.
        results = []
        for activation in (0, 10, 10**9):
            c = Chain(merge_depth=3, finality_depth=6, activation=activation)
            g = c.dag.genesis_hash
            a = c.add([g]).hash
            tip = c.extend(a, 8)
            side = c.add([c.dag.get_selected_parent_chain(tip)[-3]]).hash
            c.add([tip, side])
            results.append(c.dag.selected_tip is not None and len(c.dag.blocks))
        self.assertEqual(len(set(results)), 1)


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


class FinalityDefendsCurrentChain(unittest.TestCase):
    """r5 (internal audit F1): R2 is switched on by the defended selected
    chain, not by the attacking block's own selected parent."""

    def attack(self, activation, honest=82, fork=40, fin=6):
        c = Chain(merge_depth=3, finality_depth=fin, activation=activation)
        main = [c.dag.genesis_hash]
        for _ in range(honest):
            main.append(c.add([main[-1]]).hash)
        honest_tip = c.dag.selected_tip
        # Compressed timestamps: the DAA raises difficulty, so a shorter branch
        # forked far below the tip can carry more blue work.
        tip, ts, outcome = main[fork], c.dag.blocks[main[fork]].timestamp, None
        for _ in range(honest):
            ts += 0.001
            block = mine_block(c.dag, parents=[tip], timestamp=ts, coinbase_output=COINBASE,
                               nonce=c.nonce)
            c.nonce = block.nonce + 1
            before = c.snapshot()
            try:
                c.dag.add_block(block)
            except ValueError as exc:
                self.assertIn("finality", str(exc))
                self.assertEqual(c.snapshot(), before)
                outcome = "rejected"
                break
            tip = block.hash
            if c.dag.selected_tip == tip:
                outcome = "reorganized"
                break
        return c, honest_tip, outcome

    def test_fork_below_activation_cannot_reorg_past_finality(self):
        # Every attacker selected parent stays below activation (74); the
        # honest tip (82) is past activation + finality.  (Without the r5 fix
        # the 27th attacker block reorganizes 42 blue score.)
        c, honest_tip, outcome = self.attack(activation=74)
        self.assertEqual(outcome, "rejected")
        self.assertEqual(c.dag.selected_tip, honest_tip)

    def test_before_tip_reaches_activation_reorg_is_allowed(self):
        c, honest_tip, outcome = self.attack(activation=10**6)
        self.assertEqual(outcome, "reorganized")
        self.assertNotEqual(c.dag.selected_tip, honest_tip)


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

    def _count_walks(self, dag):
        calls = []
        real = dag._calculate_merge_set

        def counting(sp, parents, depth_floor=None):
            calls.append(tuple(parents))
            return real(sp, parents, depth_floor=depth_floor)

        dag._calculate_merge_set = counting
        return calls

    def test_unmergeable_tip_is_not_rewalked_for_each_template(self):
        # F4/G6: a side tip above the floor whose branch reaches below it is
        # walked once; later templates, new honest blocks and new attacker
        # blocks extending that branch reuse (inherit) the verdict.
        c = Chain(merge_depth=3, finality_depth=6, activation=0)
        g = c.dag.genesis_hash
        a = c.add([g]).hash
        main = c.extend(a, 2)
        side = c.extend(main, 1)          # forks off the chain early
        main = c.extend(main, 10)         # blue score 13, floor 10
        side = c.extend(side, 6)          # side tip blue score 10: at the floor
        self.assertEqual(c.dag.selected_tip, main)
        self.assertGreaterEqual(c.score(side), c.score(main) - 3)
        calls = self._count_walks(c.dag)
        self.assertNotIn(side, c.dag.get_mining_parents())
        self.assertEqual(c.dag._unmergeable_tips[side][0], "depth")
        self.assertTrue([p for p in calls if side in p])
        calls.clear()
        main = c.extend(main, 1)          # honest block: verdict reused
        self.assertNotIn(side, c.dag.get_mining_parents())
        side2 = c.add([side]).hash        # attacker extends the branch: inherited
        self.assertNotIn(side2, c.dag.get_mining_parents())
        self.assertIn(side2, c.dag._unmergeable_tips)
        # (block admission itself walks [side]; only template trials pair the
        # selected tip with a side tip)
        self.assertFalse([p for p in calls if len(p) > 1 and (side in p or side2 in p)])
        # A memo entry from a chain that was reorganized away is not trusted.
        c.dag._unmergeable_tips[side2] = ["depth", "ff" * 32, 1]
        calls.clear()
        self.assertNotIn(side2, c.dag.get_mining_parents())
        self.assertTrue([p for p in calls if side2 in p])

    def test_cap_verdict_is_dropped_when_the_chain_merges_part_of_the_branch(self):
        # G5: [S, T] over the merge-set cap; a later chain block merges part of
        # T's branch, so [B, T] becomes valid and must be offered again.
        c = Chain(merge_depth=50, finality_depth=200, activation=0)
        c.dag.network = replace(c.dag.network, max_merge_set_size=4)
        g = c.dag.genesis_hash
        main = [g]
        for _ in range(14):
            main.append(c.add([main[-1]]).hash)
        side = [main[3]]
        for _ in range(6):
            side.append(c.add([side[-1]]).hash)
        T, S = side[-1], c.dag.selected_tip
        self.assertNotIn(T, c.dag.get_mining_parents())
        self.assertEqual(c.dag._unmergeable_tips[T][0], "cap")
        B = c.add([S, side[3]]).hash
        self.assertEqual(c.dag.selected_tip, B)
        parents = c.dag.get_mining_parents()
        self.assertIn(T, parents)
        c.add(parents)


class ActivationWork(unittest.TestCase):
    """r7 (internal reviews G3/H1): R2 protects the selected chain only once
    its tip has the blue work of the activation block, recorded in code.  Not
    a validity rule.  A lower-work fork that reaches the activation blue score
    cannot lock a syncing node, and since blue work only grows along a chain,
    no reorganization (e.g. of the activation block itself) switches R2 off."""

    ACT = 30

    def setUp(self):
        from node import blockdag as bd
        self.bd = bd
        self.saved = dict(bd.ACTIVATION_WORK)
        self.addCleanup(lambda: (bd.ACTIVATION_WORK.clear(), bd.ACTIVATION_WORK.update(self.saved)))

    def honest_and_low(self):
        # Simnet blocks all carry the same work, so a lower-work fork is
        # modelled by recording the activation work a little above the low
        # branch's tip (on mainnet: a fork mined at a lower difficulty).
        src = Chain(merge_depth=3, finality_depth=6, activation=self.ACT)
        g = src.dag.genesis_hash
        honest = []
        tip, ts = g, src.t
        for _ in range(45):
            ts += 0.05
            block = mine_block(src.dag, parents=[tip], timestamp=ts, coinbase_output=COINBASE,
                               nonce=src.nonce)
            src.nonce = block.nonce + 1
            self.assertTrue(src.dag.add_block(block))
            tip = block.hash
            honest.append(block)
        low_src = Chain(merge_depth=3, finality_depth=6, activation=self.ACT)
        low_src.nonce = src.nonce
        low, tip = [], g
        for i in range(34):
            block = mine_block(low_src.dag, parents=[tip], timestamp=low_src.t + 0.5 + 60 * i,
                               coinbase_output=COINBASE, nonce=low_src.nonce)
            low_src.nonce = block.nonce + 1
            self.assertTrue(low_src.dag.add_block(block))
            low.append(block)
            tip = block.hash
        activation_block = next(b for b in honest if b.blue_score == len(low) + 2)
        self.assertGreaterEqual(low[-1].blue_score, self.ACT)
        self.assertLess(low[-1].blue_work, activation_block.blue_work)
        self.bd.ACTIVATION_WORK[src.dag.network.chain_id] = (self.ACT, activation_block.blue_work)
        return src.dag.network, honest, low, activation_block

    @staticmethod
    def fresh(b):
        return type(b)(parents=b.parents, timestamp=b.timestamp, bits=b.bits, nonce=b.nonce,
                       coinbase_output=b.coinbase_output, transactions=b.transactions,
                       version=b.version, chain_id=b.chain_id)

    def node(self, network):
        dag = new_dag()
        dag.network = network
        return dag

    def feed_low_then_honest(self, node, honest, low):
        for b in low:                      # served first by a malicious peer
            node.add_block(self.fresh(b))
        locked = node.selected_tip
        for b in honest:
            if all(p in node.blocks for p in b.parents):
                node.add_block(self.fresh(b))
        return locked

    def test_lower_work_branch_cannot_lock_a_syncing_node(self):
        network, honest, low, _ = self.honest_and_low()
        node = self.node(network)
        locked = self.feed_low_then_honest(node, honest, low)
        self.assertGreaterEqual(node.blocks[locked].blue_score, self.ACT)   # low branch reached A
        self.assertEqual(node.selected_tip, honest[-1].hash)               # honest chain adopted
        self.assertTrue(node._finality_active())
        replay = self.node(network)
        for b in low + honest:
            replay.replay_block(self.fresh(b))
        self.assertEqual(replay.selected_tip, honest[-1].hash)

    def test_without_recorded_work_the_lock_in_exists(self):
        network, honest, low, _ = self.honest_and_low()
        self.bd.ACTIVATION_WORK.pop(network.chain_id)
        node = self.node(network)
        with self.assertRaisesRegex(ValueError, "finality"):
            self.feed_low_then_honest(node, honest, low)

    def test_side_blocks_reaching_activation_stay_valid(self):
        network, honest, low, _ = self.honest_and_low()
        node = self.node(network)
        for b in honest:
            node.add_block(self.fresh(b))
        parent = honest[self.ACT - 2]      # blue score ACT - 1, below the activation work
        side = mine_block(node, parents=[parent.hash], timestamp=honest[-1].timestamp + 1,
                          coinbase_output=COINBASE, nonce=10**6)
        self.assertTrue(node.add_block(side))
        self.assertGreaterEqual(node.blocks[side.hash].blue_score, self.ACT)

    def deep_attack(self, node, honest, start):
        tip, ts = honest[start].hash, honest[start].timestamp
        for _ in range(80):
            ts += 0.001
            block = mine_block(node, parents=[tip], timestamp=ts, coinbase_output=COINBASE,
                               nonce=2 * 10**6)
            node.add_block(block)
            tip = block.hash

    def test_chain_past_activation_work_keeps_finality(self):
        network, honest, low, _ = self.honest_and_low()
        node = self.node(network)
        for b in honest:
            node.add_block(self.fresh(b))
        self.assertTrue(node._finality_active())
        with self.assertRaisesRegex(ValueError, "finality"):
            self.deep_attack(node, honest, 9)
        self.assertEqual(node.selected_tip, honest[-1].hash)

    def test_reorganizing_the_activation_block_away_keeps_finality(self):
        # H1: a short heavier branch on the activation block's parent becomes
        # the selected chain (shallow reorg, allowed); honest blocks then merge
        # the activation block as a side block.  R2 must stay on.
        network, honest, low, act = self.honest_and_low()
        node = self.node(network)
        cut = act.blue_score + 2
        for b in honest[:cut]:
            node.add_block(self.fresh(b))
        parent = act.selected_parent
        tip, ts = parent, node.blocks[parent].timestamp
        branch = []
        for _ in range(4):
            ts += 0.001
            block = mine_block(node, parents=[tip], timestamp=ts, coinbase_output=COINBASE, nonce=3 * 10**6)
            node.add_block(block)
            tip = block.hash
            branch.append(tip)
        self.assertIn(tip, node.virtual_selected_parent_chain)
        self.assertNotIn(act.hash, node.virtual_selected_parent_chain)
        for _ in range(12):
            parents = node.get_mining_parents()
            ts = max(node.blocks[p].timestamp for p in parents) + 0.05
            node.add_block(mine_block(node, parents=parents, timestamp=ts,
                                      coinbase_output=COINBASE, nonce=4 * 10**6))
        self.assertNotIn(act.hash, node.virtual_selected_parent_chain)
        self.assertTrue(node._finality_active())
        start = node.virtual_selected_parent_chain[5]
        tip, ts2 = start, node.blocks[start].timestamp
        with self.assertRaisesRegex(ValueError, "finality"):
            for _ in range(120):
                ts2 += 0.0001
                block = mine_block(node, parents=[tip], timestamp=ts2, coinbase_output=COINBASE,
                                   nonce=5 * 10**6)
                node.add_block(block)
                tip = block.hash

    def test_activation_mismatch_fails_closed(self):
        # Internal review J8: a manifest whose activation differs from the
        # recorded score must not silently fall back to the score-only gate.
        network, honest, low, act = self.honest_and_low()
        self.bd.ACTIVATION_WORK[network.chain_id] = (self.ACT + 1, act.blue_work)
        with self.assertRaises(RuntimeError):
            self.node(network)._activation_work()

    def test_mainnet_activation_work_matches_manifest(self):
        net = load_network("mainnet", Path("params/networks/mainnet.json"))
        score, work = self.bd.ACTIVATION_WORK[net.chain_id]
        self.assertEqual(score, net.depth_rules_activation_blue_score)
        self.assertEqual(work, 107523620328213491704)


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
