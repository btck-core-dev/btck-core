"""Offline, single-host recovery tooling. No RPC exposes a hold-clear operation.

The authoritative original database must survive and remain locked/fenced. This
is NOT a disaster-recovery quorum, distributed signer fence, or a mainnet switch.
"""
import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import sys
import time

from privacy.wallet_crypto import aead_encrypt, aead_decrypt
from privacy.wallet_engine import StealthWallet, transaction_from_dict
from node.rpc_client import HTTPNodeRPCClient
from .wallet import ExchangeWallet, WalletError

FORMAT = 'btck-exchange-recovery-v1'
BUSINESS_FORMAT = 'btck-exchange-business-ledger-v1'
MAX_BYTES = 32 * 1024 * 1024
TABLES = ('addresses', 'withdrawals', 'reservations')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def wallet_id(wallet):
    return hmac.digest(wallet.store.seed, b'BTCK/recovery-wallet-id/v1', 'sha256').hex()


def location_id(wallet):
    return hashlib.sha256(str(wallet.store.path.resolve()).encode()).hexdigest()


def _key(wallet):
    return hmac.digest(wallet.store.seed, b'BTCK/recovery-envelope/v1', 'sha256')


def _fail(message):
    raise WalletError(-4, message)


def read_private_json(path):
    from .private_files import private_fd
    try:
        fd = private_fd(path,os.O_RDONLY)
    except OSError:
        raise ValueError('Recovery input must be a private regular file') from None
    with os.fdopen(fd,'rb') as stream:
        raw = stream.read(MAX_BYTES+1)
    if len(raw) > MAX_BYTES:
        raise ValueError('Recovery input exceeds the size limit')
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError('Duplicate recovery JSON key')
            result[k] = v
        return result
    return json.loads(raw, object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))


