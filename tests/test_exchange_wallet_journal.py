import asyncio
import copy
import json
import sqlite3
import os
import sys
from pathlib import Path
import unittest

from tests import test_exchange_wallet_rpc as fixtures
from exchange_wallet.wallet import ExchangeWallet,WalletError
from exchange_wallet.journal import JournalAuthority,JournalBroker,restore_latest,activate_recovered
from exchange_wallet.recovery import wallet_id
from exchange_wallet.server import WalletRPCServer
from node.rpc_client import HTTPNodeRPCClient
from privacy.wallet_engine import StealthWallet

SECRET='isolated-owner-secret-at-least-32-characters'
NEXT='isolated-next-owner-secret-at-least-32-characters'
AUDIT='isolated-read-only-recovery-secret-at-least-32-characters'


class JournalTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.ExchangeWalletTests.asyncSetUp
    deposit=fixtures.ExchangeWalletTests.deposit
    mine=fixtures.ExchangeWalletTests.mine

    async def asyncTearDown(self):
        for wallet in getattr(self,'others',[]):wallet.close()
        if getattr(self,'authority',None):self.authority.close()
        await fixtures.ExchangeWalletTests.asyncTearDown(self)

    def enroll(self, anchored=False):
        directory=self.path.parent/'independent-witness';directory.mkdir(mode=0o700)
        anchor=None
        if anchored:
            trusted=self.path.parent/'trusted-anchor';trusted.mkdir(mode=0o700)
            anchor=trusted/'anchor.db'
        self.authority=JournalAuthority(directory/'journal.db',wallet=wallet_id(self.wallet),owner_secret=SECRET,audit_secret=AUDIT,create=True,anchor_path=anchor)
        self.broker=JournalBroker(self.wallet,self.authority,SECRET,1)
        return self.broker

    async def setup_payment(self):
        broker=self.enroll()
        address=await broker.call('getnewaddress',['customer'],idempotency_key='address-business')
        await self.deposit(address)
        return broker,StealthWallet.generate().address

    async def pending_confirmed_case(self, confirmed=True, anchored=True, submitted=True):
        from exchange_wallet.recovery import BUSINESS_FORMAT
        broker=self.enroll(anchored=anchored)
        address=await broker.call('getnewaddress',['customer'],idempotency_key='pending-address')
        deposit,_=await self.deposit(address)
        destination=StealthWallet.generate().address
        real=self.wallet.node
        class LostAck:
            async def call(inner,method,params):
                if method=='submitTransaction' and not submitted:
                    raise OSError('synthetic exit before original broadcast')
                result=await real.call(method,params)
                if method=='submitTransaction':raise OSError('synthetic accepted transaction receipt loss')
                return result
        self.wallet.node=LostAck()
        with self.assertRaises(WalletError):
            await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='pending-payment')
        self.wallet.node=real
        txid=self.wallet.db.execute('SELECT txid FROM withdrawals').fetchone()[0]
        if confirmed:await self.mine()
        path=self.path.parent/'pending-restored.db'
        receipt=await restore_latest(self.wallet.store.seed,self.wallet.identity,self.authority,
            {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},path)
        restored=ExchangeWallet(path,fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.others=[restored]
        business={'format':BUSINESS_FORMAT,'wallet_id':wallet_id(restored),'checkpoint_sha256':receipt['journal_head']['hash'],
            'addresses':[{'idx':1,'address':address,'label':'customer','customer_ref':'independent-account-123'}],
            'withdrawals':[{'request_id':'pending-payment','txid':txid,'destination':destination,'amount_satk':400000,'fee_satk':10000,'comment':''}],
            'deposits':[{'txid':deposit.txid,'vout':0,'address':address,'amount_satk':1000000}]}
        return broker,restored,business,txid

    async def test_exact_replay_of_prepared_only_signature_keeps_authority_locked(self):
        from exchange_wallet.pending_recovery import rebroadcast_pending_original
        _,restored,business,txid=await self.pending_confirmed_case(confirmed=False,submitted=False)
        self.assertEqual(self.node.mempool,{})
        raw=restored.db.execute('SELECT raw FROM withdrawals').fetchone()[0]
        from unittest.mock import patch
        with patch('exchange_wallet.wallet.schnorr_sign',side_effect=AssertionError('Replay must not sign')):
            result=await rebroadcast_pending_original(self.authority,restored,business)
        self.assertEqual(result['txid'],txid)
        self.assertIn(txid,self.node.mempool)
        self.assertEqual(restored.db.execute('SELECT raw FROM withdrawals').fetchone()[0],raw)
        self.assertEqual(self.authority.db.execute('SELECT epoch,active_key FROM control').fetchone()[:],(1,'pending-payment'))
        self.assertTrue(restored.recovery_held())
        self.assertEqual(restored.db.execute('SELECT COUNT(*) FROM reservations').fetchone()[0],1)
        await self.mine()
        ready=await rebroadcast_pending_original(self.authority,restored,business)
        self.assertFalse(ready['broadcast'])
        self.assertTrue(ready['ready_for_confirmed_resolution'])

    async def test_exact_replay_duplicate_is_same_mempool_transaction(self):
        from exchange_wallet.pending_recovery import rebroadcast_pending_original
        _,restored,business,txid=await self.pending_confirmed_case(confirmed=False)
        for _ in range(2):
            self.assertEqual((await rebroadcast_pending_original(self.authority,restored,business))['txid'],txid)
        self.assertEqual(list(self.node.mempool),[txid])
        self.assertTrue(restored.recovery_held())

    async def test_exact_replay_receipt_loss_retries_original_signature(self):
        from exchange_wallet.pending_recovery import rebroadcast_pending_original
        _,restored,business,txid=await self.pending_confirmed_case(confirmed=False,submitted=False)
        real=restored.node
        class LoseAck:
            async def call(inner,method,params):
                result=await real.call(method,params)
                if method=='submitTransaction':raise OSError('synthetic lost replay receipt')
                return result
        restored.node=LoseAck()
        with self.assertRaises(WalletError):await rebroadcast_pending_original(self.authority,restored,business)
        self.assertIn(txid,self.node.mempool)
        restored.node=real
        await rebroadcast_pending_original(self.authority,restored,business)
        self.assertEqual(len(self.node.mempool),1)
        self.assertEqual(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0],'pending-payment')

    async def test_exact_replay_wrong_ledger_does_not_submit(self):
        from exchange_wallet.pending_recovery import rebroadcast_pending_original
        _,restored,business,_=await self.pending_confirmed_case(confirmed=False,submitted=False)
        business['withdrawals'][0]['amount_satk']+=1
        with self.assertRaises(WalletError):await rebroadcast_pending_original(self.authority,restored,business)
        self.assertEqual(self.node.mempool,{})

    async def test_exact_replay_changed_signature_does_not_submit(self):
        from exchange_wallet.pending_recovery import rebroadcast_pending_original
        _,restored,business,_=await self.pending_confirmed_case(confirmed=False,submitted=False)
        raw=json.loads(restored.db.execute('SELECT raw FROM withdrawals').fetchone()[0])
        raw['outputs'][0]['amount_satk']+=1
        restored.db.execute('UPDATE withdrawals SET raw=?',(json.dumps(raw),))
        with self.assertRaises((ValueError,WalletError)):
            await rebroadcast_pending_original(self.authority,restored,business)
        self.assertEqual(self.node.mempool,{})

    async def test_exact_replay_canonical_conflict_cannot_resubmit_original(self):
        from exchange_wallet.pending_recovery import rebroadcast_pending_original
        from privacy.wallet_engine import transaction_to_dict
        _,restored,business,txid=await self.pending_confirmed_case(confirmed=False,submitted=False)
        external=StealthWallet(self.wallet.keys[1])
        external.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        conflict=external.create_and_sign_transfer(StealthWallet.generate().address,200000,1000,current_height=1)
        await self.rpc.call('submitTransaction',{'transaction':transaction_to_dict(conflict)})
        await self.mine()
        with self.assertRaises(WalletError):await rebroadcast_pending_original(self.authority,restored,business)
        self.assertNotIn(txid,self.node.mempool)
        self.assertEqual(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0],'pending-payment')
        self.assertTrue(restored.recovery_held())

    async def test_exact_replay_without_anchor_never_submits(self):
        from exchange_wallet.pending_recovery import rebroadcast_pending_original
        _,restored,business,_=await self.pending_confirmed_case(confirmed=False,submitted=False,anchored=False)
        with self.assertRaisesRegex(WalletError,'anchor'):
            await rebroadcast_pending_original(self.authority,restored,business)
        self.assertEqual(self.node.mempool,{})

    async def test_exact_replay_reorg_refuses_original_prefix(self):
        from exchange_wallet.pending_recovery import rebroadcast_pending_original
        _,restored,business,_=await self.pending_confirmed_case(confirmed=False,submitted=False)
        fixtures.ExchangeWalletTests.rewind(self)
        with self.assertRaises(WalletError):await rebroadcast_pending_original(self.authority,restored,business)
        self.assertEqual(self.node.mempool,{})

    async def test_confirmed_pending_resolution_then_separate_activation(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        broker,restored,business,txid=await self.pending_confirmed_case()
        result=await resolve_confirmed_pending(self.authority,restored,business,NEXT)
        self.assertEqual(result['txid'],txid)
        self.assertTrue(restored.recovery_held())
        self.assertEqual(self.authority.db.execute('SELECT epoch FROM control').fetchone()[0],2)
        with self.assertRaises(WalletError):await broker.call('getnewaddress',['old'],idempotency_key='old-owner')
        replacement=JournalBroker(restored,self.authority,NEXT,2)
        await activate_recovered(replacement,business)
        await replacement.call('getnewaddress',['next'],idempotency_key='next-owner')
        self.assertEqual(restored.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0],1)

    async def test_unconfirmed_pending_resolution_keeps_original_operation(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        _,restored,business,_=await self.pending_confirmed_case(confirmed=False)
        with self.assertRaises(WalletError):await resolve_confirmed_pending(self.authority,restored,business,NEXT)
        self.assertEqual(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0],'pending-payment')
        self.assertTrue(restored.recovery_held())

    async def test_wrong_external_pending_ledger_does_not_rotate(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        _,restored,business,_=await self.pending_confirmed_case()
        business['withdrawals'][0]['fee_satk']+=1
        with self.assertRaises(WalletError):await resolve_confirmed_pending(self.authority,restored,business,NEXT)
        self.assertEqual(self.authority.db.execute('SELECT epoch FROM control').fetchone()[0],1)

    async def test_unanchored_pending_resolution_is_rejected(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        _,restored,business,_=await self.pending_confirmed_case(anchored=False)
        with self.assertRaisesRegex(WalletError,'anchor'):
            await resolve_confirmed_pending(self.authority,restored,business,NEXT)

    async def test_pending_resolution_rejects_original_owner_secret(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        _,restored,business,_=await self.pending_confirmed_case()
        with self.assertRaises(WalletError):await resolve_confirmed_pending(self.authority,restored,business,SECRET)
        self.assertEqual(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0],'pending-payment')

    async def test_pending_resolution_rejects_local_fingerprint_change(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        _,restored,business,_=await self.pending_confirmed_case()
        restored.db.execute("UPDATE broker_operations SET fingerprint='changed' WHERE key='pending-payment'")
        with self.assertRaises(WalletError):await resolve_confirmed_pending(self.authority,restored,business,NEXT)
        self.assertEqual(self.authority.db.execute('SELECT epoch FROM control').fetchone()[0],1)

    async def test_pending_resolution_does_not_bypass_later_chain_reorg(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        _,restored,business,_=await self.pending_confirmed_case()
        await resolve_confirmed_pending(self.authority,restored,business,NEXT)
        fixtures.ExchangeWalletTests.rewind(self)
        replacement=JournalBroker(restored,self.authority,NEXT,2)
        with self.assertRaises(WalletError):await activate_recovered(replacement,business)
        self.assertTrue(restored.recovery_held())

    async def test_pending_resolution_rejects_changed_signed_payload(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        _,restored,business,_=await self.pending_confirmed_case()
        raw=json.loads(restored.db.execute('SELECT raw FROM withdrawals').fetchone()[0])
        raw['outputs'][0]['amount_satk']+=1
        restored.db.execute('UPDATE withdrawals SET raw=?',(json.dumps(raw),))
        with self.assertRaises((ValueError,WalletError)):
            await resolve_confirmed_pending(self.authority,restored,business,NEXT)
        self.assertEqual(self.authority.db.execute('SELECT epoch FROM control').fetchone()[0],1)

    async def test_pending_resolution_replays_after_local_commit_failure(self):
        from exchange_wallet.pending_recovery import resolve_confirmed_pending
        from unittest.mock import patch
        _,restored,business,txid=await self.pending_confirmed_case()
        original=restored.store.audit
        def fail_local(event,payload):
            if event=='pending_confirmed_reconciled':raise OSError('synthetic local commit interruption')
            return original(event,payload)
        with patch.object(restored.store,'audit',fail_local):
            with self.assertRaises(OSError):await resolve_confirmed_pending(self.authority,restored,business,NEXT)
        result=await resolve_confirmed_pending(self.authority,restored,business,NEXT)
        self.assertEqual(result['txid'],txid)
        self.assertEqual(self.authority.db.execute("SELECT COUNT(*) FROM audit WHERE event='pending_confirmed_resolved'").fetchone()[0],1)
        self.assertEqual(self.authority.db.execute('SELECT epoch FROM control').fetchone()[0],2)
        self.assertTrue(restored.recovery_held())

    async def test_anchored_authority_supports_real_signed_payment(self):
        broker=self.enroll(anchored=True)
        address=await broker.call('getnewaddress',['anchored-customer'],idempotency_key='anchored-address')
        await self.deposit(address)
        destination=StealthWallet.generate().address
        txid=await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='anchored-payment')
        await self.mine()
        self.assertEqual((await broker.call('gettransaction',[txid]))['confirmations'],1)
        self.assertIsNone(self.authority.anchor.db.execute('SELECT pending FROM anchor').fetchone()[0])
        path=self.authority.path;anchor=self.authority.anchor.path
        self.authority.close()
        self.authority=JournalAuthority(path,anchor_path=anchor)
        broker.authority=self.authority
        self.assertEqual(await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='anchored-payment'),txid)

    async def test_snapshot_worker_does_not_block_read_only_rpc(self):
        import threading
        from unittest.mock import patch
        from exchange_wallet import journal
        broker=self.enroll();started=threading.Event();release=threading.Event()
        original=journal._snapshot_live_image
        def slow(path):
            started.set()
            if not release.wait(5):raise AssertionError('Snapshot worker did not receive release')
            return original(path)
        with patch.object(journal,'_snapshot_live_image',slow):
            task=asyncio.create_task(broker.call('getnewaddress',['worker'],idempotency_key='worker-address'))
            try:
                for _ in range(100):
                    if started.is_set():break
                    await asyncio.sleep(0.01)
                self.assertTrue(started.is_set())
                info=await asyncio.wait_for(broker.call('getwalletinfo'),0.5)
                self.assertIn('scanning',info)
            finally:
                release.set()
            await task

    async def test_indexed_outbox_missing_record_blocks_completion(self):
        broker=self.enroll();real=broker.authority
        class Offline:
            async def call(inner,method,params):
                if method=='append':raise OSError('synthetic outbox transport outage')
                return await real.call(method,params)
        broker.authority=Offline()
        with self.assertRaises(OSError):await broker.call('getnewaddress',['retained'],idempotency_key='outbox-missing')
        box=self.wallet.store.meta('journal_outbox')
        self.assertEqual(box['format'],'btck-journal-outbox-v3')
        self.assertLess(len(json.dumps(box)),512)
        self.wallet.db.execute('UPDATE journal_outbox_records SET ordinal=1000000 WHERE batch=? AND ordinal=?',(box['batch'],box['next']))
        broker.authority=real
        with self.assertRaisesRegex(WalletError,'missing'):await broker.flush()
        self.assertIsNotNone(self.wallet.store.meta('journal_outbox'))
        self.assertEqual(real.db.execute('SELECT active_key FROM control').fetchone()[0],'outbox-missing')

    async def test_delta_checkpoint_restores_full_then_changed_state(self):
        broker=self.enroll()
        await broker.call('getnewaddress',['first'],idempotency_key='delta-first')
        await broker.call('getnewaddress',['second'],idempotency_key='delta-second')
        manifests=[json.loads(r[0]) for r in self.authority.db.execute('SELECT payload FROM records')]
        manifests=[p for p in manifests if p['public'].get('phase')=='completed']
        self.assertEqual(manifests[0]['public']['image_codec'],'sqlite-full-v1')
        self.assertEqual(manifests[-1]['public']['image_codec'],'sqlite-block-delta-v1')
        output=self.path.parent/'delta-restored.db'
        await restore_latest(self.wallet.store.seed,self.wallet.identity,self.authority,
                             {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},output)
        db=sqlite3.connect(output)
        try:self.assertEqual(db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],3)
        finally:db.close()

    async def test_new_broker_after_rotation_falls_back_to_full_checkpoint(self):
        broker=self.enroll()
        await broker.call('getnewaddress',['first'],idempotency_key='before-restart')
        self.wallet.close()
        self.wallet=ExchangeWallet(self.path,fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.authority.rotate_offline(NEXT)
        replacement=JournalBroker(self.wallet,self.authority,NEXT,2)
        await replacement.call('getnewaddress',['after'],idempotency_key='after-restart')
        latest=json.loads(self.authority.db.execute('SELECT payload FROM records ORDER BY seq DESC LIMIT 1').fetchone()[0])
        self.assertEqual(latest['public']['image_codec'],'sqlite-full-v1')
        output=self.path.parent/'restart-full.db'
        await restore_latest(self.wallet.store.seed,self.wallet.identity,self.authority,
                             {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},output)
        db=sqlite3.connect(output)
        try:self.assertEqual(db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],3)
        finally:db.close()

    async def test_delta_manifest_receipt_loss_retries_then_safe_full_fallback(self):
        broker=self.enroll();real=self.authority
        await broker.call('getnewaddress',['first'],idempotency_key='delta-base')
        class LoseDeltaReceipt:
            lost=False
            async def call(inner,method,params):
                result=await real.call(method,params)
                public=params.get('payload',{}).get('public',{})
                if method=='append' and public.get('phase')=='completed' and public.get('image_codec')=='sqlite-block-delta-v1' and not inner.lost:
                    inner.lost=True
                    raise OSError('synthetic committed delta receipt loss')
                return result
        broker.authority=LoseDeltaReceipt()
        with self.assertRaises(OSError):await broker.call('getnewaddress',['second'],idempotency_key='delta-lost')
        broker.authority=real
        await broker.call('getnewaddress',['second'],idempotency_key='delta-lost')
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],3)
        output=self.path.parent/'delta-receipt-restored.db'
        await restore_latest(self.wallet.store.seed,self.wallet.identity,self.authority,
                             {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},output)
        self.assertIsNone(self.wallet.store.meta('journal_outbox'))

    async def test_large_snapshot_append_and_restore_over_actual_http(self):
        broker = self.enroll()
        server = WalletRPCServer(self.authority,fixtures.TOKEN,port=0)
        await server.start(poll=False)
        try:
            client = HTTPNodeRPCClient('http://127.0.0.1:'+str(server.port)+'/',fixtures.TOKEN)
            broker.authority = client
            raw = os.urandom(450000)
            self.wallet.db.execute('CREATE TABLE http_capacity_fixture(data BLOB NOT NULL)')
            self.wallet.db.execute('INSERT INTO http_capacity_fixture VALUES(?)',(raw,))
            await broker.call('getnewaddress',['http-chunks'],idempotency_key='http-chunks')
            output = self.path.parent/'http-restored.db'
            await restore_latest(self.wallet.store.seed,self.wallet.identity,client,
                                 {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},output)
            db = sqlite3.connect(output)
            try:self.assertEqual(db.execute('SELECT data FROM http_capacity_fixture').fetchone()[0],raw)
            finally:db.close()
        finally:await server.stop()

    async def test_legacy_v1_checkpoint_remains_readable(self):
        import hmac
        from exchange_wallet.recovery import canonical
        from privacy.wallet_crypto import aead_encrypt
        broker = self.enroll()
        public = {'format':'btck-journal-snapshot-v1','wallet_id':wallet_id(self.wallet),
                  'identity':self.wallet.identity,'phase':'completed','owner_epoch':1}
        nonce = os.urandom(12)
        key = hmac.digest(self.wallet.store.seed,b'BTCK/journal-checkpoint/v1','sha256')
        stage = sqlite3.connect(':memory:')
        try:
            stage.executescript('\n'.join(self.wallet.db.iterdump()))
            raw = stage.serialize()
        finally:stage.close()
        ciphertext, tag = aead_encrypt(key,nonce,raw,canonical(public))
        payload = {'public':public,'nonce':nonce.hex(),'ciphertext':ciphertext.hex(),'tag':tag.hex()}
        await broker.request('begin',operation='legacy-fixture',fingerprint='legacy',head=self.authority.head())
        ack = await broker.request('append',operation='legacy-fixture',event='f'*64,head=self.authority.head(),payload=payload)
        await broker.request('finish',operation='legacy-fixture',head=ack)
        output = self.path.parent/'legacy-restored.db'
        await restore_latest(self.wallet.store.seed,self.wallet.identity,self.authority,
                             {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},output)
        db = sqlite3.connect(output)
        try:self.assertEqual(db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],1)
        finally:db.close()

    async def test_large_checkpoint_crosses_old_limit_and_restores_exact_bytes(self):
        broker = self.enroll()
        raw = os.urandom(600000)
        self.wallet.db.execute('CREATE TABLE capacity_fixture(data BLOB NOT NULL)')
        self.wallet.db.execute('INSERT INTO capacity_fixture VALUES(?)',(raw,))
        await broker.call('getnewaddress',['large'],idempotency_key='large-address')
        records = self.authority.db.execute('SELECT payload FROM records').fetchall()
        self.assertGreater(sum(len(r[0]) for r in records),800000)
        self.assertTrue(all(len(r[0])<800000 for r in records))
        self.assertGreater(self.wallet.db.execute('SELECT COUNT(*) FROM journal_outbox_records').fetchone()[0],0)
        output = self.path.parent/'large-restored.db'
        await restore_latest(self.wallet.store.seed,self.wallet.identity,self.authority,
                             {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},output)
        db = sqlite3.connect(output)
        try:
            self.assertEqual(db.execute('SELECT data FROM capacity_fixture').fetchone()[0],raw)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM journal_outbox_records').fetchone()[0],0)
        finally:db.close()

    async def test_chunk_receipt_loss_retries_exact_event_and_partial_restore_is_rejected(self):
        broker = self.enroll()
        self.wallet.db.execute('CREATE TABLE capacity_fixture(data BLOB NOT NULL)')
        self.wallet.db.execute('INSERT INTO capacity_fixture VALUES(?)',(os.urandom(500000),))
        real = self.authority
        class LoseReceipt:
            count = 0
            async def call(inner, method, params):
                result = await real.call(method,params)
                if method == 'append':
                    inner.count += 1
                    if inner.count == 2:raise OSError('synthetic committed chunk receipt lost')
                return result
        broker.authority = LoseReceipt()
        with self.assertRaises(OSError):
            await broker.call('getnewaddress',['chunk-retry'],idempotency_key='chunk-key')
        first = real.head()
        self.assertEqual(first['seq'],2)
        output = self.path.parent/'partial-must-not-exist.db'
        with self.assertRaises(WalletError):
            await restore_latest(self.wallet.store.seed,self.wallet.identity,real,
                                 {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},output)
        self.assertFalse(output.exists())
        broker.authority = real
        address = await broker.call('getnewaddress',['chunk-retry'],idempotency_key='chunk-key')
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],2)
        self.assertEqual(real.db.execute('SELECT COUNT(DISTINCT event) FROM records WHERE seq<=2').fetchone()[0],2)
        self.assertEqual(await broker.call('getnewaddress',['chunk-retry'],idempotency_key='chunk-key'),address)
        self.assertIsNone(self.wallet.store.meta('journal_outbox'))
        await restore_latest(self.wallet.store.seed,self.wallet.identity,real,
                             {'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT},self.path.parent/'complete.db')

    async def test_custom_fee_is_part_of_journal_intent(self):
        broker, destination = await self.setup_payment()
        params = [destination,'0.004','',{'fee_satk':30000}]
        txid = await broker.call('sendtoaddress', params, idempotency_key='journal-fee')
        self.assertEqual(await broker.call('sendtoaddress',params,idempotency_key='journal-fee'),txid)
        with self.assertRaises(WalletError):
            await broker.call('sendtoaddress',[destination,'0.004','',{'fee_satk':31000}],idempotency_key='journal-fee')
        self.assertEqual(self.wallet.db.execute('SELECT fee FROM withdrawals').fetchone()[0],30000)

    async def test_rpc_parameter_key_preserves_journal_retry_identity(self):
        broker, destination = await self.setup_payment()
        server = WalletRPCServer(broker, fixtures.TOKEN)
        req = {'jsonrpc':'2.0','id':1,'method':'sendtoaddress',
               'params':[destination,'0.004','','journal-transport']}
        first = await server.dispatch(req, None)
        self.assertIn('result', first)
        req['params'] = req['params'][:3]
        second = await server.dispatch(req, 'journal-transport')
        self.assertEqual(first['result'], second['result'])
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0], 1)
        self.assertIsNone(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0])

    async def test_address_ack_is_durable_and_same_business_retry_returns_same_address(self):
        broker=self.enroll()
        address=await broker.call('getnewaddress',['customer'],idempotency_key='address-business')
        self.assertGreater(self.authority.head()['seq'],0)
        self.assertEqual(await broker.call('getnewaddress',['customer'],idempotency_key='address-business'),address)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],2)
        with self.assertRaises(WalletError):await broker.call('getnewaddress',['changed'],idempotency_key='address-business')
        with self.assertRaises(WalletError):await self.wallet.call('getnewaddress')

    async def test_signed_intent_is_journalled_before_any_node_broadcast(self):
        broker,destination=await self.setup_payment();real=self.wallet.node
        test=self
        class InspectBroadcast:
            async def call(self,method,params):
                if method=='submitTransaction':
                    row=test.authority.db.execute('SELECT payload FROM records ORDER BY seq DESC LIMIT 1').fetchone()
                    test.assertIn('prepared',row['payload'])
                    test.assertIsNone(test.wallet.store.meta('journal_outbox'))
                    test.assertGreater(test.wallet.store.meta('journal_head')['seq'],1)
                return await real.call(method,params)
        self.wallet.node=InspectBroadcast()
        txid=await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='withdrawal-business')
        await self.mine()
        self.assertEqual((await broker.call('gettransaction',[txid]))['confirmations'],1)
        self.assertIsNone(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0])

    async def test_witness_outage_prevents_payment_and_reserves_original_intent(self):
        broker,destination=await self.setup_payment();real=broker.authority
        class Offline:
            async def call(self,method,params):
                if method=='append':raise OSError('synthetic independent witness outage')
                return await real.call(method,params)
        broker.authority=Offline()
        with self.assertRaises(OSError):await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='withdrawal-business')
        self.assertEqual(self.node.mempool,{})
        row=dict(self.wallet.db.execute('SELECT * FROM withdrawals').fetchone())
        self.assertEqual(row['state'],'unknown');self.assertIsNotNone(self.wallet.store.meta('journal_outbox'))
        broker.authority=real
        txid=await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='withdrawal-business')
        self.assertEqual(txid,row['txid']);self.assertEqual(len(self.node.mempool),1)

    async def test_lost_journal_ack_and_address_retry_do_not_allocate_another_address(self):
        broker=self.enroll();real=broker.authority
        class LostAck:
            failed=False
            async def call(self,method,params):
                result=await real.call(method,params)
                if method=='append' and not self.failed:self.failed=True;raise OSError('lost durable ack')
                return result
        broker.authority=LostAck()
        with self.assertRaises(OSError):await broker.call('getnewaddress',['customer'],idempotency_key='address-business')
        address=self.wallet.db.execute('SELECT address FROM addresses WHERE idx=1').fetchone()[0]
        broker.authority=real
        self.assertEqual(await broker.call('getnewaddress',['customer'],idempotency_key='address-business'),address)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],2)

    async def test_all_original_files_unavailable_restore_from_independent_journal_and_old_seed(self):
        backup=self.wallet.store.backup('initial.db')
        old=ExchangeWallet(backup,fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        seed,identity=old.store.seed,old.identity;old.close()
        broker,destination=await self.setup_payment()
        recovery_auth={'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT}
        txid=await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='withdrawal-business')
        self.wallet.close();self.wallet=None
        # Retain all original files as evidence; move the whole directory aside.
        # Only the independent witness directory remains used, plus old seed.
        directory=self.path.parent/'lost-source-preserved';directory.mkdir(mode=0o700)
        for p in list(self.path.parent.iterdir()):
            if p.name.startswith('wallet.db'):p.rename(directory/p.name)
        recovered=self.path.parent/'recovered.db'
        receipt=await restore_latest(seed,identity,self.authority,recovery_auth,recovered)
        self.assertTrue(receipt['restored_audit_only'])
        self.wallet=ExchangeWallet(recovered,fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.assertEqual(self.wallet.db.execute('SELECT txid FROM withdrawals').fetchone()[0],txid)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],2)
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM reservations').fetchone()[0],1)
        await self.mine()
        self.assertEqual((await self.wallet.call('gettransaction',[txid]))['confirmations'],1)
        with self.assertRaises(WalletError):await self.wallet.call('getnewaddress')
        with self.assertRaises(WalletError):await self.wallet.call('sendtoaddress',[destination,'0.004'],idempotency_key='withdrawal-business')

    async def test_two_runtime_copies_cannot_share_the_writer_generation(self):
        broker=self.enroll();await broker.call('getnewaddress',['first'],idempotency_key='first')
        # A native inactive backup remains held regardless of witness enrollment.
        self.wallet.store.backup('copy.db')
        other=ExchangeWallet(self.path.parent/'backups/copy.db',fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.others=[other];second=JournalBroker(other,self.authority,SECRET,1)
        with self.assertRaisesRegex(WalletError,'Another runtime'):
            await second.call('getnewaddress',['second'],idempotency_key='second')
        self.assertEqual(other.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],2)

    async def test_rotation_invalidates_old_credential_and_old_runtime(self):
        broker=self.enroll();await broker.call('getnewaddress',['first'],idempotency_key='first')
        self.assertEqual(self.authority.rotate_offline(NEXT),2)
        with self.assertRaisesRegex(WalletError,'stale'):
            await broker.call('getnewaddress',['old'],idempotency_key='old')
        replacement=JournalBroker(self.wallet,self.authority,NEXT,2)
        await replacement.call('getnewaddress',['next'],idempotency_key='next')
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],3)

    async def test_unknown_operation_never_expires_into_automatic_takeover(self):
        broker,destination=await self.setup_payment();real=self.wallet.node
        class LostNodeAck:
            async def call(self,method,params):
                result=await real.call(method,params)
                if method=='submitTransaction':raise OSError('lost node ack')
                return result
        self.wallet.node=LostNodeAck()
        with self.assertRaises(WalletError):await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='withdrawal-business')
        with self.assertRaisesRegex(WalletError,'Unresolved'):self.authority.rotate_offline(NEXT)
        self.assertEqual(len(self.node.mempool),1)
        self.wallet.node=real
        await self.mine()
        txid=await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='withdrawal-business')
        self.assertEqual(len(self.node.mempool),0)
        self.assertEqual(self.authority.rotate_offline(NEXT),2)

    async def test_real_http_witness_and_no_admin_rotation_rpc(self):
        broker=self.enroll()
        server=WalletRPCServer(self.authority,fixtures.TOKEN,port=0);await server.start(poll=False)
        try:
            broker.authority=HTTPNodeRPCClient(f'http://127.0.0.1:{server.port}/',fixtures.TOKEN)
            address=await broker.call('getnewaddress',['http'],idempotency_key='http-business')
            self.assertEqual(address,self.wallet._key(1).get_public_stealth_address())
            with self.assertRaises(Exception):await broker.request('rotate',operation='forbidden')
        finally:await server.stop()

    async def test_truncated_or_changed_history_is_rejected_and_no_output_created(self):
        broker=self.enroll();await broker.call('getnewaddress',['customer'],idempotency_key='customer')
        real=self.authority
        class Truncated:
            async def call(self,method,params):
                result=await real.call(method,params)
                if method=='records':result['records']=[]
                return result
        output=self.path.parent/'bad.db'
        with self.assertRaises(WalletError):
            await restore_latest(self.wallet.store.seed,self.wallet.identity,Truncated(),broker.auth,output)
        self.assertFalse(output.exists())

    async def test_read_only_recovery_secret_survives_lost_runtime_but_cannot_write(self):
        broker=self.enroll();await broker.call('getnewaddress',['first'],idempotency_key='first')
        reader={'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT}
        self.assertEqual(await self.authority.call('head',reader),self.authority.head())
        with self.assertRaises(WalletError):await self.authority.call('begin',{**reader,'operation':'forbidden','head':self.authority.head(),'fingerprint':'bad'})
        self.assertIsNone(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0])

    async def test_rolled_back_local_wallet_cannot_write_under_a_fresh_generation(self):
        backup=self.wallet.store.backup('old.db')
        broker=self.enroll();await broker.call('getnewaddress',['new'],idempotency_key='new')
        self.authority.rotate_offline(NEXT)
        stale=ExchangeWallet(backup,fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.others=[stale];replacement=JournalBroker(stale,self.authority,NEXT,2)
        with self.assertRaisesRegex(WalletError,'behind the independent journal'):
            await replacement.call('getnewaddress',['stale'],idempotency_key='stale')
        self.assertEqual(stale.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],1)

    async def test_real_process_death_after_journal_before_broadcast_preserves_payment(self):
        backup=self.wallet.store.backup('initial.db')
        old=ExchangeWallet(backup,fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        seed,identity=old.store.seed,old.identity;old.close()
        address=await self.wallet.call('getnewaddress',['before-enrollment']);await self.deposit(address)
        destination=StealthWallet.generate().address;self.enroll()
        witness_server=WalletRPCServer(self.authority,fixtures.TOKEN,port=0);await witness_server.start(poll=False)
        node_server=await asyncio.start_server(self.node.handle_http_request,'127.0.0.1',0)
        node_port=node_server.sockets[0].getsockname()[1]
        self.wallet.close();self.wallet=None
        code='''import asyncio,os,sys
from exchange_wallet.wallet import ExchangeWallet
from exchange_wallet.journal import JournalBroker
from node.rpc_client import HTTPNodeRPCClient
class CrashNode(HTTPNodeRPCClient):
 async def call(self,method,params=None,**kw):
  if method=='submitTransaction':os._exit(23)
  return await super().call(method,params,**kw)
async def run():
 w=ExchangeWallet(sys.argv[1],sys.argv[2],CrashNode(sys.argv[3]),network='simnet',min_confirmations=1)
 b=JournalBroker(w,HTTPNodeRPCClient(sys.argv[4],sys.argv[5]),sys.argv[6],1)
 await b.call('sendtoaddress',[sys.argv[7],'0.004'],idempotency_key='crashed-payment')
asyncio.run(run())
'''
        try:
            process=await asyncio.create_subprocess_exec(sys.executable,'-c',code,str(self.path),fixtures.PASSWORD,
                f'http://127.0.0.1:{node_port}/rpc',f'http://127.0.0.1:{witness_server.port}/',fixtures.TOKEN,SECRET,destination,
                env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')},
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
            _,err=await asyncio.wait_for(process.communicate(),30)
            self.assertEqual(process.returncode,23,err.decode());self.assertEqual(self.node.mempool,{})
            with self.assertRaisesRegex(WalletError,'Unresolved'):self.authority.rotate_offline(NEXT)
            output=self.path.parent/'restored-unknown.db'
            reader={'wallet_id':self.authority.db.execute('SELECT wallet FROM control').fetchone()[0],'audit_secret':AUDIT}
            await restore_latest(seed,identity,self.authority,reader,output)
            self.wallet=ExchangeWallet(output,fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
            row=self.wallet.db.execute('SELECT * FROM withdrawals').fetchone()
            self.assertEqual(row['state'],'unknown');self.assertEqual(row['request_id'],'crashed-payment')
            self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM reservations').fetchone()[0],1)
            with self.assertRaises(WalletError):await self.wallet.call('sendtoaddress',[destination,'0.004'],idempotency_key='crashed-payment')
        finally:
            await witness_server.stop();node_server.close();await node_server.wait_closed()

    async def test_mainnet_broker_is_rejected_before_enrollment(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        with patch.object(self.wallet,'network',SimpleNamespace(is_mainnet=True)):
            with self.assertRaisesRegex(WalletError,'Mainnet'):
                JournalBroker(self.wallet,None,SECRET,1)
        self.assertIsNone(self.wallet.store.meta('journal_required'))

    async def test_invalid_or_definitely_unsigned_requests_do_not_leave_an_open_writer(self):
        broker=self.enroll()
        with self.assertRaises(WalletError):await broker.call('sendtoaddress',['invalid','0.004'],idempotency_key='invalid')
        destination=StealthWallet.generate().address
        for _ in range(2):
            with self.assertRaisesRegex(WalletError,'Insufficient'):
                await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='no-funds')
        self.assertIsNone(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0])
        self.assertEqual(self.wallet.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0],0)
        await broker.call('getnewaddress',['new-request'],idempotency_key='new-request')

    async def test_numeric_and_string_amount_retry_have_the_same_business_fingerprint(self):
        from decimal import Decimal
        broker,destination=await self.setup_payment()
        txid=await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='payment')
        self.assertEqual(await broker.call('sendtoaddress',[destination,Decimal('0.004')],idempotency_key='payment'),txid)
        self.assertEqual(len(self.node.mempool),1)

    async def test_broker_http_frontend_returns_address_and_never_key_material(self):
        import json
        broker=self.enroll();server=WalletRPCServer(broker,fixtures.TOKEN,port=0);await server.start(poll=False)
        try:
            reader,writer=await asyncio.open_connection('127.0.0.1',server.port)
            raw=json.dumps({'jsonrpc':'2.0','id':1,'method':'getnewaddress','params':['customer']}).encode()
            headers=f'POST / HTTP/1.1\r\nAuthorization: Bearer {fixtures.TOKEN}\r\nIdempotency-Key: customer\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n'
            writer.write(headers.encode()+raw);await writer.drain();response=await reader.read();writer.close();await writer.wait_closed()
            body=response.split(b'\r\n\r\n',1)[1]
            self.assertEqual(json.loads(body)['result'],self.wallet._key(1).get_public_stealth_address())
            self.assertNotIn(self.wallet.store.seed.hex().encode(),body)
            self.assertNotIn(SECRET.encode(),body)
        finally:await server.stop()

    async def test_full_recovery_reconciles_external_ledger_and_uses_only_new_owner(self):
        from exchange_wallet.recovery import BUSINESS_FORMAT
        seed,identity=self.wallet.store.seed,self.wallet.identity
        broker=self.enroll()
        address=await broker.call('getnewaddress',['customer'],idempotency_key='address')
        deposit,_=await self.deposit(address)
        destination=StealthWallet.generate().address
        txid=await broker.call('sendtoaddress',[destination,'0.004'],idempotency_key='payment');await self.mine()
        restored_path=self.path.parent/'reconciled.db'
        audit={'wallet_id':wallet_id(self.wallet),'audit_secret':AUDIT}
        receipt=await restore_latest(seed,identity,self.authority,audit,restored_path)
        self.authority.rotate_offline(NEXT)
        restored=ExchangeWallet(restored_path,fixtures.PASSWORD,self.rpc,network='simnet',min_confirmations=1)
        self.others=[restored];replacement=JournalBroker(restored,self.authority,NEXT,2)
        business={'format':BUSINESS_FORMAT,'wallet_id':wallet_id(restored),'checkpoint_sha256':receipt['journal_head']['hash'],
            'addresses':[{'idx':1,'address':address,'label':'customer','customer_ref':'exchange-account-123'}],
            'withdrawals':[{'request_id':'payment','txid':txid,'destination':destination,'amount_satk':400_000,'fee_satk':10_000,'comment':''}],
            'deposits':[{'txid':deposit.txid,'vout':0,'address':address,'amount_satk':1_000_000}]}
        wrong=copy.deepcopy(business);wrong['withdrawals'][0]['amount_satk']+=1
        with self.assertRaises(WalletError):await activate_recovered(replacement,wrong)
        from unittest.mock import patch
        with patch.object(replacement,'auth',{**replacement.auth,'epoch':1}):
            with self.assertRaisesRegex(WalletError,'strictly newer'):
                await activate_recovered(replacement,business)
        self.assertIsNone(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0])
        await activate_recovered(replacement,business)
        self.assertEqual(restored.store.meta('recovery_business_ledger'),business)
        await replacement.call('getnewaddress',['next-customer'],idempotency_key='next-customer')
        with self.assertRaises(WalletError):await broker.call('getnewaddress',['old-writer'],idempotency_key='old-writer')
        with self.assertRaises(WalletError):await restored.call('getnewaddress')

    async def test_changed_record_content_is_rejected_without_a_recovery_file(self):
        import json
        broker=self.enroll();await broker.call('getnewaddress',['customer'],idempotency_key='customer')
        real=self.authority
        class Changed:
            async def call(self,method,params):
                result=await real.call(method,params)
                if method=='records' and result['records']:
                    payload=json.loads(result['records'][0]['payload']);payload['nonce']='00'*12
                    result['records'][0]['payload']=json.dumps(payload)
                return result
        output=self.path.parent/'changed.db'
        with self.assertRaises(WalletError):
            await restore_latest(self.wallet.store.seed,self.wallet.identity,Changed(),broker.auth,output)
        self.assertFalse(output.exists())
