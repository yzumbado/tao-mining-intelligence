# Realized Emission, Current Incentive Burn, and Ranking Safety: Requirements (Revision 2)

**Date:** 2026-12-24. **Revision 2** supersedes the first draft, which the independent reviewer
rejected (`output/phase2-spec-review-2026-12-24.md`). This directory is a specification only: no
production code, tests, docs outside this directory, or git state were changed.

## 0. Scope of the phase (read this first)

This phase implements exactly four work items. All are local/spec-first; no new Lambda, table,
schedule, alarm or EventBridge rule. No cap or timeout is changed.

| ID | In this phase? | Deliverable |
|---|---|---|
| **R1** | YES, local read-only study only | `scripts/realized_emission_study.py` + pure helper; study artifact and golden fixture; NO production data path |
| **R2** | YES | current Incentive Burn = on-chain `MinerBurned[netuid]` in the pinned protocol snapshot, derived metrics and ranking row |
| **R3** | **DEFERRED, NOT AUTHORIZED** | the APR/ranking rewire is in Appendix A only; no Collector payout reads, no raw artifact, no Processor wiring |
| **R4** | YES, before any new ranking field | DynamoDB `RANKING|LATEST` item-size guard (AWS-accurate), thresholds, trim ladder, fixture |
| **R5** | YES, local script + offline fixture | reproducible Taostats external-validation script and tests |
| **R6** | YES | offline tests, live read-only commands, docs, cost check, rollback |

R3 MUST NOT be implemented from this revision. Its old wiring (Collector payout reads, raw
artifact, Processor alpha-APR call) is removed from the implementation contract. It stays in
Appendix A as a future, gated design.

## 1. Source-of-truth evidence

All paths are relative to the repository root; line numbers are from the 2026-12-24 working tree.

| Fact | Evidence |
|---|---|
| Snapshot anchor: block 9,793,581, hash 0x2e4ffd3d77ed6e4cf6533288d62c18332f8401576dfc046e15bdc26ede2c4b64, 2026-12-24T15:50:24Z, specVersion 602, 143 subnets, 60 non-default weights, 139 gate rows, 2 root-capped (3, 66), emission-disabled 35/95/104 | `output/protocol-snapshot.json`; `output/protocol-decision-2026-12-24.md:13-21` |
| Weight order [burn, recycle, owner, validator, miner] over (2^64 - 1); gamma separate; `actual_shares` is weight-derived, not a payment | `kb/protocol-snapshot.md:107-147`; `lambda/src/chain_values.py:134-238` |
| Gate state flow gate false, price gate true; bar 0.005616106749907483, rank 48, exponent 3; block emission 0.5 TAO/block | `output/protocol-decision-2026-12-24.md:18-19` |
| Taostats sample at 16:12Z (99 blocks after snapshot): owner/miner/validator-slot/burn/gamma exact; root/validator-alpha differ <= 2.21e-5; Tao Emission Total = final_weight x 3,600 TAO/day within 0.19% | `output/protocol-decision-2026-12-24.md:24-52`; `output/protocol-external-validation-2026-12-24.json` |
| **Incentive Burn is on-chain `MinerBurned[netuid]`, a U96F32, bits / 2^32 NOT the owner UID's incentive.** v602 sets it to withheld_incentive / total_incentive; withheld includes all `get_owner_hotkeys()` (owner-coldkey hotkeys plus SubnetOwnerHotkey), from the aggregated incentive map (so mechanism splits are included) | reviewer report B1; v602 `pallets/subtensor/src/lib.rs:3139-3140`, `coinbase/run_coinbase.rs:843-852,700-730` |
| Same-block probe block 9,794,193: SN44 owner I = 1.0 but MinerBurned = 0.0 (Taostats 0.00%); SN120 owner I = 0.0 but MinerBurned = 0.0008129459 (Taostats 0.0008117180); SN1 0.5696899861 vs Taostats 0.5696803235; SN43 1.0; SN95 1.0 | reviewer report B1; live `MinerBurned` query: bits 2405808748/2^32 = 0.560146 at the later block 9,794,2xx |
| SN1 Incentive Burn moved from 58.35% at 16:12Z to 56.97% at block 9,794,193 (about 513 blocks, 1.38 pp). A 0.05 pp tolerance cannot be a hard rule | reviewer report I4 |
| The old public ranking `incentive_burn` for SN44 was 1.0 (owner I), not a stale reading of the same quantity. The old field used the wrong definition | reviewer report B1; `lambda/src/processor/metrics.py:1553-1582` |
| `compute_alpha_apr` accepts optional `validator_alpha_share` but the Processor does not pass it; its `validator_emission_daily` means the old sum(E for D>0) | `lambda/src/processor/metrics.py:1215-1283`; `lambda/src/processor/handler.py:181-196` |
| RANKING|LATEST is one item, written only by `StateManager.store_ranking` | `lambda/src/state/state_manager.py:530-537`; `lambda/src/finalizer/handler.py:105-106` |
| **Corrected** DynamoDB accounting (AWS: Map/List = 3 bytes container + 1 byte per element; number = ceil(significant digits/2)+1): 142-row representative fixture = 330,902 bytes (323.1 KiB), 78,698 bytes under 409,600; gate_state copies 99.3 KiB, weights 59.8, gate_info 52.3, flow 29.6, base 82.2. The old 335.5 KB / 347.4 KB figures used an overcount formula and are superseded | `fixtures/ranking-item-representative.json` in this directory; AWS CapacityUnitCalculations.html |
| R3 headroom does not exist: SN62 timed out at 30 s / 1022 MB on 12-23 (`handoff.md:44`); CDK timeout is 30 s; reviewer probe SN51: query_map AlphaDividends 0.56 s + Root 0.54 s = +1.10 s on a 256-UID subnet. `mg.alpha_dividends_per_hotkey` is incomplete: at block 9,794,171 SN51 map sum 82.2107 alpha vs metagraph field 58.0556 alpha (10 of 51 entries, 29.4% missing) | reviewer report B2 |
| 478 tests pass in the local tree | `.kiro/steering/handoff.md:83` |
| Cost ceilings: 351,900 GB-s / 30 days vs 400,000 free tier; 10 alarms; $1 budget | `.kiro/steering/handoff.md:125-144`; `tests/cdk/test_pipeline_stack.py` |

