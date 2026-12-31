# Snapshot Spine v1: Requirements — Revision 3

**Date:** 2026-12-29 (UTC). **Status:** Gate 1 specification, for independent review. **Author:** snapshot-spec-author.
**Input:** `.kiro/specs/snapshot-spine-v1/BRIEF.md` (Gate 0), the 2026-12-26 handoff, the four
data-readiness audits, `kb/protocol-snapshot.md`, and the deployed (a54a682) Collector, Processor,
Finalizer, StateManager, StorageLayer and CDK code.

This directory is a specification only. It contains no production code and no tests. No deployment,
AWS write, code change, or change outside this directory is authorised or implied by this document.

Normative words: MUST, MUST NOT, SHOULD, MAY have their RFC 2119 meaning. A requirement ID is stable
and is referenced by DESIGN.md, STATE-MACHINE.md and TEST-CONTRACT.md.

---

## 0. Evidence baseline (what the design is built against)

These are the facts the Gate 0 brief and the handoff establish. Where a number can drift (for example
the live subnet count) the design pins the *rule*, not the number.

| Fact | Value used | Source |
|---|---:|---|
| Tests in the tree at a54a682 | 760 | BRIEF; handoff |
| Live ranking rows at the 03:29 UTC 2026-12-26 snapshot | 145 (netuid 0..144); 10 rows still old-schema | BRIEF; `output/status-check-2026-12-26.md` |
| Live active set at finalized block 9,826,934 (2026-12-29 reviewer read) | 146 (netuid 0..145); SubnetEmissionWeights and MinerBurned missing only for netuid 0; SubnetEmissionEnabled key missing only for 0 (default true). Archived 9,793,581 also has no weights/MinerBurned for 0 | review R2-B1; author probe 9,826,949 |
| Live site checked at 06:01 UTC 2026-12-26 | 145 rows, all 32 ranking keys | public `/data/metadata.json`, `/data/rankings.json` (read-only) |
| Protocol snapshot at block 9,793,581 (2026-12-24) | 143 subnets 1..143, spec 602, 60 non-default weights | `kb/protocol-snapshot.md` |
| Collector timeout / memory | 30 s / 1024 MB, reserved concurrency 10 | `cdk/stacks/pipeline_stack.py` |
| Processor / Finalizer | 15 s / 512 MB; 120 s / 512 MB; caps 400 and 2 per UTC day | `execution_budget.py`, CDK |
| Worst-case Lambda model (31-day month) | 363,630 GB-s now; CDK test asserts <= 380,000 and free tier is 400,000 | `tests/cdk/test_pipeline_stack.py` |
| CloudWatch alarms | 10 of 10 used | `cdk/stacks/pipeline_stack.py`, CDK test |
| Monthly budget | $1 budget, actual about $0.30-$0.40/month; 50% actual / 100% forecast email | handoff |
| Subnet schedules | 145 one-time EventBridge schedules `tao-subnet-<netuid>`, one per live subnet | handoff; Processor `_schedule_next_collection` |
| Finalizer | 2 schedules/day, 06:00 and 18:00 UTC, 2 invocations/day cap | CDK |
| Legacy collection queue / DLQ | `tao-collection` and `tao-collection-dlq` exist, have no consumer, and the DLQ already has an alarm | CDK lines 104-118, 471-484 |
| Existing FSM | `SUBNET#<netuid>|STATE` only; no snapshot ledger exists | `state_manager.py` |

`kb/protocol-snapshot.md` also records that the full protocol-script snapshot makes 145 per-netuid
`get_subnet_emission_weights_v2` calls. On 2026-12-29 the author timed the read-only script (venv,
2 worker threads): it ran 74 s and then returned HTTP 429 from the public endpoint, before completing.
That measurement is the reason for the "light" protocol snapshot in R2 (see REVIEW-QUESTIONS Q1). It
is an observation, not a new requirement.

---

## 1. Problem and goal

**Problem (Gate 0).** The Collector is a per-subnet loop. Every one of roughly 145 invocations calls
the all-subnet APIs `get_all_credited_flow`, `get_all_emission_gate_info` and `get_flow_params`,
then filters to one netuid. There is no shared snapshot identity, source blocks differ per subnet,
retries wait for the 26 h cooldown, and the Finalizer silently falls back up to seven earlier days.
SN24 timed out at 30 s / 1022 MB on 2026-12-25, 10 of 145 rows were old-schema at 03:29 UTC on
2026-12-26, and the per-subnet Collector is too heavy for more frequent protocol state.

**Goal (Gate 0).** Build Snapshot Spine v1: a snapshot ledger, a shared protocol snapshot fetched once
per cycle, snapshot-aware per-subnet workers, and queue-based retry with explicit missing/partial
state. The vertical slice must prove that one failed subnet can be retried without redoing the whole
snapshot, and that no stale old payload can be silently reused as current.

**What success means, concretely.**

1. The hourly cycle captures global protocol state (gate flags/parameters, emission weights,
   credited flow, emission gate info, block emission and MinerBurned) **once**, under one block pin.
2. A daily per-subnet pass attaches to one hourly snapshot; each subnet worker reads only its own
   subnet's chain data and reads the shared protocol state from S3, never from an all-subnet API.
3. Every expected subnet has a ledger work unit. A snapshot cannot be COMPLETE while any expected
   subnet is missing; PARTIAL is recorded, visible and never published as current.
4. Retry is same-snapshot, same-block. Lease expiry, duplicate delivery, a crash after an S3 write and
   a controller or publisher crash each have a defined, tested, idempotent outcome.
5. The change fits the existing free-tier ceiling, alarm limit and $1 budget with no new AWS service.

---

## 2. In scope and NOT in scope

### 2.1 In scope (this vertical slice only)

| ID | Deliverable |
|---|---|
| **SS-1** | Snapshot identity, cycle record, snapshot ledger and snapshot-level state machine in the existing `tao-pipeline` table |
| **SS-2** | Hourly light **protocol snapshot** fetched once per cycle at one block, stored immutably, SHA-256 recorded |
| **SS-3** | Daily **full snapshot** attached to the 00:05 UTC cycle and 145 snapshot-aware per-subnet work units |
| **SS-4** | Slim subnet worker (existing `tao-subnet-collector` Lambda) that reads the shared protocol snapshot from S3 and does no all-subnet API call |
| **SS-5** | Queue work path on the existing `tao-collection` queue and DLQ: lease, attempt limit, backoff, dead letter, explicit missing/partial outcomes |
| **SS-6** | Snapshot-scoped S3 layout for protocol, raw, derived, manifest, validation and publication objects |
| **SS-7** | Manifest + validation gate; coverage and block consistency are enforced before COMPLETE |
| **SS-8** | Publication from one snapshot id, an idempotent pointer switch and a snapshot status view; no date fallback |
| **SS-9** | Scheduling: hourly controller + daily attach; Finalizer data-version gating; migration of the 145 schedules |
| **SS-10** | Feature flag (off/shadow/on), shadow comparison, cutover and rollback |
| **SS-11** | Cost guard update (one new `snapshot_controller` cap), CDK test update, alarm swap with no increase in the 10-alarm count |
| **SS-12** | Test contract for an independent test author (names, fixtures, fault injection, properties) |

### 2.2 Out of scope (must NOT be implemented in this slice)

1. **No scoring, ranking, weight, formula, threshold or ordering change.** `MetricsEngine` is not
   edited. The R3 realized-emission rewire, the 60 non-default-weight APR issue and the Taostats
   tolerance calibration are untouched.
2. **No new metric and no new data field beyond what the snapshot path needs.** Allowed additive
   fields are snapshot lineage (`snapshot_id`, block hash, data age, snapshot status) and
   `manifest`/`validation` records. No per-mechanism, delegation, payout, event, per-UID
   time-series or data-dictionary expansion.
3. **No full per-epoch (all-subnet) scan.** Hourly work is the light protocol snapshot only; the
   per-subnet metagraph pass stays daily.
4. **No new AWS service** (no Step Functions, no container platform, no Athena, no new table, no new
   queue, no new alarm slot). Only Lambda, S3, DynamoDB, SQS and EventBridge as today.
5. **No changes to the W1/W2 datasets:** no 30-day endpoint, no field dictionary, no JSON-Schema
   envelope, no Parquet read model, no per-row `snapshot_id` in ranking rows (see DESIGN 9.2 and 6.4).
6. **No external provider as primary source.** A public archive RPC may be used only for a
   block-pinned re-read; it is never a fallback that changes the block or the answer.
7. **No automatic publication of a PARTIAL snapshot**, no merging blocks, no reuse of older derived
   payloads as current, and no deletion of legacy data during rollout.
