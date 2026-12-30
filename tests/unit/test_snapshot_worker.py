"""Slim snapshot worker and existing Collector handler contract tests.

All tests use moto S3/DynamoDB/SQS, the fake block-pinned AsyncSubtensor and an
offline fake chain. No network or AWS. The worker entry is the existing
subnet_collector.handler.handle so the handler ordering (parse -> mode ->
snapshot/work state -> DLQ repair -> budget -> claim -> chain) is exercised.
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


def _collector():
    from src.subnet_collector import handler
    return handler


def _worker_module():
    from src.snapshot import worker
    return worker


def _install_worker_rpc(monkeypatch, fake):
    fac.install_fake_subtensor(monkeypatch, fake)
    try:
        worker = _worker_module()
    except Exception:
        return
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory", "get_chain_rpc"):
        if hasattr(worker, name):
            monkeypatch.setattr(worker, name, lambda *a, **k: fake)
    for name in ("_rpc", "rpc", "rpc_client"):
        if hasattr(worker, name) and not callable(getattr(worker, name)):
            monkeypatch.setattr(worker, name, fake, raising=False)


def _run_worker(monkeypatch, aws, fake, *, netuid=1, snapshot_id=fac.SNAPSHOT_ID,
                body=None, context=None, expect_raise=False):
    _install_worker_rpc(monkeypatch, fake)
    body = body if body is not None else json.loads(
        fac.sqs_work_body(snapshot_id, netuid))
    event = fac.sqs_event(aws.sqs, aws.queue_urls["tao-collection"],
                          json.dumps(body), message_id=f"m-{netuid}")
    handler = _collector()
    result = handler.handle(event, context or fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _run_legacy(monkeypatch, aws, fake, event):
    _install_worker_rpc(monkeypatch, fake)
    handler = _collector()
    result = handler.handle(event, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


def _work(aws, netuid=1, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": f"WORK#{netuid:04d}"}).get("Item")


def _raw(aws, family, netuid=1, snapshot_id=fac.SNAPSHOT_ID):
    key = f"snapshot-raw/{snapshot_id}/{family}/{netuid}.json"
    obj = aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)
    return json.loads(obj["Body"].read())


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


def _call_methods(fake):
    return [c["method"] for c in fake.calls]


def _read_calls(fake):
    return [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head", "get_all_credited_flow",
        "get_all_emission_gate_info", "get_flow_params", "get_block_emission",
        "get_all_subnets_netuid")]


def _assert_all_pinned(fake, pin_number=fac.BLOCK_NUMBER, pin_hash=fac.BLOCK_HASH):
    init = fake.init_kwargs
    init_block = init.get("block") or init.get("block_hash") or (
        init.get("_args", [None])[0] if init.get("_args") else None)
    for call in _read_calls(fake):
        block = call.get("block")
        block_hash = call.get("block_hash")
        if block is None and block_hash is None:
            assert init_block in (pin_number, pin_hash), (
                f"{call['method']} was read without a block and the subtensor "
                f"was not opened at the pin: {init}")
            continue
        assert block in (None, pin_number) or block_hash in (None, pin_hash)
        if block is not None:
            assert block == pin_number, call
        if block_hash is not None:
            assert block_hash == pin_hash, call


def _rewrite_protocol(aws, payload, snapshot_id=fac.SNAPSHOT_ID):
    body = fac.protocol_gzip_bytes(payload)
    key = f"snapshots/{snapshot_id}/protocol.json.gz"
    aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=body)
    record = _snapshot(aws, snapshot_id)
    record["protocol_sha256"] = fac.sha256_hex(body)
    fac.put_item(aws.table, record)
    return record


def _seed_pending(aws, *, netuid=1, snapshot_id=fac.SNAPSHOT_ID, mode="production",
                  kind="full", netuids=(0, 1, 2), root_sparse=False,
                  state="AWAITING_WORKERS", payload=None):
    record, works, payload = fac.seed_ready_snapshot(
        aws.table, aws.s3, snapshot_id=snapshot_id, kind=kind, mode=mode,
        state=state, netuids=netuids, root_sparse=root_sparse,
        protocol_payload=payload)
    return record, payload


def _claim_and_seed(aws, *, netuid=1, collect_attempts=1, lease_offset=0):
    # A live COLLECTING lease for duplicate/claim-lost tests.
    fac.put_item(aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, netuid, "COLLECTING", collect_attempts=collect_attempts,
        lease_token="live-token", lease_owner="other",
        lease_expires_at=int(datetime.now(timezone.utc).timestamp()) + lease_offset + 3600))


def test_worker_reads_protocol_from_s3_not_chain(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    for method in ("get_flow_params", "get_all_credited_flow",
                   "get_all_emission_gate_info", "get_block_emission"):
        assert method not in _call_methods(fake)


def test_worker_does_not_call_all_subnet_apis(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    for method in ("get_all_credited_flow", "get_all_emission_gate_info",
                   "get_flow_params", "get_block_emission", "get_all_subnets_netuid"):
        assert method not in _call_methods(fake)


def test_worker_uses_snapshot_block_for_every_read(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    _assert_all_pinned(fake)
    assert _work(snapshot_aws, 1)["block_hash"] == fac.BLOCK_HASH
    assert _work(snapshot_aws, 1)["source_block_number"] == fac.BLOCK_NUMBER


def test_worker_uses_snapshot_block_for_metagraph_and_delegate_take(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    for method in ("metagraph", "get_delegate_take"):
        calls = [c for c in fake.calls if c["method"] == method]
        assert calls, f"{method} was not called"
        for call in calls:
            assert call.get("block") == fac.BLOCK_NUMBER or call.get("block_hash") == fac.BLOCK_HASH
    _assert_all_pinned(fake)


def test_worker_uses_shared_weights_and_v2_enrichment_checks_parts(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    # Build this unit from scratch: pre-seeded raw objects are adopted by
    # identity, so v2 enrichment is expected only when the raw is created.
    for family in ("metagraph", "hyperparameters", "alpha-prices",
                   "registration-costs", "chain-data"):
        snapshot_aws.s3.delete_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"snapshot-raw/{fac.SNAPSHOT_ID}/{family}/1.json")
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    chain = _raw(snapshot_aws, "chain-data", 1)["data"]
    assert chain["emission_weights"]["parts"] == fac.SN_PARTS
    # The v2 enrichment (not the light protocol object) supplies these fields.
    assert "root_baseline_share" in chain["emission_weights"]
    assert "actual_shares" in chain["emission_weights"]
    v2_calls = [c for c in fake.calls if c["method"] == "get_subnet_emission_weights_v2"]
    assert len(v2_calls) == 1
    assert v2_calls[0]["netuid"] == 1


def test_worker_weight_parts_conflict_is_terminal(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    conflict = list(fac.SN_PARTS)
    conflict[4] += 1
    fake.weights_v2[1]["weights"] = conflict
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == "WEIGHT_PARTS_CONFLICT"
    assert work["failure_source"] == "worker"
    assert _snapshot(snapshot_aws)["failed_count"] == 1
    assert _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-process-subnet"]) == []


def test_worker_writes_raw_to_snapshot_prefix_not_date_prefix(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    for family in ("metagraph", "hyperparameters", "alpha-prices",
                   "registration-costs", "chain-data"):
        key = f"snapshot-raw/{fac.SNAPSHOT_ID}/{family}/1.json"
        assert key in keys
        assert not any(k.startswith(f"raw/{family}/2026-12-27/1.json") for k in keys)


def test_worker_every_raw_metadata_has_snapshot_id_and_block_hash(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    for family in ("metagraph", "hyperparameters", "alpha-prices",
                   "registration-costs", "chain-data"):
        metadata = _raw(snapshot_aws, family, 1)["metadata"]
        assert metadata["snapshot_id"] == fac.SNAPSHOT_ID
        assert metadata["source_block_hash"] == fac.BLOCK_HASH
        assert metadata["source_block_number"] == fac.BLOCK_NUMBER


def test_worker_success_transitions_to_collected_and_sends_process_message(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECTED"
    assert work["collect_attempts"] == 1
    assert work["process_attempts"] == 0
    assert work["raw_sha256"]
    assert _snapshot(snapshot_aws)["collected_count"] == 1
    messages = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-process-subnet"])
    assert len(messages) == 1
    assert json.loads(messages[0]["Body"]) == json.loads(
        fac.sqs_process_body(fac.SNAPSHOT_ID, 1))


def test_worker_ignores_duplicate_delivery_after_success(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    before = _work(snapshot_aws, 1)
    calls_before = len(fake.calls)
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    after = _work(snapshot_aws, 1)
    assert after["state"] == before["state"]
    assert after["collect_attempts"] == before["collect_attempts"]
    assert len([c for c in fake.calls[calls_before:]
                if c["method"] not in ("get_current_block", "get_finalized_head")]) == 0


def test_worker_denies_second_claim_while_lease_active(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    _claim_and_seed(snapshot_aws, netuid=1, collect_attempts=1)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECTING"
    assert work["lease_token"] == "live-token"
    assert work["collect_attempts"] == 1
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]


def test_worker_rejects_stale_lease_token_completion(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()

    async def metagraph_with_takeover(*args, **kwargs):
        result = await original_metagraph(*args, **kwargs)
        snapshot_aws.table.update_item(
            Key={"PK": f"SNAPSHOT#{fac.SNAPSHOT_ID}", "SK": "WORK#0001"},
            UpdateExpression="SET lease_token = :t, lease_expires_at = :e",
            ExpressionAttributeValues={":t": "intruder", ":e": 9_999_999_999},
        )
        return result

    original_metagraph = fake.metagraph
    fake.metagraph = metagraph_with_takeover
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECTING"
    assert work["lease_token"] == "intruder"
    assert _snapshot(snapshot_aws)["collected_count"] == 0


def test_worker_adopts_existing_raw_object_after_crash_before_state_write(snapshot_aws, monkeypatch):
    record, payload = _seed_pending(snapshot_aws)
    # Crash left the raw objects on S3 but the work row still PENDING/COLLECTING.
    fac.seed_snapshot_raw(snapshot_aws.s3, fac.SNAPSHOT_ID, (0, 1, 2))
    key = f"snapshot-raw/{fac.SNAPSHOT_ID}/metagraph/1.json"
    doc = json.loads(snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read())
    doc["metadata"]["adopted_marker"] = "left-by-crashed-worker"
    custom = json.dumps(doc, indent=2).encode()
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=custom)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    assert snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=key)["Body"].read() == custom


def test_worker_rejects_conflicting_existing_object_with_result_conflict(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fac.seed_snapshot_raw(snapshot_aws.s3, fac.SNAPSHOT_ID, (0, 1, 2))
    key = f"snapshot-raw/{fac.SNAPSHOT_ID}/metagraph/1.json"
    doc = json.loads(snapshot_aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read())
    doc["metadata"]["snapshot_id"] = "snap-other"
    custom = json.dumps(doc).encode()
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=custom)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == "RESULT_CONFLICT"
    assert snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=key)["Body"].read() == custom


def test_worker_missing_protocol_snapshot_is_terminal_protocol_snapshot_missing(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    snapshot_aws.s3.delete_object(
        Bucket=fac.DATA_BUCKET, Key=f"snapshots/{fac.SNAPSHOT_ID}/protocol.json.gz")
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == "PROTOCOL_SNAPSHOT_MISSING"
    assert _snapshot(snapshot_aws)["failed_count"] == 1
    assert not [c for c in fake.calls if c["method"] in (
        "get_all_credited_flow", "get_all_emission_gate_info", "get_flow_params",
        "get_block_emission", "storage")]


def test_worker_protocol_sha_mismatch_is_terminal(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    key = f"snapshots/{fac.SNAPSHOT_ID}/protocol.json.gz"
    payload = fac.load_fixture("protocol_light_small.json")
    body = fac.protocol_gzip_bytes(payload)
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=body)
    # Record a deliberately different SHA; no chain fallback is permitted.
    record = _snapshot(snapshot_aws)
    record["protocol_sha256"] = "0" * 64
    fac.put_item(snapshot_aws.table, record)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == "PROTOCOL_SHA_MISMATCH"
    assert _snapshot(snapshot_aws)["failed_count"] == 1


def test_worker_missing_protocol_record_is_terminal(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    payload = fac.load_fixture("protocol_light_small.json")
    payload["subnets"] = [r for r in payload["subnets"] if int(r["netuid"]) != 1]
    payload["subnets_by_netuid"].pop("1", None)
    _rewrite_protocol(snapshot_aws, payload)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == "PROTOCOL_RECORD_MISSING"


def test_worker_null_gate_row_and_null_flow_are_allowed(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=2)
    work = _work(snapshot_aws, 2)
    assert work["state"] == "COLLECTED"
    chain = _raw(snapshot_aws, "chain-data", 2)["data"]
    assert chain["credited_flow"] is not None
    assert chain["emission_gate_info"] is None


def test_worker_block_unavailable_does_not_repin(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor(metagraph_fails=True)
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECT_RETRY_WAIT"
    assert work["collect_attempts"] == 1
    assert work["next_attempt_at"]
    assert _work(snapshot_aws, 1)["block_hash"] == fac.BLOCK_HASH
    _assert_all_pinned(fake)
    assert _snapshot(snapshot_aws)["block_hash"] == fac.BLOCK_HASH


def test_worker_retry_sets_backoff_60_300_and_republishes_delayed_message(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor(metagraph_fails=True)
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    sent = []

    def recording(self, operation_name, api_params):
        if operation_name == "SendMessage":
            sent.append(copy.deepcopy(api_params))
        return original(self, operation_name, api_params)

    monkeypatch.setattr(BaseClient, "_make_api_call", recording)
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECT_RETRY_WAIT"
    assert work["collect_attempts"] == 1
    # next_attempt_at is epoch seconds; allow a couple of seconds of wall clock.
    now = int(datetime.now(timezone.utc).timestamp())
    assert 55 <= work["next_attempt_at"] - now <= 65
    assert any(int(p.get("DelaySeconds", 0)) == 60 for p in sent)
    # Second attempt: seed as already attempted-1 and due; must back off 300.
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECT_RETRY_WAIT", collect_attempts=1,
        next_attempt_at=0, dispatch_count=1,
        source_block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH))
    sent.clear()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECT_RETRY_WAIT"
    assert work["collect_attempts"] == 2
    now = int(datetime.now(timezone.utc).timestamp())
    assert 295 <= work["next_attempt_at"] - now <= 305
    assert any(int(p.get("DelaySeconds", 0)) == 300 for p in sent)


def test_worker_third_failure_dead_letters_and_sends_dlq(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECT_RETRY_WAIT", collect_attempts=2,
        next_attempt_at=0, dispatch_count=1,
        source_block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH))
    fake = fac.FakeSubtensor(metagraph_fails=True)
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["collect_attempts"] == 3
    assert work["failure_code"]
    assert work["failure_source"] == "worker"
    assert _snapshot(snapshot_aws)["failed_count"] == 1
    dlq = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection-dlq"])
    assert len(dlq) == 1
    assert json.loads(dlq[0]["Body"]).get("netuid") == 1


def test_worker_retry_wait_message_before_next_attempt_does_not_claim(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    future = int(datetime.now(timezone.utc).timestamp()) + 3600
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECT_RETRY_WAIT", collect_attempts=1,
        next_attempt_at=future, dispatch_count=1,
        source_block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH))
    fake = fac.FakeSubtensor()
    try:
        _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    except Exception:
        pass
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECT_RETRY_WAIT"
    assert work["collect_attempts"] == 1
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]


def test_worker_deadline_expired_does_no_chain_io(snapshot_aws, monkeypatch):
    record, payload = _seed_pending(snapshot_aws)
    record["deadline_at"] = int(datetime.now(timezone.utc).timestamp()) - 1
    fac.put_item(snapshot_aws.table, record)
    fake = fac.FakeSubtensor()
    try:
        _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    except Exception:
        pass
    work = _work(snapshot_aws, 1)
    assert work["collect_attempts"] == 0
    assert work["state"] == "PENDING"
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]


def test_worker_does_not_mark_legacy_collection_attempt(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    legacy = snapshot_aws.table.get_item(
        Key={"PK": "SUBNET#1", "SK": "STATE"}).get("Item")
    assert legacy is None


def test_worker_legacy_event_in_on_mode_rejected_before_budget(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "on")
    fake = fac.FakeSubtensor()
    _install_worker_rpc(monkeypatch, fake)
    result = _run_legacy(monkeypatch, snapshot_aws, fake,
                         {"netuid": 1, "date": "2026-12-27"})
    text = json.dumps(result) if isinstance(result, dict) else str(result)
    assert "legacy" in text.lower() or "disabled" in text.lower()
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]
    budgets = snapshot_aws.table.scan()["Items"]
    assert not any(i["PK"].startswith("BUDGET#") and i["SK"] == "collector"
                   for i in budgets)


def test_worker_legacy_event_in_off_mode_unchanged(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "off")
    fake = fac.FakeSubtensor()
    result = _run_legacy(monkeypatch, snapshot_aws, fake,
                         {"netuid": 1, "date": "2026-12-27", "cycle_id": "2026-12-27"})
    assert result["status"] == "complete"
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    assert "raw/metagraph/2026-12-27/1.json" in keys
    assert not any(k.startswith("snapshot-raw/") for k in keys)


def test_worker_unknown_snapshot_is_ack_noop(snapshot_aws, monkeypatch):
    fake = fac.FakeSubtensor()
    result = _run_worker(monkeypatch, snapshot_aws, fake, netuid=1,
                         snapshot_id="snap-20261227T00Z-b999")
    assert result is not None or result is None  # must not raise; ack is a normal return
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]


def test_worker_late_message_after_snapshot_terminal_is_noop(snapshot_aws, monkeypatch):
    record, payload = _seed_pending(snapshot_aws)
    record["state"] = "PUBLISHED"
    fac.put_item(snapshot_aws.table, record)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "PENDING"
    assert work["collect_attempts"] == 0
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]


def test_worker_owner_incentive_diagnostic_still_from_metagraph(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    metadata = _raw(snapshot_aws, "metagraph", 1)["metadata"]
    diag = metadata["owner_incentive_diagnostic"]
    assert diag["incentive"] is not None
    assert diag["status"] == "measured"
    assert diag["owner_hotkey"] == "5Hot0010001"


def test_worker_snapshot_message_in_mode_off_is_noop(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "off")
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "PENDING"
    assert work["collect_attempts"] == 0
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]
    assert not any(i["PK"].startswith("BUDGET#") and i["SK"] == "collector"
                   for i in snapshot_aws.table.scan()["Items"])


def test_worker_protocol_read_uses_snapshot_cache_same_id(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    reads = []

    def recording(self, operation_name, api_params):
        if operation_name == "GetObject" and api_params.get("Key") == (
                f"snapshots/{fac.SNAPSHOT_ID}/protocol.json.gz"):
            reads.append(api_params["Key"])
        return original(self, operation_name, api_params)

    monkeypatch.setattr(BaseClient, "_make_api_call", recording)
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=2)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    assert _work(snapshot_aws, 2)["state"] == "COLLECTED"
    assert len(reads) == 1


def test_worker_adopts_existing_owned_object_by_identity_not_rebuild(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fam = "chain-data"
    key = f"snapshot-raw/{fac.SNAPSHOT_ID}/{fam}/1.json"
    doc = fac.raw_chain_data(1)
    doc["metadata"]["free_marker"] = "not-rebuilt"
    custom = json.dumps(doc, separators=(",", ":"), sort_keys=False).encode()
    snapshot_aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=custom)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    assert snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=key)["Body"].read() == custom


def test_protocol_v2_none_falls_back_with_flag(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    fake.weights_v2[1] = None
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECTED"
    chain = _raw(snapshot_aws, "chain-data", 1)
    flags = set(chain.get("metadata", {}).get("quality_flags", []) or []) | set(
        work.get("quality_flags", []) or [])
    assert "emission_weights_v2_unavailable" in flags
    assert chain["data"]["emission_weights"]["parts"] == fac.SN_PARTS


def test_worker_v2_unavailable_falls_back_or_retries_as_specified(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor(v2_raises={1: RuntimeError("v2 rpc error")})
    try:
        _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    except Exception:
        pass
    work = _work(snapshot_aws, 1)
    if work["state"] == "COLLECT_RETRY_WAIT":
        assert work["collect_attempts"] == 1
        assert work["next_attempt_at"]
    else:
        assert work["state"] == "COLLECTED"
        chain = _raw(snapshot_aws, "chain-data", 1)
        flags = set(chain.get("metadata", {}).get("quality_flags", []) or []) | set(
            work.get("quality_flags", []) or [])
        assert "emission_weights_v2_unavailable" in flags


def test_worker_denies_global_protocol_storage_reads(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    storage_calls = [c for c in fake.calls if c["method"] == "storage"]
    names = {c["storage_function"] for c in storage_calls}
    assert names.isdisjoint({"SubnetEmissionWeights", "SubnetEmissionEnabled",
                             "MinerBurned", "BlockEmission", "EmissionGateBar"})
    assert not any(c["method"] == "runtime_call" and c["method"] in
                   {"get_all_credited_flow", "get_all_emission_gate_info",
                    "get_flow_params", "get_block_emission", "get_all_subnets_netuid"}
                   for c in fake.calls)


def test_worker_global_storage_deny_list_includes_BlockEmission_and_EmissionGateBar(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    names = {c["storage_function"] for c in fake.calls if c["method"] == "storage"}
    assert "BlockEmission" not in names
    assert "EmissionGateBar" not in names
    worker = _worker_module()
    deny = None
    for value in vars(worker).values():
        if isinstance(value, (set, tuple, list, frozenset)):
            text = {str(v) for v in value}
            if {"BlockEmission", "EmissionGateBar"} <= text:
                deny = text
                break
    assert deny is not None


def test_worker_root_v2_missing_is_terminal(snapshot_aws, monkeypatch):
    record, payload, _ = fac.seed_ready_snapshot(
        snapshot_aws.table, snapshot_aws.s3, root_sparse=True, netuids=(0, 1, 2))
    fake = fac.FakeSubtensor()
    fake.weights_v2[0] = None
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=0)
    work = _work(snapshot_aws, 0)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] in ("WEIGHT_PARTS_CONFLICT", "PROTOCOL_RECORD_MISSING",
                                   "EMISSION_WEIGHTS_MISSING", "PROTOCOL_BURN_MISSING")
    assert _snapshot(snapshot_aws)["failed_count"] == 1


def test_netuid0_emission_weights_from_v2_when_storage_null(snapshot_aws, monkeypatch):
    fac.seed_ready_snapshot(snapshot_aws.table, snapshot_aws.s3,
                            root_sparse=True, netuids=(0, 1, 2))
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=0)
    work = _work(snapshot_aws, 0)
    assert work["state"] == "COLLECTED"
    chain = _raw(snapshot_aws, "chain-data", 0)["data"]
    weights = chain["emission_weights"]
    assert weights["parts"] == fac.SN_PARTS
    assert weights.get("emission_weights_source") == "v2"
    flags = set(work.get("quality_flags", []) or []) | set(
        chain.get("quality_flags", []) or []) | set(
        _raw(snapshot_aws, "chain-data", 0).get("metadata", {}).get("quality_flags", []) or [])
    assert "emission_weights_storage_missing_root" in flags


def test_protocol_v2_parts_conflict_terminal(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fake = fac.FakeSubtensor()
    conflict = list(fac.SN_PARTS)
    conflict[4] += 1
    fake.weights_v2[1]["weights"] = conflict
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "DEAD_LETTERED"
    assert _work(snapshot_aws, 1)["failure_code"] == "WEIGHT_PARTS_CONFLICT"


def test_netuid0_incentive_burn_not_applicable_burn_share_0_keeps_row(snapshot_aws, monkeypatch):
    fac.seed_ready_snapshot(snapshot_aws.table, snapshot_aws.s3,
                            root_sparse=True, netuids=(0, 1, 2))
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=0)
    assert _work(snapshot_aws, 0)["state"] == "COLLECTED"
    chain = _raw(snapshot_aws, "chain-data", 0)["data"]
    burn = chain["incentive_burn"]
    assert burn["status"] == "not_applicable"
    assert burn["burn_share"] == 0.0
    assert burn.get("reason_code") == "root_subnet_no_miner_burned_storage"


def test_snapshot_mode_mismatch_is_noop_before_budget(snapshot_aws, monkeypatch):
    fac.put_config(snapshot_aws.table, "shadow")
    # A full (production) snapshot message is not enabled in shadow mode.
    fac.seed_ready_snapshot(snapshot_aws.table, snapshot_aws.s3, kind="full",
                            mode="production", netuids=(0, 1, 2))
    fake = fac.FakeSubtensor()
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "PENDING"
    assert work["collect_attempts"] == 0
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]
    assert not any(i["PK"].startswith("BUDGET#") and i["SK"] == "collector"
                   for i in snapshot_aws.table.scan()["Items"])


def test_dlq_message_attributes_use_stage_attempts(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECT_RETRY_WAIT", collect_attempts=2,
        next_attempt_at=0, dispatch_count=1,
        source_block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH))
    fake = fac.FakeSubtensor(metagraph_fails=True)
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    sent = []

    def recording(self, operation_name, api_params):
        if operation_name == "SendMessage":
            sent.append(copy.deepcopy(api_params))
        return original(self, operation_name, api_params)

    monkeypatch.setattr(BaseClient, "_make_api_call", recording)
    _run_worker(monkeypatch, snapshot_aws, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "DEAD_LETTERED"
    dlq = [p for p in sent if p.get("QueueUrl") == snapshot_aws.queue_urls["tao-collection-dlq"]]
    assert dlq
    attrs = dlq[0].get("MessageAttributes", {})
    assert "collect_attempts" in attrs
    assert "attempts" not in attrs
    assert int(attrs["collect_attempts"].get("StringValue", attrs["collect_attempts"].get("Value", 0))) == 3


def test_dlq_repair_before_terminal_noop(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "DEAD_LETTERED", collect_attempts=3,
        failure_code="BLOCK_UNAVAILABLE", failure_source="worker", dlq_sent=False,
        dispatch_count=1))
    fake = fac.FakeSubtensor()
    from src.subnet_collector import handler
    fac.install_fake_subtensor(monkeypatch, fake)
    # No chain is needed; the handler must repair the DLQ send then no-op.
    body = fac.sqs_work_body(fac.SNAPSHOT_ID, 1)
    event = fac.sqs_event(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection"], body)
    try:
        result = handler.handle(event, fac.lambda_context())
        if inspect.isawaitable(result):
            import asyncio
            asyncio.run(result)
    except Exception:
        pass
    work = _work(snapshot_aws, 1)
    assert work["dlq_sent"] is True
    dlq = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection-dlq"])
    assert len(dlq) == 1
    assert not [c for c in fake.calls if c["method"] not in (
        "get_current_block", "get_finalized_head")]


def test_dlq_send_failure_retries_from_dead_lettered(snapshot_aws, monkeypatch):
    _seed_pending(snapshot_aws)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "DEAD_LETTERED", collect_attempts=3,
        failure_code="BLOCK_UNAVAILABLE", failure_source="worker", dlq_sent=False,
        dispatch_count=1))
    fake = fac.FakeSubtensor()
    from src.subnet_collector import handler
    fac.install_fake_subtensor(monkeypatch, fake)
    from botocore.client import BaseClient
    original = BaseClient._make_api_call

    def failing(self, operation_name, api_params):
        if operation_name == "SendMessage" and api_params.get("QueueUrl") == (
                snapshot_aws.queue_urls["tao-collection-dlq"]):
            raise RuntimeError("DLQ unavailable")
        return original(self, operation_name, api_params)

    monkeypatch.setattr(BaseClient, "_make_api_call", failing)
    body = fac.sqs_work_body(fac.SNAPSHOT_ID, 1)
    event = fac.sqs_event(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection"], body)
    with pytest.raises(Exception):
        result = handler.handle(event, fac.lambda_context())
        if inspect.isawaitable(result):
            import asyncio
            asyncio.run(result)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["dlq_sent"] is False
    monkeypatch.setattr(BaseClient, "_make_api_call", original)
    try:
        result = handler.handle(event, fac.lambda_context())
        if inspect.isawaitable(result):
            import asyncio
            asyncio.run(result)
    except Exception:
        pass
    assert _work(snapshot_aws, 1)["dlq_sent"] is True
    assert len(_drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection-dlq"])) == 1
