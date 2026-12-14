"""
BTC-K Minimal Consensus UTXO Set & Double-Spend Defense Engine (P0-06)
---------------------------------------------------------------------
Maintains the unspent transaction output (UTXO) state of the BTC-K BlockDAG:
1. Outpoint mapping: (txid, vout) -> UTXOEntry.
2. Strict double-spend prevention: inputs must exist in UTXO set and cannot be spent twice.
3. Cryptographic signature verification: spend authorization using Schnorr signatures.
4. Value conservation: Sum(Inputs) >= Sum(Outputs) + Fee.
5. Coinbase Maturity rule: Coinbase outputs require 120 block confirmations before spending.
6. Reversible state modifications to support BlockDAG reorganizations.
"""

from typing import Dict, List, Tuple, Optional, Set, Any
from dataclasses import dataclass, field
import hashlib
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from privacy.wallet_engine import (
    schnorr_verify,
    check_transaction_canonical,
    TxInput,
    TxOutput,
    StealthTransaction,
    sha256
)
from tokenomics.emission_schedule import get_regular_coinbase_maturity_blocks
from collections.abc import MutableMapping

_UNDO_ABSENT = object()


class UTXODelta(MutableMapping):
    """Stage only touched outpoints; ordinary transfers never copy history."""

    def __init__(self, base):
        self.base = base
        self.updates = {}
        self.removed = set()

    def __getitem__(self, key):
        if key in self.removed:
            raise KeyError(key)
        if key in self.updates:
            return self.updates[key]
        return self.base[key]

    def __setitem__(self, key, value):
        self.removed.discard(key)
        self.updates[key] = value

    def __delitem__(self, key):
        self[key]
        self.updates.pop(key, None)
        self.removed.add(key)

    def __iter__(self):
        for key in self.base:
            if key not in self.removed and key not in self.updates:
                yield key
        yield from self.updates

    def __len__(self):
        return sum(1 for _ in self)

    def fork(self):
        candidate = type(self)(self.base)
        candidate.updates = self.updates.copy()
        candidate.removed = self.removed.copy()
        return candidate

    def jackpot_items(self):
        """Read pool inputs from the derived base index and staged changes."""
        indexed = getattr(self.base, 'jackpot_items', None)
        entries = indexed() if indexed is not None else (
            (key, entry) for key, entry in self.base.items()
            if entry.kind == 'jackpot_pool'
        )
        for key, entry in entries:
            if key not in self.removed and key not in self.updates:
                yield key, entry
        for key, entry in self.updates.items():
            if entry.kind == 'jackpot_pool':
                yield key, entry

    def commit(self):
        before = {key: self.base.get(key, _UNDO_ABSENT)
                  for key in self.removed | self.updates.keys()}
        try:
            for key in self.removed:
                self.base.pop(key, None)
            for key, value in self.updates.items():
                self.base[key] = value
        except BaseException:
            for key, value in before.items():
                if value is _UNDO_ABSENT:
                    self.base.pop(key, None)
                else:
                    self.base[key] = value
            raise


class UndoMapping(MutableMapping):
    """Record only first writes; undo values are replaced, never mutated."""

    def __init__(self, base):
        self.base = base
        self.before = {}

    def __getitem__(self, key):
        return self.base[key]

    def __iter__(self):
        return iter(self.base)

    def __len__(self):
        return len(self.base)

    def remember(self, key):
        if key not in self.before:
            self.before[key] = self.base.get(key, _UNDO_ABSENT)

    def __setitem__(self, key, value):
        self.remember(key)
        self.base[key] = value

    def __delitem__(self, key):
        if key not in self.base:
            raise KeyError(key)
        self.remember(key)
        del self.base[key]

    def rollback(self):
        for key, value in self.before.items():
            if value is _UNDO_ABSENT:
                self.base.pop(key, None)
            else:
                self.base[key] = value

COINBASE_MATURITY_CONFIRMATIONS = 7200

@dataclass(slots=True)
class UTXOEntry:
    amount_satk: int
    P_onetime_hex: str
    R_ephem_hex: str
    block_height: int
    is_coinbase: bool = False
    timelock_until_height: int = 0
    kind: str = "standard"


