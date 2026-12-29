# Snapshot Spine v1: Revision 2 — point-by-point response to the independent Gate 1 review

**Date:** 2026-12-29. **Reviewed report:** output/snapshot-spine-v1-spec-review-2026-12-29.md
(REJECTED). This file maps every BLOCKER and IMPORTANT finding and the Q1-Q8 answers to the
Revision 2 text. Files changed: REQUIREMENTS.md, DESIGN.md, STATE-MACHINE.md, TEST-CONTRACT.md,
REVIEW-QUESTIONS.md (this response added). No code/tests/docs outside the spec directory changed.

## BLOCKERS

| # | Fix in Revision 2 | Where |
|---|---|---|
| **B-1** | Expected set is now read at the pinned block (active-netuid set at the block hash + netuid 0), NOT CONFIG. build_protocol_snapshot takes expected_netuids. Record set = expected union observed rows; every expected netuid has a record incl. netuid 0 / no-credited-flow rows. Required presence: emission_weights, subnet_emission_enabled (absent=true), incentive_burn status=measured; credited_flow/emission_gate_info nullable. Full gate_state field set + field mapping table. Deny-list adds storage SubnetEmissionWeights, SubnetEmissionEnabled, MinerBurned, BlockEmission, EmissionGateBar. v2 None -> shared storage fallback flagged; parts conflict terminal. Measurement gate added. Required tests added. | R2.1,R2.5,R2.9,R2.10,R4.3,R10.6; DESIGN 3.3,3.5,3.6; TEST-CONTRACT 11 |
| **B-2** | S6 (SEALING->VALIDATED) now carries NO candidate/day-map condition. After VALIDATED commits, candidate promotion and day map are separate idempotent steps; a lost candidate condition yields S14 VALIDATED->SUPERSEDED; a lost day-map condition is logged/ignored. Can never be stuck in SEALING. | STATE-MACHINE S6, 2.1, 6.11, 6.12; DESIGN 3.4; test test_seal_candidate_loses_does_not_stick_in_sealing (added) |
| **B-3** | Added terminal SUPERSEDED. S14 VALIDATED->SUPERSEDED when a newer candidate/current exists; S13 PUBLISHING->SUPERSEDED (not "no state change"); S15 PUBLISHING->INVALID. SNAPSHOT_INDEX is retained through VALIDATED/PUBLISHING (removed only at terminal), so controller sweeps can supersede; liveness bound documented. | STATE-MACHINE 1, S13/S14/S15, 2.2, 8.10-8.11; DESIGN 3.4, 6.2; tests test_superseded_validated_reaches_terminal etc. |
| **B-4** | W5/W11 retry-wait writes are now TransactWriteItems with the snapshot-active ConditionCheck (same as claims). On failure the whole transaction cancels: ack, no state write, no delayed message. Sealer re-queries after a W13 conflict and retries the mark (never drops a unit). | STATE-MACHINE W5/W11, 5, 6.6, 6.7; DESIGN 3.9; TEST fault table; test_retry_wait_rejected_after_snapshot_sealing |
| **B-5** | At SEALING (including from DISPATCHING) the sealer first W0-creates every missing expected work row, then W13 dead-letters every nonterminal and adds failed_count. After marking succeeded+failed==expected; INV-3/INV-12 hold; no "missing work unit" loophole. | STATE-MACHINE S5, W0, W13, 6.7; DESIGN 3.4/4.3; test_seal_from_dispatching_with_missing_work_rows_counts |
| **B-6** | Publication inputs frozen once in publication_inputs.json (publication_clock=publication_started_at; frozen market-history window cut at block_timestamp; flow history levels/EMA; active lists) with inputs_sha256; all generated_at/checked_at from the clock; no datetime.now in hashed publication content. On a pointer-match retry, only immutable steps are skipped: ALL stable site files are always rewritten; metadata.json is written last. | R6.7-R6.10; DESIGN 6.3-6.4; test_publish_crash_after_pointer_writes_stable_files; test_publish_retry_is_byte_identical_with_fixed_market_history_and_clock |
| **B-7** | Finalizer flow EMA uses prior snapshot-scoped chain-data objects resolved via SNAPSHOT_DAY#<cycle_date>, never legacy dates; first 30 days only: explicitly labelled legacy_pre_cutover_baseline recorded in publication_inputs; PARTIAL/INVALID/missing prior dates omitted with reason (same as missing day today); source list/block recorded. | R6.8-R6.9; DESIGN 6.3; test_finalizer_flow_ema_uses_snapshot_history_not_legacy_dates; test_finalizer_flow_ema_first_snapshot_labelled_baseline |
| **B-8** | Config: bootstrap writes a valid mode=off item; afterwards missing/malformed/read error is NOT off. Fail closed: log+raise, no legacy action, no state/chain write; never fall back to date path in on; applies to controller/worker/Processor/Finalizer. | R8.1; DESIGN 2.7; test_config_read_error_does_not_fall_back_to_legacy |
| **B-9** | Replaced controller-published LatestCompleteSnapshotAgeHours and NOT_BREACHING. Discovery (independent) publishes PipelineLivenessFindings hourly in all valid modes; alarm tao-pipeline-liveness, threshold>=1, TreatMissingData=BREACHING; findings include no pointer after on_since+60m grace, heartbeat >120m, current age>26h, any snapshot past deadline, VALIDATED/PUBLISHING stuck>12h, legacy ActiveSchedules<50 in off. Covers never-opens, dies after open, stops after publication, first cutover, rollback. | R11.3/R11.6; DESIGN 8.3; test_controller_error_is_alarmed_when_it_never_opens; test_snapshot_stale_alarm_fires_when_metric_missing_at_first_cutover |
| **B-10** | Protocol bytes deterministic: canonical JSON sorted keys/separators, gzip mtime=0, captured_at=snapshot.created_at; sha of exact gzip bytes. On OPEN existing object is adopted by block identity (snapshot_id, block number/hash, schema), SHA computed from actual stored bytes recorded; only rebuild if absent. | R2.3; DESIGN 3.5; test_protocol_gzip_is_deterministic; test_controller_adopts_existing_protocol_object_after_crash_before_s1 |

