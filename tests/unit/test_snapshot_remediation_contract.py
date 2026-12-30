"""Independent remediation contract tests for Snapshot Spine v1.

Covers the Gate 3 code-review remediation gaps against the approved spec and
the real bittensor 10.5.0 / Finney RPC shapes. Offline and deterministic.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import struct
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.fixtures import snapshot_factories as fac


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


# ---------------------------------------------------------------------------
# Real-SDK-shaped worker fake (bittensor 10.5.0)
# ---------------------------------------------------------------------------


class RealShapeSubtensor:
    """AsyncSubtensor surface actually present in bittensor 10.5.0.

    No pin is passed to the constructor; metagraph is pinned with block=<int>;
    substrate.query and substrate.runtime_call take block_hash only; there is
    no get_subnet_emission_weights_v2 convenience method.
    """

    DENIED_STORAGE = fac.FakeSubtensor.DENIED_STORAGE

    def __init__(self, *, storage_values=None, storage_raises=None,
                 metagraph_block_delta=0, weights_v2=None, v2_raises=None,
                 metagraph_raises=False, delegate_raises=False,
                 hyperparameters_raises=False, price_raises=False):
        self.calls = []
        self.constructor_calls = []
        self.storage_values = dict(fac.FakeSubtensor.ALLOWED_STORAGE_VALUES)
        if storage_values:
            self.storage_values.update(storage_values)
        self.storage_raises = storage_raises or {}
        self.metagraph_block_delta = metagraph_block_delta
        self.metagraph_raises = metagraph_raises
        self.delegate_raises = delegate_raises
        self.hyperparameters_raises = hyperparameters_raises
        self.price_raises = price_raises
        self.weights_v2 = copy.deepcopy(weights_v2) if weights_v2 is not None else (
            copy.deepcopy(fac.FakeSubtensor().weights_v2))
        self.v2_raises = v2_raises or {}
        self.substrate = _RealSubstrate(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def metagraph(self, netuid: int, mechid: int = 0, lite: bool = True,
                        block=None):
        self.calls.append(("metagraph", {"netuid": netuid, "mechid": mechid,
                                         "lite": lite, "block": block}))
        if self.metagraph_raises:
            raise RuntimeError("metagraph unavailable")
        observed = (fac.BLOCK_NUMBER if block is None else int(block)) + \
            self.metagraph_block_delta
        return fac.FakeMetagraph(netuid=int(netuid), block=observed)

    async def get_subnet_hyperparameters(self, netuid: int, block=None,
                                         block_hash=None, reuse_block=False):
        self.calls.append(("hyperparameters", {"netuid": netuid, "block": block,
                                               "block_hash": block_hash}))
        if self.hyperparameters_raises:
            raise RuntimeError("hyperparameters unavailable")
        return SimpleNamespace(
            immunity_period=7200, tempo=360, max_validators=64,
            min_allowed_weights=1, activity_cutoff=5000, max_weight_limit=65535,
            min_burn=100000000, max_burn=100000000000, registration_allowed=True,
            commit_reveal_weights_enabled=False, liquid_alpha_enabled=True,
            bonds_moving_avg=900000, max_regs_per_block=1,
            target_regs_per_interval=2, adjustment_interval=112,
            weights_rate_limit=100, yuma_version=2)

    async def get_subnet_price(self, netuid: int, block=None, block_hash=None,
                               reuse_block=False):
        self.calls.append(("price", {"netuid": netuid, "block": block,
                                     "block_hash": block_hash}))
        if self.price_raises:
            raise RuntimeError("price unavailable")
        return 0.05

    async def get_delegate_take(self, hotkey_ss58: str, block=None,
                                block_hash=None, reuse_block=False):
        self.calls.append(("delegate_take", {"hotkey": hotkey_ss58, "block": block,
                                             "block_hash": block_hash}))
        if self.delegate_raises:
            raise RuntimeError("delegate take unavailable")
        return 0.1


class _RealSubstrate:
    def __init__(self, parent: RealShapeSubtensor):
        self.parent = parent

    async def query(self, module, storage_function, params=None, block_hash=None,
                    **kwargs):
        if "block" in kwargs:
            raise TypeError("real substrate.query has no block kwarg")
        self.parent.calls.append(("query", {
            "module": module, "storage_function": storage_function,
            "params": list(params or []), "block_hash": block_hash}))
        if storage_function in self.parent.DENIED_STORAGE:
            raise AssertionError(f"denied storage read {storage_function}")
        if storage_function in self.parent.storage_raises:
            raise self.parent.storage_raises[storage_function]
        return self.parent.storage_values.get(storage_function)

    async def runtime_call(self, api, method, params=None, block_hash=None):
        self.parent.calls.append(("runtime_call", {
            "api": api, "method": method, "params": params,
            "block_hash": block_hash}))
        if method in fac.FakeSubtensor.DENIED_RUNTIME:
            raise AssertionError(f"denied runtime call {method}")
        if method == "get_subnet_emission_weights_v2":
            netuid = int((params or [0])[0])
            if netuid in self.parent.v2_raises:
                raise self.parent.v2_raises[netuid]
            return self.parent.weights_v2.get(netuid)
        raise AssertionError(f"unexpected runtime call {api}.{method}")


class RealShapeSubtensorWithV2Method(RealShapeSubtensor):
    async def get_subnet_emission_weights_v2(self, netuid: int, block=None,
                                             block_hash=None, **kwargs):
        self.calls.append(("v2_method", {"netuid": netuid, "block": block,
                                         "block_hash": block_hash}))
        if int(netuid) in self.v2_raises:
            raise self.v2_raises[int(netuid)]
        return self.weights_v2.get(int(netuid))


def _install_real_subtensor(monkeypatch, fake, archive_fake=None):
    import importlib
    import bittensor

    def factory(*args, **kwargs):
        network = kwargs.get("network")
        if network is None and args and args[0] == "archive":
            network = "archive"
        if network == "archive":
            target = archive_fake if archive_fake is not None else fake
            target.constructor_calls.append((args, dict(kwargs)))
            return target
        assert args == () and kwargs == {}, (
            "real bittensor AsyncSubtensor must be constructed without pin args")
        fake.constructor_calls.append((args, kwargs))
        return fake

    monkeypatch.setattr(bittensor, "AsyncSubtensor", factory, raising=False)
    for name in ("src.snapshot.worker", "src.subnet_collector.handler"):
        try:
            module = importlib.import_module(name)
        except Exception:
            continue
        if hasattr(module, "AsyncSubtensor"):
            monkeypatch.setattr(module, "AsyncSubtensor", factory, raising=False)


def _seed_no_raw(aws, *, netuid=1, root_sparse=False, netuids=(0, 1, 2)):
    record, works, payload = fac.seed_ready_snapshot(
        aws.table, aws.s3, root_sparse=root_sparse, netuids=netuids)
    for family in ("metagraph", "hyperparameters", "alpha-prices",
                   "registration-costs", "chain-data"):
        aws.s3.delete_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"snapshot-raw/{fac.SNAPSHOT_ID}/{family}/{netuid}.json")
    return record, payload


def _run_worker_real(aws, monkeypatch, fake, netuid=1, archive_fake=None):
    _install_real_subtensor(monkeypatch, fake, archive_fake=archive_fake)
    from src.subnet_collector import handler
    event = fac.sqs_event(aws.sqs, aws.queue_urls["tao-collection"],
                          fac.sqs_work_body(fac.SNAPSHOT_ID, netuid))
    result = handler.handle(event, fac.lambda_context())
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _work(aws, netuid=1):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{fac.SNAPSHOT_ID}", "SK": f"WORK#{netuid:04d}"}
    ).get("Item")


def _snapshot(aws, snapshot_id=fac.SNAPSHOT_ID):
    return aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"}).get("Item")


def _raw(aws, family, netuid=1):
    return json.loads(aws.s3.get_object(
        Bucket=fac.DATA_BUCKET,
        Key=f"snapshot-raw/{fac.SNAPSHOT_ID}/{family}/{netuid}.json")["Body"].read())


def _drain(sqs, url):
    messages = []
    while True:
        batch = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10,
                                    WaitTimeSeconds=0,
                                    VisibilityTimeout=30,
                                    MessageAttributeNames=["All"]).get("Messages", [])
        if not batch:
            break
        messages.extend(batch)
        for message in batch:
            sqs.delete_message(QueueUrl=url, ReceiptHandle=message["ReceiptHandle"])
    return messages


def test_real_sdk_worker_constructs_without_pin_and_pins_metagraph(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    fake = RealShapeSubtensor()
    _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECTED"
    assert fake.constructor_calls == [((), {})]
    assert _raw(snapshot_aws, "metagraph", 1)["metadata"][
        "source_block_number"] == fac.BLOCK_NUMBER
    meta = next(c for c in fake.calls if c[0] == "metagraph")
    assert meta[1] == {"netuid": 1, "mechid": 0, "lite": True,
                       "block": fac.BLOCK_NUMBER}
    queries = [c[1] for c in fake.calls if c[0] == "query"]
    assert queries
    assert all(q["block_hash"] == fac.BLOCK_HASH for q in queries)
    assert all("block" not in q for q in queries)


def test_real_sdk_worker_v2_uses_runtime_call_when_method_absent(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    fake = RealShapeSubtensor()
    assert not hasattr(fake, "get_subnet_emission_weights_v2")
    _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    runtime = [c[1] for c in fake.calls if c[0] == "runtime_call"]
    v2 = [c for c in runtime if c["method"] == "get_subnet_emission_weights_v2"]
    assert len(v2) == 1
    assert v2[0]["api"] == "SubnetInfoRuntimeApi"
    assert v2[0]["params"] == [1]
    assert v2[0]["block_hash"] == fac.BLOCK_HASH
    weights = _raw(snapshot_aws, "chain-data", 1)["data"]["emission_weights"]
    assert weights["parts"] == fac.SN_PARTS
    assert "root_baseline_share" in weights
    assert "actual_shares" in weights


def test_real_sdk_worker_present_v2_method_branch_still_works(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    fake = RealShapeSubtensorWithV2Method()
    _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    method_calls = [c[1] for c in fake.calls if c[0] == "v2_method"]
    assert len(method_calls) == 1
    assert method_calls[0]["netuid"] == 1
    runtime = [c[1] for c in fake.calls if c[0] == "runtime_call"]
    assert not [c for c in runtime if c["method"] == "get_subnet_emission_weights_v2"]
    weights = _raw(snapshot_aws, "chain-data", 1)["data"]["emission_weights"]
    assert weights["parts"] == fac.SN_PARTS


def test_real_sdk_worker_read_exception_retries_then_dead_letters(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    fake = RealShapeSubtensor(storage_raises={"Burn": RuntimeError("rpc timeout")})
    _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "COLLECT_RETRY_WAIT"
    assert work["collect_attempts"] == 1
    assert work["next_attempt_at"]
    for attempt in (2, 3):
        work = _work(snapshot_aws, 1)
        work["next_attempt_at"] = 0
        fac.put_item(snapshot_aws.table, work)
        _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
        work = _work(snapshot_aws, 1)
        if attempt < 3:
            assert work["state"] == "COLLECT_RETRY_WAIT"
            assert work["collect_attempts"] == attempt
    assert work["state"] == "DEAD_LETTERED"
    assert work["collect_attempts"] == 3
    assert work["failure_code"] == "BLOCK_UNAVAILABLE"
    assert _snapshot(snapshot_aws)["failed_count"] == 1


def test_real_sdk_worker_metagraph_block_mismatch_is_block_pin_violation(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    fake = RealShapeSubtensor(metagraph_block_delta=1)
    _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    work = _work(snapshot_aws, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] == "BLOCK_PIN_VIOLATION"
    assert work["collect_attempts"] == 1
    assert _snapshot(snapshot_aws)["failed_count"] == 1


def test_real_sdk_worker_absent_storage_is_not_read_failure(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    fake = RealShapeSubtensor(storage_values={"SubnetVolume": None})
    _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "COLLECTED"
    volume_calls = [c[1] for c in fake.calls if c[0] == "query"
                    and c[1]["storage_function"] == "SubnetVolume"]
    assert volume_calls
    assert volume_calls[0]["block_hash"] == fac.BLOCK_HASH


def test_netuid0_v2_runtime_call_missing_returns_terminal(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws, root_sparse=True)
    fake = RealShapeSubtensor()
    fake.weights_v2[0] = None
    _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=0)
    work = _work(snapshot_aws, 0)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_code"] in ("EMISSION_WEIGHTS_MISSING", "PROTOCOL_BURN_MISSING")


# ---------------------------------------------------------------------------
# Real RPC shape: NetworksAdded keys + Timestamp.Now
# ---------------------------------------------------------------------------


PIN_HASH = "0x" + "cd" * 32
PIN_NUMBER = 100
TIMESTAMP_MS = 1_798_329_600_000  # 2026-12-27T00:00:00Z


class RealPinRpc:
    def __init__(self, *, timestamp_ms=TIMESTAMP_MS, active_netuids=(1, 2),
                 spec_version=602):
        self.timestamp_ms = timestamp_ms
        self.active_netuids = list(active_netuids)
        self.spec_version = spec_version
        self.calls = []

    def get_finalized_head(self):
        self.calls.append({"method": "get_finalized_head", "params": None,
                           "block_hash": None})
        return PIN_HASH

    def get_header(self, block_hash=None, block=None):
        self.calls.append({"method": "get_header",
                           "params": [block_hash or block],
                           "block_hash": block_hash or block})
        # Real Finney header shape without timestamp/spec version.
        return {"number": PIN_NUMBER, "hash": PIN_HASH}

    def get_runtime_version(self, block_hash=None, block=None):
        self.calls.append({"method": "get_runtime_version",
                           "params": [block_hash or block],
                           "block_hash": block_hash or block})
        return {"specVersion": self.spec_version}

    def call(self, method, params=None, block_hash=None):
        from src.snapshot.protocol import storage_key
        self.calls.append({"method": method, "params": params,
                           "block_hash": block_hash})
        if method == "state_getStorage":
            assert params[0] == storage_key("Timestamp", "Now")
            assert params[1] == PIN_HASH
            return "0x" + int(self.timestamp_ms).to_bytes(8, "little").hex()
        if method == "state_getKeysPaged":
            prefix = storage_key("SubtensorModule", "NetworksAdded")
            assert params[0] == prefix
            assert params[1] == 1000
            assert params[3] == PIN_HASH
            return ["0x" + (bytes.fromhex(prefix[2:]) +
                            struct.pack("<H", n)).hex()
                    for n in self.active_netuids]
        raise AssertionError(f"unexpected rpc {method}")


def test_real_rpc_active_netuids_from_networks_added_state_get_keys_paged(snapshot_aws, monkeypatch):
    from src.snapshot.pin import JsonRpcClient, active_netuids_at, BlockPin
    from src.snapshot.protocol import storage_key
    client = JsonRpcClient("mock://")
    calls = []
    prefix = storage_key("SubtensorModule", "NetworksAdded")
    keys = ["0x" + (bytes.fromhex(prefix[2:]) + struct.pack("<H", n)).hex()
            for n in (2, 0, 1)]

    def fake_call(method, params=None, block_hash=None):
        calls.append((method, params, block_hash))
        assert method == "state_getKeysPaged"
        return keys

    monkeypatch.setattr(client, "call", fake_call)
    assert client.get_all_subnets_netuid(block_hash=PIN_HASH) == [0, 1, 2]
    assert calls[0][0] == "state_getKeysPaged"
    assert calls[0][1] == [prefix, 1000, None, PIN_HASH]
    assert calls[0][2] == PIN_HASH
    pin = BlockPin(PIN_NUMBER, PIN_HASH,
                   "2026-12-27T00:00:00+00:00", 602)
    fake_rpc = RealPinRpc(active_netuids=(1, 2))
    assert active_netuids_at(pin, fake_rpc) == [0, 1, 2]


def test_real_rpc_timestamp_now_u64_ms_at_pinned_hash(snapshot_aws, monkeypatch):
    from src.snapshot.pin import JsonRpcClient
    from src.snapshot.protocol import storage_key
    client = JsonRpcClient("mock://")
    calls = []

    def fake_call(method, params=None, block_hash=None):
        calls.append((method, params, block_hash))
        if method == "state_getStorage":
            return "0x" + int(TIMESTAMP_MS).to_bytes(8, "little").hex()
        raise AssertionError(method)

    monkeypatch.setattr(client, "call", fake_call)
    assert client.get_block_timestamp(block_hash=PIN_HASH) == TIMESTAMP_MS
    assert calls[0][0] == "state_getStorage"
    assert calls[0][1] == [storage_key("Timestamp", "Now"), PIN_HASH]
    assert calls[0][2] == PIN_HASH


def test_controller_pin_uses_timestamp_now_and_runtime_fallback(snapshot_aws):
    from src.snapshot import controller
    rpc = RealPinRpc()
    pin = controller._pin_block(rpc)
    assert pin.number == PIN_NUMBER
    assert pin.hash == PIN_HASH
    assert pin.spec_version == 602
    assert pin.timestamp == datetime.fromtimestamp(
        TIMESTAMP_MS / 1000.0, tz=timezone.utc).isoformat()
    storage_calls = [c for c in rpc.calls if c["method"] == "state_getStorage"]
    assert storage_calls
    assert storage_calls[0]["params"][1] == PIN_HASH
    assert any(c["method"] == "get_runtime_version" for c in rpc.calls)


def test_controller_open_uses_real_pin_shapes_for_expected_set_and_timestamp(snapshot_aws):
    from src.snapshot import controller
    from src.snapshot.ledger import SnapshotLedger
    from src.config import get_config
    from src.snapshot import ids
    app = get_config()
    ledger = SnapshotLedger(app)
    config = ledger.get_config()
    dt = datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc)
    cycle_key = ids.cycle_key(dt)
    cycle_date = ids.cycle_date(cycle_key)
    rpc = RealPinRpc()
    snapshot_id, created = controller._open_for_tick(
        ledger, app, config, dt, cycle_key, cycle_date, dt.timestamp(), rpc)
    assert created and snapshot_id
    snap = ledger.get_snapshot(snapshot_id)
    assert snap["expected_netuids"] == [0, 1, 2]
    assert snap["block_number"] == PIN_NUMBER
    assert snap["block_hash"] == PIN_HASH
    assert snap["spec_version"] == 602
    assert snap["block_timestamp"] == datetime.fromtimestamp(
        TIMESTAMP_MS / 1000.0, tz=timezone.utc).isoformat()
    keys_call = next(c for c in rpc.calls if c["method"] == "state_getKeysPaged")
    assert keys_call["params"][3] == PIN_HASH
    assert keys_call["params"][0].startswith("0x")
    storage_call = next(c for c in rpc.calls if c["method"] == "state_getStorage")
    assert storage_call["params"][1] == PIN_HASH


def test_controller_timestamp_now_drives_snapshot_age_and_liveness(snapshot_aws):
    from src.snapshot import controller, liveness, ids
    from src.snapshot.ledger import SnapshotLedger
    from src.config import get_config
    app = get_config()
    ledger = SnapshotLedger(app)
    config = ledger.get_config()
    old_ms = int((datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)).timestamp() * 1000)
    dt = datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc)
    cycle_key = ids.cycle_key(dt)
    rpc = RealPinRpc(timestamp_ms=old_ms)
    snapshot_id, _ = controller._open_for_tick(
        ledger, app, config, dt, cycle_key, ids.cycle_date(cycle_key),
        dt.timestamp(), rpc)
    fac.put_item(snapshot_aws.table, {
        "PK": "SNAPSHOT_POINTER", "SK": "CURRENT",
        "snapshot_id": snapshot_id, "cycle_key": cycle_key,
        "publication_seq": ids.publication_seq(cycle_key),
        "block_number": PIN_NUMBER, "block_hash": PIN_HASH,
        "published_at": dt.isoformat(), "publication_sha256": "0" * 64})
    findings = liveness.compute_findings(
        ledger, config, now=datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc))
    assert any(f["code"] == "current_snapshot_stale" for f in findings)


# ---------------------------------------------------------------------------
# Shadow wiring through controller entry points
# ---------------------------------------------------------------------------


def test_controller_advance_shadow_complete_invokes_shadow_evidence(snapshot_aws, monkeypatch):
    from src.snapshot import controller, shadow
    fac.put_config(snapshot_aws.table, "shadow")
    fac.make_ready_all_succeeded(
        snapshot_aws.table, snapshot_aws.s3, kind="shadow", mode="shadow",
        netuids=(0, 1, 24, 35, 44, 62, 109))
    calls = {"dry": [], "compare": []}
    monkeypatch.setattr(shadow, "run_publication_dry_run",
                        lambda *a, **k: calls["dry"].append((a, k)) or {"status": "complete"})
    monkeypatch.setattr(shadow, "run_comparison",
                        lambda *a, **k: calls["compare"].append((a, k)) or {"status": "baseline_waiting"})
    result = controller.advance(fac.SNAPSHOT_ID, fac.NOW_EPOCH,
                                rpc=fac.FakeProtocolRpc())
    assert _snapshot(snapshot_aws)["state"] == "SHADOW_COMPLETE"
    assert calls["dry"] and calls["compare"]
    latest = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_SHADOW", "SK": "LATEST"}).get("Item")
    assert latest is not None
    assert latest["snapshot_id"] == fac.SNAPSHOT_ID
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item") is None
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item") is None
    assert snapshot_aws.s3.list_objects_v2(
        Bucket=fac.SITE_BUCKET).get("Contents", []) == []


def test_controller_run_tick_shadow_waits_for_baseline_then_writes_evidence(snapshot_aws, monkeypatch):
    from src.snapshot import controller, ids
    fac.put_config(snapshot_aws.table, "shadow")
    cohort = (0, 1, 24, 35, 44, 62, 109)
    fac.make_ready_all_succeeded(
        snapshot_aws.table, snapshot_aws.s3, kind="shadow", mode="shadow",
        state="SHADOW_COMPLETE", netuids=cohort)
    at = datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc)
    controller.run_tick(at, rpc=fac.FakeProtocolRpc())
    latest = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_SHADOW", "SK": "LATEST"}).get("Item")
    assert latest and latest["snapshot_id"] == fac.SNAPSHOT_ID
    keys = [o["Key"] for o in snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET).get("Contents", [])]
    assert any(k.startswith(f"snapshots/{fac.SNAPSHOT_ID}/shadow_publication/")
               for k in keys)
    comparison_key = f"snapshots/{fac.SNAPSHOT_ID}/shadow_comparison.json"
    assert comparison_key not in keys
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item") is None
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"}).get("Item") is None
    assert snapshot_aws.s3.list_objects_v2(
        Bucket=fac.SITE_BUCKET).get("Contents", []) == []
    # Legacy baseline now exists; the next tick writes the comparison.
    for netuid in cohort:
        snapshot_aws.s3.put_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"derived/metrics/{fac.CYCLE_DATE}/{netuid}.json",
            Body=json.dumps(fac.derived_metrics(netuid)).encode())
    controller.run_tick(at, rpc=fac.FakeProtocolRpc())
    comparison = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=comparison_key)["Body"].read())
    assert comparison["baseline_status"] == "ready"
    assert comparison["snapshot_id"] == fac.SNAPSHOT_ID
    assert "ranking_comparison" in comparison
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item") is None
    assert snapshot_aws.s3.list_objects_v2(
        Bucket=fac.SITE_BUCKET).get("Contents", []) == []


def test_shadow_publication_dry_run_does_not_consume_finalizer_budget(snapshot_aws):
    from src.snapshot import controller
    fac.put_config(snapshot_aws.table, "shadow")
    fac.make_ready_all_succeeded(
        snapshot_aws.table, snapshot_aws.s3, kind="shadow", mode="shadow",
        state="SHADOW_COMPLETE", netuids=(0, 1, 24, 35, 44, 62, 109))
    controller.run_tick(datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc),
                        rpc=fac.FakeProtocolRpc())
    budgets = [i for i in snapshot_aws.table.scan()["Items"]
               if i["PK"].startswith("BUDGET#")]
    assert not any(i["SK"] == "finalizer" for i in budgets)
    assert not snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item")


# ---------------------------------------------------------------------------
# Publication completeness, HTML, CloudFront, S12 pointer guard
# ---------------------------------------------------------------------------


def _record_invalidations(monkeypatch, snapshot_id=fac.SNAPSHOT_ID):
    from unittest.mock import patch
    import boto3
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    observations = []

    def wrapper(self, operation_name, api_params):
        if operation_name == "CreateInvalidation":
            dynamodb = boto3.client("dynamodb", region_name="us-east-1")
            response = original(dynamodb, "GetItem", {
                "TableName": fac.TABLE_NAME,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": "META"}},
            })
            observations.append({
                "params": copy.deepcopy(api_params),
                "state": response.get("Item", {}).get("state", {}).get("S"),
            })
        return original(self, operation_name, api_params)

    return patch.object(BaseClient, "_make_api_call", wrapper), observations


def test_publication_uploads_four_html_pages_full_llms_and_one_invalidation_after_published(
        snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_publication import _seed_validated, _publish
    monkeypatch.setenv("CLOUDFRONT_DISTRIBUTION_ID", "E123TEST")
    _seed_validated(snapshot_aws, monkeypatch)
    patcher, observations = _record_invalidations(monkeypatch)
    with patcher:
        _publish(monkeypatch)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"
    for name in ("index.html", "rankings.html", "briefing.html", "strategy.html"):
        obj = snapshot_aws.s3.get_object(Bucket=fac.SITE_BUCKET, Key=name)
        assert obj["Body"].read().decode().strip()
        assert obj["ContentType"] == "text/html"
    llms = snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="llms.txt")["Body"].read().decode()
    for line in ("# TAO Mining Intelligence",
                 "> Bittensor subnet mining/validating metrics.",
                 "- /data/rankings.json", "- /data/briefing.json",
                 "- /data/metadata.json", "- /index.html",
                 "- /rankings.html", "- /briefing.html"):
        assert line in llms
    assert len(observations) == 1
    assert observations[0]["state"] == "PUBLISHED"
    params = observations[0]["params"]
    assert params["InvalidationBatch"]["Paths"] == {
        "Quantity": 1, "Items": ["/*"]}


def test_publication_has_no_invalidation_before_pointer_commit(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_publication import (
        _seed_validated, _publish, _crash_on, _is_pointer_update)
    monkeypatch.setenv("CLOUDFRONT_DISTRIBUTION_ID", "E123TEST")
    _seed_validated(snapshot_aws, monkeypatch)
    patcher, observations = _record_invalidations(monkeypatch)
    with patcher:
        with _crash_on(lambda op, p, log: _is_pointer_update(op, p)):
            with pytest.raises(Exception):
                _publish(monkeypatch)
    assert observations == []


def test_publication_s12_pointer_guard_race_supersedes_and_heals_stable_views(snapshot_aws, monkeypatch):
    from unittest.mock import patch
    from botocore.client import BaseClient
    from boto3.dynamodb.types import TypeSerializer
    from tests.unit.test_snapshot_publication import _seed_validated, _publish
    _seed_validated(snapshot_aws, monkeypatch)
    winner_id = "snap-20261227T01Z-b101"
    winner_hash = "0x" + "b1" * 32
    fac.put_item(snapshot_aws.table, fac.make_snapshot_record(
        snapshot_id=winner_id, cycle_key="20261227T01Z", cycle_date="2026-12-27",
        state="PUBLISHED", block_number=101, block_hash=winner_hash,
        protocol_sha256="b" * 64))
    winner_files = {
        "rankings.json": b'[{"netuid":999,"winner":"B"}]',
        "staking_rankings.json": b'{"winner":"B-staking"}',
        "briefing.json": b'{"winner":"B-briefing"}',
        "metadata.json": b'{"winner":"B-metadata"}',
    }
    for name, body in winner_files.items():
        snapshot_aws.s3.put_object(
            Bucket=fac.DATA_BUCKET,
            Key=f"snapshots/{winner_id}/publication/{name}", Body=body,
            ContentType="application/json")
    pointer_b = {
        "PK": "SNAPSHOT_POINTER", "SK": "CURRENT", "snapshot_id": winner_id,
        "cycle_key": "20261227T01Z", "publication_seq": 2026122701,
        "block_number": 101, "block_hash": winner_hash,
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
                item = {k: serializer.serialize(v) for k, v in pointer_b.items()}
                original(self, "PutItem", {"TableName": fac.TABLE_NAME,
                                           "Item": item})
        return original(self, operation_name, api_params)

    with patch.object(BaseClient, "_make_api_call", wrapper):
        result = _publish(monkeypatch)
    assert state["flipped"] is True
    assert _snapshot(snapshot_aws, fac.SNAPSHOT_ID)["state"] == "SUPERSEDED"
    pointer = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"]
    assert pointer["snapshot_id"] == winner_id
    healed = snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/rankings.json")["Body"].read()
    assert healed == winner_files["rankings.json"]
    assert snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/metadata.json")["Body"].read() == \
        winner_files["metadata.json"]


def _seed_rankings_mismatch_snapshot(aws):
    from src.snapshot import ids
    record, works, payload = fac.seed_ready_snapshot(
        aws.table, aws.s3, state="VALIDATED", netuids=(0, 1, 2))
    results = []
    for netuid in (0, 1, 2):
        doc = fac.derived_metrics(netuid, snapshot_id=fac.SNAPSHOT_ID)
        if netuid == 2:
            doc["data"]["incentive_burn"] = None
            doc["data"]["incentive_burn_status"] = "missing"
        key, sha, _ = fac.seed_derived(aws.s3, fac.SNAPSHOT_ID, netuid, doc)
        results.append({"netuid": netuid, "state": "succeeded",
                        "collect_attempts": 1, "process_attempts": 1,
                        "quality": "ok", "quality_flags": [],
                        "derived_key": key, "derived_sha256": sha,
                        "source_block_number": fac.BLOCK_NUMBER})
    manifest = fac.manifest_payload(results=results)
    manifest_bytes = json.dumps(manifest, sort_keys=True,
                                separators=(",", ":")).encode()
    aws.s3.put_object(Bucket=fac.DATA_BUCKET,
                      Key=ids.manifest_key(fac.SNAPSHOT_ID),
                      Body=manifest_bytes)
    record["manifest_sha256"] = fac.sha256_hex(manifest_bytes)
    record["manifest_key"] = ids.manifest_key(fac.SNAPSHOT_ID)
    record["sealed_at"] = fac.SNAPSHOT_CREATED_AT
    record["validation_status"] = "passed"
    record["succeeded_count"] = 3
    record["state"] = "VALIDATED"
    fac.put_item(aws.table, record)
    fac.put_item(aws.table, {
        "PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST",
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "validated_at": fac.SNAPSHOT_CREATED_AT})
    return record


def test_publication_rejects_ranking_rows_mismatch_before_pointer_flip(snapshot_aws, monkeypatch):
    _seed_rankings_mismatch_snapshot(snapshot_aws)
    from src.snapshot import publication
    result = publication.publish_snapshot(fac.SNAPSHOT_ID, now=fac.NOW_EPOCH)
    assert result["status"] == "invalid"
    assert result["reason"] == "ranking_rows_mismatch"
    assert _snapshot(snapshot_aws)["state"] == "INVALID"
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item") is None
    assert not snapshot_aws.s3.list_objects_v2(
        Bucket=fac.DATA_BUCKET,
        Prefix=f"snapshots/{fac.SNAPSHOT_ID}/publication/").get("Contents", [])


def test_publication_missing_inputs_rebuilds_and_rewrites_sha(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_publication import (
        _seed_validated, _publish, _crash_on, _is_pointer_update)
    _seed_validated(snapshot_aws, monkeypatch)
    with _crash_on(lambda op, p, log: _is_pointer_update(op, p)):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    snap = _snapshot(snapshot_aws)
    inputs_key = f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json"
    stored_sha = snap["publication_inputs_sha256"]
    body = snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=inputs_key)["Body"].read()
    assert fac.sha256_hex(body) == stored_sha
    snapshot_aws.s3.delete_object(Bucket=fac.DATA_BUCKET, Key=inputs_key)
    _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert _snapshot(snapshot_aws)["state"] == "PUBLISHED"
    rebuilt = snapshot_aws.s3.get_object(
        Bucket=fac.DATA_BUCKET, Key=inputs_key)["Body"].read()
    assert fac.sha256_hex(rebuilt) == stored_sha
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"][
        "snapshot_id"] == fac.SNAPSHOT_ID


def test_publication_missing_inputs_sha_mismatch_invalidates_without_pointer(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_publication import (
        _seed_validated, _publish, _crash_on, _is_pointer_update)
    _seed_validated(snapshot_aws, monkeypatch)
    with _crash_on(lambda op, p, log: _is_pointer_update(op, p)):
        with pytest.raises(Exception):
            _publish(monkeypatch)
    snap = _snapshot(snapshot_aws)
    inputs_key = f"snapshots/{fac.SNAPSHOT_ID}/publication_inputs.json"
    snap["publication_inputs_sha256"] = "0" * 64
    fac.put_item(snapshot_aws.table, snap)
    snapshot_aws.s3.delete_object(Bucket=fac.DATA_BUCKET, Key=inputs_key)
    result = _publish(monkeypatch, now=fac.NOW_EPOCH + 130)
    assert result["status"] == "invalid"
    assert result["reason"] == "publication_inputs_sha_mismatch"
    assert _snapshot(snapshot_aws)["state"] == "INVALID"
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item") is None


# ---------------------------------------------------------------------------
# Processor history writes: on vs shadow vs legacy off
# ---------------------------------------------------------------------------


def _record_puts(monkeypatch):
    from unittest.mock import patch
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    puts = []

    def wrapper(self, operation_name, api_params):
        if operation_name == "PutItem":
            puts.append(copy.deepcopy(api_params.get("Item", {})))
        return original(self, operation_name, api_params)

    return patch.object(BaseClient, "_make_api_call", wrapper), puts


def _attr_value(value):
    if isinstance(value, dict):
        return value.get("S", value.get("N"))
    return value


def test_processor_on_snapshot_writes_daily_history_once(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_processor_branch import (
        _seed_ready, _process_event, _run_processor)
    _seed_ready(snapshot_aws)
    patcher, puts = _record_puts(monkeypatch)
    with patcher:
        _run_processor(snapshot_aws, _process_event(snapshot_aws))
        _run_processor(snapshot_aws, _process_event(snapshot_aws))
    assert _work(snapshot_aws, 1)["state"] == "SUCCEEDED"
    stake = [p for p in puts if isinstance(p, dict)
             and _attr_value(p.get("PK")) == "STAKE_HISTORY#1"]
    emission = [p for p in puts if isinstance(p, dict)
                and _attr_value(p.get("PK")) == "EMISSION_HISTORY#1"]
    assert len(stake) == 1
    assert len(emission) == 1
    item = snapshot_aws.table.get_item(
        Key={"PK": "STAKE_HISTORY#1", "SK": fac.CYCLE_DATE}).get("Item")
    assert item is not None


def test_processor_shadow_snapshot_writes_no_daily_history(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_processor_branch import (
        _seed_ready, _process_event, _run_processor)
    fac.put_config(snapshot_aws.table, "shadow")
    _seed_ready(snapshot_aws, kind="shadow", mode="shadow")
    _run_processor(snapshot_aws, _process_event(snapshot_aws))
    assert _work(snapshot_aws, 1)["state"] == "SUCCEEDED"
    assert snapshot_aws.table.get_item(
        Key={"PK": "STAKE_HISTORY#1", "SK": fac.CYCLE_DATE}).get("Item") is None
    assert snapshot_aws.table.get_item(
        Key={"PK": "EMISSION_HISTORY#1", "SK": fac.CYCLE_DATE}).get("Item") is None


def test_processor_legacy_off_history_writes_unchanged(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_processor_branch import (
        _seed_legacy_raw, _run_processor)
    fac.put_config(snapshot_aws.table, "off")
    _seed_legacy_raw(snapshot_aws)
    from src.processor import handler
    monkeypatch.setattr(handler, "_schedule_next_collection",
                        lambda *a, **k: True, raising=False)
    event = fac.sqs_event(
        snapshot_aws.sqs, snapshot_aws.queue_urls["tao-process-subnet"],
        json.dumps({"netuid": 1, "date": fac.CYCLE_DATE,
                    "cycle_id": fac.CYCLE_DATE, "trace_id": "legacy"}))
    result = _run_processor(snapshot_aws, event)
    assert result.get("status") == "complete"
    assert snapshot_aws.table.get_item(
        Key={"PK": "STAKE_HISTORY#1", "SK": fac.CYCLE_DATE}).get("Item") is not None
    assert snapshot_aws.table.get_item(
        Key={"PK": "EMISSION_HISTORY#1", "SK": fac.CYCLE_DATE}).get("Item") is not None


# ---------------------------------------------------------------------------
# Status at sealing + Discovery refresh
# ---------------------------------------------------------------------------


def test_sealing_non_shadow_writes_status_and_latest_attempt(snapshot_aws, monkeypatch):
    from src.snapshot import controller
    fac.make_ready_all_succeeded(snapshot_aws.table, snapshot_aws.s3,
                                 netuids=(0, 1, 2))
    controller.advance(fac.SNAPSHOT_ID, fac.NOW_EPOCH, rpc=fac.FakeProtocolRpc())
    assert _snapshot(snapshot_aws)["state"] == "VALIDATED"
    status = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json")["Body"].read())
    assert status["latest_attempt"]["snapshot_id"] == fac.SNAPSHOT_ID
    assert status["latest_attempt"]["state"] == "VALIDATED"
    assert status["latest_attempt"]["attempt_kind"] == "full"
    assert status["latest_attempt"]["missing"] == []
    attempt = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CONTROL", "SK": "LATEST_ATTEMPT"}).get("Item")
    assert attempt is not None
    assert attempt["snapshot_id"] == fac.SNAPSHOT_ID
    assert attempt["state"] == "VALIDATED"


def test_sealing_partial_writes_status_with_missing_netuids(snapshot_aws, monkeypatch):
    from src.snapshot import controller
    record, works, payload = fac.seed_ready_snapshot(
        snapshot_aws.table, snapshot_aws.s3, state="AWAITING_WORKERS",
        netuids=(0, 1, 2))
    record["deadline_at"] = fac.DEADLINE_AT
    fac.put_item(snapshot_aws.table, record)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 0, "SUCCEEDED", collect_attempts=1,
        process_attempts=1, derived_sha256="a" * 64, raw_sha256="a" * 64,
        source_block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH))
    controller.advance(fac.SNAPSHOT_ID, fac.DEADLINE_AT + 1,
                       rpc=fac.FakeProtocolRpc())
    snap = _snapshot(snapshot_aws)
    assert snap["state"] == "PARTIAL"
    status = json.loads(snapshot_aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json")["Body"].read())
    attempt = status["latest_attempt"]
    assert attempt["snapshot_id"] == fac.SNAPSHOT_ID
    assert attempt["state"] == "PARTIAL"
    missing = {int(m["netuid"]) for m in attempt["missing"]}
    assert {1, 2} <= missing
    assert all(m.get("reason_code") == "deadline_exceeded"
               for m in attempt["missing"] if int(m["netuid"]) in (1, 2))
    stored = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_CONTROL", "SK": "LATEST_ATTEMPT"}).get("Item")
    assert stored["snapshot_id"] == fac.SNAPSHOT_ID
    assert stored["state"] == "PARTIAL"


def _liveness_app():
    from src.config import get_config
    from src.snapshot.ledger import SnapshotLedger
    app = get_config()
    return app, SnapshotLedger(app), SnapshotLedger(app).get_config()


def _status_file(aws):
    return json.loads(aws.s3.get_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json")["Body"].read())


def test_discovery_refresh_rebuilds_latest_attempt_when_absent(snapshot_aws):
    from src.snapshot import liveness
    app, ledger, config = _liveness_app()
    ledger.set_latest_attempt({
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "state": "PARTIAL", "attempt_kind": "full",
        "expected": 3, "succeeded": 2,
        "missing": [{"netuid": 2, "reason_code": "deadline_exceeded"}],
        "sealed_at": fac.SNAPSHOT_CREATED_AT, "validation_findings_count": 1})
    snapshot_aws.s3.put_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json",
        Body=json.dumps({
            "schema_version": "snapshot-status/1.0.0",
            "checked_at": fac.SNAPSHOT_CREATED_AT,
            "current": {"snapshot_id": fac.SNAPSHOT_ID,
                        "block_timestamp": fac.BLOCK_TIMESTAMP},
            "latest_attempt": {},
        }).encode())
    liveness.refresh_snapshot_status(app, ledger, config,
                                     now=datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc))
    status = _status_file(snapshot_aws)
    assert status["latest_attempt"]["snapshot_id"] == fac.SNAPSHOT_ID
    assert status["latest_attempt"]["state"] == "PARTIAL"


def test_discovery_refresh_replaces_stale_latest_attempt(snapshot_aws):
    from src.snapshot import liveness
    app, ledger, config = _liveness_app()
    ledger.set_latest_attempt({
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "state": "INVALID", "attempt_kind": "full",
        "expected": 3, "succeeded": 3, "missing": [],
        "sealed_at": fac.SNAPSHOT_CREATED_AT, "validation_findings_count": 2})
    snapshot_aws.s3.put_object(
        Bucket=fac.SITE_BUCKET, Key="data/snapshot_status.json",
        Body=json.dumps({
            "schema_version": "snapshot-status/1.0.0",
            "checked_at": fac.SNAPSHOT_CREATED_AT,
            "current": {},
            "latest_attempt": {"snapshot_id": "snap-old",
                               "cycle_key": "20261220T00Z",
                               "state": "PARTIAL"},
        }).encode())
    liveness.refresh_snapshot_status(app, ledger, config,
                                     now=datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc))
    status = _status_file(snapshot_aws)
    assert status["latest_attempt"]["snapshot_id"] == fac.SNAPSHOT_ID
    assert status["latest_attempt"]["cycle_key"] == fac.CYCLE_KEY


def test_discovery_refresh_rebuilds_status_file_when_absent(snapshot_aws):
    from src.snapshot import liveness
    app, ledger, config = _liveness_app()
    ledger.set_latest_attempt({
        "snapshot_id": fac.SNAPSHOT_ID, "cycle_key": fac.CYCLE_KEY,
        "state": "VALIDATED", "attempt_kind": "full",
        "expected": 3, "succeeded": 3, "missing": [],
        "sealed_at": fac.SNAPSHOT_CREATED_AT, "validation_findings_count": 0})
    liveness.refresh_snapshot_status(app, ledger, config,
                                     now=datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc))
    status = _status_file(snapshot_aws)
    assert status["latest_attempt"]["snapshot_id"] == fac.SNAPSHOT_ID
    assert status["checked_at"] == datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Strict fail-closed config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("item", [
    {},
    {"mode": 1},
    {"mode": None},
    {"mode": ["on"]},
    {"mode": "enabled"},
    {"mode": "on", "force_legacy_reseed": "false"},
    {"mode": "on", "force_legacy_reseed": "true"},
    {"mode": "on", "deadline_minutes": "300"},
    {"mode": "on", "deadline_minutes": True},
    {"mode": "on", "deadline_minutes": 1.5},
    {"mode": "on", "max_staleness_hours": "26"},
    {"mode": "on", "on_since": 123},
    {"mode": "on", "shadow_netuids": "0,1"},
    {"mode": "on", "shadow_netuids": [1, "2"]},
    {"mode": "on", "shadow_netuids": [True]},
])
def test_config_rejects_missing_and_malformed_values(item):
    from src.snapshot.config import config_from_item, SnapshotConfigError
    with pytest.raises(SnapshotConfigError):
        config_from_item(item)


def test_production_shaped_table_without_markers_fails_closed(snapshot_aws, monkeypatch):
    from src.snapshot import config
    for key in ("TAO_COLLECTION_QUEUE_URL", "TAO_COLLECTION_DLQ_URL",
                "COLLECTION_QUEUE_URL", "COLLECTION_DLQ_URL",
                "SNAPSHOT_SPINE_CONFIG_REQUIRED"):
        monkeypatch.delenv(key, raising=False)
    snapshot_aws.table.delete_item(Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})
    with pytest.raises(config.SnapshotConfigError):
        config.load_snapshot_config(table_name="tao-pipeline")


def test_legacy_non_production_fallback_only_without_markers(snapshot_aws, monkeypatch):
    import boto3
    from src.snapshot import config
    for key in ("TAO_COLLECTION_QUEUE_URL", "TAO_COLLECTION_DLQ_URL",
                "COLLECTION_QUEUE_URL", "COLLECTION_DLQ_URL",
                "SNAPSHOT_SPINE_CONFIG_REQUIRED"):
        monkeypatch.delenv(key, raising=False)
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    dynamodb.create_table(
        TableName="tao-pipeline-test",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"},
                   {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                              {"AttributeName": "SK", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST")
    assert config.load_snapshot_config(table_name="tao-pipeline-test").mode == "off"
    monkeypatch.setenv("TAO_COLLECTION_QUEUE_URL",
                       "https://sqs.us-east-1.amazonaws.com/123456789012/tao-collection")
    with pytest.raises(config.SnapshotConfigError):
        config.load_snapshot_config(table_name="tao-pipeline-test")


# ---------------------------------------------------------------------------
# DLQ / redrive standard shape
# ---------------------------------------------------------------------------


def test_worker_dlq_repair_body_matches_standard_snapshot_subnet_dlq_shape(snapshot_aws, monkeypatch):
    fac.seed_ready_snapshot(snapshot_aws.table, snapshot_aws.s3)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "DEAD_LETTERED", collect_attempts=3,
        failure_code="BLOCK_UNAVAILABLE", failure_source="worker",
        dlq_sent=False, dispatch_count=1,
        source_block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH))
    fake = RealShapeSubtensor()
    result = _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    assert result["status"] == "dlq_repaired"
    messages = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection-dlq"])
    assert len(messages) == 1
    body = json.loads(messages[0]["Body"])
    assert body == {
        "v": 1, "kind": "snapshot_subnet_dlq",
        "snapshot_id": fac.SNAPSHOT_ID, "netuid": 1,
        "error_code": "BLOCK_UNAVAILABLE", "collect_attempts": 3}
    attrs = messages[0]["MessageAttributes"]
    assert attrs["snapshot_id"]["DataType"] == "String"
    assert attrs["snapshot_id"]["StringValue"] == fac.SNAPSHOT_ID
    assert attrs["netuid"]["DataType"] == "Number"
    assert attrs["netuid"]["StringValue"] == "1"
    assert attrs["error_code"]["DataType"] == "String"
    assert attrs["error_code"]["StringValue"] == "BLOCK_UNAVAILABLE"
    assert attrs["collect_attempts"]["DataType"] == "Number"
    assert attrs["collect_attempts"]["StringValue"] == "3"
    assert _work(snapshot_aws, 1)["dlq_sent"] is True


def test_worker_terminal_failure_dlq_body_matches_standard_shape(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    fake = RealShapeSubtensor(metagraph_block_delta=1)
    _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    assert _work(snapshot_aws, 1)["state"] == "DEAD_LETTERED"
    messages = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-collection-dlq"])
    assert len(messages) == 1
    body = json.loads(messages[0]["Body"])
    assert body["v"] == 1
    assert body["kind"] == "snapshot_subnet_dlq"
    assert body["snapshot_id"] == fac.SNAPSHOT_ID
    assert body["netuid"] == 1
    assert body["error_code"] == "BLOCK_PIN_VIOLATION"
    assert body["collect_attempts"] == 1
    assert messages[0]["MessageAttributes"]["collect_attempts"]["StringValue"] == "1"
    assert "attempts" not in messages[0]["MessageAttributes"]


def test_worker_retry_redrive_body_is_standard_work_message(snapshot_aws, monkeypatch):
    _seed_no_raw(snapshot_aws)
    fake = RealShapeSubtensor(storage_raises={"Burn": RuntimeError("rpc timeout")})
    from unittest.mock import patch
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    sent = []

    def recording(self, operation_name, api_params):
        if operation_name == "SendMessage":
            sent.append(copy.deepcopy(api_params))
        return original(self, operation_name, api_params)

    with patch.object(BaseClient, "_make_api_call", recording):
        _run_worker_real(snapshot_aws, monkeypatch, fake, netuid=1)
    matching = [p for p in sent
                if p.get("QueueUrl") == snapshot_aws.queue_urls["tao-collection"]]
    assert len(matching) == 1
    body = json.loads(matching[0]["MessageBody"])
    assert body == {"v": 1, "kind": "snapshot_subnet_work",
                    "snapshot_id": fac.SNAPSHOT_ID, "netuid": 1}
    assert int(matching[0].get("DelaySeconds", 0)) == 60


def test_processor_dlq_repair_body_matches_standard_snapshot_subnet_dlq_shape(snapshot_aws, monkeypatch):
    from tests.unit.test_snapshot_processor_branch import (
        _seed_ready, _process_event, _run_processor)
    _seed_ready(snapshot_aws)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "DEAD_LETTERED", collect_attempts=1,
        process_attempts=3, failure_code="PROCESSING_ERROR",
        failure_source="processor", dlq_sent=False, dispatch_count=1,
        source_block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH))
    result = _run_processor(snapshot_aws, _process_event(snapshot_aws))
    assert result["status"] == "dlq_repaired"
    messages = _drain(snapshot_aws.sqs, snapshot_aws.queue_urls["tao-process-subnet-dlq"])
    assert len(messages) == 1
    body = json.loads(messages[0]["Body"])
    assert body == {
        "v": 1, "kind": "snapshot_subnet_dlq",
        "snapshot_id": fac.SNAPSHOT_ID, "netuid": 1,
        "error_code": "PROCESSING_ERROR", "process_attempts": 3}
    attrs = messages[0]["MessageAttributes"]
    assert attrs["process_attempts"]["DataType"] == "Number"
    assert attrs["process_attempts"]["StringValue"] == "3"
    assert "attempts" not in attrs
    assert _work(snapshot_aws, 1)["dlq_sent"] is True
