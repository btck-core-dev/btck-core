# Ordinary client payment durability

The ordinary CLI and desktop use the same local signed-payment journal. This is
separate from the standalone exchange wallet's existing financial database.
Private keys stay in the encrypted wallet; signed intents are encrypted in the
adjacent `.payments.sqlite3` database and WAL/SHM. TXID, state and canonical locator
metadata remain plaintext in private local files. The journal contains no seed or
private signing key. The local administrator and backup controls remain trusted;
this does not revoke copied software keys or make multiple copied hosts safe.

A wallet operation lock covers canonical scanning, signing, submission and cache
writes across local processes. New signing atomically checks a stable request ID,
refuses changed parameters or another unresolved payment, and persists the exact
signed package before any network write. Unknown/malformed acknowledgements keep
that original transaction and input reservations. A rebuilt cache cannot release
them. Reservations settle only when full canonical deltas identify every original
output and spent input. Reorganizations, including an empty page after a shorter
chain, restore pending state. Cache generations reject stale-session writes and
require synchronization before new signing.

For automated CLI payments always specify a stable `--request-id` on `transfer`.
Repeat it with the same destination/amount/fee to retrieve or resend the original;
changed parameters fail. If omitted, a random ID is generated and persisted.
Use `retry-transfer WALLET --request-id ID` to resubmit the saved original package.
The GUI exposes **RETRY SAVED** after synchronization and asks the user to review
the stored request, TXID and recipient. Neither path creates a new signature on a
retry. Creating a second business ID is not a retry. A confirmed saved request
returns its existing TXID. Unknown outcomes never clear merely because time passes.

Keep the encrypted wallet and all its payment records. Seed-only backup restores
spending keys, not the private payment business history. While the wallet is
available, `backup-payments WALLET --out NEW_PRIVATE_FILE` uses SQLite's consistent
backup API so WAL state is included; the destination must not exist. Retain that
backup with the independently protected encrypted wallet and operational records.
Never copy only the main SQLite file, overwrite newer intent records with an old
backup, remove an unresolved row, or start a second restored signer. Source/backup
loss requires operator reconciliation; a blank replacement journal is not proof
that no payment was submitted. Failed cache temporary files and audit evidence
are retained. No automated cancellation or hold-clear command is provided.

This implementation and its Simnet/process/HTTP tests are review evidence, not
actual mainnet deployment or a signed desktop installation receipt. External audit
is the final review under the operator's release policy.
