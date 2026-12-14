"""Regression tests for internal reviews 4-6: J1, J2, J3, J5, K1, K2, K4, K6, L1.

J1: the block commits only to transaction IDs.  Signatures, the memo and the
letter case of hex fields are outside the ID, so a relayed copy of an honest
block could carry different contents under the same hash.  Every copy that
can be stored must now give the same verdict on every node.

J3: the proof of work commits the timestamp in whole milliseconds.  Consensus
now compares only that value, and templates carry whole milliseconds.

Set DEPTH_TEST_DISK=1 to run the DAG on the disk-backed working state where
the runtime provides it.
"""
import os
import tempfile
import time
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from node import utxo_set as utxo_module
from node.blockdag import BlockDAG
from p2p import p2p_network as p2p
from privacy.stealth_address import _G, _point_mul, _pubkey_to_bytes
from privacy.wallet_engine import (
    StealthTransaction,
    TxInput,
    TxOutput,
    check_transaction_canonical,
    schnorr_sign,
    transaction_to_dict,
)
from tests.pow_helpers import mine_block

DISK = os.environ.get("DEPTH_TEST_DISK") == "1"
PRIV = 0x1234567
PRIV2 = 0x7654321
P = _pubkey_to_bytes(_point_mul(PRIV, _G))
P2 = _pubkey_to_bytes(_point_mul(PRIV2, _G))
R = bytes.fromhex("02" + "11" * 32)
CB = (R, P)
OTHER = (bytes.fromhex("03" + "22" * 32), bytes.fromhex("02" + "33" * 32))


def make_dag():
    dag = BlockDAG(network="simnet")
    if DISK:
        from node import disk_state

        dag.enable_disk_state(
            disk_state.WorkingStore(Path(tempfile.mkdtemp()) / "w.sqlite3", None)
        )
    dag.network = replace(
        dag.network,
        merge_depth=3600,
        finality_depth=86400,
        depth_rules_activation_blue_score=0,
    )
    return dag


def wire(block):
    return {
        "hash": block.hash,
        "version": block.version,
        "chain_id": block.chain_id,
        "parents": block.parents,
        "timestamp": block.timestamp,
        "bits": block.bits,
        "nonce": block.nonce,
        "payload_hash": block.payload_hash.hex(),
        "coinbase_output": [value.hex() for value in block.coinbase_output],
        "transactions": [transaction_to_dict(tx) for tx in block.transactions],
    }


def signed_spend(prev_txid, amount, *, key=PRIV, key_bytes=P, aux=b"\x01"):
    tx = StealthTransaction(
        version=1,
        inputs=[
            TxInput(
                prev_txid=prev_txid,
                prev_vout=0,
                amount_satk=amount,
                P_onetime_hex=key_bytes.hex(),
            )
        ],
        outputs=[
            TxOutput(amount_satk=amount - 1000, R_ephem_hex=R.hex(), P_onetime_hex=P.hex())
        ],
        lock_time=0,
    )
    tx.inputs[0].signature_hex = schnorr_sign(key, tx.compute_sighash(), aux * 32).hex()
    tx.finalize()
    return tx


class _Harness:
    def __init__(self, test):
        self.src = make_dag()
        self.victim = make_dag()
        self.net = p2p.P2PNetwork(self.victim)
        self.honest = self.peer("10.0.0.1:1")
        self.attacker = self.peer("10.0.0.66:1")
        self.clock = self.src.blocks[self.src.genesis_hash].timestamp

    def peer(self, addr):
        conn = p2p.PeerConnection(None, Mock(), addr, self.net.network_magic)
        conn.handshake_complete = True
        conn.send_msg = AsyncMock()
        self.net.peers[addr] = conn
        return conn

    def mine(self, parents, txs=None, cb=OTHER, timestamp=None):
        self.clock += 1
        block = mine_block(
            self.src,
            parents=list(parents),
            timestamp=self.clock if timestamp is None else timestamp,
            coinbase_output=cb,
            transactions=txs,
        )
        self.src.add_block(block)
        return block

    async def relay(self, block, via=None, payload=None):
        await self.net._process_msg(
            via or self.honest, {"type": "BLOCK", "payload": payload or wire(block)}
        )


