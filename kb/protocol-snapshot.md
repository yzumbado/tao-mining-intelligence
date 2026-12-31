# Protocol snapshot: v440-v602 emission allocation data

The Snapshot Spine v1 hourly production path and its light protocol object (including the current 1143-test
remediated state) are documented in
`kb/snapshot-spine.md` and `.kiro/specs/snapshot-spine-v1/` (deployed 2026-12-31 from `c9ee123`, originally
2026-12-30 from `d94afed`; mode=shadow).
This file remains the research/tool reference for the full protocol snapshot.

**Created**: 2026-12-24. **Runtime**: specVersion 602 (block 9,793,581 in the first full snapshot).
**Code**: `scripts/protocol_snapshot.py` (read-only, public RPC, no AWS credentials).
**Schema version**: `1.0.0` in `output/protocol-snapshot.json` (gitignored local evidence).

The tool reads the live chain at one pinned block and writes deterministic JSON (sorted keys,
subnets sorted by netuid). Every field has a source entry in the snapshot's top-level `sources`
map naming the JSON-RPC method, runtime API call or storage item it came from.

```bash
python scripts/protocol_snapshot.py
# optional: --rpc <url> --output output/protocol-snapshot.json
```

## Live gate state

The 2026-12-24 snapshot (block 9,793,581, specVersion 602) recorded:

| Field | Value |
|---|---:|
| `flow_gate_enabled` | false |
| `price_gate_enabled` | true |
| `flow_price_maturity_lambda` | 1.0 |
| `flow_gate_temperature` | 50.0 |
| `emission_bar_rank` | 48 |
| `emission_bar_quantile` | 0.75 |
| `emission_gate_exponent` | 3.0 |
| `emission_gate_bar` | 0.00561611 |
| `flow_decay_rate` | 432,000 blocks |
| `flow_maturity_rate` | 216,000 blocks |
| `flow_start_block` | 9,750,434 |
| `block_emission_tao` | 0.5 (get_block_emission, live) |
| `block_emission_storage_tao` | 1.0 (BlockEmission storage, stale) |

These are **snapshot-time observations**, not constants. `FlowGateEnabled` can only be toggled by a
root dispatch (`AdminUtils.sudo_enable_flow_gate`) and is currently false. The price gate and maturity
discount are ON. Always read `gate_state` from the same snapshot as the per-subnet rows; do not
assume the flags from this page still hold. When `flow_gate_enabled` is false the `flow_rank`,
`flow_gate_mult` and `final_weight` fields are the runtime's **read-only view** (rank is still
computed for inspection, `flow_gate_mult` is 1.0) and the flow gate does not alter emission.

## Snapshot schema (top level)

```text
schema_version          "1.0.0"
captured_at             UTC ISO time the JSON was written (timestamp and generated_at are aliases)
rpc_url                 endpoint used for every read
block_number            pinned block number (int)
block_hash              that block's hash
block                   {number, hash, timestamp, timestamp_ms} (same values as the flat fields)
block_timestamp         Timestamp.Now at the block, UTC ISO
block_timestamp_ms      Timestamp.Now at the block, u64 milliseconds
spec_version            runtime specVersion (602)
spec_name               node-subtensor
chain                   block + runtime version details (spec_name/version, impl, tx version, state version)
gate_state              live flags and parameters, emission gate bar, block emission (see below)
summary                 counts computed from the per-subnet rows
sources                 field path -> exact RPC / runtime API / storage source string
subnets                 143 records, sorted by netuid
```

### `gate_state`

All values come from `state_call SubnetInfoRuntimeApi_get_flow_params` except `emission_gate_bar`
(storage `SubtensorModule.EmissionGateBar`, U64F64 bits / 2**64), `block_emission_tao`
(`SubnetInfoRuntimeApi_get_block_emission` / 1e9) and the legacy storage value. The friendly names
map to the Rust `FlowParams` fields as follows:

