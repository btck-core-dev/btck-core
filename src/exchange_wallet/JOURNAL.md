# Independent journal and cooperating-writer authorization — Simnet candidate

This is an isolated software protocol, not production custody or a claim that
all copies of an exportable private key can be cryptographically disabled.
Mainnet broker/recovery are refused. The CLI accepts only `--network simnet`.
No services are installed, no public endpoints are bound, and no automatic
failover or time-based authority expiry is implemented.

## Roles and assumptions

1. **Wallet broker**: the key-holding wallet service. Exchange frontends call its
   authenticated RPC and receive addresses/TXIDs, never private keys. Enrolling
   an existing lab wallet persists `journal_required` and the earlier candidate's
   `spend_hold`, so reopening with the ordinary service or previous candidate
   cannot silently bypass the broker. Existing unrelated financial holds cannot
   be cleared by enrollment.
2. **Independent witness**: a separate process, durable SQLite WAL/FULL database,
   exclusive OS lock, authenticated RPC. Its owner generation, runtime binding,
   active business operation, and hash-chained encrypted snapshots are durable.
   In production it would need a separate failure domain; two directories on a
   Mac are only a failure-isolation simulation, not an offsite deployment.
3. **Independent read-only recovery credential and old seed/password backup**:
   the read credential can retrieve ciphertext without the lost writer's runtime
   ID. It cannot acquire a write operation. The witness does not receive the
   wallet seed or scan/spend private keys. Back up this credential separately;
   do not rely on recovering it from the failed wallet host.

The witness must be the one authoritative, non-rolled-back copy. Do not clone or
restore competing copies. It is a single availability dependency, not a consensus
cluster, hardware monotonic counter or geographically proven disaster-recovery
system. Witness loss and production rollback protection remain unresolved; see the optional trusted-anchor candidate below.

## Commit and signing sequence

Every new address and withdrawal requires a stable `Idempotency-Key`, including
`getnewaddress`. The broker first obtains a durable operation reservation under
its current owner credential/generation, fresh runtime capability, and exact
local journal predecessor. Only that runtime can own the generation. Another
runtime with a copied wallet/credential, an old credential after rotation, or a
local database behind the independent head is refused **before mutation/signing**.
The authority cannot rotate while an operation is unresolved. No clock or TTL
can make an unknown payment safe.

Address allocations and cached business results are committed and independently
journalled before returning the address. Repeated address keys return the same
address; changed parameters fail. Amount fingerprints use integer SatK, so a
numeric and string encoding of the same amount does not create another payment.

The native wallet still commits the exact signed withdrawal and reservations
locally first. A hook commits an authenticated encrypted checkpoint to the witness
**before any node submission**. Witness failure leaves the intent/inputs held and
no new broadcast. A local durable outbox replays the identical witness event after
an acknowledgement loss. Node acknowledgement loss keeps the operation open;
retry only the same signed transaction. A completed result is journalled again
before releasing the operation and returning. A definitely unsigned rejection
such as insufficient funds can be recorded as a terminal failed attempt; it is
not interchangeable with an unknown signed payment.

Each checkpoint copies all live wallet tables/indices under one SQLite
transaction, reading committed WAL state. A fresh private staging database
produces a standalone SQLite image through SQLite's pager, then existing
ChaCha20-Poly1305 encrypts it with a domain-separated seed-derived key. Source
files, WAL, free pages and history are never cleaned or overwritten. Temporary
staging is newly created and private; it is not a retained business backup. The
checkpoint contains the encrypted seed envelope, allocations, signed intents,
reservations, receipts, audit and business result cache. Old physical outbox pages
are not recursively copied into later checkpoints. The witness stores immutable
encrypted record payloads linked by sequence/predecessor/content SHA256. Operation
IDs, sequence and other routing metadata are not whole-database encrypted; the
witness and all credentials remain private.

## Complete wallet-host loss and controlled recovery

