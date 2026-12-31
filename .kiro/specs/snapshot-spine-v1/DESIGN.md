# Snapshot Spine v1: Design — Revision 3

**Date:** 2026-12-29. **Companion documents:** REQUIREMENTS.md (R-IDs), STATE-MACHINE.md (normative
states and conditional writes), TEST-CONTRACT.md. If this file and STATE-MACHINE.md disagree, the
state machine is normative for states/conditions and this file for payloads, keys and wiring.

Normative state names are exactly the names in STATE-MACHINE.md. This document uses them without
redefining them. File paths, function names and constants are a concrete proposal; the names are part
of the contract because tests will import them.

---

## 1. Architecture in one page (Revision 2)

Hourly: EventBridge rule (target retry 0) -> tao-snapshot-controller -> SNAPSHOT_CYCLE / SNAPSHOT META
-> light protocol snapshot at the pinned finalized block -> SNAPSHOT_INDEX.
Daily (first tick of a UTC date that wins FULL_DAY, normally 00:05, catch-up before 12:00 UTC):
SNAPSHOT META (kind=full) -> 145 WORK rows -> tao-collection queue (existing) -> tao-subnet-collector
(existing Lambda, slim worker) -> snapshot-raw/<id>/... -> tao-process-subnet queue -> tao-processor
(existing) -> snapshots/<id>/derived/metrics/<netuid>.json -> PROCESSING -> SUCCEEDED.
At/after terminal: controller SEALING -> manifest+validation -> VALIDATED (pure state write) ->
separate candidate promotion -> Finalizer 06:00 claim PUBLISHING -> freeze inputs -> publication
objects -> SNAPSHOT_POINTER|CURRENT commit -> stable site views + compatibility views -> PUBLISHED.
If a newer snapshot is PUBLISHED: older VALIDATED/PUBLISHING -> SUPERSEDED (terminal). If a newer candidate is INVALID: candidate is cleared/restored from the prior VALIDATED fallback (STATE-MACHINE 2.3).
Every other hour is kind=protocol -> OBSERVED, no work.
Discovery (hourly, independent of controller) publishes PipelineLivenessFindings and refreshes
data/snapshot_status.json age/stale.

Two new runtime artefacts: tao-snapshot-controller (Lambda, 24 scheduled invocations/day, cap 26)
and the snapshot ledger items in the existing table. No new queue, bucket, table, topic or alarm
slot. Existing tao-collection becomes the snapshot work queue; existing collector becomes the slim
worker; both existing queues keep their redrive policies. All old off-mode paths stay.

Happy path (full snapshot at 00:05 UTC):
1. Controller claims cycle (FULL_DAY in the S0 transaction), pins a finalized block, writes OPEN
   and the open-index item, builds the light protocol snapshot at the pin, records SHA, DISPATCHING.
2. Controller creates work units for the expected netuids (expected set read at the pin incl. 0)
   and sends the work messages; AWAITING_WORKERS.
3. Worker claims (collect_attempts), reads snapshots/<id>/protocol.json.gz (cache), does only
   block-pinned per-subnet reads (no all-subnet API), writes snapshot-raw/<id>/..., COLLECTED,
   sends the process message.
4. Processor claims (process_attempts), reads snapshot-scoped raw, writes snapshot-scoped derived
   (unchanged MetricsEngine), SUCCEEDED.
5. On a tick at/before deadline: SEALING -> manifest+validation -> VALIDATED (index retained). If
   anything is missing -> PARTIAL (never published). Candidate promotion and day map are separate
   conditional steps, never in the S6 transaction.
6. 06:00 Finalizer claims VALIDATED -> PUBLISHING, freezes publication_inputs, verifies derived
   SHAs, writes publication objects, flips the pointer, ALWAYS rewrites stable site files (if the
   pointer already equals this snapshot on retry too), writes compat views, PUBLISHED. 18:00 is a
   no-op only if 06:00 PUBLISHED; otherwise it retries the same candidate.
7. Other hours: kind=protocol -> OBSERVED. No work units.

## 2. Identity, keys and payload contract

### 2.1 Identifiers

| Name | Rule |
|---|---|
| cycle_key | UTC time floored to the hour, YYYYMMDDTHHZ: 20261227T00Z. Derived from the **EventBridge event time** (scheduled time), not invocation wall clock; manual invocations use their supplied time. |
| cycle_date | UTC calendar date of cycle_key (YYYY-MM-DD). Keys SNAPSHOT_DAY / FULL_DAY. NOT block_timestamp's date, so consecutive 00:05 cycles cannot collide. |
| snapshot_id | snap-<cycle_key>-b<block_number>: snap-20261227T00Z-b9801685. Immutable once committed. |
| work_sk | WORK#<netuid:04d> (WORK#0000 .. WORK#0144). |
| block_timestamp | The pinned block's timestamp, recorded for displays and age only. |
| date | Cycle UTC date (cycle_date). Used for source_snapshot_date, cycle_id and legacy date views. |
| expected_sha256 | sha256(json.dumps(sorted_netuids, separators=(",", ":")).encode()) |
| publication_seq | int(cycle_key[:8] + cycle_key[9:11]) e.g. 2026122700. Monotonic across cycles. |
| protocol_sha256 | SHA-256 of the exact stored gzip bytes at snapshots/<id>/protocol.json.gz. |
| manifest_sha256 | SHA-256 of the exact manifest bytes. |
| derived_sha256 | SHA-256 of the exact derived JSON bytes for one netuid. |
| inputs_sha256 | SHA-256 of the canonical publication_inputs.json bytes. |
| lease_token | uuid4, new on every successful claim; the only ownership proof. |

### 2.2 DynamoDB key map (all in existing table tao-pipeline)

| Purpose | PK | SK | Owner |
|---|---|---|---|
| Snapshot record | SNAPSHOT#<snapshot_id> | META | controller (claim/transition), Finalizer (publish) |
| Work unit | SNAPSHOT#<snapshot_id> | WORK#<netuid:04d> | controller creates; worker/Processor claim/complete |
| Cycle single-assignment slot | SNAPSHOT_CYCLE#<cycle_key> | META | controller |
| Day full-attach slot | FULL_DAY#<cycle_date> | META | controller (attribute_not_exists; exactly one full/shadow per UTC date) |
| Open-snapshot index | SNAPSHOT_INDEX | <cycle_key> (attribute snapshot_id) | controller: created with S0; removed only at a terminal state (incl. after VALIDATED/PUBLISHING) |
| Publication record | SNAPSHOT#<snapshot_id> | PUBLICATION | Finalizer |
| Current published pointer | SNAPSHOT_POINTER | CURRENT | Finalizer (conditional commit) |
| Candidate pointer | SNAPSHOT_CANDIDATE | LATEST | controller after VALIDATED; Finalizer reads |
| Day -> snapshot map | SNAPSHOT_DAY#<cycle_date> | META | controller after VALIDATED, separate step |
| Controller heartbeat | SNAPSHOT_CONTROL | HEARTBEAT | controller each tick: last_tick_at, snapshot_id, outcome |
| Feature config | CONFIG | SNAPSHOT_SPINE | operator (bootstrap writes valid mode=off) |
| Invocation budget | BUDGET#<YYYY-MM-DD> | snapshot_controller | existing execution_budget counter |

No existing PK/SK is overwritten by these names. SNAPSHOT_INDEX entries are read with a Query on PK;
no GSI. The old CYCLE#<date>, SUBNET#, RANKING#LATEST etc. remain untouched. The index keeps
VALIDATED and PUBLISHING snapshots: the controller uses it to supersede them; S6 must not delete it.

### 2.3 Snapshot object (S3, data bucket)

