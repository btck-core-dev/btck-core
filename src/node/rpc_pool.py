"""Replaceable operator-configured wallet RPC backends, not a consensus oracle.

Only transport failure triggers replay of a business call. In particular,
submitTransaction retries an unchanged native transaction, never a signing RPC.
New backends must accept the wallet's last durable canonical cursor. A branch
disagreement is held rather than silently changing a wallet's accepted history.
"""
import asyncio
import copy

from .rpc_client import RPCError, RPCTransportError


TRANSPORT_FAILURES = (RPCTransportError, OSError, asyncio.IncompleteReadError, asyncio.TimeoutError)
READ_METHODS = frozenset({'getInfo', 'getWalletSyncPage', 'getTransaction',
                          'getWalletStatePage', 'releaseWalletStateSnapshot','getWalletChainAnchor'})


class WalletNodePool:
    def __init__(self, clients, *, timeout_seconds=20, require_relay=True):
        if not 1 <= len(clients) <= 8:
            raise ValueError('Wallet node pool requires between one and eight configured backends')
        if not 0 < timeout_seconds <= 60:
            raise ValueError('Wallet node pool timeout must be positive and at most 60 seconds')
        self.clients = tuple(clients)
        self.require_relay = require_relay
        self.timeout_seconds = timeout_seconds
        self._request_timeout = timeout_seconds / (4 * len(clients))
        self._identity = None
        self._cursor = None
        self._active = None
        self._next = 0
        self._last_selected = None
        self._lock = asyncio.Lock()
        self._switches = 0
        self._transport_failures = 0
        self._rejected_backends = 0

    def bind_wallet_anchor(self, identity, cursor):
        """Called only after opening/committing the wallet's durable local state."""
        if (not isinstance(identity, dict) or set(identity) !=
                {'name', 'chain_id', 'genesis_hash', 'consensus_fingerprint'}
                or not isinstance(cursor, dict) or set(cursor) != {'height', 'hash'}
                or type(cursor['height']) is not int or cursor['height'] < 0
                or not isinstance(cursor['hash'], str)
                or (cursor['height'] == 0 and cursor['hash'] != '')
                or (cursor['height'] > 0 and len(cursor['hash']) != 64)):
            raise ValueError('Wallet backend binding requires an explicit identity and canonical cursor')
        if self._identity is not None and self._identity != identity:
            raise RPCError('A node pool cannot be shared across different wallet networks')
        self._identity, self._cursor = dict(identity), dict(cursor)

    def wallet_backend_status(self):
        # No URLs, node credentials, database locations, keys or payloads.
        return {'format': 'btck-wallet-backends-v1', 'configured': len(self.clients),
                'active_index': self._active, 'switches': self._switches,
                'transport_failures': self._transport_failures,
                'rejected_backends': self._rejected_backends,
                'trust_model': 'operator-configured-node-rpc'}

    def _same_identity(self, value):
        return isinstance(value, dict) and all(value.get(k) == v for k, v in self._identity.items())

    async def _backend_call(self, client, method, params):
        return await asyncio.wait_for(client.call(method, params), self._request_timeout)

    async def _preflight(self, client):
        info = await self._backend_call(client, 'getInfo', {})
        if (not isinstance(info, dict) or not self._same_identity(info.get('network'))
                or not isinstance(info.get('safeguards'), dict)
                or info['safeguards'].get('safe_mode') is not False):
            raise RPCError('Backend identity or safe-mode status does not match')
        if self._identity['name'] == 'mainnet' and self.require_relay:
            relay = info.get('transaction_relay', {})
            peers = relay.get('capable_peers') if isinstance(relay, dict) else None
            if not isinstance(relay, dict) or relay.get('enabled') is not True or type(peers) is not int or peers < 1:
                raise RPCError('Backend has no usable mainnet transaction relay path')
        # A synced compatible node validates this request's prior anchor.
        # This is an RPC trust boundary, not a cryptographic state proof.
        height = max(1, self._cursor['height'])
        anchor = self._cursor['hash'] if self._cursor['height'] else self._identity['genesis_hash']
        try:
            position = await self._backend_call(client,'getWalletChainAnchor',{'height':height-1,'hash':anchor})
        except RPCError as error:
            if error.code != -32601:
                raise
        else:
            if (not isinstance(position,dict) or position.get('format') != 'btck-wallet-anchor-v1'
                    or not self._same_identity(position.get('network'))
                    or type(position.get('height')) is not int or position['height'] != height-1
                    or position.get('hash') != anchor
                    or type(position.get('tip_height')) is not int or position['tip_height'] < height-1):
                raise RPCError('Backend cannot continue the durable canonical anchor')
            return info
        # Only an explicit method-not-found response permits the legacy probe.
        # A changed/unavailable anchor must never be hidden by a fallback.
        page = await self._backend_call(client, 'getWalletSyncPage', {
            'from_height': height, 'anchor_hash': anchor, 'limit': 1, 'unspent_only': False})
        if (not isinstance(page, dict) or not self._same_identity(page.get('network'))
                or page.get('format') != 'btck-wallet-sync-v1'
                or page.get('unspent_only') is not False or page.get('from_height') != height
                or not isinstance(page.get('blocks'), list) or len(page['blocks']) > 1
                or type(page.get('next_height')) is not int
                or page['next_height'] != height + len(page['blocks'])
                or type(page.get('tip_height')) is not int or page['tip_height'] < height - 1):
            raise RPCError('Backend cannot continue the durable wallet anchor')
        if not page['blocks'] and page.get('anchor_hash') != anchor:
            raise RPCError('Backend cursor anchor mismatch')
        if page['blocks']:
            block = page['blocks'][0]
            if (not isinstance(block, dict) or block.get('height') != height
                    or not isinstance(block.get('hash'), str) or len(block['hash']) != 64
                    or page.get('anchor_hash') != block['hash']):
                raise RPCError('Backend continuation page is malformed')
        return info

    async def _call(self, method, params):
        async with self._lock:
            if self._identity is None:
                raise RPCError('Bind the wallet identity and durable cursor before using the node pool')
            attempted = set()
            while len(attempted) < len(self.clients):
                index = self._active if self._active is not None else self._next
                if index in attempted:
                    break
                attempted.add(index)
                client = self.clients[index]
                if self._active is None:
                    try:
                        info = await self._preflight(client)
                    except TRANSPORT_FAILURES:
                        self._transport_failures += 1
                        self._next = (index + 1) % len(self.clients)
                        continue
                    except (RPCError, ValueError, TypeError, KeyError):
                        self._rejected_backends += 1
                        self._next = (index + 1) % len(self.clients)
                        continue
                    self._active = index
                    if self._last_selected is not None and self._last_selected != index:
                        self._switches += 1
                    self._last_selected = index
                    if method == 'getInfo':
                        return info
                try:
                    return await self._backend_call(client, method, copy.deepcopy(params))
                except TRANSPORT_FAILURES:
                    self._transport_failures += 1
                    self._active = None
                    self._next = (index + 1) % len(self.clients)
                except RPCError as error:
                    if (error.code == -32601 and method == 'getWalletStatePage'
                            and 'snapshot_id' not in params):
                        # Starting a read-only snapshot can use a capable peer;
                        # never reinterpret a business rejection or opaque
                        # existing read-session ID as permission to switch.
                        self._rejected_backends += 1
                        self._active = None
                        self._next = (index + 1) % len(self.clients)
                    else:
                        raise
                except (ValueError, TypeError, KeyError) as exc:
                    raise RPCError('Backend protocol response is malformed; wallet operation held') from exc
                # Business rejection, stale cursor on the active branch, auth
                # error or malformed protocol is not retried on another node.
            raise RPCTransportError('No configured backend can continue the wallet; original state retained')

    async def call(self, method, params=None):
        if method not in READ_METHODS and method != 'submitTransaction':
            raise RPCError('Method is not permitted through the wallet backend pool')
        if method == 'submitTransaction':
            if not self.require_relay:
                raise RPCError('Read-only node pool cannot submit a transaction')
            from privacy.wallet_engine import transaction_from_dict
            if not isinstance(params, dict) or set(params) != {'transaction'} or not isinstance(params['transaction'], dict):
                raise RPCError('Only an explicit persisted native transaction can be submitted')
            # Parse before any network operation. Never regenerate or alter it.
            transaction_from_dict(params['transaction'])
        try:
            return await asyncio.wait_for(self._call(method, params or {}), self.timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise RPCTransportError('Wallet backend deadline reached; preserve original transaction and business key') from exc
