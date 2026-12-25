# Realized Emission, Current Incentive Burn, and Ranking Safety: Design (Revision 2)

**Date:** 2026-12-24. Companion to `requirements.md` Revision 2. This is a design only; no
production code, tests or docs outside this directory were changed. It replaces the first design
rejected in `output/phase2-spec-review-2026-12-24.md`.

## 0. What this phase implements (and what it does NOT)

| Order | Item | Files (new in bold) | Note |
|---|---|---|---|
| 1 | R4 ranking size guard | **`lambda/src/state/item_size.py`**, `lambda/src/state/state_manager.py:530-537`, tests | lands before any new ranking field |
| 2 | R1 local study | **`scripts/realized_emission_study.py`**, **`lambda/src/processor/realized_emission.py`**, **`tests/fixtures/realized_emission_golden.json`**, tests | local read-only only; NO production wiring |
| 3 | R2 Incentive Burn = `MinerBurned` | `scripts/protocol_snapshot.py`, `lambda/src/subnet_collector/handler.py`, `lambda/src/processor/handler.py`, `lambda/src/finalizer/handler.py`, `lambda/src/chain_values.py`, tests | changes the score definition (product sign-off); the only new Collector read, in the existing gather, with the R2.7 SN62 timing gate |
| 4 | R5 Taostats automation | **`scripts/validate_taostats.py`**, **`tests/fixtures/taostats-validation-2026-12-24.json`**, **`tests/unit/test_taostats_validation.py`** | local script; no network in tests |
| 5 | docs | `kb/protocol-snapshot.md`, `kb/metrics-reference.md` (generated), `.kiro/steering/handoff.md` | same change |

NOT in this phase: any Collector payout-map read, any realized-emission raw artifact, any
Processor or `compute_alpha_apr` caller change. That is R3 and it is DEFERRED (see Appendix A of
requirements.md and section 6 here). No Lambda, table, schedule, alarm, EventBridge rule, cap or
timeout change.

## 1. R1: realized-emission study and reusable measurement (local only)

### 1.1 Module surface: `lambda/src/processor/realized_emission.py`

Pure functions and small dataclasses, no I/O. Enough structure that both the study script and the
tests can use it:

~~~python
@dataclass(frozen=True)
class SampleAnchor:
    netuid: int; block_number: int; block_hash: str; block_timestamp: str; spec_version: int

@dataclass
class Sample:
    anchor: SampleAnchor
    source_blocks: dict[str, int]   # e.g. {'metagraph': N, 'weights': N, 'payout': N, 'take': N}
    epoch_index: int | None; epoch_block: int | None
    previous_epoch_block: int | None; epoch_spacing: int | None
    tempo: int; epoch_consensus: str
    mechanism_count: int; mechanism_emission_split: list[int] | None
    observation: dict               # see 1.2 below
    status: Literal['measured', 'incomplete', 'not_eligible']
    reasons: list[dict[str, str]]   # [{'code': 'take_equals_1', 'detail': 'hotkey ...'}]
    missing_fields: list[str]
~~~

Functions:
~~~text
classify_roles(neurons, owner_hotkey) -> dict
   # disjoint partition validators_only / miners_only / dual_role / other;
   # owner_neuron as a separate boolean overlap set; earning_miners separate (canonical)
metagraph_observation(neurons, owner_hotkey) -> dict
   # T_E, sum_I, sum_D, role counts/E sums, naive_share, score_split_share,
   # owner_uid, owner_incentive_diagnostic
read_take(Delegates_value | None) -> float
   # value / 65535; None -> 11796 / 65535 = 0.18 (DefaultDelegateTake, ValueQuery)
realized_alpha_dividends(alpha_rao_by_hotkey, root_rao_by_hotkey, take_by_hotkey,
                         weights, T_E, tempo, epoch_spacing=None) -> dict
   # A_obs,R_obs,A_gross,R_gross,V_gross,S_epoch,tempo_check,r_alpha,r_alpha_emission,
   # reroute_abs,reroute_share_of_miner_slot,root_gap,effective_take,checks,reasons
summarize_subnet(samples) -> dict
   # status, median r_alpha/r_alpha_emission, spread, reason codes, epoch indices, dates
~~~

