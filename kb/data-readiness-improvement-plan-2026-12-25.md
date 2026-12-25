# Data Foundation v1: improvement plan (2026-12-25)

**Current readiness: 2.0 / 5.** This plan moves the foundation to at least 4.0 / 5 on
coverage, cadence, storage, agent consumption and trust before any Stage 3 strategy work.
The evidence is in the four audits from 2026-12-24:
`output/data-readiness-coverage-2026-12-24.md`, `output/data-readiness-storage-2026-12-24.md`,
`output/data-readiness-agent-consumption-2026-12-24.md`, `output/data-readiness-trust-2026-12-24.md`.

## Definition of done

Data Foundation v1 is complete when a new agent can open one manifest and one field dictionary and
answer a subnet question without reading source code, and can tell whether each number is current, valid
and safe to use.

- Every scoring-critical field has a definition, unit, source, formula, missing-value rule and validation status.
- Every ranking row has source block, processed time, data age, snapshot id and quality flags.
- Stale, missing and unvalidated data are never presented as normal values.
- A snapshot is immutable and versioned. A date can be replayed and compared exactly.
- A 30-day time series is available through a stable JSON endpoint.
- At least 95% of high-value fields have an independent live check; no non-default-weight APR is ranked until realized.
- Production uses the same code the tests prove, and the full suite is deterministic.
- Cadence is tiered by decision value and stays inside the Lambda 400,000 GB-s/month ceiling and $1 budget.

## Baseline scorecard

| Dimension | Now | Target | Delta to close |
|---|---:|---:|---|
| Data coverage | 2.2 | 4.0 | Realized payouts, mechanisms, delegation, per-validator economics, events |
| Cadence | 1.5 | 4.0 | Tiered cadence, freshness SLA, real retry, less redundant Finalizer work |
| Storage/schema | 2.0 | 4.0 | Immutable snapshot ids, manifest, queryable history, schema enforcement |
| Agent consumption | 1.8 | 4.0 | Manifest, data dictionary, JSON Schema, envelope, examples, time series |
| Trust | 2.0 | 4.0 | Field-level validation coverage, same-block checks, no stale/unvalidated ranking |
| Cost discipline | 4.0 | Keep 4.0 | No new service; tiered polling; existing caps and CDK ceiling |

## Workstreams in execution order

### W0. Ship and freeze the current verified state (P0, do first)

1. Run the R2.7 timing gate for SN62 and one normal subnet: a real Collector invocation with CloudWatch
   Duration and MaxMemory, under the unchanged 30 s / 1024 MB. If it fails, ship protocol_snapshot only.
2. Produce the before/after ranking diff for the deliberate MinerBurned Incentive Burn change and get
   product sign-off. Do not mix this decision with other scoring changes.
3. After approval: commit, push, deploy. Regenerate the protocol snapshot with MinerBurned and rerun
   `validate_taostats.py` and `validate_chain_assumptions.py` against that snapshot.
4. Fix the pre-existing seed-dependent Hypothesis flake in `test_slippage.py` so the suite is
   deterministically green. Pin the test seed if needed, not the whole suite.
5. Remove stale claims from README, handoff, inventory and product roadmap. Do not call Stage 1 complete
   until Data Foundation v1 passes.

**Exit gate:** production matches the 759-test tree; fresh snapshot has MinerBurned; no unlabelled old
incentive_burn values remain; validation records exist with block and timestamp.

### W1. Canonical data contract for agents (P0, after W0 or in parallel)

Build the small public contract that all later dataset changes must satisfy.

- `/data/manifest.json`: dataset list, current version, snapshot id, generated_at, count, hashes, schema
  links, validation status. `llms.txt` is generated from this manifest, not hand-written.
- `/data/data_dictionary.json`: one entry per JSON path: type, unit, source, formula, status, caveats,
  missing semantics, and an example. Include aliases and deprecated fields.
- Versioned envelope for rankings: `schema_version`, `dataset_version`, `snapshot_id`, `generated_at`,
  `counts`, `rows`. Keep the old path as a compatibility view during migration.
- Per-row fields: `source_block`, `processed_at`, `age_hours`, `is_stale`, `data_status`
  (`complete | partial | missing | unvalidated`), `quality_flags`.
- JSON Schema files and contract tests. Every consumer surface uses the same schema. Reuse or replace
  the stale Pydantic models; do not leave two definitions.
- Add an agent test: a fresh reader must answer four tasks using only manifest, dictionary and endpoints:
  find a subnet for a miner constraint; explain a field and its formula; get a 30-day series;
  check a number against chain/Taostats.
