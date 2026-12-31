---
inclusion: always
---

# Agent Handoff: TAO Mining Intelligence Pipeline

## Snapshot Spine v1 post-shadow fix deployment (2026-12-31, stack UPDATE_COMPLETE, mode=shadow)

The first daily shadow attach at 00:05 UTC on 2026-12-31 produced `snap-20261231T00Z-b9838122` as INVALID with
3 findings at `roi_estimate.days_to_recoup` for netuids 44/62/109; all 7 workers succeeded. A read-only scan of
all 146 derived docs for 2026-12-30 found the same path non-finite on 44 netuids and no other non-finite field.
The root cause was `MetricsEngine.compute_roi_estimates` returning `float("inf")` for no earning miners,
non-positive alpha price, or overflowing division.

Deployed commit `c9ee123` to stack TaoPipeline. The stack reached `UPDATE_COMPLETE` at 2026-12-31T15:53:19Z
with the final event at 15:55:00Z (deployment 104 s). Fixes live: `DAYS_TO_RECOUP_UNAVAILABLE = 9999.0` for
non-recoverable/non-finite ROI results (finite values unchanged; matches the legacy Finalizer ranking value),
Discovery `refresh_snapshot_status` updating the same snapshot's `latest_attempt` when its ledger state advances
(without regressing PUBLISHED to PUBLISHING or replacing a newer site attempt), and Discovery
`_publish_health_metrics` paginating all `list_schedules(NamePrefix="tao-subnet-")` pages. The local suite is
1147 passed and the independent review approved. Config remains `mode=shadow`; the stack has 10 alarms, all OK.
The failed 2026-12-31 FULL_DAY slot remains INVALID and cannot be reused. The local 2026-12-31 alarm coverage
adjustment (commit `ed0bdb2`, array-form fix uncommitted) replaces the two per-DLQ alarms with one
`tao-dlq-not-empty` metric-math alarm using `MAX([FILL(m_collection, 0), FILL(m_process, 0)])` and adds
`tao-snapshot-controller-errors`, keeping 10 alarms with existing thresholds and SNS actions. The first deploy
attempt was rejected by CloudWatch for positional MAX and rolled back; the array form was validated read-only
with CloudWatch GetMetricData against the real SQS metrics (12 datapoints). Production still has the old
10-alarm composition from `c9ee123` until a later successful deploy.

Post-fix `scripts/validate_chain_assumptions.py` ran at about 15:58 UTC and passed 15/15.

Discovery at 16:24 UTC verified the fixes in production: `snapshot_status.json` latest_attempt is INVALID,
sealed 01:05 UTC with 3 findings; ActiveSchedules is 146 (matching the actual 146 legacy schedules);
PipelineLivenessFindings is 0; all 10 alarms are OK. The status latest_attempt also carries the ledger item's
PK/SK attributes as harmless extra fields, a cleanup candidate. The site status still has no current pointer,
as expected in shadow.

The 18:00 UTC legacy Finalizer with the fixed image succeeded: 147 rankings, all_passed, 69.7 s / 150 MB. The
post-fix `scripts/validate_all_metrics.py` rerun passed. The 1 Jan 00:05 UTC shadow snapshot is the first
post-fix daily cycle, then 2 Jan. Earliest cutover is 2027-01-03 00:05 UTC if both cycles reach SHADOW_COMPLETE
with ready comparison and dry run and the remaining gates pass. The full 147-netuid pass, seal/validation tick
and full Finalizer ~870-write publication gate remain unmeasured.

## Snapshot Spine v1 Gate 4 deployment and shadow start (2026-12-30, stack UPDATE_COMPLETE, mode=shadow)

Deployed commit `d94afed` to stack TaoPipeline with CDK. The stack reached `UPDATE_COMPLETE` at
2026-12-30T13:56:31Z (deployment 175 s). `tao-snapshot-controller` (60 s / 256 MB / ARM64, retry 0), the hourly
rule cron(5 * * * ? *) with target retry 0, the collection-queue ESM batch 1, the alarm swap to
`tao-pipeline-liveness`, the lifecycle split and budget cap 26 are live. The stack has 10 alarms and 8
EventInvokeConfigs; 144 legacy `tao-subnet-*` schedules remained at deploy (146 by 2026-12-31). The Lambda image pins bittensor 10.3.2; real
worker smoke in that version read SN24 in 9.25 s and SN1 in 9.04 s at 196 MB, and
`AsyncSubtensor(network="archive")` read metagraph block 9,832,441.

Order: the `CONFIG|SNAPSHOT_SPINE` mode=off item was written with a conditional PutItem and read back through
the production config loader before the deploy. The deployed controller, invoked manually in off mode, returned
`{"status":"disabled","mode":"off"}`. Config was switched atomically to shadow at about 13:59 UTC. The first
scheduled tick (14:05 UTC) completed in 6.963 s / 101 MB and wrote protocol snapshot
`snap-20261230T14Z-b9833941` (kind=protocol, expected 0, 146 observed, state OBSERVED, SHA verified by reading
the S3 object), with SNAPSHOT_CONTROL|HEARTBEAT complete. Discovery at 14:24:24 UTC ran 23.465 s / 213 MB and
published PipelineLivenessFindings 0; the alarm moved to OK. Evidence is in
`output/gate4-shadow-first-tick.txt` and `output/gate4-discovery-liveness.txt`.

Shadow schedule: the 12:00 UTC catch-up cutoff had already passed when shadow was set, so no shadow attach
opened on 2026-12-30. The first daily shadow attach at 00:05 UTC on 2026-12-31 produced
`snap-20261231T00Z-b9838122` as INVALID with 3 findings at `roi_estimate.days_to_recoup` for netuids 44/62/109;
all 7 workers succeeded. A read-only scan of all 146 derived docs for 2026-12-30 found the same path
non-finite on 44 netuids and no other non-finite field. The cohort is [0,1,24,35,44,62,109]. Shadow
comparison waits for that date's legacy baseline from the 06:00 UTC Finalizer. The root cause was
`MetricsEngine.compute_roi_estimates` returning non-finite `float("inf")` for no earning miners,
non-positive alpha price, or overflowing division. Local fix: named `DAYS_TO_RECOUP_UNAVAILABLE = 9999.0`
sentinel for non-recoverable/non-finite results (finite values unchanged; same value the legacy Finalizer
already emits in ranking output), Discovery status refresh updating the same snapshot's latest_attempt when
its ledger state advances while never regressing PUBLISHED to PUBLISHING or replacing a newer site attempt,
and ActiveSchedules scheduler pagination. These fixes are live in `c9ee123`, deployed 2026-12-31 15:55 UTC;
see the post-shadow fix section above. Now that the fixes are live, the next required shadow cycles are 1 Jan
and 2 Jan 2027 00:05 UTC; earliest cutover is 2027-01-03 00:05 UTC if both cycles reach
SHADOW_COMPLETE with ready comparison/dry run, and the remaining full 147-netuid pass, seal/validation tick
and full Finalizer ~870-write publication gate measurements pass (shadow covers only the 7-netuid cohort).
Rollback: mode=off, on_since=null, force_legacy_reseed=true.

Post-deploy validation: `scripts/validate_chain_assumptions.py` passed 15/15 at about 14:29 UTC and again at
about 15:58 UTC after the post-shadow fix deploy. The 18:00 UTC legacy Finalizer with the fixed image succeeded
(147 rankings, all_passed, 69.7 s / 150 MB), and `scripts/validate_all_metrics.py` passed after it. The
full-pass and full-publication gates cannot be measured by the 7-netuid shadow cohort and need an explicit
plan before cutover.

