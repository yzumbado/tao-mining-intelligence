"""End-to-end Snapshot Spine tests with moto and fake chain clients.

These tests drive the existing handler entry points plus the DESIGN 10.1
controller/worker/publication modules. No network or AWS calls.
"""

from __future__ import annotations

import asyncio
import copy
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


def _publish_module():
    from src.snapshot import publication
    return publication


def _run_tick(monkeypatch, rpc, at):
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


def _work(aws, netuid, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": f"WORK#{int(netuid):04d}"}).get("Item")


def _drain(sqs, url):
    messages = []
    while True:
        batch = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10,
                                    WaitTimeSeconds=0,
                                    VisibilityTimeout=30).get("Messages", [])
        if not batch:
            break
        messages.extend(batch)
        for message in batch:
            sqs.delete_message(QueueUrl=url, ReceiptHandle=message["ReceiptHandle"])
    return messages


def _run_collector(aws, monkeypatch, fake, netuid, snapshot_id=fac.SNAPSHOT_ID):
    from src.subnet_collector import handler
    fac.install_fake_subtensor(monkeypatch, fake)
    body = fac.sqs_work_body(snapshot_id, netuid)
    event = fac.sqs_event(aws.sqs, aws.queue_urls["tao-collection"], body)
    result = handler.handle(event, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _run_processor(aws, netuid, snapshot_id=fac.SNAPSHOT_ID):
    from src.processor import handler
    body = fac.sqs_process_body(snapshot_id, netuid)
    event = fac.sqs_event(aws.sqs, aws.queue_urls["tao-process-subnet"], body)
    result = handler.handle(event, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _run_finalizer(aws, event=None):
    from src.finalizer import handler
    result = handler.handle(event or {}, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _publish(monkeypatch, snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH):
    pub = _publish_module()
    try:
        params = inspect.signature(pub.publish_snapshot).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs = {}
    if "now" in params:
        kwargs["now"] = now
    return pub.publish_snapshot(snapshot_id, **kwargs)


def _candidate(aws):
    return aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item")


def _set_candidate(aws, snapshot_id=fac.SNAPSHOT_ID,
                   cycle_key=fac.CYCLE_KEY):
    fac.put_item(aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                             "snapshot_id": snapshot_id, "cycle_key": cycle_key,
                             "validated_at": fac.SNAPSHOT_CREATED_AT})


def _open_full(monkeypatch, rpc=None):
    rpc = rpc or fac.FakeProtocolRpc(active_netuids=(1, 2))
    _run_tick(monkeypatch, rpc, datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))
    return rpc


def _complete_all(aws, monkeypatch, rpc=None, netuids=(0, 1, 2)):
    rpc = rpc or _open_full(monkeypatch)
    fake = fac.FakeSubtensor()
    for netuid in netuids:
        _run_collector(aws, monkeypatch, fake, netuid)
    for netuid in netuids:
        _run_processor(aws, netuid)
    _advance(monkeypatch)
    assert _snapshot(aws)["state"] == "VALIDATED", _snapshot(aws).get("error_code")
    _set_candidate(aws)
    return rpc


def test_snapshot_spine_e2e_complete(snapshot_aws, monkeypatch):
    rpc = _open_full(monkeypatch)
    fake = fac.FakeSubtensor()
    for netuid in (0, 1, 2):
        _run_collector(snapshot_aws, monkeypatch, fake, netuid)
        assert _work(snapshot_aws, netuid)["state"] == "COLLECTED"
    for netuid in (0, 1, 2):
        _run_processor(snapshot_aws, netuid)
        assert _work(snapshot_aws, netuid)["state"] == "SUCCEEDED"
    _advance(monkeypatch)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "VALIDATED"
    assert snap["succeeded_count"] == 3
    assert snap["failed_count"] == 0
    _set_candidate(snapshot_aws)
    _publish(monkeypatch)
    pointer = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"]
    assert pointer["snapshot_id"] == fac.SNAPSHOT_ID
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"
    metadata = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/metadata.json")["Body"].read())
    assert metadata["snapshot_id"] == fac.SNAPSHOT_ID


def test_snapshot_spine_e2e_one_subnet_fails_then_retry_completes(snapshot_aws, monkeypatch):
    rpc = _open_full(monkeypatch)
    fake_fail = fac.FakeSubtensor(metagraph_fails=True)
    _run_collector(snapshot_aws, monkeypatch, fake_fail, 1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECT_RETRY_WAIT"
    assert work["collect_attempts"] == 1
    # Retry is same snapshot/block; make the backoff due then complete it.
    work["next_attempt_at"] = 0
    fac.put_item(snapshot_aws.table, work)
    fake_ok = fac.FakeSubtensor()
    _run_collector(snapshot_aws, monkeypatch, fake_ok, 1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    assert _work(snapshot_aws, 1)["block_hash"] == fac.BLOCK_HASH
    for netuid in (0, 2):
        _run_collector(snapshot_aws, monkeypatch, fake_ok, netuid)
    for netuid in (0, 1, 2):
        _run_processor(snapshot_aws, netuid)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "VALIDATED"
    # Protocol was fetched once (the retry reused the same protocol object).
    calls = [c for c in rpc.calls if c["method"] == "state_call"
             and "get_all_credited_flow" in str(c.get("params", [""])[0])]
    assert len(calls) == 1


def test_snapshot_spine_e2e_partial_keeps_previous_publication(snapshot_aws, monkeypatch):
    # Previous current snapshot/site content.
    old_id = "snap-20261226T00Z-b90"
    fac.put_item(snapshot_aws.table, {
        "PK": "SNAPSHOT_POINTER", "SK": "CURRENT", "snapshot_id": old_id,
        "cycle_key": "20261226T00Z", "publication_seq": 2026122600,
        "block_number": 90, "block_hash": "0x" + "90" * 32,
        "published_at": fac.SNAPSHOT_CREATED_AT, "publication_sha256": "0" * 64})
    snapshot_aws.s3.put_object(Bucket=fac.SITE_BUCKET, Key="data/rankings.json",
                               Body=b"old-rankings")
    _open_full(monkeypatch)
    record = _snapshot(snapshot_aws)
    record["succeeded_count"] = 2
    record["failed_count"] = 1
    fac.put_item(snapshot_aws.table, record)
    for netuid in (0, 1):
        fac.put_item(snapshot_aws.table, fac.make_work_record(
            fac.SNAPSHOT_ID, netuid, "SUCCEEDED", derived_sha256="a" * 64,
            raw_sha256="a" * 64, collect_attempts=1, process_attempts=1))
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 2, "DEAD_LETTERED", collect_attempts=3,
        failure_code="deadline_exceeded", failure_source="deadline", dlq_sent=False))
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "PARTIAL"
    try:
        _run_finalizer(snapshot_aws)
    except Exception:
        pass
    pointer = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"]
    assert pointer["snapshot_id"] == old_id
    assert snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/rankings.json")["Body"].read() == b"old-rankings"


def test_snapshot_spine_e2e_duplicate_deliveries_are_idempotent(snapshot_aws, monkeypatch):
    _open_full(monkeypatch)
    fake = fac.FakeSubtensor()
    _run_collector(snapshot_aws, monkeypatch, fake, 1)
    before = _work(snapshot_aws, 1)
    _run_collector(snapshot_aws, monkeypatch, fake, 1)
    after = _work(snapshot_aws, 1)
    assert after["state"] == before["state"] == "COLLECTED"
    assert after["collect_attempts"] == 1
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    assert keys.count(f"snapshot-raw/{fac.SNAPSHOT_ID}/metagraph/1.json") == 1


def test_snapshot_spine_e2e_worker_crash_after_s3_write_recovers(snapshot_aws, monkeypatch):
    from unittest.mock import patch
    from botocore.client import BaseClient
    _open_full(monkeypatch)
    fake = fac.FakeSubtensor()
    fac.install_fake_subtensor(monkeypatch, fake)
    original = BaseClient._make_api_call
    seen_raw = {"value": False}

    def wrapper(self, operation_name, api_params):
        if operation_name == "PutObject" and str(api_params.get("Key", "")).startswith(
                f"snapshot-raw/{fac.SNAPSHOT_ID}/"):
            seen_raw["value"] = True
        if operation_name == "TransactWriteItems" and seen_raw["value"]:
            raise RuntimeError("crash before W4")
        return original(self, operation_name, api_params)

    with patch.object(BaseClient, "_make_api_call", wrapper):
        with pytest.raises(Exception):
            _run_collector(snapshot_aws, monkeypatch, fake, 1)
    work = _work(snapshot_aws, 1)
    work["lease_expires_at"] = 0
    fac.put_item(snapshot_aws.table, work)
    _run_collector(snapshot_aws, monkeypatch, fake, 1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"


def test_snapshot_spine_e2e_controller_crash_mid_dispatch_recovers(snapshot_aws, monkeypatch):
    record, works, payload = fac.seed_ready_snapshot(
        snapshot_aws.table, snapshot_aws.s3, state="DISPATCHING", netuids=(0, 1, 2))
    for netuid in (0, 1, 2):
        fac.put_item(snapshot_aws.table, fac.make_work_record(
            fac.SNAPSHOT_ID, netuid, "PENDING", dispatch_count=0))
    _run_tick(monkeypatch, fac.FakeProtocolRpc(),
              datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))
    messages = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection"])
    assert len(messages) == 3
    works = [w for w in snapshot_aws.table.query(
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": f"SNAPSHOT#{fac.SNAPSHOT_ID}"})["Items"]
        if w["SK"].startswith("WORK#")]
    assert len(works) == 3


def test_snapshot_spine_e2e_publisher_crash_recovers(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_publication import _seed_validated, _publish, _crash_on
    _seed_validated(snapshot_aws, monkeypatch)
    crash_pred = lambda op, p, log: (
        op == "PutObject" and p.get("Key") == "data/rankings.json"
        and any(o == "UpdateItem" and (q.get("Key") or {}).get("PK") == "SNAPSHOT_POINTER"
                for o, q in log))
    with _crash_on(crash_pred):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"]["snapshot_id"] == fac.SNAPSHOT_ID


def test_snapshot_spine_e2e_lease_expiry_old_token_cannot_complete(snapshot_aws, monkeypatch):
    _open_full(monkeypatch)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECTING", collect_attempts=1,
        lease_token="old-token", lease_owner="old",
        lease_expires_at=0))
    fake = fac.FakeSubtensor()
    _run_collector(snapshot_aws, monkeypatch, fake, 1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECTED"
    assert work["collect_attempts"] == 2
    from src.snapshot.ledger import SnapshotLedger
    try:
        ledger = SnapshotLedger()
    except TypeError:
        from src.config import get_config
        ledger = SnapshotLedger(get_config())
    assert not ledger.complete_collect(
        fac.SNAPSHOT_ID, 1, "old-token", "a" * 64, fac.NOW_EPOCH,
        fac.SNAPSHOT_CREATED_AT)
    assert _snapshot(snapshot_aws)["collected_count"] == 1


def test_snapshot_spine_e2e_snapshot_cannot_complete_with_expected_missing(snapshot_aws, monkeypatch):
    _open_full(monkeypatch)
    for netuid in (0, 1):
        doc = fac.derived_metrics(netuid, snapshot_id=fac.SNAPSHOT_ID)
        _, sha, _ = fac.seed_derived(snapshot_aws.s3, fac.SNAPSHOT_ID, netuid, doc)
        fac.put_item(snapshot_aws.table, fac.make_work_record(
            fac.SNAPSHOT_ID, netuid, "SUCCEEDED", derived_sha256=sha,
            raw_sha256="a" * 64, collect_attempts=1, process_attempts=1))
    record = _snapshot(snapshot_aws)
    record["succeeded_count"] = 2
    fac.put_item(snapshot_aws.table, record)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] not in ("VALIDATED", "PUBLISHED")


def test_snapshot_spine_e2e_complete_blocks_until_all_expected_succeeded(snapshot_aws, monkeypatch):
    _open_full(monkeypatch)
    for netuid in (0, 1):
        doc = fac.derived_metrics(netuid, snapshot_id=fac.SNAPSHOT_ID)
        _, sha, _ = fac.seed_derived(snapshot_aws.s3, fac.SNAPSHOT_ID, netuid, doc)
        fac.put_item(snapshot_aws.table, fac.make_work_record(
            fac.SNAPSHOT_ID, netuid, "SUCCEEDED", derived_sha256=sha,
            raw_sha256="a" * 64, collect_attempts=1, process_attempts=1))
    record = _snapshot(snapshot_aws)
    record["succeeded_count"] = 2
    fac.put_item(snapshot_aws.table, record)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] != "VALIDATED"
    # Complete the last expected netuid, then sealing can succeed.
    doc = fac.derived_metrics(2, snapshot_id=fac.SNAPSHOT_ID)
    _, sha, _ = fac.seed_derived(snapshot_aws.s3, fac.SNAPSHOT_ID, 2, doc)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 2, "SUCCEEDED", derived_sha256=sha,
        raw_sha256="a" * 64, collect_attempts=1, process_attempts=1))
    record = _snapshot(snapshot_aws)
    record["succeeded_count"] = 3
    fac.put_item(snapshot_aws.table, record)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "VALIDATED"


