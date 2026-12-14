# BTC-K exchange integration contract

Updated 2026-12-14 (3.2.16). This replaces the obsolete September prototype
guide. The node is live on mainnet, and the independent exchange wallet is
enabled on mainnet for exchange integration. Each exchange deploys and
qualifies the wallet on its own infrastructure following this contract. Do not
interpret the old in-node adapter flag as the capability flag for this wallet.

## Asset and services

| Item | Contract |
|---|---|
| Asset | Bitcoin K, ticker BTCK, native chain asset |
| Units | 1 BTCK = 100,000,000 integer SatK |
| Consensus identity | Approved mainnet manifest, genesis and consensus fingerprint |
| Public source | https://github.com/btck-core-dev/btck-core |
| Node | Public P2P; authenticated loopback JSON-RPC, default 16110 `/rpc` |
| Wallet | Separate key-holding process; authenticated loopback JSON-RPC, default 16112 `/` |
| Legacy adapter | Retired; always returns an error; never enable for exchange custody |
| Standalone wallet gate | `features.standalone_exchange_wallet`; enabled (`true`) on mainnet since 3.2.16 |

No bridge, wrapped token, DEX market, exchange price feed or full Bitcoin Core
compatibility is included in this contract. The backend node never receives
wallet private keys. Use [the wallet contract](../src/exchange_wallet/README.md)
and [the deployment procedure](exchange_wallet_rollout.md) for exact behavior.

## Native wallet RPC

POST an authenticated JSON-RPC 1.0/2.0 object to the wallet service. Parameters
are positional arrays. Bearer tokens and Basic authentication (user `btck`,
token as password) are supported. Keep tokens in private files or an approved
client secret store; never in URLs, shell history, logs or example credentials.

| Method | Parameters and semantics |
|---|---|
| `getnewaddress` | `[label]`; durable address allocation before returning |
| `getbalance` | `[]` or `["*", minconf]`; mature, unspent, unreserved canonical balance |
| `getreceivedbyaddress` | `[address, minconf]`; cumulative canonical receipts, including ordinary transfers |
| `sendtoaddress` | `[address, amount, comment, business_key]`; real native signed withdrawal |
| `gettransaction` | `[txid]`; native wallet receipts, confirmations and negative fee |
| `listsinceblock` | `[blockhash, target_confirmations]`; transactions, retained removed receipts and lastblock |
| `getblockchaininfo` | Actual canonical height/hash, network and native difficulty |
| `getwalletinfo` | Scan cursor, reconciliation holds and operation-in-progress status |
| `backupwallet` | `[filename]`; consistent private SQLite backup, refuses overwrite |

Example request body (recipient and business key are integration inputs):

```json
{"jsonrpc":"2.0","id":1,"method":"sendtoaddress","params":["<native-recipient-address>","1.25","","<durable-withdrawal-id>",{"fee_satk":10000}]}
```

The business key is a BTCK extension; the exchange must persist it before
requesting a payment. Alternatively use the `Idempotency-Key` header and omit the
parameter key. Both forms identify the same intent. A JSON-RPC request ID or
comment does not provide payment idempotency. Missing keys and keyed withdrawal
batches are rejected. Changing amount, recipient, comment or fee under an
existing key is rejected. Retries reuse the exact persisted signed transaction.

Coin amounts are exact decimal values, at most eight fractional digits. Fees
are integer SatK. The persisted default is operator-selected (the software
default is 10,000 SatK); a withdrawal can select a fee at least that default.
There is no fee estimator, Bitcoin wire hex, RBF/CPFP or automatic fee bump.
Do not create another business key to replace an unresolved withdrawal.

## Confirmation and reconciliation policy

Use a policy agreed with the exchange. The earlier risk proposal was 1,500
canonical entries; it is not a guarantee against a reorganization or a promised
wall-clock duration. Native blue score and canonical blue-order height differ.
Coinbase maturity and output timelocks remain separate consensus checks.

The wallet detects ordinary transfer outputs from the canonical execution
ledger, not just coinbase and not every transaction merely stored in a DAG
block. `listsinceblock` is a cursor/reorg interface: target confirmations select
the cursor, rather than filtering every returned payment. Credit only eligible
`receive` entries at the exchange's own required confirmations. Persist and
reconcile removed entries; repeated polling must not create duplicate credits.

A node submission ACK and relay peer count are not settlement. Check the actual
canonical execution receipt at a saved height/hash locator and verify payment
from an independent node. A capable P2P path to a miner is required; legacy-only
peers propagate blocks but cannot provide the new mempool relay path.

Compare owned UTXOs, reserved/unknown payments, fees and independent customer
liabilities. A node outage, identity mismatch, conflict, unexpected owned-input
spend or stale restore holds payments. Do not clear reservations by timeout or
restore an older database to make funds available.

## Deployment and review evidence

The initial target is one trusted software custody host with separate node and
wallet UIDs, restricted authenticated RPC, encrypted seeds and protected current
backups. An HSM or experimental automatic HA is not required for that model;
protection from a malicious host/admin or copied software seeds is not claimed.

Software acceptance includes non-mining submission, remote mining and a third
observer's receipt in isolated native networks. Capacity measurements using
synthetic database rows are storage tests, not real mainnet replay or an
exchange throughput guarantee. Actual host catch-up, service lifecycle,
restore/reconciliation and small-value mainnet transfers should be qualified
by each operator on its own deployment before handling customer funds.

Publish the actual source, reproducible install instructions, exact release
commit and hashes together with accurate capabilities. Exchange approval and
any required period of stable mainnet operation remain the exchange's decision.