## Q1-Q8 answers (also REVIEW-QUESTIONS.md)

- **Q1** accepted with all conditions (B-1 mapping, deny-list, v2 fallback, measurement gate).
- **Q2** accepted: retry 0 on rule target, measurement gate, lifecycle corrected; total 375,720
  GB-s stays; extra raw compatibility cost accounted (~<$0.15/month).
- **Q3** accepted with event-time cycle + same-date catch-up (FULL_DAY slot, cutoff 12:00 UTC) and
  18:00 no-op only after 06:00 PUBLISHED.
- **Q4** reworked as B-9: Discovery-published failure findings in the existing alarm slot (not the
  controller-published age; missing data breaching; first-cutover covered; rollback covered).
- **Q5** accepted: pointer + snapshot publication authoritative; stable mixed-read window
  documented; metadata last; retry always rewrites stable views.
- **Q6** accepted: no per-row snapshot_id; optional top-level attrs only if the live-shape
  145-row fixture passes without trim.
- **Q7** shared attempts rejected: per-stage collect_attempts/process_attempts; first-day baseline
  covers Processor previous-day metagraph and Finalizer 30-day flow history.
- **Q8** expanded cohort [0,1,24,35,44,62,109] + shadow publication dry run + baseline wait.

## IMPORTANT findings

