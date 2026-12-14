"""
BTC-K High-Speed P2P Gossip Network Engine (P1-04 / Chapter 7)
--------------------------------------------------------------
Features:
1. Per-network Wire Protocol Envelope and max size limit (2 MB).
2. Genesis Block Hash validation and Peer Handshakes.
3. Peer Scoring & Automated Ban List for misbehaving/corrupt peers.
4. Initial Block Download (IBD) with locator hashes and INV sync.
5. Orphan Block Pool & Recursive Missing Parent Resolution.
6. Full Block Propagation with Transaction Decoupling & StealthTransaction support.
7. Bi-directional Gossip & Relay across active peer mesh.
"""

from collections import OrderedDict
import asyncio
import json
import logging
import time
from collections import Counter, deque
from typing import Callable, Dict, List, Set, Optional, Tuple

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from node.blockdag import BlockDAG, DAGBlock, transaction_commitment
from consensus.pow import hash_meets_target
from privacy.wallet_engine import transaction_from_dict, transaction_to_dict, check_transaction_canonical
from consensus.genesis import timestamp_ms
from node.blockdag import check_block_input_limit

logger = logging.getLogger("btck-p2p")

# Legacy export for callers that imported it directly. Runtime connections use
# dag.network.p2p_magic and never this compatibility value.
NETWORK_MAGIC = "4244434b"
MAX_MESSAGE_BYTES = 2 * 1024 * 1024  # 2MB anti-DoS limit
INITIAL_PEER_SCORE = 100
MIN_VALID_PEER_SCORE = 20
MAX_PEERS = 128
MAX_TX_BYTES = 128 * 1024
MAX_TX_INVENTORY = 64
MAX_TX_REQUESTS = 16
MAX_ORPHANS = 1000
MAX_ORPHAN_BYTES = 32 * 1024 * 1024
MAX_INV_BLOCKS = 500
MAX_LOCATOR_HASHES = 64
MAX_PEER_SCORE = 200
# A block that breaks the merge-depth or merge-set-size rule is invalid forever
# (the result depends only on the block and its past).  Remember such hashes so
# a repeat or a child of one is dropped before any DAG traversal.
MAX_REMEMBERED_INVALID_BLOCKS = 20000
PERMANENT_INVALID_PENALTY = -50
# Strikes per remote host survive reconnects: the offending message closes the
# connection, so a per-connection score alone would reset to the initial value.
PERMANENT_INVALID_STRIKES_TO_BAN = 2
MAX_REMEMBERED_STRIKE_HOSTS = 4096
# Errors that depend only on the block's parent set, which the header hash
# commits to exactly (parents are checked to be canonical lowercase hex before
# any lookup), so the block can never become valid.  Deliberately NOT included:
# anything that depends on fields the header hash does not commit to exactly
# (fractional timestamp, transaction list, encodings), on the local clock, on
# the current tip (finality) or on ledger state -- a peer could otherwise send a
# malleated copy of an honest block under the same hash (internal review H2).
PERMANENT_INVALID_PREFIXES = (
    "Block violates merge depth",
    "Block merge set exceeds the network consensus limit",
)
# Depends on the receiver's current selected chain, so an honest peer on the
# other side of a split may send it: drop without penalty, never remember.
TIP_DEPENDENT_PREFIXES = ("Block violates finality",)


def is_permanently_invalid(exc: BaseException) -> bool:
    return isinstance(exc, ValueError) and str(exc).startswith(PERMANENT_INVALID_PREFIXES)
IBD_REQUEST_WINDOW = 16
BLOCK_REQUEST_TIMEOUT = 30.0
MAX_QUEUED_REQUESTS = MAX_INV_BLOCKS + MAX_ORPHANS
P2P_PROTOCOL_VERSION = "1.2.0"

class PeerConnection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, peer_addr: str, network_magic: str):
        self.reader = reader
        self.writer = writer
        self.peer_addr = peer_addr
        self.network_magic = network_magic
        self.remote_blue_score = 0
        self.tx_relay = False
        self.tx_requested = {}
        self.tx_inventory_tokens = 128.0
        self.tx_inventory_time = time.monotonic()
        self.tx_send_tokens = 16.0
        self.tx_send_time = time.monotonic()
        self.tx_inventory_cursor = 0
        self.handshake_complete = False
        self.connected_at = time.time()
        self.score = INITIAL_PEER_SCORE
        self.banned = False
        self.peer_host = peer_addr.rsplit(":", 1)[0]
        self.ibd_pending: Set[str] = set()
        self.ibd_queue: List[str] = []
        self.ibd_inflight: Set[str] = set()
        self.requested_blocks: Set[str] = set()
        self.request_deadlines: Dict[str, float] = {}
        self.parent_queue: List[str] = []
        self.deferred_gossip: Dict[str, None] = {}
        self.ibd_waiting_page = False
        self.ibd_page_deadline: Optional[float] = None
        self.ibd_more = False
        self.ibd_cursor: Optional[str] = None

    async def send_msg(self, msg_type: str, payload: dict):
        envelope = {
            "magic": self.network_magic,
            "type": msg_type,
            "payload": payload,
            "ts": time.time()
        }
        data = json.dumps(envelope) + "\n"
        self.writer.write(data.encode('utf-8'))
        await self.writer.drain()

    def adjust_score(self, delta: int) -> bool:
        self.score = min(MAX_PEER_SCORE, self.score + delta)
        if self.score <= MIN_VALID_PEER_SCORE:
            self.banned = True
            return False
        return True

