"""Contract tests for the Revision 2 re-review required changes.

These are expected to fail until the pending production changes land:
R1 latest_attempt state after publication, R2 complete stable-view heal after
the S12 pointer race, the <=12 RPC light pin+build budget, and the two
low-severity fail-closed items.
"""

from __future__ import annotations

import copy
import json
import struct
from datetime import datetime, timezone

import pytest

from tests.fixtures import snapshot_factories as fac


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


def _site(aws, key):
    return aws.s3.get_object(Bucket=fac.SITE_BUCKET, Key=key)["Body"].read()


def _data(aws, key):
    return aws.s3.get_object(Bucket=fac.DATA_BUCKET, Key=key)["Body"].read()


def _record_site(aws):
    keys = [
        "data/rankings.json", "data/staking_rankings.json",
        "data/briefing.json", "data/metadata.json",
        "index.html", "rankings.html", "briefing.html", "strategy.html",
        "llms.txt",
    ]
    return {key: _site(aws, key) for key in keys}


def _record_compat(aws):
    keys = [
        f"derived/rankings/{fac.CYCLE_DATE}.json",
        f"derived/briefings/{fac.CYCLE_DATE}.json",
        f"derived/metrics/{fac.CYCLE_DATE}/0.json",
        f"raw/chain-data/{fac.CYCLE_DATE}/0.json",
        f"raw/metagraph/{fac.CYCLE_DATE}/0.json",
    ]
    return {key: _data(aws, key) for key in keys}


def test_publication_latest_attempt_state_is_published_after_publication(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_publication import _seed_validated, _publish
    _seed_validated(snapshot_aws, monkeypatch)
    _publish(monkeypatch)
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "PUBLISHED"
    pointer = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"]
    assert pointer["snapshot_id"] == fac.SNAPSHOT_ID
    status = json.loads(_site(snapshot_aws, "data/snapshot_status.json"))
    assert status["current"]["snapshot_id"] == fac.SNAPSHOT_ID
    assert status["latest_attempt"]["snapshot_id"] == fac.SNAPSHOT_ID
    assert status["latest_attempt"]["state"] == "PUBLISHED", (
        "snapshot_status.latest_attempt.state must reflect the final PUBLISHED "
        "state after a successful publication")
    attempt = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CONTROL", "SK": "LATEST_ATTEMPT"}).get("Item")
    assert attempt is not None
    assert attempt["snapshot_id"] == fac.SNAPSHOT_ID
    assert attempt["state"] == "PUBLISHED"


def test_publication_s12_race_heals_complete_winner_stable_set(snapshot_aws, monkeypatch):
    from unittest.mock import patch
    from botocore.client import BaseClient
    from boto3.dynamodb.types import TypeSerializer
    from tests.unit.test_snapshot_publication import _seed_validated, _publish

    winner_id = "snap-20261227T01Z-b100"
    winner_cycle = "20261227T01Z"
    _seed_validated(snapshot_aws, monkeypatch, snapshot_id=winner_id,
                    cycle_key=winner_cycle, cycle_date=fac.CYCLE_DATE,
                    candidate=True)
    _publish(monkeypatch, snapshot_id=winner_id, now=fac.NOW_EPOCH + 100)
    assert _snapshot(snapshot_aws, winner_id)["state"] == "PUBLISHED"
    winner_site = _record_site(snapshot_aws)
    winner_compat = _record_compat(snapshot_aws)

    # A distinct older VALIDATED snapshot so the losing publisher writes
    # different stable JSON/HTML/compat views before its S12 guard fails.
    def older_derived(doc, netuid):
        doc["data"]["real_apy_percent"] = 77.7
        doc["data"]["alpha_price"] = 0.99
        return doc

    _seed_validated(snapshot_aws, monkeypatch, candidate=False,
                    derived_override=older_derived)
    snapshot_aws.table.delete_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})
    winner_pointer = {
        "PK": "SNAPSHOT_POINTER", "SK": "CURRENT", "snapshot_id": winner_id,
        "cycle_key": winner_cycle, "publication_seq": 2026122701,
        "block_number": fac.BLOCK_NUMBER, "block_hash": fac.BLOCK_HASH,
        "published_at": fac.SNAPSHOT_CREATED_AT,
        "publication_sha256": "1" * 64,
    }
    original = BaseClient._make_api_call
    state = {"flipped": False}

    def wrapper(self, operation_name, api_params):
        if operation_name == "TransactWriteItems" and not state["flipped"]:
            blob = json.dumps(api_params)
            if "SNAPSHOT_POINTER" in blob and "ConditionCheck" in blob and \
                    "snapshot_id" in blob:
                state["flipped"] = True
                serializer = TypeSerializer()
                item = {k: serializer.serialize(v)
                        for k, v in winner_pointer.items()}
                original(self, "PutItem", {"TableName": fac.TABLE_NAME,
                                           "Item": item})
        return original(self, operation_name, api_params)

    with patch.object(BaseClient, "_make_api_call", wrapper):
        result = _publish(monkeypatch, now=fac.NOW_EPOCH + 500)
    assert state["flipped"] is True
    assert _snapshot(snapshot_aws, fac.SNAPSHOT_ID)["state"] == "SUPERSEDED"
    pointer = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"]
    assert pointer["snapshot_id"] == winner_id
    for key, expected in winner_site.items():
        assert _site(snapshot_aws, key) == expected, (
            f"heal must restore the winning snapshot's stable view {key}")
    for key, expected in winner_compat.items():
        assert _data(snapshot_aws, key) == expected, (
            f"heal must restore the winning snapshot's compat view {key}")
    status = json.loads(_site(snapshot_aws, "data/snapshot_status.json"))
    assert status["current"]["snapshot_id"] == winner_id