def test_snapshot_spine_e2e_deadline_marks_partial_and_never_complete(snapshot_aws, monkeypatch):
    _open_full(monkeypatch)
    record = _snapshot(snapshot_aws)
    record["deadline_at"] = fac.DEADLINE_AT
    fac.put_item(snapshot_aws.table, record)
    _advance(monkeypatch, now=fac.DEADLINE_AT + 1)
    assert _snapshot(snapshot_aws)["state"] == "PARTIAL"
    for netuid in (0, 1, 2):
        assert _work(snapshot_aws, netuid)["state"] == "DEAD_LETTERED"
    # Never transitions to a publishable state.
    from src.snapshot.ledger import SnapshotLedger
    try:
        ledger = SnapshotLedger()
    except TypeError:
        from src.config import get_config
        ledger = SnapshotLedger(get_config())
    assert not ledger.transition(
        fac.SNAPSHOT_ID, from_states=["VALIDATED"], to_state="PUBLISHED",
        token=None, set_fields={}, extra_condition=None)


def test_snapshot_spine_e2e_protocol_snapshot_fetched_once(snapshot_aws, monkeypatch):
    rpc = _open_full(monkeypatch)
    calls = [c for c in rpc.calls if c["method"] == "state_call"
             and "get_all_credited_flow" in str(c.get("params", [""])[0])]
    assert len(calls) == 1
    assert snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshots/{fac.SNAPSHOT_ID}/protocol.json.gz")["Body"].read()


