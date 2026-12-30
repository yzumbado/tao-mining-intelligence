# Snapshot Spine v1 (implementation notes)

Source spec: `.kiro/specs/snapshot-spine-v1/` Revision 3 (REQUIREMENTS, DESIGN, STATE-MACHINE,
TEST-CONTRACT). Status as of 2026-12-30: implemented locally, uncommitted and undeployed. No tests or spec
were edited.

## What was added

- `lambda/src/snapshot/ids.py`: cycle_key, cycle_date, snapshot id, work sort key, expected sha, publication
  seq, snapshot-scoped and snapshot-raw paths, canonical JSON and sha helpers.
- `lambda/src/snapshot/config.py`: `CONFIG|SNAPSHOT_SPINE` fail-closed loader (off | shadow | on), defaults,
  kind gate. Missing/malformed/read error raises after bootstrap. Pre-snapshot environments without the new
  queue env markers resolve missing config as legacy off so the 760 legacy tests keep their off path.
- `lambda/src/snapshot/pin.py`: BlockPin, JSON-RPC client, block-pinned active-netuid read.
- `lambda/src/snapshot/protocol.py`: deterministic light protocol object (canonical JSON + gzip mtime 0),
  full gate_state field set, root netuid 0 sparse policy, expected union observed records, validation.
- `lambda/src/snapshot/ledger.py`: SnapshotLedger over the existing table: open_cycle transaction, controller
  and publish leases, per-stage work claims, success/retry/dead-letter/deadline transactions with snapshot
  ConditionChecks, candidate/day-map/pointer writes, publication/heartbeat helpers.
- `lambda/src/snapshot/validation.py`: manifest, validation checks and findings, missing reason codes,
  frozen publication inputs builder, staleness helper, ConformanceFindings publication from controller.
- `lambda/src/snapshot/controller.py`: hourly tick, pin/expected-at-pin open with FULL_DAY single assignment
  and same-date catch-up, dispatch, seal/W13 deadline marking, classification, separate candidate/day-map
  promotion, supersede and invalid-candidate recovery, heartbeat.
- `lambda/src/snapshot/worker.py`: slim block-pinned worker, shared protocol read with 2-entry cache and
  deny-list, v2 enrichment/fallback, root sparse handling, raw adoption by identity, retry/DLQ transport.
- `lambda/src/snapshot/publication.py`: candidate-driven publication, frozen inputs (30 cycle-date flow
  slots with current snapshot direct, 7-day price window at publication clock), derived SHA re-verification,
  immutable publication objects, pointer commit, always-rewrite stable files (metadata last), compat date
  views for five raw families plus derived rankings/briefings/metrics, S12/S13/S15 handling.
- `lambda/src/snapshot/shadow.py`: cohort comparison with baseline wait and shadow publication dry run.
- `lambda/src/snapshot/liveness.py`: Discovery findings (no pointer after grace, stale current, heartbeat,
  past-deadline or stuck snapshots, legacy ActiveSchedules < 50 in off/shadow), hourly snapshot_status
  read-modify-write refresh.
- `lambda/src/snapshot_controller/handler.py`: controller Lambda entry.
- Handler branches: collector worker and on-mode legacy guard, processor snapshot compute branch with
  snapshot-scoped raw/derived and per-stage attempts, finalizer on-mode candidate publication, discovery
  liveness/status/rollback reseed. Legacy off behaviour is unchanged.
- CDK: `tao-snapshot-controller` (60 s, 256 MB, ARM64, no reserved concurrency, retry_attempts 0), hourly rule
  cron(5 * * * ? *) with target RetryPolicy 0, `tao-collection` ESM to the collector (batch 1), queue/DLQ and
  schedule IAM, alarm swap `tao-schedules-low` -> `tao-pipeline-liveness`, lifecycle rules snapshot-raw/ 90 d
  and snapshots/ 180 d, budget `snapshot_controller` 26. Worst case 375,720 GB-s; 10 alarms; 8 EventInvokeConfigs.

## State and data model (short)

Snapshot states: OPEN -> DISPATCHING -> AWAITING_WORKERS -> SEALING -> VALIDATED -> PUBLISHING -> PUBLISHED;
terminal alternatives OBSERVED, FAILED, SHADOW_COMPLETE, PARTIAL, INVALID, SUPERSEDED. SNAPSHOT_INDEX stays
through VALIDATED/PUBLISHING and is removed at terminal. Candidate/day map are separate conditional writes
after S6, never part of S6. Work states: PENDING/COLLECTING/COLLECT_RETRY_WAIT/COLLECTED/PROCESSING/
PROCESS_RETRY_WAIT/SUCCEEDED/DEAD_LETTERED with independent collect_attempts and process_attempts.

