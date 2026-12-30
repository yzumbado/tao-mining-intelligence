"""Snapshot controller contract tests (moto DynamoDB/S3/SQS + fake RPC).

The controller entry points named in DESIGN 10.1 are run_tick(event_time),
advance(id, now), maintain_after_validate, promote_candidate, supersede_old,
open_cycle, sweep and seal_and_validate. Tests inject the fake chain client via
the optional rpc= keyword (or a module-level rpc factory when present).
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone

import pytest

from tests.fixtures import snapshot_factories as fac


NOON = datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc)
CATCHUP = datetime(2026, 12, 27, 3, 5, tzinfo=timezone.utc)
AFTER_CUTOFF = datetime(2026, 12, 27, 13, 5, tzinfo=timezone.utc)
NEXT_DAY = datetime(2026, 12, 28, 0, 5, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


def _controller():
    from src.snapshot import controller
    return controller


def _install_rpc(monkeypatch, rpc):
    controller = _controller()
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory", "get_chain_rpc"):
        if hasattr(controller, name):
            monkeypatch.setattr(controller, name, lambda *a, **k: rpc)
    for name in ("_rpc", "rpc", "rpc_client"):
        if hasattr(controller, name) and not callable(getattr(controller, name)):
            monkeypatch.setattr(controller, name, rpc, raising=False)
    try:
        from src.snapshot import pin
        for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory"):
            if hasattr(pin, name):
                monkeypatch.setattr(pin, name, lambda *a, **k: rpc)
        for name in ("_rpc", "rpc", "rpc_client"):
            if hasattr(pin, name) and not callable(getattr(pin, name)):
                monkeypatch.setattr(pin, name, rpc, raising=False)
    except Exception:
        pass


def _call_with_rpc(monkeypatch, fn, *args, rpc=None, **kwargs):
    _install_rpc(monkeypatch, rpc)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    if sig is not None and "rpc" in sig.parameters and rpc is not None:
        kwargs["rpc"] = rpc
    return fn(*args, **kwargs)


def _run_tick(monkeypatch, rpc, at=NOON, **kwargs):
    return _call_with_rpc(monkeypatch, _controller().run_tick, at, rpc=rpc, **kwargs)


def _advance(monkeypatch, rpc, snapshot_id, now=fac.NOW_EPOCH):
    return _call_with_rpc(monkeypatch, _controller().advance, snapshot_id, now, rpc=rpc)


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


def _work(aws, snapshot_id, netuid):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": f"WORK#{netuid:04d}"}).get("Item")


def _works(aws, snapshot_id):
    items = aws.table.query(
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": f"SNAPSHOT#{snapshot_id}"})["Items"]
    return [i for i in items if i["SK"].startswith("WORK#")]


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


def _status_text(result):
    if isinstance(result, dict):
        return str(result.get("status") or result.get("outcome") or result)
    return str(result)


def _protocol_rpc(active=(1, 2), **kwargs):
    return fac.FakeProtocolRpc(active_netuids=active, **kwargs)


def _seed_dispatching(aws, *, snapshot_id=fac.SNAPSHOT_ID, state="DISPATCHING"):
    record, works, payload = fac.seed_ready_snapshot(
        aws.table, aws.s3, snapshot_id=snapshot_id, state=state,
        netuids=(0, 1, 2))
    for netuid in (0, 1, 2):
        fac.put_item(aws.table, fac.make_work_record(
            snapshot_id, netuid, "PENDING", dispatch_count=0, source_block_number=100,
            block_hash=fac.BLOCK_HASH))
    return record, payload


def test_controller_opens_one_snapshot_per_cycle(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc()
    _run_tick(monkeypatch, rpc, NOON)
    _run_tick(monkeypatch, rpc, NOON)
    metas = [i for i in snapshot_aws.table.scan()["Items"]
             if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert len(metas) == 1
    cycle = snapshot_aws.table.get_item(
        Key={"PK": f"SNAPSHOT_CYCLE#{fac.CYCLE_KEY}", "SK": "META"})["Item"]
    assert cycle["snapshot_id"] == metas[0]["snapshot_id"]


def test_controller_opens_protocol_only_snapshot_on_non_attach_hours(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc()
    _run_tick(monkeypatch, rpc, AFTER_CUTOFF)
    sid = "snap-20261227T13Z-b100"
    snap = _snapshot(snapshot_aws, sid)
    assert snap is not None
    assert snap["kind"] == "protocol"
    assert snap["state"] == "OBSERVED"
    assert _works(snapshot_aws, sid) == []
    assert snapshot_aws.table.get_item(
        Key={"PK": f"FULL_DAY#{fac.CYCLE_DATE}", "SK": "META"}).get("Item") is None


def test_controller_opens_full_snapshot_at_00_05_with_all_active_netuids(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, NOON)
    snap = _snapshot(snapshot_aws)
    assert snap["kind"] == "full"
    assert snap["expected_netuids"] == [0, 1, 2]
    assert snap["expected_count"] == 3
    assert snap["block_number"] == fac.BLOCK_NUMBER
    full_day = snapshot_aws.table.get_item(
        Key={"PK": f"FULL_DAY#{fac.CYCLE_DATE}", "SK": "META"})["Item"]
    assert full_day["snapshot_id"] == fac.SNAPSHOT_ID


def test_controller_does_not_use_active_list_if_empty(snapshot_aws, monkeypatch):
    # CONFIG|ACTIVE_SUBNETS is a Discovery view and is never authoritative for
    # the expected set (R2.10/B-1). An empty/missing CONFIG list must not block
    # opening from the block-pinned active set.
    fac.put_item(snapshot_aws.table, {"PK": "CONFIG", "SK": "ACTIVE_SUBNETS",
                                      "netuids": [], "last_updated": fac.SNAPSHOT_CREATED_AT})
    rpc = _protocol_rpc(active=(1, 2))
    result = _run_tick(monkeypatch, rpc, NOON)
    assert result is not None
    snap = _snapshot(snapshot_aws)
    assert snap is not None
    assert snap["expected_netuids"] == [0, 1, 2]


def test_controller_fetches_protocol_once_and_writes_protocol_key(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc()
    _run_tick(monkeypatch, rpc, NOON)
    key = f"snapshots/{fac.SNAPSHOT_ID}/protocol.json.gz"
    obj = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)
    assert obj["Body"].read()
    snap = _snapshot(snapshot_aws)
    assert snap["protocol_key"] == key
    assert snap["protocol_sha256"]
    calls = [c for c in rpc.calls if c["method"] == "state_call"
             and "get_all_credited_flow" in str(c.get("params", [""])[0])]
    assert len(calls) == 1


def test_controller_creates_one_work_unit_per_expected_netuid(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, NOON)
    works = _works(snapshot_aws, fac.SNAPSHOT_ID)
    assert len(works) == 3
    assert {int(w["netuid"]) for w in works} == {0, 1, 2}
    assert all(w["state"] == "PENDING" for w in works)


def test_controller_dispatch_sends_every_work_unit_once(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, NOON)
    messages = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection"])
    bodies = [json.loads(m["Body"]) for m in messages]
    assert len(bodies) == 3
    assert bodies == [json.loads(fac.sqs_work_body(netuid=n)) for n in (0, 1, 2)]
    for netuid in (0, 1, 2):
        assert _work(snapshot_aws, fac.SNAPSHOT_ID, netuid)["dispatch_count"] >= 1


def test_controller_resumes_dispatch_after_crash_without_duplicate_work(snapshot_aws, monkeypatch):
    _seed_dispatching(snapshot_aws, state="DISPATCHING")
    rpc = _protocol_rpc()
    _run_tick(monkeypatch, rpc, NOON)
    works = _works(snapshot_aws, fac.SNAPSHOT_ID)
    assert len(works) == 3
    messages = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection"])
    assert len(messages) == 3


def test_controller_advance_after_protocol_write_before_state_cas_uses_same_block(snapshot_aws, monkeypatch):
    record, works, payload = fac.seed_ready_snapshot(
        snapshot_aws.table, snapshot_aws.s3, state="OPEN", netuids=(0, 1, 2))
    # The object exists and was stored at the pin; no protocol_sha256 recorded
    # yet because the controller crashed before S1.
    record["protocol_sha256"] = None
    fac.put_item(snapshot_aws.table, record)
    rpc = _protocol_rpc()
    _advance(monkeypatch, rpc, fac.SNAPSHOT_ID)
    snap = _snapshot(snapshot_aws)
    assert snap["block_number"] == 100
    assert snap["block_hash"] == fac.BLOCK_HASH
    assert snap["state"] in ("DISPATCHING", "OBSERVED")


def test_controller_adopts_existing_protocol_object_after_crash_before_s1(snapshot_aws, monkeypatch):
    record, works, payload = fac.seed_ready_snapshot(
        snapshot_aws.table, snapshot_aws.s3, state="OPEN", netuids=(0, 1, 2))
    # Non-canonical but valid gzip bytes: adoption must record the SHA of the
    # ACTUAL stored bytes and must not require a rebuild to equal them.
    noncanonical = json.dumps(payload, indent=2, sort_keys=False).encode()
    body = fac.gzip_bytes(noncanonical)
    key = f"snapshots/{fac.SNAPSHOT_ID}/protocol.json.gz"
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=body)
    record["protocol_sha256"] = None
    fac.put_item(snapshot_aws.table, record)
    rpc = _protocol_rpc()
    _advance(monkeypatch, rpc, fac.SNAPSHOT_ID)
    snap = _snapshot(snapshot_aws)
    stored = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    assert stored == body
    assert snap["protocol_sha256"] == fac.sha256_hex(body)
    assert snap["state"] == "DISPATCHING"


def test_controller_does_not_advance_when_snapshot_lease_held(snapshot_aws, monkeypatch):
    record, payload = _seed_dispatching(snapshot_aws)
    record["lease_token"] = "other-owner"
    record["lease_expires_at"] = fac.NOW_EPOCH + 3600
    record["state"] = "DISPATCHING"
    fac.put_item(snapshot_aws.table, record)
    rpc = _protocol_rpc()
    _run_tick(monkeypatch, rpc, NOON)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "DISPATCHING"
    assert snap["lease_token"] == "other-owner"
    assert _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection"]) == []


def test_controller_seals_when_all_expected_terminal(snapshot_aws, monkeypatch):
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3)
    rpc = _protocol_rpc()
    _advance(monkeypatch, rpc, fac.SNAPSHOT_ID)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "VALIDATED", snap.get("error_code")
    assert snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=f"snapshots/{fac.SNAPSHOT_ID}/manifest.json")
    assert snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=f"snapshots/{fac.SNAPSHOT_ID}/validation.json")


def test_controller_seals_partial_at_deadline_and_marks_missing(snapshot_aws, monkeypatch):
    record = fac.make_snapshot_record(state="AWAITING_WORKERS", protocol_sha256="b" * 64,
                                      deadline_at=fac.DEADLINE_AT)
    fac.seed_snapshot(snapshot_aws.table, record)
    fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, 0, "SUCCEEDED", collect_attempts=1,
                  process_attempts=1, derived_sha256="a" * 64, raw_sha256="a" * 64)
    fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, 1, "PENDING")
    # netuid 2 deliberately has no work row at all.
    rpc = _protocol_rpc()
    _advance(monkeypatch, rpc, fac.SNAPSHOT_ID, now=fac.DEADLINE_AT + 1)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "PARTIAL"
    works = _works(snapshot_aws, fac.SNAPSHOT_ID)
    assert len(works) == 3
    assert all(w["state"] in ("SUCCEEDED", "DEAD_LETTERED") for w in works)
    missing = [w for w in works if int(w["netuid"]) in (1, 2)]
    assert all(w["state"] == "DEAD_LETTERED" for w in missing)
    assert all(w["failure_code"] == "deadline_exceeded" for w in missing)
    assert snap["failed_count"] == 2
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_INDEX", "SK": fac.CYCLE_KEY}).get("Item") is None


def test_controller_validation_failure_sets_invalid(snapshot_aws, monkeypatch):
    def corrupt(doc, netuid):
        if netuid == 1:
            doc["metadata"]["source_block_number"] = 999
            doc["data"]["incentive_burn"] = None
        return doc

    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 derived_override=corrupt)
    rpc = _protocol_rpc()
    _advance(monkeypatch, rpc, fac.SNAPSHOT_ID)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "INVALID"
    assert snap["validation_status"] == "failed"


def test_controller_protocol_failure_retries_same_block_then_failed(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc()
    original = rpc._dispatch

    def failing(method, params, block):
        if method == "state_call" and params and "get_all_credited_flow" in str(params[0]):
            raise RuntimeError("rpc down")
        return original(method, params, block)

    monkeypatch.setattr(rpc, "_dispatch", failing)
    # First tick opens the cycle; the next two OPEN claims retry the SAME
    # snapshot and SAME block pin. Protocol backoff is the next tick.
    _run_tick(monkeypatch, rpc, NOON)
    for index in range(2):
        _advance(monkeypatch, rpc, fac.SNAPSHOT_ID, now=fac.NOW_EPOCH + 130 * (index + 1))
        snap = _snapshot(snapshot_aws)
        assert snap is not None
        assert snap["block_number"] == 100
        assert snap["block_hash"] == fac.BLOCK_HASH
    snap = _snapshot(snapshot_aws)
    assert snap["attempt_count"] == 3
    assert snap["state"] == "FAILED"
    assert _works(snapshot_aws, fac.SNAPSHOT_ID) == []
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_INDEX", "SK": fac.CYCLE_KEY}).get("Item") is None


def test_controller_sets_candidate_only_for_validated(snapshot_aws, monkeypatch):
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3)
    rpc = _protocol_rpc()
    _advance(monkeypatch, rpc, fac.SNAPSHOT_ID)
    assert _snapshot(snapshot_aws)["state"] == "VALIDATED"
    # promote_candidate is a separate idempotent step after S6 (B-2).
    controller = _controller()
    if hasattr(controller, "promote_candidate"):
        controller.promote_candidate(snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH)
    candidate = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item")
    assert candidate is not None
    assert candidate["snapshot_id"] == fac.SNAPSHOT_ID
    # A shadow snapshot can never be VALIDATED or set the candidate pointer.
    fac.put_item(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id="snap-20261227T00Z-shadow", kind="shadow", mode="shadow",
        state="SHADOW_COMPLETE", protocol_sha256="b" * 64))
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"})["Item"]["snapshot_id"] == fac.SNAPSHOT_ID


def test_controller_sets_day_map_and_removes_index_at_terminal(snapshot_aws, monkeypatch):
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3)
    rpc = _protocol_rpc()
    _advance(monkeypatch, rpc, fac.SNAPSHOT_ID)
    controller = _controller()
    if hasattr(controller, "maintain_after_validate"):
        _call_with_rpc(monkeypatch, controller.maintain_after_validate,
                       fac.SNAPSHOT_ID, fac.NOW_EPOCH, rpc=rpc)
    elif hasattr(controller, "promote_candidate"):
        controller.promote_candidate(snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH)
    day_map = snapshot_aws.table.get_item(
        Key={"PK": f"SNAPSHOT_DAY#{fac.CYCLE_DATE}", "SK": "META"}).get("Item")
    assert day_map is not None
    assert day_map["snapshot_id"] == fac.SNAPSHOT_ID
    # A terminal snapshot's index entry is removed in the same terminal step.
    fac.put_item(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id="snap-20261227T05Z-b100", cycle_key="20261227T05Z",
        state="PARTIAL", protocol_sha256="b" * 64))
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_INDEX", "SK": "20261227T05Z",
                                      "snapshot_id": "snap-20261227T05Z-b100",
                                      "cycle_key": "20261227T05Z"})
    fac.put_config(snapshot_aws.table, "on")
    if hasattr(controller, "sweep"):
        _call_with_rpc(monkeypatch, controller.sweep, rpc=rpc)
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_INDEX", "SK": "20261227T05Z"}).get("Item") is None


def test_controller_respects_invocation_budget(snapshot_aws, monkeypatch):
    from datetime import datetime as _dt, timezone as _tz
    date = _dt.now(_tz.utc).strftime("%Y-%m-%d")
    fac.put_item(snapshot_aws.table, {
        "PK": f"BUDGET#{date}", "SK": "snapshot_controller",
        "invocations": 26, "ttl": 2_000_000_000})
    rpc = _protocol_rpc()
    result = _run_tick(monkeypatch, rpc, NOON)
    assert "budget" in _status_text(result).lower()
    metas = [i for i in snapshot_aws.table.scan()["Items"]
             if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert metas == []


def test_controller_mode_off_returns_disabled_before_budget(snapshot_aws, monkeypatch):
    from datetime import datetime as _dt, timezone as _tz
    fac.put_config(snapshot_aws.table, "off")
    date = _dt.now(_tz.utc).strftime("%Y-%m-%d")
    fac.put_item(snapshot_aws.table, {
        "PK": f"BUDGET#{date}", "SK": "snapshot_controller",
        "invocations": 26, "ttl": 2_000_000_000})
    rpc = _protocol_rpc()
    result = _run_tick(monkeypatch, rpc, NOON)
    text = _status_text(result).lower()
    assert "disabled" in text
    assert "budget" not in text
    assert rpc.calls == []
    metas = [i for i in snapshot_aws.table.scan()["Items"]
             if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert metas == []


def test_controller_on_cutover_deletes_all_legacy_subnet_schedules(snapshot_aws, monkeypatch):
    import boto3
    scheduler = boto3.client("scheduler", region_name="us-east-1")
    for netuid in (0, 1, 2):
        scheduler.create_schedule(
            Name=f"tao-subnet-{netuid}",
            ScheduleExpression="at(2026-12-27T00:06:00)",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={"Arn": "arn:aws:lambda:us-east-1:123456789012:function:tao-subnet-collector",
                    "RoleArn": "arn:aws:iam::123456789012:role/tao-scheduler"},
            GroupName="default",
        )
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, NOON)
    schedules = scheduler.list_schedules(GroupName="default").get("Schedules", [])
    names = {s["Name"] for s in schedules}
    assert not (names & {"tao-subnet-0", "tao-subnet-1", "tao-subnet-2"})
    snap = _snapshot(snapshot_aws)
    assert snap is not None
    assert snap["legacy_schedules_deleted"] == 3


def test_controller_does_not_open_second_snapshot_for_cycle_in_terminal_state(snapshot_aws, monkeypatch):
    terminal = fac.make_snapshot_record(state="OBSERVED", protocol_sha256="b" * 64)
    fac.seed_snapshot(snapshot_aws.table, terminal)
    rpc = _protocol_rpc()
    _run_tick(monkeypatch, rpc, NOON)
    metas = [i for i in snapshot_aws.table.scan()["Items"]
             if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert len(metas) == 1
    assert metas[0]["state"] == "OBSERVED"


def test_controller_sweep_redrives_pending_retry_and_collected_units(snapshot_aws, monkeypatch):
    record = fac.make_snapshot_record(state="AWAITING_WORKERS", protocol_sha256="b" * 64)
    fac.seed_snapshot(snapshot_aws.table, record)
    fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, 0, "PENDING",
                  dispatch_count=1, dispatched_at="2026-12-27T00:00:00+00:00")
    fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, 1, "COLLECT_RETRY_WAIT",
                  collect_attempts=1, next_attempt_at=fac.NOW_EPOCH - 1)
    fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, 2, "COLLECTED",
                  collect_attempts=1, raw_sha256="a" * 64,
                  collected_at=fac.SNAPSHOT_CREATED_AT)
    rpc = _protocol_rpc()
    _run_tick(monkeypatch, rpc, NOON)
    collection = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection"])
    process = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-process-subnet"])
    work_netuids = {json.loads(m["Body"]).get("netuid") for m in collection}
    process_netuids = {json.loads(m["Body"]).get("netuid") for m in process}
    assert {0, 1} <= work_netuids
    assert 2 in process_netuids


def test_controller_uses_event_time_for_daily_attach(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, NOON)
    snap = _snapshot(snapshot_aws)
    assert snap["cycle_key"] == "20261227T00Z"
    assert snap["cycle_date"] == "2026-12-27"
    assert snap["kind"] == "full"
    assert snap["created_at"].startswith("2026-12-27")


def test_daily_attach_catch_up_after_missed_0005(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, CATCHUP)
    sid = "snap-20261227T03Z-b100"
    snap = _snapshot(snapshot_aws, sid)
    assert snap is not None
    assert snap["kind"] == "full"
    assert snap["cycle_key"] == "20261227T03Z"
    assert snap["cycle_date"] == "2026-12-27"
    full_day = snapshot_aws.table.get_item(
        Key={"PK": f"FULL_DAY#{fac.CYCLE_DATE}", "SK": "META"})["Item"]
    assert full_day["snapshot_id"] == sid


def test_cutover_after_shadow_attach_waits_next_utc_date(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, NOON)
    shadow = _snapshot(snapshot_aws)
    assert shadow["kind"] == "shadow"
    fac.put_config(snapshot_aws.table, "on")
    _run_tick(monkeypatch, rpc, CATCHUP)
    # Same UTC date: FULL_DAY is shadow and is not convertible; no full opens.
    full_date = snapshot_aws.table.get_item(
        Key={"PK": f"FULL_DAY#{fac.CYCLE_DATE}", "SK": "META"})["Item"]
    assert full_date["snapshot_id"] == fac.SNAPSHOT_ID
    all_metas = [i for i in snapshot_aws.table.scan()["Items"]
                 if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert not any(i.get("kind") == "full" and i.get("cycle_date") == "2026-12-27"
                   for i in all_metas)
    # Next UTC date opens a full snapshot.
    _run_tick(monkeypatch, rpc, NEXT_DAY)
    next_snap = _snapshot(snapshot_aws, "snap-20261228T00Z-b100")
    assert next_snap is not None
    assert next_snap["kind"] == "full"


def test_cutover_requires_mode_on_before_attach_tick(snapshot_aws, monkeypatch):
    # Mode is changed to on AFTER the 00:05 tick (which opened a protocol or
    # shadow snapshot). A later same-date tick must not acquire FULL_DAY.
    fac.put_config(snapshot_aws.table, "shadow")
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, NOON.replace(hour=0, minute=5))
    shadow_id = _snapshot(snapshot_aws)["snapshot_id"]
    fac.put_config(snapshot_aws.table, "on")
    _run_tick(monkeypatch, rpc, CATCHUP)
    full_date = snapshot_aws.table.get_item(
        Key={"PK": f"FULL_DAY#{fac.CYCLE_DATE}", "SK": "META"}).get("Item")
    assert full_date is not None
    assert full_date["snapshot_id"] == shadow_id
    assert _snapshot(snapshot_aws, shadow_id)["kind"] == "shadow"
    all_metas = [i for i in snapshot_aws.table.scan()["Items"]
                 if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert not any(i.get("kind") == "full" for i in all_metas)


def test_controller_heartbeat_written_every_tick(snapshot_aws, monkeypatch):
    rpc = _protocol_rpc()
    _run_tick(monkeypatch, rpc, NOON)
    first = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CONTROL", "SK": "HEARTBEAT"}).get("Item")
    assert first is not None
    assert first["last_tick_at"]
    _run_tick(monkeypatch, rpc, CATCHUP)
    second = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CONTROL", "SK": "HEARTBEAT"}).get("Item")
    assert second["last_tick_at"] != first["last_tick_at"]


def test_controller_does_not_delete_legacy_schedules_without_full_day_slot(snapshot_aws, monkeypatch):
    import boto3
    scheduler = boto3.client("scheduler", region_name="us-east-1")
    for netuid in (0, 1, 2):
        scheduler.create_schedule(
            Name=f"tao-subnet-{netuid}",
            ScheduleExpression="at(2026-12-27T14:00:00)",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={"Arn": "arn:aws:lambda:us-east-1:123456789012:function:tao-subnet-collector",
                    "RoleArn": "arn:aws:iam::123456789012:role/tao-scheduler"},
            GroupName="default")
    rpc = _protocol_rpc(active=(1, 2))
    # 13:05 is after the catch-up cutoff, so no full attach can be acquired.
    _run_tick(monkeypatch, rpc, AFTER_CUTOFF)
    names = {s["Name"] for s in scheduler.list_schedules(
        GroupName="default").get("Schedules", [])}
    assert {"tao-subnet-0", "tao-subnet-1", "tao-subnet-2"} <= names
    metas = [i for i in snapshot_aws.table.scan()["Items"]
             if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert not any(i.get("kind") == "full" for i in metas)


def test_full_day_shadow_slot_not_convertible_documented(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    rpc = _protocol_rpc(active=(1, 2))
    _run_tick(monkeypatch, rpc, NOON)
    full_day = snapshot_aws.table.get_item(
        Key={"PK": f"FULL_DAY#{fac.CYCLE_DATE}", "SK": "META"})["Item"]
    shadow_id = full_day["snapshot_id"]
    assert _snapshot(snapshot_aws, shadow_id)["kind"] == "shadow"
    fac.put_config(snapshot_aws.table, "on")
    _run_tick(monkeypatch, rpc, CATCHUP)
    full_day_after = snapshot_aws.table.get_item(
        Key={"PK": f"FULL_DAY#{fac.CYCLE_DATE}", "SK": "META"})["Item"]
    assert full_day_after["snapshot_id"] == shadow_id
    metas = [i for i in snapshot_aws.table.scan()["Items"]
             if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert not any(i.get("kind") == "full" for i in metas)


def test_protocol_expected_set_comes_from_block_pinned_active_set(snapshot_aws, monkeypatch):
    head = "0x" + "ff" * 32
    rpc = fac.FakeProtocolRpc(
        block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH,
        finalized_head=fac.BLOCK_HASH, head=head,
        active_netuids=(9,),
        active_by_block={fac.BLOCK_HASH: [1, 5], head: [9]})
    # CONFIG is a Discovery view, not the expected set.
    fac.put_item(snapshot_aws.table, {"PK": "CONFIG", "SK": "ACTIVE_SUBNETS",
                                      "netuids": [7], "last_updated": fac.SNAPSHOT_CREATED_AT})
    _run_tick(monkeypatch, rpc, NOON)
    snap = _snapshot(snapshot_aws)
    assert snap["expected_netuids"] == [0, 1, 5]
    assert snap["block_hash"] == fac.BLOCK_HASH


def test_seal_from_dispatching_with_missing_work_rows_counts(snapshot_aws, monkeypatch):
    record = fac.make_snapshot_record(
        state="DISPATCHING", protocol_sha256="b" * 64,
        deadline_at=fac.DEADLINE_AT)
    fac.seed_snapshot(snapshot_aws.table, record)
    fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, 0, "SUCCEEDED",
                  collect_attempts=1, process_attempts=1,
                  derived_sha256="a" * 64, raw_sha256="a" * 64)
    # netuid 1 and 2 have no work row at all.
    rpc = _protocol_rpc()
    _advance(monkeypatch, rpc, fac.SNAPSHOT_ID, now=fac.DEADLINE_AT + 1)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "PARTIAL"
    works = _works(snapshot_aws, fac.SNAPSHOT_ID)
    assert {int(w["netuid"]) for w in works} == {0, 1, 2}
    assert snap["succeeded_count"] + snap["failed_count"] == snap["expected_count"]
    assert all(w["state"] in ("SUCCEEDED", "DEAD_LETTERED") for w in works)


def test_day_map_midnight_collision_does_not_cancel_seal(snapshot_aws, monkeypatch):
    record, payload, netuids = fac.make_ready_all_succeeded(
        snapshot_aws.table, snapshot_aws.s3)
    # A block just before midwinter midnight UTC; the cycle date is still the
    # 27th (cycle_key UTC date), never block_timestamp's date.
    record["block_timestamp"] = "2026-12-26T23:59:59+00:00"
    fac.put_item(snapshot_aws.table, record)
    _advance(monkeypatch, _protocol_rpc(), fac.SNAPSHOT_ID)
    assert _snapshot(snapshot_aws)["state"] == "VALIDATED"
    controller = _controller()
    if hasattr(controller, "maintain_after_validate"):
        _call_with_rpc(monkeypatch, controller.maintain_after_validate,
                       fac.SNAPSHOT_ID, fac.NOW_EPOCH, rpc=_protocol_rpc())
    elif hasattr(controller, "promote_candidate"):
        controller.promote_candidate(snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH)
    day_map = snapshot_aws.table.get_item(
        Key={"PK": f"SNAPSHOT_DAY#{fac.CYCLE_DATE}", "SK": "META"}).get("Item")
    assert day_map is not None
    assert day_map["snapshot_id"] == fac.SNAPSHOT_ID
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_DAY#2026-12-26", "SK": "META"}).get("Item") is None


def test_seal_candidate_loses_does_not_stick_in_sealing(snapshot_aws, monkeypatch):
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                      "snapshot_id": "snap-newer", "cycle_key": "20261228T00Z",
                                      "validated_at": fac.SNAPSHOT_CREATED_AT})
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3)
    _advance(monkeypatch, _protocol_rpc(), fac.SNAPSHOT_ID)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "VALIDATED"
    candidate = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"})["Item"]
    assert candidate["snapshot_id"] == "snap-newer"


def test_superseded_validated_reaches_terminal(snapshot_aws, monkeypatch):
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_POINTER", "SK": "CURRENT",
                                      "snapshot_id": "snap-20261228T00Z-b200",
                                      "cycle_key": "20261228T00Z",
                                      "publication_seq": 2026122800,
                                      "block_number": 200, "block_hash": "0x" + "22" * 32,
                                      "published_at": fac.SNAPSHOT_CREATED_AT,
                                      "publication_sha256": "0" * 64})
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id="snap-20261227T00Z-b100", state="VALIDATED",
        protocol_sha256="b" * 64))
    controller = _controller()
    rpc = _protocol_rpc()
    if hasattr(controller, "sweep"):
        _call_with_rpc(monkeypatch, controller.sweep, rpc=rpc)
    else:
        _advance(monkeypatch, rpc, "snap-20261227T00Z-b100")
    snap = _snapshot(snapshot_aws, "snap-20261227T00Z-b100")
    assert snap["state"] == "SUPERSEDED"
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_INDEX", "SK": fac.CYCLE_KEY}).get("Item") is None


def test_superseded_publishing_reaches_terminal(snapshot_aws, monkeypatch):
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_POINTER", "SK": "CURRENT",
                                      "snapshot_id": "snap-20261228T00Z-b200",
                                      "cycle_key": "20261228T00Z",
                                      "publication_seq": 2026122800,
                                      "block_number": 200, "block_hash": "0x" + "22" * 32,
                                      "published_at": fac.SNAPSHOT_CREATED_AT,
                                      "publication_sha256": "0" * 64})
    record = fac.make_snapshot_record(
        snapshot_id="snap-20261227T00Z-b100", state="PUBLISHING",
        protocol_sha256="b" * 64)
    record["lease_token"] = "expired"
    record["lease_expires_at"] = fac.NOW_EPOCH - 10
    fac.seed_snapshot(snapshot_aws.table, record)
    controller = _controller()
    rpc = _protocol_rpc()
    if hasattr(controller, "sweep"):
        _call_with_rpc(monkeypatch, controller.sweep, rpc=rpc)
    else:
        _advance(monkeypatch, rpc, "snap-20261227T00Z-b100")
    snap = _snapshot(snapshot_aws, "snap-20261227T00Z-b100")
    assert snap["state"] == "SUPERSEDED"
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_INDEX", "SK": fac.CYCLE_KEY}).get("Item") is None


def test_deadline_w13_does_not_send_dlq(snapshot_aws, monkeypatch):
    record = fac.make_snapshot_record(
        state="AWAITING_WORKERS", protocol_sha256="b" * 64,
        deadline_at=fac.DEADLINE_AT)
    fac.seed_snapshot(snapshot_aws.table, record)
    for netuid in (0, 1, 2):
        fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, netuid, "PENDING")
    _advance(monkeypatch, _protocol_rpc(), fac.SNAPSHOT_ID, now=fac.DEADLINE_AT + 1)
    assert _snapshot(snapshot_aws)["state"] == "PARTIAL"
    assert _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection-dlq"]) == []
    assert _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-process-subnet-dlq"]) == []


def test_sealer_requeries_after_w13_condition_conflict(snapshot_aws, monkeypatch):
    from unittest.mock import patch
    from botocore.client import BaseClient
    record = fac.make_snapshot_record(
        state="AWAITING_WORKERS", protocol_sha256="b" * 64,
        deadline_at=fac.DEADLINE_AT)
    fac.seed_snapshot(snapshot_aws.table, record)
    for netuid in (0, 1, 2):
        fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, netuid, "PENDING")
    original = BaseClient._make_api_call
    state = {"mutated": False}

    def mutating(self, operation_name, api_params):
        if operation_name == "TransactWriteItems" and not state["mutated"]:
            state["mutated"] = True
            original(self, "UpdateItem", {
                "TableName": fac.TABLE_NAME,
                "Key": {"PK": {"S": f"SNAPSHOT#{fac.SNAPSHOT_ID}"},
                        "SK": {"S": "WORK#0001"}},
                "UpdateExpression": "SET #state = :st",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {":st": {"S": "COLLECTED"}},
            })
        return original(self, operation_name, api_params)

    with patch.object(BaseClient, "_make_api_call", mutating):
        _advance(monkeypatch, _protocol_rpc(), fac.SNAPSHOT_ID,
                 now=fac.DEADLINE_AT + 1)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "PARTIAL"
    works = _works(snapshot_aws, fac.SNAPSHOT_ID)
    assert all(w["state"] in ("SUCCEEDED", "DEAD_LETTERED") for w in works)
    assert snap["succeeded_count"] + snap["failed_count"] == snap["expected_count"]