## Snapshot Spine v1 Gate 3 implementation and review remediation (2026-12-30, code committed 5e16728)

The approved Revision 3 Snapshot Spine design (`.kiro/specs/snapshot-spine-v1/`) is implemented,
committed as `5e16728` and deployed in the Gate 4 section above. New modules: `lambda/src/snapshot/` (ids, config, pin, protocol, ledger,
validation, publication, controller, worker, shadow, liveness) plus `lambda/src/snapshot_controller/handler.py`.
Handler branches: collector worker, processor snapshot branch, finalizer candidate publication, Discovery
liveness/status refresh and rollback reseed. CDK: `tao-snapshot-controller` (60 s / 256 MB / ARM64, no
reserved concurrency, retry_attempts 0), hourly rule cron(5 * * * ? *) with target RetryPolicy 0,
`tao-collection` ESM batch 1 to the collector, queue/DLQ and schedule IAM (ListSchedules on the schedule-group
ARN, DeleteSchedule on schedule/default/tao-subnet-*), alarm swap `tao-schedules-low` -> `tao-pipeline-liveness`
(PipelineLivenessFindings, Maximum, 1 h, threshold 1, TreatMissingData breaching), lifecycle split
snapshot-raw/ 90 d and snapshots/ 180 d, budget `snapshot_controller` 26, and namespace-conditioned
`cloudwatch:PutMetricData` on the controller. Worst-case CDK total remains 375,720 GB-s, alarms stay 10,
EventInvokeConfigs = 8.

Gate 3 independent code review remediation (all production code, CDK and docs updated; tests/spec not edited
by production changes):
- C1 worker real bittensor 10.5.0 API: `AsyncSubtensor()` with no pin args; `metagraph(netuid, block=pin.number)`
  with returned-block assertion; `substrate.query(..., block_hash=pin.hash)` without the unsupported `block`
  kwarg; v2 through `substrate.runtime_call('SubnetInfoRuntimeApi','get_subnet_emission_weights_v2',[netuid],
  block_hash=pin.hash)` when the SDK method is absent. Storage read failures raise and are retried/dead-lettered;
  metagraph block mismatch raises terminal BLOCK_PIN_VIOLATION; v2 exceptions are retryable (only a completed
  None uses the fallback).
- C2 controller active set read via `SubtensorModule.NetworksAdded` (`state_getKeysPaged` in the JSON-RPC
  client / `get_all_subnets_netuid` on the SDK), replacing the nonexistent runtime method. Live read-only check
  at finalized head 9,833,941 returned 147 active netuids including 0.
- C3 block timestamp via `Timestamp.Now` storage at the pinned hash (pin, protocol object, snapshot record);
  live check returned timestamp 1,798,611,744,000 ms. Header timestamp is no longer assumed.
- H1 shadow comparison and publication dry run are wired from controller sealing/sweep via a SNAPSHOT_SHADOW
  latest marker; dry run uses the same frozen publication inputs and comparison includes ranking output and
  legacy baseline wait; no pointer/candidate/site writes.
- H2 snapshot publication refreshes HTML pages (index, rankings, briefing, strategy), full legacy llms.txt,
  and one CloudFront `/*` invalidation after PUBLISHED; stable JSON metadata remains last.
- H3 controller has namespace-conditioned cloudwatch:PutMetricData and still publishes ConformanceFindings at
  sealing.
- H4 S12 PUBLISHED write is conditional on SNAPSHOT_POINTER|CURRENT holding this snapshot via a transaction
  ConditionCheck; pre-stable pointer recheck and supersede/heal path prevent older stable views winning.
- H5 Processor snapshot branch writes daily stake/emission history in mode=on only before taoflow_health;
  shadow writes neither.
- H6 snapshot_status is written at sealing/classification (non-shadow) with the latest attempt and missing
  netuids, recorded in SNAPSHOT_CONTROL|LATEST_ATTEMPT; Discovery refresh rebuilds current/latest_attempt when
  the file is absent or ledger has a newer attempt, otherwise preserves latest_attempt.
- H7 BLOCK_PIN_VIOLATION is raised on metagraph block mismatch; storage/delegate read errors propagate
  (no zero-fill); absent storage stays None via an explicit sentinel.
- H8 config requires an explicit type-checked mode, strict booleans/numerics and fails closed on missing or
  malformed items; the pre-snapshot fallback is constrained to non-production table names without deployment
  markers, so deployed/production-shaped tables fail closed even if markers are trimmed.
- M1-M14: v2 exceptions retry; snapshot market-history window frozen at snapshot.created_at; metrics.py change
  reverted (future-dated registration filter scoped to processor inputs); briefing alerts restored; seal/deadline
  guards strengthened (S5 query-equivalent counts with preserved advisory mismatch evidence; W13 never classifies
  non-terminal work); candidate promoted same tick after VALIDATED; work metadata/dispatch updates carry the
  snapshot-active ConditionCheck; site-bucket IAM scoped to data/snapshot_status.json; ledger decision reads use
  ConsistentRead; validation/manifest cover finite required fields, root policy, chain-data protocol fields,
  protocol snapshot-id mismatch, actual ranking row count and root burn/source metadata; protocol root burn is
  independent of weights and required presence is restricted to expected netuids; missing publication inputs
  rebuild deterministically and verify sha; DLQ repair sends the standard snapshot_subnet_dlq body; Discovery
  validates config before budget/chain/state writes.

Test state after remediation, revision-2 re-review changes, Gate 4 R4.9 archive fallback hardening and
post-shadow fixes and the 2026-12-31 alarm coverage adjustment: 1147 passed, 2 warnings
(`JSII_RUNTIME_PACKAGE_CACHE_ROOT=/tmp/tao-jsii-cache
.venv/bin/pytest tests/ -q`). Six new test files are present:
tests/unit/test_snapshot_remediation_contract.py (50), tests/cdk/test_snapshot_remediation_stack.py (3),
tests/unit/test_snapshot_review_r2_contract.py (5), tests/unit/test_snapshot_archive_fallback.py (12),
tests/unit/test_snapshot_post_shadow_fixes.py (13) and tests/cdk/test_alarm_coverage.py (4). Six existing test files carry test-author
contract fixes (committed with Gate 3: tests/integration/test_snapshot_spine_migration.py, tests/unit/test_execution_budget.py,
test_snapshot_controller.py, test_snapshot_identity.py, test_snapshot_ledger.py, test_snapshot_worker.py).
The spec is updated for the 2026-12-31 alarm coverage adjustment (REQUIREMENTS R11.3, DESIGN 8.3 and 12). Revision-2 production changes: latest_attempt.state is updated to PUBLISHED
in site snapshot_status and SNAPSHOT_CONTROL|LATEST_ATTEMPT after a successful publication; the S12 race heal
restores the complete winner stable set (JSON, four HTML pages, full llms, status and compatibility views);
controller pin metadata (block timestamp/spec version/header) is shared into protocol build so the light
pin+build stays <=12 JSON-RPC calls (covered by a contract test, live re-measurement still required); a null
Timestamp.Now pin is rejected and missing snapshot block_timestamp is a validation finding; publication config
helpers fail closed instead of defaulting to 26 h. Gate 3 was committed and pushed as `5e16728`. Gate 4 then
deployed `d94afed` and is recorded in the deployment section above. The remaining full-pass, seal-tick and
Finalizer publication measurements, two shadow cycles and cutover are tracked there and in
`kb/snapshot-spine.md`. Rollback: mode=off, on_since=null, force_legacy_reseed=true.

