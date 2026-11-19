# Isolated qualification and deployment preparation

Production gates remain closed. The service examples are reviewable Simnet
preparation; no unit is installed, enabled, restarted or pointed at a real wallet.
Use new private directories and test-only credentials. Never copy a running
SQLite main file without its consistent backup semantics. Retain failed/partial
artifacts, previous manifests, backups, customer records and financial history.

## Reproducible software qualification

From an isolated source copy with src, sdk, tools, params, deploy and tests:

```sh
PYTHONPATH=src:sdk:tools python3 -m unittest \
  tests.test_exchange_wallet_checkpoint_codec \
  tests.test_exchange_wallet_private_files \
  tests.test_exchange_wallet_authority_anchor \
  tests.test_exchange_wallet_journal \
  tests.test_exchange_wallet_recovery \
  tests.test_exchange_wallet_rpc \
  tests.test_dex_and_exchange tests.test_node_daemon_and_rpc \
  tests.test_node_transaction_rpc tests.test_reorg_undo \
  tests.test_stealth_wallet_transfer tests.test_utxo_atomicity \
  tests.test_wallet_security tests.test_x402_signature_enforcement
```

The capacity harness creates entirely new non-value wallets and synthetic rows:

```sh
PYTHONPATH=src python3 tools/qualify_exchange_wallet_capacity.py \
  --output /a/new/private/capacity-run --blocks 1000000 \
  --addresses 1000 --operations 3
```

It tests SQLite/journal storage and exact recovery, not a million valid blocks of
consensus replay, real chain catch-up, real liability accounting or production
throughput. Its output path must not exist. It retains all generated artifacts.
Reported timings and memory are measurements of that workload, not an exchange
SLO. A real long-gap canonical scan and sustained financial workload remain
separate acceptance requirements.

## Native policy contract

The current native node validates fees as input-minus-output and supplies no
sat/vB estimator or replacement RPC. The wallet's explicit per-withdrawal SatK
policy addresses the audit's configurable-fee alternative. Do not invent a fee
market or add Bitcoin RBF/CPFP semantics to consensus for compatibility claims.
Agree actual fee/confirmation, hot/cold and blocked-payment policies with the
exchange; persistent default parameters must match across restarts.

## Monitoring and rollback acceptance to obtain

Monitor held operations, oldest unknown intent, node identity and sync gap,
confirmed balance versus independent customer liabilities, independent journal
head/age, anchor integrity, pending transport cursor, disk/WAL usage, authentication
failures and backup/recovery freshness. Do not log secret values or raw credentials.
Alerts must describe the evidence and stop condition, not automatically clear it.

Before deployment, prove Linux service identity/permissions and isolation,
consistent backup plus independent restore/reconciliation, lost receipts and real
process exits, long disconnect catch-up, capacity and the actual single-active
software-wallet stop/restore procedure. Signer/anchor disaster tests apply when
selecting the optional stronger custody model, not as a hardware prerequisite
for the conventional trusted-host model.
Record before/after native transaction IDs, confirmations and independent-node
receipts for specifically approved mainnet business tests. A node acknowledgement
is not final settlement. Real exchange client acceptance and independent security
review are required before release/P0 closure.

Rollback must preserve current financial/journal/authority state. Rolling code
back to a release that cannot read an incremental checkpoint or indexed outbox is
not a safe state rollback. Keep service held and use a reviewed compatible reader;
never restore old wallet/authority files to make an older binary start.

Credential ownership must match each service UID. Keep witness credentials under
its own private configuration directory and broker credentials under the broker's
private directory. Where both roles need the same witness RPC token, provision
separate mode-0600, single-link files containing that token, owned by each service
UID; do not use symlinks, hardlinks, group-readable files or a single cross-UID
path. The example paths express this split; no real credentials are provisioned.
