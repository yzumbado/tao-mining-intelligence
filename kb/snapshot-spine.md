# Snapshot Spine v1 (implementation notes)

Source spec: `.kiro/specs/snapshot-spine-v1/` Revision 3 (REQUIREMENTS, DESIGN, STATE-MACHINE,
TEST-CONTRACT). Status as of 2026-12-30: the code is committed as `d94afed` and deployed to stack TaoPipeline
(`UPDATE_COMPLETE` 13:56 UTC) in **shadow** mode. Tests are committed with Gate 3.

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

Full local test suite after remediation, revision-2 re-review changes, Gate 4 R4.9 archive fallback hardening
post-shadow fixes and the 2026-12-31 alarm coverage adjustment: 1147 passed, 2 warnings with JSII_RUNTIME_PACKAGE_CACHE_ROOT=/tmp/tao-jsii-cache
.venv/bin/pytest tests/ -q. The six new test files are tests/unit/test_snapshot_remediation_contract.py (50),
tests/cdk/test_snapshot_remediation_stack.py (3), tests/unit/test_snapshot_review_r2_contract.py (5),
tests/unit/test_snapshot_archive_fallback.py (12), tests/unit/test_snapshot_post_shadow_fixes.py (13) and
tests/cdk/test_alarm_coverage.py (4). The 2026-12-31 alarm coverage adjustment is local only (commit
`ed0bdb2`, array-form fix uncommitted): one `tao-dlq-not-empty` metric-math alarm using
`MAX([FILL(m_collection, 0), FILL(m_process, 0)])` replaces the two per-DLQ alarms and
`tao-snapshot-controller-errors` is added, keeping 10 alarms with existing thresholds and SNS actions. The
first deploy attempt was rejected by CloudWatch for positional MAX and rolled back; the array form was
validated read-only with CloudWatch GetMetricData (12 datapoints). Production still has the old 10-alarm
composition from `c9ee123` until a later successful deploy.
Six existing test files carry test-author
contract fixes committed with Gate 3 (tests/integration/test_snapshot_spine_migration.py, tests/unit/test_execution_budget.py,
test_snapshot_controller.py, test_snapshot_identity.py, test_snapshot_ledger.py, test_snapshot_worker.py); the
spec is updated for the 2026-12-31 alarm coverage adjustment (REQUIREMENTS R11.3, DESIGN 8.3 and 12). Revision-2 production changes: latest_attempt.state PUBLISHED after publication, finite ROI sentinel 9999.0,
complete stable-view heal after an S12 pointer race (JSON, four HTML pages, full llms, status and compatibility
views), shared pin metadata keeps light pin+build <=12 JSON-RPC calls, null Timestamp.Now pin rejected, missing
block_timestamp is a validation finding, and publication config helpers fail closed. Gate 3 was committed and
pushed as `5e16728`; no deploy or AWS write.

## Gate 4 local measurements (2026-12-30, read-only public RPC)

Run `.venv/bin/python scripts/snapshot_gate4_measure.py light|worker|oldblock|all`. Evidence lands under
`output/snapshot-gate4-*.json` (gitignored). At finalized block 9,833,941 (spec_version 604, 147 expected
netuids 0..146):

- Light pin+build: 10 JSON-RPC calls (11 including the worker-owned root v2 check), 6.88 s, 56.8 MB peak
  RSS, no validation findings. All non-root expected netuids have weights, measured burn and
  emission-enabled. Root weights are absent with burn `not_applicable` /
  `root_subnet_no_miner_burned_storage`; `get_subnet_emission_weights_v2(0)` returns the full vector.
  Passes <=60 s / 256 MB / <=12 calls.
- Real bittensor 10.5.0 worker: SN24 9.68 s and SN1 9.33 s, peak 195.5 MB, all five families present and
  no quality flags. Passes <=30 s / 1024 MB.
- Old block 9,832,441 (1,500 blocks, about 5 h, back): the primary returned `UnknownBlock: State already
  discarded`; the archive (`archive.chain.opentensor.ai`) served `Timestamp.Now` and all ten concurrent
  v2 calls in 0.685 s with no 429. Archive availability passes; primary retention is below 5 h at this head.
- R4.9 archive fallback (Gate 4 hardening, implemented): the worker tries the primary `AsyncSubtensor()` and,
  on a retryable primary read failure (metagraph/storage/delegate/hyperparameters/price/v2 exceptions),
  retries the same pinned block number and block hash through explicit `AsyncSubtensor(network="archive")`.
  Terminal protocol errors (PROTOCOL_RECORD_MISSING, EMISSION_WEIGHTS_MISSING, PROTOCOL_BURN_MISSING) construct
  neither primary nor archive; a metagraph block-pin violation never re-pins and becomes BLOCK_PIN_VIOLATION;
  primary success makes no archive connection; both failing follows the existing retry/dead-letter path
  (BLOCK_UNAVAILABLE); no all-subnet calls are made in either connection. bittensor's `archive_endpoints`
  auto-retry did not switch on the node's `UnknownBlock` wording, while an explicit
  `AsyncSubtensor(network="archive")` read did succeed.