class P2PNetwork:
    def __init__(
        self,
        dag: BlockDAG,
        p2p_host: str = "0.0.0.0",
        p2p_port: int = 16111,
        seed_peers: Optional[List[str]] = None,
        block_acceptor: Optional[Callable[[DAGBlock], bool]] = None,
        transaction_acceptor: Optional[Callable] = None,
        transaction_getter: Optional[Callable] = None,
        transaction_inventory: Optional[Callable] = None,
    ):
        self.dag = dag
        self.network = dag.network
        self.network_magic = self.network.p2p_magic
        self.p2p_host = p2p_host
        self.p2p_port = p2p_port
        self.seed_peers = seed_peers or []
        self.block_acceptor = block_acceptor or self.dag.add_block
        self.transaction_acceptor=transaction_acceptor
        self.transaction_getter=transaction_getter
        self.transaction_inventory=transaction_inventory
        self.peers: Dict[str, PeerConnection] = {}
        # Ban by host, not ephemeral source port.  Otherwise reconnecting from
        # a new port bypasses the penalty immediately.
        self.banned_addrs: Set[str] = set()
        self._invalid_blocks: "OrderedDict[str, None]" = OrderedDict()
        self._invalid_relay_strikes: "OrderedDict[str, int]" = OrderedDict()
        self.orphan_pool: Dict[str, DAGBlock] = {}  # block_hash -> DAGBlock awaiting missing parents
        # Reverse dependency index for orphan resolution.  IBD can receive a
        # full page of children before their merge parents; scanning every
        # orphan after every accepted block makes catch-up quadratic and can
        # leave a small seed permanently behind a busy DAG.
        self.orphan_missing: Dict[str, Set[str]] = {}
        self._orphan_sources: Dict[str, str] = {}
        self.orphans_by_parent: Dict[str, Set[str]] = {}
        self.orphan_sizes: Dict[str, int] = {}
        self.orphan_bytes = 0
        self._sync_log_count = 0
        self._sync_log_started = time.monotonic()
        self.server: Optional[asyncio.Server] = None
        self.running = False
        self._tasks: List[asyncio.Task] = []
        # Bounded diagnostic evidence, never block payloads or wallet data.
        self.sync_events = deque(maxlen=128)
        self.sync_counters = Counter()

    def _sync_event(self, event, peer=None, block_hash=None, **details):
        self.sync_counters[event] += 1
        record = {"event": event, "time": time.time(), **details}
        if peer is not None:
            record["peer"] = peer.peer_addr
        if block_hash is not None:
            record["hash"] = block_hash
        self.sync_events.append(record)
        logger.debug("P2P sync event: %s", record)

    def _check_sync_timeouts(self, peer):
        now = time.monotonic()
        expired = next((h for h, deadline in peer.request_deadlines.items() if deadline <= now), None)
        if expired is not None or (peer.ibd_page_deadline is not None and peer.ibd_page_deadline <= now):
            self._sync_event("request_timeout", peer, expired)
            logger.warning("P2P synchronization timed out for %s (block %s)", peer.peer_addr, expired)
            raise TimeoutError("P2P synchronization request timed out")

    def _initial_block_locator(self):
        # Standby policies may override locator construction without changing
        # the existing wire format or the production default behavior.
        return list(self.dag.virtual_selected_parent_chain[-10:])

    async def start(self):
        self.running = True
        if self.transaction_inventory is not None:
            self._tasks.append(asyncio.create_task(self._transaction_inventory_loop()))
        self.server = await asyncio.start_server(
            self._handle_incoming, self.p2p_host, self.p2p_port, limit=MAX_MESSAGE_BYTES + 1
        )
        logger.info(f"🌐 P2P Gossip Engine listening on {self.p2p_host}:{self.p2p_port}")
        
        # Connect to seed peers
        for seed in self.seed_peers:
            t = asyncio.create_task(self.connect_to_peer(seed))
            self._tasks.append(t)

    async def connect_to_peer(self, peer_str: str):
        """Outbound peer connection"""
        peer_host = peer_str.rsplit(":", 1)[0]
        if peer_str in self.peers or peer_host in self.banned_addrs:
            return
        try:
            host, port = peer_str.split(":")
            reader, writer = await asyncio.open_connection(host, int(port), limit=MAX_MESSAGE_BYTES + 1)
            peer = PeerConnection(reader, writer, peer_str, self.network_magic)
            self.peers[peer_str] = peer
            logger.info(f"🔗 Outbound connected to peer: {peer_str}")
            
            # Send Handshake
            local_tip = self.dag.blocks[self.dag.selected_tip]
            await peer.send_msg("HANDSHAKE", {
                "network": self.network.name,
                "chain_id": self.network.chain_id,
                "consensus_fingerprint": self.network.consensus_fingerprint,
                "genesis_hash": self.dag.genesis_hash,
                "blue_score": local_tip.blue_score,
                "version": P2P_PROTOCOL_VERSION,
                "tx_relay": self.transaction_acceptor is not None,
            })
            
            t = asyncio.create_task(self._peer_listen_loop(peer))
            self._tasks.append(t)
        except Exception as e:
            logger.debug(f"Could not connect to peer {peer_str}: {e}")

    async def _handle_incoming(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """Inbound peer connection"""
        addr = writer.get_extra_info('peername')
        peer_addr = f"{addr[0]}:{addr[1]}"
        if addr[0] in self.banned_addrs or len(self.peers) >= MAX_PEERS:
            writer.close()
            return

        peer = PeerConnection(reader, writer, peer_addr, self.network_magic)
        self.peers[peer_addr] = peer
        logger.info(f"📥 Incoming peer connection from {peer_addr}")
        
        t = asyncio.create_task(self._peer_listen_loop(peer))
        self._tasks.append(t)

    async def _peer_listen_loop(self, peer: PeerConnection):
        try:
            while self.running:
                try:
                    line = await asyncio.wait_for(peer.reader.readline(), timeout=1.0)
                except asyncio.TimeoutError:
                    self._check_sync_timeouts(peer)
                    continue
                if not line:
                    break
                if len(line) > MAX_MESSAGE_BYTES:
                    logger.warning(f"Peer {peer.peer_addr} exceeded max message size. Disconnecting.")
                    peer.adjust_score(-50)
                    break

                try:
                    msg = json.loads(line.decode('utf-8').strip())
                except Exception:
                    peer.adjust_score(-20)
                    continue

                if msg.get("magic") != self.network_magic:
                    logger.warning(f"Peer {peer.peer_addr} sent invalid network magic: {msg.get('magic')}")
                    peer.adjust_score(-100)
                    break

                await self._process_msg(peer, msg)
                self._check_sync_timeouts(peer)
                if peer.banned:
                    self.banned_addrs.add(peer.peer_host)
                    break
        except Exception as e:
            self._sync_event("peer_loop_failed", peer, error=type(e).__name__,
                             reason=str(e)[:256])
            logger.warning("Peer %s loop terminated: %s: %s", peer.peer_addr,
                           type(e).__name__, str(e)[:256])
        finally:
            # A penalty raised from inside _process_msg must still ban; the
            # normal-return check above is skipped when the handler raises.
            if peer.banned:
                self.banned_addrs.add(peer.peer_host)
            if peer.peer_addr in self.peers:
                del self.peers[peer.peer_addr]
            try:
                peer.writer.close()
                await peer.writer.wait_closed()
            except Exception:
                pass
            logger.info(f"❌ Peer disconnected: {peer.peer_addr}")
            self._sync_event("disconnected", peer, pending=len(peer.ibd_pending),
                             outstanding=len(peer.requested_blocks))
            # An opt-in global request policy may have suppressed another
            # connection's duplicate while this connection owned the request.
            # Retry its retained queue after the owner closes, without dialing
            # new peers or creating a reconnection loop.
            for remaining in (list(self.peers.values()) if self.running else ()):
                try:
                    await self._pump_ibd_requests(remaining)
                except Exception as exc:
                    logger.warning("Cannot resume queued P2P requests for %s: %s",
                                   remaining.peer_addr, exc)
                    remaining.writer.close()

    async def _process_msg(self, peer: PeerConnection, msg: dict):
        m_type = msg.get("type")
        payload = msg.get("payload", {})

        if not peer.handshake_complete and m_type not in {"HANDSHAKE", "HANDSHAKE_ACK"}:
            peer.adjust_score(-100)
            peer.writer.close()
            return

        if m_type == "HANDSHAKE":
            if (
                payload.get("network") != self.network.name
                or payload.get("chain_id") != self.network.chain_id
                or payload.get("consensus_fingerprint") != self.network.consensus_fingerprint
                or payload.get("genesis_hash") != self.dag.genesis_hash
                or payload.get("version") != P2P_PROTOCOL_VERSION
            ):
                logger.warning(f"Peer {peer.peer_addr} network identity mismatch! Banning.")
                peer.adjust_score(-100)
                peer.writer.close()
                return

            peer.remote_blue_score = payload.get("blue_score", 0)
            peer.handshake_complete = True
            peer.tx_relay = payload.get("tx_relay") is True
            logger.info(f"✓ Peer {peer.peer_addr} handshake verified. Remote blue score: {peer.remote_blue_score}")
            
            # Reciprocate handshake ack
            local_tip = self.dag.blocks[self.dag.selected_tip]
            await peer.send_msg("HANDSHAKE_ACK", {
                "network": self.network.name,
                "chain_id": self.network.chain_id,
                "consensus_fingerprint": self.network.consensus_fingerprint,
                "genesis_hash": self.dag.genesis_hash,
                "blue_score": local_tip.blue_score,
                "version": P2P_PROTOCOL_VERSION,
                "tx_relay": self.transaction_acceptor is not None,
            })

            # Check if remote peer is ahead: trigger Initial Block Download (IBD)
            if peer.remote_blue_score > local_tip.blue_score:
                await self._begin_history_sync(peer)
            await self._resume_orphan_dependencies(peer)
            await self._announce_transaction_inventory(peer)

        elif m_type == "HANDSHAKE_ACK":
            if (
                payload.get("network") != self.network.name
                or payload.get("chain_id") != self.network.chain_id
                or payload.get("consensus_fingerprint") != self.network.consensus_fingerprint
                or payload.get("genesis_hash") != self.dag.genesis_hash
                or payload.get("version") != P2P_PROTOCOL_VERSION
            ):
                peer.adjust_score(-100)
                peer.writer.close()
                return
            peer.remote_blue_score = payload.get("blue_score", 0)
            peer.handshake_complete = True
            peer.tx_relay = payload.get("tx_relay") is True
            logger.info(f"✓ Peer {peer.peer_addr} acknowledged handshake.")

            # Trigger IBD if remote peer has higher blue score
            local_tip = self.dag.blocks[self.dag.selected_tip]
            if peer.remote_blue_score > local_tip.blue_score:
                await self._begin_history_sync(peer)
            await self._resume_orphan_dependencies(peer)
            await self._announce_transaction_inventory(peer)

        elif m_type in {'TX_INV','GET_TX','TX'}:
            if not peer.tx_relay or self.transaction_acceptor is None or self.transaction_getter is None:
                return
            now=time.monotonic()
            peer.tx_requested={h:deadline for h,deadline in peer.tx_requested.items() if deadline>now}
            if not isinstance(payload,dict):
                peer.adjust_score(-25);return
            if m_type=='TX_INV':
                if peer.ibd_pending or peer.ibd_waiting_page or peer.requested_blocks:return
                hashes=payload.get('txids')
                if (not isinstance(hashes,list) or not 1<=len(hashes)<=MAX_TX_INVENTORY
                        or any(not isinstance(h,str) or len(h)!=64 or any(c not in '0123456789abcdef' for c in h) for h in hashes)):
                    peer.adjust_score(-25);return
                peer.tx_inventory_tokens=min(128.0,peer.tx_inventory_tokens+2*(now-peer.tx_inventory_time))
                peer.tx_inventory_time=now
                if len(hashes)>peer.tx_inventory_tokens:return
                peer.tx_inventory_tokens-=len(hashes)
                for txid in dict.fromkeys(hashes):
                    if len(peer.tx_requested)>=MAX_TX_REQUESTS:break
                    if self.transaction_getter(txid) is None and txid not in peer.tx_requested:
                        peer.tx_requested[txid]=now+30
                        await peer.send_msg('GET_TX',{'txid':txid})
            elif m_type=='GET_TX':
                peer.tx_send_tokens=min(16.0,peer.tx_send_tokens+2*(now-peer.tx_send_time))
                peer.tx_send_time=now
                if peer.tx_send_tokens<1:return
                peer.tx_send_tokens-=1
                txid=payload.get('txid')
                if not isinstance(txid,str) or len(txid)!=64:
                    peer.adjust_score(-25);return
                tx=self.transaction_getter(txid)
                if tx is not None:
                    await asyncio.wait_for(peer.send_msg('TX',{'transaction':transaction_to_dict(tx)}),2)
            else:
                raw=payload.get('transaction')
                if not isinstance(raw,dict) or len(json.dumps(raw))>MAX_TX_BYTES:
                    peer.adjust_score(-25);return
                txid=raw.get('txid')
                if not isinstance(txid,str) or txid not in peer.tx_requested:
                    peer.adjust_score(-10);return
                peer.tx_requested.pop(txid,None)
                try:
                    if not isinstance(raw.get('inputs'),list) or not 1<=len(raw['inputs'])<=100 or not isinstance(raw.get('outputs'),list) or not 1<=len(raw['outputs'])<=100:
                        raise ValueError('Transaction input/output limit')
                    tx=transaction_from_dict(raw)
                    result=await self.transaction_acceptor(tx)
                    if result.get('accepted') and result.get('status')=='mempool':
                        await self.broadcast_transaction(tx.txid,exclude_peer=peer.peer_addr)
                except (ValueError,KeyError,TypeError,OverflowError):
                    peer.adjust_score(-20)

        elif m_type == "GET_BLOCKS":
            # Initial block download locator resolution
            # Search newest-to-oldest to find the most recent common ancestor
            locator = payload.get("locator", [])
            if (
                not isinstance(locator, list)
                or len(locator) > MAX_LOCATOR_HASHES
                or any(not isinstance(value, str) or len(value) != 64 for value in locator)
            ):
                peer.adjust_score(-25)
                return
            split_idx = 0
            chain = self.dag.virtual_selected_parent_chain
            positions = {block_hash: index for index, block_hash in enumerate(chain)}
            for h in reversed(locator):
                if h in positions:
                    split_idx = positions[h] + 1
                    break
            # Send up to 500 block hashes to catch up
            send_hashes = chain[split_idx:split_idx + MAX_INV_BLOCKS]
            # Empty pages must terminate a request too, otherwise a peer at
            # our tip cannot distinguish completion from a lost response.
            await peer.send_msg("INV", {
                "blocks": send_hashes,
                "more": split_idx + len(send_hashes) < len(chain),
            })

        elif m_type == "INV":
            hashes = payload.get("blocks", [])
            if (
                not isinstance(hashes, list)
                or len(hashes) > MAX_INV_BLOCKS
                or any(not isinstance(value, str) or len(value) != 64 for value in hashes)
            ):
                peer.adjust_score(-25)
                return
            # GET_BLOCKS responses explicitly carry `more`; one-block gossip
            # announcements do not. Keep far-ahead gossip out of historical
            # dependency resolution: otherwise a tip announcement can pull in
            # tens of thousands of descendants before the first page finishes.
            if "more" not in payload and (peer.ibd_pending or peer.ibd_waiting_page or peer.ibd_more):
                for h in hashes:
                    if h not in self.dag.blocks and h not in self._invalid_blocks:
                        if len(peer.deferred_gossip) >= MAX_INV_BLOCKS and h not in peer.deferred_gossip:
                            peer.deferred_gossip.pop(next(iter(peer.deferred_gossip)))
                            self._sync_event("gossip_hint_evicted", peer)
                        peer.deferred_gossip[h] = None
                self._sync_event("gossip_deferred", peer, count=len(hashes))
                return
            if "more" in payload:
                if not isinstance(payload["more"], bool) or (payload["more"] and not hashes):
                    raise ValueError("invalid history continuation marker")
                if payload["more"] and hashes[-1] == peer.ibd_cursor:
                    raise ValueError("history page cursor did not advance")
                if peer.ibd_pending:
                    raise ValueError("overlapping history inventory page")
                peer.ibd_waiting_page = False
                peer.ibd_page_deadline = None
                peer.ibd_more = payload.get("more") is True
                peer.ibd_cursor = hashes[-1] if hashes else peer.ibd_cursor
                peer.ibd_pending = {h for h in hashes if h not in self.dag.blocks}
                self._sync_event("history_page", peer, count=len(hashes), more=peer.ibd_more)
            for h in hashes:
                if (
                    h not in self.dag.blocks
                    and h not in self.orphan_pool
                    and h not in self._invalid_blocks
                    and h not in peer.requested_blocks
                ):
                    queue = peer.ibd_queue if "more" in payload else peer.parent_queue
                    if h not in queue:
                        if len(peer.ibd_queue) + len(peer.parent_queue) >= MAX_QUEUED_REQUESTS:
                            raise RuntimeError("P2P request queue capacity exceeded")
                        queue.append(h)
                elif h in self.orphan_pool:
                    self._queue_missing_roots(peer, h)
            await self._pump_ibd_requests(peer)
            if not peer.ibd_pending and peer.ibd_more:
                await self._request_next_ibd_batch(peer)
            await self._release_deferred_gossip(peer)

        elif m_type == "GET_BLOCK":
            h = payload.get("hash")
            if h in self.dag.blocks:
                b = self.dag.blocks[h]
                await peer.send_msg("BLOCK", {
                    "hash": b.hash,
                    "version": b.version,
                    "chain_id": b.chain_id,
                    "parents": b.parents,
                    "timestamp": b.timestamp,
                    "bits": b.bits,
                    "nonce": b.nonce,
                    "payload_hash": b.payload_hash.hex(),
                    "coinbase_output": [b.coinbase_output[0].hex(), b.coinbase_output[1].hex()],
                    "transactions": [transaction_to_dict(tx) for tx in b.transactions]
                })

        elif m_type == "BLOCK":
            h = payload.get("hash")
            if not isinstance(h, str) or len(h) != 64:
                raise ValueError("Peer block hash is not 32-byte hex")
            try:
                bytes.fromhex(h)
            except ValueError as exc:
                raise ValueError("Peer block hash is not 32-byte hex") from exc
            # The transport slot is free on receipt, but history progress is
            # committed ONLY once the block is admitted by normal consensus.
            peer.requested_blocks.discard(h)
            peer.request_deadlines.pop(h, None)
            peer.ibd_inflight.discard(h)
            self._sync_event("received", peer, h)
            if h in self._invalid_blocks:
                self._sync_event("known_invalid", peer, h)
                self._strike_permanent_invalid(peer)
                raise ValueError("Peer relayed a block already rejected as permanently invalid")
            if h not in self.dag.blocks:
                self._check_block_wire_format(payload)
                cb = payload.get("coinbase_output", ["00"*33, "00"*33])
                cb_tuple = (bytes.fromhex(cb[0]), bytes.fromhex(cb[1]))
                
                if payload.get("chain_id") != self.network.chain_id:
                    raise ValueError("Peer block chain_id mismatch")
                deserialized_txs = [transaction_from_dict(raw) for raw in payload.get("transactions", [])]

                blk = DAGBlock(
                    parents=payload["parents"],
                    timestamp=payload["timestamp"],
                    bits=payload["bits"],
                    nonce=payload["nonce"],
                    coinbase_output=cb_tuple,
                    transactions=deserialized_txs,
                    version=payload.get("version"),
                    payload_hash=bytes.fromhex(payload.get("payload_hash", "")),
                    chain_id=self.network.chain_id,
                )
                if blk.hash != h:
                    raise ValueError("Peer block hash does not match the serialized header")
                if blk.payload_hash != transaction_commitment(blk.transactions):
                    # The header commits to payload_hash, not to the list: a
                    # copy with other transactions under the same hash is a
                    # malformed message, never a verdict on the block (H2).
                    raise ValueError("Malformed block message: transactions do not match payload_hash")

                # Check if parents exist locally
                if any(p in self._invalid_blocks for p in blk.parents):
                    self._sync_event("child_of_invalid", peer, h)
                    self._strike_permanent_invalid(peer)
                    # Only a header with real proof of work may occupy the
                    # bounded cache; a free header must not evict entries.
                    try:
                        self._validate_orphan_header(blk)
                    except ValueError:
                        pass
                    else:
                        self._remember_invalid(h)
                    raise ValueError("Peer block descends from a permanently invalid block")
                missing_parents = [p for p in blk.parents if p not in self.dag.blocks]
                if missing_parents:
                    pooled = self.orphan_pool.get(h)
                    if pooled is not None and pooled.timestamp == blk.timestamp and [
                        transaction_to_dict(tx) for tx in pooled.transactions
                    ] == [transaction_to_dict(tx) for tx in blk.transactions]:
                        # The same copy again: nothing to check (review K1).
                        await self._complete_block_request(peer, h)
                        return
                    # Cheap context-free rules must pass before untrusted data
                    # can occupy the cache or trigger ancestor downloads. DAA,
                    # parent timestamps and ledger rules still run at admission.
                    self._validate_orphan_header(blk)
                    check_block_input_limit(blk.transactions)
                    # After the header's proof of work, which for an orphan is
                    # only checked against the network's minimum difficulty:
                    # canonical encoding, but no signature work here (review
                    # K1). Signatures are verified at admission, when the
                    # DAA has fixed the block's difficulty. A copy with a bad
                    # signature fails there and is dropped alone, keeping the
                    # orphans that wait for its hash.
                    for tx in blk.transactions:
                        try:
                            check_transaction_canonical(tx, verify_signatures=False)
                        except ValueError as exc:
                            raise ValueError(f"Malformed block message: transaction {exc}") from None
                    wire_size = len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
                    self._ensure_orphan_capacity(peer, h, wire_size)
                    # A peer can advertise the same unresolved child again.
                    # Remove its old reverse-index entries before replacing it.
                    self._drop_orphan(blk.hash)
                    self.orphan_pool[blk.hash] = blk
                    self._orphan_sources[blk.hash] = peer.peer_addr
                    self.orphan_sizes[blk.hash] = wire_size
                    self.orphan_bytes += wire_size
                    missing = set(missing_parents)
                    self.orphan_missing[blk.hash] = missing
                    for parent_hash in missing:
                        self.orphans_by_parent.setdefault(parent_hash, set()).add(blk.hash)
                    self._sync_event("orphan_wait", peer, h, missing=len(missing))
                    self._queue_missing_roots(peer, h)
                    await self._complete_block_request(peer, h)
                    return

                try:
                    added = self.block_acceptor(blk)
                    if not added and blk.hash not in self.dag.blocks:
                        raise RuntimeError("block admission returned false without known block")
                    if added:
                        self._sync_event("accepted", peer, h)
                        self._sync_log_count += 1
                        # Per-block INFO logging is surprisingly expensive at
                        # IBD rates.  Keep detailed records at DEBUG and emit a
                        # periodic operational progress line instead.
                        logger.debug(
                            "Synchronized BlockDAG block #%s (%s...) from %s",
                            blk.blue_score,
                            blk.hash[:16],
                            peer.peer_addr,
                        )
                        now = time.monotonic()
                        if now - self._sync_log_started >= 10.0:
                            elapsed = max(now - self._sync_log_started, 0.001)
                            logger.info(
                                "IBD progress: tip #%s, accepted %s blocks in %.1fs (%.1f blocks/s), %s orphans pending",
                                self.dag.blocks[self.dag.selected_tip].blue_score,
                                self._sync_log_count,
                                elapsed,
                                self._sync_log_count / elapsed,
                                len(self.orphan_pool),
                            )
                            self._sync_log_count = 0
                            self._sync_log_started = now
                        peer.adjust_score(1)  # Reward valid block propagation
                        await self.broadcast_block(blk.hash, exclude_peer=peer.peer_addr)
                except Exception as e:
                    self._sync_event("admission_failed", peer, h, error=type(e).__name__)
                    logger.warning("Block admission failed for %s: %s", h, e)
                    if is_permanently_invalid(e):
                        self._remember_invalid(h)
                        self._strike_permanent_invalid(peer)
                    elif isinstance(e, ValueError) and not str(e).startswith(TIP_DEPENDENT_PREFIXES):
                        peer.adjust_score(-15)
                    malleated_copy = isinstance(e, ValueError) and str(e).startswith(
                        "Block contains a non-canonical transaction")
                    if malleated_copy:
                        await self._requeue_after_malformed_copy(h, peer.peer_addr)
                    if isinstance(e, ValueError) and not is_permanently_invalid(e) and not malleated_copy:
                        # (A malleated copy says nothing about the honest
                        # block with this hash; keep its waiting children,
                        # internal review K2.)
                        # Pooled orphans waiting for this block would otherwise
                        # re-request it at every handshake (internal review H5).
                        for child in list(self.orphans_by_parent.get(h, ())):
                            self._drop_orphan_subtree(child)
                        self.orphans_by_parent.pop(h, None)
                    # Finality (tip-dependent) and local/internal failures
                    # carry no peer penalty.
                    raise RuntimeError(f"block admission failed: {h}") from e
                # Keep orphan failures out of the catch-all invalid-block
                # handler: storage failures must not disappear at DEBUG level.
                self._drop_orphan(blk.hash)
                await self._process_orphans(blk.hash)
            else:
                self._drop_orphan(h)
                await self._process_orphans(h)
            await self._complete_block_request(peer, h)

    async def _requeue_after_malformed_copy(self, block_hash: str, source_addr) -> None:
        """A malleated copy of ``block_hash`` was refused (reviews K2/L1).

        The peer that sent the copy is penalised. The hash itself may still be
        honest: if a peer listed it in its current history page, history sync
        waits for it, so it is requested again from such a peer (another one
        than the sender first). Peers that never advertised the hash are not
        asked, because a request they cannot answer times out and closes
        their connection. A hash that only arrived by gossip needs no
        re-request: the next child that arrives queues it as a missing parent.
        """
        source = self.peers.get(source_addr) if source_addr else None
        if source is not None:
            source.adjust_score(-20)
        if block_hash in self.dag.blocks or block_hash in self._invalid_blocks:
            return
        advertisers = [p for p in self.peers.values()
                       if p.handshake_complete and block_hash in p.ibd_pending]
        advertisers.sort(key=lambda p: p.peer_addr == source_addr)
        for peer in advertisers:
            if block_hash in peer.requested_blocks or block_hash in peer.parent_queue:
                return
            if len(peer.parent_queue) + len(peer.ibd_queue) >= MAX_QUEUED_REQUESTS:
                continue
            peer.parent_queue.insert(0, block_hash)
            try:
                await self._pump_ibd_requests(peer)
            except Exception as exc:
                # Never let a send failure interrupt orphan processing.
                logger.warning("Re-request of %s from %s failed: %s", block_hash, peer.peer_addr, exc)
            return

    def _drop_orphan_subtree(self, orphan_hash: str) -> None:
        """Drop one pooled orphan and every pooled orphan descending from it."""
        pending = [orphan_hash]
        while pending:
            current = pending.pop()
            self._drop_orphan(current)
            for child in list(self.orphans_by_parent.get(current, ())):
                if child in self.orphan_pool:
                    pending.append(child)
            self.orphans_by_parent.pop(current, None)

    def _check_block_wire_format(self, payload) -> None:
        """Exact wire encoding of a BLOCK message (internal review H2).

        The header hash commits to integer fields, to parents as bytes and to
        a fixed-width coinbase/payload commitment.  Accept only the one
        canonical encoding, so no field can be re-encoded under the same hash
        (string/float version, upper-case parent ids, 32+34 coinbase split,
        over-long payload_hash).  Raised before anything is cached or looked
        up; a malformed message is never a verdict on the block itself."""
        def hex_field(value, size):
            return (isinstance(value, str) and len(value) == 2 * size
                    and all(c in "0123456789abcdef" for c in value))

        def integer(value):
            return type(value) is int and value >= 0

        parents = payload.get("parents")
        if (not isinstance(parents, list) or not parents
                or len(parents) > self.network.max_parents
                or not all(hex_field(p, 32) for p in parents)):
            raise ValueError("Malformed block message: parents")
        if not (integer(payload.get("version")) and integer(payload.get("bits"))
                and integer(payload.get("nonce"))):
            raise ValueError("Malformed block message: integer fields")
        timestamp = payload.get("timestamp")
        if (type(timestamp) not in (int, float) or not timestamp >= 0
                or timestamp == float("inf")):
            raise ValueError("Malformed block message: timestamp")
        coinbase = payload.get("coinbase_output")
        if not (isinstance(coinbase, list) and len(coinbase) == 2
                and all(hex_field(point, 33) for point in coinbase)):
            raise ValueError("Malformed block message: coinbase_output")
        if not hex_field(payload.get("payload_hash"), 32):
            raise ValueError("Malformed block message: payload_hash")
        if not isinstance(payload.get("transactions", []), list):
            raise ValueError("Malformed block message: transactions")

    def _strike_permanent_invalid(self, peer) -> None:
        """Penalize a relay of a permanently invalid block; the second strike
        from the same host bans it, also across reconnects."""
        peer.adjust_score(PERMANENT_INVALID_PENALTY)
        host = peer.peer_host
        strikes = self._invalid_relay_strikes.pop(host, 0) + 1
        self._invalid_relay_strikes[host] = strikes
        while len(self._invalid_relay_strikes) > MAX_REMEMBERED_STRIKE_HOSTS:
            self._invalid_relay_strikes.popitem(last=False)
        if strikes >= PERMANENT_INVALID_STRIKES_TO_BAN:
            peer.banned = True

    def _remember_invalid(self, block_hash: str) -> None:
        """Remember a permanently invalid block and drop every pooled orphan
        descending from it (they passed the orphan PoW check and can never
        become valid), so none of them waits for, or re-requests, a parent
        that will never be admitted."""
        pending = [block_hash]
        while pending:
            current = pending.pop()
            self._invalid_blocks[current] = None
            self._invalid_blocks.move_to_end(current)
            for child in list(self.orphans_by_parent.get(current, ())):
                if child in self.orphan_pool:
                    self._drop_orphan(child)
                    pending.append(child)
            self.orphans_by_parent.pop(current, None)
        while len(self._invalid_blocks) > MAX_REMEMBERED_INVALID_BLOCKS:
            self._invalid_blocks.popitem(last=False)

    def _validate_orphan_header(self, block):
        if block.version != self.network.block_version:
            raise ValueError("Unsupported orphan block version")
        if not block.parents or len(block.parents) > self.network.max_parents or len(set(block.parents)) != len(block.parents):
            raise ValueError("Invalid orphan parent count")
        for parent in block.parents:
            if not isinstance(parent, str) or len(parent) != 64 or len(bytes.fromhex(parent)) != 32:
                raise ValueError("Invalid orphan parent hash")
        if any(len(point) != 33 or point[0] not in (2, 3) for point in block.coinbase_output):
            raise ValueError("Invalid orphan coinbase output")
        if len(block.payload_hash) != 32 or block.payload_hash != transaction_commitment(block.transactions):
            raise ValueError("Invalid orphan payload commitment")
        if timestamp_ms(block.timestamp) > timestamp_ms(time.time() + self.network.max_future_seconds):
            raise ValueError("Orphan block timestamp is too far in the future")
        if not hash_meets_target(bytes.fromhex(block.hash), block.bits, self.network.pow_limit_bits):
            raise ValueError("Orphan block proof of work does not meet target")

    def _ensure_orphan_capacity(self, peer, block_hash, wire_size):
        if self.orphan_bytes - self.orphan_sizes.get(block_hash, 0) + wire_size > MAX_ORPHAN_BYTES:
            self._sync_event("orphan_byte_capacity", peer, block_hash)
            raise RuntimeError("P2P orphan byte capacity exceeded")
        if block_hash not in self.orphan_pool and len(self.orphan_pool) >= MAX_ORPHANS:
            self._sync_event("orphan_capacity", peer, block_hash)
            raise RuntimeError("P2P orphan capacity exceeded")

    def _queue_missing_roots(self, peer, orphan_hash):
        """Walk cached ancestry iteratively; only request genuinely absent roots."""
        pending = [orphan_hash]
        seen = set()
        while pending:
            h = pending.pop()
            if h in seen or h in self.dag.blocks or h in self._invalid_blocks:
                continue
            seen.add(h)
            if h in self.orphan_pool:
                pending.extend(self.orphan_pool[h].parents)
            elif h not in peer.requested_blocks and h not in peer.parent_queue:
                if len(peer.parent_queue) + len(peer.ibd_queue) >= MAX_QUEUED_REQUESTS:
                    raise RuntimeError("P2P dependency queue capacity exceeded")
                peer.parent_queue.append(h)

    async def _begin_history_sync(self, peer):
        peer.ibd_waiting_page = True
        peer.ibd_page_deadline = time.monotonic() + BLOCK_REQUEST_TIMEOUT
        await peer.send_msg("GET_BLOCKS", {"locator": self._initial_block_locator()})

    async def _resume_orphan_dependencies(self, peer):
        # A new connection must recover dependencies cached before disconnect.
        # Admission via another path may also have made them ready meanwhile.
        for h in list(self.orphan_pool):
            block = self.orphan_pool.get(h)
            if block is None:
                continue
            for parent in block.parents:
                if parent in self.dag.blocks:
                    try:
                        await self._process_orphans(parent)
                    except Exception as exc:
                        # A retained orphan's own failure must never close the
                        # unrelated connection that triggered the retry (G1).
                        self._sync_event("orphan_retry_failed", peer, h, error=type(exc).__name__)
                        logger.warning("Retained orphan retry failed for %s: %s", h, exc)
            if h in self.orphan_pool:
                self._queue_missing_roots(peer, h)
        await self._pump_ibd_requests(peer)

    async def _release_deferred_gossip(self, peer):
        if peer.ibd_pending or peer.ibd_waiting_page or peer.ibd_more:
            return
        for h in list(peer.deferred_gossip):
            if (h not in self.dag.blocks and h not in self._invalid_blocks
                    and h not in peer.parent_queue and h not in peer.requested_blocks):
                if len(peer.parent_queue) + len(peer.ibd_queue) >= MAX_QUEUED_REQUESTS:
                    break
                if h in self.orphan_pool:
                    self._queue_missing_roots(peer, h)
                else:
                    peer.parent_queue.append(h)
            peer.deferred_gossip.pop(h, None)
        await self._pump_ibd_requests(peer)

    async def _request_block(self, peer: PeerConnection, block_hash: str) -> bool:
        """Request a block at most once until its response is received."""
        if block_hash in self.dag.blocks or block_hash in peer.requested_blocks:
            return False
        peer.requested_blocks.add(block_hash)
        peer.request_deadlines[block_hash] = time.monotonic() + BLOCK_REQUEST_TIMEOUT
        self._sync_event("requested", peer, block_hash)
        await peer.send_msg("GET_BLOCK", {"hash": block_hash})
        return True

    async def _pump_ibd_requests(self, peer: PeerConnection) -> None:
        """Keep a bounded selected-chain request window in flight.

        A full 500-request burst places missing merge-parent responses behind
        hundreds of children and can saturate the serving node's event loop.
        The small window lets parent requests interleave promptly.
        """
        while (peer.parent_queue or peer.ibd_queue) and len(peer.requested_blocks) < IBD_REQUEST_WINDOW:
            queue = peer.parent_queue if peer.parent_queue else peer.ibd_queue
            block_hash = queue.pop(0)
            if block_hash in self.dag.blocks or block_hash in self._invalid_blocks:
                peer.ibd_pending.discard(block_hash)
                continue
            if block_hash in self.orphan_pool:
                self._queue_missing_roots(peer, block_hash)
                continue
            if await self._request_block(peer, block_hash):
                peer.ibd_inflight.add(block_hash)
            elif block_hash not in self.dag.blocks and block_hash not in peer.requested_blocks:
                # A shared limiter/deduplicator can defer, rather than send, a
                # request. Do not lose its only scheduling entry or spin here.
                queue.append(block_hash)
                break

    async def _complete_block_request(self, peer: PeerConnection, block_hash: str) -> None:
        peer.requested_blocks.discard(block_hash)
        peer.request_deadlines.pop(block_hash, None)
        peer.ibd_inflight.discard(block_hash)
        # Another peer may have supplied a shared ancestor; wake every affected
        # page, not just the connection that happened to deliver the parent.
        for candidate in {id(p): p for p in [peer, *self.peers.values()]}.values():
            # Iterate the bounded page, never the hundreds-of-thousands-entry DAG.
            candidate.ibd_pending = {h for h in candidate.ibd_pending if h not in self.dag.blocks}
            for known in list(candidate.requested_blocks):
                if known in self.dag.blocks:
                    candidate.requested_blocks.discard(known)
                    candidate.request_deadlines.pop(known, None)
                    candidate.ibd_inflight.discard(known)
            await self._pump_ibd_requests(candidate)
            if not candidate.ibd_pending and candidate.ibd_more:
                await self._request_next_ibd_batch(candidate)
            await self._release_deferred_gossip(candidate)

    async def _request_next_ibd_batch(self, peer: PeerConnection) -> None:
        """Continue IBD only after every advertised block was admitted."""
        peer.ibd_more = False
        peer.ibd_waiting_page = True
        peer.ibd_page_deadline = time.monotonic() + BLOCK_REQUEST_TIMEOUT
        self._sync_event("next_page", peer, peer.ibd_cursor)
        peer.ibd_queue.clear()
        peer.ibd_inflight.clear()
        # Cursor advances only after every advertised block is admitted.
        locator = [peer.ibd_cursor] if peer.ibd_cursor else list(self.dag.virtual_selected_parent_chain[-10:])
        await peer.send_msg("GET_BLOCKS", {"locator": locator})

    def _drop_orphan(self, orphan_hash: str) -> Optional[DAGBlock]:
        """Remove one orphan and every reverse-index reference to it."""
        orphan = self.orphan_pool.pop(orphan_hash, None)
        self._orphan_sources.pop(orphan_hash, None)
        self.orphan_bytes -= self.orphan_sizes.pop(orphan_hash, 0)
        for parent_hash in self.orphan_missing.pop(orphan_hash, set()):
            waiting = self.orphans_by_parent.get(parent_hash)
            if waiting is None:
                continue
            waiting.discard(orphan_hash)
            if not waiting:
                self.orphans_by_parent.pop(parent_hash, None)
        return orphan

    async def _process_orphans(self, newly_added_hash: str):
        """Resolve only orphans affected by a newly accepted parent.

        Accepted orphans are queued as parents themselves, so an arbitrarily
        deep out-of-order subtree is drained without repeatedly walking the
        unrelated orphan pool.
        """
        ready_parents = [newly_added_hash]
        while ready_parents:
            parent_hash = ready_parents.pop()
            dependent_hashes = list(self.orphans_by_parent.get(parent_hash, set()))
            for orphan_hash in dependent_hashes:
                missing = self.orphan_missing.get(orphan_hash)
                if missing is None:
                    continue
                waiting = self.orphans_by_parent.get(parent_hash)
                if waiting is not None:
                    waiting.discard(orphan_hash)
                    if not waiting:
                        self.orphans_by_parent.pop(parent_hash, None)
                missing.discard(parent_hash)
                if missing:
                    continue
                orphan_blk = self.orphan_pool.get(orphan_hash)
                if orphan_blk is None:
                    continue
                origin = self._orphan_sources.get(orphan_hash)
                try:
                    added = self.block_acceptor(orphan_blk)
                    if not added and orphan_hash not in self.dag.blocks:
                        raise RuntimeError("orphan admission returned false")
                    self._drop_orphan(orphan_hash)
                    self._sync_event("orphan_accepted", block_hash=orphan_hash)
                    if added:
                        logger.debug(
                            "Resolved orphan block #%s (%s...)",
                            orphan_blk.blue_score,
                            orphan_hash[:16],
                        )
                        await self.broadcast_block(orphan_blk.hash, exclude_peer=origin)
                    ready_parents.append(orphan_blk.hash)
                except Exception as e:
                    if is_permanently_invalid(e):
                        # Never retry a block that can never become valid.
                        self._drop_orphan(orphan_hash)
                        self._remember_invalid(orphan_hash)
                        self._sync_event("orphan_permanently_invalid", block_hash=orphan_hash)
                        logger.warning("Orphan %s is permanently invalid: %s", orphan_hash, e)
                        continue
                    if isinstance(e, ValueError) and str(e).startswith(
                            "Block contains a non-canonical transaction"):
                        # A malleated copy of this hash (review K1/K2): drop
                        # it alone; its waiting children stay pooled and the
                        # honest copy can still be fetched.
                        self._drop_orphan(orphan_hash)
                        self._sync_event("orphan_dropped_malformed", block_hash=orphan_hash)
                        logger.warning("Orphan copy %s dropped: %s", orphan_hash, e)
                        await self._requeue_after_malformed_copy(orphan_hash, origin)
                        continue
                    if isinstance(e, ValueError):
                        # Invalid now (e.g. finality, future timestamp, ledger
                        # rules) but not provably forever: drop it and its
                        # pooled descendants without remembering them.  A
                        # re-pooled orphan would be retried, and fail, at every
                        # later handshake (G1).  Normal sync can fetch it again.
                        self._drop_orphan_subtree(orphan_hash)
                        self._sync_event("orphan_dropped_invalid", block_hash=orphan_hash,
                                         error=type(e).__name__)
                        logger.warning("Orphan %s dropped: %s", orphan_hash, e)
                        continue
                    # Local/internal failure: preserve data and reverse indexes
                    # for an explicit retry after reconnect. Do not misreport
                    # receipt as acceptance.
                    self.orphan_missing[orphan_hash] = set(orphan_blk.parents)
                    for p in orphan_blk.parents:
                        self.orphans_by_parent.setdefault(p, set()).add(orphan_hash)
                    self._sync_event("orphan_admission_failed", block_hash=orphan_hash,
                                     error=type(e).__name__)
                    logger.warning("Orphan admission failed for %s: %s", orphan_hash, e)
                    raise RuntimeError(f"orphan admission failed: {orphan_hash}") from e

    def get_peers_info(self) -> List[dict]:
        """Return operational snapshot of connected P2P peers"""
        info = []
        for addr, peer in list(self.peers.items()):
            info.append({
                "address": addr,
                "remote_blue_score": peer.remote_blue_score,
                "score": peer.score,
                "connected_seconds": round(time.time() - peer.connected_at, 1),
                "handshake_complete": peer.handshake_complete,
                "sync": {"pending_admission": len(peer.ibd_pending),
                          "outstanding": len(peer.requested_blocks),
                          "queued": len(peer.parent_queue) + len(peer.ibd_queue),
                          "deferred_gossip": len(peer.deferred_gossip),
                          "waiting_page": peer.ibd_waiting_page}
            })
        return info

    async def broadcast_block(self, block_hash: str, exclude_peer=None):
        for peer in list(self.peers.values()):
            if peer.handshake_complete and peer.peer_addr != exclude_peer:
                try:
                    await peer.send_msg("INV", {"blocks": [block_hash]})
                except Exception:
                    pass

    async def _announce_transaction_inventory(self, peer):
        if not peer.handshake_complete or not peer.tx_relay or self.transaction_inventory is None:return
        hashes=list(self.transaction_inventory())[:1000]
        if not hashes:return
        start=peer.tx_inventory_cursor%len(hashes)
        ordered=hashes[start:]+hashes[:start]
        batch=ordered[:MAX_TX_REQUESTS]
        peer.tx_inventory_cursor=(start+len(batch))%len(hashes)
        try:await asyncio.wait_for(peer.send_msg('TX_INV',{'txids':batch}),2)
        except Exception:pass

    async def _transaction_inventory_loop(self):
        while self.running:
            await asyncio.sleep(15)
            await asyncio.gather(*(self._announce_transaction_inventory(peer) for peer in list(self.peers.values())))

    async def broadcast_transaction(self, txid, exclude_peer=None):
        if not isinstance(txid,str) or len(txid)!=64:return 0
        async def announce(peer):
            try:
                await asyncio.wait_for(peer.send_msg('TX_INV',{'txids':[txid]}),2)
                return 1
            except Exception:return 0
        peers=[p for p in list(self.peers.values()) if p.handshake_complete and p.tx_relay and p.peer_addr!=exclude_peer and not p.banned]
        return sum(await asyncio.gather(*(announce(peer) for peer in peers))) if peers else 0

    async def stop(self):
        self.running = False
        for t in self._tasks:
            t.cancel()
        for p in list(self.peers.values()):
            try:
                p.writer.close()
                await p.writer.wait_closed()
            except Exception:
                pass
        if self.server:
            self.server.close()
            await self.server.wait_closed()
