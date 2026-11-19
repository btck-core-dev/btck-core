"""Native payment admission, real process exits and cross-process reservations."""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import btck_cli
from wallet_payment_journal import PaymentJournal,operation_lock
from privacy.wallet_engine import StealthWallet,UTXO
from privacy.stealth_address import StealthKeyPair
from tests import test_exchange_wallet_rpc as fixtures
from tests.pow_helpers import mine_block


class ClientPaymentTests(unittest.IsolatedAsyncioTestCase):
    mine=fixtures.ExchangeWalletTests.mine
    deposit=fixtures.ExchangeWalletTests.deposit

    async def asyncSetUp(self):
        await fixtures.ExchangeWalletTests.asyncSetUp(self)
        await self.node.start()
        self.owner=StealthWallet.generate()
        self.owner._source_path=self.path.parent/'client-wallet.json'
        self.owner._unlock_password=fixtures.PASSWORD
        self.owner._source_path.write_text(json.dumps(self.owner.export_encrypted(fixtures.PASSWORD)))
        self.owner._source_path.chmod(0o600)
        self.destination=StealthWallet.generate().address
        self.identity=self.wallet.identity
        self.approved=patch.dict(btck_cli.APPROVED_NETWORKS,{'simnet':self.identity});self.approved.start()
        self.url='http://127.0.0.1:'+str(self.node.server.sockets[0].getsockname()[1])+'/rpc'

    async def asyncTearDown(self):
        self.approved.stop()
        await self.node.stop()
        await fixtures.ExchangeWalletTests.asyncTearDown(self)

    def args(self,url=None):
        return SimpleNamespace(node_url=[url or self.url],node_token_file=None,node_network='simnet',timeout=10,
                               sync_page_size=250,sync_workers=1)

    async def fund(self):
        await self.deposit(self.owner.address)
        await asyncio.to_thread(btck_cli.scan_wallet,self.args(),self.owner)

    async def send(self,request_id='saved-1',args=None):
        return await asyncio.to_thread(btck_cli.send_wallet_payment,args or self.args(),self.owner,self.destination,
            400000,10000,len(self.node.dag.virtual_blue_order)-1,self.identity,request_id=request_id)

    async def test_real_exit_after_admission_retries_original_without_signing_and_keeps_other_requests_held(self):
        await self.fund()
        code='''import os,sys,json
import btck_cli
btck_cli.APPROVED_NETWORKS['simnet']=json.loads(sys.argv[3])
a=btck_cli.build_parser().parse_args(['--node-url',sys.argv[2],'--node-network','simnet','--password-file',sys.argv[4],
    'transfer',sys.argv[1],'--to',sys.argv[5],'--amount','0.004','--request-id','crash-intent'])
original=btck_cli.broadcast_signed_package
def crash(*args,**kwargs):
    original(*args,**kwargs)
    os._exit(31)
btck_cli.broadcast_signed_package=crash
a.func(a)
'''
        password=self.path.parent/'password.txt';password.write_text(fixtures.PASSWORD);password.chmod(0o600)
        child=await asyncio.create_subprocess_exec(sys.executable,'-c',code,str(self.owner._source_path),self.url,
            json.dumps(self.identity),str(password),self.destination,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        stdout,stderr=await asyncio.wait_for(child.communicate(),30)
        self.assertEqual(child.returncode,31,stderr.decode())
        with operation_lock(self.owner),PaymentJournal(self.owner) as journal:
            record=journal.get('crash-intent')
        self.assertIn(record['txid'],self.node.mempool)
        with self.assertRaises(btck_cli.CLIError):await self.send('new-request')
        await asyncio.to_thread(btck_cli.scan_wallet,self.args(),self.owner)
        with patch.object(StealthWallet,'create_and_sign_transfer',side_effect=AssertionError('must not sign again')):
            result=await asyncio.to_thread(btck_cli.retry_wallet_payment,self.args(),self.owner,'crash-intent',1,self.identity)
        self.assertEqual(result['txid'],record['txid'])
        self.assertEqual(len(self.node.mempool),1)
        with PaymentJournal(self.owner) as journal:self.assertEqual(journal.get('crash-intent')['package'],record['package'])

    async def test_malformed_real_http_ack_keeps_durable_original_and_reservations(self):
        await self.fund()
        async def bad_ack(reader,writer):
            try:
                await reader.readline();headers={}
                while True:
                    line=await reader.readline()
                    if line==b'\r\n':break
                    k,v=line.decode().split(':',1);headers[k.lower()]=v.strip()
                request=json.loads(await reader.readexactly(int(headers['content-length'])))
                response=await self.node.process_rpc(request)
                body=b'{' if request['method']=='submitTransaction' else json.dumps(response).encode()
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: '+str(len(body)).encode()+b'\r\nConnection: close\r\n\r\n'+body)
                await writer.drain()
            finally:
                writer.close();await writer.wait_closed()
        server=await asyncio.start_server(bad_ack,'127.0.0.1',0)
        url='http://127.0.0.1:'+str(server.sockets[0].getsockname()[1])+'/rpc'
        try:
            with self.assertRaises(btck_cli.BroadcastStatusUnknown):await self.send(args=self.args(url))
        finally:
            server.close();await server.wait_closed()
        self.assertEqual(len(self.node.mempool),1)
        with PaymentJournal(self.owner) as journal:self.assertEqual(len(journal.pending()),1)
        self.assertTrue(any(u.spent for u in self.owner.utxos))
        # Cache loss/rebuild must not make an unresolved journal input spendable.
        fresh=StealthWallet(self.owner.keypair)
        fresh._source_path=self.owner._source_path;fresh._unlock_password=fixtures.PASSWORD
        await asyncio.to_thread(btck_cli.scan_wallet,self.args(),fresh)
        self.assertEqual(fresh.get_spendable_balance_satk(1),0)

    async def test_confirmation_and_reorg_keep_the_original_business_transaction(self):
        await self.fund();result=await self.send()
        await self.mine()
        await asyncio.to_thread(btck_cli.scan_wallet,self.args(),self.owner)
        with patch.object(StealthWallet,'create_and_sign_transfer',side_effect=AssertionError('confirmed retry must not sign')):
            again=await self.send()
        self.assertEqual(again['txid'],result['txid'])
        self.assertEqual(again['status'],'confirmed')
        self.assertEqual(len(self.node.mempool),0)
        with PaymentJournal(self.owner) as journal:
            record=journal.get('saved-1');self.assertEqual(record['status'],'confirmed')
            journal.rewind(record['height'])
            self.assertEqual(journal.get('saved-1')['status'],'pending')
            self.assertEqual(journal.get('saved-1')['txid'],result['txid'])
        with self.assertRaises(btck_cli.CLIError):await self.send('different-business')

    async def test_cross_process_lock_blocks_signing_before_any_network_or_new_intent(self):
        await self.fund()
        code='''import sys
from types import SimpleNamespace
from wallet_payment_journal import operation_lock
with operation_lock(SimpleNamespace(_source_path=sys.argv[1])):
 print('LOCKED',flush=True)
 sys.stdin.read(1)
'''
        child=await asyncio.create_subprocess_exec(sys.executable,'-c',code,str(self.owner._source_path),
            stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        self.assertEqual(await asyncio.wait_for(child.stdout.readline(),10),b'LOCKED\n')
        try:
            with patch.object(StealthWallet,'create_and_sign_transfer',side_effect=AssertionError('must not sign')):
                with self.assertRaises(btck_cli.CLIError):await self.send()
            self.assertEqual(len(self.node.mempool),0)
        finally:
            child.stdin.write(b'x');await child.stdin.drain()
            await asyncio.wait_for(child.communicate(),10)

    async def test_same_block_parent_child_and_undo_never_resurrect_intermediate_output(self):
        sender=StealthWallet(self.sender.keypair)
        sender.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        first=sender.create_and_sign_transfer(self.owner.address,400000,1000,current_height=0)
        out=first.outputs[0]
        child_owner=StealthWallet(self.owner.keypair)
        child_owner.utxos=[UTXO(first.txid,0,out.amount_satk,out.R_ephem_hex,out.P_onetime_hex,1)]
        second=child_owner.create_and_sign_transfer(self.destination,399000,1000,current_height=1)
        template=await self.rpc.call('getBlockTemplate')
        block=mine_block(self.node.dag,parents=template['parents'],timestamp=template['timestamp'],
            coinbase_output=StealthKeyPair.generate_one_time_stealth_output(self.destination),transactions=[first,second])
        self.assertTrue(self.node.accept_block(block))
        args=self.args();args.live_session_cache=True
        await asyncio.to_thread(btck_cli.scan_wallet,args,self.owner)
        self.assertEqual(self.owner.get_balance_satk(),0)
        points={}
        btck_cli._rewind_wallet_suffix(self.owner._live_sync_state,points,count=1)
        self.assertNotIn((first.txid,0),points)

    async def test_stale_session_cannot_overwrite_change_or_sign_a_new_payment(self):
        await self.fund()
        await self.send()
        await self.mine()
        fresh=StealthWallet(self.owner.keypair)
        fresh._source_path=self.owner._source_path;fresh._unlock_password=fixtures.PASSWORD
        await asyncio.to_thread(btck_cli.scan_wallet,self.args(),fresh)
        self.assertEqual(fresh.get_balance_satk(),590000)
        cache=Path(str(self.owner._source_path)+'.sync.json')
        before=cache.read_bytes()
        with self.assertRaises(btck_cli.CLIError):btck_cli.persist_current_wallet_state(self.owner)
        self.assertEqual(cache.read_bytes(),before)
        with patch.object(StealthWallet,'create_and_sign_transfer',side_effect=AssertionError('must not sign stale state')):
            with self.assertRaises(btck_cli.CLIError):await self.send('stale-new-id')
        self.assertEqual(len(self.node.mempool),0)
        with PaymentJournal(self.owner) as journal:self.assertIsNone(journal.get('stale-new-id'))

    async def test_journal_confirmation_before_cache_failure_and_shorter_chain_restores_pending(self):
        await self.fund()
        deposit_block=self.node.dag.blocks[self.node.dag.virtual_blue_order[1]]
        await self.send()
        await self.mine()
        with patch.object(btck_cli,'_checkpoint_scan_state',side_effect=RuntimeError('isolated checkpoint failure')):
            with self.assertRaises(RuntimeError):
                await asyncio.to_thread(btck_cli.scan_wallet,self.args(),self.owner)
        with PaymentJournal(self.owner) as journal:self.assertEqual(journal.get('saved-1')['status'],'confirmed')
        fixtures.ExchangeWalletTests.rewind(self,[deposit_block])
        fresh=StealthWallet(self.owner.keypair)
        fresh._source_path=self.owner._source_path;fresh._unlock_password=fixtures.PASSWORD
        await asyncio.to_thread(btck_cli.scan_wallet,self.args(),fresh)
        with PaymentJournal(fresh) as journal:
            self.assertEqual(journal.get('saved-1')['status'],'pending')
            self.assertEqual(len(journal.pending()),1)
        self.assertEqual(fresh.get_spendable_balance_satk(1),0)

    async def test_consistent_backup_contains_pending_signed_intent_and_audit(self):
        import sqlite3
        await self.fund();result=await self.send()
        backup=self.path.parent/'payments-backup.sqlite3'
        with operation_lock(self.owner),PaymentJournal(self.owner) as journal:
            journal.backup(backup)
            original=journal.get('saved-1')
        with sqlite3.connect(backup) as db:
            row=db.execute('SELECT txid,status,sealed FROM intents').fetchone()
            self.assertEqual(row[:2],(result['txid'],'pending'))
            self.assertGreater(db.execute('SELECT COUNT(*) FROM audit').fetchone()[0],0)
        self.assertNotIn(original['policy']['destination'],backup.read_bytes().decode('utf-8',errors='ignore'))

    async def test_reused_business_id_with_changed_amount_is_rejected_before_new_signing(self):
        await self.fund();first=await self.send()
        with patch.object(StealthWallet,'create_and_sign_transfer',side_effect=AssertionError('must not sign changed request')):
            with self.assertRaises(btck_cli.CLIError):
                await asyncio.to_thread(btck_cli.send_wallet_payment,self.args(),self.owner,self.destination,
                    500000,10000,1,self.identity,request_id='saved-1')
        self.assertEqual(set(self.node.mempool),{first['txid']})
