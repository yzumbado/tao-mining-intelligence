# AGENTS.md: TAO Mining Intelligence

Read `.kiro/steering/handoff.md` first. It holds the current state, what is deployed, the open defects and the
next actions. This file is the short version of the rules.

## What this is
An AWS pipeline (Lambda, DynamoDB, S3, CloudFront, EventBridge Scheduler) that collects Bittensor subnet data once a day,
computes miner and staker metrics, and publishes `rankings.json` and `staking_rankings.json`. Account 651484323929,
us-east-1, CLI profile `tao`. Personal account, free-tier bound.

## State in one line
Production is Snapshot Spine v1 on stack TaoPipeline (`UPDATE_COMPLETE` 2026-12-31 20:25 UTC; application
image from `c9ee123`, alarm coverage from `198330f`, following the 2026-12-30 `d94afed` deployment) with
`CONFIG|SNAPSHOT_SPINE` in **shadow** mode. The new `tao-snapshot-controller` hourly rule is
live; its first tick at 14:05 UTC completed in 6.963 s / 101 MB and wrote protocol snapshot
`snap-20261230T14Z-b9833941` (OBSERVED). Mode=off was bootstrapped and read back before deploy, and the
deployed controller returned disabled. Discovery's 14:24 UTC run published 0 liveness findings; the
replacement `tao-pipeline-liveness` alarm is OK and 146 legacy subnet schedules remain. The previous
production was `a54a682` (2026-12-26 03:28 UTC). The local suite is 1147 passed.

Snapshot Spine v1 (code `5e16728`, archive fallback `d94afed`, post-shadow fixes `c9ee123`, alarm coverage `198330f`, config mode=shadow): the approved design in
`.kiro/specs/snapshot-spine-v1/` is live in `lambda/src/snapshot/`, `lambda/src/snapshot_controller/`, the
collector/processor/finalizer/discovery branches and `cdk/stacks/pipeline_stack.py`. The deployed Lambda image
pins bittensor 10.3.2; real worker smoke there read SN24 in 9.25 s and SN1 in 9.04 s at 196 MB, and the archive
network read the old block. Local Gate 4 measurements pass for the light build (10 RPC calls, 6.88 s,
56.8 MB), the real-SDK worker (SN24 9.68 s, SN1 9.33 s, 195.5 MB) and archive old-block reads (primary pruned
at 5 h; archive served state and ten v2 calls at concurrency 10). Tests: tests/unit/test_snapshot_remediation_contract.py
(50), tests/cdk/test_snapshot_remediation_stack.py (3), tests/unit/test_snapshot_review_r2_contract.py (5),
tests/unit/test_snapshot_archive_fallback.py (12), tests/unit/test_snapshot_post_shadow_fixes.py (13) and
tests/cdk/test_alarm_coverage.py (4); six existing test files carry test-author contract fixes; the spec is
updated for the 2026-12-31 alarm coverage adjustment (R11.3, DESIGN 8.3 and 12).

The 2026-12-31 alarm coverage adjustment is live in `198330f`, deployed 2026-12-31 20:25 UTC after the first
attempt from `ed0bdb2` was rejected by CloudWatch for positional MAX and rolled back. One
`tao-dlq-not-empty` CloudWatch metric-math alarm (MAX([FILL(m_collection, 0), FILL(m_process, 0)]) over both
DLQ queues, period 300 s, threshold 1, TreatMissingData notBreaching) replaces
`tao-collection-dlq-not-empty` and `tao-process-dlq-not-empty`, and `tao-snapshot-controller-errors` is added
(AWS/Lambda Errors Sum, 15-minute period, threshold 1). The array form was validated read-only with CloudWatch
GetMetricData against the real SQS metrics (12 datapoints). The alarm set is 10 with all existing thresholds and
SNS alert actions unchanged; all 10 alarms are OK after their first evaluation.

