# Offline recovery candidate — local non-value acceptance only

This tool does not authorize mainnet operations. It cannot establish that every
remote signer or manually copied database has been fenced. `activate-local` and
`retry-signed` reject mainnet explicitly, independently of the node feature gate.
Only macOS/Simnet acceptance is recorded. This is not production disaster recovery.

The separate [journal candidate](JOURNAL.md) adds a tested whole-wallet-host-loss
path when independently committed snapshots were enabled **before** failure.
Its controlled recovery requires a surviving authoritative witness, independent
read credential, old seed backup, complete business ledger and a strictly newer
owner generation; unresolved operations block replacement. The original
`seal-source` procedure below retains its surviving-source requirement. These
are distinct recovery paths and neither enables mainnet or solves witness loss.

## What can be recovered

An old **native consistent backup**, the matching seed/password, the **newer
surviving original wallet database**, and an independently retained exchange
business ledger are required. Customer addresses issued after the backup and
the exact later signed withdrawals can be recovered from the original's sealed
accounting checkpoint. Canonical receipts and spent status are then replayed from
genesis. No consensus or transaction format changes are involved.

If the original database and its later business/signing records are lost, a seed
and old backup alone do not prove completeness. This version leaves that case
held. It does not invent customer identities, withdrawals, signatures, business
IDs, cancellation evidence or a distributed signing fence. It does not restore
the exchange's application database or establish its customer liabilities.

## Required procedure

1. Preserve all databases/WAL, prior backups and business records. In the lab,
   stop the wallet RPC processes so the offline tool can acquire their existing
   exclusive locks. Do not stop or restart a production service for this exercise.
2. `seal-source`: open the **original newer source at its original location**.
   Atomically persist a permanent issuance/withdrawal fence and the complete
   encrypted accounting checkpoint **before** writing an exclusive output file.
   The checkpoint contains allocations, signed intents and every reservation;
   it contains no seed or private spend/view keys. Record its digest separately.
   If output fails, the source stays fenced. Retrying exports the identical
   checkpoint. There is deliberately no unseal command.
3. `import`: open a separate old native backup and supply that checkpoint plus
   its retained digest. Verify wallet/network/policy, authenticated encryption,
   deterministic address mappings, native signatures/TXIDs/fees, reservations and
   extension of existing history before one transaction imports missing rows.
   No old allocation, intent, receipt or audit is deleted. Old chain observations
   become inactive and the scan cursor resets to genesis. Issuance/withdrawals
   remain blocked. Reimport of the same checkpoint is idempotent; a different one
   cannot overwrite it.
4. Obtain an independent approved business export in the schema below. `assess`
   scans up to four 250-entry pages per invocation. Repeat bounded assessment to
   catch up, rather than disabling pagination. Report amounts are integer SatK.
   It checks **all** customer allocations, business withdrawal keys, destinations,
   amounts/fees/comments/TXIDs, customer receipts, owned inputs and canonical spend
   receipts. A node below or off the sealed canonical prefix, incomplete scan,
   safe mode, unknown withdrawal, unresolved spend, inconsistent customer flows,
   or missing/extra/changed business row prevents activation. Unassigned incoming
   funds to the internal change address are not silently assigned to a customer.
5. `retry-signed` is an explicit lab operator action for an existing unconfirmed
   signed withdrawal. It requires the matching authoritative source fence, exact
   approved business export, caught-up chain and no input/spend conflict. It can
   only resubmit the **same stored signed transaction**. It never constructs a
   replacement, frees inputs, cancels a payment, or treats node rejection as proof
   of nonpayment. After mining, assess again. Unknown/never-confirmed withdrawals
   still prevent activation; cancellation/replacement is outside this candidate.
6. `activate-local`: open both original source and target under exclusive locks,
   independently reassess, and require all withdrawals to be canonically
   confirmed to the configured policy. Bind the original's fence durably to one
   target instance and its resolved path **first**, then persist target approval,
   complete external customer mappings, and reconciled-hold audit **second**.
   The original stays fenced permanently. A crash between commits leaves both
   unable to issue/spend; only that same target can resume. Another target,
   copied source, or native source backup cannot consume that fence.
7. Keep the output evidence and source permanently fenced. Only the target's
   lab RPC may resume. A subsequent native backup clears inherited activation
   in the **copy**, retains the prior approval as evidence, and requires a fresh
   recovery. Never manually clear marker/fence metadata or overwrite an active
   wallet with an earlier database.