8. **No change to the legacy path** while the flag is `off`. Existing Handler signatures, output
   fields, the 760 existing tests and every existing timeout/memory/cap stay valid.
9. **No live /per-epoch watchlist, no market-observer change, no researcher/strategizer change.**
10. **No deploy, no AWS write, no code or test in this Gate 1 deliverable.**

---

## 3. Terms and invariants

**Terms.**

- **cycle_key**: a UTC hour bucket, `YYYYMMDDTHHZ` (e.g. `20261227T00Z`). One cycle may open at
  most one snapshot.
- **cycle date**: the UTC calendar date of `cycle_key` (not the block-timestamp date). It keys
  `SNAPSHOT_DAY` and `FULL_DAY` and cannot collide across consecutive 00:05 cycles.
- **snapshot_id**: `snap-<cycle_key>-b<block_number>` (e.g. `snap-20261227T00Z-b9801685`). It is
  derived from the committed cycle record; it is the single handle tying protocol, work, manifest,
  validation and publication.
- **block pin**: `(block_number, block_hash, block_timestamp, spec_version)` chosen once by the
  controller from a finalized block, stored on the snapshot, and never changed.
- **expected set**: the sorted netuid set read from the chain **at the pinned block** (the
  active-subnet read at that block, plus netuid 0 explicitly). It is not `CONFIG|ACTIVE_SUBNETS`,
  which is a Discovery view from a possibly different block. The protocol snapshot must have one
  record for every expected netuid.
- **work unit**: one `SNAPSHOT#<snapshot_id>|WORK#<netuid:04d>` record. Its state is defined in
  STATE-MACHINE.md.
- **lease**: an ownership token (`lease_token`), an expiry (epoch seconds) and an owner request id
  stored on the owned record. A lease holder may act only while its token is the current token and
  the expiry has not passed.
- **stage attempt counters**: `collect_attempts` and `process_attempts`. Each increases by exactly
  one on its own stage's successful claim and is bounded by `collect_max_attempts` /
  `process_max_attempts` (default 3 each). They are never shared and never reset. There is no
  single `attempts` field.
- **protocol snapshot**: the light, all-subnet, block-pinned document in
  `snapshots/<snapshot_id>/protocol.json.gz`.
- **manifest**: `snapshots/<snapshot_id>/manifest.json`, the completeness declaration.
- **validation**: `snapshots/<snapshot_id>/validation.json`, the check results for that manifest.
- **publication inputs**: `snapshots/<snapshot_id>/publication_inputs.json`, the frozen non-snapshot
  inputs (flow history sources/levels/EMA, market-history window, active lists, clock) with an
  `inputs_sha256`.
- **COMPLETE (prose)**: the Gate 0 success wording, not a state name. It means the full snapshot
  reached VALIDATED (all expected SUCCEEDED, validation passed) or was PUBLISHED. The only state
  names are those in STATE-MACHINE.md (including SUPERSEDED).

**Invariants (any test may assert these directly).**

| # | Invariant |
|---|---|
| **INV-1** | At most one snapshot exists for a cycle: the `SNAPSHOT_CYCLE#<cycle_key>|META` item is created at most once, and a concurrent opener resolves to that one snapshot_id. At most one full/shadow snapshot exists per UTC cycle date (`FULL_DAY#<date>|META` single assignment). |
| **INV-2** | `snapshot_id` and the block pin never change after creation. Retries refer to the same snapshot_id and block_hash. A new block requires a new cycle snapshot. |
| **INV-3** | Every expected netuid has exactly one work unit in the snapshot; work unit keys are `WORK#<netuid:04d>`. If a work row was never created before the deadline, the sealer creates it (W0) and marks it DEAD_LETTERED; the invariant holds at classification. |
| **INV-4** | A work unit is terminal in exactly one of SUCCEEDED or DEAD_LETTERED; no terminal state ever transitions again. Counts move in the same transaction as the terminal transition. Every expected netuid ends in exactly one terminal work state. |
| **INV-5** | At most one unexpired lease token exists per record. A claim increments exactly one stage counter (`collect_attempts` or `process_attempts`) by exactly one and is blocked when that stage's counter is at its max. A successful collect on collect attempt 3 does not block the Processor claim (process_attempts 0 < 3). |
| **INV-6** | A snapshot reaches VALIDATED only when every expected netuid has state SUCCEEDED (counted from a Query of the work units) and every validation check passed. A missing work unit or any non-success makes it PARTIAL or INVALID, never VALIDATED. |
| **INV-7** | A PARTIAL, INVALID, FAILED or SUPERSEDED terminal snapshot is never published and can never become VALIDATED or PUBLISHED; a PARTIAL/INVALID/FAILED/SUPERSEDED snapshot can never become COMPLETE. |
| **INV-8** | The published "current" pointer names one snapshot id and never moves to an older cycle. Publication only happens from a VALIDATED full snapshot. |
| **INV-9** | During the subnet worker path no all-subnet API is called and no global protocol storage is read. Forbidden: runtime methods `get_all_credited_flow`, `get_all_emission_gate_info`, `get_flow_params`, `get_block_emission`, `get_all_subnets_netuid`; storage items `SubnetEmissionWeights`, `SubnetEmissionEnabled`, `MinerBurned`, `BlockEmission`, `EmissionGateBar`. The worker reads those values from the shared snapshot, or fails explicitly. An explicit allow-list is in DESIGN 3.6. |
| **INV-10** | Every chain read made for a work unit is at the snapshot block hash (or block number accepted by the SDK and then asserted equal). No read at head after the pin. If the block cannot be re-read, the work unit fails; it is never re-pinned. |
| **INV-11** | A missing protocol snapshot / missing protocol record / SHA mismatch never triggers an all-subnet fallback and never becomes a zero value. It is an explicit failure reason code. |
| **INV-12** | After deadline marking while in SEALING and before classification, `expected_count = succeeded_count + failed_count`, and equals the number of expected netuids; the manifest counts are derived by Query, not trusted from counters. Missing work rows are created (W0) and dead-lettered at the deadline before this assertion. |
| **INV-13** | A snapshot's manifest, validation, publication, publication_inputs and every work unit carry the same `snapshot_id`; no date is ever used to choose current data. |
| **INV-14** | Nothing in the `off` feature mode changes existing behaviour: the 760 existing tests pass, existing output fields are a subset of the new output, and no new write path runs. |
| **INV-15** | The worst case from the CDK test model stays <= 380,000 GB-s in a 31-day month (free tier 400,000); no timeout or memory limit is raised; alarm count stays 10; the EventBridge controller target retry policy is 0. |
| **INV-16** | A mode/config read failure (exception, malformed item, or missing item after bootstrap) MUST fail closed: no legacy action, no state or chain write. `off` is valid only from an explicit valid `CONFIG|SNAPSHOT_SPINE {mode:"off"}` item. |
| **INV-17** | Publication inputs (flow history, market-history window/values, active lists, clock) are captured once in `snapshots/<id>/publication_inputs.json` with `inputs_sha256` and reused on every retry. Every derived object SHA is re-verified against the manifest immediately before publication; a mismatch sets the snapshot INVALID and never moves the pointer. |
| **INV-18** | The expected netuids are the active set at the pinned block (plus netuid 0); the protocol snapshot has a record for every expected netuid (even when a protocol row such as credited_flow or emission_gate_info is null). Netuid 0 follows the narrow R2.5 root policy; every other expected netuid requires measured burn and weights. Publication yields exactly expected_count ranking rows or it does not publish. |

---

## 4. Functional requirements

### R1. Snapshot identity and ledger

- **R1.1** A snapshot record MUST exist with snapshot_id, cycle_key, cycle_date, kind (protocol |
  full | shadow), block pin, created_at, expected_count, expected_sha256, and the state fields in
  STATE-MACHINE.md. Its item is PK=SNAPSHOT#<snapshot_id>, SK=META in tao-pipeline.
- **R1.2** Opening a cycle MUST be a single conditional transaction creating the
  SNAPSHOT_CYCLE#<cycle_key>|META single-assignment slot, the snapshot META item, the
  SNAPSHOT_INDEX/<cycle> item, and (for a full/shadow attach) FULL_DAY#<cycle_date>|META
  attribute_not_exists. A second or concurrent opener reads the committed cycle's snapshot_id
  instead of creating another snapshot.
- **R1.3** snapshot_id is snap-<cycle_key>-b<block_number>; it MUST be present in every work unit,
  manifest, validation, publication_inputs, publication record, publication pointer, and
  snapshot-status view.