Gate 4 local measurements (2026-12-30, read-only public Finney; evidence in `output/snapshot-gate4-*.json`):
at finalized block 9,833,941 (spec_version 604, 147 expected netuids) the light pin+build used 10 JSON-RPC
calls, 6.88 s and 56.8 MB with no validation findings, and the required-presence check passed with only netuid
0 sparse (weights absent, burn not_applicable, v2 root weights present). The real bittensor 10.5.0 worker
read SN24 in 9.68 s and SN1 in 9.33 s at 195.5 MB with all five families and no quality flags. At the
1,500-block-old block 9,832,441 the primary had already discarded state (`UnknownBlock`) while the archive
served Timestamp.Now and all ten concurrent v2 calls with no 429. R4.9 archive fallback is now implemented as
a Gate 4 hardening change: the worker tries primary `AsyncSubtensor()` first, and on a retryable primary read
failure retries the same pinned block number/hash through explicit `AsyncSubtensor(network="archive")`;
terminal protocol errors and BLOCK_PIN_VIOLATION do not fall back or re-pin, primary success makes no archive
connection, and if both fail the existing retry/dead-letter path records BLOCK_UNAVAILABLE. bittensor's
`archive_endpoints` auto-retry did not trigger on the node's UnknownBlock wording, while explicit
`AsyncSubtensor(network="archive")` reads succeeded.

## Who Is the User

- SDM at Amazon, strong software development knowledge
- Wants a partnership, not a boss/subordinate dynamic; push back when something is wrong
- Values rigorous thinking; proactively identify gaps, don't wait to be asked
- Prefers working backwards from usage scenarios
- Communicates in English (native Spanish speaker)
- Uses Kiro as the primary development environment

## Working Style & Expectations

- **Don't be a yes-man**: Challenge assumptions, identify what's missing, suggest improvements
- **Proactive**: If you see a gap (security, testing, architecture), raise it immediately
- **Research before answering**: This is a niche domain (Bittensor). Validate claims against live data
- **Keep documents in sync**: When you change requirements, update design, KB, and tasks too
- **TDD is mandatory**: Write property test FIRST, then implement, then verify
- **Validate assumptions with live data**: The Bittensor SDK has surprises (fields removed, types changed)
- **Commit frequently**: After completing a phase or fixing a bug, commit. Push only when asked.
- **Visual explanations**: for complex information the user wants a self-contained, visually rich HTML page (see the `*.html` files in the repo root for the style).
- **Never deploy, commit or push without the user's approval.** Approval can be given once for a named batch of work.

## START HERE: current state (updated 2026-12-26 03:32 UTC, a54a682 deployed)

**POST-DEPLOY INCIDENT, FIXED (2026-12-26 03:32 UTC).** The first scheduled Finalizer after deployment, at
2026-12-25 18:00 UTC, failed after 65.3 s with `PermissionError: [Errno 13] Permission denied:`
`/var/task/src/state/item_size.py`. The new module was 100644 in git but 600 on the working filesystem; Docker
preserved that mode and the Lambda runtime could not read it. No ranking or site upload happened, so the site
remained at the 06:00 UTC output. Fix: chmod 644 the two new Lambda modules and add `RUN chmod -R a+rX`
after COPY in `lambda/Dockerfile` (commit `a54a682`), then redeploy at 03:28:21 UTC. A manual Finalizer
invocation at 03:29:36 UTC then succeeded: 145 rankings, conformance all_passed, duration 64,452 ms. The live
site is now generated 2026-12-26 03:29:36 UTC with 145 rows and 32 ranking keys. 135/145 rows have the new
protocol fields; 10 still carry pre-deploy payloads (140,130,131,129,24,132,133,143,134,142). One Collector
invocation timed out at 19:50 UTC (SN24, 30 s, 1022 MB); it is one of those 10. `validate_all_metrics.py` is
5/5 and `validate_chain_assumptions.py` 15/15 after recovery. The 12-26 Finalizer budget is 1/2 after the
manual run, leaving the 06:00 UTC scheduled run. Taostats tolerance failures remain as below.


**CURRENT DEPLOYMENT (2026-12-26 03:28 UTC).** Production runs `a54a682` (`UPDATE_COMPLETE`). The user approved
the MinerBurned score change and the deployment is live. It includes the data-quality fixes, v440-v602 protocol
collection, Phase 2 MinerBurned/ranking guard and the archive-price validation fallback. 760 tests pass;
pre-deploy `validate_all_metrics.py` was 5/5 and `validate_chain_assumptions.py` 15/15. The prior `99ab7fd`
deployment had fixed the 2026-12-24 Finalizer overflow.

**R2.7 GATE PASSED 2026-12-25.** On the deployed Collector, SN62 request `58037e24-6c15-45b4-90c9-e17dc06f784d`
ran 14,636.84 ms at 229 MB max memory (billed 17,415 ms, init 2,777.72 ms); SN1 request
`d884aa50-2af1-42e1-a8a9-a71106c033fe` ran 10,915.25 ms at 266 MB. Both returned StatusCode 200 with no
FunctionError; limits remain 30 s / 1024 MB. Fresh 2026-12-25 derived metrics for both subnets include
MinerBurned-derived `incentive_burn`, `owner_incentive_diagnostic`, `emission_weights`, `emission_gate_info`,
`credited_flow` and `gate_state`. Evidence: `output/r2.7-timing-gate-2026-12-25.json`.

**Live Taostats check after the refresh (block 9,798,252)**: 102 pass / 20 warn / 2 fail / 23 skip. The two
failures are one subnet's derived `validator_root_share` and `validator_alpha_share`, off by about 1.46e-6
against the 1e-6 provisional tolerance. Tolerance calibration is still open. The Finalizer budget for
2026-12-25 is 1/2 already used at this checkpoint; the next scheduled run is 18:00 UTC.

**Next plan:** `kb/data-readiness-improvement-plan-2026-12-25.md` (Data Foundation v1). The W0 deployment is live; one validation tolerance remains open. Next
is W1 (canonical data contract).

**Data-quality batch (deployed 2026-12-26 in a54a682; built 2026-12-24).** `validate_all_metrics.py` now passes all 5
reference subnets: it excludes the owner burn neuron from the miner set and reads the price at the snapshot's
source block. Net TAO flow now uses daily differences of live cumulative `SubnetTaoFlow` (RAO to TAO), not
alpha-stake history; `SubnetEmaTaoFlow` is frozen at block 8,466,530 and is kept only as historical raw data.
`taoflow_health` now reads real stake and emission histories. SN62's 12-23 attempt timed out at 30 s and 1022 MB.

**Protocol-collection batch (deployed 2026-12-26 in a54a682; built 2026-12-24).** `scripts/protocol_snapshot.py` produced
`output/protocol-snapshot.json` at block 9,793,581 (specVersion 602, 143 subnets): 60 non-default emission
weights, 139 gate rows, gate state, credited flow and live `get_block_emission` 0.5 TAO. The Collector now
collects emission weights, v509 flow/gate info and normalized shares; Processor/Finalizer carry optional fields.
An independent reviewer wrote 100 new tests, and 478 tests pass. A separate analyst matched 9 subnets to
Taostats and confirmed the weight split and final_weight x 3600 TAO/day scale. All 60 non-default weights remain
APR-unvalidated. See `kb/protocol-snapshot.md` and `output/protocol-decision-2026-12-24.md`.

