"""Migration, config fail-closed, shadow, cutover, rollback and Discovery tests."""

from __future__ import annotations

import asyncio
import copy
import importlib
import inspect
import json
from datetime import datetime, timezone

import pytest

from tests.fixtures import snapshot_factories as fac


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


def _controller():
    from src.snapshot import controller
    return controller


def _run_tick(monkeypatch, rpc, at, config=None):
    controller = _controller()
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory"):
        if hasattr(controller, name):
            monkeypatch.setattr(controller, name, lambda *a, **k: rpc)
    kwargs = {}
    try:
        if "rpc" in inspect.signature(controller.run_tick).parameters:
            kwargs["rpc"] = rpc
    except (TypeError, ValueError):
        pass
    return controller.run_tick(at, **kwargs)


def _advance(monkeypatch, snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH):
    controller = _controller()
    rpc = fac.FakeProtocolRpc()
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory"):
        if hasattr(controller, name):
            monkeypatch.setattr(controller, name, lambda *a, **k: rpc)
    kwargs = {}
    try:
        if "rpc" in inspect.signature(controller.advance).parameters:
            kwargs["rpc"] = rpc
    except (TypeError, ValueError):
        pass
    return controller.advance(snapshot_id, now, **kwargs)


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


def _pointer(aws):
    return aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item")


def _candidate(aws):
    return aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item")


def _run_finalizer(aws, event=None):
    from src.finalizer import handler
    result = handler.handle(event or {}, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _run_collector(aws, monkeypatch, event, fake=None):
    from src.subnet_collector import handler
    fake = fake or fac.FakeSubtensor()
    fac.install_fake_subtensor(monkeypatch, fake)
    result = handler.handle(event, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _run_processor(aws, event, monkeypatch=None):
    from src.processor import handler
    result = handler.handle(event, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _run_discovery(aws, monkeypatch, *, netuids=(1, 2)):
    mod = importlib.import_module("src.discovery")

    async def fake_discover():
        return list(netuids)

    monkeypatch.setattr(mod, "_discover_subnets", fake_discover, raising=False)
    result = mod.handle({}, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _liveness_values(monkeypatch, aws):
    from unittest.mock import patch
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    values = []

    def wrapper(self, operation_name, api_params):
        if operation_name == "PutMetricData" and api_params.get("Namespace") == "TaoPipeline":
            for datum in api_params.get("MetricData", []):
                if datum.get("MetricName") == "PipelineLivenessFindings":
                    values.append(datum.get("Value"))
        return original(self, operation_name, api_params)

    with patch.object(BaseClient, "_make_api_call", wrapper):
        _run_discovery(aws, monkeypatch)
    return values


def test_bootstrap_config_item_exists_before_new_code_can_be_invoked(snapshot_aws, monkeypatch):
    # Phase 1 precondition: while old code is still running, the operator does
    # a conditional PutItem and reads it back. Only then is the new code usable.
    import boto3
    table = snapshot_aws.table
    # Start from the pre-bootstrap state (old code has not written the item).
    table.delete_item(Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})
    item = {"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"}
    item.update(fac.CONFIG_DEFAULTS)
    item["mode"] = "off"
    table.put_item(Item=fac._decimalize(item),
                   ConditionExpression="attribute_not_exists(PK)")
    read_back = table.get_item(
        Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})["Item"]
    assert read_back["mode"] == "off"
    assert read_back["deadline_minutes"] == 300
    # The new controller can now be invoked and stops at disabled, before budget.
    rpc = fac.FakeProtocolRpc()
    controller = _controller()
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory"):
        if hasattr(controller, name):
            monkeypatch.setattr(controller, name, lambda *a, **k: rpc)
    kwargs = {}
    try:
        if "rpc" in inspect.signature(controller.run_tick).parameters:
            kwargs["rpc"] = rpc
    except (TypeError, ValueError):
        pass
    result = controller.run_tick(datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc), **kwargs)
    text = json.dumps(result) if isinstance(result, dict) else str(result)
    assert "disabled" in text.lower()


def test_missing_config_after_bootstrap_fails_closed(snapshot_aws, monkeypatch):
    snapshot_aws.table.delete_item(Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})
    rpc = fac.FakeProtocolRpc()
    with pytest.raises(Exception):
        _run_tick(monkeypatch, rpc, datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))
    metas = [i for i in snapshot_aws.table.scan()["Items"]
             if i["PK"].startswith("SNAPSHOT#")]
    assert metas == []
    assert not any(i["PK"].startswith("BUDGET#")
                   for i in snapshot_aws.table.scan()["Items"])


