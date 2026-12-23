---
inclusion: always
---

# Agent Handoff: TAO Mining Intelligence Pipeline

## Who Is the User

- SDM at Amazon, strong software development knowledge
- Wants a partnership, not a boss/subordinate dynamic — push back when something is wrong
- Values rigorous thinking — proactively identify gaps, don't wait to be asked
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
- **Commit frequently**: After completing a phase or fixing a bug, commit and push

## Project Overview

An autonomous pipeline that continuously collects Bittensor subnet data, computes mining/validating intelligence metrics, and serves structured data to Kiro for TAO accumulation strategy decisions.

**Primary goal**: Accumulate TAO through mining or validating — not USD conversion.

**Long-term vision**: A 7-stage autonomous TAO machine that discovers opportunities, researches requirements, builds mining agents, tests strategies, deploys on-chain, and self-optimizes. See `kb/product-vision-roadmap.md` for the full roadmap.

**Current stage**: Stage 1 (COLLECT) and Stage 2 (RESEARCH) are deployed. The ScaleType/zero-data bug and the cost guardrails were fixed and DEPLOYED on 2026-12-15 (339 tests). SN1 and SN95 were verified end to end with real values; the other subnets recover as each one's daily schedule fires, and rankings.json refreshes at the next Finalizer run. Next meaningful work after the 24-hour full-cycle check: Stage 3 (STRATEGIZE).

**Stage summary** (see `kb/product-vision-roadmap.md` for full detail):
```
Stage 1: COLLECT    ✅   — on-chain data, metrics, rankings (daily per subnet, twice-daily rankings)
Stage 2: RESEARCH   ✅   — GitHub repo analysis, hardware requirements (7-day cycle)
       + Market Observer — price + pool_tao every 60 min (accumulating data, no consumers yet)
Stage 3: STRATEGIZE ← NEXT — given my resources, which subnets to enter?
Stage 4: BUILD             — generate/adapt mining agents
Stage 5: TEST              — simulate before risking TAO
Stage 6: DEPLOY            — register on-chain, deploy compute
Stage 7: OPTIMIZE          — compare actual vs predicted, self-improve
```

## Bittensor in 60 Seconds

Bittensor is a decentralized network where ~138 **subnets** compete for TAO tokens (like ETH for Ethereum). Each subnet is a marketplace for a specific AI task — computer vision, LLM inference, data storage, etc. Two roles:

- **Miners** provide work (GPU compute, AI inference) and earn TAO based on quality
- **Validators** score miners' work and earn TAO for maintaining quality

Each subnet has its own **alpha token** (like an LP token) that trades against TAO on an AMM pool. When you stake/mine on a subnet, you earn alpha which you convert to TAO.

**Our pipeline answers**: "Which of the 138 subnets should I register on to earn the most TAO?" — considering yield, competition, risk, and liquidity. Think of it as a Bloomberg terminal for Bittensor mining opportunities.

## How the Output Is Used

The user (or Kiro agent) reads our `rankings.json` and makes decisions like:
- "SN44 has 82% APY and low self-mining risk → stake 1000τ there"
- "SN97 scores 0.0 (self-mining=1.0) → avoid, emissions will be blocked"
- "SN9 yields 95τ/day but only 1 earning miner → extreme WTA, only enter if I can be top"
- "SN95 owner_concentration=1.0 → owner controls all miner emission, proprietary software locks out competition"
- "SN9 yields 95τ/day but only 1 earning miner → extreme WTA, only enter if I can be top"

## How to Orient Yourself

1. **Start here**: This file (handoff.md) — project context, pending tasks, session history
2. **Architecture**: `.kiro/specs/tao-mining-intelligence-pipeline/design.md` — 425-line system design (rewritten 2026-06-03)
3. **Requirements**: `.kiro/specs/tao-mining-intelligence-pipeline/requirements.md` — 19 requirements (rewritten 2026-06-03)
4. **Coding standards**: `.kiro/steering/coding-standards.md` — ALWAYS follow these
5. **Current work**: `kb/epic-metrics-validation.md` — active epic with pending tasks
6. **Knowledge base**: `kb/` directory — research findings, architecture decisions, validation audits
7. **Validated SDK behavior**: SDK Gotchas section below + `kb/bittensor-mining-research.md`