class TrackedUTXODict(dict):
    """Dictionary with O(1) value-conservation totals.

    Consensus code and tests intentionally expose the UTXO mapping. Keeping
    accounting in the mapping itself means direct fixture/import assignments
    cannot silently bypass the cached totals.
    """

    def __init__(self, values=()):
        super().__init__()
        self._undo_journal = None
        self._snapshot_observer = None
        self.total_satk = 0
        self.kind_totals: Dict[str, int] = {}
        # Derived from the mapping on import; never persisted or consensus data.
        # Entries are replaced on mutation, as required by the cached totals.
        self._jackpot_outpoints = set()
        self.update(values)

    def _add_entry(self, entry: UTXOEntry, sign: int) -> None:
        amount = int(entry.amount_satk) * sign
        self.total_satk += amount
        self.kind_totals[entry.kind] = self.kind_totals.get(entry.kind, 0) + amount
        if self.kind_totals[entry.kind] == 0:
            self.kind_totals.pop(entry.kind, None)

    def __setitem__(self, key, value) -> None:
        self._remember(key)
        previous = self.get(key)
        if previous is not None:
            self._add_entry(previous, -1)
        super().__setitem__(key, value)
        self._add_entry(value, 1)
        self._jackpot_outpoints.discard(key)
        if value.kind == 'jackpot_pool':
            self._jackpot_outpoints.add(key)

    def __delitem__(self, key) -> None:
        if key not in self:
            raise KeyError(key)
        self._remember(key)
        self._add_entry(self[key], -1)
        super().__delitem__(key)
        self._jackpot_outpoints.discard(key)

    def jackpot_items(self):
        for key in self._jackpot_outpoints:
            yield key, self[key]

    def setdefault(self, key, default=None):
        if key in self:
            return self[key]
        self[key] = default
        return default

    def popitem(self):
        if not self:
            raise KeyError('popitem(): dictionary is empty')
        key = next(reversed(self))
        return key, self.pop(key)

    def __ior__(self, values):
        self.update(values)
        return self

    def __copy__(self):
        return type(self)(self)

    def __deepcopy__(self, memo):
        from copy import deepcopy
        result = type(self)()
        memo[id(self)] = result
        for key, value in self.items():
            result[deepcopy(key, memo)] = deepcopy(value, memo)
        return result

    def pop(self, key, *default):
        if key not in self:
            if default:
                return default[0]
            raise KeyError(key)
        value = self[key]
        del self[key]
        return value

    def update(self, values=(), **kwargs) -> None:
        source = dict(values, **kwargs)
        for key, value in source.items():
            self[key] = value

    def clear(self) -> None:
        if self._undo_journal is not None or self._snapshot_observer is not None:
            for key in list(self):
                del self[key]
            return
        super().clear()
        self.total_satk = 0
        self.kind_totals.clear()
        self._jackpot_outpoints.clear()

    def _remember(self, key):
        observer = self._snapshot_observer
        if observer is not None:
            try:
                observer(key, self.get(key))
            except Exception:
                # An auxiliary wallet snapshot must never reject a valid block.
                # Its reader checks observer identity and refuses the snapshot.
                self._snapshot_observer = None
        journal = self._undo_journal
        if journal is not None and key not in journal:
            journal[key] = self.get(key, _UNDO_ABSENT)

    def begin_undo(self):
        if self._undo_journal is not None:
            raise RuntimeError('nested UTXO undo transaction')
        self._undo_journal = {}

    def finish_undo(self, *, rollback=False):
        journal = self._undo_journal
        if journal is None:
            raise RuntimeError('UTXO undo transaction missing')
        self._undo_journal = None
        if rollback:
            for key, value in journal.items():
                if value is _UNDO_ABSENT:
                    self.pop(key, None)
                else:
                    self[key] = value