`classify_roles` MUST match the Processor's existing canonical earning_miner rule
(`handler.py:281-292`, `metrics.py:1584-1589`) for `earning_miners`; the disjoint partition is an
additional reporting structure (validators_only = D>0 & I==0; miners_only = I>0 & D==0;
dual_role = both; other = rest; owner_neuron = hotkey == owner, a boolean flag). A property test
asserts the four sets partition all n UIDs.

### 1.2 Formulas (copy into docstrings; they feed the metrics reference)

Same-block quantities: E_i, I_i, D_i, AS_i; weights V = shares.validator, M = shares.miner,
root = actual_shares.root, s_alpha_weight = actual_shares.validator; payout maps A_obs[h],
R_obs[h] in RAO; take t_h from `Delegates[h] / 65535` (missing -> 0.18).

~~~text
T_E               = sum_i E_i
S_epoch           = T_E / (V + M)                  # consistency: equals tempo in checked data
naive_share       = sum_{D_i>0} E_i / T_E           # DIAGNOSTIC ONLY
score_split_share = sum_i E_i*D_i/(I_i+D_i) / T_E   # DIAGNOSTIC ONLY
A_obs             = sum_h alpha_map[h] / 1e9
R_obs             = sum_h root_map[h]  / 1e9
t_h               = Delegates[h] / 65535,  missing -> 11796/65535 = 0.18
A_gross           = sum_h A_obs[h] / (1 - t_h)      # skip and flag t_h == 1
R_gross           = sum_h R_obs[h] / (1 - t_h)
V_gross           = A_gross + R_gross
r_alpha           = A_gross / V_gross               # share OF VALIDATOR POOL, pre-take gross
r_alpha_emission  = A_gross / S_epoch               # share OF SUBNET EMISSION
reroute_abs       = A_gross - s_alpha_weight*S_epoch
reroute_share_of_miner_slot = reroute_abs / (M*S_epoch)
reroute_claim:    reroute_abs / S_epoch > max(0.05*s_alpha_weight, 0.005)
root_gap          = R_gross - root*S_epoch
effective_take    = 1 - A_obs/A_gross               # future R3 only
~~~

Any denominator <= 0 gives None (never 0.0). Amounts are alpha per epoch. `r_alpha` is PRE-TAKE
gross (the maps are post-take; gross-up with 1-t_h is the inversion). `S_epoch == tempo` is an
identity check of T_E=(V+M)*tempo, not an independent cadence measurement: also record the
`epoch_index`, `epoch_block`, previous epoch block and spacing. Annualise with 7200/tempo only when
the observed spacing is within 10% of tempo, else flag `irregular_epoch_spacing` (v602 has
MaxEpochsPerBlock deferrals and PendingEpochAt).

### 1.3 Data sources (per sample, one block hash)

| Quantity | Source at the pinned block | Notes |
|---|---|---|
| anchor | chain_getBlockHash, state_getStorage Timestamp.Now, state_getRuntimeVersion | record number/hash/timestamp/spec |
| E, I, D, AS, hotkeys | `AsyncSubtensor.metagraph(netuid, block=N)` (SDK 10.5 has `block`) or storage at the hash | E is combined, NOT a payout |
| owner hotkey | `mg.owner_hotkey` + `mg.hotkeys.index(owner)` from the same metagraph info call | no extra RPC; absent owner -> owner_uid null and status |
| epoch identity | `SubnetEpochIndex[netuid]`, `LastEpochBlock[netuid]` | distinct epoch index required; record spacing |
| tempo | `Tempo[netuid]` at the same hash | |
| weights | `get_subnet_emission_weights_v2(netuid)` at the same hash, decode with `chain_values.decode_emission_weights_v2` | check sum(shares)+gamma == 1 |
| A_obs, R_obs | `AlphaDividendsPerSubnet[netuid][hotkey]`, `RootAlphaDividendsPerSubnet[netuid][hotkey]` query_map(block_hash=hash) | root map has no metagraph API; query directly |
| take_h | `Delegates[hotkey]` at the same hash for EVERY hotkey in either map; missing -> 0.18 | do NOT use the current-head Collector delegate_take (only permits with D>0) |
| consensus / mechanisms | `SubnetEpochConsensus[netuid]`; `MechanismCountCurrent`, `MechanismEmissionSplit` | record; multi-mechanism stratified |
| gate state | `gate_state` from the same snapshot | flow gate must be false |

