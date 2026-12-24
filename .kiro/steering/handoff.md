---
inclusion: always
---

# Agent Handoff: TAO Mining Intelligence Pipeline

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

## START HERE: current state (updated 2026-12-23)

**One paragraph.** Production runs the 2026-12-18 code from `a1e7419`; the docs commits after it are on
`origin/main` at `0bf5a24`. The 2026-12-18 deploy replaced the APY formula, replaced the owner-concentration
signal with the incentive burn, fixed the density, reward-model and stake-history logic, and added hard cost
caps. The 18:00 UTC Finalizer run on 2026-12-19 produced the first fully consistent rankings (141 rows with the
new fields). **The scheduled Finalizer has been failing since 06:00 UTC on 2026-12-20**, so the public site is
frozen at the 2026-12-19 18:00 UTC output. Root cause: `math.exp(-net_flow_ema / 500)` in
`compute_attractiveness_score` overflows when the latest-8-day EMA window seeds on a large one-day stake drop
(SN11, SN117, then SN43 as the window slid). A numerically stable sigmoid fix and regression tests are in the
local working tree; they are not committed or deployed.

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
| Collector, Processor, Finalizer, Discovery, Researcher, Market Observer, Strategizer Lambdas | Deployed, `UPDATE_COMPLETE` 2026-12-18 ~17:31 UTC |
| Daily invocation caps (`execution_budget.py`) and zero retries | Deployed |
| ScaleType fix (`chain_values.to_int`) | Deployed (live data is non-zero for 141 subnets) |
| Alpha APR (net, gross, root share) and staking rankings on it | Deployed; visible per subnet as it is reprocessed |
| Incentive burn replaces owner concentration; burn neuron excluded from miner yield, reward model and density | Deployed; same |
| Density counts only neurons with incentive > 0 | Deployed |
| Stake-history latest-days fix, miners-only reward model, conformance alarm | Deployed |
| `scripts/verify_deploy.sh`: SN1 and SN95 all checks pass after the deploy | Done |
| 18:00 UTC 2026-12-19 Finalizer run | Produced the last consistent output: 141 rankings with alpha APR, root proportion and incentive burn |
| Scheduled Finalizer since 06:00 UTC 2026-12-20 | **FAILING** with OverflowError in compute_attractiveness_score. The site is frozen at the 2026-12-19 18:00 UTC output. Local fix is not committed or deployed. |

### Test and verification state

- **356 tests passed on the deployed commit; 363 pass in the local working tree** (148 property, 180 unit, 6 integration, 29 CDK) after adding seven overflow regressions. `pytest tests/ -q`, about 20 seconds. If the jsii cache is not writable, set `JSII_RUNTIME_PACKAGE_CACHE_ROOT=/tmp/tao-jsii-cache`.
- `tests/unit/test_golden_chain.py` pins the math to values recorded from the chain and from Taostats
  (SN1, SN64, SN95, fixture `tests/fixtures/chain_golden.json`): emission conservation, root proportion
  (13.48%, 19.35%), validator alpha share, incentive burn (0.522, 1.0, 0), SN1 miner yield 2.30 TAO/day,
  gross APR (67.1, 35.0, 82.4), density.
- `scripts/validate_chain_assumptions.py` (read-only, public chain, 15 subnets): last run 2026-12-23 gave
  14/15. SN3 failed with emission total ratio 0.37, validator share 0.60 (expected 0.50), and 23 zero-incentive
  earners. The script does not call the changed attractiveness-score function; this is the open
  zero-incentive-earner/data-quality issue. Output `output/chain-assumptions.json`.
- `scripts/validate_all_metrics.py` compares LIVE output with values re-derived from raw chain storage (no call
  into `MetricsEngine`). Before the deploy it failed on APY (expected) and on price drift of 0.2% to 7.6%
  (data age, not a defect). Re-run it after the Finalizer overflow fix is deployed and a fresh run succeeds.
- `scripts/verify_deploy.sh`: runs the collector for chosen subnets, waits for the Processor, checks derived values.

