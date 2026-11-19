"""Authenticated loopback JSON-RPC service for the persistent exchange wallet."""
import argparse
import asyncio
import base64
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
from decimal import Decimal

from node.rpc_client import HTTPNodeRPCClient, RPCError
from node.rpc_pool import WalletNodePool
from .wallet import ExchangeWallet, WalletError
from .private_files import private_fd


def json_bytes(value):
    def encode(x):
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError('Non-finite JSON value')
            return format(x, 'f')
        if isinstance(x, dict):
            return '{'+','.join(json.dumps(k)+':'+encode(v) for k,v in x.items())+'}'
        if isinstance(x, (list, tuple)):
            return '['+','.join(encode(v) for v in x)+']'
        return json.dumps(x, allow_nan=False)
    return encode(value).encode('utf-8')


class WalletRPCServer:
    def __init__(self, wallet, token, *, host='127.0.0.1', port=16112, username='btck', poll_mode='history'):
        if not ipaddress.ip_address(host).is_loopback:
            raise ValueError('Wallet RPC only binds to explicit loopback addresses; use a reviewed TLS proxy')
        if not isinstance(token, str) or len(token) < 32 or ':' in username:
            raise ValueError('Wallet RPC requires a token of at least 32 characters and a valid username')
        self.wallet, self.token, self.username = wallet, token, username
        if poll_mode not in ('history','current-state'):
            raise ValueError('Wallet polling mode must be history or current-state')
        self.poll_mode = poll_mode
        self.host, self.port = host, port
        self.server = None
        self.poller = None
        self._mutation_task = None
        self._stopping = False

    @staticmethod
    def response(req, *, result=None, error=None):
        if req.get('jsonrpc') == '2.0':
            return {'jsonrpc': '2.0', 'id': req.get('id'),
                    **({'error': error} if error is not None else {'result': result})}
        return {'id': req.get('id'), 'result': result, 'error': error}

    async def dispatch(self, req, key):
        if (not isinstance(req,dict) or not isinstance(req.get('method'),str)
                or req.get('jsonrpc','1.0') not in ('1.0','2.0') or 'id' not in req
                or (req.get('id') is not None and type(req['id']) not in (int,str))
                or (type(req.get('id')) is int and abs(req['id']) > 2**63-1)
                or (isinstance(req.get('id'),str) and len(req['id'])>128)):
            return {'jsonrpc':'2.0','id':None,'error':{'code':-32600,'message':'Invalid request'}}
        try:
            params = req.get('params', [])
            # Normalize before broker fingerprinting: transport does not change intent.
            if req['method'] == 'sendtoaddress' and isinstance(params, list):
                # Fourth-position object is fee policy with a header key; a
                # string is the BTCK business-key extension, followed by options.
                if len(params) == 5 or (len(params) == 4 and not isinstance(params[3], dict)):
                    body_key = params[3]
                    if not isinstance(body_key, str) or not 1 <= len(body_key) <= 128:
                        raise WalletError(-32602, 'Invalid withdrawal business key')
                    if key is not None and key != body_key:
                        raise WalletError(-32602, 'Header and parameter business keys disagree')
                    key, params = body_key, params[:3] + params[4:]
            if self._stopping:
                raise WalletError(-28, 'Wallet service is stopping; preserve original business key')
            if req['method'] in {'sendtoaddress','getnewaddress'}:
                if self._mutation_task is not None and not self._mutation_task.done():
                    raise WalletError(-28, 'Original wallet operation is still processing; retain its business key')
                task=asyncio.create_task(self.wallet.call(req['method'],params,idempotency_key=key))
                self._mutation_task=task
                task.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
                # A transport timeout must not cancel an already authorized
                # durable operation or spawn a second worker for its retry.
                result=await asyncio.shield(task)
            else:
                result=await self.wallet.call(req['method'],params,idempotency_key=key)
                if req['method']=='getwalletinfo' and isinstance(result,dict):
                    result={**result,'operation_in_progress':bool(self._mutation_task and not self._mutation_task.done())}
            return self.response(req,result=result)
        except WalletError as e:
            return self.response(req,error={'code':e.code,'message':str(e)})
        except RPCError:
            return self.response(req,error={'code':-28,'message':'Node unavailable; wallet operation held'})
        except (ValueError, TypeError):
            return self.response(req,error={'code':-32602,'message':'Invalid parameters'})
        except Exception:
            # Never expose paths, node credentials, key material or DB contents.
            return self.response(req,error={'code':-32603,'message':'Wallet operation failed; inspect private operator state'})

    def authorized(self, headers):
        auth=headers.get('authorization','')
        if hmac.compare_digest(auth,'Bearer '+self.token):
            return True
        basic=base64.b64encode((self.username+':'+self.token).encode()).decode()
        return hmac.compare_digest(auth,'Basic '+basic)

    async def handle(self, reader, writer):
        try:
            await asyncio.wait_for(self._handle(reader,writer),timeout=60)
        except (Exception, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            try:await writer.wait_closed()
            except Exception:pass

    async def _handle(self, reader, writer):
        line=await reader.readline()
        parts=line.decode('ascii').strip().split()
        if len(parts)!=3 or parts[0]!='POST' or parts[1]!='/':
            return await self.reply(writer,404,{'error':'POST / required'})
        headers={};total=len(line)
        while True:
            line=await reader.readline();total+=len(line)
            if total>16384:return await self.reply(writer,413,{'error':'Header too large'})
            if line in (b'\r\n',b'\n'):break
            if not line:raise ValueError('Truncated request')
            k,sep,v=line.decode('ascii').partition(':');k=k.lower().strip()
            if not sep or k in headers:raise ValueError('Invalid headers')
            headers[k]=v.strip()
        if not self.authorized(headers):
            return await self.reply(writer,401,{'error':'Authentication required'})
        if 'transfer-encoding' in headers:
            return await self.reply(writer,400,{'error':'Chunked requests are unsupported'})
        size=int(headers.get('content-length','0'))
        if not 0<size<=1_000_000:return await self.reply(writer,413,{'error':'Invalid body length'})
        raw=await reader.readexactly(size)
        def unique_object(pairs):
            result={}
            for k,v in pairs:
                if k in result:raise ValueError('Duplicate JSON key')
                result[k]=v
            return result
        try:
            req=json.loads(raw,parse_float=Decimal,object_pairs_hook=unique_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (ValueError,UnicodeDecodeError):
            return await self.reply(writer,200,{'jsonrpc':'2.0','id':None,'error':{'code':-32700,'message':'Parse error'}})
        key=headers.get('idempotency-key')
        if isinstance(req,list):
            if not 1<=len(req)<=50:return await self.reply(writer,400,{'error':'Batch size outside limit'})
            # A single transport key cannot identify multiple independent sends.
            if any(isinstance(r,dict) and r.get('method')=='sendtoaddress' for r in req):
                return await self.reply(writer,400,{'error':'Withdrawals must use individual keyed requests'})
            result=[await self.dispatch(r,None) for r in req]
        else:result=await self.dispatch(req,key)
        await self.reply(writer,200,result)

    async def reply(self, writer, status, result):
        raw=json_bytes(result)
        writer.write((f'HTTP/1.1 {status} Response\r\nContent-Type: application/json\r\n'
                      f'Content-Length: {len(raw)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n').encode()+raw)
        await writer.drain()

    async def start(self, *, poll=True):
        self.server=await asyncio.start_server(self.handle,self.host,self.port,limit=32768)
        self.port=self.server.sockets[0].getsockname()[1]
        if poll:self.poller=asyncio.create_task(self._poll())

    async def _poll(self):
        while True:
            try:
                if self.poll_mode == 'current-state':
                    await self.wallet.synchronize_current_state(max_pages=4)
                else:
                    await self.wallet.synchronize(max_pages=4)
            except asyncio.CancelledError:raise
            except Exception:logging.warning('Wallet sync held; private ledger retained')
            await asyncio.sleep(5)

    async def stop(self):
        self._stopping=True
        if self.server:
            self.server.close();await self.server.wait_closed()
        if self.poller:
            self.poller.cancel()
            try:await self.poller
            except asyncio.CancelledError:pass
        if self._mutation_task is not None:
            try:await asyncio.shield(self._mutation_task)
            except Exception:pass


def read_secret(path):
    fd=private_fd(path,os.O_RDONLY)
    with os.fdopen(fd,'r') as file:
        value=file.read(65537)
    if len(value)>65536:raise ValueError('Secret file exceeds permitted size')
    value=value.rstrip('\r\n')
    if not value:raise ValueError('Secret file is empty')
    return value


def configured_node_pool(urls, token_files=None, *, timeout_seconds=20):
    """Each explicit loopback/tunnel backend retains its own credentials."""
    urls = [urls] if isinstance(urls, str) else list(urls or [])
    token_files = ([token_files] if isinstance(token_files, str) else list(token_files or []))
    if not 1 <= len(urls) <= 8 or (token_files and len(token_files) != len(urls)):
        raise ValueError('Supply one to eight node URLs and either no token files or one per URL')
    clients = []
    for url, token_file in zip(urls, token_files or [None] * len(urls)):
        # Validate the endpoint before opening its secret file. Credentials are
        # never shared with the next backend in the list.
        client = HTTPNodeRPCClient(url)
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if (not ipaddress.ip_address(client.host).is_loopback or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            raise ValueError('Backend must be an explicit loopback/tunnel URL without embedded credentials')
        client.token = read_secret(token_file) if token_file else None
        clients.append(client)
    if len({(c.host, c.port, c.path) for c in clients}) != len(clients):
        raise ValueError('Duplicate backend endpoints do not provide failover')
    return WalletNodePool(clients, timeout_seconds=timeout_seconds)


async def main():
    p=argparse.ArgumentParser(description='BTC-K isolated exchange wallet RPC')
    p.add_argument('--wallet',required=True)
    p.add_argument('--password-file',required=True)
    p.add_argument('--rpc-token-file',required=True)
    p.add_argument('--node-token-file', action='append')
    p.add_argument('--node-url', required=True, action='append')
    p.add_argument('--node-pool-timeout', type=float, default=20,
                   help='Total bounded backend attempt deadline, at most 60 seconds')
    p.add_argument('--network',required=True,choices=['simnet','devnet','testnet','mainnet'])
    p.add_argument('--min-confirmations',required=True,type=int)
    p.add_argument('--fee-satk',type=int,default=10_000)
    p.add_argument('--port',type=int,default=16112)
    p.add_argument('--create',action='store_true')
    p.add_argument('--sync-mode',choices=['history','current-state'],default='history',
                   help='Background scanner; current-state does not authorize spending or reconstruct history')
    a=p.parse_args()
    os.umask(0o077)
    node=configured_node_pool(a.node_url, a.node_token_file, timeout_seconds=a.node_pool_timeout)
    wallet=ExchangeWallet(a.wallet,read_secret(a.password_file),
                          node,
                          network=a.network,min_confirmations=a.min_confirmations,fee_satk=a.fee_satk,create=a.create)
    server=WalletRPCServer(wallet,read_secret(a.rpc_token_file),port=a.port,poll_mode=a.sync_mode)
    try:
        await server.start()
        async with server.server:await server.server.serve_forever()
    finally:
        await server.stop();wallet.close()


if __name__=='__main__':
    asyncio.run(main())
