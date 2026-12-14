"""Permanently invalid blocks (merge depth / merge-set size) are remembered and penalized."""
import asyncio
import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

from node.blockdag import BlockDAG
from p2p import p2p_network as p2p
from privacy.stealth_address import StealthKeyPair
from privacy.wallet_engine import transaction_to_dict
from tests.pow_helpers import mine_block


def wire(block):
    return {'hash': block.hash, 'version': block.version, 'chain_id': block.chain_id,
            'parents': block.parents, 'timestamp': block.timestamp, 'bits': block.bits,
            'nonce': block.nonce, 'payload_hash': block.payload_hash.hex(),
            'coinbase_output': [v.hex() for v in block.coinbase_output],
            'transactions': [transaction_to_dict(tx) for tx in block.transactions]}


class PermanentInvalidBlocks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.source = BlockDAG(network='simnet'); self.target = BlockDAG(network='simnet')
        for d in (self.source, self.target):
            d.network = replace(d.network, merge_depth=3, finality_depth=12, depth_rules_activation_blue_score=0)
        self.net = p2p.P2PNetwork(self.target)
        self.peer = p2p.PeerConnection(None, Mock(), '127.0.0.9:9', self.net.network_magic)
        self.peer.handshake_complete = True; self.peer.send_msg = AsyncMock()
        self.net.peers[self.peer.peer_addr] = self.peer
        self.address = StealthKeyPair().get_public_stealth_address(); self.t = 1788912100.0

    def mine(self, parents):
        self.t += 1
        return mine_block(self.source, parents=parents, timestamp=self.t,
                          coinbase_output=StealthKeyPair.generate_one_time_stealth_output(self.address))

    async def msg(self, kind, payload):
        await self.net._process_msg(self.peer, {'type': kind, 'payload': payload})

    async def build_main(self, n):
        g = self.source.genesis_hash; chain = [g]
        for _ in range(n):
            b = self.mine([chain[-1]]); self.assertTrue(self.source.add_block(b))
            await self.msg('BLOCK', wire(b)); chain.append(b.hash)
        self.assertEqual(self.target.selected_tip, chain[-1])
        return chain

    async def test_old_parent_block_is_remembered_penalized_and_repeat_bans(self):
        chain = await self.build_main(8)
        bad = self.mine([chain[-1], chain[1]])
        score = self.peer.score
        with self.assertRaises(RuntimeError):
            await self.msg('BLOCK', wire(bad))
        self.assertIn(bad.hash, self.net._invalid_blocks)
        self.assertNotIn(bad.hash, self.target.blocks)
        self.assertEqual(self.peer.score, score + p2p.PERMANENT_INVALID_PENALTY)
        with patch.object(self.target, 'add_block', side_effect=AssertionError('must not re-validate')):
            with self.assertRaisesRegex(ValueError, 'already rejected'):
                await self.msg('BLOCK', wire(bad))
        self.assertTrue(self.peer.banned)

    async def test_child_of_invalid_block_is_dropped_without_admission(self):
        # An attacker DAG without the depth rules accepts the bad block, so a
        # real, correctly hashed child of it can be mined.
        attacker = BlockDAG(network='simnet')  # no depth rules configured
        chain = await self.build_main(8)
        for h in chain[1:]:
            self.assertTrue(attacker.add_block(self.source.blocks[h]))
        bad = self.mine([chain[-1], chain[1]])
        self.assertTrue(attacker.add_block(bad))
        self.t += 1
        child = mine_block(attacker, parents=[bad.hash], timestamp=self.t,
                           coinbase_output=StealthKeyPair.generate_one_time_stealth_output(self.address))
        with self.assertRaises(RuntimeError):
            await self.msg('BLOCK', wire(bad))
        self.peer.score = p2p.INITIAL_PEER_SCORE; self.peer.banned = False
        with patch.object(self.target, 'add_block', side_effect=AssertionError('must not admit')):
            with self.assertRaisesRegex(ValueError, 'descends from a permanently invalid block'):
                await self.msg('BLOCK', wire(child))
        self.assertIn(child.hash, self.net._invalid_blocks)
        self.assertNotIn(child.hash, self.net.orphan_pool)
        self.assertEqual(self.peer.score, p2p.INITIAL_PEER_SCORE + p2p.PERMANENT_INVALID_PENALTY)

    async def test_normal_blocks_still_accepted_and_penalty_unchanged_for_other_errors(self):
        chain = await self.build_main(5)
        ok = self.mine([chain[-1]]); self.assertTrue(self.source.add_block(ok))
        await self.msg('BLOCK', wire(ok))
        self.assertIn(ok.hash, self.target.blocks)
        self.assertEqual(len(self.net._invalid_blocks), 0)

    async def test_admission_penalties_by_error_kind(self):
        # r5 (internal audit F10): finality is tip-dependent and local failures
        # are not the peer's fault; neither costs score nor is remembered.
        chain = await self.build_main(3)
        cases = ((ValueError('Block violates finality: adopting it would reorganize'), 0),
                 (RuntimeError('storage unavailable'), 0),
                 (ValueError('Consensus failure applying block x: bad spend'), -15))
        for exc, delta in cases:
            block = self.mine([chain[-1]])
            self.peer.score = p2p.INITIAL_PEER_SCORE
            with patch.object(self.net, 'block_acceptor', side_effect=exc):
                with self.assertRaises(RuntimeError):
                    await self.msg('BLOCK', wire(block))
            self.assertEqual(self.peer.score, p2p.INITIAL_PEER_SCORE + delta, exc)
            self.assertNotIn(block.hash, self.net._invalid_blocks)

    async def test_zero_work_child_of_invalid_is_not_cached(self):
        # r5 (internal audit F5): a header without valid proof of work must not
        # occupy (or evict from) the bounded cache.
        invalid = 'ab' * 32
        self.net._remember_invalid(invalid)
        from consensus.pow import hash_meets_target
        from node.blockdag import DAGBlock
        cb = StealthKeyPair.generate_one_time_stealth_output(self.address)
        net = self.target.network
        bits = self.target.expected_bits([self.target.genesis_hash])
        for nonce in range(10000):
            fake = DAGBlock(parents=[invalid], timestamp=self.t, bits=bits, nonce=nonce,
                            coinbase_output=cb, version=net.block_version, chain_id=net.chain_id)
            if not hash_meets_target(bytes.fromhex(fake.hash), fake.bits, net.pow_limit_bits):
                break
        else:
            self.skipTest('simnet target too easy to build a failing header')
        with self.assertRaisesRegex(ValueError, 'descends from a permanently invalid block'):
            await self.msg('BLOCK', wire(fake))
        self.assertNotIn(fake.hash, self.net._invalid_blocks)
        self.assertEqual(list(self.net._invalid_blocks), [invalid])

    async def test_orphans_of_invalid_parent_are_dropped_and_never_requested(self):
        # r5 (internal audit F6).
        chain = await self.build_main(4)
        hidden = self.mine([chain[-1]]); self.assertTrue(self.source.add_block(hidden))
        child = self.mine([hidden.hash]); self.assertTrue(self.source.add_block(child))
        await self.msg('BLOCK', wire(child))
        self.assertIn(child.hash, self.net.orphan_pool)
        self.net._remember_invalid(hidden.hash)
        self.assertNotIn(child.hash, self.net.orphan_pool)
        self.assertIn(child.hash, self.net._invalid_blocks)
        self.assertNotIn(hidden.hash, self.net.orphans_by_parent)
        fresh = p2p.PeerConnection(None, Mock(), '127.0.0.10:9', self.net.network_magic)
        fresh.handshake_complete = True; fresh.send_msg = AsyncMock()
        self.net._queue_missing_roots(fresh, child.hash)
        self.assertNotIn(hidden.hash, fresh.parent_queue)
        await self.net._resume_orphan_dependencies(fresh)
        requested = [c.args for c in fresh.send_msg.await_args_list if c.args[0] == 'GET_BLOCK']
        self.assertFalse(requested)

    async def test_repeat_offender_is_banned_across_reconnects(self):
        # r5 (internal audit F3): drive the real listen loop; the offending
        # message closes the connection, the second strike bans the host.
        net = self.net; net.running = True
        invalid = 'ab' * 32
        net._remember_invalid(invalid)
        hs = {'network': net.network.name, 'chain_id': net.network.chain_id,
              'consensus_fingerprint': net.network.consensus_fingerprint,
              'genesis_hash': self.target.genesis_hash, 'blue_score': 0,
              'version': p2p.P2P_PROTOCOL_VERSION}

        def line(kind, payload):
            return (json.dumps({'magic': net.network_magic, 'type': kind, 'payload': payload}) + '\n').encode()

        async def connect(port):
            reader = asyncio.StreamReader()
            for m in (line('HANDSHAKE', hs), line('BLOCK', {'hash': invalid})):
                reader.feed_data(m)
            reader.feed_eof()
            writer = Mock(); writer.drain = AsyncMock(); writer.wait_closed = AsyncMock()
            peer = p2p.PeerConnection(reader, writer, f'10.9.9.9:{port}', net.network_magic)
            net.peers[peer.peer_addr] = peer
            await net._peer_listen_loop(peer)
            return peer

        first = await connect(1000)
        self.assertFalse(first.banned)
        self.assertNotIn('10.9.9.9', net.banned_addrs)
        second = await connect(1001)
        self.assertTrue(second.banned)
        self.assertIn('10.9.9.9', net.banned_addrs)

    async def test_failing_orphan_never_isolates_the_node(self):
        # r6 (internal review G1): an orphan that fails admission is dropped,
        # and a retained orphan's retry never closes a new peer's connection.
        chain = await self.build_main(3)
        parent = self.mine([chain[-1]]); self.assertTrue(self.source.add_block(parent))
        orphan = self.mine([parent.hash]); self.assertTrue(self.source.add_block(orphan))
        grandchild = self.mine([orphan.hash]); self.assertTrue(self.source.add_block(grandchild))
        await self.msg('BLOCK', wire(orphan))
        await self.msg('BLOCK', wire(grandchild))
        self.assertIn(orphan.hash, self.net.orphan_pool)
        real = self.net.block_acceptor

        def acceptor(block):
            if block.hash == orphan.hash:
                raise ValueError('Block violates finality: adopting it would reorganize')
            return real(block)

        with patch.object(self.net, 'block_acceptor', side_effect=acceptor):
            await self.msg('BLOCK', wire(parent))
            self.assertIn(parent.hash, self.target.blocks)
            self.assertNotIn(orphan.hash, self.net.orphan_pool)
            self.assertNotIn(grandchild.hash, self.net.orphan_pool)
            self.assertNotIn(orphan.hash, self.net._invalid_blocks)
            for i in range(3):
                peer = p2p.PeerConnection(None, Mock(), f'127.0.0.{20 + i}:9', self.net.network_magic)
                peer.handshake_complete = True; peer.send_msg = AsyncMock()
                await self.net._resume_orphan_dependencies(peer)   # must not raise
        # Internal (non-ValueError) failure: retained for retry, retry does not raise.
        other = self.mine([parent.hash]); self.assertTrue(self.source.add_block(other))
        child = self.mine([other.hash]); self.assertTrue(self.source.add_block(child))
        await self.msg('BLOCK', wire(child))
        with patch.object(self.net, 'block_acceptor', side_effect=RuntimeError('disk full')):
            with self.assertRaises(RuntimeError):
                await self.msg('BLOCK', wire(other))
        self.assertIn(child.hash, self.net.orphan_pool)
        with patch.object(self.net, 'block_acceptor', side_effect=RuntimeError('disk full')):
            self.target.add_block(other)
            peer = p2p.PeerConnection(None, Mock(), '127.0.0.30:9', self.net.network_magic)
            peer.handshake_complete = True; peer.send_msg = AsyncMock()
            await self.net._resume_orphan_dependencies(peer)       # logged, not raised

    async def test_direct_finality_failure_drops_waiting_orphans(self):
        # r7 (internal review H5).
        chain = await self.build_main(2)
        parent = self.mine([chain[-1]]); self.assertTrue(self.source.add_block(parent))
        child = self.mine([parent.hash]); self.assertTrue(self.source.add_block(child))
        await self.msg('BLOCK', wire(child))
        self.assertIn(child.hash, self.net.orphan_pool)
        with patch.object(self.net, 'block_acceptor',
                          side_effect=ValueError('Block violates finality: adopting it would reorganize')):
            with self.assertRaises(RuntimeError):
                await self.msg('BLOCK', wire(parent))
        self.assertNotIn(child.hash, self.net.orphan_pool)
        self.assertNotIn(parent.hash, self.net.orphans_by_parent)
        self.assertNotIn(parent.hash, self.net._invalid_blocks)

    async def test_remembered_invalid_hashes_are_never_requested(self):
        # r6 (internal review G4).
        from p2p.managed_sync import ManagedSyncNetwork, BoundedPeerConnection, MAX_RECOVERY_ROOT_ATTEMPTS
        X = 'ab' * 32

        def mkpeer(cls, net, addr, **kw):
            w = Mock(); w.is_closing = Mock(return_value=False); w.drain = AsyncMock()
            p = cls(None, w, addr, net.network_magic, **kw)
            p.handshake_complete = True; p.send_msg = AsyncMock(); net.peers[addr] = p
            return p

        def gets(p, kind):
            return [c.args[1] for c in p.send_msg.await_args_list if c.args[0] == kind]

        self.net._remember_invalid(X)
        pa = mkpeer(p2p.PeerConnection, self.net, '10.0.0.1:1')
        await self.net._process_msg(pa, {'type': 'INV', 'payload': {'blocks': [X]}})
        self.assertNotIn({'hash': X}, gets(pa, 'GET_BLOCK'))
        m = ManagedSyncNetwork(BlockDAG(network='simnet'), managed_peers=[], requests_per_second=1000.0)
        m.running = True; m._remember_invalid(X)
        pb = mkpeer(BoundedPeerConnection, m, '10.0.0.2:1', send_timeout=5)
        pb.deferred_gossip[X] = None
        await m._release_deferred_gossip(pb)
        self.assertNotIn({'hash': X}, gets(pb, 'GET_BLOCK'))
        pc = mkpeer(BoundedPeerConnection, m, '10.0.0.3:1', send_timeout=5)
        del m.peers[pb.peer_addr]
        m._orphan_recovery_roots = {X: None}
        await m._pump_ibd_requests(pc)
        self.assertNotIn({'hash': X}, gets(pc, 'GET_BLOCK'))
        self.assertNotIn(X, m._orphan_recovery_roots)
        # An unobtainable (never delivered) root is given up after a budget.
        Y = 'cd' * 32
        m._orphan_recovery_roots = {Y: None}
        for _ in range(MAX_RECOVERY_ROOT_ATTEMPTS + 1):
            pc.requested_blocks.clear(); pc.parent_queue.clear(); m._outstanding.clear()
            await m._pump_ibd_requests(pc)
        self.assertNotIn(Y, m._orphan_recovery_roots)

    def test_classification(self):
        self.assertTrue(p2p.is_permanently_invalid(ValueError('Block violates merge depth: x')))
        self.assertTrue(p2p.is_permanently_invalid(ValueError('Block merge set exceeds the network consensus limit')))
        self.assertFalse(p2p.is_permanently_invalid(ValueError('Block violates finality: adopting it would ...')))
        self.assertFalse(p2p.is_permanently_invalid(RuntimeError('Block violates merge depth')))
        # r7 (internal review H2): only errors that depend solely on the
        # committed parent set are permanent.
        for message in ('Block target bits do not match DAA: 0x1 != 0x2',
                        'Block timestamp must be greater than every parent timestamp',
                        'Block proof of work does not meet target',
                        'Block payload commitment does not match its transactions',
                        'Coinbase output must contain two compressed secp256k1 points',
                        'Unsupported block version: 1',
                        'Block timestamp is too far in the future',
                        'Parent block x not found in DAG',
                        'Consensus failure applying block x: y'):
            self.assertFalse(p2p.is_permanently_invalid(ValueError(message)), message)

    async def test_malleated_copy_never_poisons_the_honest_block(self):
        # r7 (internal review H2): re-encodings and field changes that keep the
        # header hash are rejected as malformed messages; nothing is cached,
        # no strike is given, and the real block is accepted afterwards.
        from privacy.wallet_engine import StealthTransaction
        junk = StealthTransaction(version=1, inputs=[], outputs=[], lock_time=0); junk.finalize()
        mutations = {
            'junk_transaction_list': lambda w: {**w, 'transactions': [transaction_to_dict(junk)]},
            'payload_hash_33_bytes': lambda w: {**w, 'payload_hash': w['payload_hash'] + '00'},
            'version_as_string': lambda w: {**w, 'version': str(w['version'])},
            'version_as_float': lambda w: {**w, 'version': float(w['version'])},
            'coinbase_split_32_34': lambda w: {**w, 'coinbase_output': [
                w['coinbase_output'][0][:-2], w['coinbase_output'][0][-2:] + w['coinbase_output'][1]]},
            'bits_as_string': lambda w: {**w, 'bits': str(w['bits'])},
            'parent_upper_case': lambda w: {**w, 'parents': [p.upper() for p in w['parents']]},
        }
        chain = await self.build_main(2)
        tip = chain[-1]
        for name, mutate in mutations.items():
            block = self.mine([tip]); self.assertTrue(self.source.add_block(block))
            attacker = p2p.PeerConnection(None, Mock(), '10.0.0.66:1', self.net.network_magic)
            attacker.handshake_complete = True; attacker.send_msg = AsyncMock()
            with self.assertRaises(ValueError, msg=name):
                await self.net._process_msg(attacker, {'type': 'BLOCK', 'payload': mutate(wire(block))})
            self.assertNotIn(block.hash, self.net._invalid_blocks, name)
            self.assertNotIn(block.hash, self.target.blocks, name)
            self.assertNotIn('10.0.0.66', self.net._invalid_relay_strikes, name)
            score = self.peer.score
            await self.msg('BLOCK', wire(block))
            self.assertIn(block.hash, self.target.blocks, name)
            self.assertGreaterEqual(self.peer.score, score, name)
            tip = block.hash

    def test_memory_is_bounded(self):
        with patch.object(p2p, 'MAX_REMEMBERED_INVALID_BLOCKS', 3):
            for i in range(5):
                self.net._remember_invalid(f'{i:064x}')
        self.assertEqual(list(self.net._invalid_blocks), [f'{i:064x}' for i in (2, 3, 4)])


if __name__ == '__main__':
    unittest.main()
