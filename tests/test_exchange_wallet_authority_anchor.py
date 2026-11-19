"""Trusted-anchor fault cases on isolated private temporary SQLite files."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from exchange_wallet.journal import JournalAuthority
from exchange_wallet.wallet import WalletError

OWNER='anchor-test-owner-credential-32-characters'
AUDIT='anchor-test-auditor-credential-32-characters'
NEXT='anchor-test-next-owner-credential-32-characters'


class AuthorityAnchorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        root=Path(self.temp.name)
        for d in ('witness','trusted','copies'):(root/d).mkdir(mode=0o700)
        self.path=root/'witness/authority.db';self.anchor=root/'trusted/anchor.db'
        self.authority=JournalAuthority(self.path,wallet='isolated-wallet',owner_secret=OWNER,
                                        audit_secret=AUDIT,create=True,anchor_path=self.anchor)
        self.auth={'wallet_id':'isolated-wallet','owner_secret':OWNER,'epoch':1,'session':'1'*64}

    def tearDown(self):
        self.authority.close()
        self.temp.cleanup()

    def reopen(self):
        self.authority.close()
        self.authority=JournalAuthority(self.path,anchor_path=self.anchor)

    def backup(self, db, name):
        output=Path(self.temp.name)/'copies'/name
        target=sqlite3.connect(output)
        try:db.backup(target)
        finally:target.close()
        os.chmod(output,0o600)
        return output

    async def test_guard_persists_and_reopen_requires_anchor(self):
        await self.authority.call('head',self.auth)
        self.authority.close()
        with self.assertRaises(WalletError):JournalAuthority(self.path)
        self.reopen()
        self.assertEqual(await self.authority.call('head',self.auth),{'seq':0,'hash':'0'*64})

    async def test_old_authority_copy_cannot_reuse_current_anchor(self):
        old=self.backup(self.authority.db,'old-authority.db')
        self.authority.rotate_offline(NEXT)
        self.authority.close()
        with self.assertRaisesRegex(ValueError,'rollback or loss'):
            JournalAuthority(old,anchor_path=self.anchor)
        self.reopen()
        with self.assertRaises(WalletError):await self.authority.call('head',self.auth)

    async def test_competing_copy_cannot_lock_same_anchor(self):
        clone=self.backup(self.authority.db,'clone.db')
        with self.assertRaises(BlockingIOError):JournalAuthority(clone,anchor_path=self.anchor)
        await self.authority.call('head',self.auth)

    async def test_prepare_durable_then_authority_rollback_reopens_safely(self):
        original=self.authority.anchor.prepare
        def fail_after_prepare(state):
            original(state)
            raise OSError('synthetic crash before authority commit')
        self.authority.anchor.prepare=fail_after_prepare
        with self.assertRaises(OSError):await self.authority.call('head',self.auth)
        self.assertIsNone(self.authority.db.execute('SELECT session FROM control').fetchone()[0])
        self.reopen()
        await self.authority.call('head',self.auth)
        self.assertIsNone(self.authority.anchor.db.execute('SELECT pending FROM anchor').fetchone()[0])

    async def test_authority_commit_before_anchor_finish_recovers_pending(self):
        def fail_finish(state):raise OSError('synthetic crash after authority commit')
        self.authority.anchor.finish=fail_finish
        with self.assertRaises(OSError):await self.authority.call('head',self.auth)
        self.assertEqual(self.authority.db.execute('SELECT session FROM control').fetchone()[0],'1'*64)
        self.reopen()
        await self.authority.call('head',self.auth)
        self.assertIsNone(self.authority.anchor.db.execute('SELECT pending FROM anchor').fetchone()[0])

    async def test_missing_anchor_is_not_reinitialized(self):
        self.authority.close()
        self.anchor.rename(self.anchor.with_suffix('.preserved'))
        with self.assertRaisesRegex(ValueError,'Existing private anchor'):
            JournalAuthority(self.path,anchor_path=self.anchor)
        self.assertFalse(self.anchor.exists())

    async def test_rolled_back_anchor_rejects_newer_authority(self):
        old_anchor=self.backup(self.authority.anchor.db,'old-anchor.db')
        await self.authority.call('head',self.auth)
        self.authority.close()
        with self.assertRaisesRegex(ValueError,'rollback or loss'):
            JournalAuthority(self.path,anchor_path=old_anchor)
        self.reopen()

    async def add_record(self):
        await self.authority.call('begin',{**self.auth,'head':self.authority.head(),'operation':'record-check','fingerprint':'original'})
        await self.authority.call('append',{**self.auth,'head':self.authority.head(),'operation':'record-check','event':'e'*64,
            'payload':{'public':{'wallet_id':'isolated-wallet','owner_epoch':1,'identity':{'name':'simnet'},'phase':'completed'},'test':'original'}})

    async def test_external_record_change_with_unchanged_head_is_rejected_live(self):
        await self.add_record()
        other=sqlite3.connect(self.path)
        try:
            other.execute("UPDATE records SET payload=replace(payload,'original','changed')");other.commit()
        finally:other.close()
        with self.assertRaises(WalletError):await self.authority.call('head',self.auth)

    async def test_record_change_with_unchanged_head_is_rejected_on_reopen(self):
        await self.add_record();self.authority.close()
        other=sqlite3.connect(self.path)
        try:
            other.execute("UPDATE records SET payload=replace(payload,'original','changed')");other.commit()
        finally:other.close()
        with self.assertRaises(WalletError):JournalAuthority(self.path,anchor_path=self.anchor)

    async def test_legacy_full_digest_anchor_reopens_without_migration(self):
        from exchange_wallet.authority_anchor import AuthorityAnchor
        directory=Path(self.temp.name)/'legacy';directory.mkdir(mode=0o700)
        trusted=Path(self.temp.name)/'legacy-anchor';trusted.mkdir(mode=0o700)
        path=directory/'journal.db';anchor=trusted/'state.db'
        legacy=JournalAuthority(path,wallet='isolated-wallet',owner_secret=OWNER,audit_secret=AUDIT,create=True)
        try:
            legacy.db.execute('CREATE TABLE authority_guard(id INTEGER PRIMARY KEY CHECK(id=1), authority_id TEXT NOT NULL)')
            legacy.db.execute('INSERT INTO authority_guard VALUES(1,?)',('a'*64,))
            legacy.anchor=AuthorityAnchor(anchor,'a'*64,legacy.state_digest(),create=True)
        finally:legacy.close()
        reopened=JournalAuthority(path,anchor_path=anchor)
        try:
            self.assertEqual(reopened._digest_scheme,1)
            self.assertEqual(reopened.rotate_offline(NEXT),2)
        finally:reopened.close()

    async def test_actual_process_exit_at_both_commit_boundaries(self):
        script = """
