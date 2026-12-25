# Revision 3 response: re-review APPROVED WITH CHANGES (2026-12-24)

Source: output/phase2-spec-review-revision2-2026-12-24.md. This revision makes the two required IMPORTANT edits and the two minors. No production code, test, docs outside this directory, or git state changed.

## 1. IMPORTANT: fixture size reconciliation (review 2.1)

The committed fixture really is 330,902 bytes, not 328,743. Root cause: revision 2 special-cased number zero to 1 byte; AWS number size is ceil(significant digits/2)+1 and zero has one significant digit, so its size is 2. With len(Decimal(str(v)).normalize().as_tuple().digits) as the digit count the total is 330,902.

- requirements.md (evidence table, R4.1, R4.5, DoD, open question), design.md 3.1/3.4, evidence 4, README.md, fixtures/README.md and fixtures/ranking-item-representative-size.json all now say 330,902 bytes (323.1 KiB). Headroom: 78,698 to 409,600 and 37,738 to 368,640 (was 80,857 / 39,897).
- Contributions now sum exactly: gate_state 101,672; emission_weights 61,209; emission_gate_info 53,521; credited_flow 30,285; base 84,215 = 330,902. The field buckets include their 1-byte per-map-element overhead; base includes top-level names and containers.
- The byte convention is stated in R4.1, design 3.1 and fixtures/README: Decimal(str(v)).normalize().as_tuple().digits; zero counts as one digit -> size 2. The two historical mentions of 328,743 are labelled as the wrong revision-2 value only.
- fixtures/ranking-item-representative-size.json was regenerated from the fixture and asserts component sum == total; it also records the number_rule.

## 2. IMPORTANT: R2 Collector read timing and scope sentence (review 2.2)

- requirements R2.7 added: the MinerBurned read and get_block_hash MUST go in the existing _collect_protocol_fields asyncio.gather round, and before deploy a REAL Collector invocation for SN62 plus one normal subnet must be recorded via CloudWatch duration/max memory/completion, both under the unchanged 30 s / 1024 MB with margin. If not shown, do not ship the Collector read (protocol_snapshot.py only; no scoring change). Reviewer's non-Lambda probe (cold 1.69 s, warm 0.18-0.19 s) is recorded as a warning, not acceptance.
- design.md 2.3/2.6 changed: read goes in the existing gather (one coroutine: block hash then MinerBurned at that hash); records protocol_block_number (not the metagraph block); timing gate is 2.6.
- R1.1 now says no R1 Collector or Processor change; R2 adds only the MinerBurned read + get_block_hash (R2.7). R6.4 says no payout-map reads and names R2's read the only Collector change. Definition of done corrected. README line 'no Collector/Processor change' reworded to 'no Collector payout-map read or Processor APR wiring'.

## 3. MINOR: self_mining_risk detail field (review 2.3)

Deleted from the R4.4 trim ladder and design 3.3 algorithm. The ranking row has only the numeric self_mining_risk (handler.py:321); it is now explicitly in the never-drop list.

## 4. MINOR: provider block hash (review 2.4)

Requirements R5.4a and design 4.3 add the normative no-hash path: when Taostats exposes only a block number/timestamp and block_delta==0, call chain_getBlockHash(provider_block_number), re-read the snapshot fields at that hash with the block-pinned readers, compare to the provider, record the RPC hash as alignment hash and provider_hash null; this makes the alignment delta 0 and FAIL is allowed. If the RPC cannot serve that block -> WARN/SKIP. If the provider exposes a hash, record both and require equality; same-number snapshots must confirm chain_getBlockHash equals the snapshot hash; mismatch WARN.