## Pipeline Data Flow

```
Discovery Lambda (hourly safety net)
    ├── Queries chain for active subnets
    ├── Checks collected_at/processed_at/collection_attempt_at for staleness (>26h)
    └── Creates EventBridge schedules for new/stale subnets (zero retries)
                │
                ▼
EventBridge Scheduler (one-time, per subnet, self-perpetuating every 24h)
                │
                ▼
SubnetCollector Lambda (one subnet per invocation, once per day)
    ├── Records collection_attempt_at before chain I/O
    ├── Collects metagraph from Bittensor chain
    ├── Collects hyperparameters, alpha price, reg cost, delegate_take
    ├── Unwraps scale_info storage values via src.chain_values.to_int
    ├── Validates (warn on quality issues, don't reject)
    ├── Stores raw snapshot to S3 (with collected_at, source_block)
    └── Sends SQS message → Processing Queue
                │
                ▼
Processor Lambda (one invocation per subnet)
    ├── Reads raw snapshot from S3
    ├── Reads previous-day snapshot for trend comparison
    ├── Runs MetricsEngine (pure functions) on the data
    ├── Stores derived metrics to S3 (with processed_at)
    ├── Writes profiles to DynamoDB (with processed_at)
    └── Creates next EventBridge schedule (+24h ±10 min, zero retries)
                │
                ▼
Finalizer Lambda (twice daily: 06:00 + 18:00 UTC via EventBridge)
    ├── Reads ALL derived metrics from S3 (today + yesterday fallback)
    ├── Parallel reads via ThreadPoolExecutor (16 workers)
    ├── Generates rankings (20 fields per subnet, up to 138 subnets)
    ├── Generates staking rankings (per-subnet delegate_take)
    ├── Generates daily briefing (alerts, new subnets)
    ├── Generates HTML site → S3 → CloudFront
    └── Stores rankings + briefing to S3 + DynamoDB
```

**Independent loops (not in the Stage 1 chain):**
```
SubnetResearcher Lambda (one subnet, 7-day cycle)
    ├── Triggered by Discovery (research staleness > 7 days)
    ├── Fetches GitHub repo: README, Dockerfile, deps
    ├── Deterministic parsing: GPU, model type, difficulty
    └── Stores RESEARCH#latest to DynamoDB

Market Observer Lambda (all subnets, every 60 min via EventBridge)
    ├── Queries chain: alpha_price + pool_tao per subnet
    ├── Writes CACHE#{netuid}|MARKET_DATA (latest for any consumer)
    └── Appends HISTORY#{netuid}|{timestamp} (time-series, 30-day TTL)
```

## Reference Implementation: Collector Lambda

The SubnetCollector is the completed reference for how Lambda handlers should be built. Use it as the pattern for new handlers:

- **Handler**: `lambda/src/subnet_collector/handler.py` — module-level singletons for config/state/storage, `handle()` entry point, full instrumentation
- **Pattern**: Module caches (`_config`, `_state_manager`, `_storage`), reset in test fixtures. Tests use `@mock_aws` + moto. Each test class covers one concern.

## Key Architecture Decisions

