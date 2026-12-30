"""Manifest, validation, publication inputs and staleness helpers."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.snapshot import ids
from src.snapshot import protocol as protocol_mod

MANIFEST_SCHEMA_VERSION = "snapshot-manifest/1.0.0"
VALIDATION_SCHEMA_VERSION = "snapshot-validation/1.0.0"
MISSING_REASON_CODES = {
    "deadline_exceeded", "attempts_exhausted", "block_unavailable",
    "protocol_snapshot_missing", "protocol_sha_mismatch", "missing_work_unit",
    "result_missing", "result_conflict",
}
VALIDATION_CHECKS = (
    "block_identity", "expected_identity", "coverage", "complete_results",
    "result_present", "result_identity", "protocol_hash", "required_fields",
    "protocol_field_set", "counts", "hash_integrity", "ranking_rows", "freshness",
)
REQUIRED_DERIVED_FIELDS = (
    "deregistration_risk", "competitive_density", "emission_trend", "roi_estimate",
    "reward_distribution", "taoflow_health", "churn", "validator_landscape",
    "self_mining_risk", "concentration_risk", "incentive_burn",
    "real_apy_percent", "alpha_apr_gross_percent", "root_proportion",
)
CHAIN_PROTOCOL_REQUIRED_FIELDS = (
    "gate_state", "emission_weights", "subnet_emission_enabled",
    "credited_flow", "emission_gate_info", "incentive_burn",
    "emission_gate_bar", "block_emission_tao", "block_emission_storage_tao",
    "protocol_block_number", "protocol_block_hash",
)


def canonical_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _parse_iso_lenient(value: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(value))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        match = re.match(
            r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})([+-]\d{2}:\d{2}|Z)?$",
            str(value),
        )
        if not match:
            return None
        year, month, day, hour, minute, second, offset = match.groups()
        try:
            base = datetime(int(year), int(month), int(day), tzinfo=timezone.utc)
            base += timedelta(hours=int(hour), minutes=int(minute), seconds=int(second))
            if offset and offset != "Z":
                sign = 1 if offset[0] == "+" else -1
                oh, om = offset[1:].split(":")
                base -= sign * timedelta(hours=int(oh), minutes=int(om))
            return base
        except ValueError:
            return None


def compute_staleness(block_timestamp: str, checked_at: str, max_hours: float) -> bool:
    block = _parse_iso_lenient(block_timestamp)
    checked = _parse_iso_lenient(checked_at)
    if block is None or checked is None:
        return False
    age_hours = (checked - block).total_seconds() / 3600.0
    return age_hours > float(max_hours)


def age_hours(block_timestamp: str, checked_at: str) -> float:
    block = _parse_iso_lenient(block_timestamp)
    checked = _parse_iso_lenient(checked_at)
    if block is None or checked is None:
        return 0.0
    return max(0.0, (checked - block).total_seconds() / 3600.0)


def _finite(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def reason_code_for(work: Optional[dict]) -> str:
    if not work:
        return "missing_work_unit"
    code = str(work.get("failure_code") or "")
    state = work.get("state")
    if code:
        lowered = code.lower()
        if lowered in MISSING_REASON_CODES:
            return lowered
        if code == "BLOCK_UNAVAILABLE":
            return "block_unavailable"
        if code in ("PROTOCOL_SNAPSHOT_MISSING",):
            return "protocol_snapshot_missing"
        if code in ("PROTOCOL_SHA_MISMATCH",):
            return "protocol_sha_mismatch"
        if code in ("RESULT_CONFLICT",):
            return "result_conflict"
        if code in ("deadline_exceeded",):
            return "deadline_exceeded"
        attempts = int(work.get("collect_attempts", 0) or 0)
        max_attempts = int(work.get("collect_max_attempts", 3) or 3)
        if attempts >= max_attempts:
            return "attempts_exhausted"
        return lowered if lowered in MISSING_REASON_CODES else "attempts_exhausted"
    if work.get("failure_source") == "deadline":
        return "deadline_exceeded"
    if state == "DEAD_LETTERED":
        return "attempts_exhausted"
    if state != "SUCCEEDED":
        return "attempts_exhausted"
    return "result_missing"


def _burn_score_input(data: dict):
    if "incentive_burn" not in data:
        return 0.0
    record = data.get("incentive_burn")
    if isinstance(record, dict):
        if record.get("status") == "missing":
            return None
        value = record.get("burn_share")
    else:
        value = record
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0.0:
        return None
    return number


def build_validation(snapshot: dict, works: list[dict], protocol_payload: Optional[dict],
                     derived_results: dict[int, dict], protocol_sha_actual: Optional[str],
                     max_staleness_hours: float, sealed_at: str,
                     chain_docs: Optional[dict] = None) -> dict:
    findings: list[dict] = []
    expected = sorted(int(n) for n in snapshot.get("expected_netuids") or [])
    expected_set = set(expected)
    works_by_netuid = {int(w.get("netuid")): w for w in works}

    def add(code: str, netuid=None, message: str = "", check: str = ""):
        item = {"code": code, "netuid": netuid, "message": message}
        if check:
            item["check"] = check
        findings.append(item)

    # block_identity
    if protocol_payload is None:
        add("block_identity_failed", None, "protocol payload unreadable", "block_identity")
    else:
        if protocol_payload.get("snapshot_id") != snapshot.get("snapshot_id"):
            add("protocol_snapshot_id_mismatch", None,
                "protocol object snapshot_id does not match snapshot", "protocol_hash")
        if protocol_payload.get("block_number") != snapshot.get("block_number") or \
                protocol_payload.get("block_hash") != snapshot.get("block_hash"):
            add("block_identity_failed", None, "protocol block does not match snapshot pin",
                "block_identity")
        if snapshot.get("spec_version") is None:
            add("block_identity_failed", None, "spec_version missing", "block_identity")
        if not snapshot.get("block_timestamp"):
            add("block_identity_failed", None, "block timestamp missing",
                "block_identity")

    # expected_identity
    if sorted(int(n) for n in snapshot.get("expected_netuids") or []) != expected or \
            ids.expected_sha256(expected) != snapshot.get("expected_sha256") or \
            int(snapshot.get("expected_count", -1)) != len(expected):
        add("expected_identity_mismatch", None, "expected set/hash/count mismatch",
            "expected_identity")

    # coverage
    work_netuids = {int(w.get("netuid")) for w in works}
    if work_netuids != expected_set or len(works) != len(expected):
        add("coverage_mismatch", None,
            f"work rows {sorted(work_netuids)} do not match expected {expected}", "coverage")

    # complete_results
    for netuid in expected:
        work = works_by_netuid.get(netuid)
        if not work or work.get("state") != "SUCCEEDED":
            add(reason_code_for(work), netuid,
                f"netuid {netuid} did not succeed", "complete_results")

    # result_present / result_identity / required_fields
    for netuid in expected:
        work = works_by_netuid.get(netuid)
        if not work or work.get("state") != "SUCCEEDED":
            continue
        result = derived_results.get(netuid) or {}
        present = bool(result.get("present"))
        actual_sha = result.get("sha256")
        if not present or actual_sha != work.get("derived_sha256"):
            add("result_missing" if not present else "result_sha_mismatch", netuid,
                f"derived object missing or sha mismatch for {netuid}", "result_present")
            continue
        doc = result.get("doc") or {}
        metadata = doc.get("metadata") or {}
        data = doc.get("data") or {}
        if metadata.get("snapshot_id") != snapshot.get("snapshot_id"):
            add("result_identity_mismatch", netuid,
                f"derived snapshot_id mismatch for {netuid}", "result_identity")
        if metadata.get("source_block_number") != snapshot.get("block_number"):
            add("result_block_mismatch", netuid,
                f"derived source_block_number mismatch for {netuid}", "result_identity")
        if metadata.get("source_block_hash") != snapshot.get("block_hash"):
            add("result_block_mismatch", netuid,
                f"derived source_block_hash mismatch for {netuid}", "result_identity")
        missing_fields = [field for field in REQUIRED_DERIVED_FIELDS if field not in data]
        if missing_fields:
            add("required_field_missing", netuid,
                f"required derived fields missing: {missing_fields}", "required_fields")
        def _check_finite(value, path: str):
            if value is None or isinstance(value, bool):
                return
            if isinstance(value, (int, float)):
                if not math.isfinite(float(value)):
                    add("non_finite_required_field", netuid,
                        f"non-finite value at {path}", "required_fields")
                return
            if isinstance(value, dict):
                for key, item in value.items():
                    _check_finite(item, f"{path}.{key}")
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    _check_finite(item, f"{path}[{index}]")
        for field in REQUIRED_DERIVED_FIELDS:
            if field in data:
                _check_finite(data.get(field), field)
        roi = data.get("roi_estimate") or {}
        for candidate in (data.get("real_apy_percent"),
                          roi.get("net_tao_yield_per_day")):
            if candidate is None or not _finite(candidate):
                add("non_finite_required_field", netuid,
                    "required numeric field missing or non-finite", "required_fields")
        burn_value = data.get("incentive_burn")
        burn_status = data.get("incentive_burn_status")
        if burn_value is None or burn_status == "missing":
            add("protocol_burn_missing", netuid,
                f"incentive_burn missing for {netuid}", "required_fields")
        elif isinstance(burn_value, dict):
            if burn_value.get("status") == "missing" or burn_value.get("burn_share") is None:
                add("protocol_burn_missing", netuid,
                    f"incentive_burn missing for {netuid}", "required_fields")
        elif not _finite(burn_value):
            add("non_finite_required_field", netuid,
                "incentive_burn not finite", "required_fields")

    # protocol_hash
    if protocol_payload is not None:
        if protocol_sha_actual is not None and protocol_sha_actual != snapshot.get("protocol_sha256"):
            add("protocol_sha_mismatch", None,
                "protocol object sha does not match snapshot", "protocol_hash")
        if protocol_payload.get("block_hash") != snapshot.get("block_hash") or \
                protocol_payload.get("block_number") != snapshot.get("block_number"):
            add("protocol_block_mismatch", None,
                "protocol object block does not match snapshot", "protocol_hash")

    # protocol required fields + field set
    if protocol_payload is not None:
        protocol_findings = protocol_mod.validate_protocol_snapshot(
            protocol_payload,
            expected_block_hash=snapshot.get("block_hash"),
            expected_block_number=snapshot.get("block_number"),
            snapshot=snapshot,
            expected_netuids=expected,
        )
        for finding in protocol_findings:
            code = finding.get("code")
            if code in ("protocol_block_hash_mismatch", "protocol_block_number_mismatch"):
                continue
            if code == "protocol_snapshot_id_mismatch":
                check = "protocol_hash"
            else:
                check = "protocol_field_set" if "gate" in str(code) or "field" in str(code) else "required_fields"
            add(code or "protocol_required_field_missing", finding.get("netuid"),
                finding.get("message", ""), check)
        gate_state = protocol_payload.get("gate_state") or {}
        if isinstance(gate_state, dict):
            missing_gate = [name for name in protocol_mod.GATE_STATE_FIELDS
                            if name not in gate_state]
            if missing_gate:
                add("protocol_field_set_mismatch", None,
                    f"gate_state missing fields: {missing_gate}", "protocol_field_set")
        for netuid in expected:
            record = protocol_mod.protocol_record(protocol_payload, netuid)
            if netuid == 0:
                if record is None:
                    add("protocol_record_missing", 0,
                        "missing protocol record for root netuid 0", "required_fields")
                else:
                    status = (record.get("incentive_burn") or {}).get("status")
                    if status not in ("measured", "not_applicable"):
                        add("protocol_burn_missing", 0,
                            "root protocol burn must be measured or not_applicable",
                            "required_fields")
                    if record.get("emission_weights") is None:
                        result = derived_results.get(0) or {}
                        derived_weights = ((result.get("doc") or {}).get("data") or {}
                                           ).get("emission_weights") or {}
                        if not (isinstance(derived_weights, dict)
                                and derived_weights.get("emission_weights_source") == "v2"):
                            add("root_emission_weights_source_missing", 0,
                                "root sparse weights must come from v2",
                                "required_fields")
                continue
            if record is None:
                add("protocol_record_missing", netuid,
                    f"missing protocol record for {netuid}", "required_fields")
            elif record.get("incentive_burn", {}).get("status") != "measured":
                add("protocol_burn_missing", netuid,
                    f"protocol burn not measured for {netuid}", "required_fields")

    # chain-data protocol field completeness (all legacy protocol mappings)
    if chain_docs is not None:
        for netuid in expected:
            work = works_by_netuid.get(netuid)
            if not work or work.get("state") != "SUCCEEDED":
                continue
            chain_doc = chain_docs.get(netuid)
            if not isinstance(chain_doc, dict):
                result = derived_results.get(netuid) or {}
                derived_data = ((result.get("doc") or {}).get("data") or {})
                for required_key in ("gate_state", "emission_weights",
                                     "credited_flow", "emission_gate_info"):
                    if required_key not in derived_data:
                        add("protocol_field_set_mismatch", netuid,
                            f"derived data missing protocol field {required_key}",
                            "protocol_field_set")
                derived_gate = derived_data.get("gate_state")
                if isinstance(derived_gate, dict):
                    missing_gate = [name for name in protocol_mod.GATE_STATE_FIELDS
                                    if name not in derived_gate]
                    if missing_gate:
                        add("protocol_field_set_mismatch", netuid,
                            f"derived gate_state missing fields: {missing_gate}",
                            "protocol_field_set")
                continue
            chain_data = chain_doc.get("data") or {}
            missing_chain = [name for name in CHAIN_PROTOCOL_REQUIRED_FIELDS
                             if name not in chain_data]
            if missing_chain:
                add("protocol_field_set_mismatch", netuid,
                    f"chain-data missing protocol fields: {missing_chain}",
                    "protocol_field_set")
            gate_state = chain_data.get("gate_state")
            if isinstance(gate_state, dict):
                missing_gate = [name for name in protocol_mod.GATE_STATE_FIELDS
                                if name not in gate_state]
                if missing_gate:
                    add("protocol_field_set_mismatch", netuid,
                        f"chain-data gate_state missing fields: {missing_gate}",
                        "protocol_field_set")

    # counts
    query_succeeded = sum(1 for w in works if w.get("state") == "SUCCEEDED")
    query_failed = sum(1 for w in works if w.get("state") == "DEAD_LETTERED")
    stored_succeeded = int(snapshot.get("succeeded_count", 0) or 0)
    stored_failed = int(snapshot.get("failed_count", 0) or 0)
    pre_seal = snapshot.get("pre_seal_counters")
    pre_mismatch = bool(
        isinstance(pre_seal, dict)
        and (int(pre_seal.get("succeeded_count", stored_succeeded))
             != query_succeeded
             or int(pre_seal.get("failed_count", stored_failed))
             != query_failed))
    if (query_succeeded + query_failed != len(expected)
            or stored_succeeded + stored_failed != len(expected)
            or stored_succeeded != query_succeeded
            or stored_failed != query_failed
            or pre_mismatch):
        add("counts_mismatch", None,
            (f"counts mismatch: query succeeded={query_succeeded} failed={query_failed} "
             f"stored succeeded={stored_succeeded} failed={stored_failed} "
             f"expected={len(expected)}"), "counts")

    # ranking_rows: run the real ranking generator on the all-success metrics
    rankable = 0
    try:
        from src.finalizer.handler import _generate_rankings
        metrics = {}
        for netuid in expected:
            result = derived_results.get(netuid) or {}
            if result.get("present") and isinstance(result.get("doc"), dict):
                metrics[netuid] = result["doc"]
        rankings = _generate_rankings(metrics, {}, {})
        rankable = len(rankings)
    except Exception:
        rankable = 0
    if rankable != len(expected):
        add("ranking_rows_mismatch", None,
            f"ranking rows {rankable} != expected {len(expected)}", "ranking_rows")

    # freshness: indicator only, never fails validity
    stale = compute_staleness(snapshot.get("block_timestamp"), sealed_at,
                              max_staleness_hours)

    failed_checks = {f.get("check") for f in findings if f.get("check")}
    checks = [check for check in VALIDATION_CHECKS if check not in failed_checks]
    return {
        "schema_version": VALIDATION_SCHEMA_VERSION,
        "snapshot_id": snapshot.get("snapshot_id"),
        "block_number": snapshot.get("block_number"),
        "block_hash": snapshot.get("block_hash"),
        "block_timestamp": snapshot.get("block_timestamp"),
        "checked_at": sealed_at,
        "sealed_at": sealed_at,
        "status": "passed" if not findings else "failed",
        "checks": checks,
        "failed_checks": sorted(c for c in failed_checks if c),
        "findings": findings,
        "findings_count": len(findings),
        "is_stale": stale,
        "max_staleness_hours": max_staleness_hours,
    }


def build_manifest(snapshot: dict, works: list[dict], validation: dict,
                   observed_not_expected=None, derived_results=None) -> dict:
    expected = sorted(int(n) for n in snapshot.get("expected_netuids") or [])
    works_by_netuid = {int(w.get("netuid")): w for w in works}
    results = []
    missing = []
    succeeded = 0
    failed = 0
    missing_count = 0
    for netuid in expected:
        work = works_by_netuid.get(netuid)
        if not work:
            state = "missing"
            missing_count += 1
            failure_code = "missing_work_unit"
            failure_source = "deadline"
            reason = "missing_work_unit"
            collect_attempts = process_attempts = 0
            quality = "degraded"
            quality_flags = []
            derived_key = None
            derived_sha = None
            source_block = snapshot.get("block_number")
        else:
            work_state = work.get("state")
            if work_state == "SUCCEEDED":
                state = "succeeded"
                succeeded += 1
            elif work_state == "DEAD_LETTERED":
                state = "dead_lettered"
                failed += 1
            else:
                state = str(work_state).lower()
                missing_count += 1
            failure_code = work.get("failure_code")
            failure_source = work.get("failure_source")
            reason = reason_code_for(work) if state != "succeeded" else None
            collect_attempts = int(work.get("collect_attempts", 0) or 0)
            process_attempts = int(work.get("process_attempts", 0) or 0)
            quality = work.get("quality") or ("ok" if state == "succeeded" else "degraded")
            quality_flags = list(work.get("quality_flags") or [])
            derived_key = (ids.derived_key(snapshot["snapshot_id"], netuid)
                           if state == "succeeded" else None)
            derived_sha = work.get("derived_sha256") if state == "succeeded" else None
            source_block = work.get("source_block_number", snapshot.get("block_number"))
        entry = {
            "netuid": netuid,
            "state": state,
            "collect_attempts": collect_attempts,
            "process_attempts": process_attempts,
            "quality": quality,
            "quality_flags": quality_flags,
            "derived_key": derived_key,
            "derived_sha256": derived_sha,
            "source_block_number": source_block,
        }
        doc = (derived_results or {}).get(netuid, {}).get("doc") or {}
        data = doc.get("data") or {}
        if "incentive_burn_status" in data:
            entry["incentive_burn_status"] = data.get("incentive_burn_status")
        weights = data.get("emission_weights")
        if isinstance(weights, dict) and weights.get("emission_weights_source"):
            entry["emission_weights_source"] = weights.get("emission_weights_source")
        if state != "succeeded":
            if failure_code:
                entry["failure_code"] = failure_code
            if failure_source:
                entry["failure_source"] = failure_source
            missing.append({"netuid": netuid, "reason_code": reason})
        results.append(entry)

    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "snapshot_id": snapshot.get("snapshot_id"),
        "cycle_key": snapshot.get("cycle_key"),
        "cycle_date": snapshot.get("cycle_date"),
        "kind": snapshot.get("kind"),
        "mode": snapshot.get("mode"),
        "sealed_at": snapshot.get("sealed_at"),
        "block": {
            "number": snapshot.get("block_number"),
            "hash": snapshot.get("block_hash"),
            "timestamp": snapshot.get("block_timestamp"),
            "spec_version": snapshot.get("spec_version"),
        },
        "protocol": {
            "key": snapshot.get("protocol_key"),
            "sha256": snapshot.get("protocol_sha256"),
            "captured_at": snapshot.get("protocol_captured_at"),
        },
        "expected": {
            "count": len(expected),
            "sha256": snapshot.get("expected_sha256"),
            "netuids": expected,
        },
        "counts": {
            "expected": len(expected),
            "succeeded": succeeded,
            "failed": failed,
            "missing": missing_count,
        },
        "results": results,
        "validation": {
            "status": validation.get("status"),
            "checks": validation.get("checks", []),
            "findings_count": validation.get("findings_count", 0),
        },
        "notes": {
            "observed_not_expected": list(observed_not_expected or []),
            "missing": missing,
        },
    }
    if validation.get("findings"):
        manifest["validation"]["findings"] = validation["findings"]
    return manifest


def build_manifest_bytes(manifest: dict) -> bytes:
    return canonical_bytes(manifest)


def build_publication_inputs(snapshot: dict, flow_history: dict,
                             price_history: dict, active_netuids,
                             previous_active_netuids, extra: Optional[dict] = None) -> dict:
    inputs = {
        "schema_version": "publication-inputs/1.0.0",
        "snapshot_id": snapshot.get("snapshot_id"),
        "cycle_key": snapshot.get("cycle_key"),
        "cycle_date": snapshot.get("cycle_date"),
        "publication_clock": snapshot.get("publication_started_at"),
        "flow_history": flow_history,
        "price_history": price_history,
        "active_netuids": sorted(int(n) for n in active_netuids),
        "previous_active_netuids": sorted(int(n) for n in previous_active_netuids),
    }
    if extra:
        inputs.update(extra)
    return inputs
