"""Contract tests for the R4.9 archive re-read fallback in the subnet worker.

Expected red until the worker attempts an explicit archive SDK connection for
retryable primary-read failures at the same pinned block.
"""

from __future__ import annotations

import copy
import json

import pytest

from tests.fixtures import snapshot_factories as fac
from tests.unit.test_snapshot_remediation_contract import (
    RealShapeSubtensor,
    _drain,
    _raw,
    _run_worker_real,
    _seed_no_raw,
    _snapshot,
    _work,
)


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


def _assert_archive_constructed(fake):
    assert fake.constructor_calls, "archive AsyncSubtensor was never constructed"
    args, kwargs = fake.constructor_calls[0]
    assert kwargs.get("network") == "archive" or (
        args and args[0] == "archive"), (
        "archive must use the explicit archive SDK connection")


def _assert_pinned_and_allowed(fake):
    for entry in fake.calls:
        kind, info = entry
        if kind == "metagraph":
            assert info["block"] == fac.BLOCK_NUMBER
        elif kind in ("query", "runtime_call"):
            assert info["block_hash"] == fac.BLOCK_HASH
            if kind == "query":
                assert info["storage_function"] not in fac.FakeSubtensor.DENIED_STORAGE
            else:
                assert info["method"] not in fac.FakeSubtensor.DENIED_RUNTIME
        elif kind in ("hyperparameters", "price", "delegate_take"):
            assert info["block"] == fac.BLOCK_NUMBER
            assert info["block_hash"] == fac.BLOCK_HASH
        else:
            raise AssertionError(f"unexpected chain call {kind}: {info}")


def _rewrite_protocol(aws, payload):
    body = fac.protocol_gzip_bytes(payload)
    key = f"snapshots/{fac.SNAPSHOT_ID}/protocol.json.gz"
    aws.s3.put_object(Bucket=fac.DATA_BUCKET, Key=key, Body=body)
    record = _snapshot(aws)
    record["protocol_sha256"] = fac.sha256_hex(body)
    fac.put_item(aws.table, record)


def _read_raw_optional(aws, family, netuid=1):
    try:
        return _raw(aws, family, netuid)
    except Exception:
        return None


@pytest.mark.parametrize("mode", [
    "metagraph", "storage", "delegate", "hyperparameters", "price", "v2",
])
def test_worker_archive_fallback_for_primary_read_failure(snapshot_aws, monkeypatch, mode):
    _seed_no_raw(snapshot_aws)
    kwargs = {}
    if mode == "metagraph":
        kwargs["metagraph_raises"] = True
    elif mode == "storage":
        kwargs["storage_raises"] = {
            "Burn": RuntimeError("UnknownBlock: State already discarded")}
    elif mode == "delegate":
        kwargs["delegate_raises"] = True
    elif mode == "hyperparameters":
        kwargs["hyperparameters_raises"] = True
    elif mode == "price":
        kwargs["price_raises"] = True
    elif mode == "v2":
        kwargs["v2_raises"] = {1: RuntimeError(
            "UnknownBlock: State already discarded")}
    primary = RealShapeSubtensor(**kwargs)
    # Distinct archive data proves the raw outputs came from the archive read.
    archive = RealShapeSubtensor(storage_values={"Burn": 2_000_000_000})
    _run_worker_real(snapshot_aws, monkeypatch, primary, netuid=1,
                     archive_fake=archive)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECTED", (
        f"primary {mode} failure must fall back to archive at the same pin")
    assert primary.constructor_calls == [((), {})]
    _assert_archive_constructed(archive)
    assert _raw(snapshot_aws, "registration-costs", 1)["data"][
        "registration_cost_tao"] == 2.0
    _assert_pinned_and_allowed(primary)
    _assert_pinned_and_allowed(archive)
    assert _snapshot(snapshot_aws)["block_number"] == fac.BLOCK_NUMBER
    assert _snapshot(snapshot_aws)["block_hash"] == fac.BLOCK_HASH


