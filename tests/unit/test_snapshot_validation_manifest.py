"""Manifest, validation, classification, findings and root-policy contract tests."""

from __future__ import annotations

import copy
import gzip
import inspect
import json

import pytest

from tests.fixtures import snapshot_factories as fac


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


def _controller():
    from src.snapshot import controller
    return controller


def _advance(monkeypatch, snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH):
    controller = _controller()
    rpc = fac.FakeProtocolRpc()
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory"):
        if hasattr(controller, name):
            monkeypatch.setattr(controller, name, lambda *a, **k: rpc)
    try:
        sig = inspect.signature(controller.advance)
    except (TypeError, ValueError):
        sig = None
    kwargs = {}
    if sig is not None and "rpc" in sig.parameters:
        kwargs["rpc"] = rpc
    return controller.advance(snapshot_id, now, **kwargs)


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


def _work(aws, netuid, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": f"WORK#{int(netuid):04d}"}).get("Item")


def _manifest(aws, snapshot_id=fac.SNAPSHOT_ID):
    return json.loads(aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshots/{snapshot_id}/manifest.json")["Body"].read())


def _validation(aws, snapshot_id=fac.SNAPSHOT_ID):
    return json.loads(aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshots/{snapshot_id}/validation.json")["Body"].read())


def _find_constant_matching(modules, expected):
    for module in modules:
        for name, value in vars(module).items():
            if name.startswith("_"):
                continue
            try:
                if set(value) == expected:
                    return name, value
            except TypeError:
                continue
    return None, None


def _set_all_succeeded_many(aws, netuids, *, failed=(), kind="full", mode="production",
                            protocol_payload=None, root_sparse=False):
    netuids = sorted(netuids)
    payload = protocol_payload or fac.protocol_payload(
        netuids=netuids, root_sparse=root_sparse)
    body = fac.protocol_gzip_bytes(payload)
    aws.s3.put_object(Bucket=fac.DATA_BUCKET,
                      Key=f"snapshots/{fac.SNAPSHOT_ID}/protocol.json.gz", Body=body)
    record = fac.make_snapshot_record(
        snapshot_id=fac.SNAPSHOT_ID, kind=kind, mode=mode, state="AWAITING_WORKERS",
        netuids=netuids, protocol_sha256=fac.sha256_hex(body))
    record["succeeded_count"] = len(netuids) - len(failed)
    record["failed_count"] = len(failed)
    fac.seed_snapshot(aws.table, record)
    for netuid in netuids:
        if netuid in failed:
            fac.put_item(aws.table, fac.make_work_record(
                fac.SNAPSHOT_ID, netuid, "DEAD_LETTERED", collect_attempts=3,
                failure_code="BLOCK_UNAVAILABLE", failure_source="worker",
                dlq_sent=False, dispatch_count=1))
            continue
        doc = fac.derived_metrics(netuid, snapshot_id=fac.SNAPSHOT_ID)
        if root_sparse and netuid == 0:
            doc["data"]["incentive_burn"] = 0.0
            doc["data"]["incentive_burn_status"] = "not_applicable"
            doc["data"]["emission_weights"]["emission_weights_source"] = "v2"
        key, sha, _ = fac.seed_derived(aws.s3, fac.SNAPSHOT_ID, netuid, doc)
        fac.put_item(aws.table, fac.make_work_record(
            fac.SNAPSHOT_ID, netuid, "SUCCEEDED", collect_attempts=1,
            process_attempts=1, derived_sha256=sha, raw_sha256="a" * 64,
            dispatch_count=1, source_block_number=fac.BLOCK_NUMBER,
            block_hash=fac.BLOCK_HASH, quality="ok", quality_flags=[]))
    return record


def test_manifest_expected_list_and_sha_roundtrip(snapshot_aws, monkeypatch):
    _set_all_succeeded_many(snapshot_aws, (0, 1, 2))
    _advance(monkeypatch)
    manifest = _manifest(snapshot_aws)
    assert manifest["expected"]["netuids"] == [0, 1, 2]
    assert manifest["expected"]["count"] == 3
    assert manifest["expected"]["sha256"] == fac.expected_sha256([0, 1, 2])
    assert manifest["schema_version"] == "snapshot-manifest/1.0.0"
    assert [r["netuid"] for r in manifest["results"]] == [0, 1, 2]
    assert manifest["counts"]["expected"] == 3
    assert manifest["counts"]["succeeded"] == 3
    assert manifest["counts"]["failed"] == 0
    assert manifest["counts"]["missing"] == 0


def test_manifest_missing_reason_codes_are_enumerated():
    from src.snapshot import protocol, validation
    expected = {
        "deadline_exceeded", "attempts_exhausted", "block_unavailable",
        "protocol_snapshot_missing", "protocol_sha_mismatch", "missing_work_unit",
        "result_missing", "result_conflict",
    }
    name, value = _find_constant_matching([validation, protocol], expected)
    assert value is not None, (
        "no snapshot module constant enumerates the exact missing/failure reason set; "
        "expected one of validation/protocol to expose it")


def test_manifest_counts_come_from_query_not_advisory_counters(snapshot_aws, monkeypatch):
    record = _set_all_succeeded_many(snapshot_aws, (0, 1, 2))
    record["succeeded_count"] = 0
    record["failed_count"] = 7
    fac.put_item(snapshot_aws.table, record)
    _advance(monkeypatch)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "INVALID"
    manifest = _manifest(snapshot_aws)
    assert manifest["counts"]["succeeded"] == 3
    assert manifest["counts"]["failed"] == 0
    validation = _validation(snapshot_aws)
    blob = json.dumps(validation).lower()
    assert "count" in blob and "mismatch" in blob


def test_manifest_sha_is_deterministic_and_detects_one_byte(snapshot_aws, monkeypatch):
    _set_all_succeeded_many(snapshot_aws, (0, 1, 2))
    _advance(monkeypatch)
    first = snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshots/{fac.SNAPSHOT_ID}/manifest.json")["Body"].read()
    sealed_at = _snapshot(snapshot_aws)["sealed_at"]
    # Re-enter SEALING with the same stored sealed_at: a rebuild must be byte
    # identical (no wall clock in the manifest).
    record = _snapshot(snapshot_aws)
    record["state"] = "SEALING"
    record["lease_token"] = "rebuild-token"
    record["lease_expires_at"] = fac.NOW_EPOCH + 120
    fac.put_item(snapshot_aws.table, record)
    _advance(monkeypatch, now=fac.NOW_EPOCH + 5)
    assert _snapshot(snapshot_aws)["sealed_at"] == sealed_at
    second = snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshots/{fac.SNAPSHOT_ID}/manifest.json")["Body"].read()
    assert first == second
    # Mutating one byte of a derived result is detected by reconstituted hashes.
    key = f"snapshots/{fac.SNAPSHOT_ID}/derived/metrics/1.json"
    body = bytearray(snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=key)["Body"].read())
    body[-2] = ord(" ") if body[-2] != ord(" ") else ord("\\t")
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=bytes(body))
    record = _snapshot(snapshot_aws)
    record["state"] = "SEALING"
    record["lease_token"] = "rebuild-token-2"
    record["lease_expires_at"] = fac.NOW_EPOCH + 240
    fac.put_item(snapshot_aws.table, record)
    _advance(monkeypatch, now=fac.NOW_EPOCH + 10)
    assert _snapshot(snapshot_aws)["state"] == "INVALID"


def test_complete_requires_all_expected_succeeded(snapshot_aws, monkeypatch):
    netuids = list(range(145))
    _set_all_succeeded_many(snapshot_aws, netuids, failed=(144,))
    _advance(monkeypatch)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "PARTIAL"
    assert snap["succeeded_count"] == 144
    assert snap["failed_count"] == 1
    manifest = _manifest(snapshot_aws)
    assert manifest["counts"] == {"expected": 145, "succeeded": 144,
                                  "failed": 1, "missing": 0}
    assert not any(i["PK"] == "SNAPSHOT_CANDIDATE"
                   for i in snapshot_aws.table.scan()["Items"])


def test_partial_cannot_become_complete(snapshot_aws, monkeypatch):
    _set_all_succeeded_many(snapshot_aws, (0, 1, 2), failed=(2,))
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "PARTIAL"
    from src.snapshot.ledger import SnapshotLedger
    try:
        ledger = SnapshotLedger()
    except TypeError:
        from src.config import get_config
        ledger = SnapshotLedger(get_config())
    result = ledger.transition(
        fac.SNAPSHOT_ID, from_states=["VALIDATED"], to_state="PUBLISHED",
        token=None, set_fields={}, extra_condition=None)
    assert not result
    assert _snapshot(snapshot_aws)["state"] == "PARTIAL"
    # No Finalizer path publishes absent candidate/PARTIAL.
    from src.finalizer import handler as finalizer
    assert not snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item")


def test_validation_fails_on_result_block_mismatch(snapshot_aws, monkeypatch):
    def corrupt(doc, netuid):
        if netuid == 1:
            doc["metadata"]["source_block_number"] = 999
        return doc

    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 derived_override=corrupt)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "INVALID"