### 1.1 The two wrong definitions the previous draft carried (now fixed)

1. **Incentive Burn was misdefined as `Incentive[netuid][owner_uid] / 65535`.** That is the owner
   UID's incentive, not the emission weight burn slot and not Taostats Incentive Burn. The
   owner-incentive quantity is kept only as a diagnostic (`owner_incentive_diagnostic`). The
   definition is `MinerBurned[netuid].bits / 2**32` at the snapshot block (section 2.5, R2).
2. **`sum(E for D>0)/sum(E)` is not a realized validator-alpha share.** The first draft's rejection
   is kept: metagraph E is combined for Yuma consensus and budget-apportioned for Null; D>0
   includes dual-role validators. The registered paid amounts are the two dividend maps only
   (section 2.4, R1).

### 1.2 The R3 version of the golden-change table was wrong (now source material for Appendix A)

R3 would change the whole numerator, not just a share: legacy numerator is
`total_val_emission * (1 - root_proportion)` where `total_val_emission = sum(E for D>0)` (daily),
and the candidate realized numerator is `A_gross * 7200 / tempo`. A share-ratio comparison gives
changes off by an order of magnitude. Pilot numerator-level numbers (reviewer report B3):

| SN | legacy numerator `naive*T_E*(1-root_prop)` | candidate realized `s_alpha_weight*S_epoch` | ratio |
|---|---:|---:|---:|
| 51 | 141.8 | 91.8 | -35.3% |
| 44 | 93.6 | 138.7 | +48.2% |
| 135 | 49.9 | 24.9 | -50.2% |
| 120 | 78.5 | 10.7 | -86.4% |
| 114 | 110.3 | 0.52 | -99.5% |
| 8 | 156.2 | 160.5 | +2.7% |
| 1 | 35.1 | 35.1 | 0.0% |
| 3 | 73.3 | 0 | -100% |

These are numerator ratios, NOT APR or golden values. No golden test may use them. See Appendix A.

## 2. Normative definitions

### 2.1 Block anchor

**Same snapshot** means every quantity in one row was read at one block number, with the block hash
recorded. The protocol snapshot is pinned; the production Collector is NOT: `source_block_number` is
`mg.block` (`lambda/src/subnet_collector/handler.py:166-176`) while chain-data and protocol fields are
queried at later heads. A realised sample MUST record the block for every source and be rejected
(status `incomplete`) if weights, metagraph, owner hotkey and payout maps are not from one block hash.

### 2.2 Weight-derived quantities (label: weight-derived)

From `emission_weights` at block b: `V = shares.validator`, `M = shares.miner`, `owner`,
`burn`, `gamma = gamma_share`; `root = actual_shares.root = min(V, root_baseline_share)`;
`s_alpha_weight = actual_shares.validator = V - root`;
`validator_alpha_share_of_slot = s_alpha_weight / V` (0 if V=0); `validator_slot_plus_miner = V+M`.
None of these is an observed payment.

### 2.3 Metagraph per-UID quantities and a non-overlapping role partition (same block)

For UID i: `E_i` (metagraph emission, alpha per tempo), `I_i` (incentive in [0,1]), `D_i`
(dividends in [0,1]), `AS_i` (alpha stake), `hotkey_i`. `T_E = sum_i E_i`.
`owner_uid` = uid with hotkey equal to the metagraph owner hotkey (`mg.owner_hotkey` from the same
metagraph info call; `mg.hotkeys.index(owner)`; if absent, `owner_uid = null`).

The role partition MUST be disjoint (a property test asserts the four sums add to n):

- `validators_only` = { D_i > 0 and I_i == 0 }
- `miners_only` = { I_i > 0 and D_i == 0 }
- `dual_role` = { D_i > 0 and I_i > 0 }
- `other` = the rest
- `owner_neuron` = { i : hotkey_i == owner_hotkey } is a separate boolean overlap flag (owner may
  also be in any role, typically dual or miner)