def write_private_json(path, value):
    """Exclusive creation; fsync file and directory, retain partial evidence."""
    p = Path(path)
    if p.parent.is_symlink() or p.parent.stat().st_mode & 0o077:
        raise ValueError('Recovery output directory must be private')
    raw = canonical(value)
    if len(raw) > MAX_BYTES:
        raise ValueError('Recovery output exceeds size limit')
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    fd = os.open(p.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _rows(wallet, table):
    return [dict(r) for r in wallet.db.execute('SELECT * FROM '+table+' ORDER BY rowid')]


async def seal_source(wallet, output):
    """Freeze issuance/signing BEFORE exporting; retry exports identical bytes."""
    async with wallet.lock:
        saved = wallet.store.meta('recovery_export')
        if saved is None:
            if wallet.recovery_held() or wallet.store.meta('spend_hold'):
                _fail('Source is already held; unresolved or restored state cannot certify a new checkpoint')
            public = {'format': FORMAT, 'wallet_id': wallet_id(wallet), 'identity': wallet.identity,
                      'source_location': location_id(wallet),
                      'policy': wallet.store.meta('seed')['public']['policy'], 'fence_id': secrets.token_hex(32)}
            payload = {table: _rows(wallet, table) for table in TABLES}
            payload['cursor'] = wallet._cursor()
            nonce = secrets.token_bytes(12)
            ciphertext, tag = aead_encrypt(_key(wallet), nonce, canonical(payload), canonical(public))
            saved = {'public': public, 'nonce': nonce.hex(), 'ciphertext': ciphertext.hex(), 'tag': tag.hex()}
            if len(canonical(saved)) > MAX_BYTES:
                _fail('Checkpoint exceeds supported size; source has not been fenced')
            with wallet.store.transaction():
                wallet.store.set_meta('recovery_source', {'digest': digest(saved),
                    'fence_id': public['fence_id'], 'consumed_by': None})
                # Preserve the previous candidate's existing hold contract too:
                # rolling the service code back must not unfreeze this source.
                wallet.store.set_meta('spend_hold', {'reason': 'recovery_source_fenced',
                    'digest': digest(saved), 'fence_id': public['fence_id']})
                wallet.store.set_meta('recovery_export', saved)
                wallet.store.audit('recovery_source_fenced', {'digest': digest(saved), 'fence_id': public['fence_id']})
        write_private_json(output, saved)
        return {'checkpoint_sha256': digest(saved), 'fence_id': saved['public']['fence_id'],
                'source_permanently_fenced': True}


def _decode(wallet, envelope, expected_digest):
    if not isinstance(expected_digest, str) or not hmac.compare_digest(digest(envelope), expected_digest):
        _fail('Recovery checkpoint digest differs from the separately retained anchor')
    public = envelope['public']
    if (public.get('format') != FORMAT or public.get('wallet_id') != wallet_id(wallet)
            or public.get('identity') != wallet.identity
            or public.get('policy') != wallet.store.meta('seed')['public']['policy']):
        _fail('Recovery checkpoint belongs to another wallet, network or policy')
    try:
        raw = aead_decrypt(_key(wallet), bytes.fromhex(envelope['nonce']),
                           bytes.fromhex(envelope['ciphertext']), bytes.fromhex(envelope['tag']), canonical(public))
        data = json.loads(raw)
        _validate(wallet, data)
        return data
    except (ValueError, KeyError, TypeError, OverflowError):
        _fail('Recovery checkpoint authentication or ledger validation failed')


def _validate(wallet, data):
    """Authenticate allocations and native signed intents before any DB mutation."""
    cursor = data['cursor']
    if (set(data) != set(TABLES) | {'cursor'} or set(cursor) != {'height', 'hash'}
            or type(cursor['height']) is not int or not 0 <= cursor['height'] <= 2**63-1
            or not isinstance(cursor['hash'], str)
            or (cursor['height'] == 0 and cursor['hash'] != '')
            or (cursor['height'] > 0 and len(bytes.fromhex(cursor['hash'])) != 32)):
        raise ValueError('Invalid source scan cursor')
    for table in TABLES:
        rows = data[table]
        columns = {r['name'] for r in wallet.db.execute('PRAGMA table_info('+table+')')}
        if not isinstance(rows, list) or len(rows) > 100_000:
            raise ValueError('Unsupported table size')
        if any(not isinstance(r, dict) or set(r) != columns for r in rows):
            raise ValueError('Wrong ledger columns')
    addresses = sorted(data['addresses'], key=lambda r: r['idx'])
    if not addresses:
        raise ValueError('Missing internal change address')
    for index, row in enumerate(addresses):
        if (type(row['idx']) is not int or row['idx'] != index
                or type(row['internal']) is not int or row['internal'] != int(index == 0)
                or not isinstance(row['label'], str) or len(row['label']) > 256
                or row['address'] != wallet._key(index).get_public_stealth_address()):
            raise ValueError('Invalid address derivation or mapping')
    expected, input_points, ids, txids = set(), set(), set(), set()
    for row in data['withdrawals']:
        if (not isinstance(row['request_id'], str) or not 1 <= len(row['request_id']) <= 128
                or row['request_id'] in ids or row['txid'] in txids
                or not isinstance(row['comment'], str) or len(row['comment']) > 1024
                or type(row['amount']) is not int or row['amount'] <= 0
                or type(row['fee']) is not int or not wallet.fee <= row['fee'] <= 2**63 - 1
                or row['amount'] + row['fee'] > 2**63 - 1):
            raise ValueError('Invalid withdrawal identity or amount')
        ids.add(row['request_id']); txids.add(row['txid'])
        tx = transaction_from_dict(json.loads(row['raw']))
        if (not 1 <= len(tx.inputs) <= 100 or not 1 <= len(tx.outputs) <= 2
                or not StealthWallet.verify_transaction(tx) or tx.txid != row['txid']
                or tx.outputs[0].amount_satk != row['amount']
                or sum(i.amount_satk for i in tx.inputs)-sum(o.amount_satk for o in tx.outputs) != row['fee']):
            raise ValueError('Invalid signed withdrawal')
        fingerprint = hashlib.sha256(json.dumps([row['destination'], row['amount'], row['comment'], row['fee']]).encode()).hexdigest()
        if fingerprint != row['fingerprint']:
            raise ValueError('Withdrawal parameters changed')
        for inp in tx.inputs:
            point = (inp.prev_txid, inp.prev_vout, row['request_id'])
            if point[:2] in input_points:
                raise ValueError('Duplicate reserved input')
            input_points.add(point[:2])
            expected.add(point)
    actual = [(r['txid'], r['vout'], r['request_id']) for r in data['reservations']]
    if len(set(actual)) != len(actual) or set(actual) != expected:
        raise ValueError('Missing, duplicate or extra input reservation')


async def import_checkpoint(wallet, envelope, expected_digest):
    async with wallet.lock:
        if not wallet.store.meta('backup_marker') or wallet.store.meta('recovery_activation') or wallet.store.meta('recovery_source'):
            _fail('Import requires an inactive restored backup, never an active or source wallet')
        data = _decode(wallet, envelope, expected_digest)
        prior = wallet.store.meta('recovery_import')
        if prior:
            if prior['digest'] != expected_digest:
                _fail('Another checkpoint was already imported; evidence cannot be overwritten')
            return {'imported': True, 'already_imported': True, 'activation_required': True}
        # The newer checkpoint must extend, never replace, allocations/intents.
        by_index = {r['idx']: r for r in data['addresses']}
        by_id = {r['request_id']: r for r in data['withdrawals']}
        for row in _rows(wallet, 'addresses'):
            if by_index.get(row['idx']) != row:
                _fail('Backup address history is absent from or conflicts with the checkpoint')
        immutable = ('fingerprint', 'txid', 'raw', 'destination', 'amount', 'fee', 'comment', 'created')
        for row in _rows(wallet, 'withdrawals'):
            other = by_id.get(row['request_id'])
            if other is None or any(row[k] != other[k] for k in immutable):
                _fail('Backup withdrawal history conflicts with the checkpoint')
        expected_reservations = {(r['txid'],r['vout']): r['request_id'] for r in data['reservations']}
        for row in _rows(wallet, 'reservations'):
            if expected_reservations.get((row['txid'],row['vout'])) != row['request_id']:
                _fail('Backup reservation history conflicts with the checkpoint')
        with wallet.store.transaction():
            for table in TABLES:
                for row in data[table]:
                    values = dict(row)
                    if table == 'withdrawals':
                        values.update(state='unknown', height=None, block_hash=None)
                    columns = list(values)
                    wallet.db.execute('INSERT OR IGNORE INTO '+table+' ('+','.join(columns)+') VALUES ('+
                                      ','.join('?' for _ in columns)+')', list(values.values()))
            # Preserve old observations as evidence, but rebuild canonical state
            # from genesis so missing addresses cannot hide older receipts.
            wallet.db.execute('UPDATE blocks SET canonical=0,removed_fork=0 WHERE canonical=1')
            wallet.db.execute('UPDATE outputs SET active=0,spent_height=NULL,spent_hash=NULL')
            wallet.db.execute("UPDATE withdrawals SET state='unknown',height=NULL,block_hash=NULL")
            wallet.store.set_meta('cursor', {'height': 0, 'hash': ''})
            wallet.store.set_meta('recovery_import', {'digest': expected_digest,
                'fence_id': envelope['public']['fence_id'], 'target_id': secrets.token_hex(32),
                'source_cursor': data['cursor']})
            wallet.store.audit('recovery_imported', {'digest': expected_digest,
                'addresses': len(data['addresses']), 'withdrawals': len(data['withdrawals'])})
        for row in data['addresses']:
            wallet._cache(row['idx'], wallet._key(row['idx']))
        wallet.synced = False
        return {'imported': True, 'activation_required': True}


def business_view(wallet):
    """A comparison schema, NOT an independent business-ledger attestation."""
    imported = wallet.store.meta('recovery_import')
    return {'format': BUSINESS_FORMAT, 'wallet_id': wallet_id(wallet),
        'checkpoint_sha256': imported['digest'] if imported else None,
        'addresses': [{'idx': r['idx'], 'address': r['address'], 'label': r['label']}
                      for r in wallet.db.execute('SELECT * FROM addresses WHERE internal=0 ORDER BY idx')],
        'withdrawals': [{'request_id': r['request_id'], 'txid': r['txid'], 'destination': r['destination'],
                         'amount_satk': r['amount'], 'fee_satk': r['fee'], 'comment': r['comment']}
                        for r in wallet.db.execute('SELECT * FROM withdrawals ORDER BY request_id')],
        'deposits': sorted([{'txid': r['txid'], 'vout': r['vout'], 'address': r['address'],
                            'amount_satk': r['amount']} for r in wallet._receives() if not r['internal']],
                           key=lambda r: (r['txid'], r['vout']))}


def _business_matches(wallet, external):
    view = business_view(wallet)
    if not isinstance(external, dict) or set(external) != set(view):
        return False
    normalized = dict(external)
    try:
        # The exchange application, not an optional wallet label, is the source
        # of customer identity. Preserve these bindings with the approval.
        accounts = []
        for row in external['addresses']:
            if (set(row) != {'idx','address','label','customer_ref'}
                    or not isinstance(row['customer_ref'], str)
                    or not 1 <= len(row['customer_ref'].strip()) <= 128):
                return False
            accounts.append({k: v for k, v in row.items() if k != 'customer_ref'})
        for field, key in [('addresses',lambda r:r['idx']), ('withdrawals',lambda r:r['request_id']),
                           ('deposits',lambda r:(r['txid'],r['vout']))]:
            if not isinstance(external[field], list):
                return False
            normalized[field] = sorted(accounts if field == 'addresses' else external[field], key=key)
        # Canonical bytes distinguish bool, int, float; no financial coercion.
        return canonical(normalized) == canonical(view)
    except (TypeError, KeyError, ValueError):
        return False


def _ledger_blockers(wallet):
    problems = []
    for row in wallet.db.execute('SELECT * FROM withdrawals'):
        if row['state'] != 'confirmed':
            problems.append('withdrawal_not_canonically_confirmed')
        elif wallet._confirmations(row['height'], row['block_hash']) < wallet.min_conf:
            problems.append('withdrawal_confirmation_policy_not_met')
        tx = transaction_from_dict(json.loads(row['raw']))
        for inp in tx.inputs:
            output = wallet.db.execute('SELECT * FROM outputs WHERE txid=? AND vout=?',
                                       (inp.prev_txid, inp.prev_vout)).fetchone()
            if (not output or not output['active'] or output['amount'] != inp.amount_satk
                    or output['p'] != inp.P_onetime_hex):
                problems.append('withdrawal_input_not_owned_or_not_canonical')
    if wallet.db.execute('''SELECT 1 FROM outputs o LEFT JOIN reservations r ON r.txid=o.txid AND r.vout=o.vout
         LEFT JOIN withdrawals w ON w.request_id=r.request_id
         WHERE o.active=1 AND o.spent_hash IS NOT NULL AND
           (w.request_id IS NULL OR w.state!='confirmed' OR w.block_hash!=o.spent_hash) LIMIT 1''').fetchone():
        problems.append('unexplained_or_conflicting_owned_spend')
    hold = wallet.store.meta('spend_hold')
    if hold and hold.get('reason') not in {'untracked_canonical_spend','withdrawal_input_conflict'}:
        problems.append('unrecognized_existing_hold')
    received = sum(r['amount'] for r in wallet._receives() if not r['internal'])
    paid = wallet.db.execute("SELECT COALESCE(SUM(amount+fee),0) FROM withdrawals WHERE state='confirmed'").fetchone()[0]
    unspent = wallet.db.execute('SELECT COALESCE(SUM(amount),0) FROM outputs WHERE active=1 AND spent_hash IS NULL').fetchone()[0]
    if received-paid != unspent:
        problems.append('custody_flow_mismatch_or_unassigned_internal_funding')
    return sorted(set(problems))


async def _assess(wallet, business):
    imported = wallet.store.meta('recovery_import')
    if not imported:
        _fail('No recovery checkpoint has been imported')
    caught_up = await wallet._sync(max_pages=4)
    blockers = _ledger_blockers(wallet)
    if not caught_up:
        blockers.append('scan_not_caught_up')
    prefix = imported['source_cursor']
    if prefix['height']:
        row = wallet.db.execute('SELECT hash FROM blocks WHERE canonical=1 AND height=?',
                                (prefix['height']-1,)).fetchone()
        if not row or row['hash'] != prefix['hash']:
            blockers.append('checkpoint_chain_prefix_mismatch')
    if not _business_matches(wallet, business):
        blockers.append('external_business_ledger_mismatch')
    return {'ready_for_local_activation': not blockers, 'blockers': sorted(set(blockers)),
            'cursor': wallet._cursor(), 'checkpoint_sha256': wallet.store.meta('recovery_import')['digest'],
            'counts': {table: wallet.db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] for table in TABLES},
            'amounts_satk': {
                'canonical_unspent': wallet.db.execute('SELECT COALESCE(SUM(amount),0) FROM outputs WHERE active=1 AND spent_hash IS NULL').fetchone()[0],
                'reserved_unspent': wallet.db.execute('''SELECT COALESCE(SUM(o.amount),0) FROM outputs o
                    JOIN reservations r ON r.txid=o.txid AND r.vout=o.vout WHERE o.active=1 AND o.spent_hash IS NULL''').fetchone()[0],
                'spendable_unreserved': sum(o['amount'] for o in wallet._available(wallet.min_conf)),
                'customer_receipts': sum(r['amount'] for r in wallet._receives() if not r['internal']),
                'confirmed_withdrawal_principal_and_fees': wallet.db.execute("SELECT COALESCE(SUM(amount+fee),0) FROM withdrawals WHERE state='confirmed'").fetchone()[0],
                'signed_withdrawal_fees': wallet.db.execute('SELECT COALESCE(SUM(fee),0) FROM withdrawals').fetchone()[0]},
            'mainnet_activation_supported': False,
            'reviewed_software_activation_available': True,
            'software_activation_requires_surviving_source_and_operator_approval': True}


