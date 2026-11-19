"""Non-value recovery acceptance: no real keys, funds, production RPC or services."""
import asyncio
import copy
import json
import os
from pathlib import Path
import sys
import unittest

from tests import test_exchange_wallet_rpc as fixtures
PASSWORD = fixtures.PASSWORD
from exchange_wallet.wallet import ExchangeWallet, WalletError
from exchange_wallet.recovery import (seal_source, import_checkpoint, assess, activate_local,
    retry_signed, read_private_json, write_private_json, digest, wallet_id, BUSINESS_FORMAT,
    _key, canonical)
from privacy.wallet_engine import StealthWallet, transaction_to_dict
from privacy.wallet_crypto import aead_encrypt


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ExchangeWalletTests.asyncSetUp
    mine = fixtures.ExchangeWalletTests.mine
    deposit = fixtures.ExchangeWalletTests.deposit
    rewind = fixtures.ExchangeWalletTests.rewind

    async def asyncTearDown(self):
        for wallet in getattr(self, 'restored', []):
            wallet.close()
        await fixtures.ExchangeWalletTests.asyncTearDown(self)

    async def backup(self, name='old.db'):
        await self.wallet.call('backupwallet', [name])
        return self.path.parent/'backups'/name

    def restore(self, backup):
        wallet = ExchangeWallet(backup, PASSWORD, self.rpc, network='simnet', min_confirmations=1)
        if not hasattr(self, 'restored'):
            self.restored = []
        self.restored.append(wallet)
        return wallet

    async def seal(self):
        out = self.path.parent/'checkpoint.json'
        anchor = await seal_source(self.wallet, out)
        return read_private_json(out), anchor['checkpoint_sha256']

    async def prepare(self, *, pending=False):
        backup = await self.backup()
        address = await self.wallet.call('getnewaddress', ['customer-after-backup'])
        dep, _ = await self.deposit(address)
        destination = StealthWallet.generate().address
        txid = await self.wallet.call('sendtoaddress', [destination, '0.004', 'business-note'],
                                      idempotency_key='business-withdrawal')
        if not pending:
            await self.mine()
            await self.wallet.synchronize()
        envelope, anchor = await self.seal()
        restored = self.restore(backup)
        await import_checkpoint(restored, envelope, anchor)
        # Independent fixture ledger built from customer/business requests and
        # external payment TXID, never from recovery.business_view().
        business = {'format': BUSINESS_FORMAT, 'wallet_id': wallet_id(self.wallet),
            'checkpoint_sha256': anchor,
            'addresses': [{'idx': 1, 'address': address, 'label': 'customer-after-backup', 'customer_ref':'account-123'}],
            'withdrawals': [{'request_id': 'business-withdrawal', 'txid': txid,
                'destination': destination, 'amount_satk': 400_000, 'fee_satk': 10_000, 'comment': 'business-note'}],
            'deposits': [{'txid': dep.txid, 'vout': 0, 'address': address, 'amount_satk': 1_000_000}]}
        return restored, business, envelope, anchor, backup

    async def test_custom_fee_survives_encrypted_recovery_import(self):
        backup = await self.backup()
        address = await self.wallet.call('getnewaddress',['fee-recovery'])
        await self.deposit(address)
        destination = StealthWallet.generate().address
        txid = await self.wallet.call('sendtoaddress',[destination,'0.004','',{'fee_satk':22000}],idempotency_key='recover-fee')
        envelope, anchor = await self.seal()
        target = self.restore(backup)
        await import_checkpoint(target,envelope,anchor)
        row = target.db.execute('SELECT * FROM withdrawals WHERE request_id=?',('recover-fee',)).fetchone()
        self.assertEqual((row['txid'],row['fee']),(txid,22000))
        self.assertTrue(target.recovery_held())

    async def test_old_backup_recovers_missing_addresses_and_confirmed_withdrawal(self):
        target, business, envelope, anchor, _ = await self.prepare()
        self.assertTrue((await assess(target, business))['ready_for_local_activation'])
        self.assertEqual(await target.call('getbalance'), __import__('decimal').Decimal('0.0059'))
        for wallet in (self.wallet, target):
            with self.assertRaises(WalletError):
                await wallet.call('getnewaddress', ['blocked'])
        receipt = await activate_local(target, self.wallet, business)
        self.assertTrue(receipt['source_remains_fenced'])
        self.assertEqual(self.wallet.store.meta('spend_hold')['reason'],'recovery_source_fenced')
        self.assertEqual(target.store.meta('recovery_business_ledger'),business)
        self.assertIsNotNone(target.store.meta('backup_marker'))  # evidence retained
        address = await target.call('getnewaddress', ['next-customer'])
        self.assertEqual(address, target._key(2).get_public_stealth_address())
        destination = business['withdrawals'][0]['destination']
        self.assertEqual(await target.call('sendtoaddress', [destination, '0.004', 'business-note'],
                         idempotency_key='business-withdrawal'), business['withdrawals'][0]['txid'])
        self.assertEqual(len(self.node.mempool), 0)
        with self.assertRaises(WalletError):
            await self.wallet.call('sendtoaddress', [destination,'0.001'], idempotency_key='source-new-send')
        with self.assertRaises(WalletError):
            await import_checkpoint(target, envelope, anchor)

    async def test_unknown_payment_stays_held_until_same_signed_retry_is_confirmed(self):
        target, business, _, _, _ = await self.prepare(pending=True)
        raw = target.db.execute('SELECT raw FROM withdrawals').fetchone()[0]
        before = dict(self.node.mempool)
        report = await assess(target, business)
        self.assertIn('withdrawal_not_canonically_confirmed', report['blockers'])
        with self.assertRaises(WalletError):
            await activate_local(target, self.wallet, business)
        result = await retry_signed(target, self.wallet, business, 'business-withdrawal')
        self.assertEqual(result, business['withdrawals'][0]['txid'])
        self.assertEqual(dict(self.node.mempool), before)
        self.assertEqual(target.db.execute('SELECT raw FROM withdrawals').fetchone()[0], raw)
        with self.assertRaises(WalletError):
            await target.call('sendtoaddress', [StealthWallet.generate().address,'0.001'], idempotency_key='other')
        await self.mine()
        await activate_local(target, self.wallet, business)
        self.assertFalse((await target.call('getwalletinfo'))['withdrawals_held'])

    async def test_lost_ack_then_restored_retry_never_creates_second_payment(self):
        await self.backup()
        a = await self.wallet.call('getnewaddress', ['lost-ack-customer'])
        dep, _ = await self.deposit(a)
        real = self.wallet.node
        class LostAck:
            async def call(self, method, params):
                result = await real.call(method, params)
                if method == 'submitTransaction':
                    raise RuntimeError('synthetic lost response')
                return result
        self.wallet.node = LostAck()
        destination = StealthWallet.generate().address
        with self.assertRaisesRegex(WalletError, 'unknown'):
            await self.wallet.call('sendtoaddress', [destination,'0.004'], idempotency_key='lost')
        self.wallet.node = real
        row = dict(self.wallet.db.execute('SELECT * FROM withdrawals').fetchone())
        self.assertEqual(row['state'], 'unknown')
        envelope, anchor = await self.seal()
        target = self.restore(self.path.parent/'backups/old.db')
        await import_checkpoint(target, envelope, anchor)
        business = {'format':BUSINESS_FORMAT,'wallet_id':wallet_id(target),'checkpoint_sha256':anchor,
            'addresses':[{'idx':1,'address':a,'label':'lost-ack-customer','customer_ref':'account-123'}],
            'withdrawals':[{'request_id':'lost','txid':row['txid'],'destination':destination,
                            'amount_satk':400_000,'fee_satk':10_000,'comment':''}],
            'deposits':[{'txid':dep.txid,'vout':0,'address':a,'amount_satk':1_000_000}]}
        await self.mine()  # payment happened while the wallet response was lost
        self.assertEqual(await retry_signed(target,self.wallet,business,'lost'),row['txid'])
        self.assertEqual(len(self.node.mempool),0)
        await activate_local(target,self.wallet,business)
        self.assertEqual(target.db.execute('SELECT COUNT(*) FROM withdrawals').fetchone()[0],1)

    async def test_business_missing_extra_or_changed_records_never_activate(self):
        target, business, _, _, _ = await self.prepare()
        changes = []
        for table in ['addresses','withdrawals','deposits']:
            missing = copy.deepcopy(business); missing[table] = []; changes.append(missing)
            duplicate = copy.deepcopy(business); duplicate[table] += duplicate[table]; changes.append(duplicate)
        for table, field in [('addresses','label'),('withdrawals','txid'),('withdrawals','destination'),
                             ('withdrawals','request_id'),('deposits','txid')]:
            other=copy.deepcopy(business); other[table][0][field]='incorrect'; changes.append(other)
        for table, field in [('withdrawals','amount_satk'),('withdrawals','fee_satk'),('deposits','amount_satk')]:
            other=copy.deepcopy(business); other[table][0][field]+=1; changes.append(other)
        other=copy.deepcopy(business);other['deposits'][0]['amount_satk']=float(other['deposits'][0]['amount_satk']);changes.append(other)
        for changed in changes:
            with self.subTest(changed=changes.index(changed)):
                self.assertIn('external_business_ledger_mismatch',(await assess(target,changed))['blockers'])
                with self.assertRaises(WalletError):
                    await activate_local(target,self.wallet,changed)
                with self.assertRaises(WalletError):
                    await retry_signed(target,self.wallet,changed,'business-withdrawal')
        self.assertIsNone(self.wallet.store.meta('recovery_source')['consumed_by'])
        self.assertTrue(target.recovery_held())

    async def test_tampering_wrong_anchor_and_other_wallet_are_rejected_atomically(self):
        backup=await self.backup()
        await self.wallet.call('getnewaddress',['later'])
        envelope,anchor=await self.seal(); target=self.restore(backup)
        before=target.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0]
        changed=copy.deepcopy(envelope);changed['ciphertext']='00'+changed['ciphertext'][2:]
        for value,expected in [(envelope,'0'*64),(changed,digest(changed))]:
            with self.assertRaises((WalletError,ValueError)):
                await import_checkpoint(target,value,expected)
        foreign=ExchangeWallet(self.path.parent/'foreign.db',PASSWORD,self.rpc,network='simnet',min_confirmations=1,create=True)
        try:
            foreign.store.backup('foreign.db')
            foreign_backup=self.restore(foreign.store.path.parent/'backups/foreign.db')
            with self.assertRaisesRegex(WalletError,'another wallet'):
                await import_checkpoint(foreign_backup,envelope,anchor)
        finally:foreign.close()
        self.assertEqual(target.db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0],before)
        self.assertIsNone(target.store.meta('recovery_import'))

    async def test_export_write_failure_keeps_source_fenced_and_exact_retry(self):
        out=self.path.parent/'occupied';out.write_text('retain evidence');out.chmod(0o600)
        with self.assertRaises(FileExistsError):await seal_source(self.wallet,out)
        fence=copy.deepcopy(self.wallet.store.meta('recovery_source'))
        self.assertTrue(self.wallet.recovery_held())
        with self.assertRaises(WalletError):await self.wallet.call('getnewaddress')
        receipt=await seal_source(self.wallet,self.path.parent/'retry.json')
        self.assertEqual(receipt['checkpoint_sha256'],fence['digest'])
        self.assertEqual(out.read_text(),'retain evidence')

    async def test_only_one_target_can_consume_authoritative_source_fence(self):
        target,business,envelope,anchor,backup=await self.prepare()
        # backup() creates a closed consistent file; never copy a live WAL DB.
        # Retain the original stale backup by using its own consistent backup.
        target.store.backup('second-inactive.db')
        other=self.restore(target.store.path.parent/'backups/second-inactive.db')
        await import_checkpoint(other,envelope,anchor)
        await activate_local(target,self.wallet,business)
        with self.assertRaisesRegex(WalletError,'another recovery target'):
            await activate_local(other,self.wallet,business)
        with self.assertRaises(WalletError):
            await retry_signed(other,self.wallet,business,'business-withdrawal')
        self.assertTrue(other.recovery_held())

    async def test_restart_after_import_keeps_address_mapping_and_hold(self):
        target,business,envelope,anchor,backup=await self.prepare()
        old_events=target.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        target.close();self.restored.remove(target);target=self.restore(backup)
        result=await import_checkpoint(target,envelope,anchor)
        self.assertTrue(result['already_imported'])
        self.assertTrue((await assess(target,business))['ready_for_local_activation'])
        self.assertGreaterEqual(target.db.execute('SELECT COUNT(*) FROM events').fetchone()[0],old_events)
        self.assertTrue(target.recovery_held())

    async def test_backup_of_activated_wallet_requires_a_fresh_recovery(self):
        target,business,_,_,_=await self.prepare()
        await activate_local(target,self.wallet,business)
        await target.call('backupwallet',['new-generation.db'])
        fresh=self.restore(target.store.path.parent/'backups/new-generation.db')
        self.assertTrue(fresh.recovery_held())
        self.assertIsNone(fresh.store.meta('recovery_activation'))
        self.assertIsNone(fresh.store.meta('recovery_import'))
        self.assertIsNotNone(fresh.store.meta('backup_prior_recovery_activation'))
        with self.assertRaises(WalletError):await fresh.call('getnewaddress')
        with self.assertRaises(WalletError):await activate_local(fresh,self.wallet,business)

    async def test_untracked_external_spend_cannot_be_cleared_by_a_matching_business_file(self):
        backup=await self.backup(); a=await self.wallet.call('getnewaddress',['customer'])
        dep,_=await self.deposit(a);await self.wallet.synchronize()
        outside=StealthWallet(self.wallet.keys[1])
        outside.scan_chain_outputs((await self.rpc.call('getUTXOSet'))['outputs'])
        tx=outside.create_and_sign_transfer(StealthWallet.generate().address,400_000,10_000,
                                          current_height=len(self.node.dag.virtual_blue_order)-1)
        await self.rpc.call('submitTransaction',{'transaction':transaction_to_dict(tx)});await self.mine()
        envelope,anchor=await self.seal()  # exporter did not secretly resolve the unknown spend
        target=self.restore(backup);await import_checkpoint(target,envelope,anchor)
        business={'format':BUSINESS_FORMAT,'wallet_id':wallet_id(target),'checkpoint_sha256':anchor,
                  'addresses':[{'idx':1,'address':a,'label':'customer','customer_ref':'account-123'}],'withdrawals':[],
                  'deposits':[{'txid':dep.txid,'vout':0,'address':a,'amount_satk':1_000_000}]}
        self.assertIn('unexplained_or_conflicting_owned_spend',(await assess(target,business))['blockers'])
        with self.assertRaises(WalletError):await activate_local(target,self.wallet,business)
        self.assertIsNotNone(target.store.meta('spend_hold'))

    async def test_authenticated_but_semantically_invalid_checkpoint_cannot_mutate_backup(self):
        target,business,envelope,anchor,backup=await self.prepare()
        # Fresh inactive backup from the original backup generation.
        target.store.backup('validation.db'); fresh=self.restore(target.store.path.parent/'backups/validation.db')
        from privacy.wallet_crypto import aead_decrypt
        data=json.loads(aead_decrypt(_key(target),bytes.fromhex(envelope['nonce']),bytes.fromhex(envelope['ciphertext']),
                                    bytes.fromhex(envelope['tag']),canonical(envelope['public'])))
        mutations=[]
        wrong=copy.deepcopy(data);wrong['reservations']=[];mutations.append(wrong)
        wrong=copy.deepcopy(data);wrong['addresses'][1]['label']='different customer';mutations.append(wrong)
        wrong=copy.deepcopy(data);wrong['withdrawals'][0]['amount']+=1;mutations.append(wrong)
        wrong=copy.deepcopy(data);wrong['withdrawals'][0]['raw']=wrong['withdrawals'][0]['raw'].replace('signature_hex','wrong');mutations.append(wrong)
        for value in mutations:
            altered=copy.deepcopy(envelope);nonce=os.urandom(12)
            ciphertext,tag=aead_encrypt(_key(target),nonce,canonical(value),canonical(altered['public']))
            altered.update(nonce=nonce.hex(),ciphertext=ciphertext.hex(),tag=tag.hex())
            before=fresh.db.execute('SELECT COUNT(*) FROM audit').fetchone()[0]
            with self.assertRaises((WalletError,ValueError)):
                await import_checkpoint(fresh,altered,digest(altered))
            self.assertEqual(fresh.db.execute('SELECT COUNT(*) FROM audit').fetchone()[0],before)
            self.assertIsNone(fresh.store.meta('recovery_import'))

    async def test_reorg_invalidates_the_business_deposit_and_withdrawal_proofs(self):
        target,business,_,_,_=await self.prepare()
        self.assertTrue((await assess(target,business))['ready_for_local_activation'])
        self.rewind();await self.mine();await self.mine();await self.mine()
        report=await assess(target,business)
        self.assertFalse(report['ready_for_local_activation'])
        self.assertIn('external_business_ledger_mismatch',report['blockers'])
        with self.assertRaises(WalletError):await activate_local(target,self.wallet,business)

    async def test_actual_process_death_after_source_commit_can_resume_same_target(self):
        target,business,_,_,backup=await self.prepare()
        business_path=self.path.parent/'business.json';write_private_json(business_path,business)
        server=await asyncio.start_server(self.node.handle_http_request,'127.0.0.1',0)
        port=server.sockets[0].getsockname()[1]
        target.close();self.restored.remove(target);self.wallet.close();self.wallet=None
        code='''import asyncio,os,sys
from contextlib import contextmanager
from exchange_wallet.wallet import ExchangeWallet
from exchange_wallet.recovery import activate_local,read_private_json
from node.rpc_client import HTTPNodeRPCClient
async def run():
 node=HTTPNodeRPCClient(sys.argv[4])
 opts=dict(network='simnet',min_confirmations=1)
 source=ExchangeWallet(sys.argv[1],sys.argv[3],node,**opts)
 target=ExchangeWallet(sys.argv[2],sys.argv[3],node,**opts)
 original=target.store.transaction
 @contextmanager
 def crash():
  if source.store.meta('recovery_source')['consumed_by'] is not None:os._exit(19)
  with original():yield
 target.store.transaction=crash
 await activate_local(target,source,read_private_json(sys.argv[5]))
asyncio.run(run())
'''
        try:
            process=await asyncio.create_subprocess_exec(sys.executable,'-c',code,str(self.path),str(backup),PASSWORD,
                f'http://127.0.0.1:{port}/rpc',str(business_path),
                env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')},
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
            _,err=await asyncio.wait_for(process.communicate(),20)
            self.assertEqual(process.returncode,19,err.decode())
            self.wallet=ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=1)
            target=self.restore(backup)
            self.assertIsNotNone(self.wallet.store.meta('recovery_source')['consumed_by'])
            self.assertIsNone(target.store.meta('recovery_activation'))
            self.assertTrue(target.recovery_held())
            await activate_local(target,self.wallet,business)
            self.assertFalse(target.recovery_held())
            self.assertTrue(self.wallet.recovery_held())
        finally:
            server.close();await server.wait_closed()

    async def test_private_files_refuse_duplicates_symlinks_permissions_and_overwrite(self):
        p=self.path.parent/'private.json';write_private_json(p,{'valid':True})
        self.assertEqual(p.stat().st_mode&0o777,0o600)
        with self.assertRaises(FileExistsError):write_private_json(p,{'overwrite':True})
        q=self.path.parent/'link.json';q.symlink_to(p)
        with self.assertRaises(ValueError):read_private_json(q)
        p.chmod(0o644)
        with self.assertRaises(ValueError):read_private_json(p)
        p.chmod(0o600);p.write_text('{"x":1,"x":2}')
        with self.assertRaises(ValueError):read_private_json(p)

    async def test_mainnet_activation_and_retry_are_explicitly_rejected(self):
        target,business,_,_,_=await self.prepare()
        from types import SimpleNamespace
        from unittest.mock import patch
        with patch.object(target,'network',SimpleNamespace(is_mainnet=True)):
            with self.assertRaisesRegex(WalletError,'Mainnet recovery activation'):
                await activate_local(target,self.wallet,business)
            with self.assertRaisesRegex(WalletError,'Mainnet recovery retry'):
                await retry_signed(target,self.wallet,business,'business-withdrawal')
        self.assertTrue(target.recovery_held())
        self.assertIsNone(self.wallet.store.meta('recovery_source')['consumed_by'])

    async def test_source_backup_cannot_impersonate_authoritative_source(self):
        target,business,_,_,_=await self.prepare()
        self.wallet.store.backup('source-copy.db')
        source_copy=self.restore(self.wallet.store.path.parent/'backups/source-copy.db')
        with self.assertRaisesRegex(WalletError,'Authoritative source'):
            await activate_local(target,source_copy,business)
        self.assertTrue(target.recovery_held())
        self.assertIsNone(self.wallet.store.meta('recovery_source')['consumed_by'])

    async def test_checkpoint_chain_prefix_cannot_be_replaced_by_a_shorter_node(self):
        target,business,_,_,_=await self.prepare()
        # Remove the withdrawal block but keep its deposit on a shorter chain.
        history=[copy.deepcopy(self.node.dag.blocks[h])for h in self.node.dag.virtual_blue_order
                 if h!=self.node.dag.genesis_hash]
        self.rewind(history[:-1])
        report=await assess(target,business)
        self.assertIn('checkpoint_chain_prefix_mismatch',report['blockers'])
        self.assertTrue(target.recovery_held())

    async def test_actual_cli_checks_business_anchor_and_activates_only_local_target(self):
        target,business,_,_,backup=await self.prepare()
        password_file=self.path.parent/'password';password_file.write_text(PASSWORD);password_file.chmod(0o600)
        business_file=self.path.parent/'external.json';write_private_json(business_file,business)
        target.close();self.restored.remove(target);self.wallet.close();self.wallet=None
        server=await asyncio.start_server(self.node.handle_http_request,'127.0.0.1',0)
        port=server.sockets[0].getsockname()[1]
        async def command(action,output,anchor):
            process=await asyncio.create_subprocess_exec(sys.executable,'-m','exchange_wallet.recovery',action,
                '--wallet',str(backup),'--source-wallet',str(self.path),'--password-file',str(password_file),
                '--network','simnet','--min-confirmations','1','--node-url',f'http://127.0.0.1:{port}/rpc',
                '--business-ledger',str(business_file),'--business-sha256',anchor,'--output',str(output),
                env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')},
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
            stdout,stderr=await asyncio.wait_for(process.communicate(),20)
            return process.returncode,stdout,stderr
        try:
            bad=self.path.parent/'bad-report.json'
            code,_,stderr=await command('activate-local',bad,'0'*64)
            self.assertEqual(code,2,stderr.decode());self.assertFalse(bad.exists())
            checked=self.path.parent/'check.json'
            code,_,stderr=await command('assess',checked,digest(business))
            self.assertEqual(code,0,stderr.decode())
            report=read_private_json(checked);self.assertTrue(report['ready_for_local_activation'])
            self.assertEqual(report['amounts_satk']['spendable_unreserved'],590_000)
            activated=self.path.parent/'activated.json'
            code,_,stderr=await command('activate-local',activated,digest(business))
            self.assertEqual(code,0,stderr.decode())
            self.assertTrue(read_private_json(activated)['activated_locally'])
            self.wallet=ExchangeWallet(self.path,PASSWORD,self.rpc,network='simnet',min_confirmations=1)
            target=self.restore(backup)
            self.assertTrue(self.wallet.recovery_held());self.assertFalse(target.recovery_held())
        finally:
            server.close();await server.wait_closed()

    async def test_partial_scans_and_node_safe_mode_cannot_activate(self):
        target,business,_,_,_=await self.prepare()
        for _ in range(8):await self.mine()
        fetch=target._fetch
        async def one_block(height,anchor,limit=250):
            return await fetch(height,anchor,limit=1)
        target._fetch=one_block
        report=await assess(target,business)
        self.assertIn('scan_not_caught_up',report['blockers'])
        with self.assertRaises(WalletError):await activate_local(target,self.wallet,business)
        self.assertTrue(target.recovery_held())
        target._fetch=fetch
        real=target.node
        class UnsafeNode:
            async def call(self,method,params):
                result=await real.call(method,params)
                if method=='getInfo':result['safeguards']['safe_mode']=True
                return result
        target.node=UnsafeNode()
        with self.assertRaises(WalletError):await activate_local(target,self.wallet,business)
        target.node=real
        await activate_local(target,self.wallet,business)
        self.assertFalse(target.recovery_held())

    async def test_unassigned_internal_funding_is_reported_instead_of_silently_accepted(self):
        backup=await self.backup()
        internal=self.wallet.keys[0].get_public_stealth_address()
        await self.deposit(internal)
        envelope,anchor=await self.seal()
        target=self.restore(backup);await import_checkpoint(target,envelope,anchor)
        business={'format':BUSINESS_FORMAT,'wallet_id':wallet_id(target),'checkpoint_sha256':anchor,
                  'addresses':[],'withdrawals':[],'deposits':[]}
        report=await assess(target,business)
        self.assertIn('custody_flow_mismatch_or_unassigned_internal_funding',report['blockers'])
        with self.assertRaises(WalletError):await activate_local(target,self.wallet,business)

    async def test_mid_import_database_failure_rolls_back_allocations_and_cursor(self):
        import sqlite3
        backup=await self.backup()
        a=await self.wallet.call('getnewaddress',['later-customer'])
        await self.deposit(a)
        await self.wallet.call('sendtoaddress',[StealthWallet.generate().address,'0.004'],idempotency_key='later-payment')
        envelope,anchor=await self.seal();target=self.restore(backup)
        before_addresses=[tuple(r)for r in target.db.execute('SELECT * FROM addresses')]
        before_cursor=target._cursor()
        before_audit=target.db.execute('SELECT COUNT(*) FROM audit').fetchone()[0]
        target.db.execute("""CREATE TRIGGER inject_failure BEFORE INSERT ON withdrawals
                            BEGIN SELECT RAISE(ABORT,'synthetic recovery write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):await import_checkpoint(target,envelope,anchor)
        self.assertEqual([tuple(r)for r in target.db.execute('SELECT * FROM addresses')],before_addresses)
        self.assertEqual(target._cursor(),before_cursor)
        self.assertEqual(target.db.execute('SELECT COUNT(*) FROM audit').fetchone()[0],before_audit)
        self.assertIsNone(target.store.meta('recovery_import'))
        self.assertEqual(set(target.keys),{0})
        self.assertTrue(target.recovery_held())


if __name__ == '__main__':
    unittest.main()