### 1.4 Study script: `scripts/realized_emission_study.py`

~~~text
python scripts/realized_emission_study.py \
  --snapshot output/protocol-snapshot.json \
  --netuids 51,8,44,3,120,135,114,68,92,116,84,26,113,97,130,141,82,99,131,36,1,64,95,35,104 \
  --samples 3 --out output/realized-emission-2026-12-24.json
python scripts/realized_emission_study.py --fixture tests/fixtures/realized_emission_golden.json \
  --no-network --out /tmp/replay.json
~~~

Per sample: pick a block N; get its hash; read the metagraph at N; read owner, weights, tempo,
epoch index, consensus, mechanisms at that hash; read both payout maps and Delegates for their
hotkeys at that hash; compute 1.2; append. Mark `incomplete` with reasons/missing_fields on any
read or shape failure (never zero-fill). Default sampling: use block 9793581 (if archive), then the
latest at least 3 distinct EPOCH INDICES (not just blocks) on >= 2 UTC dates; inspect
SubnetEpochIndex for the candidate blocks and discard same-epoch candidates rather than counting
them. The artifact records the selected blocks and epoch_indices.

Aggregation: `summarize_subnet` uses medians and spread for the VERDICT only. Any production
value (future R3) must be a single same-block tuple: never multiply median r_alpha by another
sample's V_gross. The study status per subnet is `measured | inconclusive | not_eligible` with
`reasons` and `missing_fields`. Overall verdict conclusive only when >= 95% of the 60 non-default
subnets are `measured` and the sign of reroute is stable.

Artifact top level: schema_version, generated_at, rpc_url, snapshot, population, samples,
per_subnet, verdict {conclusive, measured_count, inconclusive_netuids, reroute_confirmed, reasons},
sources (field -> source string).

### 1.5 Golden fixture and tests

`tests/fixtures/realized_emission_golden.json` is written once from a real pinned sample (the
script writes it): per-neuron arrays, payout maps, weights, takes, block hash, expected derived
values. Tests:

- `tests/unit/test_realized_emission.py`: SN3 naive ~0.77 vs A_obs=0, r_alpha=0; SN51 measured
  values; SN44 dual-role; SN1 owner overlap; zero emission -> None; all-D-zero; take==1 skip;
  absent Delegates -> 0.18 test; multi-mechanism (120); Null vs Yuma; epoch spacing irregular -> no
  annualisation; missing field -> incomplete with reason.
- `tests/properties/test_realized_emission_properties.py`: disjoint partition sums to n; shares in
  [0,1]; r_alpha = A_gross/V_gross; no division by zero; monotone gross; conservation with all
  buckets.
- golden: exact fixture values; the naive diagnostic is NOT the returned realized value.
- a test pins the full payout map sum (SN51: 51 entries, 82.2107 alpha) and asserts the
  incomplete `mg.alpha_dividends_per_hotkey` (10 entries, 58.0556 alpha, 41 entries missing,
  24.155 alpha, 29.4%) is NOT accepted as a substitute.

### 1.6 Pilot probe table (evidence only, not a fixture)

Read-only SDK probe 2026-12-24, blocks 9,794,098-99. T=sum(E) alpha per tempo; A_obs/R_obs alpha
per epoch after take:

| SN | consensus | T | naive | V | root | alpha weight | A_obs | R_obs |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 3 | Null | 109.41 | 0.7729 | 0.0539 | 0.0539 | 0 | 0 | 17.69 |
| 44 | Yuma | 216.0 | 0.5000 | 0.44 | 0.0547 | 0.3853 | 129.38 | 17.84 |
| 51 | Yuma | 327.6 | 0.5000 | 0.31 | 0.0551 | 0.2549 | 82.21 | 18.03 |
| 120 | Null | 126.0 | 0.7526 | 0.10 | 0.0704 | 0.0296 | 10.20 | 23.03 |
| 135 | Null | 295.2 | 1.0000 | 0.41 | 0.3409 | 0.0691 | 21.43 | 111.82 |
| 114 | Yuma | 295.2 | 0.5000 | 0.105 | 0.1036 | 0.0014 | 0.46 | 33.98 |
| 8 | Yuma | 360.0 | 0.5000 | 0.50 | 0.0541 | 0.4459 | 156.76 | 17.64 |
| 1 | Yuma | 81.18 | 0.5000 | 0.41 | 0.0556 | 0.3544 | 31.85 | 5.02 |