**Phase 2 batch (deployed 2026-12-26 in a54a682; built 2026-12-24).** Approved spec
`.kiro/specs/realized-emission-2026-12/` (revision 3): (R1) local realized-emission study
helper, `scripts/realized_emission_study.py` and golden replay fixture, no production wiring;
(R2) Incentive Burn = `MinerBurned[netuid].bits / 2**32` in snapshot, derived and ranking, with
`owner_incentive_diagnostic` separate and the weight burn slot distinct; the score/order change
is deliberate and needs product sign-off; (R4) RANKING|LATEST item-size guard (soft 368,640 B,
hard 409,600 B, trim ladder); (R5) `scripts/validate_taostats.py` plus the offline fixture.
R3 (realized validator-alpha APR wiring) stays deferred: no payout-map reads in the Collector.
760 tests pass. The R2.7 real Collector timing gate PASSED 2026-12-25: SN62 14.64 s / 229 MB and SN1 10.92 s / 266 MB under 30 s / 1024 MB.

**Phase 2 review remediation (2026-12-24).** An independent review REJECTED the first
implementation; these production fixes followed (no tests edited): R1 live uses
`get_block_runtime_info` (present in bittensor 10.5.0 and in async-substrate-interface 2.0.4
used by 10.3.2); sampling uses the archive endpoint (HTTP + websocket
archive.chain.opentensor.ai) to span >=3 epochs on >=2 UTC dates, records the sampling plan,
and measures the previous epoch block (LastEpochBlock at epoch_block-1) instead of fabricating
spacing; the overall verdict uses all 60 snapshot non-default subnets, per-subnet sign
stability and unresolved includes not_eligible. R5 live wires a real JSON-RPC
`chain_getBlockHash` + block-pinned state re-read, catches page failures as WARN; only
block-aligned exact shares/structural invariants may FAIL, tolerance comparisons stay WARN
until calibration. `owner_incentive_diagnostic` is produced by the Collector from the same
metagraph and carried through derived/ranking. `validate_chain_assumptions.py` no longer
compares burn across blocks. Missing MinerBurned excludes the netuid from that run's ranking
(never zero-fills; old payloads with no field keep the legacy default). The test/fixture
follow-up is in: current-schema ranking fixture 361,574 B (346,238 B without owner diagnostic;
pre-R2 330,902 B kept as legacy), real SN51 block-9,793,581 realized-emission golden, Taostats
fixture real 9,794,193 MinerBurned values plus SN120, and live-path regression tests. 760 tests
pass.

**Phase 2 re-review (2026-12-24): APPROVED WITH CHANGES; three required fixes applied.**
(1) default live sampling (no --netuids) is now the union of the 60 snapshot non-default
subnets and the 25 forced watchlist/controls/negative controls = 71 distinct netuids (11 are
not non-default); a CLI subset still leaves the verdict population at 60. (2) the live sampler
reads SubnetEmissionEnabled and get_all_emission_gate_info at the sample block: disabled
-> not_eligible (subnet_emission_enabled_false), missing gate row -> not_eligible
(gate_row_missing, missing_fields ['gate_row']); unreadable reads stay unknown rather than
misclassify. (3) the aligned incentive_burn check now uses the provisional 0.05 pp tolerance
and its mismatch is WARN (never FAIL): the recorded same-block SN1 pair at 9,794,193 differs
0.000966 pp. Golden replay now uses the recorded 21-key gate_state (38 observation keys, no
hard-coded 2-key dict). 760 tests pass; R2.7 gate passed and product sign-off received 2026-12-25.

**W0 deployment completed (recovered 2026-12-26).** Plan: `kb/data-readiness-improvement-plan-2026-12-25.md`. The slippage
Hypothesis flake is fixed (760 tests pass, `git diff --check` clean). The refreshed snapshot at block
9,798,252 (spec 602, 143 subnets) has MinerBurned for all 143 and 60 non-default weights. The archive
fallback test fixed the pre-deploy validation failure from lite-state pruning. The deploy needed an
updated temp CDK CLI 2.1152 (aws-cdk-lib is 2.279.0), `CDK_HOME` in a writable temp directoy, exported
STS credentials, and `CDK_DEFAULT_ACCOUNT`; no persistent AWS resource or setting was added. W0 is done;
next is W1 data contract.

### Environment and access (read this before trying anything on AWS)

- Account **651484323929** (personal, PAID plan with $0 credits), region **us-east-1**, CLI profile **`tao`**.
  It is NOT an Isengard or Conduit account, so the Amazon `get_aws_creds` sandbox tool does not work for it.
- **The agent sandbox cannot read `~/.aws`.** Every AWS command (deploy, logs, cost, invoke) must be run by the
  user in their own terminal, who then pastes the output. The scripts in `scripts/` are written for that.
- Repo: `git@github.com:yzumbado/tao-mining-intelligence.git`, branch `main`.
- Live site: `https://dkfh19zkgqq18.cloudfront.net` (`/data/rankings.json`, `/data/staking_rankings.json`,
  `/data/metadata.json`, `/data/briefing.json`, `/llms.txt`). Data bucket `tao-intelligence-651484323929`,
  site bucket `tao-intelligence-site-651484323929`.
- Python 3.12 venv in `.venv` (`pip install -e ".[dev]"`). The chain is public: `bittensor.AsyncSubtensor()`
  needs no credentials, so the validation scripts run anywhere with internet.

### What is deployed and what is not

| Item | State |
|---|---|
| Collector, Processor, Finalizer, Discovery, Researcher, Market Observer, Strategizer Lambdas | Deployed, `UPDATE_COMPLETE` 2026-12-26 03:28 UTC (`a54a682`) |
| Daily invocation caps (`execution_budget.py`) and zero retries | Deployed |
| ScaleType fix (`chain_values.to_int`) | Deployed (live data is non-zero for 143 subnets) |
| Alpha APR (net, gross, root share) and staking rankings on it | Deployed; visible per subnet as it is reprocessed |
| Incentive burn replaces owner concentration; burn neuron excluded from miner yield, reward model and density | Deployed; same |
| Density counts only neurons with incentive > 0 | Deployed |
| Stake-history latest-days fix, miners-only reward model, conformance alarm | Deployed |
| `scripts/verify_deploy.sh`: SN1 and SN95 all checks pass after the deploy | Done |
| 06:00 UTC 2026-12-24 Finalizer run | **SUCCESS**: 143 rankings, conformance `all_passed`, site generated 06:00:52 UTC, alarm OK, zero Lambda Errors |

### Test and verification state

- **760 tests pass on deployed commit `a54a682`** (159 property, 565 unit, 6 integration, 29 CDK). This includes the data-quality, protocol-collection and Phase 2 testing. `pytest tests/ -q`, about 30-38 seconds. If the jsii cache is not writable, set `JSII_RUNTIME_PACKAGE_CACHE_ROOT=/tmp/tao-jsii-cache`.
- `tests/unit/test_golden_chain.py` pins the math to values recorded from the chain and from Taostats
  (SN1, SN64, SN95, fixture `tests/fixtures/chain_golden.json`): emission conservation, root proportion
  (13.48%, 19.35%), validator alpha share, incentive burn (0.522, 1.0, 0), SN1 miner yield 2.30 TAO/day,
  gross APR (67.1, 35.0, 82.4), density.
- `scripts/validate_chain_assumptions.py` (read-only, public chain, 15 subnets): last run 2026-12-24 gave
  **15/15 hard checks**. It now uses emission weights for the nominal total and treats validator-share as a
  note when unused miner budget is routed to alpha validators. Unexplained zero-incentive earners remain
  notes (SN44, SN51, SN75, SN107). Output `output/chain-assumptions.json`.