`restore_latest(old_seed, identity, witness, read_auth, new_path)` verifies the
entire observed hash chain/head and authenticates the latest snapshot, including
wallet, chain and owner generation. It writes a **new** private database after
SQLite integrity verification. It never needs the newer original wallet, its
WAL, its memory/runtime capability or an export prepared after the failure.
Tests preserve unavailable original files rather than deleting them.

The output is held for auditing. Address allocation, ordinary native signing and
withdrawals remain disabled. Normal node scanning can catch up receipts after the
snapshot because every acknowledged address and potentially broadcast signature
was already captured. The application still needs its independent customer and
liability ledger; an optional wallet label is not customer identity.

If the witness has an unresolved operation, replacement remains blocked. A real
process crash after the prepared checkpoint but before node I/O is tested: exact
signature and reservations recover, but no timeout or recovery override unlocks
them. The protocol does not invent proof of nonpayment, cancel transactions or
rescue a lost runtime while an operation is open. Independent review must decide
the external stop-signing proof/reconciliation procedure for that case.

When no operation is open, an operator may stop the **lab witness** and rotate
the owner credential offline under its OS lock. This invalidates the old runtime;
rotation is not an RPC method. `activate_recovered(new_broker, external_export)`
then requires a strictly newer generation, unchanged independent head, caught-up
canonical source, the sealed prefix, all original signed withdrawals confirmed
to policy, owned inputs/custody-flow agreement, and the complete independent
customer/withdrawal/receipt ledger from [RECOVERY.md](RECOVERY.md). Its
`checkpoint_sha256` is the restored journal head hash. Customer references are
retained. Approval itself is independently journalled before the new owner can
perform another operation. The original markers and legacy signing hold remain.
Another restored runtime cannot use the same authority concurrently.

This controlled activation is Simnet only. It does not revoke out-of-band keys,
old software that ignores the protocol, a compromised signer, or a copied/rolled
back witness. Production needs a reviewed sole key-custody/HSM or equivalent
enforced signing boundary and a durable authority recovery/anti-rollback design.

## Laboratory harness

```sh
PYTHONPATH=src python3 -m exchange_wallet.journal_service --help
```

All endpoints require explicit loopback; a real remote deployment would need a
separately reviewed authenticated tunnel/TLS boundary. No service uses implicit
wallet creation, implicit node selection, or the mainnet ports.

| Role | Required inputs |
|---|---|
| `init-witness` | New private `--journal-db`, wallet's public `--wallet-id`, different private `--owner-secret-file` and `--audit-secret-file` (at least 32 characters each), `--network simnet` |
| `serve-witness` | Existing `--journal-db`, private `--rpc-token-file`, explicit lab `--port`, `--network simnet` |
| `rotate-writer` | Existing `--journal-db` with service stopped, a **new** `--owner-secret-file`; fails if a business operation is open |
| `serve-broker` | Existing `--wallet`, private `--password-file`, explicit `--node-url`/optional private `--node-token-file`, `--witness-url`/private `--witness-token-file`, private `--owner-secret-file`, explicit `--epoch`, `--min-confirmations`, matching `--fee-satk`, private local `--rpc-token-file`, explicit lab `--port` |

Do not put credentials into command arguments, reports or public packages. The
role table describes an isolated harness, not instructions to stop an existing
production service. Restore/activation are explicit Python operator interfaces
covered by tests; there is no public restore/clear-hold/rotate RPC and no permanent
new background task. No actual offsite host or Linux deployment is qualified.

## Limits and remaining acceptance

This prototype still snapshots live state per operation. New v2 checkpoints split
the encrypted image into chunks of at most 200,000 hex characters (100,000 bytes),
then append a final AEAD-bound manifest. Each record remains below the original
800,000-byte payload guard and existing 1 MB HTTP request limit. The durable
outbox retains event IDs and pending chunks; committed chunks are retried with
the same event after a lost receipt. An acknowledged predecessor and removal of
the corresponding pending item commit in one local SQLite transaction.