SN3 is the counterexample to the old 70.6% claim; SN135's naive 1.0 vs 0.5 across blocks is why
distinct-epoch samples are required. `A_obs` is after-take, so it is below
`s_alpha_weight*S_epoch` by the delegate take (this is why gross-up with t_h is needed).

## 2. R2: current Incentive Burn = MinerBurned

### 2.1 Definition and why the old one was wrong

`MinerBurned` is `StorageMap<Identity, NetUid, U96F32>` (v602 `lib.rs:3139-3140`), decoded as
`bits / 2**32` (32 fractional bits). `run_coinbase.rs:843-852` sets it to
`withheld_incentive / total_incentive`; `withheld_incentive` counts every hotkey from
`get_owner_hotkeys()` (`run_coinbase.rs:700-730`): every hotkey owned by the owner coldkey plus
`SubnetOwnerHotkey`. It comes from the aggregated incentive map, so mechanism splits are included.

The old `Incentive[netuid][owner_uid] / 65535` is a DIFFERENT quantity, the owner UID's incentive:
SN44 owner I = 1.0 but MinerBurned = 0.0 and Taostats 0.00%; SN120 owner I = 0.0 but MinerBurned
= 0.0008129459 and Taostats 0.0008117180. The old public SN44 `incentive_burn=1.0` was not a
stale MinerBurned; it was the wrong quantity. `owner_incentive_diagnostic` remains as a separately
named, non-scoring field; the Uids lookup is correct only for that diagnostic.

`emission_weights.shares.burn` / `actual_shares.burn` is a third quantity (the weight burn slot;
SN1 = 0). Docs must name all three.

### 2.2 Snapshot (`scripts/protocol_snapshot.py`)

Per-subnet, same pinned block:
~~~json
"incentive_burn": {"burn_share": 0.5696899861, "bits": 2446799859,
                  "source_block_number": 9794193, "status": "measured"},
"owner_incentive_diagnostic": {"incentive": 0.5696803331, "owner_uid": 248,
                             "owner_hotkey": "5HCF...", "source_block_number": 9794193}
~~~

Read `MinerBurned[netuid]` via state_getStorage at the pinned hash; decode U96F32 bits, divide by
2**32, round 4 dp for `burn_share` (keep `bits` unrounded). Add to `sources` and the summary.
No owner UID is needed for the burn. The owner diagnostic reads `SubnetOwnerHotkey`, the `Uids`
double map (Identity netuid + Blake2_128Concat AccountId -> u16) and `Incentive[netuid]` (main
mechanism index = netuid); if the owner is absent, status is null, never 0.

### 2.3 Derivative / collector / ranking wiring

- `chain_values.py`: add `decode_miner_burned(value) -> (bits, share)` for the scale_info object
  (`value.bits`; bits are an int up to 2**96). Add a unit test for 4294967296 -> 1.0, 0 -> 0.0.
- Collector (`subnet_collector/handler.py`): add the `MinerBurned[netuid]` read (and its
  `get_block_hash`) inside the EXISTING `_collect_protocol_fields` asyncio.gather round, concurrent
  with the existing protocol calls (get_subnet_emission_weights_v2, get_all_credited_flow,
  get_all_emission_gate_info, get_flow_params, get_block_emission), not as a new sequential await
  after metagraph. Add one gather coroutine: resolve the current block hash, query `MinerBurned[
  netuid]` at that hash, and return both. Record the block number as `protocol_block_number`
  (this is NOT the metagraph snapshot block; say so in the field) and store on snapshot metadata:
  `incentive_burn: {burn_share, bits, source_block_number: protocol_block_number, status}`.
  Do not compute the burn from mg.I. Also compute `owner_incentive_diagnostic` = I[owner_uid]
  when the owner hotkey is in mg.hotkeys. Both writes are optional fields; old payloads still work.
- Processor: read the metadata record; derive `derived.incentive_burn.burn_share` from it; add
  `incentive_burn_source: "MinerBurned"`, `incentive_burn_block`, `incentive_burn_status`.
  `_build_derived_output`'s default remains for old payloads. Replace/rename the old
  `compute_incentive_burn(owner_hotkey, neurons)` (owner-I) to prevent misuse; e.g.
  `compute_owner_incentive_diagnostic`. Update `scripts/validate_chain_assumptions.py` (which uses
  the old function) to compare MinerBurned bits/2**32 with the snapshot-derived field.