- `scripts/validate_all_metrics.py` compares LIVE output with values re-derived from raw chain storage (no call
  into `MetricsEngine`). The corrected gate passes all 5 reference subnets. It now excludes the owner burn
  neuron from the miner set (SN1's old 40.6% yield error) and reads alpha price at the snapshot's source
  block (SN11's 9.1% and SN64's 2.2% age errors). It also accepts the snapshot price from the archived
  block's `SwapRuntimeApi_current_alpha_price`. The script does not call `compute_attractiveness_score`.
- `scripts/protocol_snapshot.py` (public RPC, no AWS): captures block, specVersion, gate state, 143
  emission-weight vectors, 139 emission-gate rows and v509 credited-flow records. Snapshot: block 9,793,581,
  spec 602, sha256 `a2db912e...`, gate off for flow, on for price, block emission 0.5 TAO. Independent Taostats
  validation for 9 subnets matched the full-precision shares and the F x 3600 TAO/day scale; evidence in
  `output/protocol-external-validation-2026-12-24.json` and the decision memo `output/protocol-decision-2026-12-24.md`.
- `scripts/verify_deploy.sh`: runs the collector for chosen subnets, waits for the Processor, checks derived values.

### Resolved incident: Finalizer OverflowError (diagnosed 2026-12-23, fixed 2026-12-24)

- `tao-finalizer-errors` entered ALARM after each failed scheduled run: 2026-12-20 06:01 and 18:01 UTC, and
  2026-12-21 06:01 and 18:01 UTC. It returns to OK about 45 minutes later because the period is 900 s and
  TreatMissingData is notBreaching. That is not recovery.
- Log: `OverflowError: math range error` in `compute_attractiveness_score` (`lambda/src/processor/metrics.py`),
  called from `_generate_rankings` in the Finalizer.
- Cause: the 2026-12-18 stake-history fix makes `get_stake_history` return the latest 8 days.
  `compute_net_tao_flow` seeds the 30-day EMA with the first daily difference at full weight. A large drop at
  the left edge of the window then gives an enormous negative EMA. Observed windows: SN11 through 12-19,
  EMA -1,530,960.13; SN117 through 12-20, EMA -772,067.00; SN43 through 12-21, EMA -862,291.31. `math.exp`
  overflows above an exponent of about 709.78. The breaking subnet changes as the window slides.
- Effect: no rankings, briefing, site upload or conformance metric after 2026-12-19 18:00 UTC. Collectors and
  processors continued through the last check on 2026-12-21.
- Fix: evaluate the sigmoid in two sign branches so the `exp` argument is non-positive; seven regression
  tests in `tests/properties/test_ranking.py`; regenerated `kb/metrics-reference.md`. Committed as `99ab7fd`
  and deployed 2026-12-24 05:43 UTC. The first scheduled run at 06:00 UTC succeeded.
- Follow-up fixed in the 2026-12-24 local batch: the 30-day flow EMA now uses daily differences of the
  cumulative `SubnetTaoFlow` counter across up to 30 raw snapshots. `SubnetEmaTaoFlow` is frozen since
  runtime v421 and is not a current signal; see the protocol research note.

### Cost and safety bounds (all in code, do not loosen without review)

- Daily invocation caps per UTC day, DynamoDB atomic counter `BUDGET#<date>` / component, TTL 48 h, fails closed:
  collector 200, processor 400, discovery 24, market_observer 24, finalizer 2, researcher 200, strategizer 2.
- Timeouts and memory: collector 30 s / 1024 MB (reserved concurrency 10), processor 15 s / 512 MB,
  finalizer 120 s / 512 MB, discovery 60 s / 256 MB, researcher 30 s / 256 MB, market observer 120 s / 256 MB,
  strategizer 60 s / 256 MB. All retries are 0.
- Worst case if every invocation hits its timeout: 375,720 GB-s per 31-day month (363,630 before the Snapshot
  Spine controller), against a free tier of 400,000. `tests/cdk/test_pipeline_stack.py` recomputes this from
  the synthesized template and fails if it exceeds the free tier. Measured December 2026 Lambda usage is
  78,615.59 GB-s (19.65% of the free tier); the first controller tick was 6.963 s / 101 MB.
- S3 lifecycle: raw data expires after 90 days, derived metrics after 180, snapshot-raw after 90 and snapshots
  after 180. Site-bucket noncurrent versions expire after 30 days and incomplete uploads abort after 7 days
  (added outside CDK on 2026-12-31). Logs retain 30 days. ECR asset repo now keeps the 3 newest tagged images
  and expires untagged images after 7 days (outside CDK, set 2026-12-31). DynamoDB TTL is on.
- Cost audit 2026-12-31 16:37 UTC: budget actual $0.538, forecast $0.555 against the $1 monthly limit; S3
  $0.2147, DynamoDB $0.1228, ECR $0.1088 (before cleanup), Cost Explorer $0.0900, Payment Cryptography $0.0016.
  Free-tier usage: Lambda 78,615.59/400,000 GB-s, SQS 307,950/1,000,000 requests, CloudWatch alarms 9.73
  average with 10 current (limit 10), custom metrics 4.88 average with 7 current (limit 10), CloudWatch logs
  0.01/5 GB. The 61 old ECR images were deleted on 2026-12-31; December cost will not drop retroactively, but
  future ECR storage should. Cost Explorer ad hoc queries cost about $0.01 each, so avoid unnecessary audits.
- The $1 budget `tao-pipeline-monthly-limit-v2` emails at 50% actual and 100% forecast to yzumbado@gmail.com. The single
  allowed Cost Anomaly monitor already existed, so CDK does not create one; its threshold was set to $1 with
  `scripts/tighten_anomaly_alerts.sh --apply` (done, outside CDK).
- 10 CloudWatch alarms (the free limit), all routed to SNS email: one aggregated DLQ not empty alarm
  (`tao-dlq-not-empty`, array-form metric math over both queues, local change pending deploy; the first deploy
  was rejected for positional MAX and rolled back), conformance findings,
  market observer failing, subnets stale, pipeline liveness, and an error alarm per Lambda for collector, processor,
  finalizer, discovery and snapshot controller (error alarms fire at 1 error; the two former per-DLQ alarms were
  consolidated to make room for `tao-snapshot-controller-errors`, still 10 total).
- June 2026 cost spike ($57) was CloudFront invalidations (37,445 paths) from the old per-subnet Finalizer runs,
  not Lambda. Now one `/*` invalidation per Finalizer run, 2 runs a day.

### Operational traps (remaining; resolved items noted)

1. **The Finalizer cap is 2 per day and two schedules use both slots (06:00 and 18:00 UTC).** A manual Finalizer
   invocation spends a slot and makes the next scheduled run return `budget_exhausted`. Do not run it by hand
   unless you accept that. Same for Discovery (cap 24, hourly schedule). Fix options: raise the Finalizer cap
   to 3 (costs at most 3,600 GB-s a month of ceiling, still under the free tier) or delete the item
   `PK=BUDGET#<date>, SK=finalizer` in DynamoDB. Not done; needs a deploy.
2. **The collector cap (200) leaves about 59 runs of headroom over 141 subnets.** `verify_deploy.sh` and any
   manual invocation spend from it. Each new subnet shrinks the margin by one.
3. **Single-epoch emission is noisy.** The metagraph emission is the last epoch scaled by 7200/tempo. Measured on
   2026-12-18: total emission was 0.72 to 1.11 of nominal (0.82 x 7200 alpha a day) across 15 subnets
   (SN3 0.88, SN51 1.11, SN136 0.90). Yield and APR therefore carry 10% to 25% noise per snapshot.
   Validators always hold 50% of it, so ratios are stable and absolute TAO values are not.
4. **RESOLVED in the local 2026-12-24 batch: `taoflow_health` was a stub.** The Processor now passes the
   latest eight days of stake and emission history from DynamoDB. It becomes live after the next deployment.
5. **`scripts/strategy.py` has a hard 50% APY floor** from the old formula. With the corrected net APR most subnets
   sit at 25% to 65%, so the floor now excludes most of them. Strategizer scoring tiers (20/100/300%) still fit.
   Recalibrate before Stage 3 work.

6. **The staleness alarm needs 10 or more stale subnets for 2 hours** (`tao-subnets-stale`, metric `StaleSubnets`,
   threshold 10). One or two stalled subnets, like SN5 and SN123, never alarm. "Stale" means the newest of
   `collected_at`, `processed_at`, `collection_attempt_at` is older than `max_staleness_hours` (default **26**,
   overridable by the DynamoDB item `CONFIG|REFRESH_POLICY`; `OPERATIONS.md` shows an old example with 4).
   A failed attempt sets `collection_attempt_at`, so Discovery waits the full 26 h before retrying that subnet.
   That is the leading hypothesis for SN5 and SN123 (several failed days in a row).

### Known defects and open questions (priority order)

| # | Item | Notes |
|---|---|---|
| 0 | **Non-default-weight APR is not validated; R3 is deferred; Taostats tolerance has 2 fails** | W0 deployed `a54a682`: Incentive Burn uses `MinerBurned[netuid].bits/2**32`; owner diagnostic separate; R2.7 gate passed; product sign-off received. Still unresolved: 60 non-default weights use weight-derived actual_shares, not realized payouts, and scoring uses pre-v481 `(1-root_proportion)`; R1 local study exists (no production path); R1 full 60-subnet study not yet run. Live Taostats at block 9,798,252: 102 pass/20 warn/2 fail/23 skip; two derived validator shares off ~1.46e-6 vs 1e-6 provisional tolerance. See `.kiro/specs/realized-emission-2026-12/`, `kb/data-readiness-improvement-plan-2026-12-25.md`, `output/protocol-decision-2026-12-24.md`. |
| 1 | **SN62 stale; collector attempt timed out** | Last processed 2026-12-22 19:49 UTC. The 12-23 19:47:02 UTC attempt hit the 30 s timeout at 1022 MB / 1024 MB. `collection_attempt_at` is set, so Discovery's 26 h cooldown makes it eligible around 21:47 UTC on 12-24; no schedule exists meanwhile. Check whether the retry succeeds; 30 s may be too tight for this subnet. |
| 2 | Zero-incentive earners | SN44 has 13 neurons earning half its emission with incentive 0 and dividends 0 (SN51: 29, SN75: 74, SN107: 1). They are not counted as miners or validators. What they are is unexplained; probably also the "extra 7.3% emission" seen on SN44 on 2026-12-15. |
| 3 | Researcher runs about 126 times a day against about 20 expected | Cost impact is negligible (about 59 GB-s a month); cause not understood. Cap is 200. |
| 4 | Market Observer history should be verified after the deploy | It had written no history in production because of the same scale_info bug. Check `HISTORY#` items. The latest rankings have `price_trend_7d` non-zero for 142/143 rows. |
| 5 | Small SN136-type subnets show APR above 100% | SN136 net APR 150% with 90% root share on a tiny alpha stake. Correct per formula, but not investable at size. Consider a minimum validator-alpha-stake or liquidity filter in the staking rankings. |
| 6 | Housekeeping | 56 old ECR images; activate the `Project` cost allocation tag in Billing if tag-filtered budgets are wanted; `Stage 3 STRATEGIZE` not started. |

SN5 and SN123 were stale on 2026-12-18 but are no longer over the 26-hour freshness line in the 2026-12-24 06:00 metadata; only SN62 is.

### Next actions for the next agent (in order)

0. **DONE 2026-12-25:** `a54a682` deployed. 760 tests passed, `validate_all_metrics.py` 5/5 and
   `validate_chain_assumptions.py` 15/15 passed before the deploy. Product sign-off recorded; R2.7 gate
   passed (see current deployment paragraph). Verify the 18:00 UTC Finalizer: ranking fields, conformance,
   site freshness, `validate_all_metrics.py`, and the 144-row ranking payload/size. The 12-25 Finalizer
   budget was 1/2 at 14:25 UTC.
1. **Start W1: canonical data contract.** Read `kb/data-readiness-improvement-plan-2026-12-25.md`.
   Add the manifest, data dictionary, JSON Schema/envelope, per-row source_block/processed_at/age/status
   flags, explicit stale/missing state, stable 30-day timeseries endpoint, llms.txt generated from the
   manifest, and agent task acceptance tests. This is the next workstream, not more score changes.
2. **W2: immutable snapshot storage.** Snapshot id, manifest and hashes, no same-date overwrites, split
   the 361,574 B RANKING|LATEST item, daily Parquet read model, retention/archive, and fix data-loss bugs.
3. **W3: trust validation.** Field-level validation ledger, full 60-subnet R1 realized-emission study,
   same-block checks, calibrate tolerances with >=3 timestamps/2 dates, and only then resume R3. Keep
   non-default-weight APR unvalidated until that gate passes.
4. **W4/W5: coverage and cadence after W1.** Realized payouts, mechanisms, delegation, validator economics,
   events; tiered cadence with an hourly gate watcher and a small per-epoch watchlist, never a full
   per-epoch scan.
5. **Open validation issue:** live Taostats validation at block 9,798,252 gave 102 pass / 20 warn / 2 fail
   / 23 skip; the two fails are one subnet's derived validator_root_share/validator_alpha_share off by
   ~1.46e-6 vs the 1e-6 provisional tolerance. Fix or calibrate, and repair the direct `PYTHONPATH=.`
   requirement in `validate_taostats.py` when convenient.
6. **Open from W0:** R3 stays deferred (never pass weight-only validator_alpha_share_of_slot), 60
   non-default weights remain APR-unvalidated, and the flow-EMA reads 4,290 S3 GETs per Finalizer run
   (~$0.10/month). Check SN62 on its new post-deploy schedule. Decide later: Finalizer cap, 7-day emission
   averaging, SDK 11.x upgrade.
## What the numbers mean (metric semantics, as deployed)

Each is a pure function in `lambda/src/processor/metrics.py` (docstrings carry the formula, status and validation).
The generated reference is `kb/metrics-reference.md` (`python scripts/generate_metrics_reference.py`).

**Protocol caveat (2026-12-25):** The bullets below describe the scoring logic deployed on 2026-12-25. v440-v602 changed emission allocation: the price gate and maturity lambda are live, flow gate is off, and 60/143 subnets have non-default per-subnet emission weights. The new snapshot collects the actual weights, but realized validator emission is not the weight ratio (unused miner budget is routed to alpha validators). Do not trust non-default-weight APR until the realized-split study is done. See `kb/protocol-snapshot.md`, `output/protocol-decision-2026-12-24.md`.

- **Emission**: the metagraph `E` is alpha per tempo. Daily alpha = `E x 7200 / tempo`. Nominal subnet total is
  0.82 x 7200 alpha a day (18% goes to the owner and is not in the metagraph). Of that, validators (D > 0) get 50%
  and miners 50%.
- **Root proportion** (`chain_values.root_proportion`): `tao_root x tao_weight / (tao_root x tao_weight + alpha_in
  + alpha_out)`, with `tao_root = SubnetTAO(0)`, `tao_weight = TaoWeight / 2^64-1` (0.18). Matches Taostats exactly
  (SN1 13.48%, SN95 19.35%). It is the share of validator dividends paid to root (TAO) stakers.
- **Alpha APR** (`compute_alpha_apr`, stored as `real_apy_percent` = NET, plus `alpha_apr_gross_percent`):
  `gross = (1 - root_proportion) x validator_emission_per_day / alpha_staked_on_validators x 365 x 100`,
  `net = gross x (1 - average delegate take)`. Simple APR, no compounding, alpha-denominated (no price change).
  The field name `real_apy_percent` is kept for consumers; it is the net figure.
- **Incentive burn** (rankings field `incentive_burn`): `MinerBurned[netuid].bits / 2**32` (U96F32 at
  the snapshot block) since R2 on 2026-12-24. The old owner-hotkey neuron incentive is wrong and is kept
  only as `owner_incentive_diagnostic` (`compute_owner_incentive_diagnostic`); the weight burn slot
  `emission_weights.shares.burn` is a third, distinct quantity. `incentive_burn` feeds the attractiveness
  score penalty; `is_burning` does not. The burn neuron is still excluded from miners (`real_miners`) for
  yield, reward model and density.
- **Net TAO yield** (`compute_roi_estimates`): average daily alpha of EARNING miners (incentive > 0, dividends == 0,
  emission > 0, burn neuron excluded) x alpha price. On winner-take-all subnets the average overstates what a new
  miner earns; read it with `reward_model` and `earning_miners_count`.
- **Competitive density**: earning miners (same set as yield) divided by max UIDs.
- **Attractiveness score**: risk-adjusted yield. Multiplied by `1 - max(self_mining_risk, incentive_burn)`.
- **Reward model**: classified from earning miners only (1 or 2 earners is WINNER_TAKES_ALL, none is UNKNOWN).
- **Net flow EMA**: daily differences of the live cumulative `SubnetTaoFlow` counter (RAO to TAO), with a
  30-day half-life; the ranking field is `net_tao_flow_ema`. `SubnetEmaTaoFlow` is frozen historical data.
  **Taoflow health** now reads the latest eight days of stake and emission history.

## What happened, in order (2026-12-12 to 2026-12-18)

1. Pipeline had been paused in June (free-tier overrun) and re-enabled around 2026-07-01. On 2026-12-12 the
   user took ownership and asked for a guarantee that it stays within the free tier.
2. Audit scripts showed all economic fields were zero for all 138 subnets. Root cause: the chain returns
   `scale_info` wrapper objects, `int(wrapper)` raised TypeError, the collector caught it and skipped the write.
   Fix: `chain_values.to_int`. Cost audit: June $57 was CloudFront invalidations ($47.98) and S3, not Lambda.
3. AiDevDayStack (unrelated project in the same account) was deleted and verified gone.
4. Cost guardrails added and deployed: daily caps, timeouts, zero retries, collection cooldown, S3 lifecycle,
   alarms to email, budget v2. A first deploy rolled back on the anomaly-monitor limit; fixed.
5. A worst-case calculation error (531,900 GB-s) was caught and corrected (processor 15 s / 400 a day), with a CDK test.
6. Product review (math, process, tests): found the stake-history bug (oldest 8 days), no owner penalty in the
   score, reward model fed validators, a circular validation gate, and an APY that divided by the AMM pool
   alpha (error from -61% to +58%).
7. The user pasted Taostats pages for SN1 and SN95. They corrected two of my own proposals: dividing by validator
   stake weight is wrong (root TAO is about 42% of weight but gets 13.48% of dividends), and "owner concentration"
   is really the incentive burn. Golden fixture recorded.
8. Implemented with tests first, validated against the live chain on 15 subnets, committed, deployed 2026-12-18.

Earlier history: `kb/session-history.md`. Architecture decisions: `kb/architecture-decisions.md` (Decision 19+).

## How to Orient Yourself

1. This file.
2. `status-2026-12-18.html` (visual status and validation), `math-and-test-review.html` (full review),
   `apy-explained.html` (the APY problem and the Taostats cross-check), `architecture-review.html` (cost design).
3. `AGENTS.md` (short rules), `README.md` (overview), `OPERATIONS.md` (commands and runbooks).
4. `.kiro/steering/coding-standards.md` (always follow), `.kiro/specs/` (original design; partly historical).
5. `kb/` (research and decisions). `kb/archive/` is historical.
6. `kb/bittensor-protocol-changes-2026-12-24.md` (v440-v602 research), `kb/protocol-snapshot.md` (snapshot schema), `output/protocol-decision-2026-12-24.md` (Taostats validation and screening result).

## Pipeline Data Flow

```
Discovery Lambda (hourly safety net, cap 24/day)
    ├── Queries chain for active subnets
    ├── Checks collected_at / processed_at / collection_attempt_at for staleness (>26h)
    ├── Creates one-time EventBridge schedules for new or stale subnets (zero retries)
    └── Schedules the Researcher for subnets whose research is older than 7 days
                │
                ▼
EventBridge Scheduler (one-time schedule per subnet, `tao-subnet-<netuid>`, self-deleting)
                │
                ▼
SubnetCollector Lambda (one subnet per invocation, once a day, cap 200/day)
    ├── Records collection_attempt_at before chain I/O
    ├── Collects metagraph, hyperparameters, alpha price (and root proportion), registration cost,
    │   delegate take, and per-subnet chain data (incl. SubnetOwner, SubnetOwnerHotkey, SubnetEmaTaoFlow)
    ├── Unwraps scale_info storage values with src.chain_values.to_int
    ├── Validates (warns, does not reject), stores raw snapshots to S3
    └── Sends an SQS message to the processing queue
                │
                ▼
Processor Lambda (one subnet per invocation, cap 400/day)
    ├── Reads raw snapshot, alpha-prices, chain-data, previous-day snapshot
    ├── Runs MetricsEngine (pure functions), excludes the burn neuron from miner statistics
    ├── Writes derived metrics to S3 and split profiles to DynamoDB
    └── Creates the next one-time schedule (+24 h, +/-10 min jitter)
                │
                ▼
Finalizer Lambda (06:00 and 18:00 UTC, cap 2/day, 120 s)
    ├── Reads all derived metrics from S3 (today, falls back to yesterday), 16 parallel readers
    ├── Builds rankings (score, APR, burn, yield, risk), staking rankings, briefing, conformance checks
    ├── Generates the HTML site, uploads to the site bucket, one CloudFront invalidation
    └── Publishes ConformanceFindings metric (alarm `tao-conformance-findings`)
```

Independent loops: **Researcher** (GitHub repo analysis, 7-day cycle), **Market Observer** (price and pool of all
subnets hourly, history in DynamoDB with 30-day TTL, no consumers yet), **Strategizer** (Stage 3 stub, no trigger).
The Processor no longer invokes the Finalizer (older docs say it does; they are wrong).

## Key Architecture Decisions

- Container-image Lambdas (Bittensor SDK is 200 to 300 MB), ARM64.
- Self-scheduling per-subnet loops (AD18), one-time EventBridge schedules, Discovery as safety net.
- Rankings twice a day, two S3 buckets (private data, CloudFront-only site), DynamoDB single table with split profiles.
- Execution budgets, zero retries, collection cooldown (cost safety is enforced in code and tested in CDK).
- Chain values are unwrapped through one helper; never call `int()` on a storage query result.
- Validation warns but does not reject. Conformance checks log findings and never block the pipeline.
- Golden tests from recorded chain and Taostats values are the arbiter of formula correctness. Property tests
  only prove structure (bounded, monotone, finite); the 2026-06-03 and 2026-12-15 failures both passed them.

## Chain and SDK gotchas (validated live)

- `scale_info` wrappers: storage queries can return wrapper objects; use `to_int`. Strings and tuples vary by item
  (`SubnetEmaTaoFlow` is a tuple `(block, {bits})`).
- `mg.n`, `mg.block` are numpy scalars; cast with `int()`. `mg.hotkeys[i]` is a plain str. `active` is int64.
- `R` and `T` do not exist in SDK v10. `blocks_since_last_step` is a scalar.
- Emission is alpha per tempo; daily = `E x 7200 / tempo` (see trap 3 for noise).
- Registration cost and pool values are in RAO; divide by 1e9. `get_subnet_price()` returns a Balance; use `float()`.
- `mg.S` is total effective weight (alpha plus root-weighted TAO). `mg.AS` is alpha stake; sum of `AS` over
  validators with `D > 0` is the APR denominator. `mg.TS` is documented as the root TAO portion and reads 0 on the neurons checked.
- `SubnetOwnerHotkey` is a plain SS58 string; its metagraph neuron's incentive is only the separate
  `owner_incentive_diagnostic` since R2 (never Incentive Burn). On SN44 that neuron has incentive 1.0 and
  emission 0, while MinerBurned is 0.
- `TaoWeight` is a u64 fraction (divide by 18446744073709551615). `SubnetTAO(0)` is root TAO.
- Taostats "Vali/Alpha" = `(1 - root_proportion) x 41%`; "Vali/Root" = `root_proportion x 41%`.
- The Finney endpoint sometimes hangs; circuit breaker and per-operation timeouts handle it.
- Slippage uses constant-product math; Bittensor uses concentrated liquidity, so it is an upper bound.

## Dead Ends: do NOT repeat

1. **Compound APY annualization**: explodes at daily rates above 0.5%. Use simple APR.
2. **Observed APY from SubnetAlphaOut delta**: includes staker inflow; overstated 38x.
3. **bittensor.ai API** (Cloudflare) and **Taostats API** (paid key): cannot call. The user can paste Taostats pages;
   `https://taostats.io/subnets/<netuid>` shows Root Proportion, Incentive Burn, Vali/Alpha, Validator/Day.
4. **Static repo URL mappings** rot (38% to 56% dead within months); validate on use.
5. **Market Observer cache as an APY source**: no emission in it.
6. **Dividing validator emission by AMM pool alpha** (`pool_tao / alpha_price`): the old pipeline formula. Error -61% to +58%.
   Pool alpha is not what delegators hold.
7. **Dividing by validator stake weight `S`**: counts root TAO at full weight (about 42% of S on SN1) although
   root stakers receive only `root_proportion` of dividends. Gave 44.9% on SN1 against the correct 67.1% gross.
8. **Root proportion removed from APY** (the 2026-06-01 audit advice in `kb/metrics-math-audit-2026-06-01.md`): that
   audit concluded to drop it. The 2026-12-18 Taostats comparison shows root proportion must be applied;
   the audit note is superseded.
9. **Owner-coldkey emission share as the "owner" risk**: overstates when the owner also runs real miners, and
   misses the real mechanism. The chain-level signal is MinerBurned[netuid].bits / 2**32 (R2); the
   owner-hotkey neuron's incentive was the wrong pre-R2 definition (SN44 I=1 but MinerBurned=0).
10. **Reserved concurrency alone as a cost cap**: limits parallelism, not daily work. Use the invocation budget.
11. **Moving data to Glacier or DynamoDB provisioned capacity** to save cents: min-duration and object overhead fees,
    throttle risk. Rejected.
12. **Thresholds as guards for formulas** (whack-a-mole). Prefer formulas that cannot overflow.

## Code Structure

```
lambda/src/
├── config.py, instrumentation.py, validation.py, circuit_breaker.py, thresholds.py, sanity_check.py, lambda_patch.py
├── chain_values.py        # to_int (scale_info), root_proportion
├── execution_budget.py    # daily invocation caps, fails closed
├── models/                # enums.py, schemas.py (Pydantic v2)
├── state/state_manager.py # DynamoDB: FSM, config, profiles, stake/emission history, budget counters
├── storage/storage_layer.py
├── discovery/             # hourly safety net (handler in __init__.py, re-exported by handler.py)
├── subnet_collector/      # one subnet per invocation
├── processor/metrics.py   # MetricsEngine: 19 pure functions
├── processor/handler.py   # derived metrics, profiles, next schedule
├── finalizer/handler.py   # rankings, staking rankings, briefing, conformance, site, invalidation
├── site_generator/        # Jinja2 (templates in lambda/templates)
├── researcher/            # Stage 2 GitHub research
├── market_observer/       # hourly price and pool, history
└── strategizer/           # Stage 3 stub: scoring.py, optimizer.py, validator_leaderboard.py, realized_return.py
cdk/stacks/pipeline_stack.py   # whole infrastructure, one stack `TaoPipeline`
tests/{properties,unit,integration,cdk}, tests/fixtures/chain_golden.json
scripts/                       # deploy.sh, verify_deploy.sh, validate_*.py, aws_*_report/audit.sh, teardown, tighten_anomaly_alerts.sh
```

## Tools you have for verification (and how to use them)

| Need | Command (run from repo root, venv active) | Where it runs |
|---|---|---|
| All tests | `pytest tests/ -q` | anywhere |
| Is my math right on live chain? | `python scripts/validate_chain_assumptions.py [netuid ...]` | anywhere with internet |
| Does the live output match the chain? | `python scripts/validate_all_metrics.py` | anywhere with internet |
| Is the live site healthy? | `curl https://dkfh19zkgqq18.cloudfront.net/data/rankings.json` and inspect | anywhere |
| Deploy | `AWS_PROFILE=tao bash scripts/deploy.sh --skip-validation 2>&1 \| tee output/deploy.txt` | user terminal |
| Post-deploy check | `AWS_PROFILE=tao bash scripts/verify_deploy.sh [netuid ...]` | user terminal |
| AWS state, cost, logs | `scripts/aws_status_report.sh`, `aws_cost_audit.sh`, `aws_log_audit.sh` (write to `output/`) | user terminal |
| Regenerate metric docs | `python scripts/generate_metrics_reference.py` | anywhere |

`output/` is gitignored; it holds local evidence (live copies, audits, validation logs) and will not exist on a fresh clone.

## Pending long-term work

- Stage 3 STRATEGIZE (profile, capital, risk to allocation), after the checks above. Stub Lambda exists.
- Stage 2 LLM enrichment drop-box; label slippage "upper bound" in the site template.
- `kb/backlog.md` holds the older backlog; its top section is the current one.

## How to Run Tests

```bash
/opt/homebrew/bin/python3.12 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
pytest tests/ -q                      # 760 tests locally
pytest tests/unit/test_golden_chain.py -v   # the arbiter for the math
python scripts/validate_chain_assumptions.py
python scripts/validate_all_metrics.py
```

Deploy flow and troubleshooting: `kb/runbook-validation-deploy.md` and `OPERATIONS.md`.
