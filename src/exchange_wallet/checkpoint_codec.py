"""Bounded binary block deltas for authenticated SQLite checkpoint payloads.

Encryption and complete journal ordering remain in journal.py. This codec never
mutates a source database and validates both base and resulting image hashes.
"""
import hashlib
import struct

BLOCK = 4096
MAX_IMAGE = 256 * 1024 * 1024
MAGIC = b'BTCK-DIFF-1\x00'
HEADER = struct.Struct('>12s32s32sQI')
ENTRY = struct.Struct('>II')


def encode_delta(base, target):
    if not base or not target or max(len(base), len(target)) > MAX_IMAGE:
        raise ValueError('Checkpoint image outside permitted size')
    parts=[]
    for offset in range(0,len(target),BLOCK):
        block=target[offset:offset+BLOCK]
        if block!=base[offset:offset+BLOCK]:
            parts.append(ENTRY.pack(offset,len(block))+block)
    return HEADER.pack(MAGIC,hashlib.sha256(base).digest(),hashlib.sha256(target).digest(),len(target),len(parts))+b''.join(parts)


def apply_delta(base, patch):
    if not base or len(base)>MAX_IMAGE or len(patch)<HEADER.size or len(patch)>MAX_IMAGE+MAX_IMAGE//BLOCK*ENTRY.size+HEADER.size:
        raise ValueError('Invalid checkpoint delta size')
    magic,base_hash,target_hash,length,count=HEADER.unpack_from(patch)
    if (magic!=MAGIC or hashlib.sha256(base).digest()!=base_hash or not 0<length<=MAX_IMAGE
            or count>(length+BLOCK-1)//BLOCK):
        raise ValueError('Invalid checkpoint delta header or base')
    result=bytearray(base[:length])
    if len(result)<length:result.extend(b'\x00'*(length-len(result)))
    cursor=HEADER.size;previous=-BLOCK
    for _ in range(count):
        if cursor+ENTRY.size>len(patch):raise ValueError('Truncated checkpoint delta')
        offset,size=ENTRY.unpack_from(patch,cursor);cursor+=ENTRY.size
        if (offset%BLOCK or offset<=previous or offset>=length or size!=min(BLOCK,length-offset)
                or cursor+size>len(patch)):
            raise ValueError('Invalid checkpoint block order, position or length')
        result[offset:offset+size]=patch[cursor:cursor+size]
        cursor+=size;previous=offset
    if cursor!=len(patch) or hashlib.sha256(result).digest()!=target_hash:
        raise ValueError('Checkpoint delta trailing data or result digest mismatch')
    return bytes(result)