def test_config_treats_missing_after_bootstrap_as_error_not_off(snapshot_aws):
    snapshot_aws.table.delete_item(Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})
    from src.snapshot.ledger import SnapshotLedger
    try:
        ledger = SnapshotLedger()
    except TypeError:
        from src.config import get_config
        ledger = SnapshotLedger(get_config())
    with pytest.raises(Exception):
        ledger.get_config()


def test_config_read_error_does_not_fall_back_to_legacy(snapshot_aws, monkeypatch):
    # Seed a legacy date tree that a fallback Finalizer would happily publish.
    for netuid in (0, 1):
        fac.put_item(snapshot_aws.table, {
            "PK": "CONFIG", "SK": "ACTIVE_SUBNETS",
            "netuids": [0, 1], "last_updated": fac.SNAPSHOT_CREATED_AT})
        snapshot_aws.s3.put_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"derived/metrics/{fac.CYCLE_DATE}/{netuid}.json",
            Body=json.dumps(fac.derived_metrics(netuid)).encode())
    snapshot_aws.table.delete_item(Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})
    with pytest.raises(Exception):
        _run_finalizer(snapshot_aws, {"date": fac.CYCLE_DATE})
    assert _pointer(snapshot_aws) is None
    site_keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.SITE_BUCKET).get("Contents", [])]
    assert site_keys == []
    # Malformed mode is also an error, not off.
    fac.put_item(snapshot_aws.table, {"PK": "CONFIG", "SK": "SNAPSHOT_SPINE",
                                      "mode": "bogus"})
    with pytest.raises(Exception):
        _run_tick(monkeypatch, fac.FakeProtocolRpc(),
                  datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))


def test_dark_deploy_mode_off_no_budget_spend(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "off")
    rpc = fac.FakeProtocolRpc()
    _run_tick(monkeypatch, rpc, datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))
    _run_tick(monkeypatch, rpc, datetime(2026, 12, 27, 1, 5, tzinfo=timezone.utc))
    items = snapshot_aws.table.scan()["Items"]
    assert not any(i["PK"].startswith("SNAPSHOT#") for i in items)
    assert not any(i["PK"].startswith("BUDGET#") and i["SK"] == "snapshot_controller"
                   for i in items)
    assert _pointer(snapshot_aws) is None
    assert rpc.calls == []


def test_shadow_cohort_includes_netuid_0_and_heavy_subnet(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    rpc = fac.FakeProtocolRpc(active_netuids=(1, 2, 3))
    _run_tick(monkeypatch, rpc, datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))
    snap = _snapshot(snapshot_aws)
    assert snap is not None
    assert snap["kind"] == "shadow"
    expected = set(snap["expected_netuids"])
    assert {0, 1, 24, 35, 44, 62, 109} <= expected
    assert 24 in expected  # heavy/timeout subnet
    assert 35 in expected  # disabled
    assert 109 in expected  # gate-missing


def test_shadow_does_not_write_site_or_pointer(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    record, payload, _ = fac.make_ready_all_succeeded(
        snapshot_aws.table, snapshot_aws.s3, kind="shadow", mode="shadow",
        netuids=(0, 1, 24, 35, 44, 62, 109))
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "SHADOW_COMPLETE"
    _run_tick(monkeypatch, fac.FakeProtocolRpc(),
              datetime(2026, 12, 27, 1, 5, tzinfo=timezone.utc))
    assert _pointer(snapshot_aws) is None
    assert _candidate(snapshot_aws) is None
    assert snapshot_aws.s3.list_objects_v2(Bucket=fac.SITE_BUCKET).get("Contents", []) == []


def test_shadow_does_not_write_legacy_profiles_or_cycles(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 kind="shadow", mode="shadow",
                                 netuids=(0, 1, 24, 35, 44, 62, 109))
    before = {i["PK"] + "|" + i["SK"] for i in snapshot_aws.table.scan()["Items"]}
    _advance(monkeypatch)
    after = {i["PK"] + "|" + i["SK"] for i in snapshot_aws.table.scan()["Items"]}
    new = after - before
    assert not any(key.startswith(("PROFILE#", "CYCLE#", "HOTKEY#", "SUBNET#"))
                   for key in new)


def test_shadow_legacy_finalizer_still_publishes(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    fac.put_item(snapshot_aws.table, {"PK": "CONFIG", "SK": "ACTIVE_SUBNETS",
                                      "netuids": [0, 1],
                                      "last_updated": fac.SNAPSHOT_CREATED_AT})
    for netuid in (0, 1):
        snapshot_aws.s3.put_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"derived/metrics/{fac.CYCLE_DATE}/{netuid}.json",
            Body=json.dumps(fac.derived_metrics(netuid)).encode())
    result = _run_finalizer(snapshot_aws, {"date": fac.CYCLE_DATE,
                                           "cycle_id": fac.CYCLE_DATE})
    assert result.get("status") == "complete"
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.SITE_BUCKET).get("Contents", [])]
    assert "data/rankings.json" in keys