- Finalizer `_generate_rankings`: `incentive_burn` = data.incentive_burn.burn_share (as now), plus
  `incentive_burn_block`, `incentive_burn_source`, `incentive_burn_status`; `owner_incentive` is
  carried only as a diagnostic if present. The scalar is the only score input; `is_burning` is not.

### 2.4 Validation numbers (must become fixture rows)

| SN | owner I | MinerBurned (bits/2**32) | Taostats Incentive Burn |
|---|---:|---:|---:|
| 1 | 0.5696803331 | 0.5696899861 | 0.5696803235 |
| 43 | 1.0 | 1.0 | 1.0 |
| 44 | 1.0 | 0.0 | 0.00 |
| 95 | 1.0 | 1.0 | 1.0 |
| 120 | 0.0 | 0.0008129459 | 0.0008117180 |

All at block 9,794,193 (reviewer). A live check at a later block confirms the decode: SN1 bits
2405808748 -> 0.560146, SN120 bits 3491576 -> 0.0008129459, SN44 bits 0 -> 0.0, SN43/95
4294967296 -> 1.0. SN1 moved 58.35% (16:12Z) to 56.97% at block 9,794,193: point-in-time, 1.38 pp
of drift, so the burn tolerance cannot be a fixed 0.05 pp across blocks.

Negative tests MUST show the old owner-I formula gives 1.0 for SN44 and 0.0 for SN120 (both wrong
against Taostats/MinerBurned). Tests also assert `MinerBurned`, owner I, and `shares.burn` are
three distinct fields (SN1: 0.5697, 0.5697, 0); SN44: 0.0, 1.0, 0.206.

### 2.5 Score/order consequence (product sign-off required)

`compute_attractiveness_score` multiplies by `1 - max(self_mining_risk, incentive_burn)`
(`metrics.py:1391-1401`), so replacing the definition DELIBERATELY changes `attractiveness_score`
and the ranking order for subnets where owner-I != MinerBurned (e.g. SN44, SN120). The change
needs: (a) explicit product sign-off, (b) a before/after ranking diff from a revalidation run,
(c) a regression test that only the `incentive_burn` input changed the score (all other components
identical). `net_tao_yield`, `real_apy_percent`, density, reward model and gini do not change
from R2. Do not repeat the first draft's claim that scores/order are unaffected; they are not.

### 2.6 Timing acceptance for the MinerBurned read (R2.7, mandatory before deploy)

This is the only Collector I/O added by this phase. Put the block hash + MinerBurned call inside
the existing `_collect_protocol_fields` asyncio.gather round (concurrent with the current protocol
calls). Measure at least one REAL Collector invocation for SN62 and one normal subnet with the new
code: record CloudWatch duration, max memory and completion. Both must finish below the unchanged
30 s / 1024 MB with the measured margin recorded (report SN62 separately). If that cannot be
shown, do not ship the Collector read: use `protocol_snapshot.py` only and do not change scoring.
No timeout or memory cap change. Reviewer's non-Lambda timing (warning, not acceptance): cold
`get_block_hash` + MinerBurned 1.69 s; warm MinerBurned 0.18-0.19 s; get_block_hash about 0.2 s when
not cached.

## 3. R4: RANKING|LATEST item-size guard

### 3.1 Correct AWS accounting (the first draft was wrong)

AWS docs (CapacityUnitCalculations): a List or Map attribute is
`name bytes + 3 bytes container (once) + sum(element sizes) + 1 byte per element`; a Map's element
sizes include the key name. It is NOT 3 bytes per map entry. Number is
`ceil(significant digits / 2) + 1`; string = UTF-8 bytes; boolean/null = 1. Significant digits =
`len(Decimal(str(v)).normalize().as_tuple().digits)`. Zero is ONE significant digit: its size is
ceil(1/2)+1 = 2, not 1. (Revision 2 special-cased zero to 1 byte and got 328,743; the reproducible
total is 330,902. Do not reintroduce that special case.) Measure the final post-`_float_to_decimal`
object after trim metadata.

