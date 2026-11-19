# Operator-trusted software recovery

This is the conventional trusted-host custody model. It trusts the sole custody
host administrator and backup controls. It does not revoke exported seed copies,
prove that an arbitrary remote host stopped, or implement HSM/quorum fencing.
No source file or test report authorizes real activation. The mainnet wallet gate
remains independently closed until actual rollout acceptance.

Both source and target must be exclusively locked by the offline recovery tool.
The original authoritative source must survive at its sealed location and remain
permanently fenced. A copied source backup is not a substitute. Source loss or
missing/unconfirmed/conflicting financial business records keeps the wallet held.
This boundary is deliberate: never reset markers to bypass it.

The operator first records actual service stop, disabled competing restore jobs,
backup custody and independent review evidence. A private JSON approval must have
exactly these fields:

- `format`: `btck-software-custody-activation-v1`
- `identity`: the four exact wallet chain identity fields
- `wallet_id`: the wallet's recovery ID
- `checkpoint_sha256`: the imported sealed checkpoint digest
- `business_sha256`: the independently supplied business export digest
- `source_location`, `target_location`: SHA256 of each resolved database path
- `trust_acknowledgement`: the exact `SOFTWARE_TRUST` statement in recovery.py
- `controls`: nonempty `review_reference`, `operator`, `backup_custodian`,
  `old_service_stopped_evidence_sha256`, `restore_jobs_disabled_evidence_sha256`

Evidence hashes identify retained actual records; they are not cryptographic
proof of stop-signing. Review the approval independently and retain its SHA256
outside the target. Never generate evidence by copying a test approval or by
claiming an unset service was stopped.

Run `python3 -m exchange_wallet.recovery activate-software` with the existing
wallet/password/network/confirmation/node/source/business/output arguments and
`--operator-approval FILE --operator-approval-sha256 DIGEST`. No online endpoint
exposes this operation. All native ledger, canonical prefix, ownership, business,
reservation and confirmation checks still apply. The source commits its unique
target and approval binding first. A failure between commits resumes only with
the same target and approval; original rows and audit evidence are retained.

For an existing unknown intent, `retry-software-signed` additionally requires
`--request-id`. It validates source, approved business and inputs before binding
and auditing the retry. It submits only the stored original transaction; it does
not sign, issue a replacement business key, release reservations or activate the
target. After canonical confirmation, rerun assessment and activation with the
same approval. A fresh backup requires fresh recovery; it inherits no approval.

Non-value automated fixtures exercise these controls and mainnet dispatch using
Simnet keys. They do not qualify real mainnet custody, production host loss,
actual operator evidence or exchange acceptance. Optional stronger custody remains
a separate choice if the threat model requires enforcement against key copies.