| Snapshot field | FlowParams field |
|---|---|
| `flow_gate_enabled` | `flow_gate_enabled` |
| `price_gate_enabled` | `price_gate_enabled` |
| `flow_price_maturity_lambda` | `price_maturity_lambda` (U64F64) |
| `flow_gate_temperature` | `temperature` (U64F64, ranks) |
| `emission_bar_rank` | `bar_rank` (u16) |
| `emission_bar_quantile` | `bar_quantile` (U64F64) |
| `emission_gate_exponent` | `gate_exponent` (U64F64) |
| `flow_decay_rate` | `decay_rate` (blocks) |
| `flow_maturity_rate` | `maturity_rate` (blocks) |
| `flow_start_block` | `start_block` (Option<u64>) |
| `flow_burn_bonus_bps` | `burn_bonus_bps` |
| `flow_lock_bonus_bps` | `flow_lock_bonus_bps` |
| `flow_short_min_hold` | `short_min_hold` |
| `flow_cover_cap_bps` | `cover_cap_bps` |
| `flow_pending_cover_bps` | `pending_cover_bps` |

`raw_bits` keeps the unnormalised U64F64 bits. Also present: `emission_gate_bar`,
`block_emission_tao`, `block_emission_storage_tao`, `block_emission_storage_stale`,
`flow_params_source`.

## Per-subnet records

Each `subnets[]` entry has:

```text
netuid
subnet_emission_enabled              SubtensorModule.SubnetEmissionEnabled (absent key = true)
emission_weights                     v481 weights, root carve-out and derived shares
credited_flow                        v509 get_all_credited_flow row (N / U / R / flow_rank)
emission_gate_info                   read-only 3-stage gate view; null if not emission-eligible
flow_net_storage_rao                 raw SubtensorModule.FlowNet (i128 RAO at last write)
flow_unmatured_storage               raw FlowUnmatured (withheld, covers, new_covers, clocks)
subnet_initial_funding               raw SubnetInitialFunding tuple, or null
incentive_burn                       {burn_share, bits, source_block_number, status}; MinerBurned[netuid] / 2**32
owner_incentive_diagnostic           {incentive, owner_uid, owner_hotkey, source_block_number, status}; diagnostic only
```

### `emission_weights` (v481)

The storage vector is `[burn, recycle, owner, validator, miner]`, **in that order**, of u64
parts out of `u64::MAX` = 18,446,744,073,709,551,615. The five parts sum to one less the
subnet's gamma shares; `shares` is therefore NOT renormalised.

```text
parts                    [burn, recycle, owner, validator, miner] raw u64 ints
shares                   {burn, recycle, owner, validator, miner} = parts / u64::MAX
sum                      sum(shares) = 1 - gamma_share
root_baseline_share      get_subnet_emission_weights_v2.root_baseline_share / u64::MAX
root_share               ...root_share / u64::MAX = min(validator slot, baseline)
validator_alpha_share    (validator - root_share) / u64::MAX, fraction of total subnet emission
validator_alpha_share_of_slot  (validator - root_share) / validator (0 if validator = 0)
gamma_shares             [{netuid, share}] from get_subnet_emission_weights_v2
gamma_share              sum(gamma_shares) / u64::MAX
actual_shares            paid split: {burn, recycle, owner, root, validator, miner, gamma}
created_via_lease        bool from get_subnet_emission_weights_v2
is_default               heuristic: no burn/recycle/gamma and 18/41/41 within 1e-4
```

**Root carve-out and the limits of the weight split.** Since v481 root is paid
`min(validator slot, root_baseline_share)` off the top of the validator slot; alpha validators
receive `validator - root_share`. `actual_shares.validator` is that weight-derived alpha-validator
amount (fraction of total subnet emission), while `shares.validator` is the whole validator slot.
`actual_shares.root` is the root share. For the 18/41/41 default vector this equals the old
`(1 - root_proportion) * validator` behaviour.

`actual_shares` is still derived from the weight vector, not observed metagraph `E`. In
`run_coinbase.distribute_emission`, any miner budget not paid out as miner incentives is added to
the local alpha-validator budget before dividends are distributed. The realized validator share
can therefore exceed the validator slot, and `validator_alpha_share_of_slot` must NOT be passed to
`compute_alpha_apr` as the alpha-validator share. We left `real_apy_percent` on the pre-v481
formula until non-default shares are revalidated against Taostats; the new fields make that study
possible. For example, the 2026-12-24 snapshot has SN3 weights (validator 0.0539, miner 0.25) but
70.6% of D>0 metagraph emission is validator emission, because unused miner budget was routed to
alpha validators. Root's carve-out in the snapshot is exact: `root_share` = min(validator slot,
root_baseline_share).