- **R1.4** All snapshot-level state changes MUST be conditional on the expected from-state (and
  owner lease token where lease owned). A terminal state is absorbing. SUPERSEDED is a terminal
  state (VALIDATED/PUBLISHING can become it when a newer PUBLISHED snapshot exists).
- **R1.5** The ledger MUST maintain SNAPSHOT_INDEX so the next controller invocation (and no
  external watcher) resumes a snapshot mid-dispatch/mid-validation/after validation. The index
  item is created with S0 and removed only atomically with a terminal state; it is RETAINED
  through VALIDATED and PUBLISHING so the controller can promote the candidate/supersede it.
  The candidate pointer is the Finalizer's discovery; the index is the controller's.
- **R1.6** A cycle with no snapshot record (controller tick missed) is not back-filled with a
  past cycle_key. The same-UTC-date catch-up rule (R9.8) can still open the day's full snapshot
  on a later hourly tick before catch_up_cutoff using that tick's own cycle_key. If the cutoff
  passes, the day has no full snapshot; the liveness finding fires; the next day is new.
- **R1.7** The pre-existing SUBNET#<netuid>|STATE FSM is not replaced and is not required to
  agree with the snapshot ledger. Existing profile writes stay compatible (on mode only; shadow
  snapshot branch writes no legacy profiles).
- **R1.8** Every non-terminal snapshot eventually reaches terminal or remains the current
  candidate/publisher: controller sweep promotes candidates, supersedes VALIDATED/PUBLISHING
  overtaken by a newer PUBLISHED snapshot (S13/S14), and seals at deadline. No path may leave a
  VALIDATED/PUBLISHING snapshot without a successor or the current-candidate liveness bound.
- **R1.9** cycle_key comes from the EventBridge event (scheduled time), not invocation wall clock.
  A cycle has at most one snapshot; a UTC cycle date has at most one full/shadow snapshot.

### R2. Shared protocol snapshot (hourly, block-pinned, fetched once)

- **R2.1** Every hourly cycle MUST capture exactly one protocol snapshot at its pinned block:
  global `gate_state` (all fields: see R2.9), block-emission fields, per-subnet
  `emission_weights` (storage vector and derived shares), `subnet_emission_enabled`,
  `credited_flow`, `emission_gate_info` and `incentive_burn` (MinerBurned). The record set is the
  **union of the frozen expected netuids and observed protocol rows**: there MUST be a record for
  every expected netuid, including netuid 0 and any netuid that has no credited-flow row.
- **R2.2** The controller MUST choose the pinned block from a finalized head, verify the header
  number and block hash, read `state_getRuntimeVersion`, and use `state_queryStorageAt` /
  `state_call` at that hash for every field. The pin is recorded on the snapshot record before the
  protocol object is written. Every read that is shared in the snapshot uses this pin.
- **R2.3** The protocol snapshot MUST be written once to
  `snapshots/<snapshot_id>/protocol.json.gz`. Its bytes MUST be deterministic: canonical JSON
  (sorted keys, `separators=(",",":")`, UTF-8), `gzip mtime=0` and no wall-clock field (`captured_at`
  is the snapshot record's `created_at`, stored before build). `protocol_sha256` is the SHA-256 of
  the exact stored gzip bytes. If a crash leaves the object before the SHA is recorded, the next
  tick adopts the existing object by block identity (verify snapshot_id, block_number, block_hash,
  schema) and records its actual SHA; it never rebuilds/overwrites. Rebuild is allowed only when
  the object is absent; a block/identity/SHA mismatch is `PROTOCOL_SHA_MISMATCH`/invalid. An
  adoption rule is REQUIRED, not a check that a fresh rebuild equals the stored wall-clock bytes.
- **R2.4** The hourly build MUST be light: it MUST NOT make the 145 per-netuid
  `get_subnet_emission_weights_v2` state calls. The shared object supplies the storage weight
  vector (parts/shares/sum). The per-subnet worker MAY make its one
  `get_subnet_emission_weights_v2(netuid)` call at the same block and merges the enriched fields
  exactly as today. Its result MUST agree with the shared `parts` (and derived shares/sum) or the
  unit fails `WEIGHT_PARTS_CONFLICT`. If v2 returns None or fails, the worker follows today's
  Collector fallback to the shared storage vector decode (flag `emission_weights_v2_unavailable`
  in quality_flags) and records it; a transient call exception is retryable. The full v2 result
  must be used when present.
- **R2.5** Presence rules, per expected netuid at the pin. **Netuid 0 is the root subnet and is a
  declared, narrow exception**: live chain has no SubnetEmissionWeights storage and no MinerBurned
  storage for 0 (verified at finalized block 9,826,934 and archived 9,793,581).
  - netuid 0 emission_weights: the shared storage vector may be null. The worker's per-netuid
    get_subnet_emission_weights_v2(0) call returns the full vector at the pin (verified live), so
    use that vector as emission_weights with field status emission_weights_source="v2" and quality
    flag emission_weights_storage_missing_root. If v2 is absent too, the protocol is invalid.
  - netuid 0 incentive_burn: record {burn_share:0.0, bits:null, status:"not_applicable",
    reason_code:"root_subnet_no_miner_burned_storage"}. This is the declared semantic default for
    the root subnet, not a zero-fill of a measured value; it preserves the current netuid-0 row's
    0.0 burn scalar. _incentive_burn_score_input accepts this numeric value;
    _generate_rankings only skips status=="missing", so the root row is kept. Any other netuid
    still must have measured burn.
  - netuid 0 subnet_emission_enabled: absent storage means true (ValueQuery default), allowed.
  - for every OTHER expected netuid: emission_weights (parts/shares/sum) AND
    incentive_burn.status=="measured" with numeric burn_share are REQUIRED; absence invalidates
    the protocol snapshot (FAILED), not a nullable row.
  - credited_flow and emission_gate_info may be null for any netuid (netuid 0 has no credited_flow;
    gate rows 109/138/142/143 were missing on 2026-12-24); null is recorded with a quality flag and
    never zero-filled. A missing required global value invalidates the snapshot (FAILED).
  - The manifest records per-field status and quality flags for the root exception. The live gate
    (R10.6) must check required presence for ALL expected netuids, not just 1/2/144.
- **R2.6** If the protocol snapshot is missing, unreadable, its SHA does not match, or its block
  hash differs from the snapshot record, the worker MUST NOT call any all-subnet API or read
  global protocol storage, MUST use a failure code (`PROTOCOL_SNAPSHOT_MISSING`,
  `PROTOCOL_SHA_MISMATCH`, `PROTOCOL_BLOCK_MISMATCH`, `PROTOCOL_RECORD_MISSING`), and the snapshot
  MUST NOT become VALIDATED. There is no live fallback.
- **R2.7** Protocol attempt semantics: `attempt_count` increments once inside the OPEN lease claim
  (the claim is the attempt, so a crash after it consumes one), limit `protocol_attempt_limit=3`.
  The retry backoff is the next hourly tick (not 60/300 s). A crash before the claim does not
  increment. After 3 attempts or the deadline the snapshot is FAILED; the next hourly cycle is a
  new snapshot. All retries use the same snapshot block.
- **R2.8** Protocol validation MUST cover: block header agreement, spec_version present, duplicate
  netuid absent, every expected netuid has a record, weight shares finite and sum <= 1 with gamma
  remainder, weights/flow row types, required presence (R2.5), required global gate_state and
  block emission. It reuses the existing decoders (chain_values) and field names.
- **R2.9** The shared gate_state MUST carry the complete existing field set: flow_gate_enabled,
  price_gate_enabled, flow_price_maturity_lambda, flow_gate_temperature, emission_bar_rank,
  emission_bar_quantile, emission_gate_exponent, flow_decay_rate, flow_maturity_rate,
  flow_start_block, flow_burn_bonus_bps, flow_lock_bonus_bps, flow_short_min_hold,
  flow_cover_cap_bps, flow_pending_cover_bps, emission_gate_bar, block_emission_tao,
  block_emission_storage_tao, block_emission_storage_stale, flow_params_source, and the full
  `raw_bits` map (flow_price_maturity_lambda, flow_gate_temperature, emission_bar_quantile,
  emission_gate_exponent, emission_gate_bar). The worker chain-data field mapping is DESIGN 3.5.
- **R2.10** The expected set MUST be read at the pinned block (the active-netuid read at that block
  plus netuid 0). `CONFIG|ACTIVE_SUBNETS` is not authoritative for expected and its block may
  differ. Protocol rows observed outside the expected set are recorded as `observed_not_expected`
  and are not missing. `expected_sha256` is the canonical sha of the sorted expected list.

### R3. Per-subnet work units, leases and retries

- **R3.1** On the day's full attach in `on` mode (the 00:05 cycle or a same-UTC-date catch-up, see
  R9.2/R9.8) the controller MUST create one work unit per expected netuid (145 on 2026-12-26; active set 146 incl. 0..145 at finalized block 9,826,934 on 2026-12-29). expected_count is authoritative, never a hard-coded 145
  before dispatch. A protocol-only cycle creates no work units. Expected is the pinned-block
  active set (R2.10).