def test_worker_primary_success_does_not_construct_archive(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    primary = RealShapeSubtensor()
    archive = RealShapeSubtensor()
    _run_worker_real(snapshot_aws, monkeypatch, primary, netuid=1,
                     archive_fake=archive)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    assert primary.constructor_calls == [((), {})]
    assert archive.constructor_calls == []
    assert archive.calls == []
    _assert_pinned_and_allowed(primary)


def test_worker_primary_and_archive_fail_retries_then_dead_letters_same_pin(
        snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    error = RuntimeError("UnknownBlock: State already discarded")
    primary = RealShapeSubtensor(storage_raises={"Burn": error})
    archive = RealShapeSubtensor(storage_raises={"Burn": error})
    _run_worker_real(snapshot_aws, monkeypatch, primary, netuid=1,
                     archive_fake=archive)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECT_RETRY_WAIT"
    assert work["collect_attempts"] == 1
    assert work["next_attempt_at"]
    _assert_archive_constructed(archive)
    for attempt in (2, 3):
        work = _work(snapshot_aws, 1)
        work["next_attempt_at"] = 0
        fac.put_item(snapshot_aws.table, work)
        _run_worker_real(snapshot_aws, monkeypatch, primary, netuid=1,
                         archive_fake=archive)
        work = _work(snapshot_aws, 1)
        if attempt < 3:
            assert work["state"] == "COLLECT_RETRY_WAIT"
            assert work["collect_attempts"] == attempt
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == "BLOCK_UNAVAILABLE"
    assert _snapshot(snapshot_aws)["failed_count"] == 1
    _assert_pinned_and_allowed(primary)
    _assert_pinned_and_allowed(archive)
    assert _read_raw_optional(snapshot_aws, "chain-data", 1) is None


@pytest.mark.parametrize("case,expected", [
    ("record_missing", "PROTOCOL_RECORD_MISSING"),
    ("weights_missing", "EMISSION_WEIGHTS_MISSING"),
    ("burn_missing", "PROTOCOL_BURN_MISSING"),
])
def test_worker_terminal_protocol_errors_do_not_attempt_archive(
        snapshot_aws, monkeypatch, case, expected):
    record, works, payload = fac.seed_ready_snapshot(
        snapshot_aws.table, snapshot_aws.s3, netuids=(0, 1, 2))
    payload = copy.deepcopy(payload)
    if case == "record_missing":
        payload["subnets"] = [r for r in payload["subnets"]
                              if int(r["netuid"]) != 1]
        payload["subnets_by_netuid"].pop("1", None)
    elif case == "weights_missing":
        payload["subnets_by_netuid"]["1"]["emission_weights"] = None
        for row in payload["subnets"]:
            if int(row["netuid"]) == 1:
                row["emission_weights"] = None
    elif case == "burn_missing":
        payload["subnets_by_netuid"]["1"]["incentive_burn"] = {
            "burn_share": None, "bits": None, "source_block_number": 100,
            "status": "missing"}
        for row in payload["subnets"]:
            if int(row["netuid"]) == 1:
                row["incentive_burn"] = payload["subnets_by_netuid"]["1"][
                    "incentive_burn"]
    _rewrite_protocol(snapshot_aws, payload)
    primary = RealShapeSubtensor()
    archive = RealShapeSubtensor()
    _run_worker_real(snapshot_aws, monkeypatch, primary, netuid=1,
                     archive_fake=archive)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == expected
    assert archive.constructor_calls == []
    assert archive.calls == []
    assert primary.constructor_calls == []
    assert primary.calls == []


def test_worker_metagraph_pin_violation_never_repins(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    primary = RealShapeSubtensor(metagraph_block_delta=1)
    archive = RealShapeSubtensor(metagraph_block_delta=1)
    _run_worker_real(snapshot_aws, monkeypatch, primary, netuid=1,
                     archive_fake=archive)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == "BLOCK_PIN_VIOLATION"
    assert _snapshot(snapshot_aws)["block_number"] == fac.BLOCK_NUMBER
    assert _snapshot(snapshot_aws)["block_hash"] == fac.BLOCK_HASH
    for fake in (primary, archive):
        for kind, info in fake.calls:
            if kind == "metagraph":
                assert info["block"] == fac.BLOCK_NUMBER
    assert _read_raw_optional(snapshot_aws, "chain-data", 1) is None