def _shadow_call(aws, monkeypatch, snapshot_id, kind, now=fac.NOW_EPOCH):
    from src.snapshot import shadow
    if kind == "comparison":
        names = ("compare_cohort", "run_comparison", "compare_shadow",
                 "compare_shadow_cohort", "write_shadow_comparison")
    else:
        names = ("run_publication_dry_run", "shadow_publication_dry_run",
                 "dry_run_publication", "build_shadow_publication")
    fn = None
    for name in names:
        if hasattr(shadow, name):
            fn = getattr(shadow, name)
            break
    if fn is None:
        raise AttributeError("src.snapshot.shadow has no comparison/dry-run function")
    kwargs = {}
    try:
        params = inspect.signature(fn).parameters
        if "now" in params:
            kwargs["now"] = now
        if "snapshot_id" in params and not params.get("snapshot_id").default is inspect.Parameter.empty:
            kwargs["snapshot_id"] = snapshot_id
    except (TypeError, ValueError):
        params = {}
    args = (snapshot_id,) if "snapshot_id" not in kwargs else ()
    return fn(*args, **kwargs)


def _shadow_snapshot(aws, monkeypatch, netuids=(0, 1, 24, 35, 44, 62, 109)):
    fac.put_config(aws.table, "shadow")
    fac.make_ready_all_succeeded(aws.table, aws.s3, kind="shadow", mode="shadow",
                                 netuids=netuids)
    _advance(monkeypatch)
    assert _snapshot(aws)["state"] == "SHADOW_COMPLETE"


def test_shadow_comparison_waits_for_legacy_baseline(snapshot_aws, monkeypatch):
    _shadow_snapshot(snapshot_aws, monkeypatch)
    result = _shadow_call(snapshot_aws, monkeypatch, fac.SNAPSHOT_ID, "comparison")
    text = json.dumps(result, default=str) if not isinstance(result, str) else result
    assert "baseline" in text.lower()
    assert "pass" not in text.lower() or "waiting" in text.lower()
    # Later, once the legacy derived baseline exists, the comparison is written.
    for netuid in (0, 1, 24, 35, 44, 62, 109):
        snapshot_aws.s3.put_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"derived/metrics/{fac.CYCLE_DATE}/{netuid}.json",
            Body=json.dumps(fac.derived_metrics(netuid)).encode())
    _shadow_call(snapshot_aws, monkeypatch, fac.SNAPSHOT_ID, "comparison")
    key = f"snapshots/{fac.SNAPSHOT_ID}/shadow_comparison.json"
    obj = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    blob = obj.decode()
    assert "baseline" not in blob.lower() or "ready" in blob.lower() or "delta" in blob.lower()


def test_shadow_publication_dry_run_never_moves_pointer_or_site(snapshot_aws, monkeypatch):
    _shadow_snapshot(snapshot_aws, monkeypatch)
    result = _shadow_call(snapshot_aws, monkeypatch, fac.SNAPSHOT_ID,
                          "dry_run")
    assert _pointer(snapshot_aws) is None
    assert _candidate(snapshot_aws) is None
    assert snapshot_aws.s3.list_objects_v2(Bucket=fac.SITE_BUCKET).get("Contents", []) == []
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    assert any(f"snapshots/{fac.SNAPSHOT_ID}/shadow_publication/" in k for k in keys)
    assert not any(k.startswith("snapshots/") and "/publication/" in k
                   and "/shadow_publication/" not in k for k in keys)


def test_cutover_first_full_snapshot_expected_set_is_active_list(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "on")
    head = "0x" + "ff" * 32
    rpc = fac.FakeProtocolRpc(
        active_netuids=(1, 2, 3), active_by_block={fac.BLOCK_HASH: [1, 2, 3, 4]})
    _run_tick(monkeypatch, rpc, datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))
    snap = _snapshot(snapshot_aws)
    assert snap["kind"] == "full"
    assert snap["expected_netuids"] == [0, 1, 2, 3, 4]
    assert snap["expected_netuids"] != [0, 1, 24, 35, 44, 62, 109]