Reference formula:
~~~text
def item_size(item):
  return sum(len(k.encode()) + value_size(v) for k,v in item.items())
def value_size(v):
  dict: 3 + sum(len(k.encode()) + value_size(x) + 1 for k,x in v.items())
  list: 3 + sum(value_size(x) + 1 for x in v)
  str: len(v.encode()); bool/None: 1; number: ceil(len(significant_digits)/2) + 1
~~~

### 3.2 Thresholds and refusal (no undefined band)

`DDB_MAX_ITEM_BYTES = 409,600`; `RANKING_SOFT_LIMIT_BYTES = 368,640` (90%). The write is allowed
ONLY if the final measured item is <= 368,640. If trimming cannot get under SOFT, RAISE
`RankingItemTooLarge` before `put_item` (old item stays). Never write in the soft..hard band:
409,600 is the AWS ceiling (and number sizes are approximate), 368,640 is the enforcement boundary.

### 3.3 Algorithm (pure `prepare_ranking_item`, one writer)

`StateManager.store_ranking` builds the item, `deepcopy`s it, calls the pure function, measures
the FINAL item, and only then calls put_item. The input `rankings` list and the S3
`derived/rankings/<date>.json` must remain byte-for-byte unchanged (deep copy; test). Do NOT trim
in `_generate_rankings`.

~~~text
out = deepcopy(item)
if item_size(out) <= SOFT: return out (NO new fields, same schema)
for step in [gate_state_hoist, drop emission_gate_info, drop credited_flow, drop emission_weights,
             drop concentration_risk, drop price_volatility_7d, drop trend_direction,
             drop price_trend_7d]:   # no self_mining_risk detail field exists
    apply step only if it actually removes something from all affected rows
    add metadata (only after first trim) and recompute size
    if size <= SOFT: return out
raise RankingItemTooLarge(size)  # no put_item
~~~

- Step 1 hoist: only if ALL rows have equal `gate_state` by VALUE EQUALITY (`==`, not identity);
  move one copy to top-level `gate_state_shared`, delete per-row copies. If any row lacks or
  differs, do not hoist (no partial hoist).
- Metadata exists ONLY when a trim happened: `ranking_size_bytes` (final size INCLUDING metadata),
  `ranking_trimmed_fields` (list of applied step ids, e.g. ["gate_state_hoisted",
  "emission_gate_info"]), `ranking_detail` = the exact S3 key = `_storage.get_date_path(
  "derived/rankings", date)` (same as finalizer handler.py:96-98). Recompute the size after adding
  metadata, fixed-point for the digits of ranking_size_bytes. On an untrimmed write NO metadata is
  added (schema unchanged).
- Fixed field order: never drop netuid, attractiveness_score, real_apy_percent,
  alpha_apr_gross_percent, net_tao_yield, incentive_burn, net_tao_flow_ema, emission_trend,
  pool_tao_liquidity, earning_miners_count, reward_model, gini_coefficient, competitive_density,
  alpha_price, root_proportion, days_to_recoup, thirty_day_projection, registration_cost_tao,
  self_mining_risk (the numeric field).
- `ranking_detail` only when trimmed. Exact field names are normative: `ranking_size_bytes`,
  `ranking_trimmed_fields`, `ranking_detail`, `gate_state_shared`.

### 3.4 Committed fixture and corrected numbers

`fixtures/ranking-item-representative.json` in this directory is the exact representative item:
142 rows built from the live ranking list plus the protocol snapshot blobs (netuid 0 excluded;
snapshot has 1..143). With the corrected accounting it is **330,902 bytes (323.1 KiB)**, 78,698
bytes under 409,600, 37,738 under SOFT. Contributions: gate_state copies 99.3 KiB, emission_weights
59.8, emission_gate_info 52.3, credited_flow 29.6, base 82.2. A provenance file records the build,
the snapshot hash and the fact that the first draft's 335.5 / 347.4 KB numbers used the wrong
(overcount) formula and are superseded. Tests MUST use this fixture, not output/ (gitignored).

### 3.5 Tests

`tests/unit/test_ranking_item_size.py`: estimator units (documented examples); exact size of the
fixture; boundary at soft-1/soft/soft+1 (with metadata); after each ladder step; deep copy leaves
input and captured S3 payload unchanged; hoist equal / mixed / missing; no partial hoist;
untrimmed path has no metadata; refusal raises before put_item (mock) after the full ladder;
property monotone in appended rows; fixed-point of ranking_size_bytes.