- **Container Image Lambda** (not zip) — Bittensor SDK is 200-300MB
- **Self-scheduling per-subnet loops** (AD18) — each subnet refreshes independently at daily cadence
- **EventBridge Scheduler one-time schedules** — self-cleaning, exact timing, no orchestrator in hot path
- **Discovery Lambda** (hourly) — safety net for new/stale subnets, not a coordinator
- **Rankings generated twice daily** — recomputed at 06:00 + 18:00 UTC from all available derived metrics
- **Two S3 buckets** — private data + CloudFront-only site
- **DynamoDB single-table** with split profiles (400KB limit)
- **Jinja2 + Tailwind CSS** (not MkDocs) — direct HTML generation
- **Configurable thresholds** in DynamoDB (editable via AWS Console)
- **Execution budgets** — DynamoDB atomic per-day counters cap each Lambda. Combined with timeouts, the pipeline is bounded to 351,900 GB-s/month even if every invocation times out. Fails closed on counter errors.
- **Explicit retry caps** — Scheduler targets and Lambda async invoke configs use zero retries. Discovery is the only recovery path, with collection_attempt_at cooldown.
- **Chain storage value unwrapping** — `src/chain_values.to_int()` handles scale_info wrappers; raw int() caused silent zero data.
- **Alarm routing** — all 10 free-tier alarms notify SNS email. Market Observer alarm uses observed-subnet count, not Lambda Errors.
- **Circuit breaker** + per-operation timeouts
- **Validation warns, doesn't reject** — data quality flag in metadata, processing continues

## SDK Gotchas (Validated Live)

- `blocks_since_last_step` is a **plain int scalar**, NOT per-neuron array — cannot index with `[i]`
- `mg.n` is a **numpy ndarray scalar** — use `int(mg.n)` for range() and JSON serialization
- `mg.block` is a **numpy ndarray scalar** — this is the current chain block, use `int(mg.block)`
- `mg.block_at_registration[0]` is NOT the current block — it's UID 0's registration block (historical)
- `mg.hotkeys[i]` returns plain `str` — no cast needed
- `R` (rank) and `T` (trust) fields **don't exist** in SDK v10
- Emission is in **alpha tokens per tempo** — multiply by `7200/tempo` for daily
- `active` field is int64 (0/1), not bool — cast with `bool()`
- Registration cost from chain is in RAO — divide by 1e9 for TAO
- `get_subnet_price()` returns a Balance object — use `float(price)`
- Only 4/247 miners earn on SN1 (extreme Winner-Takes-All)
- Finney endpoint sometimes hangs — circuit breaker handles this
- No NaN/Inf observed in emission arrays on SN1 (but guard against it)
- `mg.AS` includes **consensus-locked alpha beyond the pool** — NOT pure staked alpha. For APY, use `pool_tao / alpha_price` as denominator.
- `mg.S` is NOT just TAO stake — it's total effective weight (alpha + root-weighted TAO). `sum(mg.S) * price > TVL`.
- `mg.TS` = `mg.S - mg.AS` (root TAO portion only), NOT total_stake = S + AS.

## Dead Ends — Do NOT Repeat

These approaches were tried and failed. Do not re-attempt without new evidence:

1. **Compound APY annualization** — `(1+daily_rate)^365` explodes at daily rates >0.5%. Was adjusted 6 times with different thresholds (200%, 3%, 0.5%), always had edge cases. Final solution: simple APR (`rate × 365 × 100`). Never overflow, never needs a guard.

2. **Observed APY from SubnetAlphaOut delta** — AlphaOut grows from BOTH emission AND staker inflow. Cannot isolate emission. Produces 38× overstated numbers. Tried and removed in June 2026.

3. **bittensor.ai API** — Cloudflare-protected, returns challenge pages. Cannot scrape.

4. **taostats API** — Requires paid Pro key. We use their documented methodology as reference but can't call their endpoints.

5. **Static repo URL mappings as truth** — 38-56% go stale within months. Always validate URLs before fetching.

6. **Market Observer cache as APY data source** — The cache stores price + pool_tao. This is NOT enough for APY (need emission, which comes from metagraph). APY correctly computed from Collector's metagraph snapshot.

## Code Structure

