# Production custody decision package — NOT production activation

The current implementation and tests use exportable lab seeds. Their protocol
can stop cooperating writers; it cannot revoke a seed that already exists in an
old database, backup or process. This document specifies the missing production
boundary without changing real wallets, addresses, funds or services.

## Evaluate the existing software model before selecting stronger custody

No HSM purchase or production architecture replacement is mandated by this
package. Two concrete trust models need an explicit review against actual
operations and exchange requirements:

- **A — retain the existing standalone software wallet model.** The authenticated
  wallet process is the sole key-holding service, separate from node and exchange
  frontend. Keep a single active deployment, private service UID/files, protected
  encrypted backups and operator control of all restore-capable credentials.
  Qualify real old-host/process stop-signing and prevent a competing restore from
  being started. This model trusts the custody host/admin and backup controls;
  it does not claim cryptographic revocation of an exported seed or protection
  from a compromised custody administrator. It can be reviewed without changing
  key derivation or moving funds merely to satisfy a hardware preference.
- **B — a stronger non-exportable signer boundary.** Use the target interface below
  only if the actual threat model requires enforcement against software key
  copies or an untrusted host. First prove a compatible actual backend. Existing
  exportable keys do not gain non-exportability merely by being imported; any
  new-key/fund/address migration requires its own concrete authorization.

Neither model has received real deployment/stop-signing qualification in this
task. Choose based on evidence and policy, not by treating a software generation
as hardware fencing or by assuming hardware is automatically necessary.

## Optional model B target boundary

| Component | Holds | Must not receive |
|---|---|---|
| Exchange application | Customer liabilities, stable intent IDs, exact recipient/amount/fee and reconciliation exports | Wallet seed, spend keys, witness owner/admin credentials |
| Scan/RPC broker | Encrypted local ledger; shared view material; public spend descriptor and customer mapping | Master seed or spend scalars |
| Sole signer | Non-exportable spend custody, native derivation and BIP-340 signing; durable intent/result ledger | An unreviewed arbitrary-hash signing command |
| Independent witness | Persistent operation authority and encrypted journal; owner generation/runtime fencing | Wallet spend/view private keys |
| Trusted anchor | Non-rolled-back authority commitment and transition status in a separately enforced trust/failure boundary | A cloneable file masquerading as hardware rollback protection |
| Recovery operator | Independent customer ledger, read-only journal access and approved stop-signing/activation evidence | Permission to clear unknown payments by timeout |

## Signer contract to implement against the chosen backend

The required API is specific to BTC-K, not a claim that an arbitrary HSM supports
it. A backend must demonstrate all of these before it can replace the lab signer:

1. Provision new non-exportable spend custody and return a versioned public wallet
   descriptor plus separately allowed shared view material. Address index mapping
   is durable, deterministic and chain-bound; no implicit network or creation.
2. Accept a fully specified native payment intent, business ID, chain identity,
   selected owned outpoints, recipient, change descriptor, exact amount/fee and
   current witness authorization. Verify the complete transaction policy before
   signing, not merely an arbitrary digest supplied by the broker.
3. Commit the intent fingerprint and exact signed native transaction before return.
   A retry returns the same signature/TXID; changed fields are refused. Enforce
   signer generation and unique active ownership at this custody boundary.
4. Stop signing under a revoked owner before any new owner is enabled. Return
   independently verifiable, durable stop-signing/rotation evidence. Software
   process names, elapsed time and a UI checkbox are insufficient proof.
5. Qualify actual hardware/backend loss, recovery and rollback behavior, with no
   concurrent signer copies. Validate BTC-K child derivation, one-time output
   signing and BIP-340 against the native verification code and independent nodes.

No actual production custody inventory or stop-signing proof has been verified
in this task; no non-exportable backend has been provided for optional model B. The existing seed API cannot be truthfully marked as model B; model A requires
its own real operational qualification. We have not purchased equipment or installed
unreviewed signer firmware/software.

## Existing funds and addresses

Preserve existing wallet databases, WAL, backups, customer mapping and all history.
If the selected policy requires proof that no old private-key copy can spend the
production funds, importing the old seed into a new process does not provide it.
Use newly provisioned custody and new addresses, then plan specifically authorized
asset migration and customer deposit transition. Old addresses need continued
watching/reconciliation; do not drop them or claim their keys were destroyed.

That is a real custody/financial operation. No production seed import, key change,
address replacement, movement of funds or old-host shutdown is included in the
local software changes. Before an approval request, prepare the actual selected
backend, native integration and isolated failure evidence, then a reviewable
amount/address-specific rollout/rollback procedure.

## Optional model B trusted anchor disaster contract

The actual anchor must remain non-cloned/non-rolled-back under the declared
operator and host-failure threat model. Test loss of witness, loss of anchor,
partition, duplicated authority, pending commit, stale restore and revocation.
If both latest authoritative states are lost and no independent monotonic/quorum
proof survives, keep service stopped; do not bless a backup by resetting the epoch.
The local anchor code intentionally refuses that recovery. A production backend
and its actual independent failure domains remain a required external input.

## What can be completed without those external inputs

Source fixes, native Simnet payment/reorg/crash tests, storage/transport deltas,
large synthetic database recovery, restricted Linux validation, private service
examples, interface/reconciliation documentation and rollout preparation. These
are evidenced separately from real custody/production/exchange acceptance.

The remaining review must state which custody model is selected and verify its
actual operational controls. Optional model B additionally requires a qualified
custody/anchor backend. The earlier independent audit predates these
new changes; development self-review is not a replacement independent audit.