## 4. R5: Taostats external-validation automation

### 4.1 Script, fixture, no network in tests

`scripts/validate_taostats.py` (stdlib: urllib, json, re, argparse, datetime). CLI:
~~~text
python scripts/validate_taostats.py --snapshot output/protocol-snapshot.json \
  --netuids 1,3,4,9,35,43,44,95,120 --out output/taostats-validation-2026-12-24.json [--strict]
python scripts/validate_taostats.py --offline tests/fixtures/taostats-validation-2026-12-24.json
~~~
The committed fixture is a distilled copy of the 9 old rows plus SN120; tests run the same
comparison on it with no internet (`--offline` asserts it). Live mode fetches pages one at a time,
>= 2 s apart; it is never run in CI.

### 4.2 Exact provider payload paths (Next.js RSC, `self.__next_f` chunks)

- emitted query `queryKey == ["emissionShares", <netuid>]` -> `.state.data` strings
  `owner_share, miner_share, validator_share, validator_root_share, validator_alpha_share,
  recycle_share, burn_share, gamma_share`; `.state.dataUpdatedAt` (ms) is the provider time;
- emitted query `queryKey == ["dtaoSubnetPools", {"netuid": <netuid>}]` ->
  `.state.data.items[0].incentive_burn` (string, = MinerBurned);
- rendered HTML cards: `Tao Emission Total`, `Tao Emission Total %`, `Incentive Burn`,
  `eTao Split` (2 dp), parsed by an anchored label + normalized text extractor;
- page latest block number/timestamp from the payload when present (`latestBlock` query).
- missing field -> WARN `provider_shape_changed`, never PASS; missing snapshot field -> FAIL.

### 4.3 Drift & severity (fixes the 1e-9/360-block inconsistency)

FAIL is possible only when aligned: block_delta == 0 AND the block hash agrees, or the snapshot
state was re-read at the provider's referenced block. Taostats usually gives a block number and
time but no hash. Normative no-hash path: at block_delta == 0 call chain_getBlockHash(provider
block number), re-read the snapshot fields there (weights/shares, final_weight,
subnet_emission_enabled, incentive_burn) with the block-pinned readers, compare those to the
provider, and record the RPC hash as the alignment hash plus `provider_hash: null`. The re-read
makes the alignment delta 0 so FAIL is allowed. If the RPC cannot serve the block: WARN/SKIP, not
FAIL. When the provider exposes a hash, record both and require equality; if the numbers are the
same, also confirm chain_getBlockHash equals the snapshot hash (mismatch WARN, fork/height). At
delta 0 exact share checks (1e-6 abs) and root/alpha checks are FAIL. If block_delta != 0, every numeric comparison is WARN or SKIP and the
delta is recorded (blocks, minutes); there is NO 360-block or 57-minute hard window. Snapshot
structural invariant failures are always FAIL: shares sum != 1, actual_shares sum, root !=
min(V, baseline), final_weight sum, value outside [0,1]. Missing snapshot field FAIL. Missing
provider field WARN. Provider unreachable WARN. A gate-state change (flow_gate_enabled true or
price_gate_enabled false) is a separate ABORT, not a data mismatch: it stops any re-ranking work.
Exit codes: 0 pass (warnings optional), 1 any FAIL, 2 ABORT; --strict makes WARN non-zero. The
report lists every check with status and counts.

### 4.4 Provisional tolerances (no hard limit from one timestamp)

The 16:12Z sample is one timestamp on nine subnets. The first draft's constants (2.5e-5 root/alpha
at 99 blocks, 1% Tao Emission, 0.05 pp burn) were overfit; SN1 moved 1.38 pp over 513 blocks.
Until the script records >= 3 timestamps on >= 2 dates and prints observed maxima, every numeric
tolerance mismatch is WARN. Only block-aligned exact/structural checks are FAIL. After that
evidence is committed, a separate change may promote specific tolerances (still block-delta-0
anchored for FAIL). Post-calibration the drift comparisons stay WARN.

### 4.5 Mapping list (unchanged in substance)

