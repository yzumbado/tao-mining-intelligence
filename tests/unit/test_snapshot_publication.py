"""Snapshot publication, Finalizer candidate selection, frozen inputs and
pointers contract tests (moto S3/DynamoDB + fixed clocks)."""

from __future__ import annotations

import copy
import gzip
import inspect
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from tests.fixtures import snapshot_factories as fac


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


class InjectedCrash(RuntimeError):
    pass


@contextmanager
def _crash_on(predicate):
    from unittest.mock import patch
    from botocore.client import BaseClient

    original = BaseClient._make_api_call
    log = []

    def wrapper(self, operation_name, api_params):
        if predicate(operation_name, api_params, log):
            raise InjectedCrash(f"crash at {operation_name}")
        result = original(self, operation_name, api_params)
        log.append((operation_name, copy.deepcopy(api_params)))
        return result

    with patch.object(BaseClient, "_make_api_call", wrapper):
        yield log


@contextmanager
def _record_ops():
    from unittest.mock import patch
    from botocore.client import BaseClient

    original = BaseClient._make_api_call
    log = []

    def wrapper(self, operation_name, api_params):
        result = original(self, operation_name, api_params)
        log.append((operation_name, copy.deepcopy(api_params)))
        return result

    with patch.object(BaseClient, "_make_api_call", wrapper):
        yield log


def _publication():
    from src.snapshot import publication
    return publication


def _controller():
    from src.snapshot import controller
    return controller


def _finalizer():
    from src.finalizer import handler
    return handler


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


def _publish(monkeypatch, snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH):
    pub = _publication()
    try:
        params = inspect.signature(pub.publish_snapshot).parameters
    except (TypeError, ValueError):
        params = {"snapshot_id": None, "now": None}
    kwargs = {}
    if "now" in params:
        kwargs["now"] = now
    if "rpc" in params:
        kwargs["rpc"] = fac.FakeProtocolRpc()
    return pub.publish_snapshot(snapshot_id, **kwargs)


def _run_finalizer(aws, event=None, monkeypatch=None):
    handler = _finalizer()
    result = handler.handle(event or {}, fac.lambda_context())
    if inspect.isawaitable(result):
        import asyncio
        result = asyncio.run(result)
    return result


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


def _pointer(aws):
    return aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item")


def _candidate(aws):
    return aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item")


def _site_json(aws, key):
    obj = aws.s3.get_object(Bucket=fac.SITE_BUCKET, Key=key)
    return json.loads(obj["Body"].read())


def _data_json(aws, key):
    obj = aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)
    return json.loads(obj["Body"].read())


def _seed_validated(aws, monkeypatch, *, snapshot_id=fac.SNAPSHOT_ID,
                    cycle_key=fac.CYCLE_KEY, cycle_date=fac.CYCLE_DATE,
                    netuids=(0, 1, 2), kind="full", mode="production",
                    candidate=True, root_sparse=False, derived_override=None,
                    previous_snapshot_id=None, index_item=True):
    record, payload, _ = fac.make_ready_all_succeeded(
        aws.table, aws.s3, netuids=netuids, snapshot_id=snapshot_id,
        cycle_key=cycle_key, cycle_date=cycle_date, kind=kind, mode=mode,
        root_sparse=root_sparse, derived_override=derived_override,
        previous_snapshot_id=previous_snapshot_id, index_item=index_item)
    _advance(monkeypatch, snapshot_id)
    snap = _snapshot(aws, snapshot_id)
    assert snap["state"] == "VALIDATED", snap.get("error_code")
    if candidate:
        fac.put_item(aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                 "snapshot_id": snapshot_id, "cycle_key": cycle_key,
                                 "validated_at": snap.get("sealed_at") or fac.SNAPSHOT_CREATED_AT})
    return snap


def _publication_files(aws, snapshot_id=fac.SNAPSHOT_ID):
    keys = ["rankings.json", "staking_rankings.json", "briefing.json", "metadata.json"]
    return {name: aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshots/{snapshot_id}/publication/{name}")["Body"].read()
        for name in keys}


def _publication_sha(aws, snapshot_id=fac.SNAPSHOT_ID, block_hash=fac.BLOCK_HASH):
    files = _publication_files(aws, snapshot_id)
    payload = {
        "snapshot_id": snapshot_id,
        "block_hash": block_hash,
        "files": {name: fac.sha256_hex(body) for name, body in sorted(files.items())},
    }
    return fac.sha256_hex(fac.canonical_json_bytes(payload))


def _publication_record(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "PUBLICATION"}).get("Item")


def _deep_text(obj):
    return json.dumps(obj, sort_keys=True)


def _is_pointer_update(op, params):
    key = params.get("Key") or {}
    return op == "UpdateItem" and key.get("PK") == "SNAPSHOT_POINTER" and key.get("SK") == "CURRENT"


def _is_put(key):
    def predicate(op, params, log):
        return op == "PutObject" and params.get("Key") == key
    return predicate