The local fence requires one authoritative source filesystem. Its location hash
is a copy guard, **not hardware identity, an external quorum or anti-rollback
storage**. A manually copied source at the same path on another host is outside
this model. There is no safe automatic remote takeover or complete-source-loss
activation. A production signer-fencing and recovery-journal design, independent
security review and exchange contract acceptance remain mandatory P0 work.

## External business export

Files/directories are sensitive: 0600/0700, no symlinks, no overwrite. JSON keys
must be unique, integer amounts remain integers, and files are at most 32 MiB.
Both digest anchors are SHA256 of normalized JSON: sorted keys, separators
`(',', ':')`, finite values, UTF-8 with the default JSON ASCII escaping. The
checkpoint writer emits those exact bytes. For a pretty-printed business export,
hash its normalized object, not its unnormalized file bytes.

```json
{
  "format": "btck-exchange-business-ledger-v1",
  "wallet_id": "<wallet-bound identifier from retained recovery records>",
  "checkpoint_sha256": "<separately retained checkpoint digest>",
  "addresses": [
    {"idx": 1, "address": "<actual customer address>", "label": "customer-label", "customer_ref": "exchange-account-123"}
  ],
  "withdrawals": [
    {"request_id": "business-key", "txid": "<actual signed TXID>", "destination": "<actual recipient>", "amount_satk": 400000, "fee_satk": 10000, "comment": "business-note"}
  ],
  "deposits": [
    {"txid": "<actual deposit TXID>", "vout": 0, "address": "<actual customer address>", "amount_satk": 1000000}
  ]
}
```

All arrays must be complete, duplicate-free sets. Customer references are
nonempty bounded account identifiers supplied by the exchange, not inferred from
labels. They are retained with the approved export in the private target database.
`deposits` lists **observed canonical customer receipts**, including already spent
ones; this is not permission to credit an immature receipt. The exchange's own
confirmation/credit/liability controls still apply. Internal change is excluded.
The report reconciles customer receipts minus confirmed withdrawal principal and
fees against canonical unspent funds, then reports reserved and spendable amounts.
Additional internal funding requires separate evidence; it is not silently cleared.

`business_view()` is a wallet-side comparison aid, not an external attestation.
It intentionally cannot supply customer references. Copying wallet output into
an "external" file does not prove independent agreement or lost-record coverage.
When the application does not yet have an unknown payment's TXID, reconcile it
against the sealed signed intent and original business request before approving
the export. Do not omit the request or issue a new payment key to force a match.

## CLI

```sh
PYTHONPATH=src python3 -m exchange_wallet.recovery --help
```

Every action requires explicit `--wallet`, `--password-file`, `--network`,
`--min-confirmations`, `--node-url` and an exclusive private `--output` report.
`--fee-satk` must match the saved policy. Node URLs must be literal loopback;
provide a private `--node-token-file` if needed. No secrets are accepted on the
command line. The CLI does not create wallets or launch daemons.

| Action | Additional required arguments |
|---|---|
| `seal-source` | `--checkpoint` new private encrypted checkpoint output path; `--wallet` is the newer original source |
| `import` | `--checkpoint`, `--checkpoint-sha256`; `--wallet` is the inactive restored backup |
| `assess` | `--business-ledger`, `--business-sha256` from the separately approved normalized export |
| `retry-signed` | Same approved business arguments, `--source-wallet` original source, `--request-id` existing business key |
| `activate-local` | Same approved business arguments, `--source-wallet` original source |

Outputs are private files; stdout contains only a completion message. A report
with `ready_for_local_activation=false` is a successful assessment of a held
state, not a successful activation. Inspect `blockers`. Failed export/activation
or report writing can leave durable safety state; preserve it and resume the
same operation with a new output path. Never delete evidence or remove holds to
make a rerun succeed.


## Conventional trusted-host software recovery

`activate-local` and `retry-signed` retain their explicit non-mainnet boundary.
The distinct `activate-software` and `retry-software-signed` actions implement
operator-trusted software custody, requiring a private `--operator-approval` and
separately reviewed `--operator-approval-sha256`, in addition to the original source,
checkpoint and independent business ledger. Details and exact fields are in
[SOFTWARE_CUSTODY.md](SOFTWARE_CUSTODY.md). No RPC can clear these holds. The normal
mainnet wallet feature gate is unchanged; CLI accepting a network name does not
activate a deployment. Loss of the authoritative source remains held.

Before any original signed recovery retry, the current ledger's address derivation,
withdrawal signatures/fingerprints and exact reservation mapping are revalidated.
The imported checkpoint's canonical source prefix must still match. A changed
prefix is held before source target-binding or network submission; operator
approval does not waive that check.
