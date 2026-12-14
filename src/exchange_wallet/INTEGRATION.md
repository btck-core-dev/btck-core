# BTC-K exchange integration contract

The standalone wallet is enabled on mainnet for exchange integration since
3.2.16. Each operator qualifies its own deployment, signer custody and capacity
before handling customer funds (see `docs/exchange_wallet_rollout.md`). See
README.md, JOURNAL.md and RECOVERY.md for the exact service and reconciliation
contracts.

## Amounts and fees

Amounts use decimal BTC-K (eight places); fees in the optional object use integer
SatK. Do not round binary floats in the exchange ledger. The persisted wallet
default fee is the floor for explicit per-withdrawal fees. The fee is part of the
immutable business payment fingerprint. A fee change cannot replace an unresolved
payment. Node acknowledgement is not canonical confirmation or client credit.

## Idempotency and RPC parameters

Persist a unique business withdrawal key and exact amount, recipient, comment and
fee in the exchange ledger before requesting a payment. Retry that same intent
and key after a timeout. JSON-RPC id and comment are not substitutes for this key.

HTTP header `Idempotency-Key` accepts the key. Alternatively use the BTCK extension
`[address, amount, comment, business_key]`, appending `{"fee_satk": 25000}` when
needed. With the header form, the fee object follows comment directly. Both key
sources must agree. This is a documented subset with BTCK extensions; it is not
full Bitcoin Core positional compatibility. Withdrawal batches are rejected.

## Address privacy disclosure

Version 1 exchange addresses share a public view-key component, with distinct
spend keys, to scan each output once rather than once per customer address.
Anyone given multiple issued deposit address strings can associate those strings
with this wallet. Do not promise that customer deposit addresses are unlinkable.
This disclosure does not grant an observer private spend/view keys. Native
one-time outputs and signature validation remain unchanged. Private customer
labels and business references must remain private.

A different derivation would require a separately reviewed version and recovery
migration; do not silently replace existing addresses or keys.

## Acceptance to obtain before real custody

The actual exchange must confirm its supported RPC subset and key transport,
fee/confirmation and hot/cold policies, shared-view-key disclosure, persistent
customer/address/withdrawal records, and independent reconciliation exports.
Integration acceptance has not been obtained by writing this document. Validate
real clients in isolation before any specifically authorized mainnet rollout.
