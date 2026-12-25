# Phase 2 test fixtures

Committed offline inputs for the realized-emission / MinerBurned / size-guard /
Taostats-validation tests (2026-12-24, after the code-review remediation).

## Ranking size guard (R4)

- `ranking-item-representative.json` + `ranking-item-representative-size.json`: the
  pre-R2 142-row fixture copied from `.kiro/specs/realized-emission-2026-12/fixtures/`.
  AWS item size 330,902 B. Kept as the pre-R2 baseline only; do NOT quote it as the
  current payload size (it predates net_tao_flow_ema and the R2 provenance fields).
- `ranking-item-representative-current.json` + `...-current-size.json`: current-schema
  fixture, same 142 rows plus `net_tao_flow_ema`, `incentive_burn_source`,
  `incentive_burn_block`, `incentive_burn_status` and a representative five-field
  `owner_incentive` diagnostic per row. Exact size 361,574 B (7,066 below the 368,640
  soft limit; 48,026 below 409,600). Without `owner_incentive`: 346,238 B (22,402
  below soft). The reviewer quoted ~357,882 B for a smaller placeholder diagnostic;
  the exact figure depends on the diagnostic field lengths.

## Realized emission golden (R1)

- `realized_emission_golden.json`: real block-pinned SN51 live sample at block
  9,793,581 (hash 0x2e4ffd3d...4b64, spec 602, timestamp 2026-12-24T15:50:24Z),
  captured 2026-12-24 from the archive RPC/websocket (provenance inside the JSON).
  256 neurons; 51 alpha-map entries summing 82.206938308 alpha; 46 root-map entries
  summing 18.031883219; 52 delegate entries; epoch_index 27139, epoch_block 9793496,
  previous_epoch_block 9793136, epoch_spacing 360, tempo 360. This is a recorded
  pinned sample, NOT a reconstruction. One sample is still inconclusive for the
  >=3-distinct-epoch verdict. Not an Appendix A R3 full-tuple golden.
- `sn51-payout-map-pin-9794171.json`: real archive record at block 9,794,171
  comparing the full storage maps (51 alpha entries, 82.2107 alpha; 46 root entries,
  18.0311 alpha) with the incomplete metagraph field (10 non-zero entries, 58.0556
  alpha; 41 entries / 24.155 alpha = 29.4% missing).

## MinerBurned validation (R2)

- `miner_burned_validation_2026-12-24.json`: SN1, SN43, SN44, SN95, SN120 at block
  9,794,193 plus the later SN1 block 9,794,227. `owner_i` is the old owner-UID
  meaning; `miner_burned` is bits / 2**32; `weight_burn_share` is the distinct weight
  burn slot from the protocol snapshot.

## Taostats validation (R5)

- `taostats-validation-2026-12-24.json`: 10 rows = the original 9 (1,3,4,9,35,43,44,95,
  104) plus SN120. Snapshot block 9793581; provider block 9793680 (delta 99); no
  provider hash. Snapshot emission shares/final weights are the block-9793581 values.
  `snapshot.incentive_burn` is now the REAL MinerBurned record at block 9,794,193
  (bits + burn_share + source_block_number), not a provider placeholder: e.g. SN1 bits
  2446799859 -> 0.5696899861 (vs provider 58.35%). SN120 snapshot bits 3491576 and
  provider incentive_burn_pct 0.0811718 (recorded Taostats 0.0008117180 at block
  9,794,193). The SN120 row also carries its provider page block 9794181 and a
  provider_data_updated_at of 17:50:33Z; the other 9 rows are 16:12Z. At delta 99
  the real burn mismatches are WARN (not PASS), not a tautology.

Tests that need a block-aligned (delta 0) or mutated fixture build it in memory
by deep-copy; the committed file is never modified.

- `realized_emission_eligibility_probes.json`: snapshot 9793581 eligibility probe ids: emission-disabled [35,95,104], missing gate rows [109,138,142,143], probe netuids 95 (subnet_emission_enabled_false) and 109 (gate_row_missing).