```
lambda/src/
├── config.py              # PIPELINE_ENV switching (local vs aws)
├── instrumentation.py     # Tracing with trace_id propagation
├── validation.py          # Data validation at ingestion (incl. NaN/Inf guard)
├── circuit_breaker.py     # Circuit breaker + timeout utilities
├── thresholds.py          # Configurable parameters with defaults
├── chain_values.py        # scale_info wrapper unwrapping (to_int)
├── execution_budget.py    # Hard daily invocation limits + fail-closed guard
├── sanity_check.py        # Post-processing data quality checks
├── lambda_patch.py        # Bittensor multiprocessing.Queue patch for Lambda
├── models/
│   ├── enums.py           # All enumerations
│   └── schemas.py         # All Pydantic v2 data models
├── state/
│   └── state_manager.py   # DynamoDB FSM + config + hotkey tracking
├── storage/
│   └── storage_layer.py   # S3/local filesystem with compression
├── discovery/
│   └── handler.py         # ✅ Discovery Lambda (hourly safety net)
├── subnet_collector/
│   └── handler.py         # ✅ SubnetCollector Lambda (one subnet per invocation)
├── processor/
│   ├── metrics.py         # ALL algorithms (17 pure functions, no AWS)
│   └── handler.py         # ✅ Processor Lambda (metrics + profiles + hotkeys)
├── finalizer/
│   └── handler.py         # ✅ Finalizer Lambda (briefing + ranking + site + conformance)
├── site_generator/
│   └── generator.py       # ✅ Jinja2 HTML generation
├── researcher/
│   └── handler.py         # ✅ Stage 2 subnet repo research
└── market_observer/
    └── handler.py         # ✅ High-frequency cache + time-series (60-min cadence)
```

## What's Next (Post-Development)

### Production Status: REMEDIATION DEPLOYED 2026-12-15, FULL-CYCLE CHECK PENDING

The stack was updated on 2026-12-15 (UPDATE_COMPLETE; first attempt rolled back
on the anomaly-monitor limit). Code is still uncommitted in git. Before the
deploy, live rankings (139 subnets) had all economic fields at zero. After it,
SN1 and SN95 verified with real values (scripts/verify_deploy.sh: 14/14 checks).
The remaining subnets update as their schedules fire over ~24h.

- HourlyDiscovery (every 1h) → **ENABLED** — 24 invocations/day, 0 errors
- DailyFinalizer (06:00 UTC) → **ENABLED**
- DailyFinalizerEvening (18:00 UTC) → **ENABLED**
- MarketObserverSchedule (every 60 min) → **ENABLED** — 24 invocations/day
- EventBridge Scheduler → **138 subnet schedules ENABLED**

**Data health (verified live 2026-12-13)**:
- alpha_price, pool_tao_liquidity, net_tao_yield, real_apy_percent,
  registration_cost_tao, price_trend_7d are 0 for all 138 subnets.
- staking_rankings.json is `[]` because the generator filters on zero price/pool.
- Root cause: chain returns scale_info wrapper objects. The deployed code calls
  `int(wrapper)`, throws TypeError, catches it, and skips the snapshot write.
- Finalizer conformance logs `real_apy_all_zero` and `apy_too_low_overall` but
  only as warnings. No notification was configured.
- Briefing is healthy: 138 processed, 0 failed, 0 new.

**Cost health (verified via Cost Explorer and Free Tier API)**:
- Account plan: PAID, $0 credits. Always-free limits still apply.
- Current month forecast: $0.398. July-Nov baseline: $0.29-$0.35/month.
- Lambda Free Tier forecast: 74,311 / 400,000 GB-s (18.6%), 9,954 / 1M requests.
- June total was $56.99, but only $0.67 was Lambda. CloudFront was $47.98 and
  S3 was $5.84. The account also has an unrelated AiDevDayStack.
- Budget exists but has no subscribers (fixed: budget `tao-pipeline-monthly-limit-v2`
  deployed with 50% actual and 100% forecast email notifications). The account's
  single allowed anomaly monitor already exists, so CDK cannot create another (the
  first deploy attempt on 2026-12-15 failed on this and rolled back). Its alert
  threshold was lowered from "$100 AND 40%" to "$1" on 2026-12-15 with
  `scripts/tighten_anomaly_alerts.sh --apply`, outside CDK.