async def assess(wallet, business):
    async with wallet.lock:
        return await _assess(wallet, business)


def _source_matches(source, wallet):
    imported = wallet.store.meta('recovery_import')
    fence = source.store.meta('recovery_source')
    export = source.store.meta('recovery_export')
    if (source is wallet or source.store.path.resolve() == wallet.store.path.resolve()
            or not imported or not fence or not source.store.meta('spend_hold')
            or not export or digest(export) != fence['digest']
            or export['public']['source_location'] != location_id(source)
            or (source.store.meta('backup_marker') and not source.store.meta('recovery_activation'))
            or wallet_id(source) != wallet_id(wallet)
            or source.identity != wallet.identity or fence['digest'] != imported['digest']
            or fence['fence_id'] != imported['fence_id']):
        _fail('Authoritative source wallet is absent or does not match the recovery fence')
    target = {'target_id': imported['target_id'], 'path': str(wallet.store.path.resolve())}
    if fence.get('consumed_by') not in (None, target):
        _fail('Source fence has already been consumed by another recovery target')
    return fence, target


SOFTWARE_APPROVAL_FORMAT = 'btck-software-custody-activation-v1'
SOFTWARE_TRUST = 'I accept host/admin and backup custody trust; exported seeds are not cryptographically revoked'


def _software_approval(wallet, source, business, approval, expected_digest):
    if (not isinstance(expected_digest,str) or len(expected_digest) != 64
            or not hmac.compare_digest(digest(approval),expected_digest)):
        _fail('Software-custody approval differs from the independently approved digest')
    imported = wallet.store.meta('recovery_import')
    expected = {'format':SOFTWARE_APPROVAL_FORMAT, 'identity':wallet.identity,
        'wallet_id':wallet_id(wallet), 'checkpoint_sha256':imported['digest'] if imported else None,
        'business_sha256':digest(business), 'source_location':location_id(source),
        'target_location':location_id(wallet), 'trust_acknowledgement':SOFTWARE_TRUST}
    if not isinstance(approval,dict) or set(approval) != set(expected)|{'controls'}:
        _fail('Software-custody approval has unexpected or missing fields')
    if any(canonical(approval.get(k)) != canonical(v) for k,v in expected.items()):
        _fail('Software-custody approval belongs to different wallet, ledger or locations')
    controls = approval['controls']
    if (not isinstance(controls,dict) or set(controls) != {'review_reference','operator',
            'old_service_stopped_evidence_sha256','restore_jobs_disabled_evidence_sha256','backup_custodian'}
            or any(not isinstance(value,str) or not 1 <= len(value.strip()) <= 256 for value in controls.values())):
        _fail('Software-custody approval requires actual operator/review and stop/restore evidence')
    for name in ('old_service_stopped_evidence_sha256','restore_jobs_disabled_evidence_sha256'):
        value = controls[name]
        if len(value) != 64 or any(c not in '0123456789abcdef' for c in value) or len(set(value)) == 1:
            _fail('Invalid stop/restore evidence digest')
    return expected_digest