def test_cutover_outside_anchor_does_not_delete_schedules_without_attach(snapshot_aws, monkeypatch):
    import boto3
    scheduler = boto3.client("scheduler", region_name="us-east-1")
    scheduler.create_schedule(
        Name="tao-subnet-1", ScheduleExpression="at(2026-12-27T14:00:00)",
        FlexibleTimeWindow={"Mode": "OFF"},
        Target={"Arn": "arn:aws:lambda:us-east-1:123456789012:function:tao-subnet-collector",
                "RoleArn": "arn:aws:iam::123456789012:role/tao-scheduler"},
        GroupName="default")
    rpc = fac.FakeProtocolRpc(active_netuids=(1, 2))
    _run_tick(monkeypatch, rpc, datetime(2026, 12, 27, 13, 5, tzinfo=timezone.utc))
    names = {s["Name"] for s in scheduler.list_schedules(
        GroupName="default").get("Schedules", [])}
    assert "tao-subnet-1" in names


def test_rollback_reseed_ignores_freshness_once_and_clears_flag(snapshot_aws, monkeypatch):
    import boto3
    fac.put_config(snapshot_aws.table, "off", force_legacy_reseed=True)
    fac.put_item(snapshot_aws.table, {"PK": "CONFIG", "SK": "ACTIVE_SUBNETS",
                                      "netuids": [1, 2],
                                      "last_updated": fac.SNAPSHOT_CREATED_AT})
    for netuid in (1, 2):
        fac.put_item(snapshot_aws.table, {
            "PK": f"SUBNET#{netuid}", "SK": "STATE",
            "netuid": netuid, "current_status": "IDLE",
            "processed_at": datetime.now(timezone.utc).isoformat(),
            "collected_at": datetime.now(timezone.utc).isoformat(),
            "last_updated": datetime.now(timezone.utc).isoformat()})
    monkeypatch.setenv("SUBNET_COLLECTOR_ARN",
                       "arn:aws:lambda:us-east-1:123456789012:function:tao-subnet-collector")
    monkeypatch.setenv("SCHEDULER_ROLE_ARN",
                       "arn:aws:iam::123456789012:role/tao-scheduler")
    _run_discovery(snapshot_aws, monkeypatch, netuids=(1, 2))
    scheduler = boto3.client("scheduler", region_name="us-east-1")
    names = {s["Name"] for s in scheduler.list_schedules(
        GroupName="default").get("Schedules", [])}
    assert {"tao-subnet-1", "tao-subnet-2"} <= names
    config = snapshot_aws.table.get_item(
        Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})["Item"]
    assert config["force_legacy_reseed"] is False