- AiDevDayStack teardown completed and verified 2026-12-13: stack, both buckets,
  Lambda/API Gateway log groups, and CloudFront distribution EJI20IEK1QHKZ are
  gone. The account now contains only the TAO pipeline and shared CDK resources.

**Remediation (deployed 2026-12-15, not yet committed to git)**:
- `src/chain_values.py`: ScaleType-safe `to_int()` used by collector and market
  observer, with integration tests.
- `src/execution_budget.py` + StateManager atomic counter: daily invocation
  caps, fail closed. Combined with timeouts, worst-case pipeline usage is
  351,900 GB-s/month (88% of free tier).
- Scheduler targets and Lambda async configs use zero retries.
- Discovery uses `collection_attempt_at` to prevent hourly retry storms.
- Collector concurrency 2 → 10, timeouts reduced (collector 30s, processor 15s (cap 400/day),
  finalizer 120s, researcher 30s), schedule jitter ±10 min.
- S3 lifecycle: raw expires 90d, derived metrics 180d. DynamoDB TTL enabled.
- All 10 alarms route to SNS email; Market Observer alarm uses observed-subnet
  count instead of Lambda Errors.
- Budget notifications added; cost allocation tag added.

**Previous pause context**: A 3-day invocation spike (June 18-21) caused by Discovery re-scheduling race condition pushed GB-seconds to 450K/400K (13% over free tier). Root cause fixed in commit `d023f63`. Pipeline paused June 28, re-enabled after July free tier reset. See `kb/runbook-pipeline-pause-resume.md` for full root cause analysis and pause/resume SOP.

### Deployment: COMPLETE ✅ (2026-05-17, re-enabled ~2026-07-01)

### Architecture Decision 18: Independent Subnet Refresh (FULLY IMPLEMENTED)
- All phases complete: self-scheduling loops, Discovery Lambda, Aggregator invocation, documentation overhaul
- Old batch resources removed from CDK (Orchestrator, SNS, completion queue)
- llms.txt, metadata.json, staleness alarm all deployed
- See `kb/architecture-decision-18-independent-refresh.md` for full design

### Completed:
- ✅ All 5 development phases complete (SDK validation → core infra → metrics → handlers → site/deploy)
- ✅ 339 tests passing locally (property, unit, integration, CDK)
- ✅ 17 metric algorithms + price trends, all cross-validated against live chain
- ✅ Security hardening, SNS alerting, conformance post-conditions
- ✅ AD18 independent refresh fully implemented (old batch model removed)
- ✅ Local cost/data remediation implemented (see Production Status)

### Descoped (Phase 2+):
- `subnet.html` and `health.html` templates (4 templates shipped, 2 deferred)
- Docker Compose local dev environment
- Smoke test script (E2E integration test covers this with moto)
- JSON Schema files in config/schemas/ (outputs are validated by Pydantic models instead)
- LLM-powered Subnet Researcher

### Product review 2026-12-15 (math, process, tests)

Full write-up: `math-and-test-review.html`. Verified against live chain data
(`output/chain-check.json`): emission conversion (sum E x 7200 / tempo equals
0.82 x 7200 alpha/day on 5 of 6 subnets), miner yield, pool alpha identity, owner
concentration.

Fixed in the working tree, NOT yet deployed (339 tests):
- `get_stake_history` returned the OLDEST 8 days; it now returns the latest 8.
- Attractiveness score is multiplied by `1 - max(self_mining_risk, incentive_burn)`.
- Reward model is classified from earning miners only (`_miner_emissions`); 1-2
  earners are WINNER_TAKES_ALL, none are UNKNOWN.
- Finalizer publishes `ConformanceFindings`; alarm `tao-conformance-findings` replaces
  the redundant `tao-finalizer-duration-high` (still 10 alarms).
- Finalizer and Discovery error alarms now fire at 1 error (5 in 15 min was
  unreachable at 2 runs/day and 1 run/hour).

