"""Offline anchored Simnet original-payment replay and confirmed resolution.

No new signing, cancellation, reservation release or mainnet takeover.
The witness process must be stopped; the operator holds its exclusive DB lock.
"""
import hashlib
import hmac
import json

from .journal import held
from .recovery import canonical, digest, _business_matches, _ledger_blockers, _validate, _rows, TABLES


async def resolve_confirmed_pending(authority, wallet, business, new_owner_secret):
    """Close one proven-paid orphaned operation and revoke cooperating old owner.

    The target remains audit-only until existing activate_recovered validation.
    Out-of-protocol keys/old software are outside this laboratory model.
    """
    if wallet.network.is_mainnet:held('Mainnet pending recovery is not qualified')
    if authority.anchor is None:held('Trusted authority anchor required')
    if not isinstance(new_owner_secret,str) or len(new_owner_secret)<32:
        held('Strong replacement owner credential required')
    new_hash=hashlib.sha256(new_owner_secret.encode()).hexdigest()
    async with authority.gate:
        async with wallet.lock:
            authority.anchor.reconcile(authority.state_digest())
            imported=wallet.store.meta('recovery_import')
            head=wallet.store.meta('journal_head')
            if (not imported or not wallet.store.meta('backup_marker') or wallet.store.meta('recovery_activation')
                    or wallet.store.meta('recovery_source') or wallet.store.meta('journal_outbox')
                    or imported.get('fence_id')!='journal:'+imported.get('digest','')
                    or not head or head['hash']!=imported['digest'] or head!=authority.head()):
                held('Unchanged complete audit-only journal restore required')
            if not await wallet._sync(max_pages=4):held('Recovery scan has not caught up')
            if not _business_matches(wallet,business):held('External business ledger differs from restored payment')
            blockers=_ledger_blockers(wallet)
            if wallet.store.meta('spend_hold')=={'reason':'custody_authority_required'}:
                blockers=[b for b in blockers if b!='unrecognized_existing_hold']
            if blockers:held('Payment evidence unresolved: '+', '.join(blockers))
            # Recheck native signatures, immutable fingerprints and input reservations.
            _validate(wallet,{**{table:_rows(wallet,table) for table in TABLES},'cursor':wallet._cursor()})
            old_epoch=imported['source_owner_epoch']
            evidence=None
            for audit in authority.db.execute("SELECT payload FROM audit WHERE event='pending_confirmed_resolved' ORDER BY id DESC"):
                value=json.loads(audit[0])
                if value['head']==head and value['business_sha256']==digest(business):
                    evidence=value;break
            c=authority.db.execute('SELECT * FROM control').fetchone()
            if evidence is None:
                key=c['active_key']
                if not key or c['epoch']!=old_epoch or hmac.compare_digest(c['secret_hash'],new_hash):
                    held('Original unresolved generation and a different new credential required')
            else:
                key=evidence['operation']
                if (c['epoch']!=evidence['new_epoch'] or c['active_key'] is not None
                        or not hmac.compare_digest(c['secret_hash'],new_hash)):
                    held('Resolution retry no longer owns the same replacement generation')
            row=wallet.db.execute('SELECT * FROM withdrawals WHERE request_id=?',(key,)).fetchone()
            local=wallet.db.execute('SELECT * FROM broker_operations WHERE key=?',(key,)).fetchone()
            op=authority.db.execute('SELECT * FROM operations WHERE key=?',(key,)).fetchone()
            if not row or not local or not op or local['method']!='sendtoaddress' or row['state']!='confirmed':
                held('One original signed and canonically confirmed withdrawal is required')
            fingerprint=digest({'method':'sendtoaddress','params':[row['destination'],row['amount'],row['comment'],row['fee']]})
            if local['fingerprint']!=fingerprint or op['fingerprint']!=fingerprint:
                held('Pending operation fingerprint differs from signed payment')
            if evidence is None:
                if op['state']!='open':held('Operation is not unresolved')
                evidence={'scope':'anchored-confirmed-simnet','operation':key,'txid':row['txid'],
                          'head':head,'business_sha256':digest(business),'old_epoch':old_epoch,'new_epoch':old_epoch+1}
                with authority.transaction():
                    authority.db.execute("UPDATE operations SET state='done' WHERE key=?",(key,))
                    authority.db.execute('UPDATE control SET active_key=NULL,session=NULL,epoch=?,secret_hash=? WHERE id=1',
                                         (old_epoch+1,new_hash))
                    authority.db.execute('INSERT INTO audit(event,payload) VALUES(?,?)',
                                         ('pending_confirmed_resolved',canonical(evidence).decode()))
            elif evidence['txid']!=row['txid'] or op['state']!='done':
                held('Resolution evidence changed')
            # This can be replayed after a crash following the authority commit.
            with wallet.store.transaction():
                wallet.db.execute("UPDATE broker_operations SET result=?,state='done' WHERE key=?",
                                  (json.dumps({'ok':True,'value':row['txid']}),key))
                wallet.store.set_meta('pending_confirmed_resolution',evidence)
                wallet.store.audit('pending_confirmed_reconciled',evidence)
            return {**evidence,'target_still_audit_only':True}


