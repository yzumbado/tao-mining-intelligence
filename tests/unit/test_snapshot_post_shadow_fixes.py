"""Failing contract tests for the post-shadow accuracy fixes.

Covers:
1. MetricsEngine ROI days_to_recoup finite 9999.0 sentinel (no Infinity).
2. Snapshot validation finite-field behavior for the ROI field.
3. Discovery snapshot_status latest_attempt state refresh for the same snapshot.
4. Discovery ActiveSchedules pagination metric.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tests.fixtures import snapshot_factories as fac


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


def _neuron(*, emission=10.0, incentive=0.5, dividends=0.0):
    from src.models.schemas import Neuron
    return Neuron(
        uid=0,
        hotkey="5TestHotkey",
        coldkey="5TestColdkey",
        stake=100.0,
        incentive=incentive,
        emission=emission,
        consensus=0.5,
        validator_trust=0.0,
        dividends=dividends,
        active=True,
        alpha_stake=0.0,
        total_stake=0.0,
        block_at_registration=1000,
    )


def _roi(neurons, *, registration_cost=100.0, alpha_price=0.5, pool_tao=1000.0):
    from src.processor.metrics import MetricsEngine
    return MetricsEngine.compute_roi_estimates(
        neurons, registration_cost, alpha_price, pool_tao, None)


def test_roi_no_earning_miners_uses_finite_9999_sentinel():
    result = _roi([_neuron(emission=10.0, incentive=0.0),
                   _neuron(emission=5.0, incentive=0.5, dividends=0.5)])
    assert result.earning_miners_count == 0
    assert math.isfinite(result.days_to_recoup)
    assert result.days_to_recoup == 9999.0


@pytest.mark.parametrize("alpha_price", [0.0, -0.5])
def test_roi_non_positive_alpha_price_uses_finite_9999_sentinel(alpha_price):
    result = _roi([_neuron()], alpha_price=alpha_price)
    assert math.isfinite(result.days_to_recoup)
    assert result.days_to_recoup == 9999.0


def test_roi_overflowing_division_uses_finite_9999_sentinel():
    # Tiny positive yield with a large finite registration cost: the quotient
    # overflows to +Infinity, which must become the 9999.0 sentinel.
    result = _roi([_neuron(emission=1e-200)], registration_cost=1e100,
                  alpha_price=1e-100)
    assert math.isfinite(result.days_to_recoup)
    assert result.days_to_recoup == 9999.0


def test_roi_normal_finite_result_unchanged():
    result = _roi([_neuron(emission=10.0)], registration_cost=100.0,
                  alpha_price=0.5)
    assert result.net_tao_yield_per_day == 5.0
    assert result.days_to_recoup == 20.0


def test_roi_large_finite_result_is_not_capped():
    result = _roi([_neuron(emission=2.0)], registration_cost=100000.0,
                  alpha_price=0.5)
    assert result.net_tao_yield_per_day == 1.0
    assert result.days_to_recoup == 100000.0


def test_finalizer_ranking_days_to_recoup_infinity_still_9999():
    from src.finalizer.handler import _generate_rankings
    metrics = {1: fac.derived_metrics(1)}
    metrics[1]["data"]["roi_estimate"]["days_to_recoup"] = float("inf")
    metrics[1]["data"]["roi_estimate"]["net_tao_yield_per_day"] = 1.0
    rankings = _generate_rankings(metrics, {1: 0.0}, {
        1: {"price_trend_7d": 0.0, "price_volatility_7d": 0.0,
            "trend_direction": "stable"}})
    row = next(r for r in rankings if r["netuid"] == 1)
    assert row["days_to_recoup"] == 9999.0


def _seal(aws, derived_override=None):
    from src.snapshot import controller
    fac.make_ready_all_succeeded(aws.table, aws.s3, netuids=(0, 1, 2),
                                 derived_override=derived_override)
    controller.advance(fac.SNAPSHOT_ID, fac.NOW_EPOCH, rpc=fac.FakeProtocolRpc())
    snap = aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{fac.SNAPSHOT_ID}", "SK": "META"})["Item"]
    validation = json.loads(aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshots/{fac.SNAPSHOT_ID}/validation.json")["Body"].read())
    return snap, validation


def test_validation_rejects_genuinely_non_finite_roi_field(snapshot_aws):
    def corrupt(doc, netuid):
        if netuid == 1:
            doc["data"]["roi_estimate"]["days_to_recoup"] = float("inf")
        return doc

    snap, validation = _seal(snapshot_aws, derived_override=corrupt)
    assert snap["state"] == "INVALID"
    findings = validation.get("findings", [])
    assert any(f.get("code") == "non_finite_required_field"
               and f.get("netuid") == 1
               and "roi_estimate.days_to_recoup" in str(f.get("message"))
               for f in findings)


def test_validation_accepts_9999_sentinel_as_finite(snapshot_aws):
    def finite_sentinel(doc, netuid):
        doc["data"]["roi_estimate"]["days_to_recoup"] = 9999.0
        return doc

    snap, validation = _seal(snapshot_aws, derived_override=finite_sentinel)
    assert snap["state"] == "VALIDATED"
    assert validation.get("findings") == []


def _liveness_context():
    from src.config import get_config
    from src.snapshot.ledger import SnapshotLedger
    app = get_config()
    ledger = SnapshotLedger(app)
    return app, ledger, ledger.get_config()


def _status_payload(latest_attempt):
    return {
        "schema_version": "snapshot-status/1.0.0",
        "checked_at": fac.SNAPSHOT_CREATED_AT,
        "current": {
            "snapshot_id": fac.SNAPSHOT_ID,
            "cycle_key": fac.CYCLE_KEY,
            "block_timestamp": fac.BLOCK_TIMESTAMP,
            "block_number": fac.BLOCK_NUMBER,
            "block_hash": fac.BLOCK_HASH,
        },
        "latest_attempt": latest_attempt,
    }


def _put_status(aws, latest_attempt):
    aws.s3.put_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json",
        Body=json.dumps(_status_payload(latest_attempt)).encode())


def _get_status(aws):
    return json.loads(aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json")["Body"].read())


def test_liveness_refresh_updates_same_snapshot_advanced_state(snapshot_aws):
    from src.snapshot import liveness
    app, ledger, config = _liveness_context()
    ledger.set_latest_attempt({
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "state": "INVALID", "attempt_kind": "full",
        "expected": 3, "succeeded": 3, "missing": [],
        "sealed_at": "2026-12-27T01:05:00+00:00",
        "validation_findings_count": 3,
    })
    _put_status(snapshot_aws, {
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "state": "AWAITING_WORKERS", "attempt_kind": "full",
        "expected": 3, "succeeded": 0, "missing": [],
        "sealed_at": None, "validation_findings_count": 0,
    })
    liveness.refresh_snapshot_status(
        app, ledger, config,
        now=datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc))
    attempt = _get_status(snapshot_aws)["latest_attempt"]
    assert attempt["state"] == "INVALID"
    assert attempt["sealed_at"] == "2026-12-27T01:05:00+00:00"
    assert attempt["validation_findings_count"] == 3


def test_liveness_refresh_keeps_newer_site_attempt_over_older_ledger(snapshot_aws):
    from src.snapshot import liveness
    app, ledger, config = _liveness_context()
    ledger.set_latest_attempt({
        "snapshot_id": "snap-old", "cycle_key": "20261226T00Z",
        "state": "INVALID", "attempt_kind": "full",
        "expected": 3, "succeeded": 3, "missing": [],
        "sealed_at": "2026-12-26T01:05:00+00:00",
        "validation_findings_count": 1,
    })
    _put_status(snapshot_aws, {
        "snapshot_id": "snap-new", "cycle_key": "20261227T00Z",
        "state": "PARTIAL", "attempt_kind": "full",
        "expected": 3, "succeeded": 2,
        "missing": [{"netuid": 2, "reason_code": "deadline_exceeded"}],
        "sealed_at": "2026-12-27T01:05:00+00:00",
        "validation_findings_count": 1,
    })
    liveness.refresh_snapshot_status(
        app, ledger, config,
        now=datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc))
    attempt = _get_status(snapshot_aws)["latest_attempt"]
    assert attempt["snapshot_id"] == "snap-new"
    assert attempt["cycle_key"] == "20261227T00Z"
    assert attempt["state"] == "PARTIAL"


def test_liveness_refresh_does_not_regress_published_to_publishing(snapshot_aws):
    from src.snapshot import liveness
    app, ledger, config = _liveness_context()
    ledger.set_latest_attempt({
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "state": "PUBLISHING", "attempt_kind": "full",
        "expected": 3, "succeeded": 3, "missing": [],
        "sealed_at": "2026-12-27T01:05:00+00:00",
        "validation_findings_count": 0,
    })
    _put_status(snapshot_aws, {
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "state": "PUBLISHED", "attempt_kind": "full",
        "expected": 3, "succeeded": 3, "missing": [],
        "sealed_at": "2026-12-27T01:05:00+00:00",
        "validation_findings_count": 0,
    })
    liveness.refresh_snapshot_status(
        app, ledger, config,
        now=datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc))
    attempt = _get_status(snapshot_aws)["latest_attempt"]
    assert attempt["state"] == "PUBLISHED"


class _FakePaginator:
    def __init__(self, scheduler):
        self.scheduler = scheduler

    def paginate(self, **kwargs):
        token = None
        while True:
            params = dict(kwargs)
            if token:
                params["NextToken"] = token
            page = self.scheduler.list_schedules(**params)
            yield page
            token = page.get("NextToken")
            if not token:
                break


class _FakeSchedulerClient:
    def __init__(self):
        self.calls = []
        self.pages = [
            {"Schedules": [{"Name": f"tao-subnet-{i}"} for i in range(100)],
             "NextToken": "page-2"},
            {"Schedules": [{"Name": f"tao-subnet-{i}"} for i in range(100, 144)]},
        ]

    def list_schedules(self, **kwargs):
        self.calls.append(kwargs)
        token = kwargs.get("NextToken")
        if not token:
            return self.pages[0]
        if token == "page-2":
            return self.pages[1]
        return {"Schedules": []}

    def get_paginator(self, name):
        assert name == "list_schedules"
        return _FakePaginator(self)


class _FakeCloudWatch:
    def __init__(self):
        self.calls = []

    def put_metric_data(self, **kwargs):
        self.calls.append(kwargs)


def test_discovery_active_schedules_metric_paginates_all_pages(snapshot_aws, monkeypatch):
    from src import discovery
    scheduler = _FakeSchedulerClient()
    cloudwatch = _FakeCloudWatch()

    def fake_client(service_name, region_name=None, **kwargs):
        if service_name == "scheduler":
            return scheduler
        if service_name == "cloudwatch":
            return cloudwatch
        raise AssertionError(service_name)

    monkeypatch.setattr(discovery, "boto3", SimpleNamespace(client=fake_client))
    monkeypatch.setattr(discovery, "_config", SimpleNamespace(region="us-east-1"))
    discovery._publish_health_metrics(total_subnets=145, seeded=3, stale=2)
    assert cloudwatch.calls
    metrics = {item["MetricName"]: item["Value"]
               for item in cloudwatch.calls[-1]["MetricData"]}
    assert metrics["ActiveSchedules"] == 144
    assert metrics["TotalSubnets"] == 145
    assert metrics["SubnetsSeeded"] == 3
    assert len(scheduler.calls) >= 2
    assert all(call.get("NamePrefix") == "tao-subnet-"
               for call in scheduler.calls)
