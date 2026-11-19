"""Thread-confined synchronous facade over the bounded, anchored RPC pool.

Explicit loopback endpoints can be independent SSH/TLS tunnels. No wallet keys
or addresses enter this connection. Environment arrays are JSON, never shell.
"""
import asyncio
import ipaddress
import json
import os
from pathlib import Path
import stat
from urllib.parse import urlparse

from node.rpc_client import HTTPNodeRPCClient, RPCError
from node.rpc_pool import WalletNodePool
from privacy.private_files import is_private_path


def _array(args, attribute, environment):
    value = getattr(args, attribute, None) if args is not None else None
    if value is None:
        value = json.loads(os.environ.get(environment, '[]'))
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ValueError('Wallet node configuration requires JSON arrays of nonempty strings')
    return value


def configuration(args=None):
    urls = _array(args, 'node_url', 'BTCK_WALLET_NODE_URLS')
    files = _array(args, 'node_token_file', 'BTCK_WALLET_NODE_TOKEN_FILES')
    if not urls and files:
        raise ValueError('Node token files require explicit node URLs')
    if len(urls) > 8 or files and len(files) != len(urls):
        raise ValueError('Use at most eight nodes and one private token file per node')
    return urls, files


def _secret(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('Node token must not be a symlink')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, 'r') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536
                or not is_private_path(path) or hasattr(os, 'geteuid') and info.st_uid != os.geteuid()):
            raise ValueError('Node token must be a private owned single-link regular file')
        value = stream.read(65537).rstrip('\r\n')
        if not value or len(value) > 65536:
            raise ValueError('Node token is empty or exceeds permitted size')
        return value


class WalletNodeSession:
    def __init__(self, urls, files, identity, *, timeout=20, require_relay=False, clients=None):
        if clients is None:
            clients, endpoints = [], set()
            for url, token_file in zip(urls, files or [None]*len(urls)):
                parsed = urlparse(url)
                client = HTTPNodeRPCClient(url)
                if (not ipaddress.ip_address(client.host).is_loopback or parsed.username is not None
                        or parsed.password is not None or parsed.query or parsed.fragment):
                    raise ValueError('Use explicit loopback/tunnel node URLs without embedded credentials')
                endpoint = (client.host, client.port, client.path)
                if endpoint in endpoints:
                    raise ValueError('Duplicate node endpoints cannot provide failover')
                endpoints.add(endpoint)
                client.token = _secret(token_file) if token_file else None
                clients.append(client)
        self.pool = WalletNodePool(clients, timeout_seconds=timeout, require_relay=require_relay)
        self.identity = dict(identity)
        self.loop = asyncio.new_event_loop()
        self.bind({'next_height': 0, 'anchor_hash': ''})

    def bind(self, state):
        self.pool.bind_wallet_anchor(self.identity, {'height':int(state['next_height']),
                                                   'hash':str(state['anchor_hash'])})

    def call(self, method, params=None):
        return self.loop.run_until_complete(self.pool.call(method, params))

    def tip(self):
        cursor = self.pool._cursor
        height = max(1,cursor['height'])
        anchor = cursor['hash'] if cursor['height'] else self.identity['genesis_hash']
        page = self.call('getWalletSyncPage', {'from_height':height,'anchor_hash':anchor,
                                              'limit':1,'unspent_only':False})
        if (not isinstance(page,dict) or page.get('network') != self.identity
                or page.get('format') != 'btck-wallet-sync-v1'
                or type(page.get('tip_height')) is not int or page['tip_height'] < height-1
                or not isinstance(page.get('tip_hash'),str) or len(page['tip_hash']) != 64
                or any(c not in '0123456789abcdef' for c in page['tip_hash'])):
            raise RPCError('Configured node returned an invalid wallet tip')
        return {'network':self.identity,'tip_height':page['tip_height'],
                'tip_hash':page['tip_hash'],'observed_at':0.0}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.loop.run_until_complete(self.loop.shutdown_asyncgens())
        self.loop.close()