`earning_miners` is the Processor's narrower canonical set (I>0, D==0, E>0, not owner): report it
separately, do not overload it with the partition.

Diagnostic estimators, computed and reported but NEVER used for APR (they are not payouts):
`naive_dividend_holder_share = sum_{D_i>0} E_i / T_E`;
`score_split_share = sum_i E_i * D_i / (I_i + D_i) / T_E` (when I+D > 0).

Epoch identity: record `epoch_index` (`SubnetEpochIndex[netuid]` or the equivalent epoch counter)
and `epoch_block` (`LastEpochBlock[netuid]`) for every sample. Samples are independent only if
their `epoch_index` differs. Also record the previous epoch block and the observed block spacing.
`7200 / tempo` assumes one epoch per `tempo` blocks and v602 has `MaxEpochsPerBlock` deferrals and
`PendingEpochAt`; annualise only when the observed spacing is within 10% of tempo, otherwise flag
`irregular_epoch_spacing` (do not annualise, do not use in a conclusion).

`S_epoch = T_E / (V + M)` (observed alpha base; equals tempo in the checked data). This is a
consistency check of `T_E = (V+M)*tempo`, not an independent measurement of cadence.

### 2.4 Realised alpha-validator dividend (the only measure allowed to be called realised)

From v602 payout state at the same block as the metagraph snapshot, for one epoch:

- `AlphaDividendsPerSubnet[netuid][hotkey]` and `RootAlphaDividendsPerSubnet[netuid][hotkey]`
  (`StorageDoubleMap<Identity NetUid, Blake2_128Concat AccountId, AlphaBalance>`; alpha RAO; cleared
  and rewritten each epoch; they hold only non-zero amounts); the root map has no metagraph API and
  MUST be queried directly.
- `A_obs = sum_h alpha_map[h] / 1e9`; `R_obs = sum_h root_map[h] / 1e9` (after delegate take).
- `take_h = Delegates[h] / 65535` at the same block hash, read for EVERY hotkey in either payout
  map (not only validators with a permit). A missing Delegates key uses the v602 ValueQuery
  default `DefaultDelegateTake` = 11,796 / 65,535 = 0.18; it is NOT zero. Do NOT reuse the existing
  Collector `delegate_take` (read at the current head, only for `validator_permit && dividends>0`).
- `A_gross = sum_h A_obs[h] / (1 - take_h)`; `R_gross = sum_h R_obs[h] / (1 - take_h)`; skip and
  flag any hotkey with take_h == 1 (do not divide by zero).
- `V_gross = A_gross + R_gross`; `r_alpha = A_gross / V_gross` (share OF THE VALIDATOR POOL);
  `r_alpha_emission = A_gross / S_epoch` (share OF SUBNET EMISSION).
- `reroute_abs = A_gross - s_alpha_weight * S_epoch`;
  `reroute_share_of_miner_slot = reroute_abs / (M * S_epoch)`;
  `root_gap = R_gross - root * S_epoch`;
  the reroute claim threshold is `reroute_abs / S_epoch > max(0.05 * s_alpha_weight, 0.005)`.
- `effective_take = 1 - A_obs / A_gross` (payout-weighted), for a future R3 only.

`r_alpha` is a **pre-take gross** share. `AlphaDividendsPerSubnet` is post-take; gross-up with
`1 - t_h` is the inversion. Division by any denominator <= 0 yields `null` (never 0.0). Amounts are
alpha per epoch; daily is `x 7200 / tempo` only when the epoch spacing check passes.

### 2.5 Current Incentive Burn = MinerBurned

**`incentive_burn = MinerBurned[netuid].bits / 2**32`** at the pinned block (v602 `U96F32`,
32 fractional bits). 4-decimal display rounding stays. `MinerBurned` is set by
`withheld_incentive / total_incentive` from the aggregated incentive map; `withheld_incentive`
covers every hotkey returned by `get_owner_hotkeys()` (all hotkeys owned by the owner coldkey plus
SubnetOwnerHotkey), and it therefore accounts for mechanism splits. It needs no owner UID.

`owner_incentive_diagnostic = I[owner_uid]` is a SEPARATE diagnostic (owner hotkey's metagraph
incentive), never named `incentive_burn`, never a score input, and not the weight burn slot. It is
computed with the `Uids[netuid][owner_hotkey] -> u16` lookup, which is correct for that diagnostic.
Evidence: SN44 owner I = 1.0 but MinerBurned = 0 and Taostats says 0.00%; SN120 owner I = 0 but
MinerBurned = 0.0008129 and Taostats says 0.00081172. The old owner-I formula fails both.

`emission_weights.shares.burn` / `actual_shares.burn` (the weight burn slot) is a third, distinct
quantity (SN1 is 0). Never substitute any of these three for another.

### 2.6 Ranked field and score

The existing ranking scalar `incentive_burn` is the multiplicative score penalty in
`compute_attractiveness_score` (`metrics.py:1391-1401`). R2 replaces its DEFINITION with
`MinerBurned`: the value, the attractiveness score and the ranking order will change for subnets
where owner-I and MinerBurned differ. This is a deliberate, product-sign-off change (section
R2.6); it is not a no-op. The old claim that SN44's 1.0 was a stale reading is removed.