def test_rollback_compat_views_include_raw_inputs_needed_by_legacy(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_publication import _seed_validated, _publish
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    for family in ("metagraph", "chain-data", "hyperparameters",
                   "alpha-prices", "registration-costs"):
        for netuid in (0, 1, 2):
            assert f"raw/{family}/{fac.CYCLE_DATE}/{netuid}.json" in keys


def test_rollback_restores_monitoring_or_documented_deploy(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "off")
    # Zero legacy schedules in off mode must produce a liveness finding via the
    # same Discovery metric/alarm slot (no deploy needed for rollback).
    values = _liveness_values(monkeypatch, snapshot_aws)
    assert values
    assert any(float(v) >= 1 for v in values)


def test_rolling_back_does_not_publish_in_flight_snapshot(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_publication import _seed_validated
    _seed_validated(snapshot_aws, monkeypatch)
    assert _candidate(snapshot_aws) is not None
    fac.put_config(snapshot_aws.table, "off")
    try:
        _run_finalizer(snapshot_aws)
    except Exception:
        pass
    assert _pointer(snapshot_aws) is None
    assert _snapshot(snapshot_aws)["state"] == "VALIDATED"


def test_discovery_liveness_findings_include_heartbeat_age_and_missing_pointer(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "on",
                   on_since="2026-12-20T00:00:00+00:00")
    # No current pointer and no heartbeat.
    values = _liveness_values(monkeypatch, snapshot_aws)
    assert values and any(float(v) >= 1 for v in values)
    # Old heartbeat also yields a finding.
    fac.put_item(snapshot_aws.table, {
        "PK": "SNAPSHOT_CONTROL", "SK": "HEARTBEAT",
        "last_tick_at": "2026-12-20T00:00:00+00:00"})
    values = _liveness_values(monkeypatch, snapshot_aws)
    assert values and any(float(v) >= 1 for v in values)


def test_discovery_liveness_uses_legacy_active_schedules_when_off(snapshot_aws, monkeypatch):
    import boto3
    fac.put_config(snapshot_aws.table, "off")
    values = _liveness_values(monkeypatch, snapshot_aws)
    assert values and any(float(v) >= 1 for v in values)
    scheduler = boto3.client("scheduler", region_name="us-east-1")
    for netuid in range(50):
        scheduler.create_schedule(
            Name=f"tao-subnet-{netuid}",
            ScheduleExpression="at(2026-12-30T00:00:00)",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={"Arn": "arn:aws:lambda:us-east-1:123456789012:function:tao-subnet-collector",
                    "RoleArn": "arn:aws:iam::123456789012:role/tao-scheduler"},
            GroupName="default")
    values = _liveness_values(monkeypatch, snapshot_aws)
    assert values and any(float(v) == 0 for v in values)


def test_discovery_status_refresh_read_modify_write(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "on",
                   on_since="2026-12-20T00:00:00+00:00")
    fac.put_item(snapshot_aws.table, {
        "PK": "SNAPSHOT_POINTER", "SK": "CURRENT",
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "publication_seq": 2026122700, "block_number": 100,
        "block_hash": fac.BLOCK_HASH, "published_at": fac.SNAPSHOT_CREATED_AT,
        "publication_sha256": "0" * 64})
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
        state="PUBLISHED", block_timestamp="2026-12-20T00:00:00+00:00",
        protocol_sha256="b" * 64))
    status = {
        "schema_version": "snapshot-status/1.0.0",
        "checked_at": "2026-12-20T00:00:00+00:00",
        "current": {"snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
                    "block_number": 100, "block_hash": fac.BLOCK_HASH,
                    "block_timestamp": "2026-12-20T00:00:00+00:00",
                    "published_at": fac.SNAPSHOT_CREATED_AT,
                    "data_age_hours": 0.0, "is_stale": False,
                    "validation_status": "passed"},
        "latest_attempt": {"snapshot_id": "snap-latest", "cycle_key": "20261227T00Z",
                           "state": "PARTIAL", "attempt_kind": "full",
                           "expected": 3, "succeeded": 2,
                           "missing": [{"netuid": 2, "reason_code": "deadline_exceeded"}],
                           "sealed_at": fac.SNAPSHOT_CREATED_AT,
                           "validation_findings_count": 1},
    }
    snapshot_aws.s3.put_object(Bucket=fac.SITE_BUCKET,
                               Key="data/snapshot_status.json",
                               Body=json.dumps(status).encode())
    _run_discovery(snapshot_aws, monkeypatch, netuids=())
    refreshed = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json")["Body"].read())
    assert refreshed["checked_at"] != status["checked_at"]
    assert refreshed["latest_attempt"] == status["latest_attempt"]
    assert refreshed["current"]["is_stale"] is True
    assert refreshed["current"]["data_age_hours"] > 26


def test_discovery_status_refresh_preserves_latest_attempt(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "on")
    status = {
        "schema_version": "snapshot-status/1.0.0",
        "checked_at": "2026-12-20T00:00:00+00:00",
        "current": {"snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
                    "block_number": 100, "block_hash": fac.BLOCK_HASH,
                    "block_timestamp": fac.BLOCK_TIMESTAMP,
                    "published_at": fac.SNAPSHOT_CREATED_AT,
                    "data_age_hours": 0.0, "is_stale": False,
                    "validation_status": "passed"},
        "latest_attempt": {"snapshot_id": "snap-keep", "cycle_key": "20261227T00Z",
                           "state": "PARTIAL", "attempt_kind": "full",
                           "expected": 3, "succeeded": 2,
                           "missing": [], "sealed_at": fac.SNAPSHOT_CREATED_AT,
                           "validation_findings_count": 1},
    }
    snapshot_aws.s3.put_object(Bucket=fac.SITE_BUCKET,
                               Key="data/snapshot_status.json",
                               Body=json.dumps(status).encode())
    _run_discovery(snapshot_aws, monkeypatch, netuids=())
    refreshed = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json")["Body"].read())
    assert refreshed["latest_attempt"]["snapshot_id"] == "snap-keep"
    assert refreshed["latest_attempt"]["state"] == "PARTIAL"
    assert refreshed["latest_attempt"]["missing"] == []


def test_controller_error_is_alarmed_when_it_never_opens(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "on",
                   on_since="2026-12-20T00:00:00+00:00")
    # Controller has never run: no pointer and no heartbeat; Discovery must
    # publish a non-zero PipelineLivenessFindings (the alarm input).
    values = _liveness_values(monkeypatch, snapshot_aws)
    assert values and any(float(v) >= 1 for v in values)