def test_validation_fails_on_missing_result_object(snapshot_aws, monkeypatch):
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 skip_derived_netuid=1)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "INVALID"


def test_validation_fails_on_nan_or_missing_required_field(snapshot_aws, monkeypatch):
    def corrupt(doc, netuid):
        if netuid == 1:
            doc["data"]["roi_estimate"]["net_tao_yield_per_day"] = float("nan")
            doc["data"].pop("real_apy_percent", None)
        return doc

    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 derived_override=corrupt)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "INVALID"


def test_validation_accepts_legitimate_null_gate_and_flow_fields(snapshot_aws, monkeypatch):
    def root_policy(doc, netuid):
        if netuid == 0:
            doc["data"]["incentive_burn"] = 0.0
            doc["data"]["incentive_burn_status"] = "not_applicable"
            doc["data"]["emission_weights"]["emission_weights_source"] = "v2"
        if netuid == 2:
            doc["data"]["emission_gate_info"] = None
            doc["data"]["credited_flow"] = fac._credited_flow(2)
        return doc

    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 root_sparse=True, derived_override=root_policy)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "VALIDATED"


def test_validation_findings_have_code_and_netuid_and_publish_conformance_metric(snapshot_aws, monkeypatch):
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 skip_derived_netuid=1)
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    metrics = []

    def recording(self, operation_name, api_params):
        if operation_name == "PutMetricData":
            for datum in api_params.get("MetricData", []):
                metrics.append((api_params.get("Namespace"),
                                datum.get("MetricName"), datum.get("Value")))
        return original(self, operation_name, api_params)

    monkeypatch.setattr(BaseClient, "_make_api_call", recording)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "INVALID"
    validation = _validation(snapshot_aws)
    findings = validation.get("findings", [])
    assert findings
    for finding in findings:
        assert fac.finding_code(finding)
    assert any(fac.finding_netuid(f) == 1 for f in findings)
    assert any(namespace == "TaoPipeline" and name == "ConformanceFindings"
               and float(value) >= 1 for namespace, name, value in metrics)