The snapshot also lists `emission_weights.parts` from storage and cross-checks them against the
runtime API's `weights` list; a mismatch aborts the snapshot.

### `credited_flow` (v509)

Row type from `SubnetInfoRuntimeApi.get_all_credited_flow()`:
`Vec<(NetUid, i128, u128, i128, u16)>` = `(netuid, N, U_bits, R_bits, flow_rank)`.

| Field | Meaning |
|---|---|
| `flow_net_rao` | N: signed decayed FlowNet (RAO, i128) at the snapshot block |
| `flow_net_tao` | N / 1e9 |
| `unmatured_bits` | U as U64F64 bits (u128) |
| `unmatured_rao` | U bits / 2**64, withheld + covers in RAO |
| `credited_flow_bits` | I96F32 bits (i128, two's complement) |
| `credited_flow_rao` | signed bits / 2**32 = R = N - U, in RAO |
| `credited_flow_tao` | R / 1e9 |
| `flow_rank` | 1-based reserve-adjusted rank (R / sqrt(SubnetTAO) since v600); 0 = unranked |

`flow_rank` is populated by the read-only view even while `flow_gate_enabled` is false.
`flow_unmatured_storage` is the raw storage struct (withheld, covers, new_covers in RAO
U64F64; clocks in U64F64 periods). `flow_net_storage_rao` is FlowNet at its last write and
therefore differs slightly from the runtime-decayed N. `subnet_initial_funding` is the
price-only registration seed `(amount_rao, decay_clock, maturity_clock)`; most subnets are null.

### `emission_gate_info` (v509 read-only view)

Fields of `EmissionGateInfo` with units (all u128 values are U64F64 bits / 2**64):

| Field | Unit |
|---|---|
| `raw_price` | TAO per alpha (moving alpha price) |
| `unmatured_u_rao` | RAO, unmatured liquid amount |
| `initial_funding_u_rao` | RAO, pending registration funding |
| `effective_price` | TAO per alpha after `maybe_matured(price)` |
| `price_gate_mult` | dimensionless, 0..1 |
| `flow_rank` | u16, informational while flow gate is off |
| `flow_gate_mult` | dimensionless, 1.0 while flow gate is off |
| `final_weight` | dimensionless post-gate normalized emission share |

`raw_bits` keeps the raw bits. `emission_gate_info` is null for subnets not returned by
`get_all_emission_gate_info()` (not in `get_subnets_to_emit_to`; 2026-12-24: 109, 138, 142, 143;
all four are `subnet_emission_enabled=true`). The three emission-disabled subnets (35, 95, 104) do
have gate rows with `final_weight=0`. Do not treat `final_weight` as a share of miner emission; it
is the read-only gate output (the same view `get_shares` feeds).

### `incentive_burn` = MinerBurned (R2, 2026-12-24)

`SubtensorModule.MinerBurned[netuid]` is a U96F32: **`incentive_burn = bits / 2**32`** at the
pinned block. v602 sets it to `withheld_incentive / total_incentive` from the aggregated
incentive map; withheld covers all `get_owner_hotkeys()` (owner-coldkey hotkeys plus
`SubnetOwnerHotkey`), so mechanism splits are included. It needs no owner UID lookup.

The snapshot record is `{burn_share, bits, source_block_number, status}` where `burn_share` is
rounded to 4 dp, `bits` is the unrounded U96F32 integer, and `status` is `measured | missing`.
The Collector reads the same value at its protocol block and stores `protocol_block_number`
(that round's block, NOT the metagraph snapshot block) plus the same `incentive_burn` record.

**The old owner-UID incentive is not Incentive Burn.** `Incentive[netuid][owner_uid] / 65535`
is kept only as `owner_incentive_diagnostic`: SN44 has owner I = 1.0 but MinerBurned = 0.0
(Taostats 0.00%); SN120 has owner I = 0.0 but MinerBurned = 0.0008129459 (Taostats
0.0008117180). The diagnostic is read through SubnetOwnerHotkey -> Uids[netuid][account] ->
Incentive[netuid] main mechanism vector[owner_uid] / 65535; a missing owner is null, never 0.
It is never a score input and is never named `incentive_burn`.

Three distinct quantities must never be substituted for each other:

1. **MinerBurned incentive burn** (above): the ranking scalar `incentive_burn`.
2. **`owner_incentive_diagnostic`**: the owner hotkey neuron's metagraph incentive only.
3. **`emission_weights.shares.burn` / `actual_shares.burn`**: the weight burn slot (SN1 = 0).

R2 deliberately changes the attractiveness score because `compute_attractiveness_score`
multiplies by `1 - max(self_mining_risk, incentive_burn)`. The score and order change for
subnets where the old owner-I differed (SN44, SN120); this needs product sign-off and a
before/after ranking diff before deploy. `is_burning >= 0.5` is a display helper only and is
not a score input.

**Missing MinerBurned policy.** If a derived record has `incentive_burn.status == "missing"`
(or `burn_share` is None) the Finalizer excludes that netuid from the ranking for that run and
logs a warning: it never zero-fills incentive_burn=0.0 (which would be a no-burn score bonus).
An old payload with no `incentive_burn` field at all keeps the pre-R2 default exactly, and a
numeric `burn_share` without a status still ranks as before.

### Realized-emission study quantities (R1, local only)

`r_alpha = A_gross / V_gross` is the **pre-take gross** share of the validator pool, after
grossing the two payout maps up by `1 - take_h` (`Delegates[h] / 65535` at the same block
hash; a missing key uses the v602 default 11796 / 65535 = 0.18, never 0).
`r_alpha_emission = A_gross / S_epoch`, where `S_epoch = T_E / (V + M)`. A_obs/R_obs come
from `AlphaDividendsPerSubnet` / `RootAlphaDividendsPerSubnet` at one block hash; they are
after-take and cleared each epoch. `naive_dividend_holder_share` and `score_split_share`
are **diagnostic only** and never a realized payment. The study is local
(`scripts/realized_emission_study.py` + `lambda/src/processor/realized_emission.py`) and is
not wired into any production path; `compute_alpha_apr` is unchanged (R3 deferred).

**R1 live sampling (2026-12-24 remediation).** The public lite endpoint discards state older
than about an hour (JSON-RPC 4003). Live sampling therefore uses the archive endpoint
(HTTP `https://archive.chain.opentensor.ai` for JSON-RPC and websocket
`wss://archive.chain.opentensor.ai:443` as the AsyncSubtensor network for metagraph and
query_map reads; `--archive-rpc` / `--archive-ws` override them). The block plan is the head,
a backward grid at 800-block steps and block 9793581; SubnetEpochIndex is read for all netuids
in one `state_queryStorageAt` batch per candidate and the plan picks per-netuid combinations
with 3 distinct epoch_index values on >=2 UTC dates. `sampling_plan` records the selected
blocks, epoch_indices and dates. `epoch_spacing` is measured from LastEpochBlock at
`epoch_block - 1` (and the previous epoch index is verified), never fabricated as tempo; a
failed measurement leaves spacing None and fails the spacing Verdict check. The overall
verdict threshold is >=95% of the 60 snapshot non-default subnets (`is_default == false`);
sign stability is per-subnet, and `unresolved_netuids` includes not_eligible netuids.
The default live sampling set is the union of the 60 non-default with the 20 watchlist,
3 controls and 2 negative controls: **71 distinct netuids** (11 are not non-default). A
`--netuids` CLI subset selects what is sampled but leaves the verdict population at 60.
At each sample block the sampler also reads `SubnetEmissionEnabled` (ValueQuery default
true) and `get_all_emission_gate_info`: disabled gives sample status `not_eligible` with
reason `subnet_emission_enabled_false`; a returned gate-info list without the netuid gives
`not_eligible` with `gate_row_missing` and missing_fields ['gate_row']. An unreadable
(None/failed) read is unknown and does not misclassify the sample as not_eligible.

**R5 live alignment and tolerances.** `validate_taostats.py` live mode passes a real JSON-RPC
callable. At block_delta == 0 with no provider hash it calls
`chain_getBlockHash(provider_block_number)`, requires equality with the snapshot hash, records
the alignment hash, and re-reads weights/shares, final_weight, subnet_emission_enabled and
incentive_burn at that hash (state_getStorage / state_call). A per-page fetch error becomes
WARN provider_unreachable (never a crash), and a read/re-read failure is WARN/SKIP, not FAIL.
Only block-aligned exact share checks and structural invariants may FAIL; tolerance
comparisons (eTao Split 2 dp, Tao Emission Total and %, the burn tolerance) stay WARN until a
>=3-timestamp/2-date calibration exists. The burn check uses the provisional 0.05 pp
tolerance even when aligned and a mismatch is WARN, never FAIL: the recorded same-block SN1
pair at 9,794,193 differs by 0.000966 pp (56.96899861% MinerBurned vs 56.96803235% Taostats),
so a 1e-6 pp aligned FAIL would reject the real data.

### Ranking item size guard (R4, 2026-12-24)

`StateManager.store_ranking` deep-copies the RANKING|LATEST item and calls the pure
`prepare_ranking_item` in `lambda/src/state/item_size.py` before `put_item`. AWS accounting:
string = UTF-8 bytes, boolean/null = 1 byte, number = ceil(significant digits / 2) + 1 with
`len(Decimal(str(v)).normalize().as_tuple().digits)` (zero is one digit, 2 bytes); Map/List =
3 bytes container once + 1 byte per element + nested sizes (map keys count as names).

The pre-R2 142-row representative fixture (`tests/fixtures/ranking-item-representative.json`)
measured **330,902 bytes** under the corrected accounting; it predates the current ranking
schema and is kept as the pre-R2 baseline only, not the current payload size. The current-schema
fixture `tests/fixtures/ranking-item-representative-current.json` (same 142 rows plus
`net_tao_flow_ema`, `incentive_burn_source`, `incentive_burn_block`,
`incentive_burn_status`, and a representative five-field `owner_incentive` diagnostic on
every row) is **361,574 bytes**: 7,066 below the 368,640 soft limit and 48,026 below the
409,600 AWS hard limit. Without the owner diagnostic it is 346,238 bytes (22,402 below soft);
the reviewer's ~357,882 B used a smaller placeholder diagnostic shape. The thresholds are
unchanged: enforced soft **368,640** and AWS hard **409,600**. A write is
allowed only at or below 368,640: after the fixed trim ladder (`gate_state_hoisted` ->
`emission_gate_info` -> `credited_flow` -> `emission_weights` -> `concentration_risk` ->
`price_volatility_7d` -> `trend_direction` -> `price_trend_7d`) an item still over the soft
limit raises `RankingItemTooLarge` before put_item; there is no write in the soft..hard band.
Metadata is added only when a trim happened: `ranking_size_bytes`, `ranking_trimmed_fields`,
`ranking_detail`. A value-equal `gate_state` across every row is hoisted once to
`gate_state_shared` (no partial hoist). The S3 payload is unchanged.

## Collector and derived-data fields (same names everywhere)

`_collect_subnet_chain_data` adds one concurrent round (one asyncio.gather) per Collector
invocation: the `SubnetEmissionWeights`, `SubnetEmissionEnabled` and `EmissionGateBar` storage reads plus
the all-subnet batch runtime calls `get_all_credited_flow`, `get_all_emission_gate_info`,
`get_flow_params`, `get_subnet_emission_weights_v2(netuid)` and `get_block_emission`. The batch calls
replace any per-subnet list of flow queries. Measured live: about 2.2 s for the whole round.

R2 adds exactly one coroutine to that same gather: resolve the current block hash with
`get_block_hash(block_number)`, then read `MinerBurned[netuid]` at that hash. It records
`protocol_block_number` (this protocol round's block, NOT the metagraph snapshot block) and
`incentive_burn {burn_share, bits, source_block_number, status}`. No payout-map read is added
(R3 stays deferred); the unchanged 30 s / 1024 MB Collector limit applies and the R2.7 timing
gate needs a real SN62 + normal-subnet invocation before deploy.

```text
incentive_burn                 {burn_share, bits, source_block_number, status}; MinerBurned / 2**32
protocol_block_number          block of this protocol gather (not the metagraph snapshot block)
```

`raw/chain-data` (`data`) gains (all optional for pre-v509 runtimes):

```text
emission_weights       same shape as the snapshot record above (parts/shares/root fields/actual_shares/...)
credited_flow          same shape as the snapshot record above
emission_gate_info     same shape as the snapshot record above (absent if not eligible)
gate_state             flow flags + parameters + emission_gate_bar + block emission fields
emission_gate_bar      raw-only scalar fallback from EmissionGateBar storage; normally also in gate_state
subnet_emission_enabled  bool (absent only when the storage read itself failed)
block_emission_tao     now the live get_block_emission value (0.5), not the stale storage value
block_emission_storage_tao  the legacy BlockEmission storage conversion (1.0)
```

The Processor copies `emission_weights`, `credited_flow`, `emission_gate_info` and `gate_state` into
`derived/metrics.data` when present and the Finalizer copies them into each ranking row (same names).
The top-level `emission_gate_bar` stays raw-only (no derived or ranking copy); it is a fallback when
`get_flow_params` fails, while the normal path reads `gate_state["emission_gate_bar"]`.
All are optional. Old payloads keep working: scoring is unchanged, so the old
`(1 - root_proportion)` APR path (and every pre-v509 field) works when the new fields are absent.
`SubnetEmaTaoFlow` stays decoded as frozen historical data only
(`subnet_ema_tao_flow`, `subnet_ema_tao_flow_last_block`); it is never used for scoring.

## What changed in scoring and validation, and what did not

- `compute_alpha_apr` gained an optional `validator_alpha_share` argument (a caller-supplied
  fraction of realized validator emission that reaches alpha validators). The Processor does not
  pass it: the weight-only `validator_alpha_share_of_slot` is not the realized share (unused
  miner budget is routed to local alpha validators). `scripts/validate_all_metrics.py` keeps the
  same pre-v481 expected net APR. Non-default APR needs Taostats revalidation first.
- `scripts/validate_chain_assumptions.py` now uses the weights for the **nominal total**:
  `7200 x (validator + miner)` when weights exist (the old `0.82 x 7200` is the default-vector
  value). This matched SN3 (2188/day) and SN44 (4320/day) on 2026-12-24. A validator-share
  difference from `validator / (validator + miner)` is reported as a soft note, not a failure,
  because unused miner budget can raise the realized validator share.
- Incentive burn changed definition (R2, 2026-12-24): `incentive_burn` is
  `MinerBurned[netuid].bits / 2**32` (U96F32 at the snapshot block), not the owner-hotkey
  neuron's metagraph incentive. It is distinct from `emission_weights.shares.burn` (the weight
  burn slot, SN1 = 0) and from `owner_incentive_diagnostic` (diagnostic only). The score uses
  the scalar only; `is_burning` is not a score input.
- Root baseline is now visible: `root_share = min(validator slot, baseline)` is paid off the top
  of the validator slot (source `coinbase/run_coinbase.rs`); it is not `validator_slot x
  root_proportion` for non-default vectors.

## Open risks

- `FlowGateEnabled` can be enabled by root at any block. A snapshot taken while it is false
  cannot be used to assume future flow ranks will matter. Re-run the script and read `gate_state`.
- APR for non-default emission weights is NOT settled. The v602 source shows root is paid
  `min(V, baseline)` (so the old `(1 - root_proportion)` shortcut is not exact), and
  `distribute_emission` routes unused miner budget to alpha validators (so the weight-only
  `validator_alpha_share_of_slot` is not the realized share either). On 2026-12-24 SN3 had a
  weight validator ratio of 17.7% but 70.6% of D>0 metagraph emission, and SN44 73.3% vs 50.0%.
  Revalidate non-default subnets against Taostats before changing `real_apy_percent`.
- The Collector relies on the SDK `runtime_call` decoder for these runtime APIs (installed SDK
  10.5.0; production requirement is 10.3.2). If the metadata decode fails, the new fields are
  omitted rather than guessed, and the old default-vector path still runs. The snapshot script
  uses direct json-RPC and its own SCALE decoders, independent of the SDK.
- `is_default` and the summary's non-default count are heuristics (18/41/41 within 1e-4, no gamma).
- Mechanism-level emission (v495) is still not collected.
- `get_all_emission_gate_info`/flow rows are the read-only view evaluated with `mutate_bar=false`;
  the live emission path may update the stored `EmissionGateBar` on its own cadence.