### Active incident: Finalizer OverflowError (diagnosed 2026-12-23)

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
- Local fix in this working tree: evaluate the sigmoid in two sign branches so the `exp` argument is
  non-positive; seven regression tests in `tests/properties/test_ranking.py`; regenerated `kb/metrics-reference.md`.
  Full suite: 363 passed. No commit or deploy yet.
- Follow-up, not part of this crash fix: the 30-day EMA seeded from only 8 days is still biased. Defect 2
  proposes using `SubnetEmaTaoFlow` instead.

### Cost and safety bounds (all in code, do not loosen without review)

- Daily invocation caps per UTC day, DynamoDB atomic counter `BUDGET#<date>` / component, TTL 48 h, fails closed:
  collector 200, processor 400, discovery 24, market_observer 24, finalizer 2, researcher 200, strategizer 2.
- Timeouts and memory: collector 30 s / 1024 MB (reserved concurrency 10), processor 15 s / 512 MB,
  finalizer 120 s / 512 MB, discovery 60 s / 256 MB, researcher 30 s / 256 MB, market observer 120 s / 256 MB,
  strategizer 60 s / 256 MB. All retries are 0.
- Worst case if every invocation hits its timeout: 351,900 GB-s per 30-day month (363,630 for 31 days), against
  a free tier of 400,000. `tests/cdk/test_pipeline_stack.py` recomputes this from the synthesized template and
  fails if it exceeds the free tier. Measured usage is about 75K GB-s/month.
- S3 lifecycle: raw data expires after 90 days, derived metrics after 180. DynamoDB TTL is on.
- Baseline cost is about $0.30 to $0.40 a month (S3, ECR and DynamoDB are not free in this account). Budget
  `tao-pipeline-monthly-limit-v2` ($1) emails at 50% actual and 100% forecast to yzumbado@gmail.com. The single
  allowed Cost Anomaly monitor already existed, so CDK does not create one; its threshold was set to $1 with
  `scripts/tighten_anomaly_alerts.sh --apply` (done, outside CDK).
- 10 CloudWatch alarms (the free limit), all routed to SNS email: DLQ not empty (x2), conformance findings,
  market observer failing, subnets stale, schedules low, and an error alarm per Lambda for collector, processor,
  finalizer, discovery (error alarms fire at 1 error).
- June 2026 cost spike ($57) was CloudFront invalidations (37,445 paths) from the old per-subnet Finalizer runs,
  not Lambda. Now one `/*` invalidation per Finalizer run, 2 runs a day.

### Operational traps (found by reading the code, not yet fixed)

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
4. **`taoflow_health` is a stub.** The Processor calls `compute_taoflow_health([], [])`, so every subnet is
   HEALTHY and the `taoflow_status` on the site carries no information. The stake and emission histories
   it needs are stored in DynamoDB (`get_stake_history`, `store_daily_emission`) but not read here.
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
| 0 | **Finalizer crashes on scheduled runs since 2026-12-20 06:00 UTC** | OverflowError in the flow sigmoid. Fix is in the local working tree, not committed or deployed. See "Active incident" above. |
| 1 | **SN5 and SN123 stopped updating about 45 hours before 2026-12-18 16:30 UTC** | Cause unknown. Needs `AWS_PROFILE=tao bash scripts/aws_log_audit.sh` (existing `output/aws-log-audit.md` is from 2026-12-13). Leading hypothesis: repeated collector failures plus the 26 h cooldown (trap 6). Check their schedules (`tao-subnet-5`, `tao-subnet-123`) and `collection_attempt_at` cooldown. SN133 was at 29 h. |
| 2 | Flow signal measures alpha-stake compounding, not TAO flow | `Net TAO Flow` uses the sum of validators' alpha stake day over day, saturating sigmoid at 500. The chain's `SubnetEmaTaoFlow` is already collected (`raw/chain-data`, key `subnet_ema_tao_flow`) and should replace it. |
| 3 | Zero-incentive earners | SN44 has 13 neurons earning half its emission with incentive 0 and dividends 0 (SN51: 29, SN75: 74, SN107: 1). They are not counted as miners or validators. What they are is unexplained; probably also the "extra 7.3% emission" seen on SN44 on 2026-12-15. |
| 4 | Validation gate price tolerance (2%) ignores data age | Data can be a day old, prices move. Compare to the price at snapshot time or widen with age. `deploy.sh --skip-validation` is the workaround. |
| 5 | Researcher runs about 126 times a day against about 20 expected | Cost impact is negligible (about 59 GB-s a month); cause not understood. Cap is 200. |
| 6 | Market Observer history should be verified after the deploy | It had written no history in production because of the same scale_info bug. Check `HISTORY#` items and that `price_trend_7d` is non-zero. |
| 7 | Small SN136-type subnets show APR above 100% | SN136 net APR 150% with 90% root share on a tiny alpha stake. Correct per formula, but not investable at size. Consider a minimum validator-alpha-stake or liquidity filter in the staking rankings. |
| 8 | Housekeeping | 56 old ECR images; activate the `Project` cost allocation tag in Billing if tag-filtered budgets are wanted; `Stage 3 STRATEGIZE` not started. |