async def activate_local(wallet, source, business):
    """Existing local non-value interface; never enables mainnet."""
    if wallet is source:
        _fail('Source and recovery target must differ')
    async with source.lock:
        async with wallet.lock:
            if wallet.network.is_mainnet or source.network.is_mainnet:
                _fail('Mainnet recovery activation requires the reviewed software-custody procedure')
            return await _activate_locked(wallet,source,business,'local-nonvalue',None)


async def activate_software(wallet, source, business, approval, expected_digest):
    """Operator-trusted software model, surviving authoritative source only.

    The digest binds an externally reviewed operator attestation, not a hardware
    fence or proof of destruction. Both databases must be exclusively locked;
    source loss, unknown payouts or conflicting ledgers continue to hold.
    The normal mainnet wallet feature gate remains independently enforced.
    """
    if wallet is source:
        _fail('Source and recovery target must differ')
    async with source.lock:
        async with wallet.lock:
            approved = _software_approval(wallet,source,business,approval,expected_digest)
            return await _activate_locked(wallet,source,business,'operator-trusted-software',approved)


async def _activate_locked(wallet,source,business,scope,approval_sha256):
    if wallet.store.meta('recovery_source'):
        _fail('A fenced source can never be reactivated as a recovery target')
    fence, target = _source_matches(source, wallet)
    previous = wallet.store.meta('recovery_activation')
    if previous:
        if (previous['business_sha256'] != digest(business) or previous['target'] != target
            or previous.get('scope') != scope
            or previous.get('operator_approval_sha256') != approval_sha256):
            _fail('Recovery was already activated under different evidence')
        return {'activated':True,'activated_locally':scope == 'local-nonvalue', 'already_activated': True, 'source_remains_fenced': True, **previous}
    result = await _assess(wallet, business)
    if not result['ready_for_local_activation']:
        _fail('Recovery remains held: '+', '.join(result['blockers']))
    evidence = {'checkpoint_sha256': result['checkpoint_sha256'],
                'business_sha256': digest(business), 'target': target, 'cursor': wallet._cursor(),
                'scope':scope, 'operator_approval_sha256':approval_sha256}
    binding = {'business_sha256':digest(business),'scope':scope,'operator_approval_sha256':approval_sha256}
    if fence.get('activation_binding') not in (None,binding):
        _fail('Source fence is already bound to different activation evidence')
    # This source must remain the single authoritative fence record.
    with source.store.transaction():
        source.store.set_meta('recovery_source', {**fence, 'consumed_by': target, 'activation_binding':binding})
        source.store.audit('recovery_target_bound', evidence)
    with wallet.store.transaction():
        if wallet.store.meta('spend_hold'):
            wallet.store.audit('recovery_spend_hold_reconciled', wallet.store.meta('spend_hold'))
        wallet.store.set_meta('spend_hold', None)
        wallet.store.set_meta('recovery_business_ledger', business)
        wallet.store.set_meta('recovery_activation', {**evidence, 'at': time.time(), 'scope': scope,
                    'operator_approval_sha256': approval_sha256})
        wallet.store.audit('recovery_activated_locally' if scope == 'local-nonvalue' else 'recovery_activated_software', evidence)
    return {'activated':True, 'activated_locally':scope == 'local-nonvalue', 'source_remains_fenced': True, **evidence}


