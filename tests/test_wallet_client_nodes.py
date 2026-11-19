"""Actual CLI/GUI transport integration against isolated native HTTP nodes."""
import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import btck_cli
from wallet_node_connection import WalletNodeSession, configuration
from node.rpc_client import RPCError
from node.rpc_pool import WalletNodePool
from privacy.wallet_engine import StealthWallet
from tests import test_exchange_wallet_rpc as fixtures


class ClientNodeTests(unittest.IsolatedAsyncioTestCase):
    mine = fixtures.ExchangeWalletTests.mine
    deposit = fixtures.ExchangeWalletTests.deposit

    async def asyncSetUp(self):
        await fixtures.ExchangeWalletTests.asyncSetUp(self)
        await self.node.start()
        self.url = 'http://127.0.0.1:'+str(self.node.server.sockets[0].getsockname()[1])+'/rpc'
        self.identity = dict(self.wallet.identity)
        self.approved = patch.dict(btck_cli.APPROVED_NETWORKS, {'simnet':self.identity})
        self.approved.start()

    async def asyncTearDown(self):
        self.approved.stop()
        await self.node.stop()
        await fixtures.ExchangeWalletTests.asyncTearDown(self)

    def args(self, urls=None):
        return SimpleNamespace(node_url=urls or [self.url],node_token_file=None,
            node_network='simnet',timeout=10,sync_page_size=1,sync_workers=1)

    async def test_real_cli_scan_uses_backup_node_and_no_public_edge(self):
        address = await self.wallet.call('getnewaddress',['native-client'])
        await self.deposit(address)
        native = StealthWallet(self.wallet.keys[1])
        args = self.args(['http://127.0.0.1:1/rpc',self.url])
        with patch.object(btck_cli,'urlopen',side_effect=AssertionError('fixed public edge must not be used')):
            snapshot, identity = await asyncio.to_thread(btck_cli.scan_wallet,args,native)
        self.assertEqual(identity,self.identity)
        self.assertEqual(native.get_balance_satk(),1_000_000)
        self.assertEqual(snapshot['selected_height'],1)
        self.assertEqual(args._accepted_node_cursor['next_height'],2)
        self.assertIsNone(args._node_session)

    async def test_wrong_network_holds_and_preserves_owned_outputs(self):
        native = StealthWallet.generate()
        before = list(native.utxos)
        args = self.args();args.node_network='mainnet'
        with self.assertRaises(btck_cli.CLIError):
            await asyncio.to_thread(btck_cli.scan_wallet,args,native)
        self.assertEqual(native.utxos,before)

    async def test_gui_tip_uses_configured_node_without_public_edge(self):
        environment={'BTCK_WALLET_NODE_URLS':json.dumps(['http://127.0.0.1:1/rpc',self.url]),
                     'BTCK_WALLET_NODE_TOKEN_FILES':'[]','BTCK_WALLET_NODE_NETWORK':'simnet'}
        with patch.dict(os.environ,environment),patch.object(btck_cli,'urlopen',side_effect=AssertionError('public edge')):
            tip = await asyncio.to_thread(btck_cli.fetch_wallet_tip)
        self.assertEqual(tip['network'],self.identity)
        self.assertEqual(tip['tip_hash'],self.node.dag.genesis_hash)

    async def test_signed_package_submits_native_transaction_without_public_relay(self):
        address = await self.wallet.call('getnewaddress',['native-send'])
        await self.deposit(address)
        native = StealthWallet(self.wallet.keys[1])
        native.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        tx = native.create_and_sign_transfer(StealthWallet.generate().address,400_000,10_000,current_height=1)
        package = btck_cli.make_signed_package(tx,self.identity)
        with patch.object(btck_cli,'urlopen',side_effect=AssertionError('public relay')):
            result = await asyncio.to_thread(btck_cli.broadcast_signed_package,self.args(),package)
        self.assertEqual(result['txid'],tx.txid)
        self.assertTrue(result['accepted'])
        self.assertEqual(set(self.node.mempool),{tx.txid})
        result2 = await asyncio.to_thread(btck_cli.broadcast_signed_package,self.args(),package)
        self.assertEqual(result2['txid'],tx.txid)
        self.assertEqual(set(self.node.mempool),{tx.txid})

    async def test_read_only_mainnet_pool_does_not_require_relay_but_cannot_submit(self):
        identity=dict(btck_cli.APPROVED_NETWORKS['mainnet'])
        class Reader:
            async def call(self,method,params):
                if method == 'getInfo':
                    return {'network':identity,'safeguards':{'safe_mode':False}}
                if method == 'getWalletChainAnchor':
                    return {'format':'btck-wallet-anchor-v1','network':identity,**params,'tip_height':0}
                raise AssertionError(method)
        pool=WalletNodePool([Reader()],require_relay=False)
        pool.bind_wallet_anchor(identity,{'height':0,'hash':''})
        self.assertEqual((await pool.call('getInfo'))['network'],identity)
        with self.assertRaisesRegex(RPCError,'Read-only'):
            await pool.call('submitTransaction',{'transaction':{}})
        guarded=WalletNodePool([Reader()])
        guarded.bind_wallet_anchor(identity,{'height':0,'hash':''})
        with self.assertRaises(RPCError):
            await guarded.call('getInfo')


class ClientConfigurationTests(unittest.TestCase):
    def test_bad_environment_never_falls_back_to_public_node(self):
        with patch.dict(os.environ,{'BTCK_WALLET_NODE_URLS':'not-json'}):
            with self.assertRaises(ValueError):
                configuration()

    def test_wrong_token_count_and_duplicate_urls_are_rejected(self):
        with self.assertRaises(ValueError):
            configuration(SimpleNamespace(node_url=['http://127.0.0.1:1'],node_token_file=['one','two']))
        with self.assertRaisesRegex(ValueError,'Duplicate'):
            WalletNodeSession(['http://127.0.0.1:1','http://127.0.0.1:1'],[],btck_cli.APPROVED_NETWORKS['mainnet'])

    def test_credentials_are_not_opened_for_a_remote_endpoint(self):
        with patch('wallet_node_connection._secret',side_effect=AssertionError('must not read credentials')):
            with self.assertRaises(ValueError):
                WalletNodeSession(['http://192.0.2.1/rpc'],['unused'],btck_cli.APPROVED_NETWORKS['mainnet'])