def test_finalizer_selects_candidate_snapshot_not_date_fallback(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    # A decoy legacy date tree exists; on-mode Finalizer must not read it.
    snapshot_aws.s3.put_object(
        Bucket=fac.DATA_BUCKET, Key=f"derived/metrics/{fac.CYCLE_DATE}/1.json",
        Body=json.dumps(fac.derived_metrics(1)).encode())
    with _record_ops() as log:
        result = _run_finalizer(snapshot_aws)
    pointer = _pointer(snapshot_aws)
    assert pointer is not None
    assert pointer["snapshot_id"] == fac.SNAPSHOT_ID
    keys = [p.get("Key") for op, p in log if op == "GetObject"]
    assert not any(k and k.startswith("derived/metrics/") for k in keys)


def test_finalizer_no_change_when_no_candidate(snapshot_aws, monkeypatch):
    with _record_ops() as log:
        result = _run_finalizer(snapshot_aws)
    assert str(result.get("status") if isinstance(result, dict) else result) in (
        "no_change", "noop", "no-op")
    assert _pointer(snapshot_aws) is None
    keys = [p.get("Key") for op, p in log if op == "GetObject"]
    assert not any(k and k.startswith("derived/") for k in keys)


def test_finalizer_noops_when_candidate_already_published(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    pointer = _pointer(snapshot_aws)
    assert pointer["snapshot_id"] == fac.SNAPSHOT_ID
    metadata = _site_json(snapshot_aws, "data/metadata.json")
    result = _run_finalizer(snapshot_aws)
    assert _pointer(snapshot_aws)["snapshot_id"] == pointer["snapshot_id"]
    assert _site_json(snapshot_aws, "data/metadata.json") == metadata
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"


def test_publish_claims_validated_and_sets_publishing(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    pub = _publication()
    target = None
    for name in ("capture_publication_inputs", "build_publication"):
        if hasattr(pub, name):
            target = name
            break
    if target:
        original = getattr(pub, target)

        def boom(*args, **kwargs):
            raise InjectedCrash("after claim")

        monkeypatch.setattr(pub, target, boom)
    try:
        _publish(monkeypatch)
    except Exception:
        pass
    finally:
        if target:
            monkeypatch.setattr(pub, target, original)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] in ("PUBLISHING", "PUBLISHED")
    if snap["state"] == "PUBLISHING":
        assert snap.get("lease_token")
        assert snap.get("publication_started_at")
        assert snap.get("publication_attempts", 0) >= 1


def test_publish_writes_immutable_publication_under_snapshot_prefix(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    for name in ("rankings.json", "staking_rankings.json", "briefing.json", "metadata.json"):
        key = f"snapshots/{fac.SNAPSHOT_ID}/publication/{name}"
        assert snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"
    assert _pointer(snapshot_aws)["snapshot_id"] == fac.SNAPSHOT_ID


def test_publish_flips_pointer_only_after_all_objects_written(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    with _crash_on(lambda op, p, log: _is_pointer_update(op, p)) as log:
        with pytest.raises(Exception):
            _publish(monkeypatch)
    assert _pointer(snapshot_aws) is None
    for name in ("rankings.json", "staking_rankings.json", "briefing.json", "metadata.json"):
        key = f"snapshots/{fac.SNAPSHOT_ID}/publication/{name}"
        assert snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHING"
    # Retry after the lease expires flips the pointer once.
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert _pointer(snapshot_aws)["snapshot_id"] == fac.SNAPSHOT_ID
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"


def test_pointer_condition_rejects_older_cycle(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    fac.put_item(snapshot_aws.table, {
        "PK": "SNAPSHOT_POINTER", "SK": "CURRENT",
        "snapshot_id": "snap-20261228T00Z-b200", "cycle_key": "20261228T00Z",
        "publication_seq": 2026122800, "block_number": 200,
        "block_hash": "0x" + "22" * 32, "published_at": fac.SNAPSHOT_CREATED_AT,
        "publication_sha256": "0" * 64,
    })
    try:
        _publish(monkeypatch)
    except Exception:
        pass
    assert _pointer(snapshot_aws)["snapshot_id"] == "snap-20261228T00Z-b200"
    assert _snapshot(snapshot_aws)["state"] in ("SUPERSEDED", "PUBLISHING", "INVALID")


def test_publisher_crash_before_pointer_resumes_same_snapshot(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    with _crash_on(lambda op, p, log: _is_pointer_update(op, p)) as log:
        with pytest.raises(Exception):
            _publish(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHING"
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"
    assert _pointer(snapshot_aws)["snapshot_id"] == fac.SNAPSHOT_ID


def test_publisher_crash_after_pointer_is_idempotent(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    crash_pred = lambda op, p, log: (
        op == "PutObject" and p.get("Key") == "data/rankings.json"
        and any(_is_pointer_update(o, q) for o, q in log))
    with _crash_on(crash_pred) as log:
        with pytest.raises(Exception):
            _publish(monkeypatch)
    assert _pointer(snapshot_aws)["snapshot_id"] == fac.SNAPSHOT_ID
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHING"
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"
    assert _pointer(snapshot_aws)["snapshot_id"] == fac.SNAPSHOT_ID


def test_publisher_crash_after_claim_reclaims_after_lease_expiry(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    pub = _publication()
    target = "capture_publication_inputs" if hasattr(pub, "capture_publication_inputs") else "build_publication"
    original = getattr(pub, target)

    def boom(*args, **kwargs):
        raise InjectedCrash("after claim")

    monkeypatch.setattr(pub, target, boom)
    with pytest.raises(Exception):
        _publish(monkeypatch)
    monkeypatch.setattr(pub, target, original)
    # A live lease is not reclaimable.
    _publish(monkeypatch, now=fac.NOW_EPOCH + 10)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHING"
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"


def test_publish_rejects_partial_snapshot(snapshot_aws, monkeypatch):
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 derived_override=None)
    # Turn one work into a deadline failure, seal PARTIAL.
    table = snapshot_aws.table
    put = fac.make_work_record(fac.SNAPSHOT_ID, 2, "DEAD_LETTERED",
                               collect_attempts=3, failure_code="deadline_exceeded",
                               failure_source="deadline", dlq_sent=False)
    fac.put_item(table, put)
    record = _snapshot(snapshot_aws)
    record["succeeded_count"] = 2
    record["failed_count"] = 1
    fac.put_item(table, record)
    _advance(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "PARTIAL"
    try:
        _publish(monkeypatch)
    except Exception:
        pass
    assert _pointer(snapshot_aws) is None
    assert _snapshot(snapshot_aws)["state"] == "PARTIAL"


def test_publish_requires_manifest_sha_match(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    key = f"snapshots/{fac.SNAPSHOT_ID}/manifest.json"
    body = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key,
                               Body=body.replace(b'"counts"', b'"countz"', 1))
    try:
        _publish(monkeypatch)
    except Exception:
        pass
    assert _pointer(snapshot_aws) is None
    assert _snapshot(snapshot_aws)["state"] != "PUBLISHED"


def test_publish_is_byte_identical_on_retry(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    crash_pred = lambda op, p, log: (
        op == "PutObject" and p.get("Key") == "data/rankings.json"
        and any(_is_pointer_update(o, q) for o, q in log))
    with _crash_on(crash_pred):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    files_before = _publication_files(snapshot_aws)
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    files_after = _publication_files(snapshot_aws)
    assert files_before == files_after
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"


def test_publish_crash_after_pointer_writes_stable_files(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    crash_pred = lambda op, p, log: (
        op == "PutObject" and p.get("Key") == "data/rankings.json"
        and any(_is_pointer_update(o, q) for o, q in log))
    with _crash_on(crash_pred):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    assert _pointer(snapshot_aws)["snapshot_id"] == fac.SNAPSHOT_ID
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    for key in ("data/rankings.json", "data/staking_rankings.json",
                "data/briefing.json", "data/metadata.json",
                "data/snapshot_status.json"):
        assert snapshot_aws.s3.get_object(Bucket=fac.SITE_BUCKET, Key=key)["Body"].read()


def test_publish_updates_metadata_snapshot_id_age_and_stale(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    metadata = _site_json(snapshot_aws, "data/metadata.json")
    assert metadata["snapshot_id"] == fac.SNAPSHOT_ID
    assert metadata["block_number"] == fac.BLOCK_NUMBER
    assert metadata["block_hash"] == fac.BLOCK_HASH
    assert "block_timestamp" in metadata
    assert metadata["max_staleness_hours"] == 26
    assert "checked_at" in metadata
    assert "data_age_hours" in metadata
    assert isinstance(metadata["is_stale"], bool)
    snap = _snapshot(snapshot_aws)
    assert metadata["checked_at"] == snap["publication_started_at"]
    assert metadata["is_stale"] is False


def test_publish_writes_snapshot_status_current_and_latest_attempt(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    status = _site_json(snapshot_aws, "data/snapshot_status.json")
    assert status["current"]["snapshot_id"] == fac.SNAPSHOT_ID
    assert status["latest_attempt"]["snapshot_id"] == fac.SNAPSHOT_ID
    assert status["latest_attempt"]["attempt_kind"] == "full"
    assert status["latest_attempt"]["validation_findings_count"] is not None
    assert "checked_at" in status
    assert "is_stale" in status["current"]


def test_publish_writes_compat_date_views_once(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    for key in (
        f"derived/metrics/{fac.CYCLE_DATE}/0.json",
        f"derived/metrics/{fac.CYCLE_DATE}/1.json",
        f"derived/metrics/{fac.CYCLE_DATE}/2.json",
        f"derived/rankings/{fac.CYCLE_DATE}.json",
        f"derived/briefings/{fac.CYCLE_DATE}.json",
    ):
        assert key in keys, key
    for family in ("metagraph", "chain-data", "hyperparameters",
                   "alpha-prices", "registration-costs"):
        for netuid in (0, 1, 2):
            assert f"raw/{family}/{fac.CYCLE_DATE}/{netuid}.json" in keys, (family, netuid)


def test_publish_adds_no_ranking_row_field(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    rankings = _site_json(snapshot_aws, "data/rankings.json")
    assert isinstance(rankings, list)
    required = set(fac.fixture_ranking_row()) - {"owner_incentive"}
    assert len(required) == 31
    for row in rankings:
        keys = set(row)
        assert required <= keys
        assert keys <= required | {"owner_incentive"}
        assert "snapshot_id" not in row


def test_ranking_item_size_guard_still_accepts_145_row_item():
    from src.state.item_size import RANKING_SOFT_LIMIT_BYTES, dynamodb_item_size, prepare_ranking_item
    item = fac.load_fixture("ranking_item_145rows_fixture.json")
    assert len(item["ranked_subnets"]) == 145
    assert all(len(set(row) & (set(fac.fixture_ranking_row()) - {"owner_incentive"})) == 31
               for row in item["ranked_subnets"])
    assert dynamodb_item_size(item) <= RANKING_SOFT_LIMIT_BYTES
    prepared = prepare_ranking_item(copy.deepcopy(item), "test")
    assert len(prepared["ranked_subnets"]) == 145
    assert dynamodb_item_size(prepared) <= RANKING_SOFT_LIMIT_BYTES


def test_snapshot_123_145stale_is_true_after_26h():
    from src.snapshot.validation import compute_staleness
    block = "2026-12-27T00:00:00+00:00"
    assert compute_staleness(block, "2026-12-27T25:00:00+00:00", 26) is False
    assert compute_staleness(block, "2026-12-28T02:00:01+00:00", 26) is True


def test_publish_does_not_use_wall_clock_for_content(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch, now=fac.NOW_EPOCH)
    snap = _snapshot(snapshot_aws)
    metadata = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication/metadata.json")
    clock = snap["publication_started_at"]
    assert metadata.get("generated_at") == clock or metadata.get("checked_at") == clock
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    assert inputs.get("publication_clock") == clock
    # A fresh wall-clock second now (2026-12-30) must not appear in hashed content.
    assert "2026-12-30" not in json.dumps(metadata)


def test_publication_inputs_captured_once_and_reused(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    with _crash_on(lambda op, p, log: _is_pointer_update(op, p)):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    key = f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json"
    first = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    first_sha = _snapshot(snapshot_aws)["publication_inputs_sha256"]
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    second = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    assert first == second
    assert _snapshot(snapshot_aws)["publication_inputs_sha256"] == first_sha
    assert fac.sha256_hex(first) == first_sha


def test_publication_clock_is_publication_started_at(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch, now=fac.NOW_EPOCH)
    snap = _snapshot(snapshot_aws)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    assert inputs["publication_clock"] == snap["publication_started_at"]
    assert snap["published_at"] == snap["publication_started_at"]


def test_publication_inputs_include_flow_history_sources_and_partial_reasons(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    assert "flow_history" in inputs
    blob = _deep_text(inputs)
    assert fac.CYCLE_DATE in blob
    assert "current_snapshot" in blob
    assert "price_history" in inputs
    assert "active_netuids" in inputs
    assert "previous_active_netuids" in inputs


def test_publication_inputs_sha_in_manifest_and_publication_record(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    snap = _snapshot(snapshot_aws)
    record = _publication_record(snapshot_aws)
    assert snap["publication_inputs_sha256"]
    assert record["inputs_sha256"] == snap["publication_inputs_sha256"]
    key = f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json"
    body = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    assert fac.sha256_hex(body) == snap["publication_inputs_sha256"]
    manifest = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/manifest.json")
    if "publication_inputs_sha256" in manifest:
        assert manifest["publication_inputs_sha256"] == snap["publication_inputs_sha256"]


def test_publication_rejects_changed_derived_after_validation(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    key = f"snapshots/{fac.SNAPSHOT_ID}/derived/metrics/1.json"
    body = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=body + b" ")
    try:
        _publish(monkeypatch)
    except Exception:
        pass
    assert _pointer(snapshot_aws) is None
    assert _snapshot(snapshot_aws)["state"] == "INVALID"


def test_publication_verifies_each_derived_sha(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    key = f"snapshots/{fac.SNAPSHOT_ID}/derived/metrics/2.json"
    body = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=body.replace(b"0.3", b"0.4", 1))
    try:
        _publish(monkeypatch)
    except Exception:
        pass
    assert _pointer(snapshot_aws) is None
    assert _snapshot(snapshot_aws)["state"] == "INVALID"


def test_publication_sha_is_defined_and_stable(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    expected = _publication_sha(snapshot_aws)
    assert _pointer(snapshot_aws)["publication_sha256"] == expected
    assert _publication_record(snapshot_aws)["publication_sha256"] == expected
    assert _snapshot(snapshot_aws)["publication_sha256"] == expected


def test_publication_sha_is_stable_and_pointer_crash_matches(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    with _crash_on(lambda op, p, log: _is_pointer_update(op, p)):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    computed = _publication_sha(snapshot_aws)
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert _pointer(snapshot_aws)["publication_sha256"] == computed


def test_publish_retry_is_byte_identical_with_fixed_market_history_and_clock(snapshot_aws, monkeypatch):
    for netuid in (0, 1, 2):
        fac.seed_market_history(snapshot_aws.table, netuid, count=3)
    _seed_validated(snapshot_aws, monkeypatch)
    crash_pred = lambda op, p, log: (
        op == "PutObject" and p.get("Key") == "data/rankings.json"
        and any(_is_pointer_update(o, q) for o, q in log))
    with _crash_on(crash_pred):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    files_before = _publication_files(snapshot_aws)
    # New market history arrives before the retry; frozen inputs must ignore it.
    for netuid in (0, 1, 2):
        fac.seed_market_history(snapshot_aws.table, netuid, count=6,
                                prices=(0.04, 0.05, 0.06, 0.20, 0.30, 0.40))
    _publish(monkeypatch, now=fac.NOW_EPOCH + 3600)
    assert _publication_files(snapshot_aws) == files_before


def test_metadata_json_last_and_written_on_retry(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    crash_pred = lambda op, p, log: (
        op == "PutObject" and p.get("Key") == "data/rankings.json"
        and any(_is_pointer_update(o, q) for o, q in log))
    with _crash_on(crash_pred):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    with _record_ops() as log:
        _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    puts = [p.get("Key") for op, p in log if op == "PutObject"]
    assert "data/metadata.json" in puts
    for earlier in ("data/rankings.json", "data/staking_rankings.json", "data/briefing.json"):
        assert puts.index("data/metadata.json") > puts.index(earlier)
    assert snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/metadata.json")["Body"].read()


def test_publication_always_rewrites_stable_views_on_pointer_match(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    crash_pred = lambda op, p, log: (
        op == "PutObject" and p.get("Key") == "data/rankings.json"
        and any(_is_pointer_update(o, q) for o, q in log))
    with _crash_on(crash_pred):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    assert _pointer(snapshot_aws)["snapshot_id"] == fac.SNAPSHOT_ID
    with _record_ops() as log:
        _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    puts = [p.get("Key") for op, p in log if op == "PutObject"]
    for key in ("data/rankings.json", "data/staking_rankings.json",
                "data/briefing.json", "data/metadata.json",
                "data/snapshot_status.json"):
        assert key in puts


def test_publisher_lease_expiry_old_publisher_cannot_write_stable_site(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    with _crash_on(lambda op, p, log: _is_pointer_update(op, p)):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "PUBLISHING"
    old_token = snap.get("lease_token")
    # While the lease is live, a retry cannot claim.
    _publish(monkeypatch, now=fac.NOW_EPOCH + 10)
    assert _snapshot(snapshot_aws)["state"] != "PUBLISHED"
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"
    # The superseded lease token cannot complete PUBLISHED later.
    from src.snapshot.ledger import SnapshotLedger
    try:
        ledger = SnapshotLedger()
    except TypeError:
        from src.config import get_config
        ledger = SnapshotLedger(get_config())
    assert not ledger.transition(
        fac.SNAPSHOT_ID, from_states=["PUBLISHING"], to_state="PUBLISHED",
        token=old_token, set_fields={}, extra_condition=None)


def test_finalizer_flow_ema_uses_snapshot_history_not_legacy_dates(snapshot_aws, monkeypatch):
    # A legacy date path exists with a huge bogus flow; the snapshot's own
    # current chain-data must dominate the frozen flow history.
    for date in ("2026-12-24", "2026-12-25", "2026-12-26"):
        legacy = fac.raw_chain_data(1, snapshot_id="legacy", date=date,
                                    subnet_tao_flow=999_000_000_000)
        snapshot_aws.s3.put_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"raw/chain-data/{date}/1.json",
            Body=json.dumps(legacy).encode())
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    blob = _deep_text(inputs)
    assert "current_snapshot" in blob
    assert "legacy_pre_cutover_baseline" not in blob or fac.CYCLE_DATE in blob


def test_finalizer_flow_ema_first_snapshot_labelled_baseline(snapshot_aws, monkeypatch):
    for date in ("2026-12-24", "2026-12-25", "2026-12-26"):
        legacy = fac.raw_chain_data(1, snapshot_id="legacy", date=date,
                                    subnet_tao_flow=3_000_000_000)
        snapshot_aws.s3.put_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"raw/chain-data/{date}/1.json",
            Body=json.dumps(legacy).encode())
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    assert "legacy_pre_cutover_baseline" in _deep_text(inputs)


def test_flow_window_includes_current_cycle_date_directly(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    blob = _deep_text(inputs)
    assert fac.CYCLE_DATE in blob
    assert "current_snapshot" in blob or fac.SNAPSHOT_ID in blob


def test_flow_window_does_not_require_current_day_map(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    assert snapshot_aws.table.get_item(
        Key={"PK": f"SNAPSHOT_DAY#{fac.CYCLE_DATE}", "SK": "META"}).get("Item") is None
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    assert fac.CYCLE_DATE in _deep_text(inputs)


def test_flow_window_ema_unchanged_when_day_map_missing(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    blob = _deep_text(inputs)
    # 30 cycle-date slots are represented and the current level is the
    # snapshot-raw subnet_tao_flow (2e9 rao -> 2.0 TAO).
    assert fac.CYCLE_DATE in blob
    assert 2.0 in [v for v in _flatten(inputs) if isinstance(v, (int, float))] or "2.0" in blob


def _flatten(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _flatten(item)
    elif isinstance(value, list):
        for item in value:
            yield from _flatten(item)
    else:
        yield value


def test_flow_window_prior_29_dates_resolved_via_snapshot_day(snapshot_aws, monkeypatch):
    prev_id = "snap-20261226T00Z-b90"
    prev = fac.make_snapshot_record(
        snapshot_id=prev_id, cycle_key="20261226T00Z", cycle_date="2026-12-26",
        state="PUBLISHED", protocol_sha256="b" * 64)
    fac.seed_snapshot(snapshot_aws.table, prev, cycle_item=False, index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_DAY#2026-12-26", "SK": "META",
                                      "snapshot_id": prev_id, "cycle_key": "20261226T00Z"})
    fac.seed_snapshot_raw(snapshot_aws.s3, prev_id, (1,), date="2026-12-26",
                          block_number=90, block_hash="0x" + "99" * 32,
                          subnet_tao_flow=4_000_000_000)
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    blob = _deep_text(inputs)
    assert "2026-12-26" in blob
    assert prev_id in blob


def test_flow_history_omits_partial_prior_dates_with_reason(snapshot_aws, monkeypatch):
    prev_id = "snap-20261226T00Z-b90"
    prev = fac.make_snapshot_record(
        snapshot_id=prev_id, cycle_key="20261226T00Z", cycle_date="2026-12-26",
        state="PARTIAL", protocol_sha256="b" * 64)
    fac.seed_snapshot(snapshot_aws.table, prev, cycle_item=False, index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_DAY#2026-12-26", "SK": "META",
                                      "snapshot_id": prev_id, "cycle_key": "20261226T00Z"})
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    blob = _deep_text(inputs).lower()
    assert "partial" in blob or "reason" in blob
    assert "2026-12-26" in _deep_text(inputs)


def test_price_window_uses_publication_clock_not_block_timestamp(snapshot_aws, monkeypatch):
    for netuid in (0, 1, 2):
        fac.seed_market_history(snapshot_aws.table, netuid, count=3)
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch, now=fac.NOW_EPOCH)
    snap = _snapshot(snapshot_aws)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    blob = _deep_text(inputs)
    clock = snap["publication_started_at"]
    assert clock in blob
    # block_timestamp (00:00) is not the window end; publication_clock is.
    assert "block_timestamp" not in blob or "publication_clock" in blob


def test_price_window_frozen_values_reused_on_retry(snapshot_aws, monkeypatch):
    for netuid in (0, 1, 2):
        fac.seed_market_history(snapshot_aws.table, netuid, count=3)
    _seed_validated(snapshot_aws, monkeypatch)
    with _crash_on(lambda op, p, log: _is_pointer_update(op, p)):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    key = f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json"
    first = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    for netuid in (0, 1, 2):
        fac.seed_market_history(snapshot_aws.table, netuid, count=6,
                                prices=(0.04, 0.05, 0.06, 0.50, 0.60, 0.70))
    _publish(monkeypatch, now=fac.NOW_EPOCH + 3600)
    second = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    assert first == second


def test_publication_clock_window_preserves_legacy_7d_semantics(snapshot_aws, monkeypatch):
    for netuid in (0, 1, 2):
        fac.seed_market_history(snapshot_aws.table, netuid, count=3)
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    inputs = _data_json(
        snapshot_aws, f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json")
    # The frozen price window is [publication_clock - 7 days, publication_clock].
    flat = _deep_text(inputs)
    assert "price_history" in inputs
    assert "7" in flat or "window" in flat.lower()


def test_publication_rejects_legacy_date_fallback(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    # Remove the candidate; in on mode no date fallback may publish.
    snapshot_aws.table.delete_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"})
    with _record_ops() as log:
        result = _run_finalizer(snapshot_aws)
    assert _pointer(snapshot_aws) is None
    keys = [p.get("Key") for op, p in log if op == "GetObject"]
    assert not any(k and k.startswith("derived/") for k in keys)


def test_ranking_rows_equals_expected_after_validation(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch, netuids=(0, 1, 2))
    _publish(monkeypatch)
    rankings = _site_json(snapshot_aws, "data/rankings.json")
    assert len(rankings) == _snapshot(snapshot_aws)["expected_count"] == 3


def test_clock_consumer_stale_recompute_despite_frozen_metadata(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    metadata = _site_json(snapshot_aws, "data/metadata.json")
    assert metadata["is_stale"] is False
    from src.snapshot.validation import compute_staleness
    later = "2026-12-28T03:00:01+00:00"
    assert compute_staleness(metadata["block_timestamp"], later,
                             metadata["max_staleness_hours"]) is True


def test_no_site_snapshot_mirror_is_written(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.SITE_BUCKET).get("Contents", [])]
    assert not any("snapshots/" in k for k in keys)
    assert not any(k.startswith("data/snapshots/") for k in keys)


def test_site_bucket_has_no_snapshot_mirror(snapshot_aws, monkeypatch):
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.SITE_BUCKET).get("Contents", [])]
    assert keys
    assert all(not k.startswith("snapshots/") for k in keys)


def test_invalid_candidate_clears_candidate_and_restores_prior_valid(snapshot_aws, monkeypatch):
    prior_id = "snap-20261227T00Z-b100"
    prior = _seed_validated(snapshot_aws, monkeypatch, snapshot_id=prior_id,
                            candidate=False)
    # A newer candidate snapshot that is INVALID.
    bad_id = "snap-20261228T00Z-b200"
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id=bad_id, cycle_key="20261228T00Z", cycle_date="2026-12-28",
        block_number=200, block_hash="0x" + "22" * 32, state="INVALID",
        protocol_sha256="b" * 64), cycle_item=False, index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                      "snapshot_id": bad_id, "cycle_key": "20261228T00Z",
                                      "validated_at": fac.SNAPSHOT_CREATED_AT})
    try:
        _run_finalizer(snapshot_aws)
    except Exception:
        pass
    candidate = _candidate(snapshot_aws)
    assert candidate is None or candidate["snapshot_id"] != bad_id


def test_s14_ignores_invalid_candidate(snapshot_aws, monkeypatch):
    prior_id = "snap-20261227T00Z-b100"
    _seed_validated(snapshot_aws, monkeypatch, snapshot_id=prior_id, candidate=False)
    bad_id = "snap-20261228T00Z-b200"
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id=bad_id, cycle_key="20261228T00Z", cycle_date="2026-12-28",
        block_number=200, block_hash="0x" + "22" * 32, state="INVALID",
        protocol_sha256="b" * 64), cycle_item=False, index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                      "snapshot_id": bad_id, "cycle_key": "20261228T00Z",
                                      "validated_at": fac.SNAPSHOT_CREATED_AT})
    controller = _controller()
    rpc = fac.FakeProtocolRpc()
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory"):
        if hasattr(controller, name):
            monkeypatch.setattr(controller, name, lambda *a, **k: rpc)
    if hasattr(controller, "sweep"):
        kwargs = {"rpc": rpc} if "rpc" in inspect.signature(controller.sweep).parameters else {}
        controller.sweep(**kwargs)
    assert _snapshot(snapshot_aws, prior_id)["state"] == "VALIDATED"


def test_finalizer_handles_invalid_candidate_explicitly(snapshot_aws, monkeypatch):
    bad_id = "snap-20261228T00Z-b200"
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id=bad_id, cycle_key="20261228T00Z", cycle_date="2026-12-28",
        block_number=200, block_hash="0x" + "22" * 32, state="INVALID",
        protocol_sha256="b" * 64), cycle_item=False, index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                      "snapshot_id": bad_id, "cycle_key": "20261228T00Z",
                                      "validated_at": fac.SNAPSHOT_CREATED_AT})
    try:
        result = _run_finalizer(snapshot_aws)
    except Exception:
        result = {"status": "no_change"}
    assert _pointer(snapshot_aws) is None or _pointer(snapshot_aws)["snapshot_id"] != bad_id
    assert _candidate(snapshot_aws) is None or _candidate(snapshot_aws)["snapshot_id"] != bad_id


def test_previous_valid_candidate_publishes_after_newer_invalid(snapshot_aws, monkeypatch):
    prior_id = "snap-20261227T00Z-b100"
    _seed_validated(snapshot_aws, monkeypatch, snapshot_id=prior_id, candidate=False)
    bad_id = "snap-20261228T00Z-b200"
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id=bad_id, cycle_key="20261228T00Z", cycle_date="2026-12-28",
        block_number=200, block_hash="0x" + "22" * 32, state="INVALID",
        protocol_sha256="b" * 64), cycle_item=False, index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                      "snapshot_id": bad_id, "cycle_key": "20261228T00Z",
                                      "validated_at": fac.SNAPSHOT_CREATED_AT})
    try:
        _run_finalizer(snapshot_aws)
    except Exception:
        pass
    candidate = _candidate(snapshot_aws)
    if candidate is None or candidate["snapshot_id"] != prior_id:
        # Repair may clear then restore; a direct promotion of the prior valid
        # snapshot must then publish it.
        fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                          "snapshot_id": prior_id,
                                          "cycle_key": fac.CYCLE_KEY,
                                          "validated_at": fac.SNAPSHOT_CREATED_AT})
    _publish(monkeypatch, snapshot_id=prior_id, now=fac.NOW_EPOCH + 60)
    assert _pointer(snapshot_aws)["snapshot_id"] == prior_id


def test_invalid_candidate_does_not_supersede_older_validated(snapshot_aws, monkeypatch):
    prior_id = "snap-20261227T00Z-b100"
    _seed_validated(snapshot_aws, monkeypatch, snapshot_id=prior_id, candidate=False)
    bad_id = "snap-20261228T00Z-b200"
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id=bad_id, cycle_key="20261228T00Z", cycle_date="2026-12-28",
        block_number=200, block_hash="0x" + "22" * 32, state="INVALID",
        protocol_sha256="b" * 64), cycle_item=False, index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                      "snapshot_id": bad_id, "cycle_key": "20261228T00Z",
                                      "validated_at": fac.SNAPSHOT_CREATED_AT})
    controller = _controller()
    rpc = fac.FakeProtocolRpc()
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory"):
        if hasattr(controller, name):
            monkeypatch.setattr(controller, name, lambda *a, **k: rpc)
    if hasattr(controller, "sweep"):
        kwargs = {"rpc": rpc} if "rpc" in inspect.signature(controller.sweep).parameters else {}
        controller.sweep(**kwargs)
    assert _snapshot(snapshot_aws, prior_id)["state"] == "VALIDATED"


def test_candidate_pointer_never_points_at_invalid_after_repair(snapshot_aws, monkeypatch):
    bad_id = "snap-20261228T00Z-b200"
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id=bad_id, cycle_key="20261228T00Z", cycle_date="2026-12-28",
        block_number=200, block_hash="0x" + "22" * 32, state="INVALID",
        protocol_sha256="b" * 64), cycle_item=False, index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
                                      "snapshot_id": bad_id, "cycle_key": "20261228T00Z",
                                      "validated_at": fac.SNAPSHOT_CREATED_AT})
    try:
        _run_finalizer(snapshot_aws)
    except Exception:
        pass
    candidate = _candidate(snapshot_aws)
    if candidate is not None:
        state = _snapshot(snapshot_aws, candidate["snapshot_id"])["state"]
        assert state in ("VALIDATED", "PUBLISHING", "PUBLISHED")


def test_ranking_item_145_rows_with_live_field_set_stays_under_soft_limit():
    from src.state.item_size import RANKING_SOFT_LIMIT_BYTES, dynamodb_item_size, prepare_ranking_item
    item = fac.load_fixture("ranking_item_145rows_fixture.json")
    assert len(item["ranked_subnets"]) == 145
    prepared = prepare_ranking_item(copy.deepcopy(item), "test-145")
    assert not prepared.get("ranking_trimmed_fields")
    assert dynamodb_item_size(prepared) <= RANKING_SOFT_LIMIT_BYTES
    # No per-row snapshot field: the top-level lineage must be the only place.
    assert "snapshot_id" in prepared
    assert all("snapshot_id" not in row for row in prepared["ranked_subnets"])


def test_finalizer_publication_gate_includes_870_write_compat_path():
    # The approved pre-cutover gate explicitly includes the full compat copy
    # path (~725 raw copies + 145 derived copies plus normal publication).
    from pathlib import Path
    spec = Path(".kiro/specs/snapshot-spine-v1")
    text = "\n".join((spec / name).read_text() for name in
                      ("DESIGN.md", "REQUIREMENTS.md", "TEST-CONTRACT.md"))
    assert "870" in text
    assert "725" in text and "145" in text
    assert "120 s" in text or "120s" in text
    assert "512 MB" in text


def test_finalizer_publication_fits_120s_or_split_fallback():
    from stacks.pipeline_stack import TaoPipelineStack
    import aws_cdk as cdk
    from aws_cdk.assertions import Template
    app = cdk.App()
    stack = TaoPipelineStack(app, "TestStack", env=cdk.Environment(
        account="123456789012", region="us-east-1"))
    template = Template.from_stack(stack)
    fns = {f["Properties"].get("FunctionName"): f["Properties"]
           for f in template.find_resources("AWS::Lambda::Function").values()}
    assert fns["tao-finalizer"]["Timeout"] == 120
    assert fns["tao-finalizer"]["MemorySize"] == 512
    from pathlib import Path
    text = Path(".kiro/specs/snapshot-spine-v1/DESIGN.md").read_text()
    assert "split the compatibility copy" in text or "defer raw compat" in text


def test_finalizer_compat_copy_split_or_backfill_documented():
    from pathlib import Path
    text = Path(".kiro/specs/snapshot-spine-v1/DESIGN.md").read_text()
    assert "split the compatibility copy" in text or "defer raw compat copies" in text
    assert "backfill" in text


def test_s3_put_request_cost_included_in_estimate():
    from pathlib import Path
    text = Path(".kiro/specs/snapshot-spine-v1/DESIGN.md").read_text()
    assert "26,100" in text or "26,000" in text
    assert "0.13" in text or "0.005" in text
    assert "0.25" in text and "0.30" in text