All paths relative to tao-intelligence-651484323929.

  snapshots/<snapshot_id>/protocol.json.gz
  snapshots/<snapshot_id>/manifest.json
  snapshots/<snapshot_id>/validation.json
  snapshots/<snapshot_id>/publication_inputs.json
  snapshots/<snapshot_id>/derived/metrics/<netuid>.json
  snapshots/<snapshot_id>/publication/rankings.json
  snapshots/<snapshot_id>/publication/staking_rankings.json
  snapshots/<snapshot_id>/publication/briefing.json
  snapshots/<snapshot_id>/publication/metadata.json
  snapshots/<snapshot_id>/shadow_comparison.json          (shadow only)
  snapshots/<snapshot_id>/shadow_publication/*.json       (shadow dry run only)
  snapshot-raw/<snapshot_id>/metagraph/<netuid>.json
  snapshot-raw/<snapshot_id>/hyperparameters/<netuid>.json
  snapshot-raw/<snapshot_id>/alpha-prices/<netuid>.json
  snapshot-raw/<snapshot_id>/registration-costs/<netuid>.json
  snapshot-raw/<snapshot_id>/chain-data/<netuid>.json

The raw families moved out of snapshots/ to a top-level prefix so lifecycle can differ:
snapshot-raw/ expires 90 days (same as today's raw/), snapshots/ (protocol archive, manifest,
validation, derived, publication) expires 180 days. There is NO site-bucket snapshot mirror:
immutable copies live in the data bucket only. Site bucket holds only stable overwritten files
(data/snapshot_status.json, data/rankings.json, staking, briefing, metadata, HTML, llms.txt).

Immutability / adoption. Protocol, manifest, validation, raw and derived objects use
PutObject(..., IfNoneMatch='*') (production conditional put; tests use moto/fake storage with the
same conditional behaviour, not HEAD-only locking). A retry may adopt an existing object when its
identity matches (snapshot_id, netuid, block_hash, block_number, schema); record the SHA-256 of the
ACTUAL stored bytes. Do not require a fresh rebuild to equal them. Raw bytes are deterministic
because collected_at and wall-clock fields are snapshot.created_at/ledger time, not datetime.now.
Protocol bytes are deterministic by canonical JSON + gzip mtime=0 (3.5). Publication objects may
be rewritten identically: inputs frozen, published_at=publication_started_at.

Lifecycle. Two new rules: snapshot-raw/ 90 days (same as raw/), snapshots/ 180 days. Existing
raw/ 90-day and derived/metrics/ 180-day rules unchanged. No site snapshot mirror. 180-day protocol
archive at 24 x ~72 KB/day is about 310 MB; raw storage volume equals today's raw (moved prefix).

### 2.4 Snapshot record fields (all in SNAPSHOT#<id>|META)

| Field | Meaning |
|---|---|
| snapshot_id, cycle_key, cycle_date, kind, mode | identity; kind = protocol | full | shadow; mode = production | shadow |
| state, state_entered_at, updated_at, state_version | state machine |
| block_number, block_hash, block_timestamp, spec_version | block pin (immutable after create) |
| protocol_key, protocol_sha256, protocol_captured_at | shared protocol; captured_at = created_at |
| expected_count, expected_sha256, expected_netuids | frozen expected set read at the pinned block (R2.10) |
| succeeded_count, failed_count, collected_count | atomic counters (initialised 0) |
| lease_token, lease_owner, lease_expires_at | snapshot-level lease (epoch seconds) |
| attempt_count | protocol builds; incremented in OPEN lease claim; default limit 3 |
| deadline_at | created_at + 5 h (epoch seconds) |
| sealed_at, manifest_key, manifest_sha256, validation_status, validation_findings_count | sealing |
| publication_seq, publication_started_at, publication_sha256, published_at, publication_attempts | publication |
| publication_inputs_key, publication_inputs_sha256 | frozen non-snapshot inputs (6.3) |
| candidate_at, superseded_at, superseded_by | after VALIDATED / SUPERSEDED |
| previous_snapshot_id | prior full snapshot id for previous-day inputs (nullable) |
| error_code | terminal reason for FAILED / INVALID |
| shadow, publish_eligible | publish_eligible false for protocol and shadow |
| legacy_schedules_deleted | count recorded at cutover (optional) |

Counters are numeric and initialized at OPEN so ConditionExpression arithmetic never sees missing.

### 2.5 Work-unit fields (SNAPSHOT#<id>|WORK#<netuid:04d>)

snapshot_id, netuid, state, collect_attempts, collect_max_attempts, process_attempts,
process_max_attempts, lease_token, lease_owner, lease_expires_at, next_attempt_at, last_error_code,
last_error_message, last_error_at, collect_claimed_at, process_claimed_at, collected_at,
processed_at, raw_sha256, derived_sha256, dispatch_count, dispatched_at, process_dispatched_at,
quality (ok / degraded), quality_flags (list of strings), failure_code, failure_source
(worker | processor | deadline), failure_at, dlq_sent (bool), source_block_number, block_hash.

Attempt counters are per stage and never reset: collect_attempts/collect_max_attempts and
process_attempts/process_max_attempts are independent (default max 3 each). No shared attempts
field. A successful collect at collect_attempts=3 leaves process_attempts=0 so W7 can claim.

### 2.6 SQS message bodies (JSON, exact)

Work message (tao-collection):

  {"v":1,"kind":"snapshot_subnet_work","snapshot_id":"snap-20261227T00Z-b9801685","netuid":1}

Process message (tao-process-subnet):

  {"v":1,"snapshot_id":"snap-20261227T00Z-b9801685","netuid":1,"date":"2026-12-27",
   "cycle_id":"snap-20261227T00Z-b9801685","trace_id":"snap-20261227T00Z-b9801685-1"}

The Process message keeps date, cycle_id and trace_id because the existing Processor parse path
reads them. A Process message with snapshot_id selects the snapshot branch; one without it is
today's legacy branch. Finalizer event: {} for a scheduled run (data-version gated), optional
{"snapshot_id":"..."} for a targeted retry (still the 2/day cap). Controller event: {} for the
hourly tick (event has the scheduled time). Manual controller event: {"op":"resume",...}.

### 2.7 Config item (operator switch: no deploy needed)

PK=CONFIG, SK=SNAPSHOT_SPINE

  {
    "mode": "off",                    // valid: off | shadow | on
    "shadow_netuids": [0,1,24,35,44,62,109],
    "deadline_minutes": 300,
    "collect_max_attempts": 3,
    "process_max_attempts": 3,
    "lease_seconds": 45,
    "controller_lease_seconds": 120,
    "protocol_attempt_limit": 3,
    "max_staleness_hours": 26,
    "catch_up_cutoff_hour_utc": 12,
    "first_snapshot_grace_minutes": 60,
    "heartbeat_stale_minutes": 120,
    "force_legacy_reseed": false,
    "on_since": null
  }

Fail-closed config read (B-8). The item is written once at bootstrap/deploy with mode=off. After
that a missing item, malformed value or DynamoDB read error is a configuration error: log and raise
(no legacy action, no state write, no chain call); never interpret as off. Off is only a valid
mode=off item. Applies to controller, worker, Processor and Finalizer; an on-mode Finalizer with a
config read error may not use the legacy date fallback. Controller reads at start of every
invocation; worker/Processor/Finalizer read mode before budget/chain for their branch. Changing a
valid mode is an operator config write.

## 3. Snapshot controller

### 3.1 New Lambda

tao-snapshot-controller: container image Lambda (same image; cmd
["src.snapshot_controller.handler.handle"]), ARM64, 256 MB, 60 s timeout, retry 0, no reserved
concurrency, log group one month. New component snapshot_controller in INVOCATION_LIMITS with cap
26 per UTC day. EventBridge rule tao-hourly-snapshot-controller, cron(5 * * * ? *) UTC (24
invocations/day), whose target explicitly sets retry 0 (no EventBridge retry; next hourly tick
recovers via index/catch-up). IAM: table read/write; data bucket read/write; site bucket put for
data/snapshot_status.json only; SQS send on tao-collection and tao-process-subnet; scheduler:
ListSchedules on the schedule-GROUP resource arn:aws:scheduler:<r>:<a>:schedule-group/default (not
schedule/default/tao-subnet-*); scheduler:DeleteSchedule on schedule/default/tao-subnet-*.
Controller writes SNAPSHOT_CONTROL|HEARTBEAT each tick. No CloudWatch metric put is required
(Discovery publishes liveness).

### 3.2 One invocation = one deterministic tick

1. Read CONFIG|SNAPSHOT_SPINE. A read error, malformed value or missing item raises a
   ConfigUnavailable error (no legacy action, no state write). mode=off returns disabled BEFORE
   acquiring budget; only a valid mode=off item is off.
2. acquire_invocation_budget("snapshot_controller", ...); on refusal return budget_exhausted.
3. now = scheduled event time (fallback supplied time; not datetime.now for a scheduled tick);
   cycle = cycle_key(now); cycle_date = cycle_date(now).
4. Sweep SNAPSHOT_INDEX (includes VALIDATED/PUBLISHING): for each snapshot call
   advance_or_maintain(snapshot_id, now): promote candidate after VALIDATED, supersede
   VALIDATED/PUBLISHING overtaken by newer PUBLISHED current, re-drive messages, seal at deadline,
   retry promotions. Do not restrict to OPEN/DISPATCHING.
5. Open/advance the current cycle: read SNAPSHOT_CYCLE#<cycle>|META. If absent try to open (3.3);
   if present advance (idempotent).
6. Write SNAPSHOT_CONTROL|HEARTBEAT = {last_tick_at: now, snapshot_id, outcome}.
7. Return summary. No retry raised; EventBridge retry 0; next hourly tick repairs via index.
   Non-conditional errors are logged and raised for visibility.
8. Catch-up: if mode=on/shadow, no FULL_DAY#<cycle_date> exists and now < catch_up_cutoff_hour_utc
   (default 12:00 UTC), this tick tries to open a full/shadow attach (3.3). 00:05 is the first such
   tick, not a special identity. Later ticks are protocol-only.
9. Worker/Processor/Finalizer read the mode before budget/chain for their own branch.

### 3.3 Opening a cycle (single-assignment; expected set at the pin; catch-up)

1. Compute cycle from event time. GET SNAPSHOT_CYCLE#<cycle>|META. If present -> use snapshot_id.
2. Otherwise read the pinned block: chain_getFinalizedHead -> header/number/hash,
   state_getRuntimeVersion, Timestamp.Now(ms); highest finalized block is the pin.
3. **Expected set at the pin (B-1, I-3):** read the active-netuid set at that block hash (the same
   source Discovery uses; one block-pinned call), add netuid 0 explicitly if absent, sort/dedupe.
   This is expected_netuids; CONFIG|ACTIVE_SUBNETS is never used for expected. expected_sha256 is
   its canonical sha. Do not open if empty.
4. Decide attach: if mode=on and no FULL_DAY#<cycle_date> and now<catch_up_cutoff -> try kind=full
   with the FULL_DAY put in the transact; if mode=shadow the same for shadow attach -> expected
   shadow_netuids (default [0,1,24,35,44,62,109]); else kind=protocol expected_count=0. FULL_DAY is
   claimed attribute_not_exists(PK) inside the same transaction: exactly one full/shadow per UTC
   date. If the transaction fails because a full-day slot already exists and points to another
   cycle (another tick won), this cycle opens a protocol-only snapshot instead. If the cycle or
   snapshot column exists, read its snapshot_id and continue (loser).
5. **TransactWriteItems** (all-or-nothing): Put SNAPSHOT#<snapshot_id>|META
   attribute_not_exists(PK) with state OPEN, counters 0, block pin, expected list/sha, deadline
   created+300 min, kind, mode, state_version 0; Put SNAPSHOT_CYCLE#<cycle>|META
   attribute_not_exists(PK); Put SNAPSHOT_INDEX/<cycle> attribute_not_exists(PK); Put
   FULL_DAY#<cycle_date>|META only for full/shadow (attribute_not_exists). A loser re-reads; never
   creates a second snapshot.
6. Never overwrite an existing cycle. Catch-up uses this tick's own cycle_key, not a backdated one.
7. Cutover outside anchor is allowed only if the same tick acquires FULL_DAY and opens a full
   snapshot; otherwise the controller deletes no schedules (11.4).

### 3.4 advance(snapshot_id) - controller logic after Revision 2

Claim the snapshot-level lease first:

  Condition: #state IN (open, dispatching, awaiting_workers, sealing)
             AND (attribute_not_exists(lease_token) OR lease_expires_at < :now)
  SET lease_token=:tok, lease_owner=:owner, lease_expires_at=:now+120, lease_claimed_at=:now,
      and when #state = open: ADD attempt_count :one        -- the protocol attempt is the claim

Lease TTL 120 s, Lambda timeout 60 s. A killed invocation's lease is reclaimable by the next
hourly tick through SNAPSHOT_INDEX. attempt_count (default limit 3) counts protocol-build claims;
after 3, or at deadline, S3 FAILED. Protocol backoff is the next hourly tick (no 60/300 s).

Branch by state (all writes conditional state + lease token; STATE-MACHINE 2 is normative):

| State | Work | Outcome |
|---|---|---|
| OPEN | build/adopt light protocol at pin (3.5), validate, put S3, record protocol_sha256 | protocol -> OBSERVED; full/shadow -> DISPATCHING; reject -> FAILED after attempt count/deadline |
| DISPATCHING | ensure_work_units (W0 for each expected), send PENDING with dispatch_count 0 via SendMessageBatch, mark dispatch; require all rows exist + dispatch_count>=1 | AWAITING_WORKERS |
| AWAITING_WORKERS | Query work: if succeeded+failed == expected OR now>=deadline -> S5 SEALING. Sweep re-drives PENDING/RETRY_WAIT/COLLECTED and expired leases. | SEALING or stays |
| SEALING | after S5: W0 for any missing expected row (even from DISPATCHING); loop W13 all nonterminal (re-query on conflict); build manifest+validate; S6 -> VALIDATED for all-success/full production, S7 -> SHADOW_COMPLETE, S8 -> PARTIAL, S9 -> INVALID. Do NOT put candidate/day map in this transaction. Clear lease, keep index. | VALIDATED (index remains) or terminal |
| VALIDATED | no lease claim; maintenance: promote candidate (separate conditional update), write day map (separate); S14 only if CURRENT pointer newer PUBLISHED; if candidate invalid -> recovery 2.3. Never claim; never block. | stays VALIDATED (incl. fallback), SUPERSEDED, or S10 PUBLISHING |
| PUBLISHING | maintenance only: if CURRENT pointer is newer PUBLISHED and lease expired -> S13 SUPERSEDED; else no-op | SUPERSEDED or stays |
| terminal / OBSERVED | ensure index removed; no-op | terminal |

After S6 / candidate promotion (separate steps). After VALIDATED is committed, same tick or later
sweep: (1) read candidate pointer; if absent/older, conditional UpdateItem candidate
attribute_not_exists(cycle_key) OR cycle_key < :cycle_key; on success mark old candidate (if still
VALIDATED) SUPERSEDED; on ConditionalCheckFailed -> S14 VALIDATED->SUPERSEDED. (2) write
SNAPSHOT_DAY#<cycle_date>|META condition attribute_not_exists(PK) OR cycle_key < :cycle_key;
failure logged/ignored (index only; date=cycle date avoids collisions). (3) shadow snapshots do
not do 1/2. S6's transaction never includes these condition-bearing puts; a lost pointer condition
cannot cancel VALIDATED or leave the snapshot stuck in SEALING (B-2 fixed).

Superseded terminal (B-3). When newer B validates while older VALIDATED A is not published,
promotion of B marks A SUPERSEDED via a separate CAS (state=VALIDATED condition). If A is
PUBLISHING and a newer pointer/candidate exists, controller (after lease expiry) or Finalizer does
S13 PUBLISHING->SUPERSEDED. A pointer CAS failure because a newer pointer is current must execute
S13, not leave PUBLISHING unchanged. SNAPSHOT_INDEX stays until these terminal transitions. On
every hourly sweep, aged VALIDATED/PUBLISHING is alerted (Discovery liveness, 8.3). Every
non-terminal snapshot reaches terminal or remains current candidate/publisher.

Deadline. S5 allows DISPATCHING or AWAITING_WORKERS at now>=deadline. SEALING ensures every
expected work row exists (W0 if missing), then W13 transactionally marks every nonterminal
DEAD_LETTERED deadline_exceeded and adds failed_count. The sealer re-queries and retries a
conflicting W13 (state changed); never drops a unit; classify only when Query counts equal
expected. Result PARTIAL. No post-deadline completion can alter it: completion/retry transactions
all have snapshot-active ConditionCheck (B-4).

Protocol failure. OPEN claim increments attempt_count. After 3 claims or deadline -> S3 FAILED
(error_code PROTOCOL_UNAVAILABLE/specific). No work created. New snapshot next cycle. Validation
precondition fail -> INVALID.

### 3.5 Protocol snapshot (the shared light object) - builder revision (B-1/B-10)

Signature: build_protocol_snapshot(rpc, block_number, block_hash, snapshot_id, cycle_key,
expected_netuids) - expected_netuids is required (B-1). It reads at the block hash only: the
pinned active-set read (for expected; 3.3), get_flow_params, get_all_credited_flow,
get_all_emission_gate_info, get_block_emission, and one state_queryStorageAt batch for
SubnetEmissionWeights, SubnetEmissionEnabled, MinerBurned, EmissionGateBar, BlockEmission for all
expected netuids (plus observed rows). Roughly 12 JSON-RPC calls; NO per-netuid v2 state_call.

Record set = expected ∪ observed protocol rows. For every expected netuid emit a record. For
every expected netuid EXCEPT the root 0: emission_weights (storage vector), subnet_emission_enabled
(absent = true) and incentive_burn status=measured numeric burn_share are required; missing ->
protocol validation finding (snapshot FAILED). Netuid 0 is a narrow declared ROOT EXCEPTION
(verified live finalized 9826934 and archived 9793581: no SubnetEmissionWeights storage, no
MinerBurned storage): (i) shared emission_weights vector may be null; the worker's per-netuid
get_subnet_emission_weights_v2(0) returns the full vector and sets emission_weights_source="v2"
+ quality flag emission_weights_storage_missing_root; missing v2 too -> invalid; (ii) shared
incentive_burn = {burn_share:0.0,bits:null,status:"not_applicable",reason_code:
"root_subnet_no_miner_burned_storage"} - a declared semantic default for root, not a zero-fill;
_generate_rankings skips only status==missing so the root row stays (0.0 is its current scalar);
(iii) subnet_emission_enabled absent => true is allowed. credited_flow and emission_gate_info may
be null for any netuid. Observed netuids outside expected recorded observed_not_expected, missing.

Full gate_state field set (all must be in the shared object): flow_gate_enabled,
price_gate_enabled, flow_price_maturity_lambda, flow_gate_temperature, emission_bar_rank,
emission_bar_quantile, emission_gate_exponent, flow_decay_rate, flow_maturity_rate,
flow_start_block, flow_burn_bonus_bps, flow_lock_bonus_bps, flow_short_min_hold,
flow_cover_cap_bps, flow_pending_cover_bps, emission_gate_bar, block_emission_tao,
block_emission_storage_tao, block_emission_storage_stale, flow_params_source, and raw_bits
{flow_price_maturity_lambda, flow_gate_temperature, emission_bar_quantile,
emission_gate_exponent, emission_gate_bar}. Per-subnet: netuid, subnet_emission_enabled,
emission_weights (parts/shares/sum only), credited_flow|null, emission_gate_info|null,
incentive_burn {burn_share,bits,source_block_number,status}. No v2 enrichment fields in the
shared object. summary has counts. sources optional but deterministic.

Deterministic bytes and adoption (B-10). JSON = json.dumps(payload, sort_keys=True,
separators=(",",":"), ensure_ascii=False).encode("utf-8"); gzip.compress(..., mtime=0, filename="").
captured_at = snapshot.created_at (record field written before build), never datetime.now.
protocol_sha256 = sha256 of these exact gzip bytes, recorded in the snapshot record.
If OPEN finds an existing object at the protocol key (crash after Put before S1, no recorded SHA):
GET/parse it, verify snapshot_id, block_number, block_hash, schema and block identity; compute
the SHA of the actual stored bytes, conditionally record protocol_sha256 and adopt it -> S1. Do
not rebuild or overwrite; mismatch invalid. If object absent, build these deterministic bytes
and PutObject(IfNoneMatch='*'); on 412 adopt the existing object the same way. The old rebuild
SHA-equality rule is removed.

Field mapping from shared protocol -> worker chain-data (I-2):

| chain-data field | source from shared protocol |
|---|---|
| gate_state | copy the full gate_state object above (all fields + raw_bits + sources) |
| emission_weights | shared emission_weights parts/shares/sum merged with the single per-netuid v2 enrichment; parts equal shared; if v2 None -> today's decode_emission_weights fallback flag |
| subnet_emission_enabled | record.subnet_emission_enabled (absent defaults true; netuid 0 allowed) |
| credited_flow | record.credited_flow or null |
| emission_gate_info | record.emission_gate_info or null |
| emission_gate_bar (top-level) | shared gate_state.emission_gate_bar |
| block_emission_tao (top-level) | shared gate_state.block_emission_tao (runtime 0.5) |
| block_emission_storage_tao (top-level) | shared gate_state.block_emission_storage_tao |
| gate_state.block_emission_storage_stale | shared gate_state.block_emission_storage_stale |
| protocol_block_number | snapshot.block_number |
| protocol_block_hash | snapshot.block_hash |
| incentive_burn | record.incentive_burn |
| incentive_burn source_block_number | record.incentive_burn.source_block_number |

All legacy top-level names (block_emission_tao, emission_gate_bar, block_emission_storage_tao,
block_emission_storage_stale in gate_state, protocol_block_number/hash, emission_weights, etc.)
must exist exactly as today's _collect_protocol_fields output. A field-set fixture test compares
snapshot-branch chain-data keys with today's shape at the same block.

### 3.6 Shared-protocol read path (worker side) and deny-list

Exact read, in order:
1. snapshot = ledger.get_snapshot(snapshot_id). Missing -> unknown snapshot ack no-op. State not
   DISPATCHING/AWAITING_WORKERS -> ack no-op.
2. key = snapshots/<snapshot_id>/protocol.json.gz; GET. Missing -> terminal error
   PROTOCOL_SNAPSHOT_MISSING (no fallback).
3. SHA-256 of received bytes == snapshot.protocol_sha256; mismatch -> PROTOCOL_SHA_MISMATCH.
   After gzip, parsed snapshot_id and block_hash == snapshot record else PROTOCOL_BLOCK_MISMATCH.
4. record = payload.subnets_by_netuid[netuid]; missing -> PROTOCOL_RECORD_MISSING. Null
   credited_flow/emission_gate_info is legitimate, passed through null + quality flag. Required
   weights/enabled/burn exist (R2.5).
5. Module cache _PROTOCOL_CACHE[(snapshot_id, protocol_sha256)] (max 2). Cache hit re-checks ids.
6. No all-subnet API and no global protocol storage read on any path.

Deny-list (hard, I-1): runtime get_all_credited_flow, get_all_emission_gate_info, get_flow_params,
get_block_emission, get_all_subnets_netuid; storage SubnetEmissionWeights, SubnetEmissionEnabled,
MinerBurned, BlockEmission, EmissionGateBar. Tests raise on every one.
Allow-list: metagraph(block), get_subnet_hyperparameters(block), get_subnet_price(block),
SubnetTAO, SubnetAlphaIn, SubnetAlphaOut, TaoWeight (incl. SubnetTAO[0] root proportion), Burn,
SubnetEmaTaoFlow, SubnetTaoFlow, SubnetVolume, RegistrationsThisInterval, SubnetOwner,
SubnetOwnerHotkey, SubnetTaoInEmission, SubnetAlphaOutEmission, SubnetExcessTao, SubnetLocked,
SubnetMovingPrice, SubnetProtocolFlow, TotalStake, SubnetOwnerCut (per-subnet chain data),
get_subnet_emission_weights_v2(netuid) (single netuid), get_delegate_take(hotkey, block=). Any
other global protocol storage read is not allowed in the snapshot branch.

What moved off per-subnet: get_all_credited_flow, get_all_emission_gate_info, get_flow_params,
get_block_emission, EmissionGateBar, BlockEmission, SubnetEmissionWeights, SubnetEmissionEnabled,
MinerBurned (and get_block_hash loop). Everything else listed above remains.

### 3.7 Data written per subnet worker attempt

1. Raw objects under snapshot-raw/<snapshot_id>/<family>/<netuid>.json (families metagraph,
   hyperparameters, alpha-prices, registration-costs, chain-data), same JSON envelope as today,
   metadata additions snapshot_id and source_block_hash. source_block_number = snapshot block
   everywhere; delivered block hash != pin -> BLOCK_PIN_VIOLATION. collected_at = snapshot
   .created_at (not now); no wall-clock field may vary.
2. chain-data: legacy per-subnet fields plus shared protocol fields per 3.5; worker does not
   re-fetch them. v2 enrichment merge + fallback as 3.5; for netuid 0 the v2 vector is the emission_weights source (shared storage vector is null) and incentive_burn is status not_applicable with burn_share 0.0 (R2.5 root policy).
3. After raw writes: W4 COLLECTING->COLLECTED transaction (state + raw_sha + collected_at), then
   SendMessage to tao-process-subnet Process body. Records process_dispatched_at.
4. Existing object: adopt by identity (snapshot_id, netuid, block_number, block_hash), validate
   schema; record SHA of actual bytes; no rebuild equality (I-8). Conflict -> RESULT_CONFLICT.

### 3.8 Processor snapshot branch

- Reads mode first; mode off or wrong kind (shadow allowed in shadow, full in on) -> ack no-op
  before budget/chain. Config read error -> fail closed (raise).
- Claim COLLECTED -> PROCESSING with process_attempts (independent from collect_attempts) and
  snapshot-active ConditionCheck. W7 works after collect_attempts=3 (process_attempts is 0).
- Reads snapshot-scoped raw (snapshot-raw/... not date paths); date = cycle date; previous
  snapshot from SNAPSHOT_DAY#<date-1> (or labelled baseline) for emission trend/churn.
- Writes snapshots/<id>/derived/metrics/<netuid>.json (metadata + snapshot_id/source_block_hash).
- One transaction: PROCESSING -> SUCCEEDED (derived_sha256) and snapshot succeeded_count+1.
  Retry-wait W11 transaction also has snapshot ConditionCheck (B-4).
- In on mode keep split-profile writes, processed_at, hotkey/cycle writes. In shadow mode do NOT
  write any legacy profile/processed_at/hotkey/CYCLE writes (I-10) - only snapshot-scoped outputs
  and ledger. In on mode never call _schedule_next_collection.
- Failure: W11 PROCESS_RETRY_WAIT (backoff, per-stage attempt), new delayed message; W12
  DEAD_LETTERED + DLQ; dlq_sent=false repair retried before terminal no-op.
- A message without snapshot_id is legacy; in on mode Processor rejects it before budget.

### 3.9 Retry transport and queue integration (Revision 2)

- tao-collection (existing, visibility 120 s) gains an SQS event source mapping to the collector:
  batch_size=1, no batching window. Keep its existing redrive policy (maxReceiveCount 3) and DLQ
  unchanged. The retry path re-publishes a new delayed message and returns success (deleting
  current one), so SQS receive count does not accumulate across ledger retries. Same for
  tao-process-subnet (visibility 900 s, existing DLQ, redrive untouched). Do not remove or demote
  the process queue redrive policy: in off mode legacy failure behavior must be identical (I-14).
- Retryable failure: (a) conditional W5/W11 transaction (with snapshot ConditionCheck) sets
  RETRY_WAIT + next_attempt_at and clears lease; (b) SendMessage same body to same queue with
  DelaySeconds=delay (60 after attempt 1, 300 after 2); (c) return normally so ESM deletes the
  current delivery. If SendMessage throws, raise: current delivery stays and retries after
  visibility; a later delivery that finds RETRY_WAIT before next_attempt_at does not claim and
  re-publishes with remaining delay (or raises).
- If the W5/W11 ConditionCheck fails (snapshot SEALING) -> whole transaction cancelled: ack, no
  delayed message, no write.
- Terminal W6/W12: transaction then explicit SendMessage to collection/process DLQ with body +
  snapshot_id, netuid, error_code, and the failing stage's collect_attempts or
  process_attempts as MessageAttributes (no shared 'attempts' field); set dlq_sent=true on success.
  If DLQ send fails -> raise; a later delivery sees DEAD_LETTERED and dlq_sent=false and MUST
  retry the DLQ send before any terminal no-op. Deadline W13 has no DLQ send (ConformanceFindings).
- Worker Lambda timeout: lease expires 45 s < visibility 120 s; next delivery W3 takeover
  increments collect_attempts. No SQS receive-count dependency.
- Handler order before budget (I-11): parse -> read mode -> snapshot/work state check ->
  dead-letter DLQ repair check -> budget acquire -> claim -> chain. Terminal/unknown messages and
  DLQ repair are ack no-ops with no budget increment. Legacy branch keeps its order.
- IAM additions (I-16 + R2-I2): Collector send to tao-collection and tao-collection-dlq;
  Processor send to tao-process-subnet and tao-process-subnet-dlq; Controller send to both queues;
  Controller scheduler:ListSchedules on schedule-group default and DeleteSchedule on
  schedule/default/tao-subnet-*; Controller site bucket put for data/snapshot_status.json; data
  bucket/table access. **Discovery**: site-bucket s3:GetObject + s3:PutObject for
  data/snapshot_status.json (hourly read-modify-write refresh) and scheduler:DeleteSchedule on
  schedule/default/tao-subnet-* for rollback reseed. Each is a CDK assertion.

## 4. Per-subnet work-unit execution (operational view)

STATE-MACHINE.md is normative. This is the sequence the implementer writes.

### 4.1 Worker and Processor receive path (handler order before budget)

    on SQS record:
      parse body -> snapshot_id, netuid, kind
      read CONFIG|SNAPSHOT_SPINE; read error/malformed/missing -> fail closed (raise; no legacy use)
      if mode == off or snapshot kind not enabled in this mode: ack no-op  # no budget, no chain
      snap = ledger.get_snapshot(snapshot_id)   # consistent read
      if snap is None or snap.state terminal: ack no-op
      work = ledger.get_work(snapshot_id, netuid)
      if work is None: ack no-op
      if work.state == DEAD_LETTERED:
          if dlq_sent == false: retry the DLQ send (no budget, no chain); ack after success / raise
          else: ack no-op
      if work.state in {SUCCEEDED, DEAD_LETTERED}: ack no-op
      if work.state == COLLECTED: resend Process message if needed; ack no-op
      if work.state is RETRY_WAIT and next_attempt_at > now: resend delayed message; ack
      acquire_invocation_budget(...)               # only after the no-op checks above
      claimed = ledger.claim_collect(...)           # W1/W2/W3 now
      if claimed is None: ack no-op (someone else holds live lease)
      ... shared protocol read, pinned reads, raw writes ...
      ledger.complete_collect(claimed) -> COLLECTED
      send Process message; mark_process_dispatched
      ack

"ack" = return normally so SQS ESM deletes the message. A terminal/unknown message (or DLQ repair)
never increments the invocation budget (I-11). The legacy branch keeps its existing order.
The Processor snapshot branch has the same ordering; its claim is W7/W8/W9 with process_attempts.

### 4.2 Backoff, attempts, terminal (per stage)

    collect:  collect_attempts 0<3 -> claim -> attempt1 fails -> COLLECT_RETRY_WAIT next+60
              attempt2 fails -> COLLECT_RETRY_WAIT next+300; attempt3 fails -> DEAD_LETTERED
    process: same with process_attempts and PROCESS_RETRY_WAIT
    W5/W11 retry-wait transactions include the snapshot-active ConditionCheck (no write after SEALING)
    a collect that succeeds on attempt 3 leaves process_attempts=0 -> W7 can claim

At W6/W12 the terminal state goes to DEAD_LETTERED, failed_count+1, dlq_sent=false, and the worker
sends the DLQ message explicitly (then dlq_sent=true); a failed DLQ send is retried from the
DEAD_LETTERED record before any no-op. W13 (deadline) is NO DLQ send (ConformanceFindings).
All details and conditions are STATE-MACHINE 5-7.

### 4.3 Controller sweep duties (including candidate supersede)

At every hourly tick, for snapshots in SNAPSHOT_INDEX (kept through VALIDATED/PUBLISHING):

- DISPATCHING: ensure all expected work rows exist; send PENDING with dispatch_count == 0; if all
  exist and dispatch_count >=1 for all -> AWAITING_WORKERS.
- AWAITING_WORKERS: Query work. Re-drive: PENDING with no lease and dispatched_at older than 15
  min; *_RETRY_WAIT with next_attempt_at <= now; COLLECTING/PROCESSING with lease_expires_at < now;
  COLLECTED with no process_dispatched_at or older than 5 min. Duplicates tolerated by claims.
- VALIDATED: promote candidate (separate conditional update); write day map (separate); if a newer
  CURRENT pointer newer PUBLISHED -> S14 SUPERSEDED. A newer candidate alone does not supersede. No candidate condition in S6.
- PUBLISHING: if CURRENT pointer newer PUBLISHED and lease expired -> S13 SUPERSEDED.
- At deadline: S5 SEALING; W0 all missing expected rows; W13 all remaining nonterminal (loop on
  conditional conflicts until Query counts == expected); classify PARTIAL.
- After each terminal, the SNAPSHOT_INDEX entry is deleted (same transaction where practical).
- Update SNAPSHOT_CONTROL|HEARTBEAT.

All sends are batch (10 per SendMessageBatch). Handler ordering and budget rules are 4.1.

---

## 5. Manifest and validation

### 5.1 Manifest (full/shadow only) - snapshots/<id>/manifest.json

    {
      "schema_version": "snapshot-manifest/1.0.0",
      "snapshot_id": "snap-...", "cycle_key": "20261227T00Z", "cycle_date": "2026-12-27",
      "kind": "full", "mode": "production", "sealed_at": "2026-12-27T01:05:22Z",
      "block": {"number": 9801685, "hash": "0x...", "timestamp": "...", "spec_version": 602},
      "protocol": {"key": "snapshots/.../protocol.json.gz", "sha256": "...", "captured_at": "..."},
      "expected": {"count": 145, "sha256": "...", "netuids": [0, ..., 144]},
      "counts": {"expected": 145, "succeeded": 145, "failed": 0, "missing": 0},
      "results": [
        {"netuid": 0, "state": "succeeded", "collect_attempts": 1, "process_attempts": 1,
         "quality": "ok", "quality_flags": [],
         "derived_key": "snapshots/<id>/derived/metrics/0.json",
         "derived_sha256": "...", "source_block_number": 9801685},
        {"netuid": 62, "state": "dead_lettered", "collect_attempts": 3, "process_attempts": 0,
         "failure_code": "BLOCK_UNAVAILABLE", "failure_source": "worker", "derived_key": null}
      ],
      "validation": {"status": "passed", "checks": [...], "findings_count": 0},
      "notes": {"observed_not_expected": []}
    }

validation.json is a sibling with the full check list; checked_at = sealed_at (deterministic).
Manifest counts are computed from Query-derived work states, not advisory counters. A mismatch
emits count_mismatch -> INVALID. sealed_at is the first seal attempt time stored on the snapshot;
rebuild is byte-identical. Missing rows carry a reason code and failure_source.

### 5.2 Validation checks (IDs are contract for tests)

| Check ID | Condition |
|---|---|
| block_identity | snapshot block number/hash equal protocol payload and verified header; spec_version present |
| expected_identity | expected_sha256 equals canonical sha of sorted expected_netuids; expected count equal; expected came from active set at pin (incl. netuid 0) |
| coverage | every expected netuid has exactly one work record; no extra; Query count == expected_count (after W0/W13 deadline creation) |
| complete_results | every expected work state == SUCCEEDED for the VALIDATED path; otherwise fail |
| result_present | for each succeeded netuid derived object exists and SHA matches derived_sha256 |
| result_identity | derived metadata snapshot_id == snapshot; source_block_number == block; source_block_hash == block hash |
| protocol_hash | protocol object SHA == snapshot protocol_sha256; payload block equals pin |
| required_fields | required derived top-level fields exist; critical numbers finite; required protocol fields per R2.5: measured burn for every expected netuid except netuid 0 (root not_applicable status with numeric burn_share 0.0; weights from v2), root row kept not skipped |
| protocol_field_set | shared gate_state has the full gate set; chain-data field set equals today's legacy protocol fields (all 3.5 mappings) |
| counts | Query-derived succeeded+failed == expected equals stored counters; manifest counts equal Query counts |
| hash_integrity | manifest hash and per-result hashes recompute; one byte change detectable |
| ranking_rows | number of ranking rows produced from the all-success metrics equals expected_count (no legacy burn skip) |
| freshness | compute age from block_timestamp, checked_at; is_stale is a as-of indicator; consumer can recompute; not part of validity |

Classification precedence: any not SUCCEEDED -> PARTIAL; all SUCCEEDED but any check failed ->
INVALID; all pass -> VALIDATED (full production) / SHADOW_COMPLETE (shadow, not publishable).
Validation publishes ConformanceFindings = findings_count (0 clean, >=1 PARTIAL/INVALID) via the
existing alarm. Validation findings are not a new alarm.
Validation also does not include candidate/day-map conditions (S6 is pure). A candidate later lost
-> SUPERSEDED by controller. A previously VALIDATED snapshot whose derived reread fails at
publication -> PUBLISHING->INVALID (STATE-MACHINE S15).

### 5.3 Publication preconditions added to finalizer

Before building rankings in PUBLISHING: re-read each derived object; recompute sha256 and compare
with manifest.derived_sha256. Any mismatch: transition PUBLISHING->INVALID (S15), no pointer
write. Also verify the manifest sha equals snapshot.manifest_sha256, count matches expected, and
the snapshot is still the candidate (else S13/S14 SUPERSEDED). Recompute count == expected.
If any check fails, do not write stable files.

---

## 6. Publication, deterministic inputs, and Finalizer

### 6.1 Finalizer in snapshot mode

1. Read mode. Config read error -> fail closed (raise, no legacy). off -> today's code exactly.
   shadow -> publication path never runs (legacy path still runs as today).
2. In on: read SNAPSHOT_CANDIDATE|LATEST. None -> {"status":"no_change"}, no writes. Load snapshot.
   PUBLISHED -> no-op only if publication completed (06:00 case).
   VALIDATED -> claim S10 (lease). PUBLISHING with expired lease -> S11 reclaim.
   PUBLISHING with live lease -> no-op. If CURRENT pointer is newer PUBLISHED -> S13; if candidate INVALID -> recover 2.3.
3. Check/recompute per-result SHAs (5.3). On failure S15 INVALID.
4. Read or create publication_inputs.json (6.3). Reuse if exists (verify inputs_sha256).
5. Build rankings/staking/briefing/metadata from snapshot only + inputs; use captured
   publication_clock for every generated_at/checked_at; no datetime.now.
6. Write immutable publication objects (6.4), flip pointer, always rewrite stable views and compat
   views (6.4), then S12 PUBLISHED. Never call _read_all_derived_metrics or any date fallback.
7. Invocation budget: existing 2/day cap and the 06:00 + 18:00 schedules. 18:00 is no-op only if
   the candidate was successfully PUBLISHED; if 06:00 failed it retries the same candidate.

### 6.2 Pointers and the commit point

| Item | Value after publication |
|---|---|
| SNAPSHOT_POINTER|CURRENT | snapshot_id, cycle_key, publication_seq, block_number, block_hash, published_at, publication_sha256 |
| SNAPSHOT_CANDIDATE|LATEST | snapshot_id, cycle_key, validated_at; advanced only by conditional newer-cycle promotion |
| SNAPSHOT#<id>|PUBLICATION | snapshot_id, publication_id, publication_started_at, publication_sha256, file sha256s, counts, inputs_sha256 |
| snapshot | state=PUBLISHED, published_at, publication_sha256, lease cleared; index deleted |
| site | stable data/*.json (overwritten); data/snapshot_status.json; no immutable site mirror |

Commit point is one UpdateItem on SNAPSHOT_POINTER|CURRENT with ConditionExpression
attribute_not_exists(cycle_key) OR cycle_key < :cycle_key. The pointer write is atomic.
If it fails because a newer pointer is current -> S13 SUPERSEDED (never leave PUBLISHING unchanged).
Publication_sha256 is defined as sha256(canonical_json({snapshot_id, block_hash,
files:{name: sha256(file bytes)}})) over the four publication files sorted. publication_id =
pub-<snapshot_id>. published_at = publication_started_at.

### 6.3 Publication inputs (frozen, deterministic) - B-6/B-7

At the first PUBLISHING claim (after setting publication_started_at if absent) the Finalizer
creates snapshots/<snapshot_id>/publication_inputs.json and records inputs_sha256 on snapshot.
Retries MUST reuse it (verify sha); they must never call datetime.now or re-query time-dependent
history. The inputs are frozen exactly once and reused byte-for-byte:

- publication_clock = snapshot.publication_started_at (set on claim; stable). All generated_at,
  checked_at fields in hashed objects use it (manifest sealed_at uses sealed_at; validation uses
  sealed_at).
- flow_history: **30 cycle-date slots ending at and including the current cycle_date** (today's
  _FLOW_HISTORY_DAYS=30 window length). The current cycle date's level for each netuid comes
  DIRECTLY from this snapshot's own snapshot-raw/<snapshot_id>/chain-data/<netuid>.json
  subnet_tao_flow value - never from SNAPSHOT_DAY, so a missing/late current-day day-map cannot
  omit it and change the EMA. The prior 29 dates resolve via SNAPSHOT_DAY#<date> to prior full
  snapshots and read snapshot-raw/<id>/chain-data/<netuid>.json levels. Only VALIDATED/PUBLISHED
  prior snapshots are eligible; PARTIAL/INVALID/missing prior dates are omitted with a recorded
  reason (same as a missing day today). Record dates, snapshot_ids, block_numbers, levels,
  EMA per netuid (MetricsEngine.compute_net_tao_flow, unchanged) and source list (current source
  = current_snapshot). For the first 30 days only, pre-cutover legacy raw/chain-data/{date}/
  {netuid}.json dates may be used as a labelled pre-cutover baseline (source:
  legacy_pre_cutover_baseline; date/path recorded; block unknown); never after the cutoff. NO
  date path is read for an ordinary post-cutover snapshot.
- price_history: window is frozen at the publication clock, not block_timestamp: [publication_clock
  - 7 days, publication_clock]. This preserves today's now-7d semantics with now replaced by the
  captured publication_started_at (documented conscious choice); it does not change the field
  formula. Store exact timestamps and alpha_price values and the computed trend dictionary
  (price_trend_7d, price_volatility_7d, trend_direction) using MetricsEngine.compute_price_trend;
  no new formula. <2 rows -> today's zero/stable default. This choice is recorded in inputs.
- active_netuids = expected netuids; previous_active_netuids (prior full snapshot expected list);
  new_subnets computed from them; other briefing inputs frozen.
- Any other non-snapshot input used in output (e.g. previous active) is copied here.
- inputs_sha256 = sha256 of the canonical inputs file. Publication uses these values only.
- If the inputs object is missing on a retry but inputs_sha exists, rebuild exactly from the same
  snapshots (deterministic) and verify sha; a mismatch is INVALID and no pointer move.

This fixes: wall-clock briefing/metadata timestamps, and the 30-day flow EMA's legacy date paths.
The price window is frozen at publication_clock (same legacy now-7d meaning, now deterministic). Missing/PARTIAL prior days are omitted exactly like today's missing
date (levels<2 -> EMA 0.0) but recorded.

### 6.4 Publication sequence (crash-safe) and stable rewrite

1. Claim VALIDATED -> PUBLISHING (lease 120 s; publication_attempts+1; publication_started_at first
   write). On reclaim PUBLISHING lease expired.
2. Re-verify manifest sha, per-derived sha (5.3), count. Verify still candidate; if candidate invalid -> recovery (2.3); if CURRENT pointer newer PUBLISHED -> S13.
3. Create/reuse publication_inputs (6.3).
4. Build publication payloads with publication_clock; write immutable files under
   snapshots/<id>/publication/{rankings,staking_rankings,briefing,metadata}.json; compute
   publication_sha256; upsert SNAPSHOT#<id>|PUBLICATION.
5. Flip pointer (commit point, 6.2). If CAS fails with newer pointer -> S13 SUPERSEDED.
6. **ALWAYS** rewrite stable site files (even on a retry where the pointer already equals this
   snapshot): data/rankings.json, data/staking_rankings.json, data/briefing.json, then
   data/metadata.json LAST (includes snapshot_id, block_number, block_hash, block_timestamp,
   checked_at=publication_clock, data_age_hours, max_staleness_hours, is_stale),
   data/snapshot_status.json; HTML; llms.txt; one CloudFront invalidation.
7. Write date-keyed compatibility views for the cycle_date: derived/metrics/{date}/{netuid}.json,
   derived/rankings/{date}.json, derived/briefings/{date}.json and raw/{metagraph,chain-data,
   hyperparameters,alpha-prices,registration-costs}/{date}/{netuid}.json copied from snapshot raw.
   RANKING|LATEST current ranking via existing size guard; optional top-level snapshot_id attributes
   only after the live 145-row fixture proves it causes no trim (else omit).
8. Set S12 PUBLISHED, published_at, clear lease; index deleted. Candidate pointer remains.
9. On retry when pointer already equals this snapshot: skip only immutable writes (4-5); ALWAYS
   redo 6-7 (stable files) then S12. On retry when pointer older: redo from 2.
10. A crash after pointer flip must have the stable files written by the next scheduled retry
    (discovery); there is no "skip 4-6" path left (B-6 fixed).

Crash table:

| Crash point | On retry |
|---|---|
| after claim before inputs | same snapshot reclaimed after lease expiry; recompute inputs with stored publication_started_at |
| after inputs/objects before pointer | pointer old; retry verify hashes, reuse inputs, flip |
| after pointer flip before stable view | pointer == this snapshot; retry skips only immutable objects, REWRITES all stable files (always), sets PUBLISHED |
| after stable view before PUBLISHED | pointer == this snapshot; S12 only, same bytes |
| after PUBLISHED | candidate PUBLISHED -> 18:00 no-op |
| pointer is newer | S13 SUPERSEDED, no stable write |

The mixed-read window on stable data/ files is accepted per review Q5: pointer plus
snapshots/<id>/publication/ are authoritative; metadata.json is written last; retries converge.
A reader can verify snapshot_id. No new endpoint.

### 6.5 Snapshot status and freshness (I-23)

data/snapshot_status.json (site bucket, mutable status):
  {schema_version, checked_at, current:{snapshot_id,cycle_key,block_number,block_hash,
   block_timestamp,published_at,data_age_hours,is_stale,validation_status},
   latest_attempt:{snapshot_id,cycle_key,state,attempt_kind (full|shadow),
   expected,succeeded,missing:[{netuid,reason_code}],sealed_at,validation_findings_count}}
It is written at sealing and at publication and **refreshed hourly by Discovery**, which recomputes
age/stale from block_timestamp using now (mutable, not hashed). The refresh is a defined
read-modify-write: Discovery GETs the existing data/snapshot_status.json, updates only checked_at,
current.data_age_hours and current.is_stale, preserves latest_attempt (full/shadow only) and all
other fields, PUTs it back; if absent it rebuilds the view from CURRENT/INDEX/ledger. It needs
site-bucket s3:GetObject/s3:PutObject on that key and scheduler:DeleteSchedule for rollback
reseed. data/metadata.json includes block_timestamp, checked_at, max_staleness_hours and is_stale
as of checked_at; consumer helper compute_staleness can recompute (no frozen false). Immutable
publication bytes are not rewritten by this refresh.
## 7. Scheduling and cadence (no per-epoch scan)

### 7.1 Rule table

| Component | Rule after this change | Daily count | Purpose |
|---|---|---:|---|
| tao-snapshot-controller | new EventBridge rule cron(5 * * * ? *) UTC, target retry 0 | 24 | hourly light protocol snapshot; catch-up full attach; sweep; heartbeat |
| tao-discovery | unchanged rate(1 hour) | 24 | active subnet list + research; in on no collector schedules; hourly liveness metric and snapshot_status age refresh |
| tao-finalizer | unchanged 06:00 and 18:00 | 2 | 06:00 publishes candidate; 18:00 retries only if 06:00 did not PUBLISH, else no-op |
| tao-market-observer / tao-researcher | unchanged | 24 / 200 cap | unchanged |
| tao-subnet-collector | no EventBridge one-time schedules in on; SQS snapshot work queue | 145 daily + retries (cap 200) | slim snapshot worker |
| tao-processor | existing SQS tao-process-subnet | 145 (cap 400) | snapshot-scoped compute |

No other EventBridge rule/schedule. No hourly full-network metagraph scan: 23 non-attach hourly
cycles are protocol-only. Daily full attach: first hourly tick of a UTC date that claims
FULL_DAY#<cycle_date> (normally 00:05) before catch_up_cutoff_hour_utc (default 12:00 UTC);
catch-up uses that tick's own cycle_key. deadline_at = created+5 h; the on-time snapshot has
deadline 05:05 so it seals before 06:00.

### 7.2 What happens each hour (normal tick + catch-up)

- cycle computed from EventBridge event time (not invocation now).
- If no SNAPSHOT_CYCLE for this hour: open. A full attach is attempted only if mode on/shadow and
  FULL_DAY#<cycle_date> is absent and now<catch_up_cutoff. Else protocol-only.
- Protocol-only: OPEN -> protocol -> OBSERVED. No SQS, no work unit.
- Full attach: OPEN -> protocol -> DISPATCHING (expected netuids) -> AWAITING_WORKERS -> on any
  tick SEALING -> VALIDATED (then separate candidate/day-map promotion) -> Finalizer PUBLISHING
  -> PUBLISHED. One full/shadow per UTC cycle date, ever.
- Missed/delayed 00:05 (I-20): a missed tick is repaired on the next hourly tick of the same UTC
  date (before cutoff) by claiming FULL_DAY. No backdated cycle_key. After cutoff the day is lost;
  the Discovery liveness finding (8.3) fires and current snapshot age rises. Cutover outside an
  allowed attach tick does not delete schedules unless the full snapshot is opened in that tick.
- 18:00 Finalizer: no-op only after the early run successfully PUBLISHED. If 06:00 failed it
  retries the same VALIDATED/PUBLISHING candidate. If no candidate: no_change, pointer unchanged.
- Discovery in on: no collector schedules; still updates active list + researcher; publishes
  PipelineLivenessFindings and refreshes data/snapshot_status.json age/stale hourly (mutable).
- Cutover inside the anchor: first tick after mode=on must win FULL_DAY; only then list+delete the
  145 tao-subnet-* schedules (schedule-group list, paginated), then open/dispatch. If no attach
  slot, delete nothing and report.

### 7.3 Existing 145 one-time schedules and cutover

In on mode: (1) first controller tick that opens a full snapshot lists the schedule group (the
ListSchedules resource is the schedule-group ARN; paginate) and deletes every tao-subnet-<netuid>
schedule, records legacy_schedules_deleted; then opens/dispatches; (2) Processor snapshot branch
never calls _schedule_next_collection; (3) Discovery in on never creates collector schedules;
(4) a legacy Collector or Processor event in on returns legacy_path_disabled before budget/chain;
(5) rollback: mode off + force_legacy_reseed (11.5) makes Discovery delete existing
tao-subnet-<netuid> and recreate a fresh staggered schedule for every active netuid (conflict-safe;
flag cleared only after all succeed). No on-mode per-epoch scan.

---

## 8. Cost, budget and alarm limit (the CDK test model)

### 8.1 Worst-case GB-s, 31-day month

Worst case = cap/day x timeout_s x memory_GB x 31, exactly the existing
test_worst_case_lambda_usage_stays_within_free_tier arithmetic from the synthesized template.

| Component | cap/day | timeout s | MB | GB-s/day | GB-s/31 days |
|---|---:|---:|---:|---:|---:|
| collector | 200 | 30 | 1024 | 6,000 | 186,000 |
| processor | 400 | 15 | 512 | 3,000 | 93,000 |
| discovery | 24 | 60 | 256 | 360 | 11,160 |
| market_observer | 24 | 120 | 256 | 720 | 22,320 |
| finalizer | 2 | 120 | 512 | 120 | 3,720 |
| researcher | 200 | 30 | 256 | 1,500 | 46,500 |
| strategizer | 2 | 60 | 256 | 30 | 930 |
| **snapshot_controller (new)** | **26** | **60** | **256** | **390** | **12,090** |
| **TOTAL** | | | | **12,120** | **375,720** |

- Before: 363,630 GB-s/31 d (351,900 per 30-day month). After: 375,720 GB-s/31 d (363,600 per
  30-day month) = 93.9% of 400,000; below the existing 380,000 threshold by 4,280 GB-s. The 26 cap
  is 24 scheduled + 2 recovery/manual slots. No existing timeout/memory/cap changes.
- Add snapshot_controller and the new Lambda to the CDK cost map; update
  test_async_lambda_retries_disabled 7 -> 8 EventInvokeConfigs; alarm count stays 10.
- The new rule target retry_attempts=0 (CDK assertion). Otherwise default retries would consume
  the 2-slot headroom and add invocations to the cost bound. On a failed tick the next hourly tick
  recovers via index/catch-up (no retry).
- Measured use ~75,000 GB-s/month (handoff); hourly light controller is far below worst case.
- Measured gate before cutover (R10.6/I-21): light build <=60 s/256 MB, <=12 JSON-RPC calls; full
  full pass over all expected netuids (146 at latest pin; <=200 collector/400 processor, wall time fits deadline); SN24 and one normal
  subnet worker <=30 s/1024 MB; seal/validation tick <=60 s; v2 at an old block no 429 at cap 10;
  state readable at >=5 h old block via primary then archive. **Finalizer publication gate:** a full
  measured publication with the complete ~870-write compat path (725 raw copies = 5 x 145, 145
  derived copies, plus normal publication/staging/stable files) MUST fit 120 s / 512 MB unchanged.
  If it cannot fit, split the compatibility copy into a separate step or defer raw compat copies
  with a documented rollback backfill (still measured); never raise the timeout. If any limit
  fails: do not cut over. The 74 s/429 measurement is the full 145-v2 build, not light (unmeasured).

### 8.2 Storage, lifecycle and $1 budget

Revision 2 lifecycle: snapshot-raw/ expires 90 days (same as legacy raw), snapshots/ (protocol
archive, manifest, validation, derived, publication, inputs) expires 180 days. No site-bucket
snapshot mirror. Raw compatibility copies for rollback are written to legacy raw/ date paths (5
families) too, so raw storage roughly doubles while on; both prefixes 90-day expire. Protocol
archive ~24 x 72 KB/day = 1.7 MB/day, 180 d ~310 MB.
Estimates: protocol archive ~$0.007/mo; protocol GETs ~0.01; snapshot raw and compatibility copies
same order as today's ~1.23 GB metagraph-only raw at 90 d (audit) x ~2 + other raw families =>
roughly $0.04-0.07/mo; DynamoDB ~22-25k WRU/mo + reads ~$0.03; SQS small; CloudWatch new metric in
free 10. Add the ~870 compat writes/day (~725 raw copies + 145 derived) = ~26,100 extra S3 PUTs/month
($0.005 per 1,000 -> ~$0.13/month request cost). **Revised total added cost estimate: about
$0.25-0.30/month** (was $0.15, omitting PUTs), against a $1 budget (baseline $0.30-0.40). Budget
alert stays ACTUAL 50% / FORECASTED 100%. No new paid service. Existing 400,000 free tier and
380,000 test threshold untouched. If the Finalizer publication gate fails and the compat copy is
split/deferred, the request-cost estimate is recomputed accordingly.

### 8.3 Discovery liveness metric and alarm (replaces the broken age alarm) - B-9

tao-schedules-low (ActiveSchedules) becomes 0 after cutover, so it is replaced in the same 10-alarm
slot by **tao-pipeline-liveness** on **PipelineLivenessFindings** (TaoPipeline, Statistic Maximum,
period 1 h, evaluation 1, threshold >=1, TreatMissingData=BREACHING). The metric is published by
**Discovery** every hourly tick, independent of the controller, in all valid modes, before it
returns (including 0 when healthy). Missing the metric therefore breaches -> a stopped Discovery
is detected (plus existing tao-discovery-errors). Discovery is not the controller so a dead
controller cannot suppress its own alarm.

Finding count (any >0 alarms) computed by Discovery:
- mode on: (a) no CURRENT pointer after on_since + first_snapshot_grace_minutes (60) or on_since
  missing/on-mode started; (b) latest current snapshot age > max_staleness_hours (block_timestamp
  to now); (c) SNAPSHOT_CONTROL|HEARTBEAT age > heartbeat_stale_minutes (120) or absent; (d) any
  SNAPSHOT_INDEX snapshot OPEN/DISPATCHING/AWAITING/SEALING with now > deadline_at; (e) any
  VALIDATED/PUBLISHING older than 12 h (stuck);
- mode off or shadow (legacy still production): legacy ActiveSchedules count < 50 is a finding
  (same condition as old alarm; gives rollback monitoring via the same metric);
- 0 if healthy.

Existing tao-conformance-findings is primary for PARTIAL/INVALID (findings>=1).
2026-12-31 coverage adjustment: the two per-queue DLQ alarms become one aggregated
tao-dlq-not-empty alarm, CloudWatch metric math MAX([FILL(m_collection, 0), FILL(m_process, 0)]) over
the tao-collection-dlq and tao-process-subnet-dlq SQS ApproximateNumberOfMessagesVisible metrics,
period 300 s, threshold 1, evaluation 1, TreatMissingData notBreaching. It covers W6/W12
worker/Processor terminal failures. The freed slot adds tao-snapshot-controller-errors (AWS/Lambda
Errors for the snapshot controller, Sum, 15-minute period, threshold 1, evaluation 1,
TreatMissingData notBreaching). Deadline W13 no DLQ; covered by ConformanceFindings and liveness.
No new alarm slot: alarms stay 10 (schedules-low removed, pipeline-liveness added; the two DLQ
alarms become one and the snapshot controller error alarm is added).

### 8.4 Metrics count

Discovery continues to publish existing metrics StaleSubnets, ActiveSchedules, TotalSubnets,
SubnetsSeeded; Finalizer keeps ConformanceFindings; market observer keeps
MarketObserverSubnetsObserved. Add PipelineLivenessFindings = 7 custom metrics (not 6; no claim
that ActiveSchedules is retired). No new dashboard/log subscription. The alarm swap changes only
which metric tao-schedules-low watched.
## 9. Backward compatibility and feature flags

### 9.1 Mode-switch matrix

| Surface | off (valid mode=off; default after bootstrap) | shadow | on |
|---|---|---|---|
| Collector | unchanged: EventBridge {netuid}, date paths, next schedule | legacy unchanged for all; snapshot branch also for cohort via snapshot-owner messages | snapshot work via SQS only; legacy event legacy_path_disabled before budget |
| Processor | unchanged | legacy unchanged; snapshot branch for cohort (no legacy profile/cycle writes) | snapshot branch; no _schedule_next_collection; legacy event rejected before budget |
| Discovery | unchanged; legacy schedule count in PipelineLivenessFindings | same as off (legacy production) | no collector schedules; Ledger liveness; snapshot_status age refresh; research unchanged |
| Controller | valid off -> returns disabled before budget | hourly protocol; daily shadow attach via FULL_DAY | hourly protocol; daily full attach (catch-up); sweep/supersede; heartbeat |
| Finalizer | unchanged (date fallback) | legacy path unchanged; snapshot publication never | candidate-only publication; no date fallback. 18:00 retry if 06:00 failed |
| Pointer | untouched | untouched (candidate not set for shadow) | moves only from VALIDATED full |

A config read error/malformed/missing (after bootstrap) NEVER selects off and never falls back to
legacy; fail closed by raising. OFF only from an explicit valid mode=off item (B-8).

### 9.2 Handler compatibility and data contract

- subnet_collector.handler.handle, processor.handler.handle, finalizer.handler.handle signatures
  and return shapes unchanged; snapshot_id/mode select branches.
- Legacy branches only in off. In on both Collector and Processor reject legacy messages before
  budget. Snapshot handler order: parse -> mode -> snapshot/work state -> DLQ repair -> budget ->
  claim -> chain.
- Ranking row: 31 required keys plus optional owner_incentive; do not assert a fixed 32-key set.
  No per-row snapshot_id. A top-level RANKING|LATEST snapshot_id/block_number attribute only if
  the exact live-shape 145-row fixture passes the existing guard without trim; else omitted.
  Snapshot link remains in derived metadata, PUBLICATION, CURRENT pointer, data/metadata.json.
- The serialized public rankings.json stays a list (no envelope change). metadata.json is
  extended top-level (snapshot_id, block_number, block_hash, block_timestamp, checked_at,
  data_age_hours, max_staleness_hours, is_stale); data/snapshot_status.json new.
- Compatibility copies after publication: derived/metrics, derived/rankings, derived/briefings
  AND raw/{metagraph,chain-data,hyperparameters,alpha-prices,registration-costs} date paths (5
  families), needed for rollback's previous-day and 30-day legacy reads. They never feed
  snapshot-mode reads/publication (except labelled first-cutover baseline).

### 9.3 Data read order in on mode (no fallback)

snapshot metadata -> manifest -> snapshot-scoped derived and inputs. No try today then -1..-7. If
no candidate: no_change. Freshness is explicit in metadata/status; stale is recomputed hourly by
Discovery/consumer helper, not frozen.

---

## 10. Module and API design

### 10.1 New modules (names are contract)

lambda/src/snapshot/ids.py (pure): cycle_key(dt_utc), cycle_date(cycle_key), make_snapshot_id,
work_sk(netuid), expected_sha256, publication_seq; snapshot_prefix, protocol_key, manifest_key,
validation_key, derived_key, publication_root, publication_inputs_key, snapshot_raw_key(family,
id, netuid); WORK_FAMILIES = (metagraph, hyperparameters, alpha-prices, registration-costs,
chain-data).

lambda/src/snapshot/ledger.py - SnapshotLedger over existing table:
- get_config() -> SnapshotSpineConfig (fail-closed semantics), get_cycle, get_snapshot, get_work,
  query_work, list_open() (includes VALIDATED/PUBLISHING), get_pointer, get_candidate,
  get_day_map, heartbeat helpers.
- open_cycle(cycle_key, block pin, kind, expected_netuids, expected_sha256, deadline_at,
  attach_full_day: bool) -> (snapshot_id, created) - 4-item TransactWrite incl FULL_DAY.
- claim_controller(id, token, owner, now, ttl) [increments attempt_count if state OPEN];
  release_controller; transition(id, from_states, to_state, token, set_fields, extra_condition).
- ensure_work_units(id, netuids, collect_max_attempts, process_max_attempts) -> int (W0
  attribute_not_exists; also called in SEALING); claim_collect, claim_process,
  complete_collect, complete_process, retry_wait (W5/W11 with snapshot ConditionCheck),
  dead_letter, mark_process_dispatched, mark_dlq_sent.
- promote_candidate(id), set_day_map(date, id), set_candidate, flip_pointer(id, ...) conditional;
  put_publication; set_publication_inputs; heartbeat.
- all mutating methods return bool/dict|None; ConditionalCheckFailed is False, not an error.

lambda/src/snapshot/protocol.py:
- build_protocol_snapshot(rpc, block_number, block_hash, snapshot_id, cycle_key,
  expected_netuids) -> dict (expected required; record set expected union observed; full
  gate_state; deterministic JSON/gzip mtime 0; captured_at=created_at)
- validate_protocol_snapshot(payload) -> list[Finding] (including expected coverage, required
  presence, full field set)
- protocol_record(payload, netuid) -> dict | None
- canonical_protocol_bytes(payload) -> bytes (json sort/separators, gzip mtime 0), sha256.

lambda/src/snapshot/pin.py: BlockPin(number, hash, timestamp, spec_version),
active_netuids_at(pin), assert_block(pin, observed), pinned_kwargs.
lambda/src/snapshot/worker.py: handle_snapshot_work(body, context); fetch_subnet(pin, netuid)
(pinned reads, deny-list); get_protocol(snapshot_id) with _PROTOCOL_CACHE; adoption helpers.
lambda/src/snapshot/validation.py: build_manifest(...), validate_snapshot(...),
build_publication_inputs(snapshot, prior) including snapshot-history flow resolution and price
history cut at block_timestamp; compute_staleness(block_timestamp, checked_at, max_hours).
lambda/src/snapshot/controller.py: run_tick(event_time), advance(id, now),
maintain_after_validate, promote_candidate, supersede_old, open_cycle, sweep, seal_and_validate,
heartbeat.
lambda/src/snapshot/publication.py: publish_snapshot(id, now), capture_publication_inputs,
build_publication, flip_pointer, write_status, write_compat_views, verify_derived_shas.
lambda/src/snapshot_controller/handler.py: handle(event, context) -> controller.run_tick.
lambda/src/snapshot/shadow.py: cohort comparison, waits for legacy baseline, shadow publication
dry run, shadow_comparison.json.
lambda/src/snapshot/liveness.py: Discovery findings computation (ledger + pointer + heartbeat +
legacy ActiveSchedules), publish PipelineLivenessFindings, snapshot_status hourly refresh.
lambda/src/snapshot/config.py: SnapshotSpineConfig (read fail-closed helper), mode gate.

### 10.2 Existing files touched (minimal)

| File | Change |
|---|---|
| lambda/src/subnet_collector/handler.py | snapshot_id branch -> snapshot.worker; mode gate before budget; legacy branch off only; snapshot branch removes all-subnet/global protocol reads; keep legacy code |
| lambda/src/processor/handler.py | snapshot_id branch: snapshot-scoped raw/derived, per-stage process attempts, ledger transition; no schedule next in on; no legacy profile/cycle/hotkey writes in shadow; legacy branch off only; budget ordering |
| lambda/src/finalizer/handler.py | candidate-driven publication; frozen inputs; derived SHA reverify; deterministic clock; same-block; 18:00 retry; all stable rewrite; compat raw views; legacy off branch unchanged |
| lambda/src/discovery/__init__.py | in on no collector schedules; PipelineLivenessFindings in all modes; snapshot_status age refresh; reseed conflict handling; existing metrics kept |
| lambda/src/storage/storage_layer.py | snapshot path helpers, conditional put; existing date helpers unchanged |
| lambda/src/state/state_manager.py | unchanged table; optional constants only |
| lambda/src/execution_budget.py | add snapshot_controller: 26 only |
| cdk/stacks/pipeline_stack.py | controller Lambda + IAM + hourly rule (target retry 0); SQS ESM for collection queue -> collector (batch 1); keep both queue redrive policies; alarm swap to tao-pipeline-liveness; lifecycle snapshot-raw 90/snapshots 180; env; list schedules schedule-group; expiration; all IAM grants listed 10.4 |
| tests/cdk/test_pipeline_stack.py | component map, 7->8 configs, worst-case 375,720, new rule/Lambda, alarm/metric swap, lifecycle, IAM (declared updates) |
| docs | handoff/status/KB update only in implementation commit after Gate 2, not now |

### 10.3 Handler / payload interfaces kept

- Existing handlers unchanged signatures. snapshot_id optional in bodies. Legacy payload shapes
  accepted only in off; legacy on returns legacy_path_disabled before budget.
- _generate_rankings/_generate_staking_rankings/_verify_outputs unchanged semantics; they get
  snapshot-derived metrics and frozen flow/price inputs. No scoring change.
- store_ranking accepts optional top-level snapshot attrs only after fixture measurement; guard
  stays applied. store_briefing unchanged.
- existing raw/* and derived/* date layout remains off and is written as compatibility copies
  after snapshot publication; snapshot-mode reads never use them.

---

## 11. Migration, shadow, cutover, rollback (Revision 2)

### 11.1 Phase 0 - build (no production effect)

Tests first (TEST-CONTRACT incl. review Section 6 additions), implement behind valid config mode=off,
run 760 existing plus new + CDK cost tests. No deploy/AWS write in Gate 1.

### 11.2 Phase 1 - dark deploy (bootstrap ordering is a precondition)

**Step 1 (must happen before any new code can be invoked).** While the old a54a682 code is still
running (it ignores the item), the operator writes CONFIG|SNAPSHOT_SPINE with mode=off and all
defaults to the tao-pipeline table (conditional PutItem, then GetItem to read it back and assert
mode=off). The bootstrap value is exactly the DESIGN 2.7 config object. This is a Phase 1
precondition, not part of the CDK deploy: code rollout and DDB item write are not atomic. If the
item is missing or malformed when new code is invoked, the new code fails closed (by design, R8.1)
- so do not deploy new code until the item is verified present. No existing legacy behaviour is
interrupted.

**Step 2.** Only after the item is verified: deploy the new controller Lambda, hourly rule (target
retry 0), budget snapshot_controller=26, SQS event source on tao-collection, all new IAM grants,
lifecycle split, alarm swap tao-pipeline-liveness (Discovery publishes it from off too; legacy
schedule count <50 finding preserves old monitoring). Controller hourly ticks read valid off and
return disabled BEFORE budget. Existing 145 one-time schedules, Process/Discovery/Finalizer
behaviour unchanged. CDK reports 375,720, alarms 10, async configs 8.

Test: test_bootstrap_config_item_exists_before_new_code_can_be_invoked;
test_missing_config_after_bootstrap_fails_closed.

### 11.3 Phase 2 - shadow (mode=shadow, expanded cohort)

Set mode=shadow, shadow_netuids default [0,1,24,35,44,62,109]: netuid 0, SN24 (heavy/timeout),
SN35 (disabled), SN109 (gate-missing), controls 1,44,62 (7; 145 legacy + 7 = 152 <= 200; Processor
152 <= 400). Every hour protocol snapshot; at the first eligible tick kind=shadow expected=cohort.
Worker/Processor snapshot branch runs for cohort only, writes only snapshot scope + derived
(no legacy profile/processed_at/hotkey/CYCLE writes in shadow branch). Loads snapshot inputs.
- Shadow publication dry run: controller builds rankings/briefing/staking/publication objects
  under snapshots/<id>/shadow_publication/ and compares to legacy; no pointer/candidate/site.
- Comparator: writes shadow_comparison.json only after all cohort legacy derived for that date
  exist (baseline_ready). It runs from later hourly ticks; a missing baseline gives
  baseline_waiting, retries, is not a pass. Reports field-set/type parity, finite, ranking keys,
  numeric deltas (blocks differ). Same-block synthetic fixture must be exact.
- Legacy path is unchanged for all 145; legacy Finalizer continues writing stable data/site.
- Exit: >=2 consecutive daily shadow snapshots SHADOW_COMPLETE for the expanded cohort; comparison
  written after baseline; shadow dry-run objects written; all invariants; no all-subnet call.
  Failure -> mode off (cancel, no effect).

### 11.4 Phase 3 - cutover (on): preconditions and one operator action

Preconditions: shadow gate passed; live measurement gate passed (R10.6: light build/seal tick
<=60 s/256 MB, SN24 + normal <=30 s/1024 MB, 145 pass fits, >=5h block state readable via primary
then archive, v2 old block no 429 at cap 10, Finalizer publication gate passed); new
pipeline-liveness alarm already deployed and healthy in shadow; operator approves named batch.
**Cutover timing precondition (R2-I5):** set mode=on BEFORE the UTC date's attach tick (00:05 or
its catch-up). FULL_DAY is one slot shared by shadow and full. If mode=on is set after the day's
shadow attach, FULL_DAY#<cycle_date> already points to the shadow snapshot, so no full snapshot
can open that UTC date. A shadow FULL_DAY slot is not convertible; wait for the next UTC date.
Operator check before writing: read FULL_DAY#<cycle_date>; if it exists with kind shadow, do not
switch to on that day. No schedule deletion has happened yet, so legacy continues.
1. Choose an attach-eligible tick (00:05 or a valid same-date catch-up before cutoff) on a UTC
date whose FULL_DAY is absent. Set CONFIG mode=on (atomic), on_since=the event time,
   force_legacy_reseed=false.
2. First controller tick after mode on: it must win FULL_DAY#<cycle_date> in the same transaction
   as the full snapshot; ONLY THEN list schedule group (paginate) + delete every tao-subnet-*
   schedule (record legacy_schedules_deleted); then open full snapshot (expected = active at pin,
   incl. 0) and dispatch. If FULL_DAY cannot be acquired, delete nothing; operator sees message.
3. 01:05 (or later) seals/validates; controller promotes candidate separately; 06:00 Finalizer
   publishes; verify OPEN->DISPATCHING->AWAITING_WORKERS->SEALING->VALIDATED->PUBLISHING->PUBLISHED;
   expected_count=succeeded_count (146 at latest pin 9,826,934); every row block==pin; metadata snapshot id; no fallback.
4. Legacy guards now mandatory: Processor no _schedule_next_collection; Discovery no collector
   schedules; legacy Collector/Processor events legacy_path_disabled before budget.
5. After publication: compatibility raw views exist in snapshot-raw AND raw date paths; if no
   full snapshot by cutoff alert (PipelineLivenessFindings).
6. If mode=on is set after that day's shadow attach: full snapshot waits for the next UTC date
   (FULL_DAY remains shadow; no full on this date). This is explicitly allowed but a lost day;
   the test test_cutover_after_shadow_attach_waits_next_utc_date covers it.

### 11.5 Rollback / cancel (addressing I-14)

- Cancel before cutover (shadow): set mode=off. Shadow branch writes stop; legacy path untouched.
  Pointer never moved. No cleanup needed.
- Rollback after cutover, no deploy: set mode=off, on_since=null, force_legacy_reseed=true.
  1. Worker/Processor snapshot branches read valid mode=off -> ack no-op BEFORE budget/chain;
     in-flight snapshot work stops.
  2. Next Discovery (<=1 h) sees flag: for every active netuid it gets/deletes any existing
     tao-subnet-<netuid> schedule (ignore not-found), then creates a fresh one with now+0..60 s
     jitter, target=collector ARN, input {"netuid":n}, retry 0. A conflict is handled by
     delete/recreate; flag is cleared only after all active netuids have a schedule. Legacy
     Processor resumes its next-day schedule. Existing schedule times are corrected by recreate.
  3. Legacy Finalizer resumes date-path read. Compatibility views (6.4 step 7) include raw date
     paths for all five families plus derived/rankings/briefings, so previous-day and 30-day
     legacy inputs exist. No data/code deleted.
  4. Monitoring: Discovery publishes PipelineLivenessFindings from legacy ActiveSchedules <50 in
     off mode; the same alarm (tao-pipeline-liveness) already replaced schedules-low at dark
     deploy, so no deploy is needed to restore detection (old alarm not separately restored).
  5. Queue redrive policies were never removed (unchanged); Processor queue visibility stays 900s;
     collection queue 120 s. Identity.
  6. In-flight snapshots stay in ledger/index unadvanced (no publication because mode off); on
     re-enable controller may resume them before deadline or they seal PARTIAL; not deleted.
  7. Tests cover end-to-end rollback/flag toggles (monitoring, compat raw, queue policy,
     in-flight gates, reseed conflicts).
- No deletion: snapshot objects, ledger rows, old date paths or code remain on any rollback.

---

## 12. Observability, operations and definition of done

- Structured logs per transition: snapshot_id, netuid, from, to, collect_attempts,
  process_attempts, outcome, error_code, duration_ms. Existing logger namespace tao-pipeline.
- Read-only operator queries: Query SNAPSHOT#<id> (META + WORK rows); manifest/validation/
  publication_inputs S3 keys; SNAPSHOT_POINTER|CURRENT; SNAPSHOT_CANDIDATE|LATEST;
  SNAPSHOT_CONTROL|HEARTBEAT; data/snapshot_status.json. Answers current id/block/age, missing
  netuids, failure source/attempts.
- Alarms: 10 cap, see 8.3: Discovery-published PipelineLivenessFindings (incl first cutover/no
  pointer, heartbeat, age, stuck, legacy schedules in off), ConformanceFindings, the consolidated
  tao-dlq-not-empty alarm, and an error alarm per Lambda including
  tao-snapshot-controller-errors. No new alarm count: tao-schedules-low was replaced by
  pipeline-liveness and the 2026-12-31 coverage adjustment merges the two DLQ alarms to add the
  controller error alarm, keeping the total at 10.
- Metrics: existing 6 remain published; add PipelineLivenessFindings = 7 custom metrics.
- Runbook: off -> shadow -> on -> rollback (mode + on_since + force_legacy_reseed); no AWS console.
- Definition of done is REQUIREMENTS R13 (1-9): state-machine + fault tests, 375,720 CDK and
  alarms 10, rule retry 0, IAM/schedule-group/lifecycle pass, dry run of complete/partial/
  supersede, expanded shadow + dry run, rollback, unchanged scoring, live measurement gate passed.