## 3. Requirements (in this phase)

### R1  Realized-emission split study, local only (P0)

**R1.1** SHALL add a local, read-only study tool `scripts/realized_emission_study.py` and a pure
helper `lambda/src/processor/realized_emission.py`; no AWS calls, no chain writes, no new recurring
infrastructure, no R1 Collector or Processor change. (R2 adds only the MinerBurned read +
get_block_hash described in R2.7; it is not an R1 change.) It pins every read to a block hash
and writes a JSON artifact to `output/` (gitignored) plus a committed fixture under
`tests/fixtures/` (not in this spec-only change).

**R1.2** Per sample record: netuid; block number, hash, timestamp; spec_version; tempo; n; T_E;
sum I; sum D; `epoch_index`; `epoch_block`; previous epoch block and spacing; the disjoint role
counts and E-sums; counts of earning_miners, owner_neuron, owner_uid, owner hotkey;
`owner_incentive_diagnostic`; `naive_dividend_holder_share`; `score_split_share`; weights (V, M,
root, s_alpha_weight, validator_alpha_share_of_slot); A_obs, R_obs, A_gross, R_gross, V_gross;
S_epoch and tempo; r_alpha; r_alpha_emission; reroute_abs; reroute_share_of_miner_slot; root_gap;
EpochConsensus (Null/Yuma); mechanism count and split; and a source/block field for every read.

**R1.3** Sampling: all 60 non-default subnets; the forced watchlist
`51, 8, 44, 3, 120, 135, 114, 68, 92, 116, 84, 26, 113, 97, 130, 141, 82, 99, 131, 36`, controls
`1, 64, 95`, negative controls `35, 104`. At least **3 valid samples on 3 distinct epoch indices**
(at least 2 distinct UTC dates), at least one at block 9793581 if archive state is readable. Three
blocks inside one epoch are the same observation and MUST NOT count. A default `-1,-tempo,-2*tempo`
block list MUST be checked for distinct epoch_index, not assumed. Record the blocks and epoch
indices used.

**R1.4** A sample is `incomplete` unless all R1.2 fields exist and all block anchors agree; an
incomplete sample is excluded from any conclusion and never zero-filled. The verdict object has a
concrete `reasons: [{code, detail}]` list and `missing_fields: [...]`; status is
`measured | inconclusive | not_eligible`.

**R1.5** Edge cases MUST be specified and tested: the disjoint role partition and its overlaps;
dual-role; owner/burn neuron (a boolean overlap flag, excluded from earning_miners); zero emission
(null share, not 0.0); zero validators or `alpha_staked_validators < 100` (existing
compute_alpha_apr guard: zero); `subnet_emission_enabled == false` or missing gate row; V==0 and
root capped; all-I-zero and all-D-zero; take == 1; a missing Delegates entry (0.18 default, never
0); multi-mechanism subnets (record and stratify, do not treat aggregate E as proof); Null vs Yuma;
irregular epoch spacing (no annualisation).

**R1.6 Conclusive for a subnet** only if ALL of:
1. at least 3 valid samples with 3 distinct `epoch_index` values, on >= 2 UTC dates, all with
   `gate_state.flow_gate_enabled == false`;
2. `root_gap` is within 2% of `R_gross` in every sample;
3. `S_epoch` within 2% of `tempo`; `A_gross + R_gross <= S_epoch` within 1% rounding; and either
   `A_gross + R_gross` is within 5% of `(s_alpha_weight + root) * S_epoch` or the difference is
   reported as `reroute_abs` with the same sign in all samples;
4. `r_alpha_emission` spread across samples <= 0.02 absolute and relative standard deviation <= 5%;
5. a reroute claim needs `reroute_abs / S_epoch > max(0.05 * s_alpha_weight, 0.005)` and the same
   sign in all samples;
6. block anchors agree for weights, metagraph, owner hotkey, payout maps;
7. `naive_dividend_holder_share` is shown to be a different quantity from `r_alpha_emission`;
8. epoch spacing is regular within 10% of tempo (otherwise no annualisation, verdict inconclusive).

Aggregation: the study verdict MAY use medians and spread. Any value used by a later production
path MUST be one same-block tuple (same block: A_obs, R_obs, takes, weights, metagraph). NEVER
multiply a median r_alpha by another sample's V_gross. The overall verdict is conclusive only when
>= 95% of the 60 non-default subnets are `measured` and the sign of reroute is stable; otherwise
list the unresolved subnets and stop.

**R1.7** The tool SHOULD support `--netuids --samples --out --snapshot --no-network`; fixture replay
is deterministic. A test MUST pin the full-map payout sum so a later implementer cannot replace it
with the incomplete `mg.alpha_dividends_per_hotkey` (block 9,794,171 SN51: map 51 entries, 82.2107
alpha; metagraph field 10 entries, 58.0556 alpha; 41 entries / 24.155 alpha = 29.4% missing).
`tao_dividends_per_hotkey` is always zero and must not be used.

### R2  Current Incentive Burn = MinerBurned (P0)