async def retry_signed(wallet, source, business, request_id):
    """Existing non-value interface; no mainnet enablement."""
    if wallet is source:
        _fail('Source and recovery target must differ')
    async with source.lock:
        async with wallet.lock:
            if wallet.network.is_mainnet or source.network.is_mainnet:
                _fail('Mainnet recovery retry is not supported by the local non-value interface')
            return await _retry_locked(wallet,source,business,request_id,None)


async def retry_software_signed(wallet,source,business,request_id,approval,expected_digest):
    """Explicit operator-authorized retry of persisted bytes; never new signing."""
    if wallet is source:
        _fail('Source and recovery target must differ')
    async with source.lock:
        async with wallet.lock:
            approved=_software_approval(wallet,source,business,approval,expected_digest)
            return await _retry_locked(wallet,source,business,request_id,approved)


async def _retry_locked(wallet,source,business,request_id,approval_sha256):
    if (not wallet.store.meta('backup_marker') or wallet.store.meta('recovery_activation')
            or wallet.store.meta('recovery_source')):
        _fail('Recovery retry requires an inactive restored target')
    fence,target = _source_matches(source, wallet)
    await wallet._require_synced()
    imported=wallet.store.meta('recovery_import')
    prefix=imported['source_cursor']
    if prefix['height']:
        canonical_prefix=wallet.db.execute('SELECT hash FROM blocks WHERE canonical=1 AND height=?',
                                           (prefix['height']-1,)).fetchone()
        if canonical_prefix is None or canonical_prefix['hash']!=prefix['hash']:
            _fail('Checkpoint canonical chain prefix mismatch; retry remains held')
    try:
        _validate(wallet,{**{table:_rows(wallet,table) for table in TABLES},'cursor':wallet._cursor()})
    except (ValueError,KeyError,TypeError,OverflowError):
        _fail('Current recovery ledger failed signed-intent/reservation validation')
    if not _business_matches(wallet, business):
        _fail('External business ledger mismatch; no retry performed')
    blockers = _ledger_blockers(wallet)
    if any(p != 'withdrawal_not_canonically_confirmed' for p in blockers):
        _fail('Owned input or spend conflict; retry remains held')
    row = wallet.db.execute('SELECT * FROM withdrawals WHERE request_id=?', (request_id,)).fetchone()
    if not row:
        _fail('Recovery retry requires an existing signed withdrawal')
    if approval_sha256 is not None:
        binding={'business_sha256':digest(business),'scope':'operator-trusted-software',
                 'operator_approval_sha256':approval_sha256}
        if fence.get('activation_binding') not in (None,binding):
            _fail('Source fence is already bound to different software evidence')
        with source.store.transaction():
            source.store.set_meta('recovery_source',{**fence,'consumed_by':target,'activation_binding':binding})
            source.store.audit('recovery_original_retry_target_bound',binding)
    wallet.store.audit('recovery_same_signed_retry', {'request_id': request_id, 'txid': row['txid']})
    return await wallet._broadcast(row)


