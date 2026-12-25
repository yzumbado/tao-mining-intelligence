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

**Version**: 0.1.0, deployed in AWS account 651484323929 (us-east-1), last deployed 2026-12-24 (`99ab7fd`). All active subnets are collected once a day; rankings are generated at 06:00 and 18:00 UTC.

**Finalizer incident resolved (2026-12-24):** the OverflowError that began at 06:00 UTC on 2026-12-20 is fixed in `99ab7fd`, deployed at 05:43 UTC. The 06:00 UTC Finalizer run succeeded with 143 rankings and a fresh site at 06:00:52 UTC; the error alarm is OK and Lambda Errors are zero.

**Local data-quality + protocol-collection batch (2026-12-24, not committed or deployed):** the validation gate passes, the net-flow EMA uses daily differences of the live cumulative `SubnetTaoFlow` counter, `taoflow_health` reads real histories, and the Collector now captures emission weights, v509 credited flow and emission-gate info. `scripts/protocol_snapshot.py` produced a block-pinned snapshot at block 9,793,581 (spec 602, 143 subnets); independent Taostats validation matched 9 subnets. 478 tests pass. See the handoff, `kb/protocol-snapshot.md`, and `output/protocol-decision-2026-12-24.md`.

**Phase 2 batch (same local tree, not committed or deployed):** Incentive Burn is now `MinerBurned[netuid].bits / 2**32` in snapshot, derived metrics and ranking (`owner_incentive_diagnostic` is a separate diagnostic; the weight burn slot is distinct). The local realized-emission study (R1) has its pure helper and replay fixture and is NOT wired to production (R3 deferred); the RANKING|LATEST item-size guard (soft 368,640 B / hard 409,600 B; the pre-R2 330,902 B fixture is kept as legacy; the current-schema fixture is 361,574 B) protects DynamoDB writes; `scripts/validate_taostats.py` automates the Taostats checks. **759 tests pass.** The R2.7 real Collector timing gate and product sign-off are still pending before deploy.

| Phase | Status | Description |
|-------|--------|-------------|
| 1. Validation | Complete | SDK connectivity, DynamoDB, SQS/SNS validated |
| 2. Core Infrastructure | Complete | StateManager, StorageLayer, Instrumentation, Validation, Circuit Breaker, execution budgets |
| 3. Metrics Engine | Complete | 19 pure functions, property, unit and golden tests |
| 4. Lambda Handlers | Complete | Discovery, Collector, Processor, Finalizer, Researcher, Market Observer; Strategizer is a stub |
| 5. Site & Deployment | Complete | Jinja2 site, CDK, E2E test, sanity check |
| Remediation 2026-12 | Complete | Zero-data bug fixed, free-tier caps, APR and burn math corrected and validated against the chain and Taostats |

Known open items are listed in the handoff (non-default-weight APR and the deferred R3 realized-emission wiring, the pending R2.7 Collector timing gate, SN62 collector timeout, emission noise).

## Quick Start

```bash
# Requires Python 3.12+ (system Python 3.9 won't work)
# Install via Homebrew if needed: brew install python@3.12

# Create virtual environment with Python 3.12
/opt/homebrew/bin/python3.12 -m venv .venv
source .venv/bin/activate

# Install dependencies (includes dev tools: pytest, hypothesis, moto)
pip install -e ".[dev]"

# Run tests (759 passing in the local working tree; 363 on deployed 99ab7fd)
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
