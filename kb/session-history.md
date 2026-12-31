# Session History (archived from handoff.md)

Newest first. The current state of the project is in `.kiro/steering/handoff.md`.

### Session 2026-12-31 (later): alarm coverage adjustment deployed

- User approved replacing the two per-DLQ alarms with one `tao-dlq-not-empty` CloudWatch metric-math alarm
  (MAX([FILL(m_collection, 0), FILL(m_process, 0)]) over tao-collection-dlq and tao-process-subnet-dlq,
  period 300 s, threshold 1, TreatMissingData notBreaching) and adding `tao-snapshot-controller-errors`
  (AWS/Lambda Errors Sum, 15-minute period, threshold 1, TreatMissingData notBreaching), keeping the alarm set
  at 10 with existing thresholds and SNS actions unchanged.
- The first alarm deploy attempt from commit `ed0bdb2` was rejected by CloudWatch because positional
  `MAX(...)` is invalid, and the stack rolled back. The expression was changed to the array form and the lead
  validated `MAX([FILL(m_collection, 0), FILL(m_process, 0)])` read-only with CloudWatch GetMetricData against
  the real SQS metrics (12 datapoints). The array-form fix was deployed in commit `198330f` at 2026-12-31
  20:25 UTC; the stack is UPDATE_COMPLETE and all 10 alarms are OK after their first evaluation.
- Updated spec REQUIREMENTS R11.3 and DESIGN 8.3/12, plus AGENTS.md, README.md, OPERATIONS.md, the handoff,
  kb/snapshot-spine.md and kb/protocol-snapshot.md. Added tests/cdk/test_alarm_coverage.py (4); full suite is
  1147 passed. Production runs the alarm coverage from `198330f` with the application image from `c9ee123` in
  shadow mode.

### Session 2026-12-31 (later): cost cleanup and post-fix Finalizer verification

- The 18:00 UTC legacy Finalizer with the fixed `c9ee123` image succeeded: 147 rankings, all_passed, 69.7 s /
  150 MB. `scripts/validate_all_metrics.py` passed after it. The 06:00 UTC run also succeeded (pre-fix image).
- Budget audit 2026-12-31 16:37 UTC: actual $0.538, forecast $0.555 of the $1 monthly limit. Cost: S3 $0.2147,
  DynamoDB $0.1228, ECR $0.1088 before cleanup, Cost Explorer $0.0900, Payment Cryptography $0.0016.
- Free tier: Lambda 78,615.59/400,000 GB-s (19.65%), Lambda requests 10,514/1,000,000, SQS 307,950/1,000,000
  (30.80%), CloudWatch alarms 9.73 average with 10 current (limit 10), custom metrics 4.88 average with 7
  current (limit 10), logs 0.01/5 GB.
- ECR cleanup: the repo had 64 tagged images; deleted 61 old ones (no failures) and kept the current image
  `f49d8586...` plus `a892db...` and `fa855c8c...` for rollback. Set the ECR lifecycle policy to keep the newest
  3 tagged images and expire untagged images after 7 days. The previous policy only expired untagged images after
  365 days, so the old tagged images accumulated. ECR savings will show in future bills, not December.
- S3: data bucket 2.03 GB / 65,617 objects already has 90/180-day lifecycles; CDK asset bucket 3.7 MB already
  expires noncurrent versions after 30 days. Added a site-bucket lifecycle expiring noncurrent versions after
  30 days and aborting incomplete multipart uploads after 7 days. No business data was deleted.

### Session 2026-12-31: Post-shadow ROI/status/pagination fixes deployed

- The first daily shadow attach at 00:05 UTC on 2026-12-31 produced `snap-20261231T00Z-b9838122` as INVALID with
  3 findings at `roi_estimate.days_to_recoup` for netuids 44/62/109; all 7 workers succeeded.
- Root cause: `MetricsEngine.compute_roi_estimates` returned non-finite `float("inf")` for no earning miners,
  non-positive alpha price, or overflowing division. A read-only full scan of all 146 derived docs for
  2026-12-30 found the same path non-finite on 44 netuids and no other non-finite field.