Restore verifies the entire record hash chain, snapshot identity and ordered
chunk count, ciphertext SHA256 and final AEAD tag. A tail containing incomplete
chunks is refused; it never silently falls back to an older checkpoint. Legacy
v1 records and single-record outboxes remain supported. Existing history is not
rewritten. Snapshot/restore has an explicit 256 MiB image bound in this isolated
candidate, and records are still read individually. It is not a scalable
incremental journal or large exchange throughput claim. Capacity exhaustion is a
held operation, not permission to reduce evidence. Journal recovery currently
reads the full record chain and has no pruning/retention automation. A fresh
runtime requires planned offline rotation; a crash in an open operation remains
blocked. No HSM, quorum, witness-loss recovery or production-qualified anti-rollback storage is
implemented. An operator who can access/export the seed can bypass software
protocols outside this service; that threat is not solved by a generation number.

Independent security review, production custody/authority decisions, long-history
and capacity qualification, real exchange contract/export integration and approved
mainnet business acceptance remain P0 gates. Keep mainnet feature flags disabled.


This change removes the old single-request snapshot-size failure, not the
per-operation full-copy cost. No incremental WAL protocol, large-exchange
throughput, million-block history, extended outage or long-run capacity claim is
made. Exhaustion and uncompleted operations continue to hold service; do not
clear their state or rotate the writer to bypass missing evidence.


## Optional trusted authority anchor — additional Simnet candidate

New witnesses may opt in at creation with `--anchor-db` pointing to a new private
SQLite database in a different private directory. An enrolled witness persists an
anchor identity and refuses reopen without the matching existing anchor. Old
witnesses remain unanchored; adding an anchor to a preexisting witness is refused
rather than silently blessing potentially stale state. There is no automatic
anchor recreation or disaster takeover command.

The anchor is a single trusted, non-rolled-back, non-cloned authority outside the
witness failure boundary. Both stores hold exclusive OS locks. The digest covers
all witness control/operation/record/audit rows and anchor identity, including
runtime session, owner credential hash and epoch. Checking only journal tip would
miss a control-table rollback. A witness copy cannot run against the same locked
anchor; a restored older witness fails its digest check.

Each transition first durably records the next digest in anchor.pending, then
commits witness SQLite, then commits the anchor digest and clears pending. No RPC
success returns before the final commit. On reopening, a pending transition can
only reconcile to the exact last committed state or the exact prepared next
state; any other state refuses service. Rollback to the committed predecessor
in this narrow crash window cannot erase an acknowledged transition because
no success was returned before finalizing the anchor. There is no timeout or
financial-state override. Existing open-operation rotation rejection remains.

Limitations: two local directories are a laboratory failure simulation, not
independent production storage. Cloning/rolling back both stores or bypassing the
software with exported keys is not prevented. Anchor loss stops service; its own
trusted recovery is not implemented. This is not a quorum, HSM, remote hardware
counter, sole-signing boundary or production fencing proof. Legacy full-state digests add O(history) work per transaction. Newly enrolled
version-2 anchors instead commit the authenticated record-chain head, verifying
the complete immutable history at startup and on external SQLite commits; mutable
control, operations and audit remain covered in full. Existing anchors keep their
legacy digest without implicit migration. No large-exchange throughput SLO is
claimed. Optional legacy mode is not claimed to have rollback protection.
The change does not resume an orphaned runtime or release unknown payments.


## Already confirmed orphaned payment — offline anchored Simnet resolution

`pending_recovery.resolve_confirmed_pending(authority, restored_wallet,
external_business_export, new_owner_secret)` is an explicit Python operator
interface, not RPC or automatic failover. Stop the witness service and open its
existing private database and trusted anchor under exclusive locks. It requires
an unchanged complete audit-only journal restore, caught-up canonical scan, the
full independent customer/deposit/withdrawal export, confirmation policy for all
signed payments, native signature/fingerprint/reservation validation, exact
original operation fingerprint and a replacement owner credential.

