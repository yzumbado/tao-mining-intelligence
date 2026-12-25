# Spec: realized emission, current Incentive Burn, ranking size guard (2026-12), revision 3

Revision 2 addressed output/phase2-spec-review-2026-12-24.md. Revision 3 addresses the focused re-review output/phase2-spec-review-revision2-2026-12-24.md (fixture size reconciled to 330,902; R2 Collector timing gate; two minors).

## Files

- requirements.md: normative requirements R1, R2, R4, R5, R6 + definitions, evidence, acceptance; R3 is Appendix A (DEFERRED).
- design.md: implementation design; reviewed revision.
- evidence-2026-12-24.md: read-only pilot probe (not a fixture).
- REVISION-2.md: point-by-point response to every BLOCKER / IMPORTANT / minor finding of the first review.
- REVISION-3.md: response to the re-review: size reconciliation, R2.7 Collector timing gate, self_mining_risk detail removed, R5.4a no-hash path.
- fixtures/ranking-item-representative.json: committed 142-row RANKING|LATEST size fixture (330,902 bytes).
- fixtures/ranking-item-representative-size.json: measured size and contributions.
- fixtures/README.md: fixture provenance and corrected AWS accounting.

## Scope of this phase (exactly)

| ID | In this phase | What |
|---|---|---|
| R1 | YES, local read-only only | realized-emission split study script + pure helper; no production path, no R1 Collector reads |
| R2 | YES | Incentive Burn = on-chain MinerBurned[netuid].bits / 2**32 in snapshot, derived and ranking (owner I only as separate diagnostic; score/order changes need product sign-off); adds the only Collector read (MinerBurned + get_block_hash) into the existing protocol asyncio gather, with the R2.7 SN62 timing gate |
| R3 | DEFERRED | APR/ranking rewire Appendix A only; NO Collector payout reads, raw artifact or Processor wiring |
| R4 | YES | DynamoDB RANKING|LATEST size guard: AWS-accurate estimator, soft 368,640 B, hard 409,600 B, trim ladder, deep copy, refusal |
| R5 | YES | local Taostats validation script + offline fixture |
| R6 | YES | offline tests, live commands, docs, cost check, rollback |

Key corrections from the rejected first draft:
- Incentive Burn is MinerBurned, NOT Incentive[netuid][owner_uid] (SN44 and SN120 disprove the old definition).
- R3 is not in this phase: no Collector payout-map read or Processor APR wiring is authorized. R2 still adds one MinerBurned Collector read (R2.7 timing gate).
- The share-ratio-only golden table was wrong (it ignored the numerator change) and is replaced by the Appendix A full-tuple requirement.
- R1 requires 3 distinct epoch indices (not 3 blocks); missing Delegates defaults to 0.18; R5 is block-aligned-only for FAIL and provisional WARN otherwise; the R4 estimator uses AWS Map/List accounting (3 per container + 1 per element), has a defined soft boundary and a deep-copy guarantee; the size fixture is committed because output/ is gitignored.
