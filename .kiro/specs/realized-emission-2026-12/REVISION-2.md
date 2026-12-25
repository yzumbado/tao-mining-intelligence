# Revision 2 response to the independent spec review (2026-12-24)

Source: output/phase2-spec-review-2026-12-24.md (verdict REJECTED). Every BLOCKER is fixed; IMPORTANT and minor items are addressed below. No production code, test, or docs outside this directory were changed.

## BLOCKERS

| # | Finding | Fix in this revision | Where |
|---|---|---|---|
| B1 | Incentive Burn misdefined as owner I | incentive_burn = MinerBurned[netuid].bits / 2**32; owner I[owner_uid] is only owner_incentive_diagnostic; SN44 (owner I 1.0, MinerBurned 0, Taostats 0.00) and SN120 (owner I 0, MinerBurned 0.0008129459, Taostats 0.0008117180) are counterexamples; SN120 added to validation; the old incentive_burn claim removed; score/order change explicit with product sign-off and revalidation; old owner-I negative tests required | requirements 1, 2.5, R2.1-R2.6; design 2; evidence 2 |
| B2 | R3 not authorized; no timing evidence | R3 is DEFERRED / Appendix A only; no Collector payout reads, no raw artifact, no Processor wiring, no golden test, no validate_all_metrics change; Appendix A quantitative gate: end-to-end Collector at SN62 + sample, p95 <= 24 s of 30 s, memory margin, same-block checks; mg.alpha_dividends_per_hotkey incomplete warning (51 entries 82.2107 vs 10 entries 58.0556, 29.4% missing); R6.4 says R3 is not part of this phase | requirements 0, R3, R6.4, Appendix A; design 0, 6; evidence 3 |
| B3 | Golden change table wrong denominator | share-ratio table deleted. Full-tuple requirement (total_val_emission, alpha_staked_validators, legacy take, A_gross, V_gross, r_alpha, effective take, old gross/net formula, new gross/net formula) in Appendix A; pilot numerator-level numbers replacing it (SN51 -35.3%, SN44 +48.2%, 135 -50.2%, 120 -86.4%, 114 -99.5%, 8 +2.7%, 1 0, 3 -100%); no golden tests in this phase | requirements 1.2, Appendix A.4; design 6 |

## IMPORTANT

| # | Finding | Fix |
|---|---|---|
| I1 | 3 blocks not 3 samples | Require >= 3 distinct epoch_index values (SubnetEpochIndex/LastEpochBlock) per subnet plus >= 2 UTC dates; record epoch_index and epoch_block; default block list must be checked for distinct epochs |
| I2 | median ratio times another sample V_gross | Study verdict may use medians/spread only; any production value must be ONE same-block tuple; never mix median with another sample amounts |
| I3 | missing Delegates default 0.18 | Delegates[h]/65535, missing = 11796/65535 = 0.18 (DefaultDelegateTake), never 0; read at the sample block for every hotkey in either payout map; do not reuse the unpinned Collector delegate_take; test |
| I4 | R5 overfit tolerances / contradictory FAIL-WARN | FAIL only when block_delta == 0 and hash agrees (or state re-read at provider block), or structural snapshot invariant. Non-zero drift = WARN/SKIP, no 360-block/57-minute hard window. Tolerances provisional WARN until >= 3 timestamps on >= 2 dates; 0.05 pp killed (SN1 moved 1.38 pp over 513 blocks). Missing snapshot field = FAIL; missing provider field = WARN provider_shape_changed; gate change = separate ABORT. Exact provider payload paths named (queryKey emissionShares state.data; dtaoSubnetPools items[0].incentive_burn; rendered cards) |
| I5 | R4 estimator not AWS accounting | Corrected: 3 bytes Map/List container once, +1 per element, nested names; measure post-_float_to_decimal final item after metadata. Committed fixture: 330,902 bytes (142 rows), not the old 335.5/347.4 overcount. Old sizes declared superseded |
| I6 | R4 undefined trim boundary, mutation trap, metadata ordering | ONE policy: write only <= 368,640; after the full ladder if > soft, raise before put (no soft..hard band). Metadata only after a trim; recompute size after metadata (fixed-point); exact names ranking_size_bytes, ranking_trimmed_fields, ranking_detail (= S3 derived/rankings get_date_path), gate_state_shared. Deep-copy only; S3 and input list unchanged (test). Hoist by value equality, skip if any row lacks/differs. Trim only DynamoDB copy |
| I7 | validator_alpha_share semantics; changed validator_emission_daily meaning | Confirmed semantically in the deferred Appendix A: validator_alpha_share = r_alpha = A_gross/V_gross (pre-take gross), validator_emission_daily = V_gross*7200/tempo with a paired-argument contract, never r_alpha_emission with V_gross or vice versa; effective_take = 1-A_obs/A_gross; test validator_emission_daily > A_gross when root > 0; consider a new compute_realized_alpha_apr |
| I8 | R2 changes scores/order | Explicit now: R2 replacement of incentive_burn changes attractiveness_score and order; requires product sign-off and before/after revalidation; test that only incentive_burn changed the score |

## MINOR

- reroute threshold now written as reroute_abs / S_epoch > max(0.05*s_alpha_weight, 0.005).
- epoch spacing and annualisation validity: record epoch_index, epoch_block, spacing; 7200/tempo only if spacing within 10% of tempo; T_E/(V+M)=tempo is a consistency check, not cadence.
- existing collector delegate_take is not this take: pinned Delegates read for every payout-map hotkey.
- mg.owner_hotkey + mg.hotkeys.index(owner) same-metagraph call; missing owner -> null status.
- role partition made disjoint: validators_only, miners_only, dual_role, other; owner_neuron a boolean overlap flag; earning_miners kept separate.
- root map must be queried directly (no metagraph runtime API).
- module interface now explicit dataclasses: anchor/source_blocks/epoch_index/epoch_block/spacing/mechanism fields/status/reasons/missing_fields.
- block-delta 0 requires block hash agreement, not just same height; otherwise labelled approximate.

## Files added/changed in revision 2

- rewritten: requirements.md, design.md, evidence-2026-12-24.md, README.md
- added: REVISION-2.md, fixtures/ranking-item-representative.json, fixtures/ranking-item-representative-size.json, fixtures/README.md