Only an existing sendtoaddress operation whose exact original payment is already
canonically confirmed can be closed. The authority records the resolution and
revokes the cooperating old owner in one anchored transaction. A local result
repair can replay after interruption without another generation increment. The
restored target remains audit-only: existing `activate_recovered` must recheck
chain, external ledger and custody evidence under the new owner before service.
A later reorg can still block activation.

No transaction is signed, regenerated, broadcast or cancelled by this interface;
reservations are not released. Prepared-only, unconfirmed, conflicting, missing
or externally mismatched payments stay blocked. It provides no mainnet stop-key
proof and cannot revoke exported seeds, bypassing software or cloned/rolled-back
anchors. Sole-key-custody and recovery for genuinely unknown payments still need
review and qualification. This narrow confirmed-payment case supplements the
older statement that orphaned operations cannot be recovered; the remaining
cases retain that restriction.


## Explicit replay of the saved original signature — Simnet only

`pending_recovery.rebroadcast_pending_original(authority, restored_wallet,
external_business_export)` handles an unchanged complete audit-only restore with
a still-open original operation, matching trusted anchor/current generation,
unchanged canonical source prefix, exact external ledger, native signature and
reservation validation, owned canonical inputs and no other unresolved payment.
It is an explicit offline Python operator interface, not a retry scheduler or
public RPC. It checks the chain first; if the original payment is confirmed it
only reports status and whether confirmation policy is met, without submission.

For a still-unconfirmed nonconflicting original intent, an independently anchored
audit entry records the explicit attempt before submitting the already stored
signed transaction. There is no call to a signer or coin selection. Transaction
inputs, outputs, signatures, amount, fee and TXID are reused. A receipt loss can
leave outcome unknown again; another explicit checked attempt reuses that same
transaction. Canonical conflict, prefix reorg, modified signature, mismatched
ledger or missing anchor refuse submission.

No generation/session change, operation closure, reservation release, activation
or new withdrawal occurs. The restored target remains audit-only and the
original operation remains open, including after node acknowledgement. After
canonical confirmation use the separately validated confirmed resolution and
activation steps. This is not proof that an earlier broadcast failed, and does
not authorize a new business key or replacement signature. Mainnet, sole-key
custody and forced stop-signing remain unqualified. This narrowly permits original
signature replay while retaining the block on new signing/takeover described
above; it does not unlock genuinely unknown funds.


## Incremental checkpoint transport and indexed outbox

The first checkpoint in a broker runtime remains a full SQLite image. Later
checkpoints may encode only changed 4096-byte blocks when that representation is
smaller. The delta authenticates the base image SHA256 and final image SHA256;
the AEAD-bound manifest also binds the exact prior checkpoint head, codec and
result digest. Restore verifies every predecessor and reconstructs each complete
image. Missing/wrong bases, duplicate or reordered blocks, truncation, changed
results and unsupported codecs are rejected. Process restart or a lost checkpoint
receipt invalidates the in-memory baseline and safely falls back to a full image.
No baseline image is recursively embedded in the wallet ledger.

SQLite still builds a complete consistent live image locally, now copying rows in
bounded batches. This is incremental encrypted transport, not SQLite WAL shipping
or elimination of all full-copy cost. The image safety bound is 256 MiB; the
existing per-record and HTTP bounds remain. Large-image qualification is reported
separately from valid canonical-chain replay and real business throughput.

New v3 outboxes store immutable encrypted transport records in a separate indexed
table and retain only a small batch/cursor/count marker in wallet metadata. Each
ack atomically advances the marker and wallet head; it no longer rewrites the
whole remaining ciphertext queue. Missing durable records hold the operation.
Legacy single-record/v2 outboxes remain replayable. Completed transport records
are retained on the source; snapshots create the table but omit its already
acknowledged ciphertext history to prevent recursive growth. Nothing removes or
prunes source financial, transport, journal or audit history.

New readers support legacy full snapshots as well as block deltas and indexed
outboxes. Old binaries cannot be presumed compatible with the new formats. Do
not roll wallet/authority state back to make an older binary run.