Implemented locally (tests pass, not deployed):
- `real_apy_percent` is now NET alpha APR: (1 - root_proportion) x validator emission/day /
  alpha staked on validators x 365, less the average delegate take. `alpha_apr_gross_percent`
  and `root_proportion` are stored beside it. `MetricsEngine.compute_alpha_apr` replaces
  `compute_real_apy`. Staking rankings use the same value (`net_apy_percent`, `gross_apr_percent`).
- `owner_concentration` is replaced by `incentive_burn` (`compute_incentive_burn`): the
  incentive of the neuron whose hotkey is `SubnetOwnerHotkey` (collector now stores
  `subnet_owner_hotkey`). That neuron is excluded (`real_miners`) from ROI yield, reward
  model and competitive density. Score penalty is `1 - max(self_mining_risk, incentive_burn)`.
- Golden tests (`tests/unit/test_golden_chain.py`, fixture `tests/fixtures/chain_golden.json`)
  pin root proportion, validator share, burn and APR to chain values and Taostats.
- Flow signal measures alpha-stake compounding, not TAO flow; the chain's own
  `SubnetEmaTaoFlow` is already collected and should replace it.
- SN44: burn explains the zero yield; the extra 7.3% emission and 22 non-incentive
  earners are still unexplained.
- `validate_all_metrics.py` is circular (checks output against the same formulas).

### Open Bugs:
- **Production economic data is zero** (ScaleType wrapper TypeError). Fixed locally,
  not deployed. See Production Status.
- **Market Observer writes no history** in production. The local fix unwraps the
  same ScaleType values and raises on zero observed subnets; verify after deploy.
- **Researcher cadence anomaly**: 126 invocations/day vs ~20/day expected. Cost
  impact is negligible (~59 GB-s/month), but the cause is not yet understood.

### Known Limitations (not bugs):
- Slippage model uses constant-product formula but Bittensor now uses concentrated liquidity (v3) — our estimate is a conservative upper bound
- Emission trend shows "stable" for most subnets (correct: emissions are EMA-smoothed and rarely change >1%/day)
- bittensor.ai's headline "staker APY" includes alpha price appreciation; ours reports pure dividend yield — intentionally different metric
- S3/DDB/ECR baseline costs about $0.30/month. The architecture is bounded, not literally $0.

### Conformance System: DEPLOYED (Phase A+B)
- Inline post-conditions run in Finalizer on every invocation (10 checks)
- Checks: rankings count, NaN/Inf, sort order, briefing date, source_block, score spread, self-mining, APY range (overflow + floor)
- Logs structured findings to CloudWatch (never blocks pipeline)
- Phase C-E (cross-day drift, automated remediation) remain as backlog



### Session 2026-07-03 Findings (context for next agent):

#### Accomplishments:
- **P0 backlog cleanup verified**: Dead code (orchestrator/, collector/) already removed. pyproject.toml already pinned. Repo artifacts already cleaned. Only real fix: removed sys.path.insert from test_price_trend.py.
- **Owner-concentration signal implemented**: New metric `compute_owner_concentration()` detects when subnet owner's coldkey is an earning miner. Linear risk = emission share captured. Fully wired: Processor reads raw/chain-data → computes → stores in derived metrics. Finalizer reads → adds to rankings.json as `owner_concentration` field [0.0, 1.0].
- **13 new property tests**: 4 Hypothesis (200 examples each) + 9 deterministic edge cases. Total test count: 279.

#### Key Design Decisions:
1. **Linear risk model** (risk = owner_emission_share): No thresholds to calibrate. Monotone and interpretable. Owner capturing 60% gets risk 0.6, not a binary flag.
2. **Complementary to self_mining_risk**: self_mining_risk detects validator-miner coldkey overlap. owner_concentration detects owner-as-miner regardless of validator independence. Both can be zero or both can flag simultaneously.
3. **Reads already-collected data**: chain-data snapshot (SubnetOwner query) was being collected but not consumed by Processor. No new chain queries needed.

#### Limitation:
- Cannot detect owners using a DIFFERENT coldkey for mining (requires off-chain wallet graph analysis, future Stage 3+ work).