Keys: SNAPSHOT#<id>|META, SNAPSHOT#<id>|WORK#nnnn, SNAPSHOT#<id>|PUBLICATION, SNAPSHOT_CYCLE#<cycle>|META,
SNAPSHOT_INDEX/<cycle>, FULL_DAY#<cycle_date>|META, SNAPSHOT_DAY#<cycle_date>|META, SNAPSHOT_CANDIDATE|LATEST,
SNAPSHOT_POINTER|CURRENT, SNAPSHOT_CONTROL|HEARTBEAT, CONFIG|SNAPSHOT_SPINE. S3: snapshots/<id>/protocol.json.gz,
manifest.json, validation.json, publication_inputs.json, derived/metrics/<n>.json, publication/*.json; raw under
snapshot-raw/<id>/<family>/<n>.json. Site bucket has no snapshot mirror.

## Operator model

Bootstrap before deploying fail-closed code: conditional PutItem of CONFIG|SNAPSHOT_SPINE mode=off with DESIGN
2.7 defaults, read back to verify. Shadow: set mode=shadow; cohort default [0,1,24,35,44,62,109]; require at
least two consecutive SHADOW_COMPLETE snapshots, a ready baseline comparison and shadow publication dry run.
Cutover: set mode=on before the UTC date's attach tick (00:05 or same-date catch-up before 12:00 UTC); first
full tick wins FULL_DAY and only then deletes legacy tao-subnet-* schedules. Do not switch to on after that
date's shadow attach; wait for the next UTC date. Rollback without deploy: mode=off, on_since=null,
force_legacy_reseed=true; Discovery delete/recreates active subnet schedules and clears the flag after all
succeed. Monitoring continues via PipelineLivenessFindings (legacy ActiveSchedules < 50 in off/shadow).

## Gate 3 verification and remediation

The independent Gate 3 code review rejected the first implementation for live-path blockers. The remediation
addresses the reviewer's C1-C3, H1-H8 and M1-M14 findings: worker calls now match bittensor 10.5.0; the pin uses
Timestamp.Now and NetworksAdded at the block hash; shadow evidence is produced from controller sweeps; snapshot
publication refreshes HTML, llms.txt and CloudFront; the controller can publish ConformanceFindings and the S12
write is pointer-guarded; on-mode history writes, sealing status, strict fail-closed config, pin/read failure
handling, deterministic market history, briefing alerts, scoped IAM, consistent reads, stronger validation and
publication inputs rebuild are in place. The metrics.py formula edit was reverted.

Full local test suite after remediation and revision-2 re-review changes: 1118 passed, 2 warnings with
JSII_RUNTIME_PACKAGE_CACHE_ROOT=/tmp/tao-jsii-cache .venv/bin/pytest tests/ -q. The three new test files are
tests/unit/test_snapshot_remediation_contract.py (50), tests/cdk/test_snapshot_remediation_stack.py (3) and
tests/unit/test_snapshot_review_r2_contract.py (5). Six existing test files carry uncommitted test-author
contract fixes (tests/integration/test_snapshot_spine_migration.py, tests/unit/test_execution_budget.py,
test_snapshot_controller.py, test_snapshot_identity.py, test_snapshot_ledger.py, test_snapshot_worker.py); the
spec directory is unchanged. Revision-2 production changes: latest_attempt.state PUBLISHED after publication,
complete stable-view heal after an S12 pointer race (JSON, four HTML pages, full llms, status and compatibility
views), shared pin metadata keeps light pin+build <=12 JSON-RPC calls, null Timestamp.Now pin rejected, missing
block_timestamp is a validation finding, and publication config helpers fail closed. No commit, push, deploy or
AWS write.

## Gate 4 remaining before cutover

Pre-cutover live measurement gate R10.6/I-21: light protocol build <=60 s / 256 MB and <=12 JSON-RPC calls
(the contract test enforces <=12; live re-measurement is still required);
full pass over all expected netuids (147 at latest pin 9,833,941) fits collector 200 / processor 400 and the 5 h deadline;
SN24 and one normal worker <=30 s / 1024 MB; seal/validation tick <=60 s; v2 at an old block no 429 at
concurrency 10; state readable at a >=5 h old block via primary then archive; Finalizer full publication
including the ~870-write compat path (~725 raw copies + 145 derived copies plus normal publication) fits
120 s / 512 MB unchanged, else split/defer compat copies with documented rollback backfill. Then shadow
accumulation, bootstrap verification, operator approval, CDK deploy (user terminal), and post-deploy checks.