async def rebroadcast_pending_original(authority, wallet, business):
    """Explicit Simnet replay of one already journalled signature, never a new send.

    All signing authority, generations, holds and reservations remain unchanged.
    This does not prove nonpayment; submitting the same native transaction keeps
    the same inputs, outputs, signatures and TXID regardless of earlier receipt.
    """
    from .recovery import wallet_id
    if wallet.network.is_mainnet:held('Mainnet pending replay is not qualified')
    if authority.anchor is None:held('Trusted authority anchor required')
    async with authority.gate:
        async with wallet.lock:
            authority.anchor.reconcile(authority.state_digest())
            imported=wallet.store.meta('recovery_import');head=wallet.store.meta('journal_head')
            if (not imported or not wallet.store.meta('backup_marker') or wallet.store.meta('recovery_activation')
                    or wallet.store.meta('recovery_source') or wallet.store.meta('journal_outbox')
                    or imported.get('fence_id')!='journal:'+imported.get('digest','')
                    or not head or head['hash']!=imported['digest'] or head!=authority.head()):
                held('Unchanged complete audit-only journal restore required')
            c=authority.db.execute('SELECT * FROM control').fetchone()
            key=c['active_key']
            if not key or c['wallet']!=wallet_id(wallet) or c['epoch']!=imported['source_owner_epoch']:
                held('Original unresolved operation and generation required')
            if not await wallet._sync(max_pages=4):held('Recovery scan has not caught up')
            cursor=imported['source_cursor']
            if cursor['height']:
                prefix=wallet.db.execute('SELECT hash FROM blocks WHERE canonical=1 AND height=?',(cursor['height']-1,)).fetchone()
                if not prefix or prefix['hash']!=cursor['hash']:held('Restored chain prefix changed')
            if not _business_matches(wallet,business):held('External business ledger differs from original intent')
            _validate(wallet,{**{table:_rows(wallet,table) for table in TABLES},'cursor':wallet._cursor()})
            row=wallet.db.execute('SELECT * FROM withdrawals WHERE request_id=?',(key,)).fetchone()
            local=wallet.db.execute('SELECT * FROM broker_operations WHERE key=?',(key,)).fetchone()
            op=authority.db.execute('SELECT * FROM operations WHERE key=?',(key,)).fetchone()
            if (not row or not local or not op or local['method']!='sendtoaddress' or op['state']!='open'
                    or row['state'] not in {'prepared','unknown','submitted','confirmed'}):
                held('One original nonconflicting signed withdrawal is required')
            fingerprint=digest({'method':'sendtoaddress','params':[row['destination'],row['amount'],row['comment'],row['fee']]})
            if local['fingerprint']!=fingerprint or op['fingerprint']!=fingerprint:
                held('Operation fingerprint differs from original signed payment')
            for other in wallet.db.execute('SELECT * FROM withdrawals WHERE request_id!=?',(key,)):
                if other['state']!='confirmed' or wallet._confirmations(other['height'],other['block_hash'])<wallet.min_conf:
                    held('Another withdrawal remains unresolved')
            blockers=_ledger_blockers(wallet)
            allowed={'withdrawal_not_canonically_confirmed','withdrawal_confirmation_policy_not_met'}
            if wallet.store.meta('spend_hold')=={'reason':'custody_authority_required'}:
                allowed.add('unrecognized_existing_hold')
            blockers=[b for b in blockers if b not in allowed]
            if blockers:held('Replay financial evidence unresolved: '+', '.join(blockers))
            if row['state']=='confirmed':
                confirmations=wallet._confirmations(row['height'],row['block_hash'])
                return {'txid':row['txid'],'broadcast':False,'confirmations':confirmations,
                        'ready_for_confirmed_resolution':confirmations>=wallet.min_conf,'target_still_audit_only':True}
            evidence={'scope':'anchored-exact-rebroadcast-simnet','operation':key,'txid':row['txid'],
                      'head':head,'business_sha256':digest(business),'epoch':c['epoch'],
                      'raw_sha256':hashlib.sha256(row['raw'].encode()).hexdigest()}
            # Persist explicit attempt independently before any network I/O.
            with authority.transaction():
                authority.db.execute('INSERT INTO audit(event,payload) VALUES(?,?)',
                                     ('pending_exact_rebroadcast',canonical(evidence).decode()))
            with wallet.store.transaction():wallet.store.audit('pending_exact_rebroadcast',evidence)
            try:
                result=await wallet.node.call('submitTransaction',{'transaction':json.loads(row['raw'])})
                if (result.get('accepted') is not True or result.get('txid')!=row['txid']
                        or result.get('status') not in {'mempool','already-in-mempool','confirmed'}):
                    raise ValueError('Original transaction not acknowledged')
            except Exception:
                held('Original transaction outcome remains unknown; keep original key, signature and reservations')
            return {'txid':row['txid'],'broadcast':True,'node_status':result['status'],
                    'target_still_audit_only':True,'original_operation_still_open':True}
