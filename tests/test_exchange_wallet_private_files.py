import os
from pathlib import Path
import tempfile
import unittest

from exchange_wallet.private_files import private_lock
from exchange_wallet.server import read_secret
from exchange_wallet.store import WalletStore


class PrivateFileTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.victim=self.root/'original.txt';self.victim.write_text('preserve-me')
        self.victim.chmod(0o600)

    def tearDown(self):self.temp.cleanup()

    def test_wallet_lock_symlink_never_modifies_target_or_creates_wallet(self):
        lock=self.root/'wallet.db.lock';lock.symlink_to(self.victim)
        with self.assertRaises((OSError,ValueError)):
            WalletStore(self.root/'wallet.db','unused',{}, {},create=True)
        self.assertEqual(self.victim.read_text(),'preserve-me')
        self.assertEqual(self.victim.stat().st_mode&0o777,0o600)
        self.assertFalse((self.root/'wallet.db').exists())

    def test_hardlinked_lock_is_rejected(self):
        lock=self.root/'lock';os.link(self.victim,lock)
        with self.assertRaises(ValueError):private_lock(lock)
        self.assertEqual(self.victim.read_text(),'preserve-me')

    def test_insecure_existing_lock_is_not_chmodded(self):
        lock=self.root/'lock';lock.write_text('old');lock.chmod(0o644)
        with self.assertRaises(ValueError):private_lock(lock)
        self.assertEqual(lock.stat().st_mode&0o777,0o644)

    def test_fifo_is_rejected_without_blocking(self):
        fifo=self.root/'fifo';os.mkfifo(fifo,0o600)
        with self.assertRaises(ValueError):read_secret(fifo)

    def test_secret_symlink_hardlink_and_large_file_are_rejected(self):
        link=self.root/'symlink';link.symlink_to(self.victim)
        with self.assertRaises((OSError,ValueError)):read_secret(link)
        hard=self.root/'hard';os.link(self.victim,hard)
        with self.assertRaises(ValueError):read_secret(hard)
        large=self.root/'large';large.write_text('x'*65537);large.chmod(0o600)
        with self.assertRaises(ValueError):read_secret(large)

    def test_normal_secret_and_new_lock(self):
        self.assertEqual(read_secret(self.victim),'preserve-me')
        lock=self.root/'normal.lock'
        with private_lock(lock):self.assertEqual(lock.stat().st_mode&0o777,0o600)