- Local production fixes: named `DAYS_TO_RECOUP_UNAVAILABLE = 9999.0` sentinel for non-recoverable/non-finite
  ROI results (finite values unchanged; matches the legacy Finalizer's existing 9999.0 ranking value), Discovery
  `refresh_snapshot_status` updates the same snapshot's latest_attempt when its ledger state advances (without
  regressing PUBLISHED to PUBLISHING or replacing a newer site attempt), and Discovery ActiveSchedules
  paginates all `list_schedules(NamePrefix="tao-subnet-")` pages (144, not first 100).
- Deployed the fixes in commit `c9ee123` at 2026-12-31 15:53-15:55 UTC; stack UPDATE_COMPLETE, config
  remains shadow, 10 alarms OK. The failed 2026-12-31 shadow slot is not reusable.
- Discovery at 16:24 UTC verified the fixes in production: site latest_attempt is INVALID (sealed 01:05 UTC,
  3 findings), ActiveSchedules 146 matching the actual 146 schedules, PipelineLivenessFindings 0, all 10
  alarms OK. The latest_attempt carries ledger PK/SK extra attributes (cleanup candidate).
- Full suite: 1147 passed including tests/unit/test_snapshot_post_shadow_fixes.py (13) and
  tests/cdk/test_alarm_coverage.py (4). The next required shadow
  cycles are 1 Jan and 2 Jan 2027 00:05 UTC, so earliest cutover is 2027-01-03 00:05 UTC if the fixes are
  deployed before the 1 Jan tick, both cycles reach SHADOW_COMPLETE with ready comparison/dry run, and the
  remaining full-pass, seal-tick and full-publication gates pass. Committed and pushed c9ee123 and deployed
  to TaoPipeline; no cutover or pointer movement.

### Session 2026-12-30: Snapshot Spine v1 Gate 4 deployment (mode=shadow)

- Wrote `CONFIG|SNAPSHOT_SPINE` mode=off with the DESIGN 2.7 defaults using a conditional PutItem, verified the
  read-back through the production loader, and confirmed the deployed controller returned disabled.
- Deployed commit `d94afed` with CDK. Stack TaoPipeline reached `UPDATE_COMPLETE` at 2026-12-30T13:56:31Z.
  New controller/rule/ESM/IAM/alarm/lifecycle/budget are live; 10 alarms, 8 EventInvokeConfigs and 144 legacy
  subnet schedules remain. Config was set atomically to shadow at about 13:59 UTC.
- First controller tick at 14:05 UTC: 6.963 s, 101 MB, protocol snapshot `snap-20261230T14Z-b9833941` OBSERVED
  (expected 0, 146 observed, protocol SHA verified), heartbeat complete.
- Discovery at 14:24:24 UTC: 23.465 s, 213 MB, PipelineLivenessFindings 0, `tao-pipeline-liveness` alarm OK.
- Deployed image bittensor 10.3.2 smoke: SN24 9.25 s, SN1 9.04 s, 196 MB; archive network metagraph read at
  block 9,832,441 succeeded.
- The 12:00 UTC catch-up cutoff had passed, so no shadow attach opened on 2026-12-30. The first daily shadow
  attach at 00:05 UTC on 2026-12-31 became INVALID (see the 2026-12-31 session entry); the next required
  cycles are 1 Jan and 2 Jan 2027, making earliest cutover 2027-01-03 00:05 UTC if the post-shadow fixes are
  deployed before 1 Jan and all remaining full-pass, seal-tick and full-publication gates pass.

### Session 2026-12-30: Snapshot Spine v1 Gate 3 implementation and review remediation (local only)

- Implemented the approved Revision 3 design behind CONFIG|SNAPSHOT_SPINE without production edits to tests/spec.
- New package lambda/src/snapshot/ (ids, config, pin, protocol, ledger, validation, publication, controller,
  worker, shadow, liveness) and lambda/src/snapshot_controller/handler.py; collector/processor/finalizer/
  discovery branches; CDK controller Lambda/rule/ESM/IAM/alarm swap/lifecycle/budget cap 26.
