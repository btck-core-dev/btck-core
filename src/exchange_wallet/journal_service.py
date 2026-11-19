"""Explicit loopback Simnet harness; no installation or production activation."""
import argparse
import asyncio
import ipaddress
import os
from pathlib import Path

from node.rpc_client import HTTPNodeRPCClient
from .server import WalletRPCServer,read_secret,configured_node_pool
from .wallet import ExchangeWallet
from .journal import JournalAuthority,JournalBroker


def local_client(url,token):
    client=HTTPNodeRPCClient(url,read_secret(token) if token else None)
    if not ipaddress.ip_address(client.host).is_loopback:
        raise ValueError('Only explicit loopback laboratory endpoints are accepted')
    return client


async def main():
    p=argparse.ArgumentParser(description='BTC-K isolated Simnet journal/writer harness')
    p.add_argument('role',choices=['init-witness','rotate-writer','serve-witness','serve-broker'])
    p.add_argument('--network',required=True,choices=['simnet'])
    p.add_argument('--journal-db')
    p.add_argument('--anchor-db', help='Independent trusted Simnet anchor; required on reopen when enrolled')
    p.add_argument('--wallet-id')
    p.add_argument('--owner-secret-file')
    p.add_argument('--audit-secret-file')
    p.add_argument('--rpc-token-file')
    p.add_argument('--port',type=int,default=17114)
    p.add_argument('--wallet')
    p.add_argument('--password-file')
    p.add_argument('--node-url', action='append')
    p.add_argument('--node-token-file', action='append')
    p.add_argument('--node-pool-timeout', type=float, default=20)
    p.add_argument('--witness-url')
    p.add_argument('--witness-token-file')
    p.add_argument('--epoch',type=int)
    p.add_argument('--min-confirmations',type=int)
    p.add_argument('--fee-satk',type=int,default=10_000)
    a=p.parse_args();os.umask(0o077)
    wallet=None;authority=None;server=None
    try:
        if a.role!='serve-broker':
            if not a.journal_db:p.error('--journal-db required')
            if a.role=='init-witness':
                if not a.wallet_id or not a.owner_secret_file or not a.audit_secret_file:
                    p.error('--wallet-id, --owner-secret-file and --audit-secret-file required')
                authority=JournalAuthority(a.journal_db,wallet=a.wallet_id,owner_secret=read_secret(a.owner_secret_file),
                    audit_secret=read_secret(a.audit_secret_file),create=True,anchor_path=a.anchor_db)
                print('Independent Simnet witness initialized; no service started.');return
            authority=JournalAuthority(a.journal_db,anchor_path=a.anchor_db)
            if a.role=='rotate-writer':
                if not a.owner_secret_file:p.error('--owner-secret-file for the NEW credential required')
                authority.rotate_offline(read_secret(a.owner_secret_file))
                print('Writer generation changed offline; old runtime remains unauthorized.');return
            endpoint=authority
        else:
            if not all([a.wallet,a.password_file,a.node_url,a.witness_url,a.owner_secret_file,a.epoch,a.min_confirmations]):
                p.error('Explicit existing wallet/password/node/witness/owner/generation/policy required')
            node=configured_node_pool(a.node_url,a.node_token_file,timeout_seconds=a.node_pool_timeout)
            witness=local_client(a.witness_url,a.witness_token_file)
            wallet=ExchangeWallet(a.wallet,read_secret(a.password_file),node,network='simnet',
                min_confirmations=a.min_confirmations,fee_satk=a.fee_satk)
            endpoint=JournalBroker(wallet,witness,read_secret(a.owner_secret_file),a.epoch)
        if not a.rpc_token_file:p.error('--rpc-token-file required')
        server=WalletRPCServer(endpoint,read_secret(a.rpc_token_file),port=a.port)
        await server.start(poll=a.role=='serve-broker')
        async with server.server:await server.server.serve_forever()
    finally:
        if server:await server.stop()
        if wallet:wallet.close()
        if authority:authority.close()


if __name__=='__main__':
    asyncio.run(main())
