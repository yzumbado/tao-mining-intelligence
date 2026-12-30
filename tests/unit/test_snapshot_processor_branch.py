"""Processor snapshot-branch contract tests (existing handler, moto + fake raw)."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json

import pytest

from tests.fixtures import snapshot_factories as fac


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


def _processor():
    from src.processor import handler
    return handler


def _run_processor(aws, event, monkeypatch=None):
    handler = _processor()
    result = handler.handle(event, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _process_event(aws, netuid=1, snapshot_id=fac.SNAPSHOT_ID, date=fac.CYCLE_DATE):
    return fac.sqs_event(aws.sqs, aws.queue_urls["tao-process-subnet"],
                         fac.sqs_process_body(snapshot_id, netuid, date))


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


def _work(aws, netuid=1, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": f"WORK#{netuid:04d}"}).get("Item")


def _seed_ready(aws, *, netuid=1, kind="full", mode="production", state="AWAITING_WORKERS",
                netuids=(0, 1, 2), snapshot_id=fac.SNAPSHOT_ID, previous_snapshot_id=None):
    record, works, payload = fac.seed_ready_snapshot(
        aws.table, aws.s3, snapshot_id=snapshot_id, kind=kind, mode=mode,
        state=state, netuids=netuids, previous_snapshot_id=previous_snapshot_id)
    fac.put_item(aws.table, fac.make_work_record(
        snapshot_id, netuid, "COLLECTED", collect_attempts=1,
        process_attempts=0, raw_sha256="a" * 64,
        source_block_number=record["block_number"], block_hash=record["block_hash"],
        collected_at=record["created_at"]))
    record["collected_count"] = 1
    fac.put_item(aws.table, record)
    return record, payload


def _seed_legacy_raw(aws, *, netuids=(0, 1, 2), date=fac.CYCLE_DATE,
                     snapshot_id=fac.SNAPSHOT_ID, block_number=100):
    for netuid in netuids:
        docs = {
            "metagraph": fac.raw_metagraph(netuid, snapshot_id=snapshot_id),
            "hyperparameters": {
                "metadata": {"netuid": netuid, "cycle_id": date,
                             "collected_at": fac.SNAPSHOT_CREATED_AT},
                "data": {"immunity_period": 7200, "tempo": 360, "max_validators": 64},
            },
            "alpha-prices": {
                "metadata": {"cycle_id": date, "collected_at": fac.SNAPSHOT_CREATED_AT},
                "data": {"prices": [{"netuid": netuid, "alpha_tao_price": 0.05,
                                     "pool_tao_liquidity": 1000.0,
                                     "pool_alpha_liquidity": 20000.0}]},
            },
            "registration-costs": {
                "metadata": {"cycle_id": date, "collected_at": fac.SNAPSHOT_CREATED_AT},
                "data": {"costs": [{"netuid": netuid, "registration_cost_rao": 1_000_000_000,
                                    "registration_cost_tao": 1.0}]},
            },
            "chain-data": fac.raw_chain_data(netuid, snapshot_id=snapshot_id),
        }
        # Legacy raw paths are per-netuid files for all five families.
        for family, doc in docs.items():
            if family in ("alpha-prices", "registration-costs"):
                doc = {
                    "metadata": {"cycle_id": date, "collected_at": fac.SNAPSHOT_CREATED_AT},
                    "data": {("prices" if family == "alpha-prices" else "costs"): [
                        {"netuid": netuid, "alpha_tao_price": 0.05,
                         "pool_tao_liquidity": 1000.0, "pool_alpha_liquidity": 20000.0}
                        if family == "alpha-prices" else
                        {"netuid": netuid, "registration_cost_rao": 1_000_000_000,
                         "registration_cost_tao": 1.0}]},
                }
            key = f"raw/{family}/{date}/{netuid}.json"
            aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key,
                              Body=json.dumps(doc).encode())


def _derived(aws, netuid=1, snapshot_id=fac.SNAPSHOT_ID):
    key = f"snapshots/{snapshot_id}/derived/metrics/{netuid}.json"
    return json.loads(aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read())


def test_processor_snapshot_message_reads_snapshot_scoped_raw(snapshot_aws, monkeypatch):
    _seed_ready(snapshot_aws)
    _seed_legacy_raw(snapshot_aws)
    # A decoy legacy date file with a wildly different block must not be used.
    key = "raw/metagraph/2026-12-27/1.json"
    decoy = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=key)["Body"].read())
    decoy["metadata"]["source_block_number"] = 5_000_000
    decoy["metadata"]["collected_at"] = "1999-01-01T00:00:00+00:00"
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key,
                               Body=json.dumps(decoy).encode())
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    derived = _derived(snapshot_aws)
    assert derived["metadata"]["source_block_number"] == fac.BLOCK_NUMBER
    assert derived["metadata"]["source_block_hash"] == fac.BLOCK_HASH
    assert derived["metadata"]["snapshot_id"] == fac.SNAPSHOT_ID


def test_processor_snapshot_output_metadata_has_snapshot_id_and_block_hash(snapshot_aws):
    _seed_ready(snapshot_aws)
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    meta = _derived(snapshot_aws)["metadata"]
    assert meta["snapshot_id"] == fac.SNAPSHOT_ID
    assert meta["source_block_hash"] == fac.BLOCK_HASH
    assert meta["source_block_number"] == fac.BLOCK_NUMBER


def test_processor_snapshot_writes_derived_under_snapshot_prefix(snapshot_aws):
    _seed_ready(snapshot_aws)
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    key = f"snapshots/{fac.SNAPSHOT_ID}/derived/metrics/1.json"
    assert snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    assert not any(k.startswith("derived/metrics/2026-12-27/1.json") for k in keys)


def test_processor_snapshot_success_marks_work_succeeded_once(snapshot_aws, monkeypatch):
    _seed_ready(snapshot_aws)
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    work = _work(snapshot_aws, 1)
    assert work["state"] == "SUCCEEDED"
    assert work["process_attempts"] == 1
    assert work["derived_sha256"]
    assert _snapshot(snapshot_aws)["succeeded_count"] == 1
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    assert _snapshot(snapshot_aws)["succeeded_count"] == 1
    assert _work(snapshot_aws, 1)["process_attempts"] == 1


def test_processor_snapshot_failure_sets_process_retry_wait(snapshot_aws, monkeypatch):
    _seed_ready(snapshot_aws)
    from src.processor.metrics import MetricsEngine

    def boom(*args, **kwargs):
        raise RuntimeError("transient compute failure")

    monkeypatch.setattr(MetricsEngine, "compute_deregistration_risk", staticmethod(boom))
    try:
        _run_processor(snapshot_aws, _process_event(snapshot_aws))
    except Exception:
        pass
    work = _work(snapshot_aws, 1)
    assert work["state"] == "PROCESS_RETRY_WAIT"
    assert work["process_attempts"] == 1
    assert work["next_attempt_at"]
    assert work["collect_attempts"] == 1


def test_processor_snapshot_does_not_schedule_next_collection(snapshot_aws, monkeypatch):
    _seed_ready(snapshot_aws)
    handler = _processor()
    calls = []
    if hasattr(handler, "_schedule_next_collection"):
        monkeypatch.setattr(handler, "_schedule_next_collection",
                            lambda *a, **k: calls.append((a, k)) or True)
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    assert calls == []
    assert _work(snapshot_aws, 1)["state"] == "SUCCEEDED"


def test_processor_legacy_message_behavior_unchanged(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "off")
    _seed_legacy_raw(snapshot_aws)
    handler = _processor()
    if hasattr(handler, "_schedule_next_collection"):
        monkeypatch.setattr(handler, "_schedule_next_collection", lambda *a, **k: True)
    legacy = fac.sqs_event(
        snapshot_aws.sqs, snapshot_aws.queue_urls["tao-process-subnet"],
        json.dumps({"netuid": 1, "date": fac.CYCLE_DATE,
                    "cycle_id": fac.CYCLE_DATE, "trace_id": "t-1"}))
    result = handler.handle(legacy, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    assert result.get("status") == "complete"
    key = f"derived/metrics/{fac.CYCLE_DATE}/1.json"
    assert snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    assert not any(o["Key"].startswith("snapshots/") for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", []))


def test_processor_snapshot_duplicate_after_success_noop(snapshot_aws, monkeypatch):
    _seed_ready(snapshot_aws)
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    key = f"snapshots/{fac.SNAPSHOT_ID}/derived/metrics/1.json"
    before = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    after = snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()
    assert before == after
    assert _work(snapshot_aws, 1)["state"] == "SUCCEEDED"
    assert _snapshot(snapshot_aws)["succeeded_count"] == 1


def test_processor_snapshot_uses_previous_snapshot_day_map(snapshot_aws, monkeypatch):
    prev_id = "snap-20261226T00Z-b90"
    prev_record = fac.make_snapshot_record(
        snapshot_id=prev_id, cycle_key="20261226T00Z", cycle_date="2026-12-26",
        state="PUBLISHED", protocol_sha256="b" * 64)
    fac.seed_snapshot(snapshot_aws.table, prev_record, cycle_item=False,
                      index_item=False)
    fac.put_item(snapshot_aws.table, {"PK": "SNAPSHOT_DAY#2026-12-26", "SK": "META",
                                      "snapshot_id": prev_id,
                                      "cycle_key": "20261226T00Z"})
    fac.seed_snapshot_raw(snapshot_aws.s3, prev_id, (1,),
                          date="2026-12-26", block_number=90,
                          block_hash="0x" + "99" * 32)
    _seed_ready(snapshot_aws)
    _seed_legacy_raw(snapshot_aws)  # decoy legacy previous date path
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    reads = []

    def recording(self, operation_name, api_params):
        if operation_name == "GetObject":
            reads.append(api_params.get("Key"))
        return original(self, operation_name, api_params)

    monkeypatch.setattr(BaseClient, "_make_api_call", recording)
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    assert _work(snapshot_aws, 1)["state"] == "SUCCEEDED"
    assert any(key and key.startswith(f"snapshot-raw/{prev_id}/") for key in reads)
    assert not any(key and key.startswith("raw/metagraph/2026-12-26/") for key in reads)


def test_processor_snapshot_never_uses_legacy_date_path(snapshot_aws, monkeypatch):
    _seed_ready(snapshot_aws)
    _seed_legacy_raw(snapshot_aws)
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    reads = []

    def recording(self, operation_name, api_params):
        if operation_name == "GetObject":
            reads.append(api_params.get("Key"))
        return original(self, operation_name, api_params)

    monkeypatch.setattr(BaseClient, "_make_api_call", recording)
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    assert _work(snapshot_aws, 1)["state"] == "SUCCEEDED"
    for key in reads:
        if key is None:
            continue
        assert not key.startswith("raw/"), key
        assert not key.startswith("derived/"), key


def test_processor_snapshot_metrics_identical_for_same_block_fixture(snapshot_aws, monkeypatch):
    # Same raw inputs through the legacy date-path branch and the snapshot
    # branch must produce identical scoring data (no metrics/formula change).
    _seed_legacy_raw(snapshot_aws)
    handler = _processor()
    if hasattr(handler, "_schedule_next_collection"):
        monkeypatch.setattr(handler, "_schedule_next_collection", lambda *a, **k: True)
    fac.put_config(snapshot_aws.table, "off")
    legacy_event = fac.sqs_event(
        snapshot_aws.sqs, snapshot_aws.queue_urls["tao-process-subnet"],
        json.dumps({"netuid": 1, "date": fac.CYCLE_DATE,
                    "cycle_id": fac.CYCLE_DATE, "trace_id": "t-legacy"}))
    result = handler.handle(legacy_event, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    legacy = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"derived/metrics/{fac.CYCLE_DATE}/1.json")["Body"].read())
    # Now the snapshot branch with the same raw values, freshly reset caches.
    fac.put_config(snapshot_aws.table, "on")
    fac.reset_module_caches()
    _seed_ready(snapshot_aws)
    handler = _processor()
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    snap = _derived(snapshot_aws)
    for field in ("competitive_density", "roi_estimate", "reward_distribution",
                  "emission_trend", "self_mining_risk", "validator_landscape",
                  "real_apy_percent"):
        assert snap["data"][field] == legacy["data"][field], field


def test_processor_snapshot_message_in_mode_off_is_noop(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "off")
    _seed_ready(snapshot_aws)
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECTED"
    assert work["process_attempts"] == 0
    key = f"snapshots/{fac.SNAPSHOT_ID}/derived/metrics/1.json"
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    assert key not in keys


def test_processor_writes_no_legacy_profile_in_shadow(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    _seed_ready(snapshot_aws, kind="shadow", mode="shadow")
    before = {i["PK"] + "|" + i["SK"] for i in snapshot_aws.table.scan()["Items"]}
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    work = _work(snapshot_aws, 1)
    assert work["state"] == "SUCCEEDED"
    after = {i["PK"] + "|" + i["SK"] for i in snapshot_aws.table.scan()["Items"]}
    new = after - before
    assert not any(key.startswith(("PROFILE#", "HOTKEY#", "CYCLE#", "SUBNET#"))
                   for key in new)
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    assert not any(k.startswith(("raw/", "derived/")) for k in keys)