- Independent review rejected the first pass with live-path blockers. Remediation fixed: real bittensor 10.5.0
  worker calls (AsyncSubtensor(), metagraph(netuid, block), substrate.query(block_hash=...), v2 via
  substrate.runtime_call), Timestamp.Now block pin, NetworksAdded active-set read via state_getKeysPaged,
  shadow comparison/dry-run wiring through controller, HTML + full llms + CloudFront invalidation in publication,
  controller cloudwatch:PutMetricData, S12 pointer ConditionCheck guard, on-mode daily stake/emission history,
  snapshot_status at sealing and Discovery latest_attempt rebuild, strict fail-closed config, pin/read failure
  handling (BLOCK_PIN_VIOLATION, retries), deterministic snapshot market window, restored briefing alerts,
  scoped site-bucket IAM, consistent ledger reads, stronger validation/manifest coverage, protocol root/observed
  presence rules, inputs rebuild on missing object, standard DLQ repair body, and Discovery config-before-budget.
  The temporary processor/metrics.py formula change was reverted; the future registration filter is scoped to
  processor inputs only.
- Live read-only RPC check at finalized head 9,833,941: Timestamp.Now returned 1,798,611,744,000 ms and
  NetworksAdded returned 147 active netuids including 0.
- Full suite after remediation, revision-2 changes, Gate 4 R4.9 archive fallback hardening, post-shadow fixes
  and the 2026-12-31 alarm coverage adjustment: 1147 passed, 2 warnings. New test files:
  tests/unit/test_snapshot_remediation_contract.py (50), tests/cdk/test_snapshot_remediation_stack.py (3),
  tests/unit/test_snapshot_review_r2_contract.py (5), tests/unit/test_snapshot_archive_fallback.py (12),
  tests/unit/test_snapshot_post_shadow_fixes.py (13), tests/cdk/test_alarm_coverage.py (4).
  Six existing test files carry test-author
  contract fixes; spec updated for the 2026-12-31 alarm coverage adjustment. Gate 3 was committed and pushed as `5e16728`. Revision-2 production changes cover latest_attempt PUBLISHED after
  publication, complete stable-view heal after S12 race, <=12 light pin+build RPC calls via shared pin
  metadata, null pin timestamp rejection and fail-closed publication config helpers. No deploy or AWS write
  during Gate 3; deployment followed in the Gate 4 entry above.
- Gate 4 remains: bootstrap CONFIG|SNAPSHOT_SPINE mode=off read-back, R10.6 live measurement gate, real-SDK worker
  smoke and live-RPC smoke, two shadow cycles with automatic comparison/dry-run evidence, operator approval and
  CDK deploy. See kb/snapshot-spine.md.
- Gate 4 local measurements (read-only public Finney, block 9,833,941): light pin+build 10 RPC calls / 6.88 s /
  56.8 MB, required presence passed for 147 netuids with only root 0 sparse; real bittensor 10.5.0 worker SN24
  9.68 s and SN1 9.33 s at 195.5 MB; primary state already discarded at the 1,500-block-old block 9,832,441,
  archive served Timestamp.Now and ten concurrent v2 calls with no 429. R4.9 archive fallback was then
  implemented as Gate 4 hardening: primary AsyncSubtensor() first, retryable primary read failure retries the
  same pinned block/hash through explicit AsyncSubtensor(network="archive"); terminal protocol errors and
  BLOCK_PIN_VIOLATION do not fall back or re-pin; both failing remains retryable/DLQ BLOCK_UNAVAILABLE.
  Harness: scripts/snapshot_gate4_measure.py; evidence under output/.

### Session 2026-12-24 (later): Phase 2 - realized-emission study, MinerBurned, ranking size guard

- Approved spec `.kiro/specs/realized-emission-2026-12/` (revision 3, R1/R2/R4/R5/R6; R3 deferred).
- R1: `lambda/src/processor/realized_emission.py` pure helper + `scripts/realized_emission_study.py`
  offline replay; golden fixture `tests/fixtures/realized_emission_golden.json`. Local only; no
  production wiring, no Collector payout-map read.
- R2: Incentive Burn = `MinerBurned[netuid].bits / 2**32` in snapshot, derived and ranking;
  `owner_incentive_diagnostic` separate; weight burn slot distinct; the old owner-I formula is gone.
  The score/order change is deliberate (product sign-off pending). R2.7 real Collector timing gate
  (SN62 + one normal subnet under 30 s / 1024 MB) is still pending before deploy.