class CountingRpc:
    """Realistic Finney JSON-RPC fake for the pin+build call budget."""

    def __init__(self, active_netuids):
        self.base = fac.FakeProtocolRpc(
            block_number=100, block_hash=PIN_HASH,
            timestamp_ms=TIMESTAMP_MS, active_netuids=active_netuids)
        self.calls = []

    def _record(self, method, params=None, block_hash=None):
        self.calls.append({"method": method, "params": params,
                           "block_hash": block_hash})

    def call(self, method, params=None, block_hash=None):
        self._record(method, params, block_hash)
        return self.base.call(method, params, block_hash)

    def __call__(self, *args, **kwargs):
        return self.call(*args, **kwargs)

    def get_finalized_head(self):
        self._record("get_finalized_head")
        return PIN_HASH

    def get_header(self, block_hash=None, block=None):
        self._record("get_header", [block_hash or block], block_hash or block)
        return {"number": 100, "hash": PIN_HASH}

    get_block_header = get_header

    def get_runtime_version(self, block_hash=None, block=None):
        self._record("get_runtime_version", [block_hash or block],
                     block_hash or block)
        return {"specVersion": 602}

    def get_block_timestamp(self, block_hash=None, block=None):
        self._record("state_getStorage", ["Timestamp.Now", block_hash or block],
                     block_hash or block)
        return TIMESTAMP_MS

    get_block_timestamp_ms = get_block_timestamp

    def get_all_subnets_netuid(self, block_hash=None, block=None):
        self._record("state_getKeysPaged", [None, 1000, None, block_hash or block],
                     block_hash or block)
        return list(self.base.active_netuids)

    get_active_netuids = get_all_subnets_netuid


PIN_HASH = "0x" + "ef" * 32
TIMESTAMP_MS = 1_798_329_600_000


def test_light_protocol_pin_and_build_stays_within_12_rpc_calls(snapshot_aws):
    from src.snapshot import controller
    # Representative active set: the live set is 147 (0..146). Use a full
    # representative set so per-netuid work cannot hide in a tiny fixture.
    rpc = CountingRpc(range(147))
    out = controller.run_tick(datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc),
                              rpc=rpc)
    assert out["status"] == "complete"
    methods = [c["method"] for c in rpc.calls]
    assert len(rpc.calls) <= 12, (
        f"light pin+build made {len(rpc.calls)} RPC calls: "
        f"{sorted(methods)}; the approved Gate 4 budget is <=12")
    assert methods.count("get_header") <= 1, "header read twice across pin+build"
    assert methods.count("state_getStorage") <= 1, (
        "Timestamp.Now read twice across pin+build")
    assert methods.count("get_runtime_version") <= 1, (
        "runtime version read twice across pin+build")


def test_pin_rejects_null_timestamp_at_pinned_block(snapshot_aws):
    from src.snapshot import controller
    from tests.unit.test_snapshot_remediation_contract import RealPinRpc

    class NullTimestampPinRpc(RealPinRpc):
        def get_block_timestamp(self, block_hash=None, block=None):
            self.calls.append({"method": "get_block_timestamp",
                               "params": [block_hash or block],
                               "block_hash": block_hash or block})
            return None

        def call(self, method, params=None, block_hash=None):
            self.calls.append({"method": method, "params": params,
                               "block_hash": block_hash})
            if method == "state_getStorage":
                return None
            return super().call(method, params, block_hash)

    with pytest.raises(Exception):
        controller._pin_block(NullTimestampPinRpc())


def test_publication_config_helper_fails_closed_on_missing_or_malformed_config(
        snapshot_aws, monkeypatch):
    from src.snapshot import publication
    snapshot_aws.table.delete_item(
        Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})
    with pytest.raises(Exception):
        publication._snapshot_config()
    with pytest.raises(Exception):
        publication._max_staleness_hours()
    fac.put_item(snapshot_aws.table, {
        "PK": "CONFIG", "SK": "SNAPSHOT_SPINE", "mode": 1})
    with pytest.raises(Exception):
        publication._snapshot_config()
    with pytest.raises(Exception):
        publication._max_staleness_hours()