The first daily shadow attach at 00:05 UTC on 2026-12-31 produced `snap-20261231T00Z-b9838122` as INVALID with
3 non-finite findings at `roi_estimate.days_to_recoup` for netuids 44/62/109; all 7 workers succeeded. A
read-only scan of all 146 derived docs for 2026-12-30 found the same path non-finite on 44 netuids and no
other non-finite field. The ROI finite-9999.0 sentinel (matching the legacy Finalizer ranking value),
Discovery same-snapshot status refresh and ActiveSchedules pagination fixes are live in `c9ee123`, deployed
2026-12-31 15:55 UTC. The next required shadow cycles are 1 Jan and 2 Jan 2027 00:05 UTC, so earliest cutover
is 2027-01-03 00:05 UTC if both shadow cycles reach SHADOW_COMPLETE with ready comparisons/dry run, and the
remaining full 147-netuid pass,
seal-tick and full Finalizer ~870-write publication gates pass. See `kb/snapshot-spine.md` and the handoff.

Discovery at 16:24 UTC on 2026-12-31 verified the fixes in production: `snapshot_status.json` latest_attempt is
INVALID (sealed 01:05 UTC, 3 findings), ActiveSchedules is 146 matching the actual 146 legacy schedules,
PipelineLivenessFindings is 0, and all 10 alarms are OK. The status attempt carries the ledger PK/SK attributes
as harmless extra fields. The 18:00 UTC legacy Finalizer with the fixed image succeeded (147 rankings,
all_passed) and `validate_all_metrics.py` passed; the 1 Jan shadow cycle is the next check. Cost cleanup on
2026-12-31 deleted 61 old ECR images, set ECR to keep the newest 3 tagged images and site noncurrent versions
to expire after 30 days; budget actual $0.538 / forecast $0.555 of $1; 10 alarms remain at the free-tier limit.

Prior a54a682 context retained: R2.7 passed (SN62 14.64 s / 229 MB, SN1 10.92 s / 266 MB under 30 s / 1024 MB),
60 non-default weights remain APR-unvalidated, and the Data Foundation v1 plan is at
`kb/data-readiness-improvement-plan-2026-12-25.md`.

## Rules
1. **Do not deploy, commit or push without the user's approval.** Approval can cover a named batch.
2. **The agent sandbox cannot use AWS** (`~/.aws` is unreadable and this is not an Isengard account). The user runs
   AWS commands in their terminal and pastes output. Scripts in `scripts/` are built for that.
3. **TDD.** Write the failing test first. Property tests prove structure only; **golden tests**
   (`tests/unit/test_golden_chain.py`, `tests/fixtures/chain_golden.json`) prove values against the chain and Taostats.
4. **After any formula change run** `python scripts/validate_chain_assumptions.py` (and, after a deploy and a Finalizer
   run, `python scripts/validate_all_metrics.py`). Both need only internet.
5. **Cost safety lives in code**: `lambda/src/execution_budget.py` (daily caps), CDK timeouts, zero retries, and a CDK test that
   recomputes the worst-case GB-seconds. Do not loosen a cap or timeout without re-running `pytest tests/cdk`.
   Manual invocations spend the daily caps (the Finalizer has exactly two a day).
6. **Never `int()` a chain storage value**; use `src.chain_values.to_int`.
7. **Keep docs in the same commit as the change** (`.kiro/steering/coding-standards.md`, Document Freshness Rule).
8. No em dashes in prose you write for the user.

## Commands
```bash
python3.12 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
pytest tests/ -q
python scripts/validate_chain_assumptions.py
python scripts/validate_all_metrics.py
python scripts/generate_metrics_reference.py     # regenerates kb/metrics-reference.md from docstrings
# user terminal only:
AWS_PROFILE=tao bash scripts/deploy.sh --skip-validation 2>&1 | tee output/deploy.txt
AWS_PROFILE=tao bash scripts/verify_deploy.sh
```

## Where things are
- Metrics: `lambda/src/processor/metrics.py`; handlers in `lambda/src/*/handler.py`; infra `cdk/stacks/pipeline_stack.py`.
- Visual explanations: `status-2026-12-18.html`, `math-and-test-review.html`, `apy-explained.html`, `architecture-review.html`
  (open in a browser; the user prefers this style for complex information).
- `output/` is gitignored local evidence and is absent on a fresh clone.
