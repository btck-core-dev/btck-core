"""Non-value storage/journal capacity harness; synthetic rows are not chain replay."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import resource
import sqlite3
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from exchange_wallet.wallet import ExchangeWallet
from exchange_wallet.journal import JournalAuthority,JournalBroker,restore_latest
from exchange_wallet.recovery import wallet_id


async def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',required=True)
    parser.add_argument('--blocks',type=int,default=100000)
    parser.add_argument('--addresses',type=int,default=1000)
    parser.add_argument('--operations',type=int,default=3)
    args=parser.parse_args()
    if not 1<=args.blocks<=1000000 or not 1<=args.addresses<=10000 or not 1<=args.operations<=100:
        parser.error('Workload outside bounded qualification range')
    os.umask(0o077);os.nice(19)
    root=Path(args.output).absolute();root.mkdir(mode=0o700,exist_ok=False)
    for name in ('wallet','witness','anchor','restored'):(root/name).mkdir(mode=0o700)
    wallet=authority=None;heartbeat_task=None;metrics={'scope':'synthetic non-value SQLite/journal storage, not consensus chain replay',
        'blocks':args.blocks,'addresses':args.addresses,'operations':args.operations,'steps':[]}
    started=time.monotonic()
    try:
        wallet=ExchangeWallet(root/'wallet/wallet.db','capacity-harness-only-password',None,network='simnet',min_confirmations=1,create=True)
        with wallet.store.transaction():
            wallet.db.executemany('INSERT INTO blocks VALUES(?,?,1,NULL)',
                ((hashlib.sha256(('synthetic-block-'+str(i)).encode()).hexdigest(),i) for i in range(args.blocks)))
        for i in range(args.addresses):wallet._new_address('synthetic-customer-'+str(i))
        authority=JournalAuthority(root/'witness/journal.db',wallet=wallet_id(wallet),owner_secret='isolated-capacity-owner-credential-32',
            audit_secret='isolated-capacity-audit-credential-32',create=True,anchor_path=root/'anchor/state.db')
        broker=JournalBroker(wallet,authority,'isolated-capacity-owner-credential-32',1)
        metrics['read_heartbeats']=0;metrics['max_read_heartbeat_gap_seconds']=0
        async def heartbeat():
            previous=time.monotonic()
            while True:
                await asyncio.sleep(0.1)
                await broker.call('getwalletinfo')
                now=time.monotonic()
                metrics['read_heartbeats']+=1
                metrics['max_read_heartbeat_gap_seconds']=max(metrics['max_read_heartbeat_gap_seconds'],now-previous)
                previous=now
        heartbeat_task=asyncio.create_task(heartbeat())
        for i in range(args.operations):
            before=authority.db.execute('SELECT COALESCE(SUM(length(payload)),0) FROM records').fetchone()[0]
            t=time.monotonic()
            await broker.call('getnewaddress',['new-synthetic-'+str(i)],idempotency_key='capacity-'+str(i))
            wire=authority.db.execute('SELECT SUM(length(payload)) FROM records').fetchone()[0]-before
            public=json.loads(authority.db.execute('SELECT payload FROM records ORDER BY seq DESC LIMIT 1').fetchone()[0])['public']
            metrics['steps'].append({'operation':i,'seconds':time.monotonic()-t,'payload_bytes':wire,'codec':public['image_codec'],'image_bytes':len(broker._checkpoint_image)})
            (root/'progress.json').write_text(json.dumps(metrics,indent=2))
        t=time.monotonic();output=root/'restored/wallet.db'
        await restore_latest(wallet.store.seed,wallet.identity,authority,
            {'wallet_id':wallet_id(wallet),'audit_secret':'isolated-capacity-audit-credential-32'},output)
        db=sqlite3.connect(output)
        try:
            metrics['restored_blocks']=db.execute('SELECT COUNT(*) FROM blocks').fetchone()[0]
            metrics['restored_addresses']=db.execute('SELECT COUNT(*) FROM addresses').fetchone()[0]
            metrics['restored_transport_rows']=db.execute('SELECT COUNT(*) FROM journal_outbox_records').fetchone()[0]
            assert metrics['restored_blocks']==args.blocks
            assert metrics['restored_addresses']==args.addresses+args.operations+1
            assert metrics['restored_transport_rows']==0
        finally:db.close()
        metrics.update(result='PASS',restore_seconds=time.monotonic()-t,total_seconds=time.monotonic()-started,
            peak_rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,platform=sys.platform)
    except BaseException as exc:
        metrics.update(result='FAIL',error_type=type(exc).__name__,total_seconds=time.monotonic()-started)
        raise
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:await heartbeat_task
            except asyncio.CancelledError:pass
        if wallet is not None:wallet.close()
        if authority is not None:authority.close()
        (root/'metrics.json').write_text(json.dumps(metrics,indent=2))
    print(json.dumps(metrics,indent=2))


if __name__=='__main__':asyncio.run(main())