def test_shadow_result_is_shadow_complete_and_never_publishable(snapshot_aws, monkeypatch):
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 kind="shadow", mode="shadow")
    _advance(monkeypatch)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "SHADOW_COMPLETE"
    assert snap["publish_eligible"] is False
    assert not snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item")
    # It is terminal: no transition out is accepted.
    from src.snapshot.ledger import SnapshotLedger
    try:
        ledger = SnapshotLedger()
    except TypeError:
        from src.config import get_config
        ledger = SnapshotLedger(get_config())
    assert not ledger.transition(
        fac.SNAPSHOT_ID, from_states=["SHADOW_COMPLETE"], to_state="VALIDATED",
        token=None, set_fields={}, extra_condition=None)


def test_invalid_classification_when_all_succeeded_but_check_fails(snapshot_aws, monkeypatch):
    def corrupt(doc, netuid):
        if netuid == 1:
            doc["metadata"]["snapshot_id"] = "snap-wrong"
        return doc

    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 derived_override=corrupt)
    _advance(monkeypatch)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "INVALID"
    assert snap["succeeded_count"] == 3


def test_incentive_burn_missing_is_not_validated(snapshot_aws, monkeypatch):
    def missing_burn(doc, netuid):
        if netuid == 1:
            doc["data"]["incentive_burn"] = None
            doc["data"]["incentive_burn_status"] = "missing"
        return doc

    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 derived_override=missing_burn)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] in ("INVALID", "PARTIAL")
    assert _snapshot(snapshot_aws)["state"] != "VALIDATED"