- **R3.2** Work-unit states are exactly the eight in STATE-MACHINE.md: PENDING -> COLLECTING ->
  COLLECTED -> PROCESSING -> SUCCEEDED, with COLLECT_RETRY_WAIT, PROCESS_RETRY_WAIT and terminal
  DEAD_LETTERED. Snapshot states include the new SUPERSEDED terminal.
- **R3.3** A claim MUST be a DynamoDB transaction that (a) conditionally moves the work item from a
  claimable state to the stage state, setting a fresh lease token/owner/expiry and incrementing
  **that stage's** attempt counter (collect_attempts or process_attempts), and (b) ConditionCheck
  that the snapshot is still DISPATCHING/AWAITING_WORKERS. A claim MUST fail when that stage's
  counter is >= its stage max (default 3); the counters are independent.
- **R3.4** A lease must expire by time (lease_expires_at), not only by a message. An expired lease
  is claimable again; the takeover increments that stage's attempt counter again.
- **R3.5** A completion MUST be conditional on state=<stage> AND lease_token=<own token>. A stale
  token MUST NOT change state, counts or counters. Either counter moves in the same transaction as
  the terminal transition, so a duplicate completion cannot double count.
- **R3.6** Transient failure MUST set the matching retry-wait state and next_attempt_at (after
  attempt 1 -> +60 s; after 2 -> +300 s; on attempt 3 the stage max forces terminal
  DEAD_LETTERED). Failure must not reset the stage counter. **W5/W11 retry-wait writes are
  TransactWriteItems with the snapshot-active ConditionCheck**: a late retry after SEALING writes
  nothing, sends no delayed message and is acknowledged. (STATE-MACHINE B-4 fix.)
- **R3.7** On terminal failure from a worker or Processor (stage attempts exhausted or a
  non-retryable error) the unit MUST become DEAD_LETTERED with a failure code, and a message MUST
  be put on the existing DLQ (tao-collection-dlq for worker, tao-process-subnet-dlq for
  Processor); the source message is removed. Deadline dead-lettering (W13) is different: no DLQ
  message, alert via ConformanceFindings (R3.11). `dlq_sent=false` is set until the send succeeds.
- **R3.8** A message for a terminal unit, a snapshot in a terminal state, or an unknown snapshot is
  a no-op: no chain IO, no state write, and **no invocation-budget increment**. Handler order MUST
  be: parse -> read mode -> snapshot/work state check -> dead-letter DLQ repair check -> budget
  acquire -> claim -> chain IO. The legacy path retains its existing order. A terminal no-op or a
  re-delivered dedupe must not spend the 200/400 daily budget.
- **R3.9** The controller MUST sweep open snapshots on every hourly invocation: resume missing
  dispatch, re-drive work stuck beyond its lease, seal when all expected are terminal or at
  deadline_at (created + 5 h). At deadline it MUST first create any missing expected work rows
  (W0) and then dead-letter every non-terminal unit (W13), so succeeded+failed=expected holds.
  No work is lost; late messages become no-ops.
- **R3.10** A daily budget exhaustion (collector or Processor) is an explicit outcome, not a silent
  skip: the unit stays non-terminal, its snapshot becomes PARTIAL at the deadline, and the next
  full snapshot re-includes all expected netuids.
- **R3.11** Deadline dead-lettered units (W13) are NOT sent to the DLQ. Alert coverage is
  ConformanceFindings (validation findings_count >= 1 for PARTIAL/INVALID), plus the Discovery
  PipelineLivenessFindings alarm (R11.3). Manifest reports them with failure_source=deadline. Do
  not give DEAD_LETTERED two notification meanings without this distinction.
- **R3.12** If a DEAD_LETTERED unit has dlq_sent=false, the handler MUST retry the DLQ send before
  any terminal no-op and ack only after success (then set dlq_sent=true); on failure raise so the
  message returns. Do not let the terminal no-op path consume it.
- **R3.13** Work-unit attempts are per stage: a collect that succeeds on collect attempt 3 leaves
  process_attempts=0, so W7 can claim (a regression test is required). There is no shared attempts
  field and no attempt reset.
### R4. Slim subnet worker (no all-subnet API call)

- **R4.1** The existing tao-subnet-collector Lambda remains the per-subnet worker and keeps its
  handle(event, context) signature. New SQS messages carry snapshot_id and netuid. **Mode gate
  before budget/chain:** both worker and Processor snapshot branches read the config first; a
  snapshot message is allowed only when mode=on for a full snapshot or mode=shadow for a shadow
  snapshot. In mode=off (or wrong kind) they ack no-op before budget, with no chain IO and no
  state write. Legacy EventBridge {netuid} events keep current behaviour only in mode=off and are
  rejected legacy_path_disabled before budget in on. A config read error fails closed (R8.1).
- **R4.2** The worker MUST read the shared protocol snapshot from S3. Exact path:
  snapshots/<snapshot_id>/protocol.json.gz. It validates protocol_sha256, block_hash and
  snapshot_id from the DDB snapshot record; it caches the parsed payload in a module-level cache
  keyed by (snapshot_id, sha256) for the life of the Lambda container. Cache hits are tied to the
  same snapshot id; no cache across snapshots.
- **R4.3** The worker MUST NOT call any all-subnet API and MUST NOT read global protocol storage.
  Deny-list (hard): runtime get_all_credited_flow, get_all_emission_gate_info, get_flow_params,
  get_block_emission, get_all_subnets_netuid; storage SubnetEmissionWeights,
  SubnetEmissionEnabled, MinerBurned, BlockEmission, EmissionGateBar. Allowed (see DESIGN 3.6
  exact list): metagraph, hyperparameters, get_subnet_price, SubnetTAO/AlphaIn/AlphaOut/TaoWeight,
  Burn, the existing per-subnet chain-data storage, get_subnet_emission_weights_v2(netuid),
  get_delegate_take(hotkey, block=), and the per-subnet alpha-price reads. Tests raise on every
  denied method and storage name, not just the five functions.
- **R4.4** Every per-subnet read MUST be block-pinned at the snapshot block_hash (or block_number
  where the SDK accepts only that; the returned block must equal the pin). source_block_number and
  the block hash are recorded in every raw object's metadata and in derived metadata. A pin
  violation is terminal with code BLOCK_PIN_VIOLATION.
- **R4.5** Worker outputs MUST keep the existing raw object shapes and field names under
  snapshot-raw/<snapshot_id>/<family>/<netuid>.json (metagraph, hyperparameters, alpha-prices,
  registration-costs, chain-data), adding only snapshot_id and the block hash to metadata. cycle_id
  / date remain usable for compatibility; no existing field is removed. The exact chain-data
  field mapping is DESIGN 3.5 (including full gate_state, raw_bits, emission_gate_bar,
  block_emission_tao, block_emission_storage_tao/stale, protocol_block_number/hash, incentive_burn).
- **R4.6** On success the worker writes the raw object(s), then the COLLECTING -> COLLECTED
  conditional transition, then sends one Processor message (tao-process-subnet) carrying
  snapshot_id. The S3 write happens before the state write. A retry that finds an object at the
  same path with matching identity (snapshot_id, netuid, block_hash, block_number) MUST adopt it
  and record the SHA of its actual bytes; it must NOT require a fresh rebuild to equal those bytes
  (raw collected_at is pinned to snapshot.created_at so a rebuild is deterministic too). A
  conflicting identity is terminal RESULT_CONFLICT.
- **R4.7** A retryable failure MUST write only the retry-wait fields (and error code), release the
  lease and arrange the next delivery after next_attempt_at (SQS visibility or re-publish); only a
  successful conditional retry-wait transaction may send the delayed message (W5/W11). A
  non-retryable failure writes DEAD_LETTERED. On every path the worker records why it stopped.
- **R4.8** The snapshot date is the cycle UTC date and must not be replaced by block_timestamp's
  date for day-map keys; the block_timestamp is still stored. The worker/Processor use the
  snapshot's previous_snapshot_id (from SNAPSHOT_DAY for date-1, or a labelled baseline) for the
  existing emission-trend/churn inputs; they never silently read a legacy date-path payload as
  current.
