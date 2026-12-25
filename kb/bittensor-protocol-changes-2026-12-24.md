# Bittensor protocol changes affecting metric collection

Research date: 2026-12-24. Live chain check: specVersion **602**, block 9,793,258.

Scope: official RaoFoundation/subtensor release notes v440 through v602 (53 releases), the credited-flow design document, and the current Subtensor storage reference. Only changes that affect what we collect or how we interpret it are listed here.

## Bottom line

The collection code is built on several pre-v440 assumptions that no longer hold:

1. Emission is no longer a simple stake-flow / price-share calculation. v440 added a Hill price gate, v481 added per-subnet emission weights, and v509/v600 added a credited-flow gate. Live `PriceGateEnabled=true`, `FlowGateEnabled=false`, and `FlowPriceMaturityLambda=1.0`.
2. `SubnetEmaTaoFlow` is frozen. Its last update block is 8,466,530 and its only writer has been dead code since v421. Do not use it as a current signal.
3. A new credited-flow accounting system exists since v509: `FlowNet`, `FlowUnmatured`, `SubnetInitialFunding`, and runtime APIs such as `get_credited_flow`, `get_emission_gate_info`, and `get_flow_params`. We collect none of it yet.
4. Per-subnet emission weights are live. **60 of 143** returned `SubnetEmissionWeights` vectors differ from the old `[0, 0, 0.18, 0.41, 0.41]` split. Our old reward-model / burn / validator-share assumptions need review.
5. The container pins Bittensor SDK 10.3.2 while PyPI's latest release is 11.3.17. The runtime is much newer; new runtime-API reads probably need SDK work or direct RPC.

## Live chain settings checked on 2026-12-24

| Setting | Live value | Meaning |
|---|---:|---|
| specVersion | 602 | current runtime |
| FlowGateEnabled | false | v509 flow gate is not active |
| PriceGateEnabled | true | v440 Hill price gate is active |
| FlowPriceMaturityLambda | 1.0 | maturity discount on effective price is on |
| FlowGateTemperature | 50 | flow-gate sigmoid temperature |
| EmissionBarRank | 48 | release default was 32; live value differs |
| EmissionBarQuantile | 0.75 | release default was 0.61 |
| EmissionGateExponent | 3.0 | Hill exponent |
| EmissionGateBar | 0.00578036 | current price-gate bar |
| FlowDecayRate | 432000 blocks | 60-day flow decay |
| FlowMaturityRate | 216000 blocks | 30-day flow maturity |
| FlowStartBlock | 9750434 | block at which v509 credit accounting started |
| BlockEmission (storage) | 1.0 TAO | stale; current emission from issuance is 0.5 TAO/block |

Other live observations:

- `SubnetEmaTaoFlow` for SN1, SN9 and SN43 all carry block 8,466,530, while the head block was 9,790,830. The field was last updated around runtime v421.
- A sample `SubnetTaoFlow` value is a signed cumulative integer in RAO and changes every day. Its daily difference is usable current flow.
- Example `SubnetEmissionWeights`: SN3 has `[0.696, 0, 0, 0.054, 0.25]` in `[burn, recycle, owner, validator, miner]` order, not the historical 18/41/41 split.
- `FlowNet[1]` was -17,535,236,433 RAO at the check; v509 credit accounting is recording.

## Material release history

| Release | Date | Change | Why we care |
|---|---|---|---|
| v440 | 2026-07-27 | Hill price-gated emission (`EmissionBarQuantile`, `EmissionGateExponent`, `EmissionGateBar`) | Emission shares no longer follow early dTAO flow allocation. Do not reconstruct shares from price alone; use realized metagraph emission. |
| v481 | 2026-10-19 | Per-subnet `[burn, recycle, owner, validator, miner]` emission weights; root paid its baseline share from the validator slot | Affects validator/miner/owner/burn interpretation, APR, and incentive burn. 60/143 live vectors are non-default. |
| v495 | 2026-11-24 | Up to 16 Null consensus mechanisms per subnet; UID budget independent of mechanism count | Per-mechanism emissions may need separate collection if mechanism-level analysis is required. |
| v499 | 2026-12-05 | Sum stored emission across mechanisms | Confirms aggregate metagraph emission is the right per-subnet total after the v495 upgrade. |
| v508 | 2026-12-16 | Exact RAO alpha conservation; reconcile `SubnetAlphaOut` | Supply inputs used by root-proportion math are cleaner; keep reading the fields fresh. |
| v509 | 2026-12-18 | Credited-flow accounting (`FlowNet`, `FlowUnmatured`, `SubnetInitialFunding`), flow gate, maturity lambda, runtime APIs | New live inputs we do not collect yet. Flow gate starts disabled; accounting records immediately. |
| v600 | 2026-12-18 | Flow gate ranks by signed credited TAO divided by sqrt(SubnetTAO) | Use the new weighted rank if we model or consume the flow gate; raw TAO rank is wrong. Gate is still off live. |
| v601 | 2026-12-21 | Locked buy-long collateral and tunable fees | Lending-market changes; low impact on current subnet rankings. |
| v602 | 2026-12-22 | `redeem_basket`, slice preview API, TypeScript SDK and registration-decay caching | Mostly basket/CLI performance. No current ranking-field change. |