### Session 2026-06-07 Findings (context for next agent):

#### Major Accomplishments:
- **APY formula finalized** — switched to simple APR (`daily_rate × 365 × 100`). No compound, no threshold, no overflow possible. Validated against all 129 live subnets: max 2787%, median 93%.
- **Self-mining risk fixed** — tightened thresholds (diversity <10%, coldkey overlap ≥50% of validators). 98/129 false positives → 11/129 correctly flagged.
- **Market Observer deployed and cleaned** — captures price + pool_tao every 60 min for all 129 subnets. Stripped dead alpha_out/pool_alpha fields.
- **Stage 2 RESEARCH complete and deployed** — SubnetResearcher Lambda live, 22 repos mapped, CDK wired, Discovery staleness check working.
- **Full audit completed** — all docs synced with code, stale tasks updated, dead code annotated.

#### Key Lessons Learned (apply to future work):
1. **Don't use compound annualization for yield that isn't auto-compounded.** Bittensor staking doesn't reinvest automatically. Simple APR is the honest number.
2. **POC BEFORE building** — the "observed APY from Market Observer" effort (3 commits) was wasted because SubnetAlphaOut doesn't isolate emission from staker flow. A 5-minute POC would have caught this.
3. **Threshold-based guards are whack-a-mole.** Edge cases always fall just below the threshold. Linear formulas that can't overflow are better than guarded exponential formulas.
4. **Build consumers before infrastructure.** The Market Observer cache has zero readers. We built write-side first, but nothing benefits from it yet.
5. **Static repo mappings rot fast.** 38-56% of community-maintained Bittensor repo links are dead within months. Always validate URLs on use.

#### Current Production State:
- Pipeline: **RUNNING** ✅ (re-enabled ~2026-07-01 after free tier reset)
- Data: fresh daily — 129 subnets collected, rankings regenerated twice daily
- Rankings: live at https://dkfh19zkgqq18.cloudfront.net (continuously updated)
- Collector: ~131 invocations/day, avg 6.2s, 2-3 failures/day (self-healing via Discovery)
- Market Observer: 24 invocations/day (hourly price + pool_tao cache)
- Steady-state cost: ~8% of Lambda free tier (32K GB-s/month)
- Tests: 279 passing
- Tech debt: fully resolved (June 17 session)

#### Pending Tasks (next session):

**P1 — Option B: Price Trend Integration (COMPLETE ✅):**
- [x] Read 7-day price history from DynamoDB HISTORY#{netuid}|{timestamp}
- [x] Compute: 7-day price change %, volatility, trend direction
- [x] Add to rankings JSON: price_trend_7d, price_volatility_7d, trend_direction
- [x] Feed historical prices into compute_roi_estimates() for hold_vs_swap

**P0 — Deploy and verify data/cost remediation (NEXT):**
- [x] Finish AiDevDayStack teardown and verify no resources remain
- [ ] Confirm S3 retention: raw 90d, derived metrics 180d, or export first
- [ ] Review local diff, run `cdk diff`, deploy TaoPipeline from your terminal
- [ ] Verify one full collection cycle: nonzero alpha/pool/yield/APY/reg cost,
      non-empty staking rankings, incentive_burn present, no scale_info logs
- [ ] Re-run cost and Free Tier audit after 7 days
- [ ] Activate the `Project` cost allocation tag in Billing if tag-filtered budgets
      are desired

**P1 — Stage 3: STRATEGIZE (AFTER REMEDIATION):**
- [ ] Design: given user profile (hardware, capital, risk), produce allocation recommendation
- [ ] Consume rankings + research + price trends
- [ ] Lambda stub exists in CDK (tao-strategizer)

**P3 — Backlog:**
- [ ] Stage 2 RESEARCH: LLM enrichment S3 drop-box (Phase 3 of research design)
- [ ] Label slippage as "upper bound" in site HTML (done in JSON/schema, not in template)
- [ ] Update validate_all_metrics.py for new fields (earning_miners_count, delegate_take, pool_tao)
- [ ] Adapt validation gate for daily cadence (pre-deploy spot check currently uses live vs stale data)

