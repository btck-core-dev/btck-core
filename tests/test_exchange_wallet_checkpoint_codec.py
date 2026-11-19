import os
import struct
import unittest
from exchange_wallet.checkpoint_codec import encode_delta, apply_delta, HEADER, ENTRY, BLOCK


class CheckpointCodecTests(unittest.TestCase):
    def test_changed_blocks_growth_shrink_and_identical(self):
        base=os.urandom(3*BLOCK+17)
        for target in (base,base[:BLOCK+9],base+os.urandom(BLOCK+1),base[:BLOCK]+b'x'+base[BLOCK+1:]):
            self.assertEqual(apply_delta(base,encode_delta(base,target)),target)

    def test_sparse_change_transfers_only_changed_block(self):
        base=os.urandom(1024*1024)
        target=base[:10000]+b'X'+base[10001:]
        delta=encode_delta(base,target)
        self.assertLess(len(delta),5000)
        self.assertEqual(apply_delta(base,delta),target)

    def test_wrong_base_target_corruption_truncation_and_trailing_bytes(self):
        base=os.urandom(2*BLOCK);target=b'x'*BLOCK+base[BLOCK:]
        delta=encode_delta(base,target)
        for payload in (delta[:-1],delta+b'x',delta[:-1]+bytes([delta[-1]^1])):
            with self.assertRaises(ValueError):apply_delta(base,payload)
        with self.assertRaises(ValueError):apply_delta(b'y'*len(base),delta)

    def test_duplicate_reordered_and_out_of_range_blocks(self):
        base=b'a'*(3*BLOCK);target=b'b'*(3*BLOCK)
        delta=encode_delta(base,target)
        for offset in (0,1,len(base)+BLOCK):
            changed=bytearray(delta)
            struct.pack_into('>I',changed,HEADER.size+ENTRY.size+BLOCK,offset)
            with self.assertRaises(ValueError):apply_delta(base,changed)

    def test_oversized_header_is_refused_before_allocation(self):
        delta=bytearray(encode_delta(b'a',b'b'))
        struct.pack_into('>Q',delta,12+32+32,2**63)
        with self.assertRaises(ValueError):apply_delta(b'a',delta)