- **R4.9** If block state is no longer available from the primary RPC, the worker MAY re-read the
  same block hash via the public archive RPC (archive.chain.opentensor.ai), tried after the
  primary. If that also fails, the unit fails BLOCK_UNAVAILABLE after its attempts; it MUST NOT
  re-pin to a later block. A 5-hour-old block availability check is a pre-cutover gate (R13).
- **R4.10** For snapshot raw objects collected_at (and any similar wall-clock field) is the
  snapshot record's created_at; other timestamps are from the snapshot/ledger. No raw content may
  vary on retry because of the clock. See R4.6 adoption by identity.
- **R4.11** The worker MUST apply the mode gate before acquire_invocation_budget: unknown or
  terminal snapshot/work state, or wrong mode, is an ack no-op with no budget increment and no
  chain IO (R3.8).

### R5. Manifest and validation

- **R5.1** A full snapshot MUST produce snapshots/<snapshot_id>/manifest.json covering every
  expected netuid, with per-netuid outcome (succeeded | dead_lettered | missing), derived_sha256,
  block, collect_attempts/process_attempts and (for missing) a reason code; plus counts, protocol
  SHA, expected-list SHA, and validation outcome. Manifest bytes are immutable after sealing.
- **R5.2** Validation MUST check at least: expected coverage, no duplicate/missing work records,
  every SUCCEEDED result exists in S3 and its SHA matches, every result's snapshot_id and block
  match the snapshot, protocol SHA matches, required fields are present and finite (measured burn for every expected netuid except netuid 0,
  which uses the R2.5 not_applicable root policy with numeric burn_share 0.0), counts from a Query
  equal the manifest, expected-list SHA matches. Findings carry a code and netuid.
- **R5.3** Terminal classification: all expected SUCCEEDED and validation passes -> VALIDATED
  (full production); any expected netuid not SUCCEEDED -> PARTIAL; all succeeded but an integrity
  or required-field check fails -> INVALID; shadow complete -> SHADOW_COMPLETE. VALIDATED can
  later become PUBLISHING/PUBLISHED or SUPERSEDED/INVALID (STATE-MACHINE). A snapshot must never
  reach VALIDATED with fewer than expected ranking rows.
- **R5.4** Validation findings MUST be published on the existing ConformanceFindings metric (the
  existing tao-conformance-findings alarm). No new alarm for this.
- **R5.5** The manifest MUST be rebuildable deterministically from ledger/work records and S3
  objects; a re-seal MUST produce the same substantive manifest (identical bytes when timestamps
  come from the seal record, not wall clock).
- **R5.6** Immediately before a publication builds rankings, the Finalizer MUST re-read every
  derived object and recompute its SHA against manifest.derived_sha256. A mismatch is PUBLISHING
  -> INVALID (STATE-MACHINE S15) and MUST NOT move the pointer.
- **R5.7** Validation MUST assert that the number of produced ranking rows equals expected_count
  (the legacy Finalizer skips a row whose incentive_burn is missing). R2.5 makes measured burn
  required for every non-root expected netuid; netuid 0 uses the not_applicable policy; a missing
  burn is a validation failure (INVALID) and never a silent row drop. Counts exposed in manifest/publication metadata.
- **R5.8** Validation includes: complete gate_state field set / every legacy protocol field
  present in chain-data, expected_netuid membership at the pin, and no extra expected-less rows.

### R6. Publication tied to the snapshot

- **R6.1** In on mode the Finalizer MUST choose the latest VALIDATED snapshot via the candidate
  pointer, never by reading "today then dates -1..-7". No date fallback exists.
- **R6.2** Publication commits by one conditional update to SNAPSHOT_POINTER|CURRENT (new
  snapshot_id, cycle_key, block, publication SHA, publication_seq). It may only advance to a newer
  cycle_key; an older snapshot can never override a newer one. The pointer update is the commit
  point. A pointer condition failure because a newer pointer is current yields SUPERSEDED
  (STATE-MACHINE S13), never an unchanged PUBLISHING.
- **R6.3** Before the pointer flips, the snapshot-specific publication objects MUST be written and
  hashed under snapshots/<snapshot_id>/publication/ in the data bucket (no site-bucket snapshot
  mirror is written; only the overwritten stable views go to the site bucket). listed in the
  SNAPSHOT#<id>|PUBLICATION record. After the flip, the stable site compatibility paths (data/
  rankings.json, data/staking_rankings.json, data/briefing.json, data/metadata.json, HTML, llms.txt)
  are refreshed idempotently. data/metadata.json is written last.
- **R6.4** The stable data/metadata.json gains the top-level snapshot lineage fields (snapshot_id,
  block_number, block_hash, block_timestamp, data_age_hours, checked_at, max_staleness_hours,
  is_stale) where age/stale are as of checked_at and the consumer can recompute from
  block_timestamp. No ranking row field is added in this slice. RANKING|LATEST may gain top-level
  snapshot_id/block_number attributes only if the exact live-shape 145-row fixture measured with
  the existing size guard passes without a trim; otherwise omit them (snapshot id remains in
  derived metadata, PUBLICATION, CURRENT and data/metadata.json).
- **R6.5** Finalizer stays at 2 scheduled runs/day and its existing invocation budget. It is
  data-version gated: 06:00 publishes the candidate; 18:00 is a no-op only when the candidate is
  already PUBLISHED after a successful 06:00 publication. If 06:00 failed, 18:00 retries the same
  VALIDATED/PUBLISHING candidate. A crashed publication is resumed by the next scheduled run.
- **R6.6** A PARTIAL/INVALID/FAILED/SUPERSEDED snapshot MUST NOT move the pointer or write current
  rankings. The prior current snapshot stays current; its age is exposed and the latest attempt is
  visible via the status view.
- **R6.7** Publication MUST be idempotent: repeating the same snapshot produces the same content
  hash and same terminal state. Freeze publication inputs (R6.8) and use a captured publication
  clock for generated_at/checked_at; capture publication_started_at on first claim and reuse it.
  On a retry when the pointer already equals this snapshot, skip only the immutable writes (4-5),
  ALWAYS rewrite the stable site files (step 6) and the compatibility views (7), then set
  PUBLISHED. A crash after the pointer flip must converge the site files.
- **R6.8** Snapshot publication inputs MUST be captured once (at first PUBLISHING claim, reused on
  retry) in snapshots/<id>/publication_inputs.json: publication_clock (publication_started_at),
  flow_history source list + levels + EMA for the 30 cycle dates ending at and including the
  current cycle_date (current date from the snapshot's own snapshot-raw chain-data; prior 29 via
  SNAPSHOT_DAY), market-history window frozen at publication_clock (publication_clock-7d to
  publication_clock; preserves legacy now-7d semantics), active_netuids, previous_active_netuids,
  and an inputs_sha256. No publication input may call datetime.now(). The old not-snapshot values must be
  taken from this frozen object.
