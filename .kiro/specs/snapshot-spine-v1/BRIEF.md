# Snapshot Spine v1: Gate 0 brief

Date: 2026-12-27 (UTC). The user approved moving from the per-subnet collection architecture to a snapshot-first architecture and accepted the independent-agent SDLC in the conversation of 2026-12-26.

## Problem

The current Collector is a per-subnet loop. Each of roughly 145 Collector invocations calls global all-subnet APIs
(`get_all_credited_flow`, `get_all_emission_gate_info`, `get_flow_params`) and filters out one subnet. There
is no shared snapshot identity, per-subnet source blocks differ, retries wait a 26-hour cooldown, and the
Finalizer silently falls back up to selected earlier days. SN24 timed out at 30 s and 1022 MB on 2026-12-25;
10 of 145 rows were still old-schema after the first post-deploy Finalizer. The same architecture also leaves
the per-subnet Collector too heavy for a higher cadence.

## Goal

Build Snapshot Spine v1: a snapshot ledger, a shared protocol snapshot fetched once per cycle, snapshot-aware
per-subnet workers, and queue-based retry/missing status. The first vertical slice must prove that one
failed subnet can be retried without redoing the whole snapshot and that no stale old payload is silently
reused as current.

## Approved scope summary (from the conversation)

In: snapshot record and snapshot-level state; per-subnet work state; global protocol snapshot fetched once;
snapshot ID passed to each subnet worker; worker stops calling all-subnet batch APIs; queue-based retry,
lease expiry, attempt limit, dead letter and partial snapshot status; snapshot manifest/freshness; hourly
global protocol snapshot initial cadence; shadow run then cutover; migration and rollback.

Out: new scoring formulas, new data fields beyond the shared snapshot, full W1 data dictionary/agent API,
full all-subnet per-epoch metagraph scan, Step Functions or a container platform, external provider as primary.

## Constraints

- Existing AWS account 651484323929, us-east-1, Lambda/S3/DynamoDB/SQS/EventBridge only.
- Worst-case Lambda GB-s must remain <= 400,000/month in the CDK cost test; do not loosen caps/timeouts casually.
- 10 CloudWatch alarms maximum; avoid new alarms unless justified.
- Monthly budget alert is $1. Avoid new paid services.
- Preserve existing 760 tests and existing output fields; migration must be shadowed and rollbackable.
- Any score/semantics change needs explicit sign-off. This slice must not change scoring.
- Snapshot rows must be block-pinned; retry uses the same snapshot/block; if unavailable mark partial, never mix blocks.
- No stale fallback may be presented as current. Missing/partial must be explicit.
- Agents do not self-review: spec author, spec reviewer, test author, code author, code reviewer, post-deploy analyst are separate.

## Acceptance themes for the spec

- Every allowed snapshot and per-subnet transition, with atomic ownership conditions.
- Idempotency from repeated SQS delivery; worker crash after S3 write; controller crash after dispatch.
- Lease expiry and re-claim; retry backoff, attempt limit, dead letter; no lost work.
- Snapshot cannot become COMPLETE while expected subnets are missing; partial is visible and cannot silently become complete.
- Worker fetches per-subnet data only; no all-subnet API calls in the per-subnet path (testable budget).
- Snapshot ID ties global state, every work record, manifest, validation and publication.
- Costed under the existing free-tier ceiling; defines how hourly protocol snapshots fit.
- Shadow comparison and cutover/rollback plan.

## Evidence

See .kiro/steering/handoff.md, kb/data-readiness-improvement-plan-2026-12-25.md, the four
output/data-readiness-*.md audits, output/status-check-2026-12-26.md, and the current code.