class TransactionMalleationJ1(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._maturity = utxo_module.get_regular_coinbase_maturity_blocks
        utxo_module.get_regular_coinbase_maturity_blocks = lambda height: 1

    def tearDown(self):
        utxo_module.get_regular_coinbase_maturity_blocks = self._maturity

    async def _side_block_with_tx(self, h):
        b1 = h.mine([h.src.genesis_hash], cb=CB)
        await h.relay(b1)
        b2 = h.mine([b1.hash])
        await h.relay(b2)
        t1 = h.mine([b2.hash])
        await h.relay(t1)
        tx = signed_spend(f"cb_{b1.hash}", h.src.blocks[b1.hash].reward_sats)
        t2 = h.mine([t1.hash])
        await h.relay(t2)
        t3 = h.mine([t2.hash])
        await h.relay(t3)
        side = h.mine([t1.hash], txs=[tx])
        self.assertNotIn(side.hash, h.src.virtual_selected_parent_chain)
        return tx, side, t3

    async def test_malleated_copies_are_never_stored(self):
        mutations = {
            "signature replaced": lambda t: t["inputs"][0].__setitem__("signature_hex", "00" * 64),
            "signature upper case": lambda t: t["inputs"][0].__setitem__(
                "signature_hex", t["inputs"][0]["signature_hex"].upper()
            ),
            "input key upper case": lambda t: t["inputs"][0].__setitem__(
                "P_onetime_hex", t["inputs"][0]["P_onetime_hex"].upper()
            ),
            "output key upper case": lambda t: t["outputs"][0].__setitem__(
                "P_onetime_hex", t["outputs"][0]["P_onetime_hex"].upper()
            ),
        }
        for name, mutate in mutations.items():
            with self.subTest(name):
                h = _Harness(self)
                tx, side, t3 = await self._side_block_with_tx(h)
                payload = wire(side)
                mutate(payload["transactions"][0])
                with self.assertRaises(RuntimeError) as caught:
                    await h.relay(side, via=h.attacker, payload=payload)
                self.assertIn("non-canonical transaction", str(caught.exception.__cause__))
                self.assertNotIn(side.hash, h.victim.blocks)
                self.assertNotIn(side.hash, h.net._invalid_blocks)
                # The honest copy is still accepted afterwards.
                await h.relay(side)
                self.assertEqual(
                    transaction_to_dict(h.victim.blocks[side.hash].transactions[0]),
                    transaction_to_dict(tx),
                )
                merge = h.mine([t3.hash, side.hash])
                await h.relay(merge)
                self.assertIn(tx.txid, h.victim.utxo_set.get_block_accepted_txids(side.hash))
                self.assertEqual(h.victim.selected_tip, h.src.selected_tip)
                self.assertEqual(h.victim.state_root(), h.src.state_root())

    async def test_memo_copy_gives_the_same_verdict(self):
        h = _Harness(self)
        tx, side, t3 = await self._side_block_with_tx(h)
        payload = wire(side)
        payload["transactions"][0]["outputs"][0]["recipient_tag"] = "other memo"
        await h.relay(side, via=h.attacker, payload=payload)
        merge = h.mine([t3.hash, side.hash])
        await h.relay(merge)
        spend = signed_spend(tx.txid, tx.outputs[0].amount_satk, aux=b"\x02")
        child = h.mine([merge.hash], txs=[spend])
        await h.relay(child)
        self.assertEqual(h.victim.selected_tip, child.hash)
        self.assertEqual(h.victim.state_root(), h.src.state_root())

    async def _orphan_setup(self):
        h = _Harness(self)
        b1 = h.mine([h.src.genesis_hash], cb=CB)
        b2 = h.mine([b1.hash])
        t1 = h.mine([b2.hash])
        tx = signed_spend(f"cb_{b1.hash}", h.src.blocks[b1.hash].reward_sats)
        t2 = h.mine([t1.hash])
        side = h.mine([t1.hash], txs=[tx])
        child = h.mine([side.hash])
        merge = h.mine([t2.hash, child.hash])
        await h.relay(b1)
        await h.relay(b2)
        payload = wire(side)
        payload["transactions"][0]["inputs"][0]["signature_hex"] = "00" * 64
        return h, (t1, t2, side, child, merge), payload

    async def test_orphan_copy_is_replaced_by_the_honest_copy(self):
        # t1 is withheld, so both copies take the orphan path. Signatures of an
        # orphan are checked at admission, not when it is pooled (K1).
        h, (t1, t2, side, child, merge), payload = await self._orphan_setup()
        await h.relay(side, via=h.attacker, payload=payload)
        self.assertIn(side.hash, h.net.orphan_pool)
        await h.relay(side)  # honest copy replaces the pooled one
        for block in (t1, t2, child, merge):
            await h.relay(block)
        self.assertEqual(h.victim.selected_tip, h.src.selected_tip)
        self.assertEqual(h.victim.state_root(), h.src.state_root())

    async def test_orphan_copy_fails_at_admission_and_keeps_waiting_children(self):
        h, (t1, t2, side, child, merge), payload = await self._orphan_setup()
        await h.relay(side, via=h.attacker, payload=payload)
        await h.relay(child)
        await h.relay(t1)  # the malleated copy is admitted now and fails
        self.assertNotIn(side.hash, h.victim.blocks)
        self.assertNotIn(side.hash, h.net.orphan_pool)
        self.assertNotIn(side.hash, h.net._invalid_blocks)
        self.assertIn(child.hash, h.net.orphan_pool)
        for block in (side, t2, merge):
            await h.relay(block)
        self.assertEqual(h.victim.selected_tip, h.src.selected_tip)
        self.assertEqual(h.victim.state_root(), h.src.state_root())

    async def test_l1_dropped_copy_is_requested_again_from_an_advertising_peer(self):
        h, (t1, t2, side, child, merge), payload = await self._orphan_setup()
        await h.relay(side, via=h.attacker, payload=payload)
        await h.relay(child)
        h.honest.requested_blocks.clear()
        h.honest.ibd_pending = {side.hash}      # listed in its history page
        h.attacker.ibd_pending = {side.hash}    # the sender is asked last
        await h.relay(t1)  # the malleated copy fails at admission
        self.assertNotIn(side.hash, h.net.orphan_pool)
        self.assertIn(side.hash, h.honest.requested_blocks)
        self.assertNotIn(side.hash, h.attacker.requested_blocks)
        self.assertLess(h.attacker.score, 100)

    async def test_l1_peers_that_never_advertised_the_hash_are_not_asked(self):
        # A request a peer cannot answer times out and closes its connection,
        # so a fabricated copy must not make the node ask honest peers.
        h, (t1, t2, side, child, merge), payload = await self._orphan_setup()
        await h.relay(side, via=h.attacker, payload=payload)
        h.honest.requested_blocks.clear()
        await h.relay(t1)
        self.assertNotIn(side.hash, h.honest.requested_blocks)
        self.assertNotIn(side.hash, h.honest.parent_queue)
        self.assertLess(h.attacker.score, 100)

    async def test_l1_direct_path_requests_the_hash_again(self):
        h = _Harness(self)
        b1 = h.mine([h.src.genesis_hash], cb=CB)
        b2 = h.mine([b1.hash])
        tx = signed_spend(f"cb_{b1.hash}", h.src.blocks[b1.hash].reward_sats)
        s = h.mine([b2.hash], txs=[tx])
        for block in (b1, b2):
            await h.relay(block)
        h.honest.ibd_pending = {s.hash}
        payload = wire(s)
        payload["transactions"][0]["inputs"][0]["signature_hex"] = "00" * 64
        with self.assertRaises(RuntimeError):
            await h.relay(s, via=h.attacker, payload=payload)
        self.assertIn(s.hash, h.honest.requested_blocks)

    def test_ledger_requires_the_input_key_to_be_the_output_key(self):
        dag = make_dag()
        clock = dag.blocks[dag.genesis_hash].timestamp + 1
        b1 = mine_block(dag, parents=[dag.genesis_hash], timestamp=clock, coinbase_output=CB)
        dag.add_block(b1)
        b2 = mine_block(dag, parents=[b1.hash], timestamp=clock + 1, coinbase_output=OTHER)
        dag.add_block(b2)
        amount = dag.blocks[b1.hash].reward_sats
        # Signed correctly under a different key than the spent output's key.
        forged = signed_spend(f"cb_{b1.hash}", amount, key=PRIV2, key_bytes=P2)
        check_transaction_canonical(forged)  # context-free checks pass
        height = len(dag.virtual_blue_order) - 1
        valid, error, _ = dag.utxo_set.validate_transaction(forged, height)
        self.assertFalse(valid)
        self.assertIn("Input key does not match UTXO key", error)
        honest = signed_spend(f"cb_{b1.hash}", amount)
        self.assertTrue(dag.utxo_set.validate_transaction(honest, height)[0])

    def test_context_free_checks(self):
        good = signed_spend("ab" * 32, 5000)
        check_transaction_canonical(good)
        bad_cases = {
            "bool amount": lambda t: setattr(t.inputs[0], "amount_satk", True),
            "bool vout": lambda t: setattr(t.inputs[0], "prev_vout", True),
            "upper prev_txid": lambda t: setattr(t.inputs[0], "prev_txid", "AB" * 32),
            "short signature": lambda t: setattr(t.inputs[0], "signature_hex", "00" * 63),
            "wrong signature": lambda t: setattr(t.inputs[0], "signature_hex", "01" * 64),
            "spaced key": lambda t: setattr(t.inputs[0], "P_onetime_hex", t.inputs[0].P_onetime_hex[:64] + " 0"),
            "upper output key": lambda t: setattr(t.outputs[0], "P_onetime_hex", "0A" + "BC" * 32),
            "memo type": lambda t: setattr(t.outputs[0], "recipient_tag", 7),
        }
        for name, mutate in bad_cases.items():
            with self.subTest(name):
                tx = signed_spend("ab" * 32, 5000)
                mutate(tx)
                with self.assertRaises(ValueError):
                    check_transaction_canonical(tx)


class TimestampMillisecondsJ3(unittest.IsolatedAsyncioTestCase):
    def test_parent_rule_uses_committed_milliseconds(self):
        dag = make_dag()
        t = dag.blocks[dag.genesis_hash].timestamp
        parent = mine_block(dag, parents=[dag.genesis_hash], timestamp=t + 2.0008, coinbase_output=CB)
        dag.add_block(parent)
        same_ms_lower_fraction = mine_block(
            dag, parents=[parent.hash], timestamp=t + 2.0001, coinbase_output=CB
        )
        self.assertEqual(int(same_ms_lower_fraction.timestamp * 1000), int(parent.timestamp * 1000))
        self.assertTrue(dag.add_block(same_ms_lower_fraction))
        earlier_ms = mine_block(dag, parents=[parent.hash], timestamp=t + 1.999, coinbase_output=OTHER)
        with self.assertRaises(ValueError) as caught:
            dag.add_block(earlier_ms)
        self.assertIn("earlier than any parent timestamp", str(caught.exception))

    async def test_retimestamped_copy_does_not_split_the_victim(self):
        h = _Harness(self)
        t = h.src.blocks[h.src.genesis_hash].timestamp
        b1 = h.mine([h.src.genesis_hash], cb=CB, timestamp=t + 1.0001)
        await h.relay(b1)
        parent = h.mine([b1.hash], cb=CB, timestamp=t + 2.0001)
        child = h.mine([parent.hash], cb=CB, timestamp=parent.timestamp + 0.000001)
        payload = wire(parent)
        payload["timestamp"] = parent.timestamp + 0.0008  # same ms: same hash
        await h.relay(parent, via=h.attacker, payload=payload)
        await h.relay(child)
        self.assertEqual(h.victim.selected_tip, child.hash)
        self.assertEqual(h.victim.state_root(), h.src.state_root())

    def test_template_timestamp_is_whole_ms_and_after_parent(self):
        from consensus.genesis import timestamp_from_ms, timestamp_ms
        from node.daemon import BTCKDaemon

        dag = make_dag()
        future = float(int(time.time()) + 60) + 0.0004
        block = mine_block(dag, parents=[dag.genesis_hash], timestamp=future, coinbase_output=CB)
        dag.add_block(block)
        fake = types.SimpleNamespace(dag=dag)
        value = BTCKDaemon._template_timestamp(fake, [block.hash])
        self.assertEqual(value, timestamp_from_ms(timestamp_ms(value)))
        self.assertEqual(timestamp_ms(value), timestamp_ms(future) + 1)
        now_value = BTCKDaemon._template_timestamp(fake, [dag.genesis_hash])
        self.assertGreaterEqual(timestamp_ms(now_value), int(time.time() * 1000) - 5000)

    def test_millisecond_round_trip(self):
        from consensus.genesis import timestamp_from_ms, timestamp_ms

        for ms in (0, 1, 999, 1000, 1_765_000_000_001, 1_765_000_000_999, 2**44 + 7):
            value = timestamp_from_ms(ms)
            self.assertEqual(timestamp_ms(value), ms)


class FinalityGateIsMonotoneJ2(unittest.TestCase):
    """A heavier but shorter branch that brings the tip's blue score back
    below the activation score must not switch finality off."""

    ACT, FIN = 100, 60

    def setUp(self):
        from node import blockdag as bd

        self.bd = bd
        saved = dict(bd.ACTIVATION_WORK)
        self.addCleanup(lambda: (bd.ACTIVATION_WORK.clear(), bd.ACTIVATION_WORK.update(saved)))

    def test_score_drop_keeps_finality(self):
        dag = make_dag()
        dag.network = replace(
            dag.network, merge_depth=3600, finality_depth=self.FIN,
            depth_rules_activation_blue_score=self.ACT,
        )
        g = dag.genesis_hash
        clock = dag.blocks[g].timestamp
        nonce = [0]

        def mine(parents, ts):
            block = mine_block(dag, parents=list(parents), timestamp=ts,
                               coinbase_output=CB, nonce=nonce[0])
            nonce[0] = block.nonce + 1
            return block

        tip = g
        for _ in range(self.ACT + 10):
            clock += 1
            block = mine([tip], clock)
            self.assertTrue(dag.add_block(block))
            tip = block.hash
        by_score = {dag.blocks[h].blue_score: h for h in dag.get_selected_parent_chain(tip)}
        self.bd.ACTIVATION_WORK[dag.network.chain_id] = (
            self.ACT, dag.blocks[by_score[self.ACT]].blue_work
        )
        self.assertTrue(dag._finality_active())

        # Step 1 (allowed by R2): heavier, shorter branch from within FIN.
        parent = by_score[dag.blocks[tip].blue_score - self.FIN]
        ts = dag.blocks[parent].timestamp
        for _ in range(49):
            ts += 0.001
            block = mine([parent], ts)
            dag.add_block(block)
            parent = block.hash
            if dag.selected_tip == parent:
                break
        self.assertEqual(dag.selected_tip, parent)
        self.assertLess(dag.blocks[dag.selected_tip].blue_score, self.ACT)
        self.assertTrue(dag._finality_active())

        # Step 2: a deep branch must still be refused.
        parent = by_score[5]
        ts = dag.blocks[parent].timestamp
        with self.assertRaises(ValueError) as caught:
            for _ in range(400):
                ts += 0.001
                block = mine([parent], ts)
                dag.add_block(block)
                parent = block.hash
        self.assertIn("finality", str(caught.exception))


class HeaderTypesJ5(unittest.TestCase):
    def test_float_version_is_refused_on_local_paths(self):
        dag = make_dag()
        block = mine_block(
            dag, parents=[dag.genesis_hash],
            timestamp=dag.blocks[dag.genesis_hash].timestamp + 1, coinbase_output=CB,
        )
        for field, value in (("version", float(block.version)), ("version", True),
                             ("nonce", float(block.nonce)), ("timestamp", float("nan"))):
            with self.subTest(field=field, value=value):
                original = getattr(block, field)
                setattr(block, field, value)
                try:
                    with self.assertRaises(ValueError):
                        dag._validate_block(block, verify_header_hash=False)
                finally:
                    setattr(block, field, original)
        self.assertTrue(dag.add_block(block))


def junk_inputs_tx(n):
    tx = StealthTransaction(
        version=1,
        inputs=[TxInput(prev_txid="ab" * 32, prev_vout=i, amount_satk=1,
                        P_onetime_hex=P.hex(), signature_hex="01" * 64) for i in range(n)],
        outputs=[TxOutput(amount_satk=1, R_ephem_hex=R.hex(), P_onetime_hex=P.hex())],
        lock_time=0,
    )
    tx.finalize()
    return tx


class Round5(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._maturity = utxo_module.get_regular_coinbase_maturity_blocks
        utxo_module.get_regular_coinbase_maturity_blocks = lambda height: 1

    def tearDown(self):
        utxo_module.get_regular_coinbase_maturity_blocks = self._maturity

    def _count_signature_checks(self):
        from node import blockdag as bd
        calls = [0]
        originals = (bd.check_transaction_canonical, p2p.check_transaction_canonical)

        def counting(tx, **kwargs):
            calls[0] += 1
            return originals[0](tx, **kwargs)

        bd.check_transaction_canonical = p2p.check_transaction_canonical = counting
        self.addCleanup(lambda: (setattr(bd, "check_transaction_canonical", originals[0]),
                                 setattr(p2p, "check_transaction_canonical", originals[1])))
        return calls

    async def test_k1_input_limit_before_any_signature_work(self):
        from node.blockdag import MAX_BLOCK_INPUTS

        calls = self._count_signature_checks()
        h = _Harness(self)
        b1 = h.mine([h.src.genesis_hash])
        too_many = junk_inputs_tx(MAX_BLOCK_INPUTS + 1)
        # Direct admission (parents known).
        dag = make_dag()
        dag.add_block(b1)
        big = mine_block(dag, parents=[b1.hash], timestamp=b1.timestamp + 1,
                         coinbase_output=OTHER, transactions=[too_many])
        with self.assertRaises(ValueError) as caught:
            dag.add_block(big)
        self.assertIn("input limit", str(caught.exception))
        # Orphan path (b1 unknown to the victim).
        with self.assertRaises(ValueError) as caught:
            await h.relay(big)
        self.assertIn("input limit", str(caught.exception))
        self.assertNotIn(big.hash, h.net.orphan_pool)
        self.assertEqual(calls[0], 0)

    async def test_k1_pooling_an_orphan_verifies_no_signature(self):
        from node.blockdag import MAX_BLOCK_INPUTS
        from privacy import wallet_engine as we
        from node import utxo_set as us
        calls = [0]
        original = we.schnorr_verify

        def counting(*args):
            calls[0] += 1
            return original(*args)

        we.schnorr_verify = us.schnorr_verify = counting
        self.addCleanup(lambda: (setattr(we, "schnorr_verify", original),
                                 setattr(us, "schnorr_verify", original)))
        h = _Harness(self)
        b1 = h.mine([h.src.genesis_hash])
        dag = make_dag()
        dag.add_block(b1)
        big = mine_block(dag, parents=[b1.hash], timestamp=b1.timestamp + 1,
                         coinbase_output=OTHER, transactions=[junk_inputs_tx(MAX_BLOCK_INPUTS)])
        calls[0] = 0
        await h.relay(big)  # orphan: b1 unknown to the victim
        self.assertIn(big.hash, h.net.orphan_pool)
        self.assertEqual(calls[0], 0)

    async def test_k1_pooled_orphan_is_not_verified_again(self):
        calls = self._count_signature_checks()
        h = _Harness(self)
        b1 = h.mine([h.src.genesis_hash], cb=CB)
        b2 = h.mine([b1.hash])
        tx = signed_spend(f"cb_{b1.hash}", h.src.blocks[b1.hash].reward_sats)
        b3 = h.mine([b2.hash], txs=[tx])
        await h.relay(b1)
        await h.relay(b3)              # orphan: b2 missing
        self.assertIn(b3.hash, h.net.orphan_pool)
        first = calls[0]
        for _ in range(5):
            await h.relay(b3)
        self.assertEqual(calls[0], first)
        await h.relay(b2)
        self.assertEqual(h.victim.selected_tip, h.src.selected_tip)

    async def test_k2_malleated_copy_keeps_waiting_children(self):
        h = _Harness(self)
        b1 = h.mine([h.src.genesis_hash], cb=CB)
        b2 = h.mine([b1.hash])
        tx = signed_spend(f"cb_{b1.hash}", h.src.blocks[b1.hash].reward_sats)
        s = h.mine([b2.hash], txs=[tx])
        child = h.mine([s.hash])
        for block in (b1, b2):
            await h.relay(block)
        await h.relay(child)           # waits for s
        self.assertIn(child.hash, h.net.orphan_pool)
        payload = wire(s)
        payload["transactions"][0]["inputs"][0]["signature_hex"] = "00" * 64
        with self.assertRaises(RuntimeError):
            await h.relay(s, via=h.attacker, payload=payload)
        self.assertIn(child.hash, h.net.orphan_pool)
        await h.relay(s)
        self.assertEqual(h.victim.selected_tip, child.hash)

    def test_k4_outputs_must_be_compressed_points(self):
        for key in ("ab" * 32, "04" + "ab" * 32, "02" + "ab" * 31):
            with self.subTest(key=key):
                tx = signed_spend("ab" * 32, 5000)
                tx.outputs[0].P_onetime_hex = key
                tx.inputs[0].signature_hex = schnorr_sign(PRIV, tx.compute_sighash(), b"\x05" * 32).hex()
                tx.finalize()
                with self.assertRaises(ValueError):
                    check_transaction_canonical(tx)

    def test_k4_wallet_writes_invoice_keys_in_lower_case(self):
        from privacy.wallet_engine import StealthWallet
        import inspect
        source = inspect.getsource(StealthWallet.create_and_sign_transfer_to_output)
        self.assertIn("R_ephem_hex, P_onetime_hex = r_bytes.hex(), p_bytes.hex()", source)

    def test_k6_activation_mismatch_fails_at_startup(self):
        from node import blockdag as bd
        saved = dict(bd.ACTIVATION_WORK)
        self.addCleanup(lambda: (bd.ACTIVATION_WORK.clear(), bd.ACTIVATION_WORK.update(saved)))
        net = make_dag().network
        bd.ACTIVATION_WORK[net.chain_id] = (net.depth_rules_activation_blue_score + 1, 1)
        with self.assertRaises(RuntimeError):
            BlockDAG(network=net)


if __name__ == "__main__":
    unittest.main()
