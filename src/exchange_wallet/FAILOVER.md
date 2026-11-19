# Replaceable wallet data nodes

The exchange wallet service accepts one to eight explicit backend URLs. Repeat
`--node-url` to configure alternatives; repeat `--node-token-file` in the same
order to supply a separate credential for each backend. Either supply no token
files or exactly one for each URL. Secret files remain private. Duplicate
endpoints, embedded URL credentials and URL query/fragment values are rejected.

All endpoints currently require explicit loopback IPs. To use remote nodes,
configure separate authenticated local tunnels/proxies to the actual nodes;
multiple local ports do not themselves demonstrate independent remote failure
domains. This release adds no public resolver, automatic discovery or TLS stack.
An example pair of non-value local nodes uses `--node-url
http://127.0.0.1:17110/rpc --node-url http://127.0.0.1:18110/rpc`.

`--node-pool-timeout` bounds one backend-pool call (default 20 seconds, maximum
60). Individual preflight/call attempts have a share of that deadline so a slow
first node cannot consume it all. These are transport controls, not a promised
scan or payment settlement time. Lost replies preserve original transaction
uncertainty; they do not cancel the payment.

## Connection and switching

Before selecting a backend, compare network identity and safe mode and require
its canonical-anchor RPC to accept the wallet's durable cursor. The legacy
wallet-page probe is used only when that anchor method explicitly does not exist. For a new
wallet, bind the expected genesis. On mainnet, the backend must report at least
one capable transaction-relay peer. Neither that peer count nor identity fields
prove independent consensus verification by this wallet.

Transport failures, including temporary HTTP 502/503/504, allow bounded attempts
on alternatives. Before switching, the replacement must accept the last locally
committed scan anchor. A node behind that position, a different chain, a branch
that disagrees at that position or an incompatible response is rejected. Other
backends can then be tried; if none qualify, retain all wallet data and hold.

An application RPC rejection, authentication error or stale-cursor response from
the active node is not silently retried against another node. The existing
wallet reorg rollback logic processes stale cursors on that active node. If the
old node disappears and every alternative disagrees at the durable anchor,
this implementation holds rather than automatically selecting a new branch.
It does not yet arbitrate a cross-backend reorganization. Do not edit wallet
metadata to bypass this hold; it needs separately verified reconciliation.

## Signing and business records

The pool has no signing or address-generation API. It can resubmit only the
explicit native transaction supplied by the wallet. The wallet persists the
original signed payload and input reservations before submission; an ambiguous
reply may result in that exact payload reaching multiple compatible nodes.
That is the same transaction, not a new payment. A changed withdrawal requires
its own business authorization and must never be manufactured as a retry.

Nodes do not receive private view/spend keys or the wallet seed. Node switching
does not copy wallet files, regenerate keys or create another signing instance.
A node ACK still means admission, not final confirmation. Reconciliation and
independent canonical receipts establish the business outcome.

`getwalletinfo.node_backend` reports configured count, selected index and
switch/failure/rejection counts without URLs, credentials or customer data.
These are local process observations, not a global network-health attestation.

## Scope and remaining work

This change wires the independent exchange RPC service and optional Simnet
journal broker. The desktop GUI and synchronous CLI paths retain their current
configuration behavior; they are not claimed to have gained automatic failover.
Existing single-URL invocations continue to work through a one-entry pool.

Wallet financial synchronization still uses full canonical history. A separate
read-only current-UTXO snapshot and incremental handoff is available through
`getcurrentbalance`; see [CURRENT_STATE.md](CURRENT_STATE.md). This view does not
change full-history withdrawal accounting. Desktop light-wallet integration and
actual production resource/workload qualification remain work items. This backend pool does not implement Kaspa pruning proofs, trustless
light verification, balance-only recovery, production custody activation or
mainnet deployment. Trusted operator-configured node RPC remains the declared
trust boundary.
