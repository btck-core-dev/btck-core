"""Persistent wallet acceptance on isolated simnet; no mainnet or real funds."""
import asyncio
import base64
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from decimal import Decimal

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from config.network import DisabledFeatureError
from exchange_wallet.wallet import ExchangeWallet, WalletError, amount_satk
from exchange_wallet.server import WalletRPCServer, json_bytes
from node.daemon import BTCKDaemon
from node.rpc_client import InProcessNodeRPCClient, HTTPNodeRPCClient, RPCError
from node.utxo_set import UTXOEntry
from privacy.stealth_address import StealthKeyPair
from privacy.wallet_engine import StealthWallet, transaction_from_dict, transaction_to_dict
from tests.pow_helpers import mine_block

PASSWORD='simnet-test-only-password'
TOKEN='simnet-rpc-token-at-least-thirty-two-characters'


class ExchangeWalletTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/'wallet.db'
        self.node=BTCKDaemon(network='simnet',host='127.0.0.1',port=0,p2p_port=0,seed_peers=[],data_root=self.temp.name)
        self.rpc=InProcessNodeRPCClient(self.node)
        self.sender=StealthWallet.generate('isolated-faucet')
        r,p=StealthKeyPair.generate_one_time_stealth_output(self.sender.address)
        outpoint=('ab'*32,0)
        self.node.dag.utxo_set.utxos[outpoint]=UTXOEntry(100*100_000_000,p.hex(),r.hex(),0,kind='standard')
        self.node.dag.utxo_set._block_created_undo.setdefault(self.node.dag.genesis_hash,[]).append(outpoint)
        self.node.dag.issued_supply_sats+=100*100_000_000
        self.faucet_entry=copy.deepcopy(self.node.dag.utxo_set.utxos[outpoint])
        self.wallet=ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=1,create=True)

    async def asyncTearDown(self):
        if self.wallet:self.wallet.close()
        self.temp.cleanup()

    def rewind(self, blocks=()):
        fresh=BTCKDaemon(network='simnet',host='127.0.0.1',seed_peers=[],data_root=self.temp.name)
        outpoint=('ab'*32,0)
        fresh.dag.utxo_set.utxos[outpoint]=copy.deepcopy(self.faucet_entry)
        fresh.dag.utxo_set._block_created_undo.setdefault(fresh.dag.genesis_hash,[]).append(outpoint)
        fresh.dag.issued_supply_sats+=self.faucet_entry.amount_satk
        for block in blocks:self.assertTrue(fresh.accept_block(copy.deepcopy(block)))
        self.node.dag=fresh.dag;self.node.p2p.dag=fresh.dag;self.node.mempool={}

    async def mine(self,node=None):
        node=node or self.node
        rpc=InProcessNodeRPCClient(node)
        template=await rpc.call('getBlockTemplate')
        coinbase=StealthKeyPair.generate_one_time_stealth_output(self.sender.address)
        block=mine_block(node.dag,parents=template['parents'],timestamp=template['timestamp'],
                         coinbase_output=coinbase,transactions=[transaction_from_dict(t)for t in template['transactions']])
        self.assertTrue(node.accept_block(block))
        return block

    async def deposit(self,address,satk=1_000_000):
        sender=StealthWallet(self.sender.keypair)
        sender.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        tx=sender.create_and_sign_transfer(address,satk,1000,current_height=len(self.node.dag.virtual_blue_order)-1)
        await self.rpc.call('submitTransaction',{'transaction':transaction_to_dict(tx)})
        block=await self.mine()
        return tx,block

    async def test_explicit_fee_signed_accounted_and_retry_immutable(self):
        address = await self.wallet.call('getnewaddress', ['fees'])
        await self.deposit(address)
        dest = StealthWallet.generate().address
        params = [dest, '0.004', '', {'fee_satk': 25000}]
        txid = await self.wallet.call('sendtoaddress', params, idempotency_key='custom-fee')
        tx = self.node.mempool[txid]
        self.assertEqual(sum(i.amount_satk for i in tx.inputs)-sum(o.amount_satk for o in tx.outputs), 25000)
        self.assertEqual((await self.wallet.call('gettransaction',[txid]))['fee'], Decimal('-0.00025'))
        self.assertEqual(await self.wallet.call('sendtoaddress', params, idempotency_key='custom-fee'), txid)
        with self.assertRaises(WalletError):
            await self.wallet.call('sendtoaddress', [dest,'0.004','',{'fee_satk':26000}], idempotency_key='custom-fee')
        await self.mine()
        self.assertEqual((await self.wallet.call('gettransaction',[txid]))['confirmations'], 1)

    async def test_fee_parameter_rpc_normalizes_before_signature(self):
        address = await self.wallet.call('getnewaddress', ['fee-rpc'])
        await self.deposit(address)
        dest = StealthWallet.generate().address
        server = WalletRPCServer(self.wallet, TOKEN)
        req = {'id':1,'method':'sendtoaddress','params':[dest,'0.004','','fee-key',{'fee_satk':20000}]}
        result = await server.dispatch(req, None)
        self.assertIn('result',result)
        req['params'] = [dest,'0.004','',{'fee_satk':20000}]
        self.assertEqual((await server.dispatch(req,'fee-key'))['result'],result['result'])

    async def test_invalid_fees_do_not_create_withdrawal(self):
        address = await self.wallet.call('getnewaddress', ['invalid-fees'])
        await self.deposit(address)
        dest = StealthWallet.generate().address
        for options in [{'fee_satk':True},{'fee_satk':9999},{'fee_satk':-1},
                        {'fee_satk':2**63},{'fee_satk':'20000'}, {'fee_satk':20000,'extra':1}]:
            with self.assertRaises(WalletError):
                await self.wallet.call('sendtoaddress',[dest,'0.004','',options],idempotency_key='invalid-fee')
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0],0)

    async def test_parameter_key_and_header_share_intent(self):
        address = await self.wallet.call('getnewaddress', ['audit'])
        await self.deposit(address)
        dest = StealthWallet.generate().address
        server = WalletRPCServer(self.wallet, TOKEN)
        req = {'jsonrpc':'2.0', 'id':1, 'method':'sendtoaddress',
               'params':[dest, '0.004', '', 'audit-key']}
        first = await server.dispatch(req, None)
        self.assertIn('result', first)
        req['params'] = req['params'][:3]
        self.assertEqual(first['result'], (await server.dispatch(req, 'audit-key'))['result'])
        req['params'].append('different-key')
        self.assertEqual((await server.dispatch(req, 'audit-key'))['error']['code'], -32602)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0], 1)

    async def test_parameter_key_over_authenticated_http(self):
        address = await self.wallet.call('getnewaddress', ['http-audit'])
        await self.deposit(address)
        server = WalletRPCServer(self.wallet, TOKEN, port=0)
        await server.start(poll=False)
        try:
            body = json_bytes({'jsonrpc':'2.0','id':7,'method':'sendtoaddress',
                               'params':[StealthWallet.generate().address,'0.004','','http-key']})
            reader, writer = await asyncio.open_connection('127.0.0.1', server.port)
            writer.write((f'POST / HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\n'
                          f'Content-Length: {len(body)}\r\n\r\n').encode() + body)
            await writer.drain()
            raw = await reader.read()
            writer.close()
            await writer.wait_closed()
            response = json.loads(raw.split(b'\r\n\r\n',1)[1])
            self.assertIn('result', response)
            self.assertIn(response['result'], self.node.mempool)
        finally:
            server.server.close()
            await server.server.wait_closed()

    async def test_real_deposit_spend_confirmation_and_restart(self):
        address=await self.wallet.call('getnewaddress',['customer'])
        deposit,block=await self.deposit(address)
        self.assertEqual(await self.wallet.call('getbalance'),Decimal('0.01'))
        received=await self.wallet.call('gettransaction',[deposit.txid])
        self.assertEqual(received['confirmations'],1)
        recipient=StealthWallet.generate('recipient')
        txid=await self.wallet.call('sendtoaddress',[recipient.address,'0.004'],idempotency_key='withdraw-1')
        self.assertEqual(len(txid),64)
        self.assertIn(txid,self.node.mempool)
        self.assertEqual(await self.wallet.call('getbalance'),0)
        self.assertEqual((await self.wallet.call('gettransaction',[txid]))['confirmations'],0)
        await self.mine()
        detail=await self.wallet.call('gettransaction',[txid])
        self.assertEqual(detail['confirmations'],1)
        self.assertEqual(detail['fee'],Decimal('-0.0001'))
        self.assertEqual(await self.wallet.call('getbalance'),Decimal('0.0059'))
        recipient.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        self.assertEqual(recipient.get_balance_satk(),400_000)
        self.wallet.close()
        self.wallet=ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.assertEqual(await self.wallet.call('getbalance'),Decimal('0.0059'))
        self.assertEqual(await self.wallet.call('getreceivedbyaddress',[address]),Decimal('0.01'))

    async def test_multiple_deposit_keys_sign_one_transaction(self):
        a=await self.wallet.call('getnewaddress',['a']);b=await self.wallet.call('getnewaddress',['b'])
        await self.deposit(a,600_000);await self.deposit(b,500_000)
        destination=StealthWallet.generate().address
        txid=await self.wallet.call('sendtoaddress',[destination,'0.01'],idempotency_key='multi-owner')
        tx=self.node.mempool[txid]
        self.assertEqual(len(tx.inputs),2)
        self.assertTrue(StealthWallet.verify_transaction(tx))
        await self.mine()
        self.assertEqual((await self.wallet.call('gettransaction',[txid]))['confirmations'],1)

    async def test_concurrent_sends_do_not_double_spend(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        dest=StealthWallet.generate().address
        result=await asyncio.gather(*(self.wallet.call('sendtoaddress',[dest,'0.004'],idempotency_key=k)
                                      for k in ['first','second']),return_exceptions=True)
        self.assertEqual(sum(isinstance(r,str)for r in result),1)
        self.assertEqual(sum(isinstance(r,WalletError)for r in result),1)
        self.assertEqual(len(self.node.mempool),1)

    async def test_same_key_same_transaction_and_changed_request_rejected(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        dest=StealthWallet.generate().address
        txid=await self.wallet.call('sendtoaddress',[dest,'0.004'],idempotency_key='same')
        self.assertEqual(txid,await self.wallet.call('sendtoaddress',[dest,Decimal('0.004')],idempotency_key='same'))
        with self.assertRaisesRegex(WalletError,'different withdrawal'):
            await self.wallet.call('sendtoaddress',[dest,'0.003'],idempotency_key='same')
        self.assertEqual(len(self.node.mempool),1)

    async def test_lost_broadcast_ack_is_uncertain_not_another_payment(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        real=self.wallet.node
        class LoseAck:
            async def call(self,method,params):
                result=await real.call(method,params)
                if method=='submitTransaction':raise RPCError('synthetic lost ack')
                return result
        self.wallet.node=LoseAck()
        dest=StealthWallet.generate().address
        with self.assertRaisesRegex(WalletError,'unknown'):
            await self.wallet.call('sendtoaddress',[dest,'0.004'],idempotency_key='lost-ack')
        row=self.wallet.db.execute('SELECT * FROM withdrawals').fetchone()
        self.assertEqual(row['state'],'unknown');self.assertEqual(len(self.node.mempool),1)
        self.wallet.node=real
        self.assertEqual(await self.wallet.call('getbalance'),0)
        self.assertEqual(await self.wallet.call('sendtoaddress',[dest,'0.004'],idempotency_key='lost-ack'),row['txid'])
        self.assertEqual(len(self.node.mempool),1)

    async def test_chain_reorg_restores_balance_and_reports_removed(self):
        a=await self.wallet.call('getnewaddress');deposit,old=await self.deposit(a)
        self.assertEqual(await self.wallet.call('getbalance'),Decimal('0.01'))
        self.rewind()
        await self.mine();await self.mine()
        self.assertEqual(await self.wallet.call('getbalance'),0)
        result=await self.wallet.call('listsinceblock',[old.hash])
        self.assertTrue(any(x['txid']==deposit.txid and x['confirmations']==-1 for x in result['removed']))
        self.assertFalse(any(x['txid']==deposit.txid for x in result['transactions']))
        # Retain the orphan receipt, then reaccept the exact same signed payment.
        self.assertGreater(self.wallet.db.execute('SELECT COUNT(*) FROM events').fetchone()[0],0)
        await self.rpc.call('submitTransaction',{'transaction':transaction_to_dict(deposit)})
        await self.mine()
        self.assertEqual(await self.wallet.call('getreceivedbyaddress',[a]),Decimal('0.01'))

    async def test_reorg_of_withdrawal_keeps_its_inputs_reserved(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        await self.wallet.synchronize()
        prior=[copy.deepcopy(self.node.dag.blocks[h])for h in self.node.dag.virtual_blue_order if h!=self.node.dag.genesis_hash]
        txid=await self.wallet.call('sendtoaddress',[StealthWallet.generate().address,'0.004'],idempotency_key='reorg-send')
        await self.mine();await self.wallet.synchronize()
        self.rewind(prior)
        await self.mine();await self.mine()
        self.assertEqual(await self.wallet.call('getbalance'),0)
        self.assertTrue(any(x['txid']==txid and x['category']=='send'
                            for x in (await self.wallet.call('listsinceblock'))['removed']))
        self.assertEqual(self.wallet.db.execute('SELECT state FROM withdrawals').fetchone()[0],'unknown')

    async def test_consensus_skipped_transfer_is_not_a_deposit(self):
        a=await self.wallet.call('getnewaddress')
        txs=[]
        for amount in [100_000,200_000]:
            sender=StealthWallet(self.sender.keypair)
            sender.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
            txs.append(sender.create_and_sign_transfer(a,amount,1000,current_height=0))
        dag=self.node.dag;ts=dag.blocks[dag.genesis_hash].timestamp
        cb=StealthKeyPair.generate_one_time_stealth_output(self.sender.address)
        blocks=[mine_block(dag,parents=[dag.genesis_hash],timestamp=ts+1,coinbase_output=cb,
                           transactions=[tx],nonce=i*10000)for i,tx in enumerate(txs)]
        selected,side=max(blocks,key=lambda b:b.hash),min(blocks,key=lambda b:b.hash)
        self.assertTrue(self.node.accept_block(selected));self.assertTrue(self.node.accept_block(side))
        merge=mine_block(dag,parents=[selected.hash,side.hash],timestamp=ts+2,coinbase_output=cb)
        self.assertTrue(self.node.accept_block(merge))
        self.assertEqual(dag.utxo_set.get_block_accepted_txids(side.hash),[])
        self.assertEqual(await self.wallet.call('getbalance'),Decimal(selected.transactions[0].outputs[0].amount_satk)/100_000_000)
        with self.assertRaises(WalletError):await self.wallet.call('gettransaction',[side.transactions[0].txid])

    async def test_immature_coinbase_and_timelock_are_not_spendable(self):
        a=await self.wallet.call('getnewaddress')
        r,p=StealthKeyPair.generate_one_time_stealth_output(a)
        from tests.pow_helpers import mine_block
        dag=self.node.dag
        block=mine_block(dag,parents=dag.get_mining_parents(),timestamp=dag.blocks[dag.selected_tip].timestamp+1,coinbase_output=(r,p))
        self.assertTrue(self.node.accept_block(block))
        self.assertEqual(await self.wallet.call('getreceivedbyaddress',[a]),0)
        self.assertGreater(await self.wallet.call('getreceivedbyaddress',[a,1,True]),0)
        self.assertEqual((await self.wallet.call('listsinceblock'))['transactions'][0]['category'],'immature')
        self.assertEqual(await self.wallet.call('getbalance'),0)
        with self.assertRaisesRegex(WalletError,'Insufficient'):
            await self.wallet.call('sendtoaddress',[StealthWallet.generate().address,'0.0001'],idempotency_key='immature')

    async def test_backup_includes_committed_wal_and_restarts_independently(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        await self.wallet.call('getbalance')
        await self.wallet.call('backupwallet',['first.db'])
        backup=self.path.parent/'backups/first.db'
        restored=ExchangeWallet(backup,PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        try:
            self.assertEqual(await restored.call('getbalance'),Decimal('0.01'))
            self.assertTrue((await restored.call('getwalletinfo'))['backup_restore_reconciliation_required'])
            with self.assertRaisesRegex(WalletError,'reconciliation'):await restored.call('getnewaddress')
            with self.assertRaisesRegex(WalletError,'reconciliation'):
                await restored.call('sendtoaddress',[StealthWallet.generate().address,'0.001'],idempotency_key='stale-backup')
        finally:restored.close()
        with self.assertRaises(FileExistsError):await self.wallet.call('backupwallet',['first.db'])
        self.assertEqual(backup.stat().st_mode&0o777,0o600)
        data=self.path.read_bytes()
        self.assertNotIn(self.wallet.store.seed.hex().encode(),data)

    async def test_500_addresses_five_real_deposits_survive_process_death(self):
        addresses=[await self.wallet.call('getnewaddress',[f'user-{i}'])for i in range(500)]
        for address in addresses[:5]:await self.deposit(address,100_000)
        self.assertEqual(await self.wallet.call('getbalance'),Decimal('0.005'))
        self.assertEqual(len(set(addresses)),500)
        self.wallet.close();self.wallet=None
        # Real abrupt process exit with the wallet open; no close/checkpoint hook.
        code="""import os,sys
from exchange_wallet.wallet import ExchangeWallet
w=ExchangeWallet(sys.argv[1],sys.argv[2],None,network='simnet',min_confirmations=1)
assert w.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0]==501
import signal
print('ready',flush=True)
signal.pause()
"""
        process=await asyncio.create_subprocess_exec(sys.executable,'-c',code,str(self.path),PASSWORD,
                    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')},stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        self.assertEqual(await asyncio.wait_for(process.stdout.readline(),15),b'ready\n')
        process.kill()
        _,err=await process.communicate();self.assertEqual(process.returncode,-9,err.decode())
        self.wallet=ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.assertEqual(await self.wallet.call('getbalance'),Decimal('0.005'))
        saved=[r[0]for r in self.wallet.db.execute('SELECT address FROM addresses WHERE internal=0 ORDER BY idx')]
        self.assertEqual(saved,addresses)

    async def _crash_submission(self,after):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        dest=StealthWallet.generate().address
        server=await asyncio.start_server(self.node.handle_http_request,'127.0.0.1',0)
        port=server.sockets[0].getsockname()[1]
        self.wallet.close();self.wallet=None
        code="""import asyncio,os,sys
from exchange_wallet.wallet import ExchangeWallet
from node.rpc_client import HTTPNodeRPCClient
class CrashClient(HTTPNodeRPCClient):
 async def call(self,method,params=None,**kw):
  if method=='submitTransaction' and sys.argv[5]=='before':os._exit(17)
  r=await super().call(method,params,**kw)
  if method=='submitTransaction':os._exit(17)
  return r
async def main():
 w=ExchangeWallet(sys.argv[1],sys.argv[2],CrashClient(sys.argv[3]),network='simnet',min_confirmations=1)
 await w.call('sendtoaddress',[sys.argv[4],'0.004'],idempotency_key='crash')
asyncio.run(main())
"""
        try:
            process=await asyncio.create_subprocess_exec(sys.executable,'-c',code,str(self.path),PASSWORD,
                        f'http://127.0.0.1:{port}/rpc',dest,'after'if after else'before',
                        env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')},stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
            _,err=await asyncio.wait_for(process.communicate(),20)
            self.assertEqual(process.returncode,17,err.decode())
            self.assertEqual(len(self.node.mempool),int(after))
            self.wallet=ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=1)
            row=self.wallet.db.execute('SELECT * FROM withdrawals').fetchone()
            self.assertEqual(row['state'],'unknown')
            self.assertEqual(await self.wallet.call('sendtoaddress',[dest,'0.004'],idempotency_key='crash'),row['txid'])
            self.assertEqual(len(self.node.mempool),1)
        finally:server.close();await server.wait_closed()

    async def test_process_crash_before_broadcast(self):await self._crash_submission(False)
    async def test_process_crash_after_broadcast(self):await self._crash_submission(True)

    async def test_authentication_decimal_json_and_no_keyed_batches(self):
        server=WalletRPCServer(self.wallet,TOKEN,port=0)
        await server.start(poll=False)
        async def request(method,params,auth=None,key=None):
            reader,writer=await asyncio.open_connection('127.0.0.1',server.port)
            raw=json_bytes({'jsonrpc':'2.0','id':123,'method':method,'params':params})
            headers=f'POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(raw)}\r\n'
            if auth:headers+='Authorization: '+auth+'\r\n'
            if key:headers+='Idempotency-Key: '+key+'\r\n'
            writer.write((headers+'Connection: close\r\n\r\n').encode()+raw);await writer.drain()
            result=await reader.read();writer.close();await writer.wait_closed()
            head,body=result.split(b'\r\n\r\n',1)
            return head,json.loads(body,parse_float=Decimal)
        try:
            head,_=await request('getnewaddress',[]);self.assertIn(b'401',head)
            head,response=await request('getnewaddress',['rpc'],auth='Bearer '+TOKEN)
            a=response['result'];await self.deposit(a,123456)
            auth='Basic '+base64.b64encode(('btck:'+TOKEN).encode()).decode()
            head,response=await request('getbalance',[],auth=auth)
            self.assertEqual(response['result'],Decimal('0.00123456'))
            _,response=await request('sendtoaddress',[StealthWallet.generate().address,'0.0001'],auth=auth)
            self.assertIn('error',response)
            self.assertEqual(self.node.mempool,{})
        finally:await server.stop()

    async def test_wrong_password_network_and_second_owner_fail_closed(self):
        with self.assertRaisesRegex(ValueError,'already open'):
            ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.wallet.close();self.wallet=None
        with self.assertRaises(ValueError):ExchangeWallet(self.path,'wrong-password-123',self.rpc,network='simnet',min_confirmations=1)
        with self.assertRaises(ValueError):ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=2)
        self.wallet=ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        from dataclasses import replace
        from config.network import load_network
        mainnet = load_network('mainnet')
        disabled = replace(mainnet, features={**mainnet.features, 'standalone_exchange_wallet': False})
        with self.assertRaises(DisabledFeatureError):
            ExchangeWallet(self.path.parent/'mainnet.db',PASSWORD,self.rpc,network=disabled,min_confirmations=1500,create=True)
        self.assertFalse((self.path.parent/'mainnet.db').exists())

    async def test_standalone_mainnet_capability_is_independent_of_retired_adapter(self):
        from dataclasses import replace
        from config.network import load_network
        from unittest.mock import patch
        original = load_network('mainnet')
        # 3.2.16: the checked-in mainnet manifest enables the standalone wallet;
        # the retired in-node adapter stays off and the fingerprint is unchanged.
        self.assertTrue(original.feature_enabled('standalone_exchange_wallet'))
        self.assertFalse(original.feature_enabled('exchange_adapter'))
        self.assertEqual(original.consensus_fingerprint,
                         'a050895ab227f67bffd2d495468b3d2f9763ff5a352b8c3fdf7392f6d78ec792')
        disabled = replace(original, features={**original.features, 'standalone_exchange_wallet': False})
        self.assertEqual(disabled.consensus_fingerprint, original.consensus_fingerprint)
        # Only constructor/policy behavior: never connect to a mainnet node or
        # use an actual wallet.
        with patch('exchange_wallet.wallet.WalletStore', side_effect=RuntimeError('constructor-gate-passed')):
            with self.assertRaisesRegex(RuntimeError, 'constructor-gate-passed'):
                ExchangeWallet(self.path.parent/'unused.db', PASSWORD, self.rpc,
                               network='mainnet', min_confirmations=1500, create=True)
        retired_only = replace(original, features={**original.features, 'exchange_adapter': True,
                                                   'standalone_exchange_wallet': False})
        with self.assertRaises(DisabledFeatureError):
            ExchangeWallet(self.path.parent/'retired.db', PASSWORD, self.rpc,
                           network=retired_only, min_confirmations=1500, create=True)
        self.assertFalse((self.path.parent/'unused.db').exists())
        self.assertFalse((self.path.parent/'retired.db').exists())

    async def test_mainnet_financial_operations_require_a_capable_relay_path(self):
        from types import SimpleNamespace
        # Exercise mainnet policy against non-value Simnet fixtures; identity,
        # data and backend stay entirely isolated.
        original_network = self.wallet.network
        original_rpc = self.wallet.node
        self.wallet.network = SimpleNamespace(is_mainnet=True)
        peers = None
        class RelayStatus:
            async def call(inner, method, params):
                result = await original_rpc.call(method, params)
                if method == 'getInfo':
                    result['transaction_relay'] = {'enabled':True, 'capable_peers':peers}
                return result
        self.wallet.node = RelayStatus()
        try:
            for count in (None, 0, -1, True, '1'):
                peers = count
                with self.assertRaises(WalletError):
                    await self.wallet.call('getbalance')
                self.assertEqual(self.wallet._cursor(), {'height':0, 'hash':''})
                self.assertIn('relay', self.wallet.last_sync_error)
            peers = 1
            self.assertEqual(await self.wallet.call('getbalance'), 0)
        finally:
            self.wallet.network = original_network
            self.wallet.node = original_rpc

    async def test_foreign_network_or_bad_anchor_never_credits(self):
        real=self.rpc
        class WrongNetwork:
            async def call(self,method,params):
                r=await real.call(method,params)
                if method=='getWalletSyncPage':r['network']['chain_id']='foreign'
                return r
        self.wallet.node=WrongNetwork()
        with self.assertRaisesRegex(WalletError,'identity'):await self.wallet.call('getbalance')
        self.assertEqual(self.wallet._cursor(),{'height':0,'hash':''})

    async def test_untracked_spend_holds_further_withdrawals(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        await self.wallet.call('getbalance')
        foreign=StealthWallet(self.wallet.keys[1])
        foreign.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        tx=foreign.create_and_sign_transfer(StealthWallet.generate().address,100_000,1000,current_height=1)
        await self.rpc.call('submitTransaction',{'transaction':transaction_to_dict(tx)})
        await self.mine();await self.wallet.synchronize()
        self.assertTrue((await self.wallet.call('getwalletinfo'))['withdrawals_held'])
        with self.assertRaisesRegex(WalletError,'reconciliation'):
            await self.wallet.call('sendtoaddress',[StealthWallet.generate().address,'0.0001'],idempotency_key='held')

    async def test_two_nodes_http_wallet_and_real_p2p_block_propagation(self):
        from tests.pow_helpers import block_rpc_params
        observer=BTCKDaemon(network='simnet',host='127.0.0.1',port=0,p2p_port=0,seed_peers=[],data_root=str(self.path.parent/'observer'))
        point=('ab'*32,0)
        observer.dag.utxo_set.utxos[point]=copy.deepcopy(self.faucet_entry)
        observer.dag.utxo_set._block_created_undo.setdefault(observer.dag.genesis_hash,[]).append(point)
        observer.dag.issued_supply_sats+=self.faucet_entry.amount_satk
        await self.node.start();await observer.start()
        backend=HTTPNodeRPCClient('http://127.0.0.1:'+str(self.node.server.sockets[0].getsockname()[1])+'/rpc')
        other=HTTPNodeRPCClient('http://127.0.0.1:'+str(observer.server.sockets[0].getsockname()[1])+'/rpc')
        self.wallet.node=backend
        service=WalletRPCServer(self.wallet,TOKEN,port=0)
        await service.start(poll=False)
        async def wallet_rpc(method,params,key=None):
            reader,writer=await asyncio.open_connection('127.0.0.1',service.port)
            raw=json_bytes({'jsonrpc':'2.0','id':1,'method':method,'params':params})
            headers=f'POST / HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: {len(raw)}\r\n'
            if key:headers+=f'Idempotency-Key: {key}\r\n'
            writer.write((headers+'Connection: close\r\n\r\n').encode()+raw);await writer.drain()
            reply=await reader.read();writer.close();await writer.wait_closed()
            reply=json.loads(reply.split(b'\r\n\r\n',1)[1],parse_float=Decimal)
            self.assertNotIn('error',reply)
            return reply['result']
        async def mine_over_rpc():
            template=await backend.call('getBlockTemplate')
            block=mine_block(self.node.dag,parents=template['parents'],timestamp=template['timestamp'],
                             coinbase_output=StealthKeyPair.generate_one_time_stealth_output(self.sender.address),
                             transactions=[transaction_from_dict(t)for t in template['transactions']])
            params=block_rpc_params(block);params['transactions']=template['transactions']
            self.assertTrue((await backend.call('submitBlock',params))['accepted'])
            for _ in range(200):
                if block.hash in observer.dag.blocks:break
                await asyncio.sleep(0.01)
            self.assertIn(block.hash,observer.dag.blocks)
            return block
        try:
            await observer.p2p.connect_to_peer('127.0.0.1:'+str(self.node.p2p.server.sockets[0].getsockname()[1]))
            for _ in range(200):
                if any(p.handshake_complete for p in observer.p2p.peers.values()):break
                await asyncio.sleep(0.01)
            a=await wallet_rpc('getnewaddress',['http-customer'])
            sender=StealthWallet(self.sender.keypair)
            sender.scan_chain_outputs((await backend.call('getUTXOSet'))['outputs'])
            deposit=sender.create_and_sign_transfer(a,1_000_000,1000,current_height=0)
            await backend.call('submitTransaction',{'transaction':transaction_to_dict(deposit)})
            await mine_over_rpc()
            self.assertEqual(await wallet_rpc('getbalance',[]),Decimal('0.01'))
            recipient=StealthWallet.generate()
            txid=await wallet_rpc('sendtoaddress',[recipient.address,'0.004'],'two-node-withdrawal')
            await mine_over_rpc()
            self.assertEqual((await other.call('getTransaction',{'txid':txid}))['status'],'confirmed')
            self.assertEqual((await wallet_rpc('gettransaction',[txid]))['confirmations'],1)
            recipient.scan_chain_outputs((await other.call('getUTXOSet'))['outputs'])
            self.assertEqual(recipient.get_balance_satk(),400_000)
            self.assertEqual(self.node.dag.utxo_set.total_value_sats(),self.node.dag.issued_supply_sats)
            self.assertEqual(observer.dag.utxo_set.total_value_sats(),observer.dag.issued_supply_sats)
        finally:
            await service.stop();await observer.stop();await self.node.stop()

    async def test_node_safe_mode_and_transport_outage_hold_financial_reads(self):
        real=self.rpc
        class SafeMode:
            async def call(self,method,params):
                result=await real.call(method,params)
                if method=='getInfo':result['safeguards']['safe_mode']=True
                elif method=='getWalletSyncPage':raise AssertionError('Safe-mode node should not be scanned')
                return result
        self.wallet.node=SafeMode()
        with self.assertRaisesRegex(WalletError,'synchronizing'):await self.wallet.call('getbalance')
        self.assertEqual(self.wallet._cursor()['height'],0)
        class Offline:
            async def call(self,method,params):raise RPCError('synthetic transport outage')
        self.wallet.node=Offline()
        with self.assertRaises(RPCError):await self.wallet.call('getbalance')
        self.assertEqual(self.wallet._cursor()['height'],0)

    async def test_lost_ack_then_mining_is_reconciled_before_retry(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        real=self.rpc
        class LoseAck:
            submissions=0
            async def call(inner,method,params):
                result=await real.call(method,params)
                if method=='submitTransaction':
                    inner.submissions+=1
                    raise RPCError('lost ack')
                return result
        lose=LoseAck();self.wallet.node=lose
        destination=StealthWallet.generate().address
        with self.assertRaises(WalletError):
            await self.wallet.call('sendtoaddress',[destination,'0.004'],idempotency_key='mine-after-timeout')
        original=self.wallet.db.execute('SELECT txid FROM withdrawals').fetchone()[0]
        await self.mine()
        self.assertEqual(await self.wallet.call('sendtoaddress',[destination,'0.004'],idempotency_key='mine-after-timeout'),original)
        self.assertEqual(lose.submissions,1)
        self.assertEqual(self.wallet.db.execute('SELECT state FROM withdrawals').fetchone()[0],'confirmed')

    async def test_invalid_second_owned_output_rolls_back_whole_page(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a);await self.deposit(a)
        real=self.rpc
        class InvalidPage:
            async def call(inner,method,params):
                result=await real.call(method,params)
                if method=='getWalletSyncPage':
                    result['blocks'][-1]['created'][0]['amount_satk']='invalid-amount'
                    # Change the actual customer output, not a miner output.
                    for output in result['blocks'][-1]['created']:
                        if output['txid']!='ab'*32 and self.wallet._owner(output)==1:
                            output['amount_satk']='invalid-amount'
                return result
        self.wallet.node=InvalidPage()
        with self.assertRaises(WalletError):await self.wallet.call('getbalance')
        self.assertEqual(self.wallet._cursor()['height'],0)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM events').fetchone()[0],0)
        self.wallet.node=real
        self.assertEqual(await self.wallet.call('getbalance'),Decimal('0.02'))

    async def test_listsinceblock_target_is_cursor_not_payment_filter(self):
        a=await self.wallet.call('getnewaddress');tx,first=await self.deposit(a)
        b=await self.wallet.call('getnewaddress');second,_=await self.deposit(b)
        result=await self.wallet.call('listsinceblock',['',2])
        self.assertEqual(result['lastblock'],first.hash)
        self.assertTrue({tx.txid,second.txid}.issubset({t['txid']for t in result['transactions']}))
        info=await self.wallet.call('getwalletinfo')
        self.assertEqual(info['txcount'],2)
        response=await WalletRPCServer(self.wallet,TOKEN).dispatch({'id':'legacy','method':'getwalletinfo','params':[]},None)
        self.assertIsNone(response['error']);self.assertEqual(response['id'],'legacy')
        self.assertEqual(response['result']['lastprocessedblock']['hash'],self.wallet.tip_hash)

    async def test_conflicting_withdrawal_receipt_does_not_claim_confirmation(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        original=await self.wallet.call('sendtoaddress',[StealthWallet.generate().address,'0.004'],idempotency_key='conflict')
        self.node.mempool={}
        external=StealthWallet(self.wallet.keys[1])
        external.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        conflict=external.create_and_sign_transfer(StealthWallet.generate().address,200_000,1000,current_height=1)
        await self.rpc.call('submitTransaction',{'transaction':transaction_to_dict(conflict)})
        await self.mine()
        detail=await self.wallet.call('gettransaction',[original])
        self.assertLess(detail['confirmations'],0)
        self.assertNotIn('blockhash',detail)
        self.assertEqual(self.wallet.db.execute('SELECT state FROM withdrawals').fetchone()[0],'conflicted')
        with self.assertRaisesRegex(WalletError,'reconciliation'):await self.wallet.call('getnewaddress')

    async def test_batch_withdrawals_are_rejected_before_any_intent(self):
        a=await self.wallet.call('getnewaddress');await self.deposit(a)
        server=WalletRPCServer(self.wallet,TOKEN,port=0);await server.start(poll=False)
        try:
            reader,writer=await asyncio.open_connection('127.0.0.1',server.port)
            destination=StealthWallet.generate().address
            payload=json_bytes([{'jsonrpc':'2.0','id':i,'method':'sendtoaddress','params':[destination,'0.004']}for i in [1,2]])
            writer.write((f'POST / HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {TOKEN}\r\nIdempotency-Key: shared\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n').encode()+payload)
            await writer.drain();response=await reader.read();writer.close();await writer.wait_closed()
            self.assertIn(b'400',response.split(b'\r\n',1)[0])
            self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0],0)
            self.assertEqual(self.node.mempool,{})
        finally:await server.stop()

    async def test_extreme_numeric_request_id_cannot_expand_reply(self):
        server=WalletRPCServer(self.wallet,TOKEN)
        result=await server.dispatch({'jsonrpc':'2.0','id':Decimal('1e1000000000'),
                                      'method':'getnewaddress','params':[]},None)
        self.assertIsNone(result['id'])
        self.assertEqual(result['error']['code'],-32600)
        self.assertLess(len(json_bytes(result)),256)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],1)

    async def test_amount_validation(self):
        self.assertEqual(amount_satk('0.00000001'),1)
        for value in [True,0,-1,'NaN','Infinity','0.000000001','1e1000000000',None]:
            with self.subTest(value=value):
                with self.assertRaises(WalletError):amount_satk(value)


if __name__=='__main__':unittest.main()


class WalletRequestLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_request_keeps_one_original_operation_and_reads_respond(self):
        started=asyncio.Event();release=asyncio.Event()
        class SlowWallet:
            calls=0
            async def call(inner,method,params=None,**kwargs):
                if method=='sendtoaddress':
                    inner.calls+=1;started.set();await release.wait();return 'original-txid'
                return {'withdrawals_held':True}
        wallet=SlowWallet();server=WalletRPCServer(wallet,TOKEN)
        req={'id':1,'method':'sendtoaddress','params':['fixture-destination','0.004']}
        task=asyncio.create_task(server.dispatch(req,'original-key'))
        await started.wait();task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        info=await server.dispatch({'id':2,'method':'getwalletinfo'},None)
        self.assertTrue(info['result']['operation_in_progress'])
        blocked=await server.dispatch(req,'original-key')
        self.assertEqual(blocked['error']['code'],-28)
        self.assertEqual(wallet.calls,1)
        release.set();await server.stop()
        self.assertEqual(server._mutation_task.result(),'original-txid')


class CoinSelectionAuditTests(unittest.TestCase):
    def test_dust_cannot_hide_large_output(self):
        from exchange_wallet.wallet import select_inputs
        outputs = [dict(amount=1, txid=str(i), vout=0) for i in range(150)]
        outputs += [dict(amount=1000, txid='large', vout=0)]
        self.assertEqual(select_inputs(outputs, 900)[1], 1000)
        self.assertEqual(len(select_inputs(outputs, 900)[0]), 1)

    def test_largest_cover_and_exact_single(self):
        from exchange_wallet.wallet import select_inputs
        outputs = [dict(amount=n, txid=str(n), vout=0) for n in [1, 6, 8, 10]]
        self.assertEqual(select_inputs(outputs, 8)[1], 8)
        self.assertEqual(select_inputs(outputs, 17, limit=2)[1], 18)

    def test_fragmented_and_insufficient_are_distinct(self):
        from exchange_wallet.wallet import select_inputs
        outputs = [dict(amount=1, txid=str(i), vout=0) for i in range(101)]
        with self.assertRaisesRegex(WalletError, 'consolidation'):
            select_inputs(outputs, 101)
        with self.assertRaisesRegex(WalletError, 'Insufficient'):
            select_inputs(outputs, 102)