- Add `/data/timeseries/{netuid}.json` for at least 30 days, with provenance and missing markers.
- Define units once: suffix percent fields consistently as `_percent` (0-100), fractions as `_fraction`,
  RAO fields as `_rao`, TAO as `_tao`. Replace 9999.0 and zero-filled missing values with null plus a
  reason code. Keep old fields as aliases through a declared deprecation window.

**Exit gate:** an agent task works without reading repo source; JSON Schemas pass all rows; dictionary
covers every field; a stale or unvalidated row cannot masquerade as complete.

### W2. Immutable snapshot storage and queryable history (P1)

- Introduce a daily `snapshot_id` (date + block + content hash) and an immutable snapshot prefix.
  Keep `latest` as a pointer only. Never overwrite a snapshot on a retry.
- Stop writing `derived/rankings/{date}.json` twice a day to the same key. Store the two runs distinctly.
- Make the snapshot manifest a completeness declaration: expected subnets, received subnets, missing
  subnets with reasons, source block range, code version and SHA-256 of the contents.
- Shrink `RANKING|LATEST`: remove the giant per-row protocol blobs from the single DynamoDB item.
  Use a small per-subnet latest table or point to immutable S3 files. The current realistic item is
  about 369 KB with hotkeys before new fields; soft guard 368,640 B, hard limit 409,600 B.
- Add a daily wide Parquet table for derived metrics and a partitioned per-subnet protocol table.
  Use local DuckDB for analysis; do not add Athena or another billed service.
- Archive rather than delete before lifecycle expiry. Move from JSON snapshots to an immutable
  365-day daily read model for derived metrics; keep raw per-UID history at the current 90-day window.
- Backfill what exists in S3; mark earlier gaps as missing rather than inventing history.
- Fix the data-loss defects: per-hotkey positions should not keep only the last subnet, and winner
  hotkeys should not be truncated to 12 characters. Remove or implement orphan readers/writers.
- Add snapshot-level tests: time travel, checksum, no overwrite, completeness and retention.

**Exit gate:** a report can be regenerated from a snapshot id; two runs for one date are not lost; a
single query returns a 30-day time series; storage no longer depends on a 361-390 KB single item.

### W3. Field-level trust and validation (P1, start during W2)

- Build a validation ledger: for each data family/field, record evidence source, block/time, sample size,
  tolerance, status (validated / partial / unvalidated), last check and report path.
- Expand `validate_all_metrics.py` from 5 subnets x 4 metrics to the entire high-value field set. Start with
  all 60 non-default subnets plus a random control set, then raise to at least 95% of high-value fields.
- Run the full R1 realized-emission study now that the archive sampler exists: 60 non-default subnets,
  3 distinct epochs on at least 2 UTC dates. Do not use `sum(E|D>0)/E` as realized share.
- Only after R1 is conclusive, continue R3: pass the measured validator-alpha share and effective take
  into APR. Keep legacy fallback explicitly labelled. Never pass the weight-only ratio as realized.
- Calibrate tolerances from >=3 timestamps on >=2 dates. Until then, numeric drift stays WARN.
- Publish validation reports at stable paths with generated_at and block. A failed validation must block
  the affected field from a 'validated' label; add a separate `validation_coverage` field to the manifest.
- Add a daily validation job that uses the published snapshot, not live moving state. Compare same-block.
- Rewrite validation claims in README and handoff to match actual coverage: no 'all data validated' until it is.

**Exit gate:** >=95% high-value fields have current independent checks; all 60 non-default subnets have a
measured realized result; no APR or score field is shown without a validation status.

### W4. Close the highest-value coverage gaps (P1/P2)

Do these in order, and only after W1 defines their units, provenance and validation:

1. **Realized validator payouts** (`AlphaDividendsPerSubnet`, `RootAlphaDividendsPerSubnet`, Delegates,
   same-block metagraph) to complete the R1 study and eventually R3. Highest value, medium/high effort.
2. **Per-mechanism emission and weights** (mechanism count, per-mechanism emission/weight/payout).
3. **Delegation and root-claim state** (child/parent links, take, root claim state).
4. **Per-validator economics and activity** (take, realized dividends, churn, LastUpdate, validator permit).
5. **Event history** (registrations, weight commits, ownership changes, emission-gate changes, swaps).
6. **Decode and use existing raw fields**: SubnetMovingPrice, volume/swap activity, identity, leases.
7. **Per-UID derived time series** and mechanism-level history.
8. **Lower priority**: identities, governance, leasing details.

For each dataset add a pre-registered definition and a validation method before collection begins.
Cap total added Collector time; do not add sequential query lists to the 30 s path.