- **R6.9** The Finalizer's flow history MUST cover exactly 30 cycle-date slots ending at and including the
  current cycle_date. The current date's level MUST come directly from the snapshot's own
  snapshot-raw/<snapshot_id>/chain-data/<netuid>.json (not SNAPSHOT_DAY), so a missing day map
  cannot change scoring; the prior 29 dates resolve through SNAPSHOT_DAY#<cycle_date> to snapshot-
  scoped previous full snapshots, never legacy date paths. For the first 30 days only an
  explicitly labelled pre-cutover legacy baseline is allowed (dates/source path/block recorded in
  inputs); a PARTIAL/INVALID prior snapshot is omitted with a reason (same as a missing day in
  today's formula). No silent baseline.
- **R6.10** Publication objects are written with deterministic bytes; publication_sha256 is the
  SHA-256 of the canonical JSON of {snapshot_id, block_hash, files:{filename: sha256-of-file-bytes}}
  for the four publication files (sorted); publication_id = pub-<snapshot_id>. published_at =
  snapshot.publication_started_at. This is defined so pointer-crash tests can assert equality.

### R7. Freshness and partial visibility

- **R7.1** The published metadata MUST expose snapshot_id, block_number, block_hash,
  block_timestamp, checked_at, data_age_hours = (checked_at - block_timestamp)/3600,
  max_staleness_hours (default 26) and is_stale = age > max_staleness_hours. Age fields are
  explicitly "as of checked_at". Consumers can recompute age from block_timestamp; a helper
  compute_staleness(block_timestamp, now) returns the authoritative is_stale. A stale flag frozen
  at publication is not sufficient (I-23).
- **R7.2** A small new site object data/snapshot_status.json MUST report: the current published
  snapshot (id, block, published_at, age, is_stale, checked_at) and the latest full/shadow
  attempt (not a protocol-only hourly snapshot): snapshot_id, state, expected/succeeded counts,
  missing netuids with reason codes, sealed_at, validation findings count. It is written at
  sealing and at publication, and **refreshed hourly by Discovery** with the current age/is_stale
  and checked_at (without changing immutable publication bytes).
- **R7.3** When the latest full snapshot is not VALIDATED/PUBLISHED (PARTIAL etc.) the previous
  published snapshot is unchanged and the status view says so explicitly. There is no silent
  fallback, no zero-fill, no reuse of old rows as fresh.
- **R7.4** The legacy _read_all_derived_metrics 7-day fallback MUST be unreachable in on mode. When
  no VALIDATED candidate exists the Finalizer returns status: no_change and writes nothing to the
  current pointer.
- **R7.5** Discovery's hourly status refresh is the time-based staleness authority: it recomputes
  age/is_stale from block_timestamp and does not alter publication objects. A snapshot-current
  snapshot older than 26 h MUST show is_stale=true on its hourly status (and PipelineLivenessFindings
  finding), never a frozen false.
- **R7.6** If current is older than max_staleness_hours, the status says is_stale=true and
  snapshot age is included in the liveness findings (R11.3); no data is refreshed from old dates.

### R8. Feature flag, shadow mode and migration

- **R8.1** One switch, CONFIG|SNAPSHOT_SPINE (mode = off | shadow | on, plus shadow_netuids,
  deadline_minutes, max/collect-attempt config, tolerances). **Bootstrap order is a Phase 1 precondition**: while the old code is running, the operator
  writes the valid item (mode=off, defaults) and reads it back; only then may the fail-closed code
  be deployed. The item write and code rollout are not atomic; missing after bootstrap is an error,
  not off. Thereafter absence, a malformed value or a read error is NOT
  off. Any read/parse failure MUST fail closed: no legacy action, no state or chain write; log and
  raise (visibility) where possible. Off is valid only from an explicit valid mode=off item.
  Changing a valid mode is a config write without deploy (the rollback mechanism). In on/shadow a
  config read error must never make the Finalizer use the legacy date fallback.
- **R8.2** The shadow snapshot branch MUST write only snapshot-scoped objects and
  shadow_comparison.json / shadow_publication/ objects (under the snapshot prefix); it MUST NOT
  write data/ stable paths, pointer, candidate, legacy profiles, processed_at, hotkey snapshots or
  CYCLE counters. (The legacy path continues to publish legacy data/site in shadow; this wording
  does not restrict the legacy branch.) Shadow cohort is expanded: at least netuid 0, SN24 (or
  the current heaviest), one gate-missing subnet, one disabled subnet, plus controls; default
  shadow_netuids [0,1,24,35,44,62,109] (7). It includes a shadow publication dry run (build
  rankings/briefing/publication objects under the snapshot prefix and compare to legacy) without
  moving pointer or writing site.
- **R8.3** on cutover MUST: set mode atomically; at the first controller invocation acquire the
  FULL_DAY slot for the UTC date and only then delete all remaining tao-subnet-* one-time
  schedules (list via schedule-group; paginate; delete); stop Processor and Discovery from
  creating new collector schedules; reject legacy Collector events before budget; dispatch the
  first full snapshot; let Finalizer publish. If the FULL_DAY slot cannot be acquired (e.g.
  outside catch-up window or a full snapshot already exists), the controller MUST NOT delete
  schedules. Cutover outside an allowed attach window is rejected with an operator message.
  **FULL_DAY is shared by shadow and full:** set mode=on before the UTC date's attach tick. If
  mode=on is set after that day's shadow attach, the shadow FULL_DAY slot is not convertible and
  no full snapshot can open that UTC date - wait for the next date; legacy schedules must remain
  deleted only after a full attach was actually acquired.
- **R8.4** Rollback MUST be possible without data loss: set mode off and force_legacy_reseed=true.
  Next Discovery (<=1 h) re-arms legacy collector schedules for all active netuids ignoring
  freshness once (delete existing tao-subnet-<netuid> then create; conflict-safe/idempotent, flag
  cleared only after all succeed); legacy date-path Finalizer resumes; the new PipelineLiveness
  alarm covers legacy scheduling in off mode; compatibility views must include all raw inputs
  the legacy Processor/Finalizer read (all five raw families); the Processor queue redrive policy
  and visibility are left as today; in-flight snapshot work is gated by mode (I-9) and stops;
  existing schedules conflicts are handled by delete/recreate. Legacy data/code never deleted.
- **R8.5** Cancelling after a failed shadow is just mode off; no pointer moved and no legacy
  state changed. Shadow exit: >= 2 consecutive daily shadow snapshots SHADOW_COMPLETE for the
  expanded cohort; baseline comparison exists and field sets equal; shadow publication dry run
  written; no invariant violation; no all-subnet call; coverage includes 0, heavy, gate-missing,
  disabled.
- **R8.6** The cutover MUST be reversible both ways and exercised in tests with flag toggles only
  (no deploy in the test), including alarm/liveness, compat views, queue policy and reseed
  conflict handling.
- **R8.7** After publication, the snapshot path writes date-keyed compatibility views for the
  legacy consumer: derived/metrics/{date}/{netuid}.json, derived/rankings/{date}.json,
  derived/briefings/{date}.json, AND raw/metagraph/{date}/{netuid}.json,
  raw/chain-data/{date}/{netuid}.json (and the other three raw families used by the legacy
  Processor) copied from the snapshot's snapshot-raw objects. These views never feed snapshot-mode
  publication. This makes rollback's previous-day/30-day legacy inputs exist.

### R9. Scheduling and cadence (no per-epoch scan)

- **R9.1** A new hourly EventBridge rule MUST invoke tao-snapshot-controller at minute 5 UTC (cron
  5 * * * ? *). It is the only new schedule. Its target retry policy MUST be explicitly 0 (Lambda
  async retry alone is not enough). The controller uses the EventBridge event's scheduled time for
  the cycle key; manual invocations use their supplied time. Failure handling: no retry; next
  hourly tick recovers via index/catch-up.
- **R9.2** Every hourly cycle captures the light protocol snapshot (23 of 24 are kind=protocol,
  terminal OBSERVED, no work units). The day's full attach is the first cycle of a UTC date that
  claims FULL_DAY#<cycle_date>|META (normally 00:05, catch-up allowed per R9.8) with kind=full,
  expected = pinned-block active set (R2.10), one work unit each. Exactly one full/shadow per
  cycle date.
- **R9.3** No hourly or per-epoch all-subnet metagraph scan; per-subnet pass remains one full pass
  per day.
- **R9.4** Deadline: created_at + 5 h. On-time 00:05 snapshot has deadline 05:05, sealing before
  06:00 Finalizer. A catch-up later may publish at 06:00 if ready, otherwise at 18:00 (candidate
  stays until published/superseded). A snapshot not sealed by deadline yields no candidate; current
  pointer unchanged; status PARTIAL after deadline pass.
- **R9.5** Discovery stays hourly for active-subnet discovery and research. In on mode it does not
  create collector schedules. It also publishes the independent liveness metric
  PipelineLivenessFindings (computed from ledger/pointer/schedule state, all modes) and refreshes
  data/snapshot_status.json age/stale hourly. Its existing rule is unchanged.
- **R9.6** Existing 145 one-time tao-subnet-<netuid> schedules are cancelled at cutover (list on
  schedule-group resource then delete), not left to fire; no new one-time collector schedule in
  on. If a legacy schedule fires in the window, Collector rejects before budget.
- **R9.7** Expected set is the chain active set at the pinned block plus netuid 0, not
  CONFIG|ACTIVE_SUBNETS. A netuid registered after the pin is not expected; a protocol observed
  netuid outside expected is recorded observed_not_expected, not missing. expected-list sha/count
  in snapshot record.
- **R9.8** Catch-up: cycle_key = time bucket of the EventBridge event time (not invocation now).
  If the 00:05 tick is missed/delayed, the first hourly tick on the same UTC date with no
  FULL_DAY#<date> claims that slot and opens a catch-up full snapshot with its own cycle_key,
  provided now < catch_up_cutoff (default 12:00 UTC). This is not back-dated. Later hourly cycles
  are protocol-only. 18:00 Finalizer is a no-op only after successful 06:00 publication; if 06:00
  failed it retries candidate. Cutover at non-anchor hour is permitted only when it acquires the
  FULL_DAY slot and deletes schedules in the same tick (otherwise no deletion).
- **R9.9** Every cycle's protocol snapshot still opens at its own time; a catch-up full snapshot
  uses the current tick block (not the missed one).
### R10. Cost, budget and alarm limits

- **R10.1** The CDK worst-case test recomputed from the synthesized template for a 31-day month MUST
  remain <= 380,000 GB-s (5% headroom under the 400,000 GB-s free tier). With the new
  snapshot_controller cap of 26 invocations/day, 60 s, 256 MB, the number is **375,720 GB-s**
  (was 363,630). No existing timeout, memory or cap changes. The new EventBridge rule target retry
  policy MUST be 0 and asserted by a CDK test (retries would consume the 2-slot headroom).
- **R10.2** No new paid service and no new alarm slot: total CloudWatch alarms stay 10. Replace
  tao-schedules-low (which becomes 0 in on mode) with a Discovery-published failure-finding alarm
  tao-pipeline-liveness on PipelineLivenessFindings, threshold >= 1, period 1 h, evaluation 1,
  TreatMissingData=BREACHING; the same metric covers legacy scheduling in off mode (rollback).
  Findings include: current pointer missing past first-snapshot grace; latest full snapshot age
  > 26 h; any active snapshot past deadline; controller heartbeat age > 2 h; VALIDATED/PUBLISHING
  stuck > 12 h; legacy ActiveSchedules < 50 when off. Existing tao-conformance-findings, DLQ
  alarms and metrics remain.
- **R10.3** The $1 monthly budget alert stays; expected added cost is about $0.25-0.30/month after
  accounting for ~870 compatibility writes/day (~26,100 extra S3 PUTs/month, ~$0.13) plus the
  lifecycle split (DESIGN 8.2). The 180-day protocol archive stays; snapshot raw has its own
  90-day lifecycle (same as legacy raw); there is no site-bucket snapshot mirror. No cap, timeout
  or budget is loosened casually.
- **R10.4** The new Lambda MUST have an invocation budget entry (fails closed); INVOCATION_LIMITS
  and the CDK component map include it. New IAM grants MUST be explicit: Collector to
  tao-collection queue and tao-collection-dlq (send); Processor to tao-process-subnet and
  tao-process-subnet-dlq (send); Controller to both queues (send), data bucket read/write, site
  bucket put (snapshot_status only), DynamoDB read/write; Controller scheduler:ListSchedules on
  the schedule-group resource (arn:aws:scheduler:<region>:<account>:schedule-group/default), not
  on a schedule ARN; scheduler:DeleteSchedule on schedule/default/tao-subnet-*. **Discovery**
  needs site-bucket s3:GetObject + s3:PutObject for data/snapshot_status.json (hourly
  read-modify-write age refresh) and scheduler:DeleteSchedule on schedule/default/tao-subnet-* for
  rollback reseed. Each is CDK-tested. Existing SqsEventSource consume grants do not replace
  explicit send grants.
- **R10.5** Test updates that are expected (and only these): new controller component and Lambda
  config; EventBridge rule (with retry policy), event-source mapping on the existing collection
  queue; updated async-invoke config count 7 -> 8; alarm swap; worst-case total. Keep the existing
  test name test_worst_case_lambda_usage_stays_within_free_tier and change only its asserted
  value. All 760 existing tests pass with these declared updates.
- **R10.6** Pre-cutover live measurement gates are required (read-only, not unit tests): the light
  protocol build (<=60 s/256 MB, <=12 JSON-RPC calls), a full pass over all expected netuids (146 at the latest pin; <=200 collector and
  400 Processor invocations, wall time), SN24 and one representative normal subnet worker (<=30 s
  / 1024 MB), the seal/validation tick <=60 s, and the per-netuid v2 call at an old block without
  429 at concurrency 10. If the light build cannot fit 60 s or the worker cannot fit 30 s / 1024
  MB, do NOT cut over. **Finalizer publication gate:** measure a full publication with the complete
  ~870-write compatibility path (725 raw copies + 145 derived + normal outputs) in unchanged 120 s
  / 512 MB; if it does not fit, split the compat copy into a separate step or defer raw compat
  copies with documented rollback backfill (do not raise the timeout). Also verify state
  availability at a >=5 h old block via primary then archive endpoint (R4.9). **Required-presence live gate:** at a current finalized pin enumerate
  ALL expected netuids (not only 1/2/144): weights storage, MinerBurned, emission-enabled, and
  v2 availability; assert only netuid 0 is sparse and covered by the R2.5 root policy (v2 weights
  present, burn not_applicable); any other missing required field aborts cutover.
- **R10.7** Lifecycle: snapshot-raw/ prefix has a 90-day expiration (mirroring today's raw/); the
  snapshots/ protocol+manifest+derived prefix 180 days; the site bucket gets no accumulating
  snapshot mirror. CDK tests assert the split.

### R11. Observability and operability

- **R11.1** Every snapshot/work transition logs one structured JSON record with snapshot_id,
  netuid (when applicable), from, to, collect_attempts, process_attempts, outcome, error_code,
  duration_ms. Logs are the primary debugging surface.
- **R11.2** The ledger (Query PK=SNAPSHOT#<id>) and manifest must answer: which snapshot is
  current, its block, its age, which netuids are missing and why.
- **R11.3** Alarms in on mode (2026-12-31 coverage adjustment): existing tao-conformance-findings
  covers PARTIAL/INVALID findings (threshold 1); one consolidated tao-dlq-not-empty alarm
  aggregates both worker/Processor DLQs (tao-collection-dlq and tao-process-subnet-dlq) with
  CloudWatch metric math, FILL(metric, 0) and MAX, period 300 s, threshold 1 and
  TreatMissingData notBreaching, covering terminal failures (not deadline W13; those are
  ConformanceFindings); the error alarm per Lambda now includes tao-snapshot-controller-errors
  (AWS/Lambda Errors Sum, 15-minute period, threshold 1, TreatMissingData notBreaching) beside
  the collector, processor, finalizer and discovery error alarms; the replaced
  tao-pipeline-liveness (Discovery-published PipelineLivenessFindings) covers no current
  pointer after first-snapshot grace, controller heartbeat stale, age >26 h, stuck snapshots and
  legacy schedule starvation. No more than 10 alarms.
- **R11.4** Discovery continues to publish its existing metrics StaleSubnets, ActiveSchedules,
  TotalSubnets, SubnetsSeeded; Finalizer keeps ConformanceFindings; market observer keeps its
  metric. The new PipelineLivenessFindings is a 7th custom metric; no target below 10 is claimed.
  No new dashboard or log subscription.
- **R11.5** A documented read-only operator query set (DDB Query by snapshot id, S3 manifest keys,
  CURRENT pointer, snapshot_status) answers the two questions above; no console-only state.
- **R11.6** Discovery computes PipelineLivenessFindings every hour in every valid mode from
  independent evidence (ledger/pointer/legacy schedule count) and publishes it before returning,
  including 0 when healthy. TreatMissingData BREACHING on the alarm means a stopped Discovery
  (a different component) also alarms via the existing tao-discovery-errors alarm; a controller
  that never opens/stops has no heartbeat/pointer => finding 1.

### R12. Compatibility

- **R12.1** subnet_collector.handler.handle, processor.handler.handle and
  finalizer.handler.handle keep signatures; new behaviour selected by snapshot_id plus mode flag.
  In on mode Processor and Collector reject legacy messages before budget (legacy_path_disabled);
  legacy branches run only in off. Snapshot handler ordering (mode/no-op before budget) per R3.8.
- **R12.2** MetricsEngine outputs, ranking field names and public dataset shapes are preserved.
  The ranking row required key set is 31 keys plus the optional owner_incentive; do not assert
  one fixed 32-key set for every row. Additive snapshot lineage only.
- **R12.3** The existing RANKING|LATEST size guard is not weakened. No per-row snapshot_id. A
  top-level snapshot_id/block_number attribute is allowed only if the exact live-shape 145-row
  fixture passes without trimming; otherwise omit (snapshot id remains in pointer, metadata,
  derived metadata). A fixture test must prove both with and without.
- **R12.4** Old date-path read helpers remain for legacy path and rollback; snapshot-mode reads
  never touch them (except the explicitly labelled first-cutover flow-history baseline).
- **R12.5** The existing 760 tests pass (with the declared CDK constant updates) and new tests
  cover R1-R11 per TEST-CONTRACT.md.
- **R12.6** The Processor queue redrive policy and visibility stay as today (no removal/demotion).
  The collection queue redrive policy stays as today too; retry accounting is ledger-owned because
  retry delivers new messages rather than relying on receive count.

### R13. Definition of done (Gate 2 entry)

A change set may be proposed for review only when all are true:

1. All requirements above are implemented; STATE-MACHINE.md is the direct source for state names
   and condition expressions. No undocumented state exists.
2. The independent test author's suite (TEST-CONTRACT.md, including the Section 6 additions from
   review) is green: fault-injection for duplicate delivery, crash-after-write, crash-mid-dispatch,
   lease expiry, late message, duplicate completion, publisher crash, blocked block re-read,
   deadline/partial, superseded, config read failure, retry-after-sealing, DLQ repair.
3. CDK worst-case test = 375,720 GB-s (<= 380,000, free tier 400,000), alarm count = 10, no
   timeout/memory change, new controller has a budget entry, async config count = 8, controller
   rule target retry 0, IAM/schedule-group/lifecycle tests pass.
4. An operator dry run on a public-data fixture produces: one cycle -> OPEN..VALIDATED..PUBLISHED;
   a deliberately failing netuid causes a PARTIAL at deadline that never moves the pointer; a
   retry at the same snapshot/block completes it; an older VALIDATED becomes SUPERSEDED.
5. A shadow cycle has run over the expanded cohort (incl. 0, 24, 35, 109), with comparison and
   shadow publication dry run, after the legacy baseline exists; no pointer movement.
6. Cutover steps and rollback steps documented and testable (flag toggles, schedule deletion,
   reseed conflict handling, reinstated legacy monitoring via Discovery liveness); no data or
   legacy code was deleted.
7. No scoring value, formula, field meaning or ranking order changed in off mode; proof is the
   unchanged tests plus before/after golden; git diff stat touches only expected paths.
8. Live measurement gate passed: light protocol build <=60 s/256 MB; SN24 and a representative
   normal subnet <=30 s/1024 MB; full 145-unit pass and seal tick fit; **full Finalizer publication
   with the ~870-write compat path <=120 s/512 MB**; >=5h-old block state readable via primary then
   archive; v2 at old block no 429.
9. Docs in this directory are updated to match final code; all REVIEW-QUESTIONS answers accepted
   or resolved by the reviewer (Q1-Q8, including answers embedded here).

## 5. Edge-case list (must have a defined outcome)

| Case | Required outcome |
|---|---|
| Duplicate SQS delivery of the same work message | Only one claim succeeds; duplicate after terminal is a no-op after DLQ repair; no double counter; no budget spend on terminal no-op |
| Worker dies after S3 write, before state transition | Lease expires; retry adopts the object by identity (snapshot_id, netuid, block) and records its SHA; does not require rebuild equality; SUCCEEDED once |
| Worker dies before S3 write | Lease expires; retry claims with collect_attempts + 1 |
| Controller dies mid-dispatch | Next hourly invocation resumes from index; already-created units reused; unsent sent (duplicates allowed) |
| Controller dies after protocol write before state CAS | Lease expires; same snapshot block retried; existing object adopted by block identity; no rebuild overwrite |
| Lease expires while old worker still running | Old-token completion rejected; new token completes; no counter bump by loser |
| Late message after snapshot terminal / after SEALING | No chain IO, no state write, acked. W5/W11 after SEALING rejected by snapshot ConditionCheck; no delayed message |
| Duplicate completion | Second condition fails on lease_token/state; no count change |
| Publisher crash before pointer flip | Same snapshot resumed; pointer moves once |
| Publisher crash after pointer flip before PUBLISHED | Pointer equals snapshot; retry ALWAYS rewrites stable site files (same bytes), sets PUBLISHED; skip only immutable steps |
| Publisher pointer loses to newer snapshot | PUBLISHING -> SUPERSEDED; no stable write; never stuck PUBLISHING |
| Older VALIDATED overtaken by newer PUBLISHED current | VALIDATED -> SUPERSEDED via separate CAS; a newer candidate alone does NOT supersede (it stays a VALIDATED fallback); S6 unaffected |
| Snapshot after validation with newer candidate | candidate promotion separate; the older candidate stays VALIDATED fallback (no SUPERSEDED); never stuck SEALING |
| Partition of block state after deadline | BLOCK_UNAVAILABLE after attempts; no re-pin; snapshot PARTIAL, old current remains |
| Protocol gate row missing for a netuid (e.g. 109,138,142,143) | emission_gate_info null, quality flag; unit may succeed; not a work failure |
| netuid with no credited_flow (e.g. 0) | Record exists from expected set; credited_flow null, not zero; required weights/enabled/burn read at pin |
| netuid 0 weight/burn storage at pin | Must be read explicitly; record exists for every expected netuid (B-1) |
| New netuid appears after expected set read at pin | Not expected this snapshot; observed_not_expected; next day's expected includes it |
| Expected set from CONFIG differs from pin | Pin active set is authoritative; no false PARTIAL from a netuid registered after pin |
| Snapshot deadline with work pending | SEALING; create missing expected work rows (W0); W13 dead-letters every nonterminal (deadline_exceeded); PARTIAL; not VALIDATED |
| Missing work rows at deadline | Created then dead-lettered; succeeded+failed=expected; no "missing" counter loophole |
| Budget exhausted (collector or process) | Unit non-terminal -> PARTIAL at deadline; no silent success; next full snapshot includes all |
| Protocol object missing/SHA mismatch | PROTOCOL_SNAPSHOT_MISSING / PROTOCOL_SHA_MISMATCH; no all-subnet fallback; snapshot cannot complete |
| Weights parts differ from shared snapshot | WEIGHT_PARTS_CONFLICT terminal; v2 None falls back to shared storage vector (same as today's Collector) |
| Two snapshots attempt same cycle | One wins cycle slot; other reads and continues that snapshot |
| Stale result arrives after snapshot deadline SEALING | completion/retry transaction fails snapshot ConditionCheck; no counter change |
| mode=off while snapshot work in flight | Worker/Processor snapshot branch ack no-op before budget (mode gate); controller stops advancing; no publication; legacy resumes |
| Config read error in on/shadow | Fail closed: no legacy action, no chain/state write; never off |
| Finalizer 06:00 runs with no VALIDATED candidate | no_change; pointer untouched; no date fallback |
| Finalizer 18:00 same candidate | No-op only if 06:00 successfully PUBLISHED; else retry the candidate |
| Snapshot older than one day but still current | is_stale recomputed from block_timestamp by consumer/Discovery hourly status; not frozen false |
| Controller misses 00:05 tick | Same-date catch-up: next tick claims FULL_DAY and opens full snapshot with its own cycle_key; cutoff 12:00 UTC |
| Cutover outside anchor | Do not delete schedules unless the same tick acquires FULL_DAY and opens a full snapshot |
| Retry-wait write after SEALING | Transaction cancelled (ConditionCheck); no write, no delayed message, ack |
| Dead-lettered unit dlq_sent=false | Retry DLQ send before terminal no-op; ack only after success |
| Deadline dead-letter vs worker terminal | W6/W12 send to DLQ; W13 deadline does not (ConformanceFindings/alarm covers) |
| Publication derived SHA changed | Recompute before build; mismatch -> PUBLISHING->INVALID only; no pointer move |
| Publication input clock/history | Captured in publication_inputs.json with inputs_sha256; retry reuses it; no datetime.now |
| flow EMA history missing/PARTIAL prior | Use snapshot-scoped prior full snapshots via SNAPSHOT_DAY; omit missing/partial with reason; first 30d labelled legacy baseline |
| is_stale flag | Recomputed hourly via Discovery/data/snapshot_status and consumer helper; no frozen false |
| Day-map midnight | Key is cycle UTC date, single FULL_DAY per date; block_timestamp date only recorded |
| Protocol attempt crash before claim | No attempt_count increment; next tick claims and increments; claim itself counts |
| Protocol v2 fails | Transient retry; None -> shared storage decode fallback flagged; parts mismatch terminal |
| Shadow cohort | Must include 0, heavy (SN24), gate-missing, disabled; default [0,1,24,35,44,62,109]; includes shadow publication dry run |
| Shadow baseline absent at 00:05 | Comparator waits until legacy derived for cohort exists (baseline_ready); retries hourly; not pass until comparison written |
| Shadow branch writes legacy profile/cycle | Must not (no SUBSET profile/processed_at/hotkey/CYCLE counters in shadow snapshot branch) |
| Rollback | mode off + reseed; alarm/detection via Discovery liveness; compat raw views (5 families) exist; queue redrive untouched; conflicts delete/recreate; in-flight gated |
| Startup config absent after bootstrap | Not off; fail closed (only explicit mode=off runs legacy) |

|