- R4: `lambda/src/state/item_size.py` AWS-accurate estimator and trim ladder; `store_ranking`
  deep-copies and refuses over the 368,640 B soft limit (hard 409,600). The pre-R2 330,902 B
  fixture is kept as legacy; the current-schema fixture is 361,574 B (346,238 B without owner
  diagnostic).
- R5: `scripts/validate_taostats.py` offline fixture plus live mode; block-delta-0-only FAIL,
  provisional tolerances WARN, gate change ABORT.
- 760 tests pass (159 property, 565 unit, 6 integration, 29 CDK) after the Phase 2 fixture and live-path test follow-up. Docs updated and metrics reference
  regenerated. No commit, push, deploy or AWS write.
- Independent code review REJECTED the first draft; a remediation pass fixed the live R1 path
  (runtime-info API, archive sampling across dates/epochs, measured epoch spacing), the R5 live
  alignment/state re-read and severity rules, the 60-subnet per-subnet verdict, Collector
  owner_incentive_diagnostic, the missing-MinerBurned exclusion policy, and removed the
  cross-block burn comparison. The test author then regenerated the fixtures (real SN51 golden, current-schema size fixture, Taostats real burn + SN120) and added the live-path regressions.

### Session 2026-12-26: Post-deploy Finalizer permission failure and recovery

- The 18:00 UTC 2026-12-25 Finalizer failed with PermissionError on `/var/task/src/state/item_size.py`; the file was 600 in the deploy context though git records 100644. Site stayed at 06:00 output until fixed.
- Hotfix `a54a682`: chmod 644 the new modules and Dockerfile `RUN chmod -R a+rX ...`; redeployed 03:28 UTC.
- Manual Finalizer 03:29 UTC succeeded: 145 rankings, all_passed, 64.45 s. 135/145 rows carry new protocol fields; 10 old payloads remain. SN24 timed out at 19:50 UTC (30 s, 1022 MB) and is one.
- validate_all_metrics 5/5, validate_chain_assumptions 15/15 after recovery; Finalizer budget Dec26 1/2.

### Session 2026-12-25: W0 shipped, R2.7 timing gate passed

