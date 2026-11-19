# BTC-K persistent exchange wallet RPC candidate

Status: isolated implementation and simnet acceptance candidate. Mainnet activation, real funds, exchange acceptance and public release are not approved by this document. The dedicated mainnet `standalone_exchange_wallet=false` release gate remains enforced pending deployment qualification. The separate `exchange_adapter=false` flag belongs to the retired in-node adapter and must remain false. Neither feature flag changes the consensus fingerprint.

## Implemented behavior

The standalone `python3 -m exchange_wallet.server` process keeps an encrypted master seed, address allocations, canonical scan cursor, owned outputs, reservations and signed withdrawal intents in a private SQLite WAL database. It reuses the native BTC-K stealth outputs, transaction structure, BIP-340 signing and validation. It never sends private view/spend keys to the node.

The node contract is the existing `getInfo`, `getWalletSyncPage`, `submitTransaction`, and `getTransaction`. Synchronization checks chain identity and safe mode before scanning, reads at most four pages of 250 canonical blue-order entries per call, and commits each page atomically. Transactions are detected from consensus output deltas, including ordinary transfers; a transaction merely appearing in a DAG block is not treated as executed. Reorganizations locate a common prefix and retain orphaned receipts in `removed`. Transaction confirmation uses the actual consensus receipt with its saved height/hash locator.

