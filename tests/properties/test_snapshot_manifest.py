"""Hypothesis properties for manifest/validation classification."""

from __future__ import annotations

import copy
import hashlib
import json
from contextlib import contextmanager

from hypothesis import given, settings, strategies as st

from tests.fixtures import snapshot_factories as fac


@contextmanager
def _aws_ctx():
    from unittest.mock import patch
    from moto import mock_aws

    with patch.dict("os.environ", fac.ENV):
        with mock_aws():
            resources = fac.create_aws_resources()
            fac.reset_module_caches()
            try:
                yield resources
            finally:
                fac.reset_module_caches()


def _advance(snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH):
    from src.snapshot import controller
    try:
        return controller.advance(snapshot_id, now, rpc=fac.FakeProtocolRpc())
    except TypeError:
        return controller.advance(snapshot_id, now)


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


@given(st.booleans(), st.booleans())
@settings(max_examples=4, derandomize=True, deadline=None)
def test_property_validation_is_total(all_succeeded, check_passes):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        fac.make_ready_all_succeeded(aws.table, aws.s3, netuids=(0, 1, 2))
        if not all_succeeded:
            fac.put_item(aws.table, fac.make_work_record(
                fac.SNAPSHOT_ID, 2, "DEAD_LETTERED", collect_attempts=3,
                failure_code="deadline_exceeded", failure_source="deadline",
                dlq_sent=False, dispatch_count=1))
            record = _snapshot(aws)
            record["succeeded_count"] = 2
            record["failed_count"] = 1
            fac.put_item(aws.table, record)
        elif not check_passes:
            key = f"snapshots/{fac.SNAPSHOT_ID}/derived/metrics/1.json"
            doc = json.loads(aws.s3.get_object(
                Bucket=fac.DATA_BUCKET, Key=key)["Body"].read())
            doc["metadata"]["source_block_number"] = 999
            aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key,
                              Body=json.dumps(doc).encode())
        _advance()
        state = _snapshot(aws)["state"]
        classifications = {"VALIDATED", "PARTIAL", "INVALID", "SHADOW_COMPLETE"}
        assert state in classifications
        if not all_succeeded:
            assert state == "PARTIAL"
        elif not check_passes:
            assert state == "INVALID"
        else:
            assert state == "VALIDATED"


@given(st.lists(st.integers(min_value=0, max_value=12), min_size=1, max_size=4,
                unique=True))
@settings(max_examples=4, derandomize=True, deadline=None)
def test_property_manifest_covers_exactly_expected(netuids):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        netuids = sorted(netuids)
        fac.make_ready_all_succeeded(aws.table, aws.s3, netuids=netuids)
        _advance()
        manifest_bytes = aws.s3.get_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"snapshots/{fac.SNAPSHOT_ID}/manifest.json")["Body"].read()
        manifest = json.loads(manifest_bytes)
        assert [r["netuid"] for r in manifest["results"]] == netuids
        assert len({r["netuid"] for r in manifest["results"]}) == len(netuids)
        assert manifest["counts"]["expected"] == len(netuids)
        assert _snapshot(aws)["manifest_sha256"] == fac.sha256_hex(manifest_bytes)


@given(st.integers(min_value=0, max_value=200))
@settings(max_examples=5, derandomize=True, deadline=None)
def test_property_manifest_sha_detects_any_single_byte_change(index):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        fac.make_ready_all_succeeded(aws.table, aws.s3, netuids=(0, 1, 2))
        _advance()
        body = aws.s3.get_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"snapshots/{fac.SNAPSHOT_ID}/manifest.json")["Body"].read()
        pos = index % len(body)
        mutated = bytearray(body)
        mutated[pos] = (mutated[pos] + 1) % 256
        assert hashlib.sha256(bytes(mutated)).hexdigest() != hashlib.sha256(body).hexdigest()
        assert _snapshot(aws)["manifest_sha256"] == hashlib.sha256(body).hexdigest()


@given(st.lists(st.booleans(), min_size=1, max_size=4))
@settings(max_examples=4, derandomize=True, deadline=None)
def test_property_no_complete_with_missing(flags):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        netuids = list(range(len(flags)))
        record = fac.make_snapshot_record(
            state="AWAITING_WORKERS", netuids=netuids, protocol_sha256="b" * 64,
            deadline_at=fac.DEADLINE_AT)
        fac.seed_snapshot(aws.table, record)
        for netuid, present in zip(netuids, flags):
            if not present:
                continue  # work row entirely missing
            doc = fac.derived_metrics(netuid, snapshot_id=fac.SNAPSHOT_ID)
            key, sha, _ = fac.seed_derived(aws.s3, fac.SNAPSHOT_ID, netuid, doc)
            fac.seed_work(aws.table, fac.SNAPSHOT_ID, netuid, "SUCCEEDED",
                          derived_sha256=sha, raw_sha256="a" * 64)
        try:
            _advance(now=fac.DEADLINE_AT + 1)
        except Exception:
            pass
        snap = _snapshot(aws)
        assert snap["state"] != "VALIDATED"
        assert snap["state"] != "PUBLISHED"
        works = aws.table.query(
            KeyConditionExpression="PK = :pk",
            ExpressionAttributeValues={":pk": f"SNAPSHOT#{fac.SNAPSHOT_ID}"})["Items"]
        works = [w for w in works if w["SK"].startswith("WORK#")]
        assert len(works) == len(netuids)
        assert all(w["state"] in ("SUCCEEDED", "DEAD_LETTERED") for w in works)


@given(st.lists(st.booleans(), min_size=1, max_size=4))
@settings(max_examples=4, derandomize=True, deadline=None)
def test_property_succeeded_plus_failed_never_exceeds_expected(flags):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        netuids = list(range(len(flags)))
        fac.seed_snapshot(aws.table, fac.make_snapshot_record(
            state="AWAITING_WORKERS", netuids=netuids,
            protocol_sha256="b" * 64, deadline_at=fac.DEADLINE_AT))
        for netuid, good in zip(netuids, flags):
            fac.seed_work(aws.table, fac.SNAPSHOT_ID, netuid,
                          "SUCCEEDED" if good else "DEAD_LETTERED",
                          derived_sha256="a" * 64 if good else None,
                          failure_code=None if good else "deadline_exceeded",
                          failure_source=None if good else "deadline")
        record = _snapshot(aws)
        record["succeeded_count"] = sum(1 for f in flags if f)
        record["failed_count"] = sum(1 for f in flags if not f)
        fac.put_item(aws.table, record)
        try:
            _advance(now=fac.DEADLINE_AT + 1)
        except Exception:
            pass
        snap = _snapshot(aws)
        assert snap["succeeded_count"] + snap["failed_count"] <= snap["expected_count"]
        assert snap["succeeded_count"] + snap["failed_count"] == snap["expected_count"]


@given(st.sets(st.integers(min_value=0, max_value=500), min_size=1, max_size=12))
@settings(max_examples=15, derandomize=True, deadline=None)
def test_property_expected_sha_sha_is_collision_sensitive_on_set(netuids):
    from src.snapshot import ids
    ordered = sorted(netuids)
    assert ids.expected_sha256(ordered) == ids.expected_sha256(list(reversed(ordered)))
    changed = list(ordered)
    changed[-1] += 1
    if set(changed) != set(ordered):
        assert ids.expected_sha256(ordered) != ids.expected_sha256(changed)
