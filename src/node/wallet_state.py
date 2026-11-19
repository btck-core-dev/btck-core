"""Bounded copy-on-write current-UTXO snapshots, outside consensus.

Only a tuple of existing outpoint references is captured up front, not the DAG,
transaction history, sorted outputs or a copied UTXO dictionary. Existing entries
are replaced rather than mutated by native consensus. Before-images preserve
entries changed while a snapshot is paginated. Failure invalidates the read
session; it never changes transaction validation, issuance or block admission.
"""
import asyncio
import copy
import secrets
import struct
import time


UNAVAILABLE = 'Wallet state snapshot is unavailable; restart the state scan'


def output_record(point, entry):
    return {'txid': point[0], 'vout': point[1], 'amount_satk': entry.amount_satk,
            'R_ephem_hex': entry.R_ephem_hex, 'P_onetime_hex': entry.P_onetime_hex,
            'height': entry.block_height, 'is_coinbase': entry.is_coinbase,
            'timelock_until_height': entry.timelock_until_height, 'kind': entry.kind}


class WalletStateSnapshots:
    def __init__(self, dag, *, max_sessions=2, max_key_bytes=128*1024*1024,
                 max_before_images=100_000, idle_seconds=600, max_age_seconds=86400):
        self.dag = dag
        self.source = dag.utxo_set.utxos
        self.sessions = {}
        self.max_sessions, self.max_key_bytes = max_sessions, max_key_bytes
        self.max_before_images = max_before_images
        self.idle_seconds, self.max_age_seconds = idle_seconds, max_age_seconds
        self._observer = self._observe
        self._cleanup_scheduled = False

    def _drop(self, snapshot_id):
        self.sessions.pop(snapshot_id, None)
        if not self.sessions and self.source._snapshot_observer is self._observer:
            self.source._snapshot_observer = None

    def invalidate(self):
        for snapshot_id in list(self.sessions):
            self._drop(snapshot_id)

    def _retire_invalid(self):
        self._cleanup_scheduled = False
        for snapshot_id, session in list(self.sessions.items()):
            if session.get('invalidated'):
                self._drop(snapshot_id)

    def _mark_invalid(self, snapshot_id):
        session = self.sessions.get(snapshot_id)
        if session is None:
            return
        session['invalidated'] = True
        if all(s.get('invalidated') for s in self.sessions.values()):
            if self.source._snapshot_observer is self._observer:
                self.source._snapshot_observer = None
        if not self._cleanup_scheduled:
            try:
                asyncio.get_running_loop().call_soon(self._retire_invalid)
                self._cleanup_scheduled = True
            except RuntimeError:
                pass  # Synchronous/offline use cleans up on its next read.

    def mark_reorganized(self):
        # Do not free a large reference tuple inside consensus block admission.
        for snapshot_id in list(self.sessions):
            self._mark_invalid(snapshot_id)

    def _observe(self, point, previous):
        for snapshot_id, session in list(self.sessions.items()):
            if (session.get('invalidated') or previous is None
                    or previous.block_height > session['height'] or point in session['before']):
                continue
            try:
                if sum(len(s['before']) for s in self.sessions.values()) >= self.max_before_images:
                    self._mark_invalid(snapshot_id)
                    continue
                session['before'][point] = copy.copy(previous)
            except Exception:
                self._mark_invalid(snapshot_id)

    def _collect(self):
        now = time.monotonic()
        if self.dag.utxo_set.utxos is not self.source:
            self.invalidate()
            raise ValueError(UNAVAILABLE)
        for snapshot_id, session in list(self.sessions.items()):
            if (session.get('invalidated') or now-session['accessed'] > self.idle_seconds
                    or now-session['created'] > self.max_age_seconds
                    or self.source._snapshot_observer is not self._observer
                    or len(self.dag.virtual_blue_order) <= session['height']
                    or self.dag.virtual_blue_order[session['height']] != session['hash']):
                self._drop(snapshot_id)

    def _start(self, request_id, minimum_height):
        for snapshot_id, session in self.sessions.items():
            if session['request_id'] == request_id:
                if session['minimum_height'] != minimum_height:
                    raise ValueError('State request key belongs to a different minimum height')
                return snapshot_id, session
        order = self.dag.virtual_blue_order
        if len(order)-1 < minimum_height:
            raise ValueError('Node is behind the requested current-state position')
        used = sum(len(s['keys'])*struct.calcsize('P') for s in self.sessions.values())
        needed = len(self.source)*struct.calcsize('P')
        if len(self.sessions) >= self.max_sessions or used+needed > self.max_key_bytes:
            raise ValueError('Wallet state snapshot capacity is busy; retry later')
        now = time.monotonic()
        session = {'request_id':request_id, 'minimum_height':minimum_height,
                   'height':len(order)-1, 'hash':order[-1], 'keys':tuple(self.source),
                   'before':{}, 'created':now, 'accessed':now}
        snapshot_id = secrets.token_hex(16)
        self.sessions[snapshot_id] = session
        self.source._snapshot_observer = self._observer
        return snapshot_id, session

    def page(self, params):
        if not isinstance(params, dict) or set(params)-{'snapshot_id','request_id','offset','limit','minimum_height'}:
            raise ValueError('Only explicit public state cursors are accepted; no addresses or keys')
        offset, limit = params.get('offset',0), params.get('limit',250)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('State offset and limit are outside permitted ranges')
        self._collect()
        snapshot_id = params.get('snapshot_id')
        if snapshot_id is None:
            request_id, minimum = params.get('request_id'), params.get('minimum_height',0)
            if (offset != 0 or not isinstance(request_id,str) or not 1 <= len(request_id) <= 64
                    or type(minimum) is not int or minimum < 0):
                raise ValueError('Start a state scan with a stable request key and explicit minimum height')
            snapshot_id, session = self._start(request_id, minimum)
        else:
            if (not isinstance(snapshot_id,str) or len(snapshot_id) != 32
                    or snapshot_id not in self.sessions or 'request_id' in params or 'minimum_height' in params):
                raise ValueError(UNAVAILABLE)
            session = self.sessions[snapshot_id]
        if offset > len(session['keys']):
            raise ValueError('State offset is outside the snapshot')
        end = min(len(session['keys']), offset+limit)
        outputs = []
        for point in session['keys'][offset:end]:
            entry = session['before'].get(point)
            if entry is None:
                entry = self.source.get(point)
            if entry is None or entry.block_height > session['height']:
                self._drop(snapshot_id)
                raise ValueError(UNAVAILABLE)
            if entry.R_ephem_hex and entry.P_onetime_hex:
                outputs.append(output_record(point,entry))
        session['accessed'] = time.monotonic()
        network = self.dag.network
        return {'format':'btck-wallet-state-v1',
                'network':{'name':network.name,'chain_id':network.chain_id,
                           'genesis_hash':self.dag.genesis_hash,'consensus_fingerprint':network.consensus_fingerprint},
                'snapshot_id':snapshot_id,'anchor':{'height':session['height'],'hash':session['hash']},
                'offset':offset,'next_offset':end,'total_keys':len(session['keys']),
                'outputs':outputs,'done':end == len(session['keys'])}

    def release(self, params):
        if not isinstance(params,dict) or set(params) != {'snapshot_id'} or not isinstance(params['snapshot_id'],str):
            raise ValueError('Expected only a snapshot identifier')
        snapshot_id = params['snapshot_id']
        existed = snapshot_id in self.sessions
        self._drop(snapshot_id)
        return {'released':existed}
