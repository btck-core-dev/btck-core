# Exchange wallet deployment and release procedure

Status: reviewable rollout procedure, not a production acceptance receipt.

Separate the wallet process from the mining primary and from the resource budget
of full consensus validation. The wallet can connect to one to eight replaceable
validated nodes through distinct controlled loopback tunnels. A dedicated new
full-node host is an option after measurement, not a wallet requirement. There is
no approved 32 GB wallet minimum or pending order. Measure current-output local
recognition, historical accounting and full-node state independently. Keep the
node and wallet under different service UIDs and private state directories.
The wallet trusts its host/admin and backend node. It does not claim resistance
to a malicious administrator or cryptographic revocation of copied software keys.

## Prepare the independent host

1. Verify host identity, OS, storage, resource limits, firewall and time. Install a
   version-pinned source package with its published hashes. Preserve the package
   and previous versions. Keep RPC on loopback; expose only P2P as appropriate.
2. Obtain a consistent immutable chain source from an approved non-primary
   backup, preserving WAL semantics and provenance. Verify its network identity,
   checkpoint, replay result, canonical anchor, state root and value conservation.
   Never restore wallet state over another live wallet or run fresh unbounded
   synchronization against the mining primary.
3. Run bounded catch-up. Record peer identity, height/hash, gaps, CPU/RAM/swap,
   disk growth and RPC latency. Compare actual canonical anchors with independent
   nodes at the same locator. Do not equate similar tip heights with agreement.
4. Confirm `getInfo.transaction_relay.enabled` and at least one capable peer on
   an upgraded path to a miner. Legacy peers remain compatible for blocks but
   do not relay mempool transactions. A peer count is connectivity evidence,
   not proof of payment delivery.

## Qualify the wallet service

Use the conventional single-active software wallet first. Experimental
journal/anchor services and HSM deployment are not prerequisites for this model.
Provision new private password/token files, owned by the service UID. Do not
reuse committed test material. Initial creation is a one-time operation with
`--create`; the normal service command omits it and fails on a missing database.

The standalone command is `PYTHONPATH=src python3 -m exchange_wallet.server`.
Required options are `--wallet`, `--password-file`, `--rpc-token-file`,
`--node-url`, `--network`, `--min-confirmations`; configure `--node-token-file`
for the authenticated backend and an explicit `--fee-satk` policy. Use the
separate wallet port (default 16112), not the node's RPC port. The mainnet
standalone gate is enabled since 3.2.16; complete the qualification below on
your own deployment before handling customer funds.

Qualify process crash/restart, denied second writer, credential permissions,
node loss, long-gap catch-up and consistent backup/restore. Restored copies must
remain held until independent address/payment accounting is reconciled. Record
the actual old-host/service stop and verify that no second service or scheduled
restore starts. A file lock protects one database, not separate copied hosts.
Do not claim seed revocation or activate a historical backup by editing markers.
The offline `activate-software` procedure implements the conventional trusted-host
model when the authoritative source database survives: it requires a separately
approved digest binding exact wallet/checkpoint/business/location identities and
actual operator stop/restore-control evidence. Both databases must be exclusively
locked, the original remains permanently fenced, and source binding commits before
target release. `retry-software-signed` may only resubmit the persisted original
transaction. See `src/exchange_wallet/SOFTWARE_CUSTODY.md`. This is operator trust,
not exported-seed revocation. Source loss and unresolved financial state still
hold. The mainnet gate and actual deployment qualification remain separate.

## Controlled mainnet business acceptance

Prepare a specific amount, fee, source and recipient plan before approval. Use
only expressly authorized funds and keep customer wallet material private.

1. Allocate a deposit address and verify it survives a real service restart.
2. Submit an ordinary transfer from a separate wallet/node. An upgraded remote
   miner must mine it; the wallet's host must not mine its own acceptance test.
3. Verify the native transaction, canonical execution receipt and confirmation
   policy using a separate observer. Confirm exact credit and fee conservation.
4. Withdraw with a durable business key. Exercise a lost reply and retry the
   same key; verify a single signed TXID and a single recipient payment.
5. Reconcile independent liabilities, wallet reservations, fees and confirmed
   owned UTXOs. Verify catch-up and backup/restore without concurrent signers.

Do not manufacture a mainnet reorganization. Test reorg behavior in isolation.
If any identity, reconciliation or conservation check fails, hold the wallet;
preserve all receipts, WAL and evidence. Keep mining operational. A code rollback
must read current wallet state; it must never restore old financial state.

## Publish and request exchange review

The release must include the actual persistent wallet, node transaction relay,
integration contract, pinned install procedure, source/asset hashes and matching
test results. Keep the retired Mock disabled. Do not enable DEX/bridge features.
Recheck the consensus fingerprint against the approved identity.

Publish from an allowlisted clean staging tree based on current public main.
Review the diff and scan new content for secrets, private topology, local paths,
personal identity and unpublished projects. Retain anonymous commit identity and
use the project's required network route. Preserve release history; do not force
push. Record exact commit, tag and asset hashes, then verify public downloads.

Change readiness wording only to the state established by actual acceptance.
Send an exchange follow-up only when separately authorized, with reproducible
installation, the native RPC contract and independent deposit/withdrawal proof.
Exchange review and any requested operating-history window remain external
decisions; successful software tests do not guarantee listing.