class UTXOSet:
    """
    Consensus UTXO Set tracking all spendable outputs across the BlockDAG.
    """
    def __init__(self):
        # Outpoint (txid, vout) -> UTXOEntry
        self._utxos = TrackedUTXODict()
        # Block hash -> list of (spent_outpoint, UTXOEntry) for rollbacks
        self._block_spent_undo: Dict[str, List[Tuple[Tuple[str, int], UTXOEntry]]] = {}
        # Block hash -> list of created outpoints for rollbacks
        self._block_created_undo: Dict[str, List[Tuple[str, int]]] = {}
        self._block_fees: Dict[str, int] = {}
        self._block_accepted_txids: Dict[str, List[str]] = {}
        self._rollback_state = None

    def begin_rollback(self):
        if self._rollback_state is not None:
            raise RuntimeError('nested UTXO rollback transaction')
        names = ('_block_spent_undo', '_block_created_undo', '_block_fees', '_block_accepted_txids')
        wrappers = {name: UndoMapping(getattr(self, name)) for name in names}
        original = self.utxos
        original.begin_undo()
        self._rollback_state = original, wrappers
        for name, wrapper in wrappers.items():
            setattr(self, name, wrapper)

    def finish_rollback(self, *, rollback=False):
        if self._rollback_state is None:
            raise RuntimeError('UTXO rollback transaction missing')
        original, wrappers = self._rollback_state
        original.finish_undo(rollback=rollback)
        if rollback:
            # A nonempty block can replace utxos with a new overlay. Discard
            # that overlay and restore the journaled original in that case too.
            self._utxos = original
        for name, wrapper in wrappers.items():
            if rollback:
                wrapper.rollback()
                setattr(self, name, wrapper.base)
            elif getattr(self, name) is wrapper:
                setattr(self, name, wrapper.base)
        self._rollback_state = None

    @property
    def utxos(self) -> TrackedUTXODict:
        return self._utxos

    @utxos.setter
    def utxos(self, values) -> None:
        self._utxos = values if isinstance(values, TrackedUTXODict) else TrackedUTXODict(values)

    def get_utxo(self, txid: str, vout: int) -> Optional[UTXOEntry]:
        return self.utxos.get((txid, vout))

    def has_utxo(self, txid: str, vout: int) -> bool:
        return (txid, vout) in self.utxos

    def compute_tx_sighash(self, tx: StealthTransaction) -> bytes:
        """Deterministic transaction digest for signing and verification"""
        return tx.compute_sighash()

    def validate_transaction(
        self,
        tx: StealthTransaction,
        current_height: int,
        utxos: Optional[Dict[Tuple[str, int], UTXOEntry]] = None,
    ) -> Tuple[bool, str, int]:
        """
        Validates a transaction against current UTXO set.
        Returns (is_valid, error_msg, fee_satk).
        """
        view = self.utxos if utxos is None else utxos
        try:
            check_transaction_canonical(tx, verify_signatures=False)
        except ValueError as exc:
            return False, str(exc), 0
        if not tx.inputs:
            return False, "Transaction has no inputs", 0
        if not tx.outputs:
            return False, "Transaction has no outputs", 0

        total_in = 0
        seen_inputs: Set[Tuple[str, int]] = set()

        for inp in tx.inputs:
            outpoint = (inp.prev_txid, inp.prev_vout)
            if outpoint in seen_inputs:
                return False, f"Duplicate input in transaction: {outpoint}", 0
            seen_inputs.add(outpoint)

            utxo = view.get(outpoint)
            if not utxo:
                return False, f"Referenced UTXO does not exist or already spent: {outpoint}", 0
            if utxo.kind == "jackpot_pool":
                return False, f"Protocol jackpot output cannot be spent by a transaction: {outpoint}", 0

            # Streaming timelock enforcement (Combo jackpot tranches)
            if utxo.timelock_until_height > 0:
                if current_height < utxo.timelock_until_height:
                    return False, f"Output timelocked until height {utxo.timelock_until_height}, current height {current_height}", 0
            elif utxo.is_coinbase:
                # Progressive Regular Coinbase maturity enforcement
                req_maturity = get_regular_coinbase_maturity_blocks(utxo.block_height)
                confirmations = current_height - utxo.block_height
                if confirmations < req_maturity:
                    return False, f"Coinbase maturity violation: {confirmations} / {req_maturity} confirmations", 0

            # The input's committed key must be the spent output's key, so the
            # context-free signature check (check_transaction_canonical) and
            # this ledger check always agree (internal review J1).
            if inp.P_onetime_hex != utxo.P_onetime_hex:
                return False, f"Input key does not match UTXO key: {outpoint}", 0

            # Verify input amount matches UTXO
            if inp.amount_satk != utxo.amount_satk:
                return False, f"Input amount {inp.amount_satk} does not match UTXO amount {utxo.amount_satk}", 0

            # Cryptographic signature verification
            if not inp.signature_hex:
                return False, "Missing signature on input", 0

            sighash = self.compute_tx_sighash(tx)
            try:
                pub_bytes = bytes.fromhex(utxo.P_onetime_hex)
                sig_bytes = bytes.fromhex(inp.signature_hex)
                if not schnorr_verify(pub_bytes, sighash, sig_bytes):
                    return False, f"Invalid Schnorr signature for input {outpoint}", 0
            except Exception as e:
                return False, f"Malformed signature or public key on input {outpoint}: {e}", 0

            total_in += utxo.amount_satk

        total_out = 0
        for out in tx.outputs:
            if out.amount_satk <= 0:
                return False, f"Output amount must be positive, got {out.amount_satk}", 0
            total_out += out.amount_satk

        if total_in < total_out:
            return False, f"Value conservation violated: inputs ({total_in}) < outputs ({total_out})", 0

        fee_satk = total_in - total_out
        return True, "", fee_satk

    def preview_block_fees(
        self,
        transactions: List[StealthTransaction],
        block_height: int,
        allow_transaction_skips: bool = False,
    ) -> int:
        """Validate a block transaction sequence without mutating consensus state."""
        # Mining-only blocks have exactly zero transaction fees. Do not copy
        # the lifetime UTXO map just to iterate an empty transaction sequence.
        # Nonempty/other input types retain the existing validation path.
        if isinstance(transactions, (list, tuple)) and not transactions:
            return 0
        overlay = UTXODelta(self.utxos)
        total_fees_sats = 0
        for tx in transactions:
            valid, error, fee_sats = self.validate_transaction(tx, block_height, overlay)
            if not valid:
                if allow_transaction_skips:
                    continue
                raise ValueError(f"invalid transaction {tx.txid}: {error}")
            candidate = overlay.fork()
            for tx_input in tx.inputs:
                candidate.pop((tx_input.prev_txid, tx_input.prev_vout))
            duplicate = False
            for index, output in enumerate(tx.outputs):
                outpoint = (tx.txid, index)
                if not tx.txid or outpoint in candidate:
                    duplicate = True
                    break
                candidate[outpoint] = UTXOEntry(
                    amount_satk=output.amount_satk,
                    P_onetime_hex=output.P_onetime_hex,
                    R_ephem_hex=output.R_ephem_hex,
                    block_height=block_height,
                )
            if duplicate:
                if allow_transaction_skips:
                    continue
                raise ValueError(f"Duplicate or empty transaction outpoint in {tx.txid}")
            overlay = candidate
            total_fees_sats += fee_sats
        return total_fees_sats

    def apply_block(
        self,
        block_hash: str,
        block_height: int,
        coinbase_output: Tuple[bytes, bytes],
        reward_sats: int,
        transactions: List[StealthTransaction],
        vesting_outputs: Optional[List[Dict[str, Any]]] = None,
        eco_output: Optional[Tuple[int, bytes, bytes]] = None,
        pool_deposit_sats: int = 0,
        pool_payout_sats: int = 0,
        expected_miner_fee_sats: Optional[int] = None,
        fee_pool_deposit_sats: int = 0,
        allow_transaction_skips: bool = False,
    ) -> Tuple[bool, str]:
        """
        Applies a block's coinbase output and transactions to the UTXO set atomically.
        """
        if block_hash in self._block_spent_undo or block_hash in self._block_created_undo:
            return False, f"Block {block_hash} was already applied"

        spent_undo: List[Tuple[Tuple[str, int], UTXOEntry]] = []
        created_undo: List[Tuple[str, int]] = []

        # Empty mining blocks dominate the live chain. They only append the
        # bounded protocol outputs below, so copying the complete accumulated
        # UTXO map before every block is unnecessary. Validate all additions
        # first and commit them together while preserving the same undo data.
        if not transactions and pool_payout_sats == 0 and not vesting_outputs:
            additions: Dict[Tuple[str, int], UTXOEntry] = {}

            def stage(outpoint, entry):
                if outpoint in self.utxos or outpoint in additions:
                    return False
                additions[outpoint] = entry
                created_undo.append(outpoint)
                return True

            if reward_sats > 0:
                cb_outpoint = (f"cb_{block_hash}", 0)
                if not stage(cb_outpoint, UTXOEntry(
                    amount_satk=reward_sats,
                    P_onetime_hex=coinbase_output[1].hex(),
                    R_ephem_hex=coinbase_output[0].hex(),
                    block_height=block_height,
                    is_coinbase=True,
                    kind="miner",
                )):
                    return False, f"Duplicate coinbase outpoint: {cb_outpoint}"
            if eco_output and eco_output[0] > 0:
                eco_amount, eco_r, eco_p = eco_output
                eco_outpoint = (f"eco_{block_hash}", 0)
                if not stage(eco_outpoint, UTXOEntry(
                    amount_satk=eco_amount,
                    P_onetime_hex=eco_p.hex(),
                    R_ephem_hex=eco_r.hex(),
                    block_height=block_height,
                    is_coinbase=True,
                    kind="eco",
                )):
                    return False, f"Duplicate ecosystem outpoint: {eco_outpoint}"
            if pool_deposit_sats < 0:
                return False, "Jackpot pool amounts cannot be negative"
            if pool_deposit_sats > 0:
                pool_outpoint = (f"pool_{block_hash}", 0)
                if not stage(pool_outpoint, UTXOEntry(
                    amount_satk=pool_deposit_sats,
                    P_onetime_hex="",
                    R_ephem_hex="",
                    block_height=block_height,
                    is_coinbase=True,
                    kind="jackpot_pool",
                )):
                    return False, f"Duplicate jackpot pool outpoint: {pool_outpoint}"

            self.utxos.update(additions)
            self._block_spent_undo[block_hash] = []
            self._block_created_undo[block_hash] = created_undo
            self._block_fees[block_hash] = 0
            self._block_accepted_txids[block_hash] = []
            return True, "Block applied successfully"

        overlay = UTXODelta(self.utxos)
        total_fees_sats = 0
        accepted_txids: List[str] = []

        # Validate and stage against an overlay. This catches cross-transaction
        # double spends and guarantees the live map is untouched on failure.
        for tx in transactions:
            valid, err, fee_sats = self.validate_transaction(tx, block_height, overlay)
            if not valid:
                if allow_transaction_skips:
                    continue
                return False, f"Block rejected due to invalid transaction {tx.txid}: {err}"
            tx_overlay = overlay.fork()
            tx_spent: List[Tuple[Tuple[str, int], UTXOEntry]] = []
            tx_created: List[Tuple[str, int]] = []
            for inp in tx.inputs:
                outpoint = (inp.prev_txid, inp.prev_vout)
                utxo = tx_overlay.pop(outpoint)
                tx_spent.append((outpoint, utxo))

            for vout_idx, out in enumerate(tx.outputs):
                outpoint = (tx.txid, vout_idx)
                if not tx.txid or outpoint in tx_overlay:
                    if allow_transaction_skips:
                        tx_overlay = None
                        break
                    return False, f"Duplicate or empty transaction outpoint: {outpoint}"
                entry = UTXOEntry(
                    amount_satk=out.amount_satk,
                    P_onetime_hex=out.P_onetime_hex,
                    R_ephem_hex=out.R_ephem_hex,
                    block_height=block_height,
                    is_coinbase=False,
                    kind="standard",
                )
                tx_overlay[outpoint] = entry
                tx_created.append(outpoint)
            if tx_overlay is None:
                continue
            overlay = tx_overlay
            spent_undo.extend(tx_spent)
            created_undo.extend(tx_created)
            total_fees_sats += fee_sats
            accepted_txids.append(tx.txid)

        # 3. Add Coinbase UTXO (if reward > 0)
        if expected_miner_fee_sats is None:
            expected_miner_fee_sats = total_fees_sats
        if expected_miner_fee_sats < 0 or fee_pool_deposit_sats < 0:
            return False, "Fee split amounts cannot be negative"
        if expected_miner_fee_sats + fee_pool_deposit_sats != total_fees_sats:
            return False, "Consensus fee split does not equal validated transaction fees"
        miner_payout_sats = reward_sats + expected_miner_fee_sats
        if miner_payout_sats > 0:
            cb_outpoint = (f"cb_{block_hash}", 0)
            if cb_outpoint in overlay:
                return False, f"Duplicate coinbase outpoint: {cb_outpoint}"
            cb_entry = UTXOEntry(
                amount_satk=miner_payout_sats,
                P_onetime_hex=coinbase_output[1].hex(),
                R_ephem_hex=coinbase_output[0].hex(),
                block_height=block_height,
                is_coinbase=True,
                kind="miner",
            )
            overlay[cb_outpoint] = cb_entry
            created_undo.append(cb_outpoint)

        # Explicit ecosystem reserve output.
        if eco_output and eco_output[0] > 0:
            eco_amount, eco_r, eco_p = eco_output
            eco_outpoint = (f"eco_{block_hash}", 0)
            if eco_outpoint in overlay:
                return False, f"Duplicate ecosystem outpoint: {eco_outpoint}"
            overlay[eco_outpoint] = UTXOEntry(
                amount_satk=eco_amount,
                P_onetime_hex=eco_p.hex(),
                R_ephem_hex=eco_r.hex(),
                block_height=block_height,
                is_coinbase=True,
                kind="eco",
            )
            created_undo.append(eco_outpoint)

        # Explicit jackpot reserve output. It is protocol-controlled and cannot
        # be spent by a normal signed transaction.
        if pool_deposit_sats < 0 or pool_payout_sats < 0:
            return False, "Jackpot pool amounts cannot be negative"
        if pool_deposit_sats > 0:
            pool_outpoint = (f"pool_{block_hash}", 0)
            if pool_outpoint in overlay:
                return False, f"Duplicate jackpot pool outpoint: {pool_outpoint}"
            overlay[pool_outpoint] = UTXOEntry(
                amount_satk=pool_deposit_sats,
                P_onetime_hex="",
                R_ephem_hex="",
                block_height=block_height,
                is_coinbase=True,
                kind="jackpot_pool",
            )
            created_undo.append(pool_outpoint)

        if pool_payout_sats > 0:
            remaining = pool_payout_sats
            pool_entries = sorted(
                (
                    (outpoint, entry)
                    for outpoint, entry in overlay.jackpot_items()
                ),
                key=lambda item: (item[1].block_height, item[0]),
            )
            for outpoint, entry in pool_entries:
                if remaining <= 0:
                    break
                if entry.amount_satk > remaining:
                    return False, "Jackpot payout does not align with frozen pool deposits"
                overlay.pop(outpoint)
                spent_undo.append((outpoint, entry))
                remaining -= entry.amount_satk
            if remaining != 0:
                return False, "Jackpot pool UTXOs are insufficient for payout"

        # Add resolved, timelocked jackpot outputs.
        vesting_total = sum(int(vo.get("amount_satk", 0)) for vo in (vesting_outputs or []))
        if vesting_total != pool_payout_sats:
            return False, "Jackpot vesting outputs do not equal the pool payout"
        if vesting_outputs:
            for vo in vesting_outputs:
                vo_outpoint = (f"vesting_{block_hash}_{vo['tranche_index']}", 0)
                if vo_outpoint in overlay:
                    return False, f"Duplicate vesting outpoint: {vo_outpoint}"
                vo_entry = UTXOEntry(
                    amount_satk=vo["amount_satk"],
                    P_onetime_hex=vo.get("P_onetime_hex", coinbase_output[1].hex()),
                    R_ephem_hex=vo.get("R_ephem_hex", coinbase_output[0].hex()),
                    block_height=block_height,
                    is_coinbase=True,
                    timelock_until_height=vo.get("unlock_block_height", 0),
                    kind="vesting",
                )
                overlay[vo_outpoint] = vo_entry
                created_undo.append(vo_outpoint)

        # Single commit point.
        overlay.commit()
        self._block_spent_undo[block_hash] = spent_undo
        self._block_created_undo[block_hash] = created_undo
        self._block_fees[block_hash] = total_fees_sats
        self._block_accepted_txids[block_hash] = accepted_txids
        return True, "Block applied successfully"

    def revert_block(self, block_hash: str):
        """Rollback a block during DAG reorganization"""
        created = self._block_created_undo.pop(block_hash, [])
        created_in_block = set(created)
        for outpoint in created:
            self.utxos.pop(outpoint, None)

        spent = self._block_spent_undo.pop(block_hash, [])
        for outpoint, entry in spent:
            # Includes legacy persisted undo records: an output created and
            # consumed within this block must remain absent after rollback.
            if outpoint not in created_in_block:
                self.utxos[outpoint] = entry
        self._block_fees.pop(block_hash, None)
        self._block_accepted_txids.pop(block_hash, None)

    def get_block_fees(self, block_hash: str) -> int:
        return self._block_fees.get(block_hash, 0)

    def get_block_accepted_txids(self, block_hash: str) -> List[str]:
        return list(self._block_accepted_txids.get(block_hash, []))

    def total_value_sats(self) -> int:
        return self.utxos.total_satk

    def value_by_kind_sats(self, kind: str) -> int:
        return self.utxos.kind_totals.get(kind, 0)

if __name__ == "__main__":
    print("Self-testing UTXOSet...")
    u = UTXOSet()
    # Add dummy UTXO
    outpoint = ("tx_test_1", 0)
    u.utxos[outpoint] = UTXOEntry(
        amount_satk=1000000,
        P_onetime_hex="02" + "11"*32,
        R_ephem_hex="02" + "22"*32,
        block_height=10,
        is_coinbase=True
    )
    assert u.has_utxo("tx_test_1", 0)
    print("✓ UTXOSet basic operations work.")