**Exit gate:** the top five gains have a documented definition, live capture and a validation sample;
'valuable data' is rated against the coverage model, not ad hoc field hunting.

### W5. Cadence and freshness by data class (P1)

| Data class | Target cadence | Reason |
|---|---|---|
| Block/runtime/gate flags and parameters | Hourly light state read | Cheap to check; gate can change without notice |
| Full per-subnet core snapshot | Daily, current | Screening-grade; median tempo is 72 min, so 1/day is 1 per ~20 epochs |
| Top watchlist per-UID / emission gate | Per epoch or every few hours for <=20 subnets | Follow emission contests without a 6.5x full-network cost |
| Market price / pool | Hourly, current | Already exists; keep |
| Finalizer | After a new snapshot arrives, max 2/day | Avoid two renders of identical data |

- Add a lightweight protocol watcher: spec version, gate flags, weights, active-subnet count, block emission.
  Reuse the existing hourly Discovery or an existing invocation slot before adding any new Lambda.
- Add a tiered watchlist for subnets with large emission weight or fast change. Full per-epoch all-subnet
  scanning costs about 2.59M GB-s/month, over the 400k ceiling, so never do that.
- Fix retry: a failed collection currently sets a 26-hour cooldown, making a transient failure about 50 hours
  before the next success. Retry sooner within the same day while respecting the daily cap.
- Remove the silent seven-day fallback in the Finalizer. Return explicit stale/missing status and exclude
  or flag stale rows. An alarm that needs 10 stale subnets cannot catch SN62 alone.
- Finalizer should be driven by a data version, not only by the clock; record which snapshot it rendered.

**Exit gate:** p95 data age at ranking <=26 h, no stale row shown as fresh, gate changes observed within
1 h, retry expected within hours not 50 h, cost still under 400k GB-s and $1.

### W6. Housekeeping and documentation integrity (P1, continuous)

- Regenerate the data inventory from the code/schema. The current 'should collect' list marks fields
  already read by the collector as missing.
- Replace long narrative handoff reads with a short status page and generated dataset definitions.
- Fix doc contradictions: retry count, alarm thresholds, 'Stage 1 complete', Market Observer usage,
  TTLs, counts and units.
- Add docs tests that fail when a schema field is undocumented or a doc claim is stale.
- Remove or wire orphan readers/writers (CACHE|TAO_PRICE, CONFIG|USER_PROFILE, CONFIG|ACTIVE_POSITIONS,
  derived/rankings/latest.json, raw/tao-price).
- Maintain a simple data status dashboard: freshness, missing, validation coverage, last successful run.

## Execution schedule

| Sprint | Contents | Exit gate |
|---|---|---|
| Sprint 0 (now) | W0 | safe deploy of current verified state, R2.7 gate and sign-off |
| Sprint 1 | W1 + W3 R1 study | contract available; realized-emission study complete |
| Sprint 2 | W2 + W3 validation expansion | immutable snapshot id, time series, validation ledger |
| Sprint 3 | W4 first five coverage items + W5 | tiered cadence and highest-value fields live |
| Sprint 4 | W6 + full trust/scorecard review | Data Foundation v1 definition of done |

Estimated effort: about six to ten focused working sessions. Most work is code and local/public
read-only validation. No new AWS service is needed. The existing cost guardrails stay unchanged.

## What NOT to do yet

- Do not start Stage 3 strategy, allocation or miner deployment work.
- Do not add more fields to the 361+ KB `RANKING|LATEST` DynamoDB item before W2 splits it.
- Do not run a full per-epoch scan of all subnets: it is about 6.5x the Lambda free-tier ceiling.
- Do not call any value 'validated' without a stored same-block check and date.
- Do not use weight-derived shares as realized payout or rewire APR before R1 is conclusive.
- Do not add Athena, a new warehouse or paid services; S3 Parquet + DuckDB + existing Lambda is enough.
- Do not add a field without a definition, unit, source, missing rule, validation method and owner.

## Success measures for Data Foundation v1

- Each of the five readiness dimensions is at least 4.0 / 5 in a fresh independent audit.
- High-value field validation coverage >=95%; every published score field has a status.
- 100% of ranking rows carry snapshot_id, source_block, processed_at, data age and quality flags.
- One stable manifest and data dictionary; the four agent task walks succeed without reading code.
- A 30-day time series is queryable from a public, versioned endpoint.
- At least 60 of 60 non-default subnets have a conclusive realized-emission verdict before any
  non-default APR is shown.
- No silent missing/stale values; no test flake; production equals the locally tested tree.
