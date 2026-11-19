"""Operator-trusted activation on non-value fixtures, not mainnet acceptance."""
import copy
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_exchange_wallet_recovery as fixtures
from exchange_wallet.recovery import (activate_software,activate_local,digest,location_id,wallet_id,
    SOFTWARE_APPROVAL_FORMAT,SOFTWARE_TRUST,retry_software_signed)
from exchange_wallet.wallet import WalletError


class SoftwareRecoveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.fixtures.ExchangeWalletTests.asyncSetUp
    asyncTearDown = fixtures.RecoveryTests.asyncTearDown
    mine = fixtures.RecoveryTests.mine
    deposit = fixtures.RecoveryTests.deposit
    backup = fixtures.RecoveryTests.backup
    restore = fixtures.RecoveryTests.restore
    seal = fixtures.RecoveryTests.seal
    prepare = fixtures.RecoveryTests.prepare

    def approval(self,target,business):
        return {'format':SOFTWARE_APPROVAL_FORMAT,'identity':target.identity,
            'wallet_id':wallet_id(target),'checkpoint_sha256':target.store.meta('recovery_import')['digest'],
            'business_sha256':digest(business),'source_location':location_id(self.wallet),
            'target_location':location_id(target),'trust_acknowledgement':SOFTWARE_TRUST,
            'controls':{'review_reference':'nonvalue-test-review','operator':'fixture-operator',
                'old_service_stopped_evidence_sha256':hashlib.sha256(b'fixture-stopped').hexdigest(),
                'restore_jobs_disabled_evidence_sha256':hashlib.sha256(b'fixture-no-scheduled-restore').hexdigest(),
                'backup_custodian':'fixture-custodian'}}

    async def test_activation_binds_approval_and_keeps_source_fenced(self):
        target,business,*_ = await self.prepare()
        approval=self.approval(target,business)
        receipt=await activate_software(target,self.wallet,business,approval,digest(approval))
        self.assertTrue(receipt['activated'])
        self.assertFalse(receipt['activated_locally'])
        self.assertEqual(receipt['scope'],'operator-trusted-software')
        self.assertEqual(target.store.meta('recovery_activation')['operator_approval_sha256'],digest(approval))
        self.assertTrue(self.wallet.recovery_held())
        self.assertFalse(target.recovery_held())
        again=await activate_software(target,self.wallet,business,approval,digest(approval))
        self.assertTrue(again['already_activated'])
        changed=copy.deepcopy(approval);changed['controls']['review_reference']='different-review'
        with self.assertRaises(WalletError):
            await activate_software(target,self.wallet,business,changed,digest(changed))
        with self.assertRaises(WalletError):
            await activate_local(target,self.wallet,business)

    async def test_tampered_wrong_wallet_wrong_location_and_missing_controls_hold(self):
        target,business,*_=await self.prepare()
        good=self.approval(target,business)
        cases=[]
        for field in ('wallet_id','source_location','target_location','business_sha256','trust_acknowledgement'):
            value=copy.deepcopy(good);value[field]='wrong';cases.append(value)
        value=copy.deepcopy(good);del value['controls']['operator'];cases.append(value)
        for value in cases:
            with self.assertRaises(WalletError):
                await activate_software(target,self.wallet,business,value,digest(value))
            self.assertTrue(target.recovery_held())
        with self.assertRaises(WalletError):
            await activate_software(target,self.wallet,business,good,'0'*64)
        self.assertIsNone(self.wallet.store.meta('recovery_source')['consumed_by'])

    async def test_unknown_payment_and_ledger_conflict_cannot_be_approved_away(self):
        target,business,*_=await self.prepare(pending=True)
        approval=self.approval(target,business)
        with self.assertRaises(WalletError):
            await activate_software(target,self.wallet,business,approval,digest(approval))
        self.assertTrue(target.recovery_held())
        await self.mine()
        changed=copy.deepcopy(business);changed['withdrawals'][0]['amount_satk']+=1
        approval=self.approval(target,changed)
        with self.assertRaises(WalletError):
            await activate_software(target,self.wallet,changed,approval,digest(approval))
        self.assertTrue(target.recovery_held())

    async def test_mainnet_control_branch_requires_software_approval_and_keeps_legacy_denial(self):
        target,business,*_=await self.prepare()
        # Simnet values and keys only; this tests dispatch, not real mainnet.
        target.network=self.wallet.network=SimpleNamespace(is_mainnet=True)
        with self.assertRaises(WalletError):
            await activate_local(target,self.wallet,business)
        with self.assertRaises(WalletError):
            await activate_software(target,self.wallet,business,{},'0'*64)
        approval=self.approval(target,business)
        call=target.node.call
        async def available_relay(method,params):
            result=await call(method,params)
            if method=='getInfo':
                result['transaction_relay']['capable_peers']=1
            return result
        with patch.object(target.node,'call',side_effect=available_relay):
            receipt=await activate_software(target,self.wallet,business,approval,digest(approval))
        self.assertEqual(receipt['scope'],'operator-trusted-software')

    async def test_crash_after_source_commit_resumes_only_same_approval(self):
        target,business,*_=await self.prepare()
        approval=self.approval(target,business)
        original=target.store.set_meta
        def crash(key,value):
            if key=='recovery_activation':
                raise RuntimeError('isolated commit failure')
            return original(key,value)
        with patch.object(target.store,'set_meta',side_effect=crash):
            with self.assertRaises(RuntimeError):
                await activate_software(target,self.wallet,business,approval,digest(approval))
        self.assertTrue(target.recovery_held())
        self.assertIsNotNone(self.wallet.store.meta('recovery_source')['consumed_by'])
        changed=copy.deepcopy(approval);changed['controls']['operator']='changed-operator'
        with self.assertRaises(WalletError):
            await activate_software(target,self.wallet,business,changed,digest(changed))
        self.assertTrue(target.recovery_held())
        self.assertTrue((await activate_software(target,self.wallet,business,approval,digest(approval)))['activated'])

    async def test_pending_software_retry_uses_exact_signed_bytes_and_keeps_target_held(self):
        from privacy.wallet_engine import StealthWallet
        target,business,*_=await self.prepare(pending=True)
        approval=self.approval(target,business)
        raw=target.db.execute('SELECT raw FROM withdrawals').fetchone()[0]
        with patch.object(StealthWallet,'create_and_sign_transfer',side_effect=AssertionError('must not sign')):
            txid=await retry_software_signed(target,self.wallet,business,'business-withdrawal',approval,digest(approval))
        self.assertEqual(txid,business['withdrawals'][0]['txid'])
        self.assertEqual(raw,target.db.execute('SELECT raw FROM withdrawals').fetchone()[0])
        self.assertTrue(target.recovery_held())
        await self.mine()
        self.assertTrue((await activate_software(target,self.wallet,business,approval,digest(approval)))['activated'])

    async def test_retry_rejects_reorganized_checkpoint_prefix_before_source_binding(self):
        from tests.test_exchange_wallet_rpc import ExchangeWalletTests
        from exchange_wallet.recovery import assess
        deposit=self.deposit;blocks=[]
        async def with_gap(*args,**kwargs):
            tx,block=await deposit(*args,**kwargs);blocks.append(block)
            await self.mine()
            return tx,block
        self.deposit=with_gap
        target,business,*_=await self.prepare(pending=True)
        ExchangeWalletTests.rewind(self,blocks)
        import time
        with patch('node.daemon.time.time',return_value=time.time()+20):await self.mine()
        self.assertIn('checkpoint_chain_prefix_mismatch',(await assess(target,business))['blockers'])
        approval=self.approval(target,business)
        with self.assertRaisesRegex(WalletError,'prefix mismatch'):
            await retry_software_signed(target,self.wallet,business,'business-withdrawal',approval,digest(approval))
        self.assertEqual(len(self.node.mempool),0)
        self.assertIsNone(self.wallet.store.meta('recovery_source')['consumed_by'])

    async def test_retry_revalidates_current_reservation_mapping_before_broadcast(self):
        target,business,*_=await self.prepare(pending=True)
        target.db.execute("UPDATE reservations SET request_id='invalid-business'")
        approval=self.approval(target,business)
        before=dict(self.node.mempool)
        with self.assertRaisesRegex(WalletError,'validation'):
            await retry_software_signed(target,self.wallet,business,'business-withdrawal',approval,digest(approval))
        self.assertEqual(dict(self.node.mempool),before)
        self.assertIsNone(self.wallet.store.meta('recovery_source')['consumed_by'])