`emissionShares.*` -> snapshot `actual_shares.owner/miner/validator`, `shares.validator/burn`,
`gamma_share`, root/alpha; eTao Split 2 dp -> rounded snapshot actual_shares;
`final_weight * block_emission_tao * 7200` -> Tao Emission Total (provisional 1% tolerance);
`final_weight*100` -> Tao Emission Total % (2 dp); `subnet_emission_enabled` -> provider flag;
new `incentive_burn` (MinerBurned) -> provider Incentive Burn. NOT mapped: Taostats Root
Proportion (root_prop parameter, not paid root) and Emissions/Day (alpha-side, non-zero for
disabled subnets); warning/SKIP. `dtaoSubnetPools.incentive_burn` is MinerBurned, not owner I.

### 4.6 Negative tests

delta-0 mutated share -> FAIL; delta-0 flipped emission-enabled -> FAIL; missing provider field ->
WARN provider_shape_changed; unreachable -> WARN; delta>0 -> WARN no FAILs; gate flip -> ABORT;
deleted snapshot field -> FAIL; disabled subnet's non-zero Emissions/Day does not fail; missing
SN120 discriminator fails the old owner-I mapping; tests assert no network.

## 5. R6: tests, live checks, docs, cost, rollback

### 5.1 Test inventory (new)

`tests/unit/test_realized_emission.py`; `tests/properties/test_realized_emission_properties.py`;
`tests/unit/test_ranking_item_size.py`; `tests/unit/test_taostats_validation.py`;
`tests/unit/test_incentive_burn_miner_burned.py`; additions to `tests/unit/test_golden_chain.py`
(new MinerBurned golden rows only; old owner-I burn expectations are updated because the
definition changed). All 478 existing tests pass.

### 5.2 Live read-only commands (human, internet only)

~~~text
python scripts/realized_emission_study.py --snapshot output/protocol-snapshot.json \
  --netuids 51,44,3,120,135,114,8,1,64,95 --samples 3 --out output/realized-emission-2026-12-24.json
python scripts/validate_taostats.py --snapshot output/protocol-snapshot.json --strict
python scripts/protocol_snapshot.py --output output/protocol-snapshot.json
python scripts/validate_chain_assumptions.py      # updated to MinerBurned
~~~

There is no `validate_all_metrics` realized-APR update in this phase (R3 deferred).

### 5.3 Docs (same change)

`kb/protocol-snapshot.md`: `MinerBurned` definition, owner-I diagnostic, weight burn slot,
`r_alpha` definition, corrected size thresholds 330,902/368,640/409,600; delete the old owner-I
burn claim. Regenerate `kb/metrics-reference.md`. Update `.kiro/steering/handoff.md` defect #0 and
the score/order change note. `kb/protocol-snapshot.md` must no longer say Incentive Burn is the
owner-hotkey incentive.

### 5.4 Cost / rollback

No new Lambda, table, schedule, alarm, event rule. No cap/timeout change. Ceiling stays 351,900
GB-s per 30 days vs 400,000 free tier; 10 alarms; $1. R3 is not part of this phase: do NOT add
payout-map reads to the Collector. Rollback: one deploy (R1/R5 local only, R2 additive fields,
R4 a guard on the DynamoDB copy only); no migration. New fields optional; old payloads exact.

## 6. Deferred R3 (summary; requirements Appendix A is normative)

No implementation in this phase: no Collector payout map read, no raw artifact, no Processor
wiring, no compute_alpha_apr caller, no golden test. A future R3 needs the quantitative timing gate
(SN62 + sample, p95 <= 24 s of 30 s, memory margin, same-block checks pass) before anything;
`mg.alpha_dividends_per_hotkey` is INCOMPLETE (SN51: 10 of 51 entries, 58.0556 vs 82.2107 alpha,
29.4% missing) and only the full query_map sums are valid. The future formula contract is
`validator_emission_daily = V_gross * 7200/tempo` and `validator_alpha_share = r_alpha = A_gross /
V_gross` (pre-take gross), `effective_take = 1 - A_obs/A_gross`, all from ONE same-block tuple;
never `validator_alpha_share_of_slot`, never `1 - root_proportion`, never `r_alpha_emission` with
`V_gross`. Golden examples must be full tuples; the first draft's share-ratio-only table is
invalid and is kept only as the numerator-level pilot in requirements 1.2/Appendix A. The old
wiring text from design 3.2 (collector raw artifact) is deleted.