import os,sys
from exchange_wallet.journal import JournalAuthority
from tests.test_exchange_wallet_authority_anchor import NEXT
a=JournalAuthority(sys.argv[1],anchor_path=sys.argv[2])
if sys.argv[3]=='prepare':
 original=a.anchor.prepare
 def stop(state):
  original(state)
  os._exit(73)
 a.anchor.prepare=stop
else:
 a.anchor.finish=lambda state:os._exit(74)
a.rotate_offline(NEXT)
"""
        for phase, code, expected_epoch in [('prepare',73,1),('finish',74,2)]:
            self.authority.close()
            result=subprocess.run([sys.executable,'-c',script,str(self.path),str(self.anchor),phase],
                                  stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=15)
            self.assertEqual(result.returncode,code)
            self.reopen()
            self.assertEqual(self.authority.db.execute('SELECT epoch FROM control').fetchone()[0],expected_epoch)
            self.assertIsNone(self.authority.anchor.db.execute('SELECT pending FROM anchor').fetchone()[0])

    async def test_open_operation_remains_blocked_for_rotation(self):
        await self.authority.call('begin',{**self.auth,'head':self.authority.head(),
                                          'operation':'unknown-payment','fingerprint':'bound-intent'})
        with self.assertRaises(WalletError):self.authority.rotate_offline(NEXT)
        self.reopen()
        self.assertEqual(self.authority.db.execute('SELECT active_key FROM control').fetchone()[0],'unknown-payment')