**R2.1 Definition.** `incentive_burn = MinerBurned[netuid].bits / 2**32` read at the pinned
protocol-snapshot block. The existing 4-decimal display rounding stays. The snapshot record is:
`incentive_burn: {burn_share, bits, source_block_number, status}`; status is
`measured | missing`. Also add `owner_incentive_diagnostic: {incentive, owner_uid, owner_hotkey,`
`source_block_number}` as a clearly separate object.

**R2.2** `scripts/protocol_snapshot.py` SHALL read `MinerBurned[netuid]` for all 143 subnets in the
same pinned block as the rest of the snapshot, decode U96F32 bits / 2**32, add it to `sources`
and to the summary. It is a single storage value per subnet: no owner UID lookup is needed for the
burn. The owner-I diagnostic (Uids lookup, Incentive[netuid] main-mechanism index) is optional and
must never be labelled `incentive_burn`.

**R2.3** The production derived metric and ranking row carry the same value and provenance:
`incentive_burn` (existing float scalar, 4 dp) is MinerBurned-derived; add optional
`incentive_burn_source` (`"MinerBurned"`), `incentive_burn_block`, `incentive_burn_status`.
Recompute every Processor run; never copy an old ranking. The existing `compute_incentive_burn`
function MUST be replaced/renamed so no caller can confuse it with owner I; `is_burning >= 0.5` is
a display helper only and MUST NOT be a score input.

**R2.4** The weight burn slot stays distinct: `emission_weights.shares.burn` / `actual_shares.burn`
(SN1 = 0). Docs MUST state all three quantities: MinerBurned Incentive Burn, owner-I diagnostic,
weight burn slot.

**R2.5 Validation (include SN120, the discriminator).** At block 9,794,193: SN1 0.5696899861 vs
Taostats 0.5696803235; SN43 1.0; SN44 0.0 (owner I is 1.0); SN95 1.0; SN120 0.0008129459 vs
Taostats 0.0008117180 (owner I is 0.0). The old owner-I formula MUST fail SN44 and SN120 in a
negative test. SN1 at 16:12Z was 58.35% and at block 9,794,193 56.97% (1.38 pp over 513 blocks):
the burn is point-in-time and cannot have a fixed hard tolerance across drift.

**R2.6 Product sign-off.** Since `incentive_burn` is the score penalty, R2 deliberately changes
`attractiveness_score` and ranking order (and the affected set is different from the old owner-I
examples). The change requires explicit product sign-off and revalidation (e.g. a before/after
ranking diff) before deploy. Add a regression test that only `incentive_burn` changed the score and
that no unrelated component changed. `is_burning` is not an input. The old claim that the prior
SN44 value was just stale is deleted: it was a different quantity.

**R2.7 Timing acceptance (mandatory before deploy).** The new `MinerBurned` read and its
`get_block_hash` call MUST be placed inside the existing `_collect_protocol_fields` asyncio.gather
round (concurrent with the existing protocol calls), not in a new sequential await after
`metagraph`. Before deploy, run at least one real Collector invocation for SN62 and one normal
subnet with the new code and record the CloudWatch duration, max memory and completion status.
Both MUST complete below the unchanged 30 s / 1024 MB limits with a recorded margin: report
SN62 and the normal subnet separately. If that cannot be shown, do not ship the Collector read:
use `protocol_snapshot.py` only and do not change scoring. No timeout or memory cap change is
allowed as a workaround.

### R3  DEFERRED, not in this phase (Appendix A)

R3 (rewire APR/ranking only after a realized validator-alpha share is measured) is NOT implemented
in this phase. No Collector payout reads, no raw artifact, no Processor wiring, no
`compute_alpha_apr` caller change, no golden test. Appendix A holds the gate and the corrected
design for a future phase.

### R4  Guard the DynamoDB 409.6 KB RANKING|LATEST item (P0, before any new ranking field)

**R4.1 AWS-accurate estimator.** Pure `lambda/src/state/item_size.py`:
- strings UTF-8 bytes; boolean/null 1; number = ceil(significant digits / 2) + 1; significant digits
  = len(Decimal(str(v)).normalize().as_tuple().digits); zero is ONE significant digit, so its size is
  ceil(1/2)+1 = 2, not 1 (the revision-2 arithmetic special-cased zero to 1 and got 328,743; the
  reproducible total is 330,902);
- List or Map: attribute name bytes + 3 bytes for the container ONCE + 1 byte per element +
  nested element sizes (map keys count as element names); a map is NOT 3 bytes per key;
- measure the final post-`_float_to_decimal` object AFTER trim metadata is added.
Unit tests pin the documented examples and the committed fixture below.

**R4.2 Thresholds.** DDB_MAX_ITEM_BYTES = 409,600; RANKING_SOFT_LIMIT_BYTES = 368,640 (90%). A
write is allowed ONLY if the final item size is <= 368,640. There is no write band between soft
and hard: after the full trim ladder, if size is still > 368,640, REFUSE (raise
`RankingItemTooLarge` before put_item; the old RANKING|LATEST item stays). The hard limit 409,600
is only the AWS ceiling; the soft threshold is the enforcement boundary. 409,600 is approximate
per AWS (number estimate); keep a real margin below it.