### Next actions for the next agent (in order)

0. **Deploy the Finalizer overflow fix.** Review the local diff, commit it, and deploy from the user's terminal.
   Verify the next scheduled run logs `status: success` and `/data/metadata.json` has a fresh `generated_at`.
   The actions below were written before the incident and should be re-checked against live state.
1. After **06:00 UTC 2026-12-19**: fetch `/data/rankings.json` and check every one of the 141 rows has
   `incentive_burn`, `alpha_apr_gross_percent`, `root_proportion`; `staking_rankings.json` is non-empty and
   has `gross_apr_percent`; SN9 is no longer first on a 49% APY; SN95 and other 100%-burn subnets have yield 0.
   Then run `python scripts/validate_all_metrics.py` (APY rows should pass, SN44 density should pass).
2. Ask the user to run `scripts/aws_log_audit.sh` and diagnose SN5 and SN123 (defect 1).
3. Decide with the user: Finalizer cap 2 to 3 (trap 1), `taoflow_health` real inputs (trap 4), 7-day emission
   averaging (trap 3), `SubnetEmaTaoFlow` for the flow signal (defect 2).
4. Recalibrate `scripts/strategy.py` and the Strategizer to the corrected APR scale, then Stage 3.

## What the numbers mean (metric semantics, as deployed)

Each is a pure function in `lambda/src/processor/metrics.py` (docstrings carry the formula, status and validation).
The generated reference is `kb/metrics-reference.md` (`python scripts/generate_metrics_reference.py`).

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
- **Incentive burn** (`compute_incentive_burn`, rankings field `incentive_burn`): the incentive held by the neuron
  whose hotkey equals `SubnetOwnerHotkey`. The chain burns it. Taostats calls it "Incentive Burn" (SN1 52%, SN95 100%).
  That neuron is excluded from miners (`real_miners`) for yield, reward model and density.
- **Net TAO yield** (`compute_roi_estimates`): average daily alpha of EARNING miners (incentive > 0, dividends == 0,
  emission > 0, burn neuron excluded) x alpha price. On winner-take-all subnets the average overstates what a new
  miner earns; read it with `reward_model` and `earning_miners_count`.
- **Competitive density**: earning miners (same set as yield) divided by max UIDs.
- **Attractiveness score**: risk-adjusted yield. Multiplied by `1 - max(self_mining_risk, incentive_burn)`.
- **Reward model**: classified from earning miners only (1 or 2 earners is WINNER_TAKES_ALL, none is UNKNOWN).
- **Net flow EMA**: see defect 2. **Taoflow health**: see trap 4.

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
- `SubnetOwnerHotkey` is a plain SS58 string; its metagraph neuron carries the burned incentive. On SN44 that neuron
  has incentive 1.0 and emission 0.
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
   misses the real mechanism. The chain-level signal is the owner-hotkey neuron's incentive (burn).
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
pytest tests/ -q                      # 363 tests locally
pytest tests/unit/test_golden_chain.py -v   # the arbiter for the math
python scripts/validate_chain_assumptions.py
python scripts/validate_all_metrics.py
```

Deploy flow and troubleshooting: `kb/runbook-validation-deploy.md` and `OPERATIONS.md`.
