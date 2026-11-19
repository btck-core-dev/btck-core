# Current UTXO state without rebuilding full wallet history

The optional `getcurrentbalance [minconf]` RPC provides a separate read-only
current-state view. It identifies native stealth outputs locally using existing
wallet keys, without transmitting addresses, the seed, or private view/spend
keys. It returns exact coin amounts and an explicit canonical `as_of` position.
This is operator-configured node RPC, not trustless light-client verification.

`getbalance`, transaction history and withdrawal accounting keep their existing
full-ledger rules. State-view completion never activates a restored wallet,
clears an unknown payment, releases input reservations, edits the financial
ledger or authorizes signing. The new response reports `history_complete:false`,
`state_view_only:true`, and `does_not_release_financial_holds:true`. Its balance
excludes currently reserved inputs as well as immature or insufficiently
confirmed outputs; `confirmed_owned` includes eligible reserved outputs.

## How synchronization works

The node creates a bounded read session at one canonical position. It captures
an unsorted tuple of current outpoint references, then records before-images for
entries replaced or removed by native consensus. Pages therefore describe the
same cut even while later transactions spend outputs or new blocks arrive.
No full DAG, sorted output array or copied UTXO dictionary is constructed for
this operation. Existing consensus entries are replaced rather than mutated;
nonlinear selected-view movement conservatively invalidates read sessions.

Snapshot bookkeeping cannot change block validation or issuance. Observer
failure or before-image budget exhaustion invalidates reads. Large reference
sets are retired outside the block-admission stack. Old read-session identifiers
must not be interpreted as belonging to another backend.

After reading the entire snapshot, the wallet consumes canonical output/spend
deltas beginning exactly after its anchor. A balance is returned only once that
incremental cursor catches up to the node's reported tip. The node's
`getWalletChainAnchor` RPC checks an existing position without old transaction
pages. The node pool falls back to its legacy one-page probe only on explicit
method-not-found; a mismatching anchor never permits that fallback.

A node disappearing during a partial snapshot requires a fresh snapshot on its
replacement. Partial local generations are retained and are not mixed across
node-local sessions. Once a view is complete, compatible replacement nodes can
continue its canonical delta cursor. State queries pin the newer accepted state
or financial position before selecting a replacement; an unfinished historical
ledger must not permit a state view to regress onto an older node. Reorgs or expired sessions retain the old
generation and start a new state scan. Lost first replies reuse a persisted read
request key rather than allocating endless sessions.

## Explicit modes and storage

Use `--sync-mode current-state` on `exchange_wallet.server` to select state-only
background polling. The default `history` behavior is preserved. An explicit
legacy balance/history/withdrawal call can still require full history; the
background flag is not a custody activation or a new spending mode. Existing
single/multiple loopback node settings and per-backend credentials apply.

The view uses a separate private `<wallet-file>.state.sqlite3` cache and its
SQLite WAL/SHM. The cache is bound to the wallet seed through a domain-separated
HMAC identifier and to its network; it contains no seed or private keys. Its
amounts/output metadata are sensitive and are not whole-file encrypted. Original
wallet backups and the independent exchange ledger remain essential. Preserve
old state files, partial and superseded generations as evidence; the code
appends generations instead of deleting them. Allocating more deposit addresses
invalidates the recognition generation and starts another state scan; high
address-allocation churn requires separate workload qualification.

The node defaults to at most two read sessions, a combined 128 MiB budget for
outpoint-reference payloads, and 100,000 combined before-images. Idle sessions
expire after 600 seconds, with a maximum lifetime of 24 hours. These are bounded
service controls and can cause a read scan to restart; they are not consensus
limits or an exchange throughput guarantee. HTTP snapshot creation/release use
the node's authenticated-method policy. When a node token is configured, it is
required for these methods.

## Qualification and limits

Run the state, failover and consensus/persistence tests from an isolated source:

```sh
PYTHONPATH=src:sdk:tools python3 -m unittest \
  tests.test_wallet_current_state tests.test_wallet_node_pool \
  tests.test_rpc_client_timeout tests.test_utxo_atomicity \
  tests.test_reorg_undo tests.test_chain_persistence
```

A bounded, synthetic node-side paging measurement is available:

```sh
PYTHONPATH=src python3 tools/qualify_wallet_state_snapshot.py \
  --output /a/new/private/state-measurement --outputs 100000
```

The output directory must not exist. This measures snapshot/paging allocation,
not full-node RAM, wallet ECDH scanning, real mainnet replay or production
throughput. It retains metrics/failure evidence and performs no network or
production operation.

The current full node still holds its own DAG and consensus state. This feature
does not implement pruning proofs or remove the full node's resource needs.
A first wallet scan must still identify outputs in the current network UTXO set;
stealth outputs do not have Kaspa's public-address lookup semantics. Desktop GUI
and synchronous CLI integration, practical long-gap workloads, production
recovery/business acceptance and independent review remain separate work.