**R4.3 Guard choke point.** `StateManager.store_ranking` (`state_manager.py:530-537`) builds the
item, deep-copies it, calls a pure `prepare_ranking_item`, measures the final item, and only then
`put_item`. The input `rankings` list and the S3 `derived/rankings/<date>.json` payload MUST be
byte-for-byte unchanged (deep copy before any trim; assert in a test). Never trim in
`_generate_rankings`.

**R4.4 Trim ladder (only when > soft, each step recorded, all on the deep copy):**
1. if ALL rows have equal `gate_state` (value equality `==`, not identity) hoist ONE copy to a
   top-level item attribute `gate_state_shared` and delete per-row copies; if any row lacks or
   differs, skip this step (no partial hoist);
2. drop per-row `emission_gate_info`; then `credited_flow`; then `emission_weights`; these stay in
   S3 (the S3 copy is intact);
3. drop optional diagnostics in a fixed order: `concentration_risk`, `price_volatility_7d`,
   `trend_direction`, `price_trend_7d` (there is no `self_mining_risk` detail object in the row;
   the numeric `self_mining_risk` is protected and MUST NOT be dropped);
4. never drop netuid, attractiveness_score, real_apy_percent, alpha_apr_gross_percent,
   net_tao_yield, incentive_burn, net_tao_flow_ema, emission_trend, pool_tao_liquidity,
   earning_miners_count, reward_model, gini_coefficient, competitive_density, alpha_price,
   root_proportion, days_to_recoup, thirty_day_projection, registration_cost_tao, self_mining_risk.
After each step (and after its metadata is added) recompute the size. Metadata exists ONLY when a
trim happened: `ranking_size_bytes` (final size after metadata), `ranking_trimmed_fields` (list of
applied step ids, e.g. ["gate_state_hoisted","emission_gate_info"]), and `ranking_detail` with the
exact value of the S3 key the Finalizer already writes (`_storage.get_date_path("derived/rankings",
date)`, handler.py:96-98). On an untrimmed write NO new metadata is added and the schema is
unchanged.

**R4.5 Fixture + tests.** Commit the representative item in this directory:
`fixtures/ranking-item-representative.json` (142 rows, built from the live ranking list and the
protocol snapshot; with corrected accounting 330,902 bytes, 323.1 KiB, headroom 78,698). A
provenance file records how it was built and that older 335.5/347.4 KB figures used an overcount
formula. Tests: estimator units; size boundary before/after metadata; deep-copy leaves input and
a captured S3 copy unchanged; every ladder step; refusal before put after the full ladder; hoist
equal/mixed/missing cases; untrimmed payload unchanged; fixture <= soft; property: size monotone.

### R5  Automated Taostats external validation (P1)

**R5.1** Local `scripts/validate_taostats.py` + an offline fixture
`tests/fixtures/taostats-validation-2026-12-24.json` (distilled from
`output/protocol-external-validation-2026-12-24.json`, not from output at test time). Stdlib only;
live mode fetches `<https://taostats.io/subnets/<netuid>>` one page at a time, >= 2 s apart. Tests
use the fixture and MUST NOT use the network (assert no-network path).

**R5.2 Provider payload paths (exact).** In the Next.js RSC payload (decompress `self.__next_f`
chunks): the dehydrated query entry whose `queryKey` is `["emissionShares", <netuid>]` has
`.state.data` strings: `owner_share, miner_share, validator_share, validator_root_share,
validator_alpha_share, recycle_share, burn_share, gamma_share`; `.state.dataUpdatedAt` (ms) gives
the provider time. The `["dtaoSubnetPools", {"netuid": <netuid>}]` entry has
`.state.data.items[0].incentive_burn` (string). Rendered cards (HTML text) supply `Tao Emission
Total`, `Tao Emission Total %`, `Incentive Burn %`, and the 2-dp `eTao Split`. The page's latest
block number/timestamp is recorded from the payload when present. If any field is not found the
check result is WARN `provider_shape_changed` (never PASS).

**R5.3 Mapping:** snapshot `actual_shares.owner/miner/validator(root/alpa)` and
`shares.validator/burn`, `gamma_share` -> the emissionShares fields (above); eTao Split 2-dp -> the
rounded actual_shares (owner, root, validator alpha, miner, burn, recycle, gamma);
`final_weight * block_emission_tao * 7200` -> Tao Emission Total; `final_weight * 100` -> Tao
Emission Total %; `subnet_emission_enabled` -> provider enabled flag; new `incentive_burn`
(MinerBurned) -> provider Incentive Burn string. Not mapped: Taostats `Root Proportion` (the
root_prop parameter, not paid root) and `Emissions / Day` (alpha-side, non-zero for disabled
subnets); warn/SKIP with a note. `dtaoSubnetPools.incentive_burn` is the MinerBurned card value,
not owner I.