## Gate 4 deployment and shadow start (2026-12-30)

- Bootstrap mode=off with a conditional PutItem and read-back through the production loader; the deployed
  controller returned `{"status":"disabled","mode":"off"}` when invoked manually. CDK deployed commit
  `d94afed`; stack TaoPipeline is `UPDATE_COMPLETE` (13:56:31 UTC). The stack has 10 alarms, 8
  EventInvokeConfigs and 144 legacy `tao-subnet-*` schedules.
- Config switched to shadow at about 13:59 UTC. First scheduled tick at 14:05 UTC: 6.963 s, 101 MB, protocol
  snapshot `snap-20261230T14Z-b9833941` OBSERVED (expected 0, 146 observed, S3 SHA matches the DDB record),
  heartbeat written. This is the live light-build measurement.
- Discovery at 14:24:24 UTC ran 23.465 s / 213 MB and published PipelineLivenessFindings 0; the liveness
  alarm is OK. Deployed bittensor 10.3.2 worker smoke: SN24 9.25 s, SN1 9.04 s, 196 MB; archive network
  metagraph read at block 9,832,441 succeeded.
- Shadow cohort is [0,1,24,35,44,62,109]. The 12:00 UTC catch-up cutoff had already passed, so no shadow attach
  opened on 2026-12-30. The first daily shadow attach at 00:05 UTC on 2026-12-31 produced
  `snap-20261231T00Z-b9838122` as INVALID with 3 findings at `roi_estimate.days_to_recoup` for netuids
  44/62/109; all 7 workers succeeded. A read-only scan of all 146 derived docs for 2026-12-30 found the same
  path non-finite on 44 netuids and no other non-finite field. Root cause: `MetricsEngine.compute_roi_estimates`
  returned `float("inf")` for no earning miners, non-positive alpha price, or overflowing division.
- Post-shadow fixes deployed in `c9ee123` at 2026-12-31 15:53-15:55 UTC: `DAYS_TO_RECOUP_UNAVAILABLE = 9999.0`
  for non-recoverable/non-finite ROI results (finite values unchanged; matches the legacy Finalizer ranking
  value), Discovery same-snapshot `latest_attempt` state refresh (never regresses PUBLISHED to PUBLISHING or
  replaces a newer site attempt), and ActiveSchedules scheduler pagination. The stack is UPDATE_COMPLETE,
  config is shadow, 10 alarms are OK and the suite is 1147 passed. The next required shadow cycles are 1 Jan
  and 2 Jan 2027 00:05 UTC; earliest cutover is 2027-01-03 00:05 UTC if both reach SHADOW_COMPLETE with ready
  comparison/dry run and the remaining gates pass. The failed 2026-12-31 FULL_DAY slot is not reusable.
  Comparisons wait for the legacy baseline after the 06:00 UTC Finalizer.
- Discovery at 16:24 UTC verified the fixes in production: the site `snapshot_status.json` latest_attempt is
  INVALID, sealed 01:05 UTC, findings 3; ActiveSchedules is 146 matching the actual 146 legacy schedules;
  PipelineLivenessFindings 0; all 10 alarms OK. The status latest_attempt carries the ledger's PK/SK extra
  attributes, a harmless cleanup candidate. The site has no current pointer, as expected in shadow.
- Post-deploy `scripts/validate_chain_assumptions.py` passed 15/15 at about 14:29 UTC and again at about 15:58
  UTC after the post-shadow fix deploy. The 18:00 UTC legacy Finalizer with `c9ee123` succeeded (147 rankings,
  all_passed, 69.7 s / 150 MB), and `scripts/validate_all_metrics.py` passed after it.

## Gate 4 remaining before cutover

- Full pass over all expected netuids (147 at the latest pin) fits the collector 200 / processor 400
  invocation budget and the 5 h deadline. Shadow covers only 7 netuids, so this still needs its own
  measurement.
- Seal/validation tick <=60 s.
- Finalizer full publication, including the ~870-write compatibility path (~725 raw copies + 145 derived
  copies plus normal publication), fits 120 s / 512 MB unchanged. Otherwise split or defer compat copies
  with documented rollback backfill. Shadow dry runs cover 7 netuids and do not measure this.
- Two consecutive shadow cycles (the next required windows are 1 Jan and 2 Jan 2027 00:05 UTC after the
  2026-12-31 INVALID shadow attempt) with a ready baseline comparison and shadow publication dry run.
- Cutover at a 00:05 UTC attach window after the shadow gate: set mode=on before the tick, win FULL_DAY,
  delete legacy schedules only then, publish at 06:00, verify, and run the post-deploy validators.
- Rollback: mode=off, on_since=null, force_legacy_reseed=true.