Other releases in the window are mostly CI, SDK, CLI, lending and state cleanups. They did not alter the fields used by the current ranking score.

## Changes made to our data path on 2026-12-24

- `subnet_ema_tao_flow` parsing now unwraps the scale_info wrapper, decodes the I64F64 bits (divide by 2^64), and stores `subnet_ema_tao_flow_last_block`. It remains historical data only; nothing scores from it.
- The Finalizer's net-flow EMA now uses daily differences of cumulative `SubnetTaoFlow`, converted from RAO to TAO, across the available snapshots in a 30-day window. The live payload stays 143 nonzero values on 2026-12-24; ranking includes `net_tao_flow_ema`.
- `taoflow_health` reads the latest 8 days of stake and emission history from DynamoDB. It is no longer called with empty lists.
- The validation gate now uses the same canonical miner set as the Processor (excludes the owner burn neuron) and compares against snapshot-block alpha prices. All 5 reference subnets pass.

## Adaptation backlog

1. **P0: Collect v509 flow accounting and gate state.** Read `FlowNet`, `FlowUnmatured`, `SubnetInitialFunding`, `FlowStartBlock`, and the gate flags/temperature/lambda. Prefer the v509 `SubnetInfoRuntimeApi` reads (`get_credited_flow`, `get_emission_gate_info`, `get_flow_params`); they give derived fields such as credited flow and rank. Storage/runtime API only, do not write chain state.
2. **P0: Read `SubnetEmissionWeights` for every subnet.** Use the slots to compute actual burn/owner/validator/miner shares. At least 60 of 143 subnets are non-default. Revisit `compute_incentive_burn`, validator share, root baseline, and APR validation assumptions against these vectors.
3. **P1: Replace reliance on the stale `BlockEmission` storage item.** It reads 1.0 TAO while the issuance-derived emission is 0.5 TAO/block. Use `get_block_emission` logic / official docs; our current `block_emission_tao` field is unused, but wrong.
4. **P1: Review v481 root baseline math for non-default emission weights.** The current APR applies `(1 - root_proportion)` to realized validator emissions. Check whether that still holds when the validator slot V is changed and root is paid `min(V, baseline)` from that slot. Revalidate against Taostats for non-default subnets before trusting their APR ranking.
5. **P1: Plan the SDK upgrade.** Container pins bittensor 10.3.2; latest PyPI is 11.3.17. Upgrade and pin a tested 11.x release, then use the v509 runtime APIs directly.
6. **P2: Inspect mechanism-level data.** Our metagraph per-subnet emission sum is correct after v499, but per-mechanism allocation and weight delegation (v494/v495) need separate collection if they become a ranking input.
7. **P2: Keep the flow gate off assumption visible.** `FlowGateEnabled` is currently false. If root enables it, predictions based on price alone will be wrong. The collector should record the flag every day and the ranking docs should mention it.

## Sources

- [RaoFoundation/subtensor releases, v440-v602](https://github.com/RaoFoundation/subtensor/releases)
- [v440 emission gate](https://github.com/RaoFoundation/subtensor/pull/2990)
- [v481 emission weights and root baseline](https://github.com/RaoFoundation/subtensor/pull/3254), [v481 root off the top](https://github.com/RaoFoundation/subtensor/pull/3264)
- [v509 gated flow emissions](https://github.com/RaoFoundation/subtensor/pull/3501), [v600 square-root pool scaling](https://github.com/RaoFoundation/subtensor/pull/3511)
- [credited-flow design document](https://github.com/RaoFoundation/subtensor/blob/main/docs/design/credited-flow.md)
- [Subtensor storage: SubnetEmaTaoFlow](https://subtensor.com/reference/subtensormodule/storage/SubnetEmaTaoFlow)
- [Subtensor storage: SubnetTaoFlow](https://subtensor.com/reference/subtensormodule/storage/SubnetTaoFlow)
- [Bittensor emissions and halvings](https://www.bittensor.com/docs/concepts/emissions)
- [Bittensor emission weights](https://www.bittensor.com/docs/concepts/emission-weights)