**R5.4 Drift and severity.** FAIL is possible only when aligned: `block_delta == 0` AND the block
hash agrees (or the snapshot state/fixture was fetched at the provider's referenced block). If
block_delta != 0, every numeric comparison is WARN (or SKIP) and the delta is recorded in blocks
and minutes; there is no 360-block or 57-minute hard window. At block delta 0 the shares are exact
to 1e-6; a mismatch is FAIL. Structural snapshot failures are FAIL (shares sum != 1, actual sum,
root != min(V, baseline), final_weight sum, out-of-range). Missing snapshot field = FAIL; missing
provider field = WARN `provider_shape_changed` (never PASS; --strict decides exit code).
Provider unreachable = WARN. A gate-state change (flow_gate_enabled true or price_gate_enabled
false) is a separate ABORT result (it is not a data mismatch; it stops any re-ranking work).
Exit: 0 pass with optional warnings, 1 any FAIL, 2 ABORT; --strict turns WARN into a non-zero
exit. A report lists every check with status and count.

**R5.4a Provider block hash fallback (normative).** Taostats normally exposes a block number and
timestamp, not a block hash. When no provider hash is available and block_delta == 0: call
`chain_getBlockHash(provider_block_number)` over RPC, then re-read the snapshot fields at that
hash (weights/shares, final_weight, subnet_emission_enabled, incentive_burn) with the same
block-pinned readers as `protocol_snapshot.py` and compare those re-read values to the provider.
Record the RPC block hash as the alignment hash and `provider_hash: null`. A state re-read at the
provider's block makes the alignment delta 0 and FAIL is allowed. If the RPC cannot serve that
block (pruned/unavailable), WARN/SKIP, not FAIL. If the provider exposes a hash, record both
hashes and require equality; if the provider block number equals the snapshot number, confirm
`chain_getBlockHash` equals the snapshot block hash and record it; a mismatch is WARN (different
fork/height).

**R5.5 Tolerances are provisional until calibrated.** The 16:12Z 9-subnet sample is ONE timestamp.
The current tolerance constants (root/alpha 2.5e-5 share at ~99 blocks; Tao Emission Total 1%;
eTao 2dp; burn 0.05 pp) are data-calibrated against one observation and 0.05 pp is contradicted by
SN1 moving 1.38 pp in 513 blocks. Therefore, until the script has recorded >= 3 timestamps on >=
2 dates and printed the observed maxima, every numeric tolerance mismatch is WARN, not FAIL. Only
block-aligned exact/structural checks are FAIL. After shipping the calibrated evidence record, a
separate change may promote specific tolerances to FAIL. No fixed tolerance is a hard FAIL before
that. Post-calibration hard rules should be anchored to block delta 0; drift checks stay WARN.

**R5.6** Offline negative tests: mutated share at delta 0 -> FAIL; flipped emission-enabled at
delta 0 -> FAIL; missing provider field -> WARN provider_shape_changed; unreachable fixture ->
WARN; block_delta>0 -> WARN and no FAILs; gate flip -> ABORT; non-zero Tao Emission Total for a
disabled subnet is not compared; `Emissions / Day` non-zero does not fail; deleting a snapshot
field -> FAIL. Assert no-network.

### R6  Tests, acceptance criteria, docs, cost

**R6.1** Offline (no network, no AWS): unit tests for every formula in section 2 (zero
denominators, clamps); property tests (partition sums, shares in [0,1], monotonicity, no NaN);
golden fixture from a recorded pinned sample; R4 boundary tests; R5 fixture tests; R2 negative
tests against the old owner-I formula. All 478 existing tests still pass. Missing Delegates default
test; distinct-epoch requirement test; full payout map vs incomplete metagraph field test; S3 copy
unchanged after trimming test; boundary after metadata test; no-network assertion.

**R6.2** Live read-only commands (human, internet only): the study script; the Taostats validator;
`python scripts/validate_chain_assumptions.py` (it must use MinerBurned after R2); no new formula
for `validate_all_metrics.py` in this phase (R3 is deferred). Record evidence in output/.

**R6.3** Docs in the same change: `kb/protocol-snapshot.md` (MinerBurned definition, owner-I
diagnostic, weight burn slot, `r_alpha` definition), regenerate `kb/metrics-reference.md`
(`python scripts/generate_metrics_reference.py`), update `.kiro/steering/handoff.md` defect #0.
Correct the old statements that called Incentive Burn owner-I, and the old stale SN44 claim.

**R6.4 Cost/free-tier**: no new Lambda, table, schedule, alarm, EventBridge rule; no cap or
timeout change; ceiling stays <= 400,000 GB-s/yr-month (351,900 for 30 days), 10 alarms, $1. The
study and Taostats script are local/public RPC. **R3 is not part of this phase: do not add
payout-map reads to the Collector and do not attempt to fit them into the 30 s timeout.** R2's one
new MinerBurned read is the only Collector change; its timing gate is R2.7.

**R6.5 Compatibility / rollback**: new fields optional; old payloads fall through exactly;
`compute_alpha_apr` is untouched in this phase; the size guard trims only the DynamoDB copy; no
migration. Rollback is one deploy (R1/R5 are local only, R2 is additive fields, R4 is a guard).

## 4. Definition of done

- [ ] R1 local study: artifact covers the watchlist + all 60 non-default, 3 distinct epoch
      indices and 2 UTC dates, a per-subnet verdict, the naive-share confound documented; no
      production path; no R1 Collector change (R2 adds only the MinerBurned read).
- [ ] R2 MinerBurned-based Incentive Burn in snapshot, derived and ranking; SN44 and SN120
      negative tests fail the old owner-I formula; SN1/43/95/120 validated; product sign-off and
      a before/after score/order revalidation recorded; owner I only as diagnostic; burn slot distinct;
      R2.7 timing gate passed: real SN62 + normal subnet Collector invocation recorded, under
      30 s / 1024 MB with margin (or the Collector read is not shipped).
- [ ] R4 AWS-accurate estimator; soft 368,640 / hard 409,600; trim ladder with refusal; deep copy;
      committed representative fixture (330,902 bytes) and updated thresholds; tests per R4.5.
- [ ] R5 script + offline fixture; exact provider paths; block-delta-0-only FAIL; provisional
      tolerances WARN until >=3 timestamps/2 dates; missing provider = WARN; gate = ABORT.
- [ ] R6 all 478 existing + new tests pass; live commands recorded; docs regenerated; no cost
      ceiling change; R3 remains dark.

## 5. Open questions for the next reviewer

1. Is the 90% soft threshold (368,640 B) the right enforcement boundary, given the corrected
   fixture is 330,902 B and the gate_state hoist starts only after crossing it? (The proposal
   follows the review: write only under soft, refuse otherwise.)
2. `MinerBurned` changes the score definition. Has product signed off on the new `incentive_burn`
   values and any ranking-order change? This is a requirement, not a technical question.
3. Which independent `epoch_index` source is authoritative (`SubnetEpochIndex` vs `LastEpochBlock`)?
   The spec names both and requires a distinct value per sample.
4. Is the p95 <= 24 s / peak memory gate for a future R3 acceptable, or should it be a measured
   budget set by operations? It is a proposal for the deferred appendix only.

## Appendix A. R3 is DEFERRED (not authorized in this phase)

R3 would rewire the alpha APR and ranking only after a realized validator-alpha share is measured.
No code, Collector read, raw artifact, Processor call or golden test is part of this phase. If a
future phase proposes R3 it MUST first pass all of the following, with a recorded benchmark:

1. **Timing/memory gate.** An end-to-end measured Collector invocation at the worst subnet (SN62)
   plus a sample of normal subnets, with ALL new reads at the pinned block: p95 wall time <= 24 s
   of the existing 30 s timeout (a defensible default; record the distribution), peak memory below
   1024 MB with margin, and all same-block checks still passing. If the gate fails, R3 stays dark.
   No timeout/cap change is allowed as a workaround.
2. **Data gate.** The full payout maps are read (or an equivalent complete source);
   `mg.alpha_dividends_per_hotkey` is NOT acceptable (SN51 block 9,794,171: 10 of 51 entries,
   58.0556 vs 82.2107 alpha, 29.4% missing); `tao_dividends_per_hotkey` is always zero.
3. **Correct formula semantics (only if implemented later).** `validator_alpha_share = r_alpha =
   A_gross / V_gross` (pre-take gross; NEVER post-take and NEVER `validator_alpha_share_of_slot` or
   `1 - root_proportion`); `validator_emission_daily = V_gross * 7200 / tempo` (the WHOLE gross
   validator pool including root; do not confuse with the legacy `sum(E for D>0)`) and
   `validator_alpha_share` from the same block tuple. `compute_alpha_apr` with those two inputs
   gives gross = `A_gross*7200/tempo / alpha_staked_validators * 365 * 100`; net applies
   `effective_take = 1 - A_obs/A_gross` once. NEVER pass `r_alpha_emission` with `V_gross` or
   `r_alpha` with `S_epoch`. A paired-argument contract + a test that `validator_emission_daily >
   A_gross` when root > 0 are required; consider a new `compute_realized_alpha_apr` name to avoid
   the changed meaning of `validator_emission_daily`.
4. **Golden examples are full tuples.** After R1, for each golden subnet record: `total_val_emission`
   (legacy), `alpha_staked_validators`, legacy `avg_delegate_take`, measured `A_gross`, `V_gross`,
   `r_alpha`, `effective_take`; then compute legacy gross = `total_val_emission * (1 - root_prop)
   / alpha_staked_validators * 365 * 100` and new gross = `A_gross * 7200/tempo /
   alpha_staked_validators * 365 * 100`, and net = gross * (1 - take). A share-ratio-only table is
   invalid and MUST NOT be turned into a test. Pilot numerator-level comparison (not golden): the
   table in section 1.2. The full tuples for those numbers are not recorded yet.
5. **Per-snapshot, not median.** Any production value is ONE same-block tuple; medians/spread are
   only the study verdict. Never multiply a median ratio by another sample's amount.
6. `attractiveness_score` and its order do NOT change from R3 (score uses net_tao_yield); R2
   changes them via incentive_burn. Staking rankings `net_apy_percent`, `gross_apr_percent`,
   `daily_tao_per_10_staked`, `break_even_alpha_depreciation`, membership and order may change on
   measured subnets.
7. FAIL / abort: if `flow_gate_enabled` flips true, stop and re-derive the gate before any rewire.

Nothing in Appendix A is an implementation instruction for this phase.
