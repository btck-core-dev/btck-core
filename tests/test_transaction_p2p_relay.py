"""Transactions originate at a non-mining node; only a remote peer mines them."""
import asyncio
import copy
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock, Mock

from tests import test_exchange_wallet_rpc as fixtures
from node.daemon import BTCKDaemon
from node.rpc_client import InProcessNodeRPCClient
from node.utxo_set import UTXOEntry
from p2p.p2p_network import PeerConnection, INITIAL_PEER_SCORE
from privacy.wallet_engine import StealthWallet, transaction_to_dict
from privacy.stealth_address import StealthKeyPair
from tests.pow_helpers import mine_block,block_rpc_params


class TransactionRelayTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.ExchangeWalletTests.asyncSetUp
    asyncTearDown=fixtures.ExchangeWalletTests.asyncTearDown

    async def wait_for(self,predicate):
        for _ in range(500):
            if predicate():return
            await asyncio.sleep(0.01)
        self.fail('Expected cross-node propagation did not complete')

    def peer_node(self,name):
        node=BTCKDaemon(network='simnet',host='127.0.0.1',port=0,p2p_port=0,seed_peers=[],data_root=str(self.path.parent/name))
        point=('ab'*32,0)
        node.dag.utxo_set.utxos[point]=copy.deepcopy(self.faucet_entry)
        node.dag.utxo_set._block_created_undo.setdefault(node.dag.genesis_hash,[]).append(point)
        node.dag.issued_supply_sats+=self.faucet_entry.amount_satk
        return node

    def transfer(self,destination,point=None):
        sender=StealthWallet(self.sender.keypair)
        # Explicit faucet UTXO fixture, independent of wallet-RPC persistence.
        from privacy.wallet_engine import UTXO
        entry=self.faucet_entry
        sender.utxos=[UTXO(point or 'ab'*32,0,entry.amount_satk,entry.R_ephem_hex,entry.P_onetime_hex,0,False,0,'standard')]
        return sender.create_and_sign_transfer(destination,1000000,1000,current_height=0)

    async def remote_mine(self,node,other_nodes):
        rpc=InProcessNodeRPCClient(node);template=await rpc.call('getBlockTemplate')
        from privacy.wallet_engine import transaction_from_dict
        block=mine_block(node.dag,parents=template['parents'],timestamp=template['timestamp'],
            coinbase_output=StealthKeyPair.generate_one_time_stealth_output(self.sender.address),
            transactions=[transaction_from_dict(tx) for tx in template['transactions']])
        params=block_rpc_params(block);params['transactions']=template['transactions']
        self.assertTrue((await rpc.call('submitBlock',params))['accepted'])
        await self.wait_for(lambda:all(block.hash in n.dag.blocks for n in other_nodes))
        return block

    async def test_three_nodes_nonminer_wallet_remote_miner_and_independent_recipient(self):
        miner=self.peer_node('miner');observer=self.peer_node('observer')
        for node in (self.node,miner,observer):await node.start()
        try:
            await miner.p2p.connect_to_peer('127.0.0.1:'+str(self.node.p2p.server.sockets[0].getsockname()[1]))
            await observer.p2p.connect_to_peer('127.0.0.1:'+str(miner.p2p.server.sockets[0].getsockname()[1]))
            await self.wait_for(lambda:len(miner.p2p.peers)==2 and all(p.handshake_complete and p.tx_relay for p in miner.p2p.peers.values()))
            address=await self.wallet.call('getnewaddress',['exchange-customer'])
            deposit=self.transfer(address)
            result=await self.rpc.call('submitTransaction',{'transaction':transaction_to_dict(deposit)})
            self.assertGreater(result['relay_peers'],0)
            await self.wait_for(lambda:deposit.txid in miner.mempool and deposit.txid in observer.mempool)
            await self.remote_mine(miner,[self.node,observer])
            self.assertEqual(str(await self.wallet.call('getbalance')),'0.01')
            recipient=StealthWallet.generate()
            txid=await self.wallet.call('sendtoaddress',[recipient.address,'0.004'],idempotency_key='remote-mining-payment')
            await self.wait_for(lambda:txid in miner.mempool and txid in observer.mempool)
            await self.remote_mine(miner,[self.node,observer])
            self.assertEqual((await self.wallet.call('gettransaction',[txid]))['confirmations'],1)
            recipient.scan_chain_outputs((await InProcessNodeRPCClient(observer).call('getUTXOSet'))['outputs'])
            self.assertEqual(recipient.get_balance_satk(),400000)
            for node in (self.node,miner,observer):
                self.assertEqual(node.dag.utxo_set.total_value_sats(),node.dag.issued_supply_sats)
        finally:
            for node in (observer,miner,self.node):await node.stop()

    async def test_existing_mempool_is_announced_to_a_new_peer(self):
        other=self.peer_node('late-peer')
        await self.node.start();await other.start()
        try:
            tx=self.transfer(StealthWallet.generate().address)
            result=await self.rpc.call('submitTransaction',{'transaction':transaction_to_dict(tx)})
            self.assertEqual(result['relay_peers'],0)
            await other.p2p.connect_to_peer('127.0.0.1:'+str(self.node.p2p.server.sockets[0].getsockname()[1]))
            await self.wait_for(lambda:tx.txid in other.mempool)
        finally:await other.stop();await self.node.stop()

    async def test_legacy_peer_does_not_receive_transaction_messages(self):
        peer=PeerConnection(None,Mock(),'127.0.0.1:9',self.node.network.p2p_magic)
        peer.handshake_complete=True;peer.send_msg=AsyncMock();self.node.p2p.peers[peer.peer_addr]=peer
        self.assertEqual(await self.node.p2p.broadcast_transaction('a'*64),0)
        peer.send_msg.assert_not_awaited()

    async def test_invalid_signature_is_not_relayed_or_admitted(self):
        tx=self.transfer(StealthWallet.generate().address)
        tx.inputs[0].signature_hex='00'*64;tx.finalize()
        peer=PeerConnection(None,Mock(),'127.0.0.1:9',self.node.network.p2p_magic)
        peer.handshake_complete=True;peer.tx_relay=True;peer.send_msg=AsyncMock()
        peer.tx_requested[tx.txid]=__import__('time').monotonic()+30
        await self.node.p2p._process_msg(peer,{'type':'TX','payload':{'transaction':transaction_to_dict(tx)}})
        self.assertNotIn(tx.txid,self.node.mempool)
        self.assertLess(peer.score,INITIAL_PEER_SCORE)

    async def test_revalidation_reuses_only_bound_valid_proofs_and_rejects_mutation(self):
        self.node.dag.utxo_set.utxos[('cd'*32,0)]=copy.deepcopy(self.faucet_entry)
        self.node.dag.issued_supply_sats+=self.faucet_entry.amount_satk
        first=self.transfer(StealthWallet.generate().address)
        second=self.transfer(StealthWallet.generate().address,point='cd'*32)
        original=self.node.dag.utxo_set.validate_transaction
        with patch.object(self.node.dag.utxo_set,'validate_transaction',wraps=original) as verifier:
            self.node.submit_transaction(first);self.node.submit_transaction(second)
            self.assertEqual(verifier.call_count,2)
            self.node._revalidate_mempool()
            self.assertEqual(verifier.call_count,2)
            first.outputs[0].amount_satk-=1
            self.node._revalidate_mempool()
            self.assertNotIn(first.txid,self.node.mempool)
            self.assertIn(second.txid,self.node.mempool)
            self.assertGreater(verifier.call_count,2)

    async def test_inventory_request_window_is_bounded(self):
        from p2p.p2p_network import MAX_TX_REQUESTS
        peer=PeerConnection(None,Mock(),'127.0.0.1:9',self.node.network.p2p_magic)
        peer.handshake_complete=True;peer.tx_relay=True;peer.send_msg=AsyncMock()
        await self.node.p2p._process_msg(peer,{'type':'TX_INV','payload':{'txids':[f'{i:064x}' for i in range(64)]}})
        self.assertEqual(len(peer.tx_requested),MAX_TX_REQUESTS)
        self.assertEqual(peer.send_msg.await_count,MAX_TX_REQUESTS)

    async def test_remote_signature_budget_holds_without_admission(self):
        tx=self.transfer(StealthWallet.generate().address)
        self.node._relay_signature_tokens=0
        # Test the depleted bucket, not wall time since fixture construction.
        # Single-core CI may legitimately replenish tokens while preparing keys.
        with patch('node.daemon.time', wraps=__import__('time')) as clock:
            clock.monotonic.return_value=self.node._relay_budget_time
            result=await self.node.accept_relayed_transaction(tx)
        self.assertFalse(result['accepted']);self.assertTrue(result['retryable'])
        self.assertEqual(self.node.mempool,{})

    async def test_template_keeps_native_input_work_bounded(self):
        tx=self.transfer(StealthWallet.generate().address)
        for i in range(200):
            item=copy.deepcopy(tx);item.txid=f'{i:064x}';self.node.mempool[item.txid]=item
        template=await self.rpc.call('getBlockTemplate')
        self.assertLessEqual(sum(len(t['inputs']) for t in template['transactions']),128)
        self.assertLessEqual(len(json.dumps(template['transactions'])),1024*1024)
        self.assertLess(len(template['transactions']),len(self.node.mempool))

    async def test_changed_input_during_worker_validation_cannot_be_admitted(self):
        tx=self.transfer(StealthWallet.generate().address)
        original=self.node.dag.utxo_set.validate_transaction
        started=threading.Event();release=threading.Event()
        def slow(*args,**kwargs):
            started.set();release.wait(5);return original(*args,**kwargs)
        with patch.object(self.node.dag.utxo_set,'validate_transaction',slow):
            task=asyncio.create_task(self.node._admit_transaction_async(tx))
            for _ in range(100):
                if started.is_set():break
                await asyncio.sleep(0.01)
            self.assertTrue(started.is_set())
            entry=self.node.dag.utxo_set.utxos.pop(('ab'*32,0))
            release.set()
            with self.assertRaisesRegex(ValueError,'Input state changed'):await task
            self.node.dag.utxo_set.utxos[('ab'*32,0)]=entry
        self.assertNotIn(tx.txid,self.node.mempool)
