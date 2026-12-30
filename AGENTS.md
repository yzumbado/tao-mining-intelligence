# AGENTS.md: TAO Mining Intelligence

Read `.kiro/steering/handoff.md` first. It holds the current state, what is deployed, the open defects and the
next actions. This file is the short version of the rules.

## What this is
An AWS pipeline (Lambda, DynamoDB, S3, CloudFront, EventBridge Scheduler) that collects Bittensor subnet data once a day,
computes miner and staker metrics, and publishes `rankings.json` and `staking_rankings.json`. Account 651484323929,
us-east-1, CLI profile `tao`. Personal account, free-tier bound.

## State in one line
Production is `a54a682`, deployed 2026-12-26 03:28 UTC. 760 tests pass. It includes the data-quality,
v440-v602 protocol collection, Phase 2 MinerBurned Incentive Burn, ranking size guard, the local
realized-emission study (R3 deferred), and the Taostats validator. R2.7 passed: SN62 14.64 s / 229 MB,
SN1 10.92 s / 266 MB under 30 s / 1024 MB; product sign-off was received. 60 non-default weights remain
APR-unvalidated. Next is the Data Foundation v1 plan at `kb/data-readiness-improvement-plan-2026-12-25.md`.
See the handoff, `kb/protocol-snapshot.md` and `.kiro/specs/realized-emission-2026-12/`.

Local Snapshot Spine v1 Gate 3 (2026-12-30, committed 5e16728, undeployed): the approved design in
`.kiro/specs/snapshot-spine-v1/` is implemented in `lambda/src/snapshot/`, `lambda/src/snapshot_controller/`,
the collector/processor/finalizer/discovery branches and `cdk/stacks/pipeline_stack.py`. Local suite is
1130 passed after the Gate 3 code-review remediation, revision-2 re-review changes and Gate 4 R4.9 archive
fallback hardening (latest_attempt PUBLISHED, complete S12 heal, <=12 light pin+build RPC calls, null pin
timestamp rejection, fail-closed publication config, and primary-then-explicit-archive worker retry at the
same pinned block). The new tests are tests/unit/test_snapshot_remediation_contract.py (50),
tests/cdk/test_snapshot_remediation_stack.py (3), tests/unit/test_snapshot_review_r2_contract.py (5) and
tests/unit/test_snapshot_archive_fallback.py (12); six existing test files also carry test-author contract
fixes committed with Gate 3; spec is unchanged. No deploy or AWS write was performed. Local Gate 4
measurements pass for the light build (10 RPC calls, 6.9 s, 56.8 MB), the real-SDK worker (SN24 9.7 s,
SN1 9.3 s, 195.5 MB) and archive old-block reads (primary pruned at 5 h; archive served state and v2 at
concurrency 10). The worker now retries retryable primary read failures through an explicit
AsyncSubtensor(network="archive") at the same pinned block. Next are the AWS-dependent gates, shadow, and
cutover in `kb/snapshot-spine.md`.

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