| # | Disposition |
|---|---|
| I-1 | Explicit allow/deny list in R4.3, DESIGN 3.6; deny-list includes all global protocol storage; tests raise per name. |
| I-2 | Full gate_state field set listed and chain-data mapping table added (R2.9/DESIGN 3.5). Test for field-set parity at same block. |
| I-3 | Expected set at pinned block (not CONFIG); CONFIG is Discovery view only; expected derives from active set at pin; observed_not_expected for extras. |
| I-4 | Per-stage attempts, W7 can follow collect attempt 3, independent counters; test added. |
| I-5 | Catch-up + Discovery liveness + deadlines; liveness bound for seal. |
| I-6 | incentive_burn measured is a required field (R2.5); validation fails otherwise; ranking rows count == expected; no row drop is allowed. |
| I-7 | Publication re-verifies every derived SHA vs manifest before building; mismatch -> PUBLISHING->INVALID S15, no pointer move. |
| I-8 | Worker raw adoption by identity (snapshot_id/netuid/block) + record actual SHA; no rebuild-equality; collected_at pinned to snapshot.created_at. |
| I-9 | Mode gate in both worker and Processor snapshot branches before budget/chain: off/wrong kind ack no-op; controller stops; re-enable resumes in-flight before deadline. |
| I-10 | Shadow snapshot branch does not write legacy profiles/processed_at/hotkey/CYCLE; legacy path still publishes (clarified). |
| I-11 | Handler order before budget: parse->mode->snapshot/work state->DLQ repair->budget->claim->chain; terminal/unknown no-op has zero budget spend. |
| I-12 | dlq_sent=false repair path before terminal no-op; set/dlq_sent true after success; failure raises. |
| I-13 | W13 deadline does NOT DLQ; it is covered by ConformanceFindings (+liveness). W6/W12 do DLQ. |
| I-14 | Rollback: keep queue redrive untouched; Discovery liveness also covers off (ActiveSchedules<50); compat views include raw all 5 families; in-flight gated by mode; reseed delete/recreate/conflict; no deploy needed for alarm/monitoring (same metric both modes). Full rollback section rewritten 11.5. |
| I-15 | Cohort [0,1,24,35,44,62,109] (0, heavy=24, disabled=35, gate-missing=109, controls); comparator waits for legacy baseline_ready; shadow publication dry run under snapshot prefix. |
| I-16 | IAM additions enumerated: Collector send collection queue+DLQ; Processor send process queue+DLQ; Controller send both; Controller ListSchedules on schedule-group resource ARN (not schedule ARN) + DeleteSchedule on schedule/default/tao-subnet-*; site put status. CDK tests named. |
| I-17 | EventBridge target retry policy explicitly 0 + CDK test; failure handling next hourly index/catch-up; 8 EventInvokeConfigs preserved. |
| I-18 | Lifecycle split snapshot-raw 90d / snapshots 180d; no site snapshot mirror; raw compatibility copies (and doubled raw storage) accounted; estimate revised < $0.15/month. Tests named. |
| I-19 | Top-level RANKING|LATEST snapshot attrs optional; only if exact live-shape 145-row fixture passes guard without trim; fixture test required; per-row stays absent. |
| I-20 | Event time used for cycle; catch-up FULL_DAY slot before cutoff (12:00), own cycle_key; cutover without FULL_DAY does not delete schedules; 18:00 retry if 06:00 fails. |
| I-21 | Pre-cutover live measurement gate R10.6/R13.8 (light build, SN24 etc, seal tick, full pass); no cutover if failed. |
| I-22 | Archive failover order primary then archive; 5h-old block availability check is gate; v2 old block no 429 at concurrency 10; no re-pin. |
| I-23 | is_stale recomputed from block_timestamp by Discovery hourly snapshot_status refresh and consumer helper; metadata has checked_at/max_staleness; immutable publication bytes not rewritten. |
| I-24 | date = cycle UTC date, not block_timestamp; FULL_DAY + SNAPSHOT_DAY keyed by cycle date; no Monday-midnight collision; day-map write separate from S6. |
| I-25 | All Section 6 test names added to TEST-CONTRACT section 11; contradictory old rows corrected (retry-after-SEALING, crash-after-pointer stable rewrite, worker adoption). |

## Minor findings

1. R1.5/DESIGN 3.4: index kept through VALIDATED/PUBLISHING, removed at terminal incl. SUPERSEDED; candidate pointer takes over finalization discovery. Fixed.
2. publication_sha256 defined: sha256 canonical JSON {snapshot_id, block_hash, sorted files sha}; publication_id pub-<snapshot_id>; published_at=publication_started_at. Fixed R6.10.
3. Discovery continues to publish old metrics; PipelineLivenessFindings = 7 custom metrics; no assertion that ActiveSchedules retired. Fixed R11.4/DESIGN 8.4.
4. 32-key set: 31 required + optional owner_incentive; TEST corrected.
5. Existing worst-case test name kept, only asserted value changes (R10.5, TEST).
6. Shadow wording: restriction applies to shadow snapshot branch only; legacy path still publishes under shadow (R8.2/DESIGN 9.1).
7. latest_attempt = latest full/shadow attempt (not protocol-only) (R7.2).
8. Protocol attempt_count increments in OPEN lease claim; retry backoff next hourly tick; limit 3 (R2.7/STATE-MACHINE 3).
9. validation.checked_at = sealed_at; status checked_at is mutable refresh, not hashed content.
10. Condition put IfNoneMatch in both production and moto/fake; no HEAD-only locking.
11. no site snapshot mirror (only overwritten stable files); data/snapshots contract removed.
12. Processor legacy branch rejected in on before budget; explicit.