async def main():
    from .server import read_secret, configured_node_pool
    parser = argparse.ArgumentParser(description='Offline BTCK recovery: fenced source and explicit operator-trusted software activation')
    parser.add_argument('action', choices=['seal-source','import','assess','activate-local','activate-software','retry-signed','retry-software-signed'])
    parser.add_argument('--wallet', required=True)
    parser.add_argument('--password-file', required=True)
    parser.add_argument('--network', required=True, choices=['simnet','devnet','testnet','mainnet'])
    parser.add_argument('--min-confirmations', required=True, type=int)
    parser.add_argument('--fee-satk', type=int, default=10_000)
    parser.add_argument('--node-url', required=True, action='append')
    parser.add_argument('--node-pool-timeout',type=float,default=20)
    parser.add_argument('--node-token-file',action='append')
    parser.add_argument('--source-wallet')
    parser.add_argument('--checkpoint')
    parser.add_argument('--checkpoint-sha256')
    parser.add_argument('--business-ledger')
    parser.add_argument('--business-sha256')
    parser.add_argument('--operator-approval')
    parser.add_argument('--operator-approval-sha256')
    parser.add_argument('--request-id')
    parser.add_argument('--output', required=True)
    a = parser.parse_args()
    os.umask(0o077)
    node = configured_node_pool(a.node_url,a.node_token_file,timeout_seconds=a.node_pool_timeout)
    password = read_secret(a.password_file)
    def open_wallet(path):
        return ExchangeWallet(path, password, node, network=a.network,
                              min_confirmations=a.min_confirmations, fee_satk=a.fee_satk)
    wallet, source = open_wallet(a.wallet), None
    try:
        if a.action == 'seal-source':
            # The checkpoint itself is the output; private anchor is returned
            # through a separate explicitly requested report, never stdout.
            if not a.checkpoint:
                parser.error('--checkpoint is required')
            result = await seal_source(wallet, a.checkpoint)
        elif a.action == 'import':
            if not a.checkpoint or not a.checkpoint_sha256:
                parser.error('--checkpoint and --checkpoint-sha256 are required')
            result = await import_checkpoint(wallet, read_private_json(a.checkpoint), a.checkpoint_sha256)
        else:
            if not a.business_ledger or not a.business_sha256:
                parser.error('--business-ledger and --business-sha256 are required')
            business = read_private_json(a.business_ledger)
            if digest(business) != a.business_sha256:
                _fail('External business ledger differs from the separately approved digest')
            if a.action == 'assess':
                result = await assess(wallet, business)
            else:
                if not a.source_wallet:
                    parser.error('--source-wallet is required')
                source = open_wallet(a.source_wallet)
                if a.action == 'activate-local':
                    result = await activate_local(wallet, source, business)
                elif a.action in ('activate-software','retry-software-signed'):
                    if not a.operator_approval or not a.operator_approval_sha256:
                        parser.error('--operator-approval and --operator-approval-sha256 are required')
                    approval = read_private_json(a.operator_approval)
                    if a.action == 'activate-software':
                        result = await activate_software(wallet,source,business,approval,a.operator_approval_sha256)
                    else:
                        if not a.request_id:
                            parser.error('--request-id is required')
                        result = {'txid':await retry_software_signed(wallet,source,business,a.request_id,
                            approval,a.operator_approval_sha256)}
                else:
                    if not a.request_id:
                        parser.error('--request-id is required')
                    result = {'txid': await retry_signed(wallet, source, business, a.request_id)}
        write_private_json(a.output, result)
        print('Recovery result written to private output; no production deployment performed.')
    finally:
        if source:
            source.close()
        wallet.close()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except WalletError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
    except (ValueError, OSError):
        print('Recovery operation held; check private files, locks and retained evidence.', file=sys.stderr)
        raise SystemExit(2)