def test_non_root_missing_weights_or_burn_is_invalid():
    from src.snapshot import protocol
    payload = copy.deepcopy(fac.protocol_payload())
    payload["subnets_by_netuid"]["1"]["incentive_burn"] = {
        "burn_share": None, "bits": None, "source_block_number": 100,
        "status": "missing"}
    payload["subnets"][1]["incentive_burn"] = payload["subnets_by_netuid"]["1"]["incentive_burn"]
    assert protocol.validate_protocol_snapshot(payload)
    payload = copy.deepcopy(fac.protocol_payload())
    payload["subnets_by_netuid"]["1"]["emission_weights"] = None
    payload["subnets"][1]["emission_weights"] = None
    assert protocol.validate_protocol_snapshot(payload)
    # The narrow root exception still allows a sparse netuid 0.
    root_payload = fac.protocol_payload(root_sparse=True)
    assert protocol.validate_protocol_snapshot(root_payload) == []


def test_live_presence_gate_checks_all_expected_netuids():
    from src.snapshot import protocol
    expected = list(range(6))
    for missing in expected[1:]:
        payload = fac.protocol_payload(netuids=expected,
                                       missing_burn=(missing,))
        assert protocol.validate_protocol_snapshot(payload), (
            f"missing burn for expected netuid {missing} must be a finding")
    # Only the expected sparse root is allowed.
    root_sparse = fac.protocol_payload(netuids=expected, root_sparse=True)
    assert protocol.validate_protocol_snapshot(root_sparse) == []


def test_netuid0_root_policy_manifest_status_and_quality_flag(snapshot_aws, monkeypatch):
    def root_policy(doc, netuid):
        if netuid == 0:
            doc["data"]["incentive_burn"] = 0.0
            doc["data"]["incentive_burn_status"] = "not_applicable"
            doc["data"]["emission_weights"]["emission_weights_source"] = "v2"
        return doc

    record, payload, netuids = fac.make_ready_all_succeeded(
        snapshot_aws.table, snapshot_aws.s3, root_sparse=True,
        derived_override=root_policy)
    work = _work(snapshot_aws, 0)
    work["quality_flags"] = ["emission_weights_storage_missing_root"]
    work["quality"] = "degraded"
    fac.put_item(snapshot_aws.table, work)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "VALIDATED"
    manifest = _manifest(snapshot_aws)
    root = next(r for r in manifest["results"] if r["netuid"] == 0)
    assert "emission_weights_storage_missing_root" in root.get("quality_flags", [])
    root_derived = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshots/{fac.SNAPSHOT_ID}/derived/metrics/0.json")["Body"].read())
    assert root_derived["data"]["incentive_burn_status"] == "not_applicable"
    assert root_derived["data"]["incentive_burn"] == 0.0


def test_netuid0_terminal_burn_not_applicable_does_not_skip_ranking_row():
    from src.finalizer.handler import _generate_rankings
    metrics = {
        0: fac.derived_metrics(0, incentive_burn=0.0,
                               incentive_burn_status="not_applicable"),
        1: fac.derived_metrics(1),
    }
    flows = {0: 0.0, 1: 0.0}
    trends = {0: {"price_trend_7d": 0.0, "price_volatility_7d": 0.0,
                  "trend_direction": "stable"},
              1: {"price_trend_7d": 0.0, "price_volatility_7d": 0.0,
                  "trend_direction": "stable"}}
    rankings = _generate_rankings(metrics, flows, trends)
    assert {r["netuid"] for r in rankings} == {0, 1}
    root = next(r for r in rankings if r["netuid"] == 0)
    assert root["incentive_burn"] == 0.0
    assert root["incentive_burn_status"] == "not_applicable"


def test_deadline_partial_alarm_coverage(snapshot_aws, monkeypatch):
    record = fac.make_snapshot_record(
        state="AWAITING_WORKERS", protocol_sha256="b" * 64,
        deadline_at=fac.DEADLINE_AT)
    fac.seed_snapshot(snapshot_aws.table, record)
    for netuid in (0, 1, 2):
        fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, netuid, "PENDING")
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    metrics = []

    def recording(self, operation_name, api_params):
        if operation_name == "PutMetricData":
            for datum in api_params.get("MetricData", []):
                metrics.append((datum.get("MetricName"), datum.get("Value")))
        return original(self, operation_name, api_params)

    monkeypatch.setattr(BaseClient, "_make_api_call", recording)
    _advance(monkeypatch, now=fac.DEADLINE_AT + 1)
    assert _snapshot(snapshot_aws)["state"] == "PARTIAL"
    validation = _validation(snapshot_aws)
    assert validation.get("findings_count", 0) >= 1 or validation.get("findings")
    assert any(name == "ConformanceFindings" and float(value) >= 1
               for name, value in metrics)
