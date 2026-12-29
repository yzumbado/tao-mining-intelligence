# Snapshot Spine v1: Test Contract (for the independent test author) — Revision 3

**Date:** 2026-12-29. This file tells the independent test author exactly what to prove before
implementation is accepted. Test code is NOT part of Gate 1. Names below are the contract; a name
may be adjusted by the test author only by recording the replacement in the review notes.

The test author writes tests from this contract and REQUIREMENTS.md only, before reading the
implementation. The implementation must make every listed behaviour pass without weakening a test.

---

## 1. Fixtures (all synthetic, no AWS, no network)

Create under `tests/fixtures/snapshot/` (or factories in `tests/fixtures/snapshot_factories.py`):

| Fixture | Contents |
|---|---|
| `protocol_light_small.json` | schema_version protocol-snapshot/1.0.0, snapshot_id `snap-20261227T00Z-b100`, block_number 100, hash `0xabc`, timestamp, spec 602, gate_state with flow_gate_enabled=false; 3 subnets: netuid 0 (credited_flow null, emission_gate_info null, weights present, incentive_burn measured), netuid 1 (all rows), netuid 2 (gate row absent -> emission_gate_info null; credited_flow row). Includes a null optional row and both measured/missing incentive_burn. |
| `protocol_light_expected_sha.json` | expected_sha256 for sorted [0,1,2] |
| `snapshot_meta_open.json` | SNAPSHOT#...|META item, state OPEN, counters 0, expected count 3, block pin, deadline; no lease |
| `work_unit_pending.json` | PENDING work item for netuid 1 |
| `manifest_complete.json` | expected=3 succeeded=3 missing=0 validation passed |
| `manifest_partial_missing_62.json` | one dead_lettered netuid with failure_code, expected 3 succeeded 2 |
| `manifest_invalid.json` | all succeeded, a check failed with a finding code |
| `legacy_derived_parity.json` | a legacy derived metrics JSON for one netuid (today's ranking row shape (31 required keys plus optional owner_incentive) in a small size) to compare field sets |
| `sqs_work_message.json` / `sqs_process_message.json` | exact bodies from DESIGN 2.6 |
| `ranking_item_145rows_fixture.json` | materialised to confirm no per-row field was added and the item-size guard still passes |

Use existing `tests/conftest.py` path setup; use moto (`mock_aws`) for DynamoDB/S3/SQS in ledger and
handler tests; use a fake RPC object and monkeypatch the chain functions in controller/worker tests.
The fake RPC must record every method called so "no all-subnet API" is asserted on a call log, not
by source grep.

Test locations (new files): `tests/unit/test_snapshot_identity.py`,
`tests/unit/test_protocol_snapshot_light.py`, `tests/unit/test_snapshot_ledger.py`,
`tests/unit/test_snapshot_controller.py`, `tests/unit/test_snapshot_worker.py`,
`tests/unit/test_snapshot_validation_manifest.py`, `tests/unit/test_snapshot_publication.py`,
`tests/integration/test_snapshot_spine_e2e.py`, `tests/properties/test_snapshot_state_machine.py`,
`tests/properties/test_snapshot_manifest.py`, `tests/cdk/test_snapshot_spine_stack.py`.

---

## 2. Unit tests - identity and protocol snapshot

`tests/unit/test_snapshot_identity.py`
- `test_cycle_key_is_utc_hour_floor` - 00:05:59 UTC -> 20261227T00Z; 23:59 -> 20261227T23Z.
- `test_snapshot_id_embeds_cycle_and_block` - `snap-20261227T00Z-b9801685`.
- `test_work_sort_key_is_zero_padded` - netuid 1 -> WORK#0001, 0 -> WORK#0000, 144 -> WORK#0144.
- `test_snapshot_paths_are_snapshot_scoped` - all keys start snapshots/<id>/..., no date.
- `test_expected_sha256_is_sorted_and_stable` - [2,0,1] equals [0,1,2]; changing an int changes sha.
- `test_publication_seq_is_monotonic_across_hours` - 2026122700 < 2026122701 < 2026122800.
- `test_snapshot_id_equals_cycle_plus_committed_block` - opening twice same cycle returns same id.

`tests/unit/test_protocol_snapshot_light.py`
- `test_protocol_payload_roundtrips_through_gzip_and_sha` - read back, sha of bytes equal.
- `test_protocol_validation_accepts_null_gate_and_flow_rows` (fixture: netuid 0, 2).
- `test_protocol_validation_rejects_missing_gate_state`
- `test_protocol_validation_rejects_duplicate_netuid`
- `test_protocol_validation_rejects_block_hash_mismatch`
- `test_protocol_validation_rejects_non_finite_weight_share`
- `test_protocol_validation_requires_parts_and_shares_agree`
- `test_build_protocol_snapshot_uses_finalized_head_not_head` - fake RPC returns different head and
  finalized head; the pin is the finalized block.
- `test_build_protocol_snapshot_uses_one_state_query_storage_at_batch` - exactly one
  state_queryStorageAt call, key set includes SubnetEmissionWeights/Enabled/MinerBurned/EmissionGateBar.
- `test_build_protocol_snapshot_has_no_per_netuid_v2_state_calls` - call log has zero
  get_subnet_emission_weights_v2; <= 12 JSON-RPC calls total.
- `test_build_protocol_snapshot_pins_every_read_to_block_hash` - every method gets block hash (or
  block number for header lookups only).
- `test_protocol_snapshot_is_light_no_v2_enrichment_fields` - no root_baseline_share etc in shared object.
- `test_protocol_snapshot_rejects_duplicate_flow_netuids`
- `test_protocol_snapshot_summary_counts_observed_not_expected` - protocol netuid not in active list
  is not counted missing.
- `test_protocol_snapshot_schema_version_constant`

---

## 3. Unit tests - ledger (moto DynamoDB) and conditional writes

`tests/unit/test_snapshot_ledger.py`
- `test_open_cycle_writes_snapshot_cycle_and_index_atomically` - all three items exist after open.
- `test_second_open_for_same_cycle_returns_existing_snapshot` - no second record; same snapshot_id.
- `test_open_cycle_single_assignment_under_concurrent_attempts` - two different block pins ->
  exactly one snapshot; loser reads winner.
- `test_claim_controller_lease_is_exclusive` - second claim None while lease live.
- `test_controller_lease_reclaimed_after_expiry` - after expiry new token works.
- `test_claim_work_increments_attempt_exactly_once` - claim => collect_attempts + 1 (process_attempts unchanged); repeat while live fails.
- `test_claim_work_rejected_when_attempts_at_limit` - collect_attempts==collect_max_attempts => None (same for process_attempts).
- `test_claim_work_condition_requires_snapshot_active` - SEALING snapshot => claim fails.
- `test_expired_lease_takeover_changes_token` - W3 new token; old token invalid.
- `test_stale_token_completion_returns_false_without_counter_change` - old token cannot W4/W10.
- `test_collect_success_transitions_to_collected_and_increments_collected_count`
- `test_process_success_increments_succeeded_count_once`
- `test_dead_letter_increments_failed_count_once`
- `test_duplicate_completion_does_not_double_count`
- `test_retry_wait_sets_next_attempt_and_does_not_consume_attempt`
- `test_deadline_marking_sets_dead_lettered_and_failed_count_for_all_nonterminal_states`
- `test_transition_out_of_terminal_state_returns_false`
- `test_validated_transition_clears_lease_and_removes_index`
- `test_pointer_commit_rejects_older_cycle` - condition cycle_key < new; older fails, newer wins.
- `test_ensure_work_units_is_idempotent` - second call returns 0 created, 145 present.
- `test_work_state_counts_equal_query_counts` (property style over a generated outcome vector).

`tests/unit/test_snapshot_validation_manifest.py`
- `test_manifest_expected_list_and_sha_roundtrip`
- `test_manifest_missing_reason_codes_are_enumerated` - deadline_exceeded, attempts_exhausted,
  block_unavailable, protocol_snapshot_missing, protocol_sha_mismatch, missing_work_unit,
  result_missing, result_conflict (exact set).
- `test_manifest_counts_come_from_query_not_advisory_counters` - corrupt counters -> INVALID
  count_mismatch; manifest uses the Query count.
- `test_manifest_sha_is_deterministic_and_detects_one_byte` - rebuild same sealed_at -> same
  sha; mutate one byte -> mismatch.
- `test_complete_requires_all_expected_succeeded` - 144/145 -> PARTIAL, never VALIDATED.
- `test_partial_cannot_become_complete` - no transition path; attempting one is refused.
- `test_validation_fails_on_result_block_mismatch`
- `test_validation_fails_on_missing_result_object`
- `test_validation_fails_on_nan_or_missing_required_field`
- `test_validation_accepts_legitimate_null_gate_and_flow_fields`
- `test_validation_findings_have_code_and_netuid_and_publish_conformance_metric`
- `test_shadow_result_is_shadow_complete_and_never_publishable`
- `test_invalid_classification_when_all_succeeded_but_check_fails`

---

## 4. Unit tests - controller

`tests/unit/test_snapshot_controller.py` (moto + fake protocol RPC)
- `test_controller_opens_one_snapshot_per_cycle`
- `test_controller_opens_protocol_only_snapshot_on_non_attach_hours`
- `test_controller_opens_full_snapshot_at_00_05_with_all_active_netuids`
- `test_controller_does_not_use_active_list_if_empty` - no open, log, no exception.
- `test_controller_fetches_protocol_once_and_writes_protocol_key`
- `test_controller_creates_one_work_unit_per_expected_netuid`
- `test_controller_dispatch_sends_every_work_unit_once` (batch sends; count message bodies)
- `test_controller_resumes_dispatch_after_crash_without_duplicate_work`
- `test_controller_advance_after_protocol_write_before_state_cas_uses_same_block`
- `test_controller_does_not_advance_when_snapshot_lease_held`
- `test_controller_seals_when_all_expected_terminal`
- `test_controller_seals_partial_at_deadline_and_marks_missing`
- `test_controller_validation_failure_sets_invalid`
- `test_controller_protocol_failure_retries_same_block_then_failed`
- `test_controller_sets_candidate_only_for_validated`
- `test_controller_sets_day_map_and_removes_index_at_terminal`
- `test_controller_respects_invocation_budget`
- `test_controller_mode_off_returns_disabled_before_budget`
- `test_controller_on_cutover_deletes_all_legacy_subnet_schedules`
- `test_controller_does_not_open_second_snapshot_for_cycle_in_terminal_state`
- `test_controller_sweep_redrives_pending_retry_and_collected_units`

---

## 5. Unit tests - slim worker and Processor

`tests/unit/test_snapshot_worker.py`
- `test_worker_reads_protocol_from_s3_not_chain` - fake RPC call log has no protocol call.
- `test_worker_does_not_call_all_subnet_apis` - fake methods raise on get_all_credited_flow,
  get_all_emission_gate_info, get_flow_params, get_block_emission, get_all_subnets_netuid.
- `test_worker_uses_snapshot_block_for_every_read` - every read's block/hash == pin.
- `test_worker_uses_snapshot_block_for_metagraph_and_delegate_take`
- `test_worker_uses_shared_weights_and_v2_enrichment_checks_parts`
- `test_worker_weight_parts_conflict_is_terminal`
- `test_worker_writes_raw_to_snapshot_prefix_not_date_prefix`
- `test_worker_every_raw_metadata_has_snapshot_id_and_block_hash`
- `test_worker_success_transitions_to_collected_and_sends_process_message`
- `test_worker_ignores_duplicate_delivery_after_success`
- `test_worker_denies_second_claim_while_lease_active`
- `test_worker_rejects_stale_lease_token_completion`
- `test_worker_adopts_existing_raw_object_after_crash_before_state_write`
- `test_worker_rejects_conflicting_existing_object_with_result_conflict`
- `test_worker_missing_protocol_snapshot_is_terminal_protocol_snapshot_missing`
- `test_worker_protocol_sha_mismatch_is_terminal`
- `test_worker_missing_protocol_record_is_terminal`
- `test_worker_null_gate_row_and_null_flow_are_allowed`
- `test_worker_block_unavailable_does_not_repin` - all retry calls use same block hash.
- `test_worker_retry_sets_backoff_60_300_and_republishes_delayed_message`
- `test_worker_third_failure_dead_letters_and_sends_dlq`
- `test_worker_retry_wait_message_before_next_attempt_does_not_claim`
- `test_worker_deadline_expired_does_no_chain_io`
- `test_worker_does_not_mark_legacy_collection_attempt`
- `test_worker_legacy_event_in_on_mode_rejected_before_budget`
- `test_worker_legacy_event_in_off_mode_unchanged`
- `test_worker_unknown_snapshot_is_ack_noop`
- `test_worker_late_message_after_snapshot_terminal_is_noop`
- `test_worker_owner_incentive_diagnostic_still_from_metagraph`

`tests/unit/test_snapshot_processor_branch.py` (new file; mirrors the handler tests)
- `test_processor_snapshot_message_reads_snapshot_scoped_raw`
- `test_processor_snapshot_output_metadata_has_snapshot_id_and_block_hash`
- `test_processor_snapshot_writes_derived_under_snapshot_prefix`
- `test_processor_snapshot_success_marks_work_succeeded_once`
- `test_processor_snapshot_failure_sets_process_retry_wait`
- `test_processor_snapshot_does_not_schedule_next_collection`
- `test_processor_legacy_message_behavior_unchanged`
- `test_processor_snapshot_duplicate_after_success_noop`
- `test_processor_snapshot_uses_previous_snapshot_day_map`
- `test_processor_snapshot_never_uses_legacy_date_path`
- `test_processor_snapshot_metrics_identical_for_same_block_fixture` (no scoring change; golden)

---

## 6. Unit tests - publication / Finalizer

`tests/unit/test_snapshot_publication.py`
- `test_finalizer_selects_candidate_snapshot_not_date_fallback`
- `test_finalizer_no_change_when_no_candidate` (does not read derived date paths)
- `test_finalizer_noops_when_candidate_already_published` (18:00 case)
- `test_publish_claims_validated_and_sets_publishing`
- `test_publish_writes_immutable_publication_under_snapshot_prefix`
- `test_publish_flips_pointer_only_after_all_objects_written`
- `test_pointer_condition_rejects_older_cycle`
- `test_publisher_crash_before_pointer_resumes_same_snapshot`
- `test_publisher_crash_after_pointer_is_idempotent`
- `test_publisher_crash_after_claim_reclaims_after_lease_expiry`
- `test_publish_rejects_partial_snapshot`
- `test_publish_requires_manifest_sha_match`
- `test_publish_is_byte_identical_on_retry` (published_at fixed)
- `test_publish_updates_metadata_snapshot_id_age_and_stale`
- `test_publish_writes_snapshot_status_current_and_latest_attempt`
- `test_publish_writes_compat_date_views_once`
- `test_publish_adds_no_ranking_row_field` (assert the required key set is 31 keys plus optional owner_incentive; no per-row snapshot field)
- `test_ranking_item_size_guard_still_accepts_145_row_item` (top-level snapshot fields only)
- `test_snapshot_123_145stale_is_true_after_26h` (freshness contract)
- `test_publish_does_not_use_wall_clock_for_content`

---

## 7. Integration tests (moto end-to-end, fake RPC)

`tests/integration/test_snapshot_spine_e2e.py`
- `test_snapshot_spine_e2e_complete` - tick -> 3-worker dispatch -> process -> seal -> publish;
  ledger states and pointer; 3/3; metadata snapshot id; no date fallback read.
- `test_snapshot_spine_e2e_one_subnet_fails_then_retry_completes` - one transient failure, retry
  backoff, complete; proves retry works without redoing the snapshot (protocol fetched once, only
  the one subnet re-read).
- `test_snapshot_spine_e2e_partial_keeps_previous_publication` - missing subnet -> PARTIAL;
  pointer still old; status lists missing; old current still served.
- `test_snapshot_spine_e2e_duplicate_deliveries_are_idempotent`
- `test_snapshot_spine_e2e_worker_crash_after_s3_write_recovers`
- `test_snapshot_spine_e2e_controller_crash_mid_dispatch_recovers`
- `test_snapshot_spine_e2e_publisher_crash_recovers`
- `test_snapshot_spine_e2e_lease_expiry_old_token_cannot_complete`
- `test_snapshot_spine_e2e_snapshot_cannot_complete_with_expected_missing`
- `test_snapshot_spine_e2e_complete_blocks_until_all_expected_succeeded`
- `test_snapshot_spine_e2e_deadline_marks_partial_and_never_complete`
- `test_snapshot_spine_e2e_protocol_snapshot_fetched_once`
- `test_snapshot_spine_e2e_worker_all_subnet_call_budget_zero` (instrument fake chain)
- `test_snapshot_spine_shadow_never_moves_pointer`
- `test_snapshot_spine_shadow_compares_field_sets_and_reports_deltas`
- `test_snapshot_spine_cutover_deletes_legacy_schedules_and_guards_legacy`
- `test_snapshot_spine_rollback_rearms_legacy`
- `test_snapshot_spine_mode_off_is_behavior_identical` (existing fixture run)

`tests/integration/test_snapshot_spine_migration.py`
- `test_dark_deploy_mode_off_no_budget_spend`
- `test_shadow_does_not_write_site_or_pointer`
- `test_cutover_first_full_snapshot_expected_set_is_active_list`
- `test_rollback_reseed_ignores_freshness_once_and_clears_flag`
- `test_rolling_back_does_not_publish_in_flight_snapshot`

---

## 8. Property tests (Hypothesis)

`tests/properties/test_snapshot_state_machine.py`
- `test_property_snapshot_only_allowed_transitions` - model from STATE-MACHINE 2/5; generate
  event sequences, apply the model, assert the ledger accepts exactly the model's allowed transitions.
- `test_property_terminal_states_absorbing` - after terminal any event returns False/no state.
- `test_property_no_complete_with_missing` - for any outcome vector, VALIDATED implies every
  expected SUCCEEDED.
- `test_property_work_attempts_never_decrease_and_never_exceed_max`
- `test_property_only_one_live_lease_token` - two simultaneous claims never both succeed.
- `test_property_succeeded_plus_failed_never_exceeds_expected`
- `test_property_counts_match_query_derived_counts` - after any transition sequence.
- `test_property_manifest_covers_exactly_expected` - results = expected set, no dup.
- `test_property_manifest_sha_detects_any_single_byte_change`
- `test_property_snapshot_id_appears_in_every_artifact` - Generate snapshot id -> all builder
  outputs carry it (meta, work, protocol, manifest, validation, publication, metadata).
- `test_property_partial_never_publishes` - model; pointer rejects.
- `test_property_pointer_never_goes_back` - generated publication order -> current seq monotonic.

`tests/properties/test_snapshot_manifest.py`
- `test_property_validation_is_total` - for every binary outcome/check combination, exactly one
  classification (VALIDATED/PARTIAL/INVALID/SHADOW_COMPLETE) is returned, never two.
- `test_property_expected_sha_sha_is_collision_sensitive_on_set`
- `test_property_work_state_counts_sum_to_expected_after_seal`

`tests/cdk/test_snapshot_spine_stack.py` (CDK assertions):
- `test_snapshot_controller_lambda_timeout_memory` (60 s, 256 MB, ARM64, no reserved concurrency)
- `test_snapshot_controller_hourly_schedule_at_minute_5`
- `test_snapshot_controller_has_invocation_budget_key`
- `test_collection_queue_has_snapshot_work_event_source`
- `test_controller_can_list_and_delete_legacy_schedules`
- `test_snapshot_controller_has_needed_sqs_and_bucket_permissions`
- keep the existing name `test_worst_case_lambda_usage_stays_within_free_tier`; change only its asserted value to 375,720 <= 380,000 (do not rename)
- `test_alarm_count_stays_within_free_tier` (remains 10)
- `test_snapshot_stale_alarm_replaces_schedule_alarm`
- `test_async_lambda_retries_disabled` (updated 7 -> 8 EventInvokeConfigs)
- `test_snapshot_lifecycle_rule_expires_180_days`
- `test_no_extra_alarm_or_metric_added`

---

## 9. Fault-injection behavior table (must be tested; maps to names above)

| Injection | Expected finite state | Must NOT happen |
|---|---|---|
| deliver same message twice before claim | 1 claim, collect_attempts=1, other returns claim_lost/no write | double attempt or double S3 write |
| deliver after SUCCEEDED | ack no-op | any write |
| kill worker after S3 Put, before W4 | state stays COLLECTING -> lease expiry -> takeover W3 -> W4 with new token, adopts the existing raw BY IDENTITY (snapshot_id/netuid/block) and records its actual SHA | no rebuild-equality requirement; no duplicate raw; no overwrite conflict; not stuck COLLECTING |
| kill worker before S3 Put | W3 retry; collect_attempts 2; works | lost work |
| let lease expire while old worker completes | old W4 fails; new token commits once | succeeded_count 2 |
| kill controller after S0 before protocol write | next tick resumes same snapshot/block, writes protocol | second snapshot for same cycle |
| kill controller after protocol write before S1 | next tick redoes at same block / reuses same SHA | block changed |
| kill controller after create work units, before all sends | next tick sends only missing dispatch; existing rows not recreated | lost subnet / duplicate work row |
| kill controller after S5 before manifest | next tick rebuilds manifest same bytes; VALIDATED once | state reset to AWAITING |
| kill publisher after upload before pointer | pointer old; retry same snapshot flips | published partial content |
| kill publisher after pointer before PUBLISHED | retry skips only immutable objects, ALWAYS rewrites stable site files (same bytes), sets PUBLISHED; pointer not advanced twice | missing stable rewrite; double pointer advance |
| deliver late message after SEALING | no state write; W5/W11 snapshot ConditionCheck cancels the retry-wait transaction; ack and no delayed message | counter mutation; retry after sealing |
| deadline with pending | W13 marks DEAD_LETTERED deadline_exceeded; PARTIAL | VALIDATED/COMPLETE |
| block state expired | W5 retries same block; W6 BLOCK_UNAVAILABLE; PARTIAL | re-pin to newer block |
| missing protocol object | W6 PROTOCOL_SNAPSHOT_MISSING | all-subnet API call or zero-fill |
| protocol SHA mismatch | W6 PROTOCOL_SHA_MISMATCH | accept payload |
| concurrent second snapshot opener same cycle | one cycle record, one snapshot id | two snapshots |
| budget exhausted | no claim, remains non-terminal -> deadline PARTIAL | silent success or negative count |
| two controller instances overlap | one lease holder; other skip | double transition |

---

## 10. Acceptance gate

Run (test author): the full existing suite plus the new files
(`pytest tests/ -q`), including `tests/cdk` (needs the existing jsii cache env if apply), and
the generator/property seeds must be deterministic (Hypothesis seed fixed for the new properties).
Gate 2 requires all tests green on a single commit with no skipped fault-injection test, the
worst-case CDK test = 375,720 GB-s <= 380,000, alarm count 10, the state-machine transition table
matched by the ledger implementation, and the same-block golden comparison being exactly equal.

If a behaviour table row is contradicted by implementation, the test author files it against the
requirement/invariant ID (R-section / INV) rather than weakening the test.


---

## 11. Revision 2 required test additions (independent review section 6)

These names are part of the Gate 2 contract. The independent test author adds them to the files
above (or a Revision 2 file); they supersede any conflicting old row. All also cover the
BLOCKER fixes B-1..B-10 and Q answers.

Protocol:
- test_protocol_snapshot_includes_expected_netuid_without_credited_flow
- test_protocol_snapshot_netuid_0_record
- test_protocol_snapshot_carries_full_gate_state_field_set
- test_protocol_snapshot_carries_every_legacy_protocol_field
- test_protocol_gzip_is_deterministic
- test_controller_adopts_existing_protocol_object_after_crash_before_s1

State machine:
- test_retry_wait_rejected_after_snapshot_sealing
- test_seal_from_dispatching_with_missing_work_rows_counts
- test_superseded_validated_reaches_terminal
- test_superseded_publishing_reaches_terminal
- test_seal_candidate_loses_does_not_stick_in_sealing
- test_day_map_midnight_collision_does_not_cancel_seal

Publication:
- test_publish_crash_after_pointer_writes_stable_files
- test_publish_retry_is_byte_identical_with_fixed_market_history_and_clock
- test_publication_verifies_each_derived_sha
- test_publisher_lease_expiry_old_publisher_cannot_write_stable_site
- test_publication_sha_is_defined_and_stable

Finalizer inputs:
- test_finalizer_flow_ema_uses_snapshot_history_not_legacy_dates
- test_finalizer_flow_ema_first_snapshot_labelled_baseline
- test_publication_rejects_legacy_date_fallback

Migration and modes:
- test_config_read_error_does_not_fall_back_to_legacy
- test_shadow_does_not_write_legacy_profiles_or_cycles
- test_shadow_legacy_finalizer_still_publishes
- test_worker_snapshot_message_in_mode_off_is_noop
- test_processor_snapshot_message_in_mode_off_is_noop
- test_rollback_restores_monitoring_or_documented_deploy
- test_rollback_compat_views_include_raw_inputs_needed_by_legacy

Operations:
- test_controller_error_is_alarmed_when_it_never_opens
- test_snapshot_stale_alarm_fires_when_metric_missing_at_first_cutover
- test_controller_eventbridge_retry_policy_zero
- test_controller_uses_event_time_for_daily_attach
- test_daily_attach_catch_up_after_missed_0005
- test_cutover_outside_anchor_does_not_delete_schedules_without_attach

Queues/IAM:
- test_dlq_send_failure_retries_from_dead_lettered
- test_deadline_partial_alarm_coverage
- test_collector_has_collection_queue_and_dlq_send
- test_processor_has_process_queue_and_dlq_send
- test_controller_list_schedules_uses_schedule_group_resource
- test_sqs_visibility_timeouts_exceed_lambda_timeouts

Cost/storage:
- test_snapshot_raw_lifecycle_is_90_days_or_costed
- test_site_bucket_has_no_snapshot_mirror (no site-bucket snapshot mirror is ever written; only stable overwritten files; replace the obsolete mirror-lifecycle name)
- test_ranking_item_145_rows_with_live_field_set_stays_under_soft_limit

Shadow:
- test_shadow_cohort_includes_netuid_0_and_heavy_subnet
- test_shadow_comparison_waits_for_legacy_baseline
- test_shadow_publication_dry_run_never_moves_pointer_or_site

Worker:
- test_worker_denies_global_protocol_storage_reads
- test_worker_v2_unavailable_falls_back_or_retries_as_specified
- test_collect_third_attempt_still_allows_process_claim

Additional required tests invented by the spec revision:
- test_protocol_expected_set_comes_from_block_pinned_active_set
- test_protocol_snapshot_union_expected_and_observed_rows
- test_controller_claim_open_increments_attempt_count_once
- test_controller_does_not_delete_legacy_schedules_without_full_day_slot
- test_controller_heartbeat_written_every_tick
- test_discovery_liveness_findings_include_heartbeat_age_and_missing_pointer
- test_discovery_liveness_uses_legacy_active_schedules_when_off
- test_publication_inputs_captured_once_and_reused
- test_publication_clock_is_publication_started_at
- test_publication_inputs_include_flow_history_sources_and_partial_reasons
- test_publication_rejects_changed_derived_after_validation
- test_publication_always_rewrites_stable_views_on_pointer_match
- test_metadata_json_last_and_written_on_retry
- test_publication_sha_is_stable_and_pointer_crash_matches
- test_processor_writes_no_legacy_profile_in_shadow
- test_worker_protocol_read_uses_snapshot_cache_same_id
- test_worker_adopts_existing_owned_object_by_identity_not_rebuild
- test_deadline_w13_does_not_send_dlq
- test_dlq_repair_before_terminal_noop
- test_config_treats_missing_after_bootstrap_as_error_not_off
- test_snapshot_mode_mismatch_is_noop_before_budget
- test_worker_global_storage_deny_list_includes_BlockEmission_and_EmissionGateBar
- test_protocol_v2_none_falls_back_with_flag
- test_protocol_v2_parts_conflict_terminal
- test_ranking_rows_equals_expected_after_validation
- test_incentive_burn_missing_is_not_validated (applies to a non-root expected netuid; netuid 0 uses the R2.5 not_applicable root policy)
- test_sealer_requeries_after_w13_condition_conflict
- test_snapshot_index_retained_through_validated_and_publishing
- test_publication_inputs_sha_in_manifest_and_publication_record
- test_flow_history_omits_partial_prior_dates_with_reason
- test_clock_consumer_stale_recompute_despite_frozen_metadata

Also: change old attempt assertions to per-stage counters (collect_attempts/process_attempts), and
add tests for collect_attempts=3 then process claim. No test may assert a shared attempts field.



---

## 12. Revision 3 required test additions (targeted re-review fixes)

Root netuid-0 policy and presence gate:
- test_netuid0_emission_weights_from_v2_when_storage_null
- test_netuid0_incentive_burn_not_applicable_burn_share_0_keeps_row
- test_non_root_missing_weights_or_burn_is_invalid
- test_live_presence_gate_checks_all_expected_netuids
- test_netuid0_root_policy_manifest_status_and_quality_flag
- test_netuid0_terminal_burn_not_applicable_does_not_skip_ranking_row

Invalid candidate recovery:
- test_invalid_candidate_clears_candidate_and_restores_prior_valid
- test_s14_ignores_invalid_candidate
- test_finalizer_handles_invalid_candidate_explicitly
- test_previous_valid_candidate_publishes_after_newer_invalid
- test_invalid_candidate_does_not_supersede_older_validated
- test_candidate_pointer_never_points_at_invalid_after_repair

Flow window (includes current cycle date directly):
- test_flow_window_includes_current_cycle_date_directly
- test_flow_window_does_not_require_current_day_map
- test_flow_window_prior_29_dates_resolved_via_snapshot_day
- test_flow_window_ema_unchanged_when_day_map_missing

Price window frozen at publication clock:
- test_price_window_uses_publication_clock_not_block_timestamp
- test_price_window_frozen_values_reused_on_retry
- test_publication_clock_window_preserves_legacy_7d_semantics

Discovery IAM / status refresh:
- test_discovery_has_site_bucket_get_put_and_delete_schedule
- test_discovery_status_refresh_read_modify_write
- test_discovery_status_refresh_preserves_latest_attempt

Bootstrap ordering:
- test_bootstrap_config_item_exists_before_new_code_can_be_invoked
- test_missing_config_after_bootstrap_fails_closed

Finalizer workload / cost:
- test_finalizer_publication_gate_includes_870_write_compat_path
- test_finalizer_publication_fits_120s_or_split_fallback
- test_s3_put_request_cost_included_in_estimate
- test_finalizer_compat_copy_split_or_backfill_documented

FULL_DAY shadow/full cutover timing:
- test_cutover_after_shadow_attach_waits_next_utc_date
- test_full_day_shadow_slot_not_convertible_documented
- test_cutover_requires_mode_on_before_attach_tick

Minor:
- test_state_count_is_13
- test_dlq_message_attributes_use_stage_attempts
- test_no_site_snapshot_mirror_is_written