- Fixed the pre-existing slippage Hypothesis flake by respecting the documented 1e-7 noise floor; 760 tests pass.
- The archive fallback fixes pre-deploy `validate_all_metrics.py` when a lite node has pruned a snapshot source block.
- Commit `af6b7d3` deployed 2026-12-25 14:19 UTC: 760-test tree, MinerBurned Incentive Burn, protocol collection, ranking guard and validation fallback. User approved the score change.
- R2.7 gate passed: SN62 14,636.84 ms / 229 MB, SN1 10,915.25 ms / 266 MB, both StatusCode 200 with no FunctionError (limits 30 s / 1024 MB). Fresh 2026-12-25 derived metrics for both include the new fields. Evidence: `output/r2.7-timing-gate-2026-12-25.json`.
- Operator environment: use exported STS credentials for CDK (login_session provider needs botocore[crt]); set CDK_HOME to a writable dir and CDK_DEFAULT_ACCOUNT; CDK CLI >= 2.1149 needed for aws-cdk-lib 2.279.0 (used temp 2.1152). Unset AWS_PROFILE for pytest because valid login creds break four tests via MissingDependencyException without botocore[crt].
- Open: Taostats live check at block 9,798,252 has 2 tolerance failures (one subnet's derived validator root/alpha shares off ~1.46e-6 vs 1e-6); 60 non-default APR unvalidated; R3 deferred. Next is W1 data contract.

### Session 2026-12-24: Data-quality cleanup and Bittensor protocol review

- `validate_all_metrics.py` now passes all 5 reference subnets. SN1's yield error came from counting the owner burn
  neuron as a miner; SN11 and SN64 were compared against fresh prices instead of their snapshot-block price.
- Net TAO flow now comes from daily differences of the live cumulative `SubnetTaoFlow` counter (RAO to TAO)
  over up to 30 raw snapshots. The ranking exposes `net_tao_flow_ema`. `SubnetEmaTaoFlow` is frozen at block
  8,466,530; its decoded value and last-update block are kept only as historical raw data.
- `taoflow_health` reads real 8-day stake and emission histories (new `StateManager.get_emission_history`).
- SN62: the 12-23 19:47 UTC collector attempt timed out at 30 s with 1022/1024 MB used. `collection_attempt_at`
  puts it in the 26 h Discovery cooldown; retry eligible about 21:47 UTC on 12-24.
- Protocol research: 53 runtime releases from v440 to the live specVersion 602. Material changes include the
  v440 price gate, v481 per-subnet emission weights (60/143 non-default), v495/v499 multi-mechanism, and the
  v509/v600 credited-flow gate (live FlowGateEnabled=false, PriceGateEnabled=true, maturity lambda 1.0).
  See `kb/bittensor-protocol-changes-2026-12-24.md`.
- Delegated the implementation and validation: an independent builder added `scripts/protocol_snapshot.py`,
  emission-weight/credited-flow/gate-info decoders, Collector wiring and optional Processor/Finalizer fields;
  an independent reviewer wrote 100 new tests; an independent analyst checked 9 subnets against Taostats.
  Snapshot: block 9,793,581, spec 602, 143 subnets, 60 non-default weights, 139 gate rows, block emission
  0.5 TAO. Taostats matched weight shares and final_weight x 3600 scaling. Screening memo:
  `output/protocol-decision-2026-12-24.md`. 60 non-default weights still need realized-split APR validation.
- 478 tests pass. This combined batch is local only: not committed or deployed.

### Session 2026-12-23: Finalizer overflow diagnosed and fixed locally

- Scheduled Finalizer runs began failing at 06:00 UTC on 2026-12-20. The `tao-finalizer-errors` alarm entered
  ALARM at 06:01 and 18:01 UTC; it returned to OK 45 minutes later because missing data is treated as
  notBreaching. Site data stayed frozen at the 2026-12-19 18:00 UTC output.
- CloudWatch Logs showed `OverflowError: math range error` in `compute_attractiveness_score`. The deployed
  2026-12-18 code reads the latest 8 days of stake history; `compute_net_tao_flow` seeds its 30-day EMA at
  full weight from the first daily difference. As the window slid, SN11 (through 12-19, EMA -1,530,960.13),
  SN117 (through 12-20, -772,067.00) and SN43 (through 12-21, -862,291.31) produced exponents above the
  math.exp limit of about 709.78.
- Local fix: evaluate the sigmoid in two sign branches so the exp argument is non-positive. Added seven
  regression tests, including a call to the real `_generate_rankings` with SN43's flow input. Suite: 363 passed.
  Committed as `99ab7fd` and deployed 2026-12-24 05:43 UTC. The 06:00 UTC Finalizer run succeeded: 143
  rankings, conformance all_passed, site generated 06:00:52 UTC, alarm OK, zero Lambda Errors.
  `validate_chain_assumptions.py` gave 14/15; SN3 failed an unrelated data-quality assumption (0.37 emission
  ratio, 0.60 validator share, 23 zero-incentive earners). Post-deploy `validate_all_metrics.py` reported 3
  deviations: SN1 net_tao_yield 40.6%, SN11 alpha_price 9.1%, SN64 alpha_price 2.2%.

### Session 2026-12-12 to 2026-12-18 (remediation, review, deploy)

Full account in `.kiro/steering/handoff.md` (section "What happened, in order") and
`status-2026-12-18.html`. Summary: found production economic data at zero (scale_info
wrapper TypeError), added hard daily invocation caps, tore down AiDevDayStack, redeployed twice,
reviewed the math against Taostats and the chain, replaced the APY and owner signals, added golden
tests and two independent validation scripts, deployed on 2026-12-18 17:30 UTC.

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

**Previous pause context**: A 3-day invocation spike (June 18-21) caused by Discovery re-scheduling race condition pushed GB-seconds to 450K/400K (13% over free tier). Root cause fixed in commit `d023f63`. Pipeline paused June 28, re-enabled after July free tier reset. See `kb/runbook-pipeline-pause-resume.md` for full root cause analysis and pause/resume SOP.

### Session 2026-06-01 Findings (context for next agent):

#### Major Accomplishments:
- **APY formula completely rewritten** — was off by 25x for non-root subnets (units mismatch: TAO ÷ alpha). Now matches taostats within 0.1% (validated against 5 live subnets).
- **Formula validation gate created** — `scripts/validate_formulas.py` queries live chain, computes APY with taostats formula, asserts ours matches ±20%. Must pass before every deploy.
- **3 CRITICAL score bugs fixed** — pool_depth (fabricated proxy → real liquidity), emission_share (mixed alphas → TAO-normalized), APY (broken units → compound alpha yield)
- **3 HIGH metric bugs fixed** — competitive_density (mixed units → occupancy rate), churn cap removed, pool exclusion for missing data
- **14 new chain fields collected per subnet** (Tier 1: SubnetEmaTaoFlow, SubnetVolume, RegistrationsThisInterval, SubnetOwner, emissions, TotalStake, etc.)
- **Net flow EMA wired into attractiveness score** (stake history now 7 days, active)
- **CloudFront cache fix deployed** (30 min TTL + invalidation)
- **Dead code removed** — rental_profitability, entry_barrier, top_movers (123 lines + schemas + tests)
- **Daily emission collection started** — enables taoflow_health fix on 2026-06-08
- **Full chain data inventory** — 217 items catalogued (kb/chain-data-inventory.md)

#### Live Production State (post-deploy):
- 49-129 subnets (UTC day rollover, fills within hours)
- SN44: score 0.836, APY 35.8% (was 1.14% before fix)
- Score spread: 0.79 (was 0.33 — much better differentiation)
- All conformance checks passing
- CloudFront serving fresh data (no more 23h stale cache)

#### Pending Tasks (next session):

**Documentation (P1 — 1-2 hours):**
- [x] Rewrite `design.md` — DONE 2026-06-03 (2091 → 425 lines)
- [x] Rewrite `requirements.md` — DONE 2026-06-03 (43 → 19 requirements)
- [x] Full `handoff.md` refresh — DONE 2026-06-03
- [x] Regenerate `kb/metrics-reference.md` — DONE 2026-06-03 (13 → 17 metrics)

**Deferred Fixes (P2 — documented in kb/metrics-math-audit-2026-06-01.md):**
- [ ] Fix #4: Entry slippage direction — needs redesign. API price (0.044) ≠ pool spot price (0.024). Use pool_tao/pool_alpha as spot.
- [ ] Fix #6: taoflow_health always HEALTHY — wire after 2026-06-08 when emission history has 7 days.
- [ ] MEDIUM fixes: sigmoid scale tuning, hardcoded thresholds → DynamoDB, dead avg_validator_activity field.

**Backlog (P3 — next major feature):**
- [ ] DeepCollector Lambda (Tiers 2-4) — per-UID and per-hotkey chain data. Spec in `kb/backlog-deep-collector.md`. Builds historical dataset for pattern detection.
- [ ] Stage 2: RESEARCH — LLM-powered subnet researcher (GitHub scraping, code analysis, difficulty classification)

#### Key Patterns Discovered This Session:
1. **"Validate against an oracle FIRST"** — We built the APY formula, deployed it, and only compared to taostats 2 weeks later. The POC should have been step 1. Now we have `scripts/validate_formulas.py` as a permanent gate.
2. **"SN0 masked the bug"** — alpha_price=1.0 on root means any formula involving price multiplication "accidentally works" on SN0 but fails on all other subnets. Always test with subnets where alpha_price ≠ 1.0.
3. **"Units bugs survive all testing"** — 211 tests passed while APY was 25x wrong. Property tests (≥ 0, bounded, monotone) catch structural bugs but NOT value correctness. You need cross-provider validation.
4. **"POC before coding"** — The slippage fix (#4) would have been wrong if coded without the POC. The POC revealed a deeper issue (API price ≠ pool spot price) that changed the fix approach entirely.
5. **"Collect everything now, analyze later"** — Historical chain data can't be backfilled. Collecting Tier 1 (14 fields) and daily emission now builds the dataset for future pattern detection even before we have code to analyze it.
- SN104 investigation: self-mining subnet (1 miner, 1 validator, same coldkey, "for sale" description) — scored 0.613 mid-pack
- Const announced emission blocking for self-mining/abandoned/fraudulent subnets
- Ecosystem research: taostats, TAO Institute (SRI), Taoculator all use Net TAO Flow, real APY, VTrust, pool depth
- Our attractiveness score was effectively just net_tao_yield (recoup≈1.0, trend≈0.5 for all subnets)
- Redesigned to risk-adjusted formula with self-mining penalty — SN104 would now score near 0
- Test audit found 2 CRITICAL lies: alpha_price never reached processor (wrong S3 path), self_mining_risk never tested non-zero
- Daily stake accumulation started — Net TAO Flow will activate after 7 days of data (2026-06-01)
- 6 MEDIUM test lies remain (see backlog or ask for details)
- Deployed all changes to production at 22:24 UTC — new output expected within 1-2 hours of deploy
- Validator concentration: 47% of subnets have top1 > 50% — binary flag useless, replaced with tiered risk
- Emission trend is NOT broken: 127/129 subnets show 0% change because Bittensor emissions change slowly (30d EMA)
- Contract smoke test (Phase A) catches field renames/type changes between Processor→Finalizer

### Pending verification (next agent should check):
- [ ] New rankings output has fields: self_mining_risk, real_apy_percent, concentration_risk
- [ ] SN104 attractiveness_score is near 0 (self-mining penalty applied)
- [ ] Top subnet scores are ~0.5-0.6 (not 0.95 ceiling)
- [ ] Conformance post-condition logs appear in CloudWatch (search for "conformance")
- [ ] source_block_number is non-zero in metadata.json (was 0 before deploy)
- [ ] Staking APY for SN0 is ~9% (was 11%, reduced by take rate)

### Patterns discovered this session (propagate to future work):
1. **"Test the contract, not the unit"** — 206 unit tests passed while 2 CRITICAL contract bugs existed. The contract smoke test (run real Processor → feed to real Finalizer) catches what unit tests can't.
2. **"Research before building"** — 30 min of ecosystem research (taostats, TAO Institute, Taoculator) completely changed our scoring approach. Without it, we'd have built more of the same broken formula.
3. **"Live data validates hypotheses"** — SN104 investigation proved our score was broken. Validator concentration analysis proved the binary flag was useless. Emission trend analysis proved it wasn't a bug.
4. **"Multiplicative penalties > additive weights"** — The old score added factors (all near 1.0 = no differentiation). The new score multiplies penalties (risk=1.0 → score=0.0). Much more effective.
5. **"Deploy early, verify live"** — We deployed mid-session rather than batching. This lets us verify the new code works in production before the session ends.
6. **"Silent correctness bugs pass all tests"** — The emission_share bug (reading from wrong field, always returning 0) passed all 210 tests AND the contract smoke test. It didn't crash — it just made the score silently wrong. Contract tests catch structural breaks (missing fields, type errors) but NOT semantic bugs where a field exists but has the wrong value. Mitigation: add conformance checks that validate value ranges ("emission_share should be > 0 for at least some subnets").
7. **"Review before closing catches bugs"** — The emission_share bug was found during the session wrap-up review, not during development. Always do a critical review of your own work before declaring done.

### Pending conformance checks to add (Phase B or next session):
- [ ] emission_share > 0 for at least some subnets (catches the silent-zero bug pattern)
- [ ] self_mining_risk > 0 for at least 1 subnet (SN104 should always trigger)
- [ ] concentration_risk.tier != "healthy" for at least some subnets (47% should be non-healthy)
- [ ] real_apy_percent > 0 for subnets with active validators
- [ ] pool_tao_liquidity > 0 for subnets with alpha_price > 0
- [ ] attractiveness_score spread: max - min > 0.3 (if all scores cluster, formula is broken)

### Architecture state after this session:
- MetricsEngine: 17 algorithms (was 15), all pure functions, 607 duplicate lines removed
- StateManager: sole DynamoDB access layer (was fragmented across 3 handlers)
- Finalizer: conformance post-conditions run on every invocation (10 checks now)
- Pipeline: accumulating daily stake data (STAKE_HISTORY#{netuid}#{date})
- Contract test: Processor→Finalizer boundary validated with real data flow
- Attractiveness score: risk-adjusted (yield×0.30 + flow×0.25 + emission×0.25 + depth×0.20 × penalty)
- APY: uses pool_alpha denominator (validated against bittensor.ai within ±10%)
- Rankings output: now includes concentration_risk field

### Session 2026-06-03 Findings (context for next agent):

#### Major Accomplishments:
- **APY formula rewritten AGAIN** — was 10-16x too low (wrong denominator: mg.AS vs pool_alpha). POC against live chain confirmed pool_tao/alpha_price is the correct denominator. Now matches bittensor.ai per-staker simulation within ±10%.
- **APY overflow eliminated** — 21 subnets had APY >1000% (SN122 at 128 BILLION %). Root cause: near-zero stake + compound exponentiation. Fixed with stake guard (<100) and rate guard (>2.0).
- **Self-mining false positives fixed** — was 76/129 (59%) flagged. Root cause: Signal 1 fired on all WTA subnets (1 earning miner). Fixed: now requires validators ≤ 2 to fire.
- **607 lines of dead duplicate code removed** from metrics.py
- **design.md rewritten** — old 2091 lines (batch model) → 425 lines (actual AD18 architecture)
- **requirements.md rewritten** — old 43 requirements (600 lines, batch model) → 19 requirements (237 lines, actual system)
- **docs/architecture/ deleted** — was a stale duplicate of .kiro/specs/design.md
- **Permanent validation gate created** — `scripts/validate_all_metrics.py` queries live chain, compares 5 subnets, exits 1 on failure. MUST pass before every deploy.
- **Conformance checks 9-10 added** — APY overflow (>5000%) and APY floor (>20% for 30%+ subnets)
- **Metrics validation epic created** — `kb/epic-metrics-validation.md` (Phase 1-3 complete, Phase 4 backlog)

#### Cross-Validation Results (live chain, 5 subnets):
- alpha_price: ✅ <0.6% deviation
- net_tao_yield: ✅ <0.6% deviation
- real_apy_percent: ✅ within ±10% (new formula)
- competitive_density: ✅ correct formula
- self_mining_risk: ✅ true positives confirmed, false positive fixed

#### Key Patterns Discovered:
1. **"mg.AS ≠ pool alpha"** — mg.AS includes consensus-locked alpha beyond the staking pool. pool_tao/alpha_price is the correct denominator for per-staker yield.
2. **"Same name, different metric"** — bittensor.ai's "496% staker APY" includes price appreciation. Their per-staker simulation ("Stake 1000τ → 40.70α/day") gives 82% pure yield. Always compare against the SIMULATION, not the headline.
3. **"Property tests can't catch value bugs"** — 205 tests passed while APY was 10x wrong. Only cross-provider validation catches these.
4. **"59% false positive = broken heuristic"** — The self-mining signal was too aggressive for WTA subnets. Gate on validator count fixed it.
5. **"POC first, always"** — The live chain POC (5 min to write) immediately revealed the mg.AS issue that would have taken hours to figure out from code alone.

#### Pending Tasks (next session):

**Deployment (P0 — deploy code to Lambda):**
- [ ] Deploy current code to Lambda (APY fix, self-mining fix, concentration_risk in output)
- [ ] Run `scripts/validate_all_metrics.py` after pipeline refreshes — should show 0 failures
- [ ] Verify production APY: SN44 should be ~80-100%, not 36%

**Epic Phase 4 (P2 — findings from validation):**
- [ ] Fix briefing "new subnet" false alerts (129/129 show as new every run)
- [ ] Label slippage as "upper bound (constant-product model)"
- [ ] Monitor emission_trend for first real non-stable event

**Backlog (P3):**
- [ ] Phase 3 task 3.3: Update metrics-reference.md with "validated against" sources
- [ ] taoflow_health activation (needs 7+ days emission history — check after 2026-06-08)
- [ ] DeepCollector Lambda (per-UID chain data)
- [ ] Stage 2: RESEARCH (LLM-powered subnet researcher)

### Session 2026-05-19 Findings (context for next agent):
- Output contract bugs: tests used idealized mock data that didn't match production shapes
- Emission alert threshold was 10% but real emission changes are < 0.2% — lowered to 1%
- 4 orphaned features in code (rental_profitability, entry_barrier, seven_day_trend, top_movers) — defined but never called
- 2 dead code modules (orchestrator/, collector/) — never imported, still in container
- competitive_density metric is effectively dead weight — never differentiates subnets in production (max 0.074, formula mixes units)
- "feat without test" commit pattern predicted 2/3 of bugs found
