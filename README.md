# TAO Mining Intelligence Pipeline

Autonomous data collection and processing system for Bittensor subnet mining/validating intelligence. Evaluates both mining and validating opportunities across all ~141 subnets, recommending whichever path yields the highest net TAO return.

**Live data**: [`https://dkfh19zkgqq18.cloudfront.net/llms.txt`](https://dkfh19zkgqq18.cloudfront.net/llms.txt)

**Vision**: 7-stage autonomous TAO accumulation machine. Stages 1 (COLLECT) and 2 (RESEARCH) are deployed; Stage 3 (STRATEGIZE) is next. **Current state and what is deployed: [`.kiro/steering/handoff.md`](.kiro/steering/handoff.md) and [`status-2026-12-18.html`](status-2026-12-18.html).** See [`kb/product-vision-roadmap.md`](kb/product-vision-roadmap.md).

## What it answers

Per subnet: how much a miner earns (and whether the incentive is burned), how crowded it is, how a delegator's staking return compares, and what the risks are. Output is `rankings.json` and `staking_rankings.json`.

Per-subnet intelligence includes: reward model (winner-take-all or distributed), Gini coefficient, deregistration risk, emission trends, validator landscape, self-mining risk, incentive burn, alpha APR (net and gross of validator take, with root share), net TAO flow, price trend, and a risk-adjusted attractiveness score.

Example row (illustrative field names; live values at the URL above):

```
netuid 1 | net_tao_yield 2.2 TAO/day | real_apy_percent 58 (net APR) | alpha_apr_gross_percent 68 | incentive_burn 0.54
netuid 95 | net_tao_yield 0 | real_apy_percent 95 | incentive_burn 1.0  (all miner incentive burned)
```

## Status

**Version**: 0.1.0, deployed in AWS account 651484323929 (us-east-1), last deployed 2026-12-31 (`198330f`; application image `c9ee123`). All active subnets are collected once a day; rankings are generated at 06:00 and 18:00 UTC.

**Snapshot Spine v1 (deployed 2026-12-31 in shadow mode; application code `c9ee123`, alarm coverage `198330f`; originally deployed 2026-12-30 from `d94afed`):** the approved design in
`.kiro/specs/snapshot-spine-v1/` is live behind `CONFIG|SNAPSHOT_SPINE` (mode off | shadow | on). The CDK deploy
completed `UPDATE_COMPLETE` at 13:56 UTC with the hourly `tao-snapshot-controller` rule, collection-queue ESM,
scoped IAM, alarm swap to `tao-pipeline-liveness`, lifecycle split and budget cap 26. Mode=off was written and
read back before the deploy; the deployed controller returned disabled, then config was switched to shadow.
The first hourly tick at 14:05 UTC completed in 6.963 s / 101 MB and wrote protocol snapshot
`snap-20261230T14Z-b9833941` (OBSERVED). Discovery at 14:24 UTC published 0 liveness findings and the alarm is
OK with the 144 legacy schedules intact. The deployed image pins bittensor 10.3.2; worker smoke in that
version read SN24 in 9.25 s and SN1 in 9.04 s at 196 MB. The local suite is 1147 passed. The first daily
shadow attach at 00:05 UTC on 2026-12-31 produced `snap-20261231T00Z-b9838122` INVALID with 3 non-finite
ROI findings at `roi_estimate.days_to_recoup` (44/62/109) while all 7 workers succeeded. The finite-9999 ROI
sentinel, same-snapshot status refresh and ActiveSchedules pagination fixes are live in `c9ee123`, deployed
2026-12-31 15:55 UTC. The next required shadow cycles are 1 Jan and 2 Jan 2027, with earliest cutover
2027-01-03 00:05 UTC if both cycles reach SHADOW_COMPLETE with ready evidence and remaining gates pass.
The 2026-12-31 alarm coverage adjustment (commit `198330f`, deployed 2026-12-31 20:25 UTC) consolidates the two per-DLQ alarms into
`tao-dlq-not-empty` using array-form metric math `MAX([FILL(m_collection, 0), FILL(m_process, 0)])` and adds
`tao-snapshot-controller-errors`, keeping 10 alarms. The first deploy attempt was rejected by CloudWatch for
positional MAX and rolled back; the corrected array form is live and all 10 alarms are OK. See `kb/snapshot-spine.md`.

**Finalizer incident resolved (2026-12-24):** the OverflowError that began at 06:00 UTC on 2026-12-20 is fixed in `99ab7fd`, deployed at 05:43 UTC. The 06:00 UTC Finalizer run succeeded with 143 rankings and a fresh site at 06:00:52 UTC; the error alarm is OK and Lambda Errors are zero.

**Data-foundation deployment (2026-12-25, `a54a682`):** the data-quality, v440-v602 protocol-collection and Phase 2 batches are live. Incentive Burn is `MinerBurned[netuid].bits / 2**32`; `owner_incentive_diagnostic` is separate; R3 realized-emission APR wiring stays deferred. The RANKING|LATEST guard, protocol snapshot, realized-emission study and Taostats validator are deployed or available locally. 760 tests pass; pre-deploy `validate_all_metrics.py` is 5/5 and `validate_chain_assumptions.py` is 15/15. R2.7 passed: SN62 14.64 s / 229 MB and SN1 10.92 s / 266 MB, both 200/no FunctionError against 30 s / 1024 MB. Next: the Data Foundation plan in `kb/data-readiness-improvement-plan-2026-12-25.md`.
| Phase | Status | Description |
|-------|--------|-------------|
| 1. Validation | Complete | SDK connectivity, DynamoDB, SQS/SNS validated |
| 2. Core Infrastructure | Complete | StateManager, StorageLayer, Instrumentation, Validation, Circuit Breaker, execution budgets |
| 3. Metrics Engine | Complete | 19 pure functions, property, unit and golden tests |
| 4. Lambda Handlers | Complete | Discovery, Collector, Processor, Finalizer, Researcher, Market Observer; Strategizer is a stub |
| 5. Site & Deployment | Complete | Jinja2 site, CDK, E2E test, sanity check |
| Remediation 2026-12 | Complete | Zero-data bug fixed, free-tier caps, APR and burn math corrected and validated against the chain and Taostats |

Known open items are listed in the handoff (non-default-weight APR and the deferred R3 realized-emission wiring, Taostats tolerance calibration, SN62 collector timeout, emission noise, and the Data Foundation v1 plan).

## Quick Start

```bash
# Requires Python 3.12+ (system Python 3.9 won't work)
# Install via Homebrew if needed: brew install python@3.12

# Create virtual environment with Python 3.12
/opt/homebrew/bin/python3.12 -m venv .venv
source .venv/bin/activate

# Install dependencies (includes dev tools: pytest, hypothesis, moto)
pip install -e ".[dev]"

# Run tests (deployed a54a682 had 760 passing; local Snapshot Spine tree is 1147 passed after review remediation)
pytest tests/ -q

# Check the math against the live chain (read-only, public RPC, no AWS needed)
python scripts/validate_chain_assumptions.py
python scripts/validate_all_metrics.py

# Read a block-pinned v440-v602 protocol snapshot (emission weights, v509 flow/gate state,
# runtime version and block). Writes output/protocol-snapshot.json; needs no AWS credentials.
python scripts/protocol_snapshot.py

# Local read-only R1 realized-emission study (replay the committed golden fixture offline)
python scripts/realized_emission_study.py --fixture tests/fixtures/realized_emission_golden.json \
  --no-network --out /tmp/replay.json
# R5 Taostats validation, offline fixture (live mode fetches the pages >= 2 s apart)
python scripts/validate_taostats.py --offline tests/fixtures/taostats-validation-2026-12-24.json \
  --out output/taostats-validation-2026-12-24.json
```

> **Note**: The Bittensor SDK requires Python 3.12+. If `pip install` fails with a Python version error, ensure your venv was created with `python3.12`, not the system default.

## Architecture

```
Discovery Lambda (hourly safety net)
    ├── Queries chain for active subnets
    ├── Checks each subnet's processed_at for staleness
    └── Creates EventBridge one-time schedules for new/stale subnets
                │
                ▼
EventBridge Scheduler (one-time, per subnet, self-perpetuating)
                │
                ▼
SubnetCollector Lambda (one subnet per invocation)
    ├── Collects metagraph, hyperparams, alpha price, reg cost
    ├── Validates (warn on quality issues, don't reject)
    ├── Stores raw snapshot to S3
    └── Sends SQS message → Processing Queue
                │
                ▼
Processor Lambda (one subnet per invocation)
    ├── Computes metrics (pure functions)
    ├── Stores derived metrics to S3, profiles to DynamoDB
    └── Creates next EventBridge schedule (+24 h, self-perpetuating)
                │
                ▼
Finalizer Lambda (aggregator, 06:00 and 18:00 UTC)
    ├── Reads ALL derived metrics from S3
    ├── Generates rankings + daily briefing
    └── Generates HTML site → S3 → CloudFront
```

- **Compute**: AWS Lambda (Container Image) — Bittensor SDK too large for zip deployment
- **Orchestration**: Self-scheduling loops via EventBridge Scheduler one-time schedules
- **Storage**: S3 (private data) + S3 (CloudFront site) + DynamoDB (state/metrics)
- **Scheduling**: Discovery Lambda (hourly) + per-subnet self-scheduling (every 24 h)
- **Site**: Jinja2 + Tailwind CSS (dark theme) via CloudFront
- **Cost**: about $0.30 to $0.40 a month (S3, ECR, DynamoDB are not free in this account); Lambda is bounded to under the 400K GB-s free tier by daily invocation caps, enforced in code and tested in CDK

## Project Structure

```
├── .kiro/                    # Kiro specs and steering
│   ├── specs/                # Requirements, design, task plans
│   └── steering/             # Coding standards (auto-loaded)
├── kb/                       # Knowledge base (research, decisions)
├── lambda/
│   ├── src/                  # Application code
│   │   ├── models/           # Pydantic data models
│   │   ├── processor/        # Metrics engine + handler
│   │   ├── discovery/        # Discovery Lambda (hourly safety net)
│   │   ├── strategizer/      # Stage 3 stub (scoring, optimizer)
│   │   ├── subnet_collector/ # SubnetCollector Lambda (per-subnet)
│   │   ├── finalizer/        # Finalizer Lambda (aggregator)
│   │   ├── state/            # DynamoDB state manager
│   │   ├── storage/          # S3/local storage layer
│   │   ├── site_generator/   # HTML site generation
│   │   ├── researcher/      # Stage 2: subnet repo research
│   │   └── market_observer/ # High-frequency cache + time-series
│   ├── templates/            # Jinja2 HTML templates
│   ├── Dockerfile            # Lambda container image
│   └── requirements.txt      # Pinned production dependencies
├── cdk/                      # AWS CDK infrastructure
├── tests/
│   ├── properties/           # Hypothesis property-based tests
│   ├── unit/                 # Unit tests with moto
│   ├── integration/          # End-to-end tests
│   └── cdk/                  # Infrastructure tests
├── scripts/                  # Deploy, verification, validation and AWS audit scripts (see OPERATIONS.md)
└── pyproject.toml            # Package configuration
```

## Key Design Decisions

See `kb/architecture-decisions.md` for full rationale.

- TAO accumulation as primary objective (not USD)
- Assembly-line FSM model (not agent swarm)
- Dual classification: subnet category + mining style
- Configurable thresholds in DynamoDB (editable via AWS Console)
- Two-bucket S3 isolation (private data + public site)
- TDD with mandatory property-based tests for all algorithms, plus golden tests from recorded chain and Taostats values for correctness
- Hard daily invocation caps and zero retries so cost cannot run away (`lambda/src/execution_budget.py`)