> **Previous sessions**: See `kb/session-history.md` for 2026-06-01 and earlier findings.


## How to Run Tests

```bash
# Requires Python 3.12+ (project won't install on 3.9)
# If setting up fresh: /opt/homebrew/bin/python3.12 -m venv .venv

source .venv/bin/activate
.venv/bin/pytest tests/ -v          # All 339 tests
.venv/bin/pytest tests/properties/  # Property tests only
.venv/bin/pytest tests/unit/        # Unit tests only
.venv/bin/pytest tests/integration/ # E2E integration
.venv/bin/pytest tests/cdk/         # CDK assertions
python scripts/validate_all_metrics.py  # Cross-provider validation gate (needs internet)
python scripts/test_e2e_local.py    # Live chain test (needs internet)
```

**To deploy**: See `kb/runbook-validation-deploy.md` for full deploy flow, prerequisites, and troubleshooting. Quick: `./scripts/deploy.sh` (checks prereqs, runs tests, validates, deploys CDK).



## Status check 2026-12-18 (Fri 16:30 UTC)

Live (deployed Dec 15 code): 141 subnets in rankings.json, generated 06:00 UTC; no zero or NaN
in price, pool, registration cost or score; data age median 21 h. SN5 and SN123 stalled about
45 h (cause not investigated; needs `scripts/aws_log_audit.sh` from the user's terminal).
The site still shows the old APY (SN136 2,657%) and `owner_concentration`.

Independent validation (read-only, public chain):
- `scripts/validate_all_metrics.py` against live output: APY fails on 5/5 (expected, old formula
  deployed); price drift 0.2% to 7.6% is data age, not a defect; SN44 density fails (see below).
- `scripts/validate_chain_assumptions.py` (new, 15 subnets): 15/15 pass root proportion, burn,
  APR re-derivation and validator share 0.50. Output in `output/chain-assumptions.json`.
- Findings: (1) one epoch of emission is 0.72x to 1.11x of nominal, so yield and APR carry
  10% to 25% noise per snapshot; average stored daily emission over 7 days (open).
  (2) Competitive density counts non-validators with emission, so SN44 (13), SN51 (29) and
  SN75 (74) neurons with incentive 0 and dividends 0 inflate it; recommend requiring
  incentive > 0 (decision pending; probably the same neurons as SN44's unexplained 7.3% emission).
  (3) The deploy gate's 2% price tolerance ignores data age.

Pages updated: `status-2026-12-18.html` (new), banners on `apy-explained.html` and
`math-and-test-review.html`. 353 tests pass. Nothing committed since `8e8f6cf`; nothing deployed.
Next: user approves commit, deploy (`deploy.sh --skip-validation`, `verify_deploy.sh`), density decision.

## Deployed 2026-12-18 17:30 UTC
Commits through `a1e7419` are deployed (`deploy.sh --skip-validation`, stack UPDATE_COMPLETE; 356 tests pass).
`verify_deploy.sh` on SN1 and SN95: all checks pass (SN1 net APR 58.1%, burn 54.2%; SN95 burn 100%,
miner yield 0 is correct). Only SN1 and SN95 were reprocessed at that point; the other subnets pick up
`incentive_burn` and the new APR on their own schedules (about a day). The 06:00 UTC Finalizer run
on 2026-12-19 is the first clean rankings. The `output/` folder (live data copies, validation logs)
is gitignored; regenerate with `scripts/validate_all_metrics.py` and `scripts/validate_chain_assumptions.py`.

Open for review: 7-day emission averaging (single-epoch noise 10% to 25%), chain flow signal
(`SubnetEmaTaoFlow`), validation gate price tolerance vs data age, SN5/SN123 stalled since about
2026-12-16 (needs `aws_log_audit.sh`), what the zero-incentive earners on SN44/SN51/SN75 are.
