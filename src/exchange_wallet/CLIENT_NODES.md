# Desktop and ordinary CLI node selection

The CLI accepts repeatable `--node-url` and matching `--node-token-file` options,
plus `--node-network mainnet|testnet|devnet`. Use explicit loopback endpoints for
independent controlled tunnels to compatible nodes. Credentials belong to their
own endpoint; URL credentials, duplicates and remote plaintext URLs are rejected.
Never put a seed or view/spend key in node configuration.

The GUI and CLI also accept JSON arrays in `BTCK_WALLET_NODE_URLS` and
`BTCK_WALLET_NODE_TOKEN_FILES`, and `BTCK_WALLET_NODE_NETWORK` (default mainnet).
For example, configure separate local tunnels at ports 18110 and 18111 and set
`BTCK_WALLET_NODE_URLS='["http://127.0.0.1:18110/rpc","http://127.0.0.1:18111/rpc"]'`.
Keep token files private, owned, regular and single-link. An invalid explicit
configuration is an error; it never silently falls back to the public edge.
Without node configuration, the existing HTTPS endpoints remain the default.

A synchronous, thread-confined session uses the same bounded transport and chain
anchor checks as the standalone wallet. Each committed encrypted cursor binds
replacement-node preflight. A lagging/different chain holds existing wallet state.
The shared public edge cache is bypassed for explicit node scans. GUI tip polling
and native signed-package broadcasts also use configured nodes. Reads do not
require transaction relay; sending uses a separate relay-required session and
retries the exact transaction bytes. Unknown submission is still unknown.

This client change covers node selection, tip checks, canonical history scanning,
transaction status and signed broadcast. It does not change desktop key derivation
or convert desktop balance/spending to the standalone read-only current-state
cache. Desktop first-use history scanning remains necessary in this version.
The independent service's `getcurrentbalance` remains the implemented fast state
view. These clients still trust configured node responses; this is not a consensus
proof or public node discovery service. Runtime source and portable packaging must
be verified separately from a real signed desktop install or production rollout.

The ordinary sender now persists its original signed intents independently of
the scan cache, shares a local cross-process operation lock, and supports exact
saved retries. See [CLIENT_PAYMENTS.md](CLIENT_PAYMENTS.md) for request IDs,
uncertainty, reorganization, cache-generation and consistent-backup behavior.