def test_snapshot_spine_e2e_worker_all_subnet_call_budget_zero(snapshot_aws, monkeypatch):
    _open_full(monkeypatch)
    fake = fac.FakeSubtensor()
    _run_collector(snapshot_aws, monkeypatch, fake, 1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    denied = {"get_all_credited_flow", "get_all_emission_gate_info",
              "get_flow_params", "get_block_emission", "get_all_subnets_netuid"}
    assert not (denied & {c["method"] for c in fake.calls})
    storage_names = {c.get("storage_function") for c in fake.calls
                     if c["method"] == "storage"}
    assert storage_names.isdisjoint({"SubnetEmissionWeights", "SubnetEmissionEnabled",
                                     "MinerBurned", "BlockEmission", "EmissionGateBar"})


def test_snapshot_spine_shadow_never_moves_pointer(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    _run_tick(monkeypatch, fac.FakeProtocolRpc(active_netuids=(1, 2)),
              datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item") is None
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item") is None


def test_snapshot_spine_shadow_compares_field_sets_and_reports_deltas(snapshot_aws, monkeypatch):
    from tests.integration.test_snapshot_spine_migration import (
        _shadow_call, _shadow_snapshot)
    _shadow_snapshot(snapshot_aws, monkeypatch)
    for netuid in (0, 1, 24, 35, 44, 62, 109):
        snapshot_aws.s3.put_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"derived/metrics/{fac.CYCLE_DATE}/{netuid}.json",
            Body=json.dumps(fac.derived_metrics(netuid)).encode())
    _shadow_call(snapshot_aws, monkeypatch, fac.SNAPSHOT_ID, "comparison")
    key = f"snapshots/{fac.SNAPSHOT_ID}/shadow_comparison.json"
    comparison = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=key)["Body"].read())
    blob = json.dumps(comparison).lower()
    assert "field" in blob or "delta" in blob or "parity" in blob