All financial arithmetic uses integer SatK. JSON coin amounts are encoded as exact decimal numbers. The default fee is an explicit SatK policy (native wallet's existing 10,000 SatK default); each withdrawal can specify an integer `fee_satk` at least this configured default. This is not a per-byte fee estimator. Confirmation policy must be supplied explicitly and persisted policy must match on restart. Native coinbase maturity and timelocks apply independently of that confirmation count.

The old `gateway.exchange_rpc.ExchangeRPCAdapter` is deliberately disabled and returns an error for every call. There is no automatic migration of its in-memory keys and no fake-success compatibility fallback. If the old prototype ever held real funds, key recovery and accounting need separate evidence before any replacement.

## RPC contract and deliberate limits

Authenticated positional JSON-RPC 1.0/2.0 requests are served at `POST /` on explicit loopback. Basic auth uses username `btck` and the RPC token as password; Bearer auth is also supported. Tokens must be at least 32 characters. Secret files must have mode 0600, wallet directories mode 0700. Request IDs must be null, a bounded integer or a string of at most 128 characters. Notifications are rejected. Read-only batches are bounded; withdrawal batches are rejected.

| Method | Supported parameters / result |
|---|---|
| `getnewaddress` | `[label]`; a new native stealth address committed before return. |
| `getbalance` | `["*", minconf]` or `[]`; mature, canonical, unspent and unreserved balance. No mempool incoming credits. |
| `getreceivedbyaddress` | `[address, minconf, include_immature_coinbase]`; cumulative canonical received value, including spent receipts. Immature outputs excluded by default. |
| `sendtoaddress` | `[address, amount, comment]` with `Idempotency-Key` HTTP header, or `[address, amount, comment, business_key]` without that header; returns a real native TXID after node acknowledgement. |
| `gettransaction` | `[txid]`; wallet receive/send details, signed amounts, negative fees and canonical confirmations. Native signed payload is `btck_transaction`, not invented Bitcoin wire `hex`. |
| `listsinceblock` | `[blockhash, target_confirmations]`; wallet transactions, retained `removed` receipts and `lastblock`. Target confirmations select the returned cursor, not a payment filter. |
| `getblockchaininfo` / `getinfo` | Actual network, canonical blue-order height/hash, difficulty derived from node bits, explicit BTCK blue score. Does not invent Bitcoin IBD, median time or chainwork attestations. |
| `getwalletinfo` | Scan cursor, last processed block, transaction count and reconciliation holds. |
| `backupwallet` | `[filename]`; consistent SQLite backup in the private sibling `backups/` directory; refuses overwrite and path traversal. |

This is an explicit Bitcoin-shaped wallet subset, not full Bitcoin Core compatibility or a claim of zero exchange integration work. Named parameters, optional arguments not listed above, Bitcoin raw-transaction codecs, automatic fee estimation, mnemonic import, password rotation, watch-only custody and automatic release of uncertain reservations are not implemented. Exchange integration must agree this contract, in particular stable withdrawal keys. Official reference semantics: [gettransaction](https://bitcoincore.org/en/doc/30.0.0/rpc/wallet/gettransaction/), [listsinceblock](https://bitcoincore.org/en/doc/30.0.0/rpc/wallet/listsinceblock/), [getreceivedbyaddress](https://bitcoincore.org/en/doc/30.0.0/rpc/wallet/getreceivedbyaddress/).

Coinbase receipts are `immature` until BTC-K's maturity rule permits spending, then `generate`; ordinary transfers are `receive`. The native maturity rule is not Bitcoin's fixed 100-block rule. Orphaned coinbase receipts are `orphan`. DAG blue score and canonical blue-order height are distinct fields.

## Withdrawal recovery

The exchange must persist one business withdrawal key before making a request and retain it across retries; JSON-RPC `id` and free-text comment are not business idempotency keys. A changed destination, amount, comment or fee with the same key is rejected. A new key represents a new business payment and cannot be automatically recognized as a duplicate of another key.

The fourth parameter is a BTCK extension, not a Bitcoin Core standard argument. If both transports provide a key they must match; missing, empty or conflicting keys are rejected. Both forms normalize before journal fingerprinting and retry the same persisted withdrawal. Withdrawal batches remain rejected.

Coin selection first chooses the smallest single output that covers amount plus fee, otherwise accumulates largest outputs first (deterministic ties). The existing 100-input bound remains. If even the largest 100 cannot cover a payment but total available balance can, the error explicitly requires consolidation; no automatic consolidation or new payment is performed. This bounds input count and avoids dust hiding larger spendable outputs, without claiming optimal change selection.

Before any network submission the exact signed transaction and its inputs are durably reserved. A timeout or process termination leaves the outcome unknown and the inputs held. Retrying the same request can only resubmit the same signed transaction, never regenerate a payment. Node acceptance means mempool admission, not final confirmation. Confirmations are derived separately from consensus acceptance receipts. Capable peers now negotiate optional transaction relay under P2P 1.2.0. Bounded TX_INV/GET_TX/TX messages propagate valid mempool transactions, including from non-mining nodes. Legacy peers continue block propagation and receive no new transaction messages. At least one upgraded mining path must participate; a legacy-only network cannot provide this standalone relay capability. The node reports capable peers and submission relay counts; neither count proves remote admission or settlement.

Unexpected owned-input spends and conflicts with a prepared withdrawal stop new address allocation and further withdrawals. Historical records and reservations remain available for reconciliation. There is intentionally no public RPC to clear these holds without evidence.

## Key and backup boundaries

The seed uses the existing wallet's scrypt and authenticated ChaCha20-Poly1305 encryption. Addresses, labels, amounts and signed public transaction data are not whole-database encrypted; both database and backups remain sensitive. This implementation uses versioned BTCK-specific HMAC derivation, not BIP32/BIP39 or an asserted registered BIP44 coin path. Child addresses share a view key for one-ECDH-per-output scanning and have distinct spend keys. Their shared public view-key component can link issued address strings to the same wallet; no claim of unlinkability between issued address strings is made. The chain's native one-time outputs and signatures are unchanged.

Back up the complete, current database and its password. Normal process restart continues the same database and durable allocation/withdrawal history. A historical backup may lack later address assignments and withdrawal intents, which a seed alone cannot restore as customer business records. Native backups therefore carry a restore marker: recovered balances/history can be audited, but new address allocation and spending remain disabled until verified recovery. The [offline recovery candidate](RECOVERY.md) implements authenticated newer-source checkpoint import, full rescan and independent business-ledger comparison, with one-target activation **only in local non-value acceptance**. It requires the surviving authoritative original source and its permanent fence; it does not solve complete-source-loss or distributed production signer fencing. Mainnet recovery activation/retry remain explicitly refused. Each new native backup invalidates inherited activation in the copy. Never clear markers or recreate a wallet to make a balance appear spendable, restore an old file over an active wallet, or copy only a live WAL main file.

One POSIX process owns each wallet database using an OS lock; restart after a crashed process does not require deleting lock files. macOS and resource-limited Linux software acceptance are recorded. Production Linux service lifecycle and Windows support for this POSIX service are separate qualifications.

The [independent journal/owner candidate](JOURNAL.md) additionally provides mandatory pre-acknowledgement/pre-broadcast encrypted checkpoints, durable operation reservations and generation/runtime checks for cooperating writers. A whole wallet-host data loss can be recovered from the independent journal and old seed backup, then reconciled under a strictly newer Simnet owner. This is an optional laboratory path, not automatic enrollment, distributed consensus, HSM enforcement, witness-loss recovery or production failover. Unknown operations block rotation and mainnet remains refused.

## Isolated startup

Use a separate private directory, private password/RPC token files and an independently configured non-value local simnet/testnet node. There is no automatic creation on a mistyped path: initial creation requires `--create`, and subsequent restarts must omit it.

```sh
PYTHONPATH=src python3 -m exchange_wallet.server \
  --wallet /private/wallet-lab/wallet.db \
  --password-file /private/wallet-lab/password \
  --rpc-token-file /private/wallet-lab/rpc-token \
  --node-token-file /private/wallet-lab/node-token \
  --node-url http://127.0.0.1:17110/rpc \
  --network simnet --min-confirmations 1 --fee-satk 10000 \
  --port 17112 --create
```

These are non-value laboratory parameters, not a mainnet confirmation or fee recommendation. Both the wallet listener and CLI backend URL require explicit loopback addresses; use a separately reviewed authenticated local tunnel/proxy for other hosts. Wallet and node ports are distinct. Do not put passwords or tokens in command-line arguments, URLs, logs or committed files.

The initial production target uses one trusted software custody host and administrator, with separate node/wallet service UIDs and controlled encrypted backups. It does not require HSM hardware or the experimental journal/anchor path. Qualify that actual single-writer lifecycle, historical catch-up, backup restoration and independent accounting; agree fee/confirmation policies and the exchange contract; then perform specifically approved small-value mainnet transfers across independent nodes. Stronger protection against copied seeds is a separate custody model, not a property of this software model. No production service or real wallet has been changed by this candidate.


## Per-withdrawal fee policy

With a header business key, use `[address, amount, comment, {"fee_satk": 25000}]`.
With a parameter business key, use `[address, amount, comment, business_key, {"fee_satk": 25000}]`.
Fees are integer SatK, at least the persisted wallet default, at most signed 64-bit
range; amount plus fee must also fit. Booleans, strings, unknown option fields and
out-of-range values are rejected before signing. Omission uses the existing
default and preserves prior request fingerprints. Journal operations and encrypted
recovery validate the selected fee together with the exact signed transaction.

Choose a fee before the first attempt. Changing it under an existing business key
is rejected, including when the previous broadcast outcome is unknown. There is
no RBF/CPFP or automatic fee-bump path. A higher fee is not a promise of earlier
confirmation: the native node currently admits valid transactions without a
sat/vB estimator or replacement RPC. Real exchange fee policy still requires
agreement and isolated capacity tests. Do not create a new business key to bump
an unresolved payment.


Additional operator documents: [OPERATIONS.md](OPERATIONS.md) covers reproducible
qualification, policy, monitoring and rollback preparation;
[PRODUCTION_CUSTODY_REVIEW.md](PRODUCTION_CUSTODY_REVIEW.md) compares the existing
software-custody model with stronger signer boundaries and lists the actual
stop-signing and independent-anchor qualification inputs still required.
Neither document enables mainnet or claims production/exchange acceptance.


## Configurable backend failover

The standalone RPC service and optional Simnet broker now accept repeated
`--node-url` options with separate ordered token files. A replacement backend
must accept the wallet's last durable canonical anchor. Transport failures can
retry an unchanged signed transaction, while business errors do not silently
select another node. All unavailable/disagreeing candidates leave the wallet
held. See [FAILOVER.md](FAILOVER.md) for configuration, timeout, privacy, reorg
and trust boundaries. This does not yet separate current balance from full
historical scanning or update the desktop GUI's backend selection.


## Separate current-state balance view

`getcurrentbalance [minconf]` scans a bounded anchored current-UTXO snapshot and
then follows canonical deltas, preserving the original financial ledger and all
reconciliation holds. `--sync-mode current-state` selects this background scanner
on the standalone server; the default remains history. The result states its
chain position and incomplete history explicitly. See [CURRENT_STATE.md](CURRENT_STATE.md)
for the node-local read sessions, failover/restart behavior, private cache, limits
and the distinction from full-history balance and withdrawal authorization.