def test_snapshot_spine_cutover_deletes_legacy_schedules_and_guards_legacy(snapshot_aws, monkeypatch):
    import boto3
    scheduler = boto3.client("scheduler", region_name="us-east-1")
    for netuid in (0, 1, 2):
        scheduler.create_schedule(
            Name=f"tao-subnet-{netuid}",
            ScheduleExpression="at(2026-12-27T00:06:00)",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={"Arn": "arn:aws:lambda:us-east-1:123456789012:function:tao-subnet-collector",
                    "RoleArn": "arn:aws:iam::123456789012:role/tao-scheduler"},
            GroupName="default")
    _run_tick(monkeypatch, fac.FakeProtocolRpc(active_netuids=(1, 2)),
              datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc))
    names = {s["Name"] for s in scheduler.list_schedules(
        GroupName="default").get("Schedules", [])}
    assert not {"tao-subnet-0", "tao-subnet-1", "tao-subnet-2"} & names
    # A legacy collector event in on mode is rejected before budget/chain.
    fake = fac.FakeSubtensor()
    from src.subnet_collector import handler
    fac.install_fake_subtensor(monkeypatch, fake)
    result = handler.handle({"netuid": 1, "date": "2026-12-27"}, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    text = json.dumps(result) if isinstance(result, dict) else str(result)
    assert "legacy" in text.lower() or "disabled" in text.lower()
    assert not any(i["PK"].startswith("BUDGET#") and i["SK"] == "collector"
                   for i in snapshot_aws.table.scan()["Items"])


def test_snapshot_spine_rollback_rearms_legacy(snapshot_aws, monkeypatch):
    import boto3
    from tests.integration.test_snapshot_spine_migration import _run_discovery
    fac.put_config(snapshot_aws.table, "off", force_legacy_reseed=True)
    fac.put_item(snapshot_aws.table, {"PK": "CONFIG", "SK": "ACTIVE_SUBNETS",
                                      "netuids": [1, 2],
                                      "last_updated": fac.SNAPSHOT_CREATED_AT})
    monkeypatch.setenv("SUBNET_COLLECTOR_ARN",
                       "arn:aws:lambda:us-east-1:123456789012:function:tao-subnet-collector")
    monkeypatch.setenv("SCHEDULER_ROLE_ARN",
                       "arn:aws:iam::123456789012:role/tao-scheduler")
    _run_discovery(snapshot_aws, monkeypatch, netuids=(1, 2))
    scheduler = boto3.client("scheduler", region_name="us-east-1")
    names = {s["Name"] for s in scheduler.list_schedules(
        GroupName="default").get("Schedules", [])}
    assert {"tao-subnet-1", "tao-subnet-2"} <= names


def test_snapshot_spine_mode_off_is_behavior_identical(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "off")
    fake = fac.FakeSubtensor()
    from src.subnet_collector import handler
    fac.install_fake_subtensor(monkeypatch, fake)
    result = handler.handle({"netuid": 1, "date": fac.CYCLE_DATE,
                             "cycle_id": fac.CYCLE_DATE}, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    assert result["status"] == "complete"
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    assert f"raw/metagraph/{fac.CYCLE_DATE}/1.json" in keys
    assert not any(k.startswith("snapshot-raw/") for k in keys)
    assert not any(k.startswith("snapshots/") for k in keys)
