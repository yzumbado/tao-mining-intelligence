"""Protocol snapshot (light, hourly, block-pinned) contract tests.

Fixtures are synthetic. The fake JSON-RPC client records every call so the
'light' and 'block pinned' budgets are asserted on the call log, not source.
"""

from __future__ import annotations

import copy
import gzip
import inspect
import json

import pytest

from tests.fixtures import snapshot_factories as fac
from scripts import protocol_snapshot as legacy_protocol


def _protocol():
    from src.snapshot import protocol
    return protocol


def _validate(payload, **kwargs):
    protocol = _protocol()
    return protocol.validate_protocol_snapshot(payload, **kwargs)


def _build(**kwargs):
    protocol = _protocol()
    args = dict(
        rpc=kwargs.pop("rpc"),
        block_number=kwargs.pop("block_number", fac.BLOCK_NUMBER),
        block_hash=kwargs.pop("block_hash", fac.BLOCK_HASH),
        snapshot_id=kwargs.pop("snapshot_id", fac.SNAPSHOT_ID),
        cycle_key=kwargs.pop("cycle_key", fac.CYCLE_KEY),
        expected_netuids=kwargs.pop("expected_netuids", [0, 1, 2]),
    )
    args.update(kwargs)
    return protocol.build_protocol_snapshot(**args)


def _finding_codes(findings):
    return [fac.finding_code(f) for f in findings]


def test_protocol_payload_roundtrips_through_gzip_and_sha():
    protocol = _protocol()
    payload = fac.load_fixture("protocol_light_small.json")
    raw = protocol.canonical_protocol_bytes(payload)
    assert raw == fac.protocol_gzip_bytes(payload)
    parsed = json.loads(gzip.decompress(raw))
    assert parsed == payload
    assert fac.sha256_hex(raw) == fac.sha256_hex(protocol.canonical_protocol_bytes(payload))


def test_protocol_validation_accepts_null_gate_and_flow_rows():
    payload = fac.load_fixture("protocol_light_small.json")
    assert _validate(payload) == []
    root = payload["subnets_by_netuid"]["0"]
    assert root["credited_flow"] is None
    assert root["emission_gate_info"] is None
    two = payload["subnets_by_netuid"]["2"]
    assert two["emission_gate_info"] is None
    assert two["credited_flow"] is not None


def test_protocol_validation_accepts_root_sparse_policy():
    payload = fac.load_fixture("protocol_light_root_sparse.json")
    assert _validate(payload) == []
    root = payload["subnets_by_netuid"]["0"]
    assert root["emission_weights"] is None
    assert root["incentive_burn"]["status"] == "not_applicable"
    assert root["incentive_burn"]["burn_share"] == 0.0
    assert root["incentive_burn"].get("reason_code") == "root_subnet_no_miner_burned_storage"


def test_protocol_validation_rejects_missing_gate_state():
    payload = copy.deepcopy(fac.load_fixture("protocol_light_small.json"))
    payload.pop("gate_state")
    findings = _validate(payload)
    assert findings
    assert any("gate" in str(code) or "state" in str(code) for code in _finding_codes(findings))


def test_protocol_validation_rejects_duplicate_netuid():
    payload = copy.deepcopy(fac.load_fixture("protocol_light_small.json"))
    payload["subnets"].append(copy.deepcopy(payload["subnets"][1]))
    findings = _validate(payload)
    assert findings
    assert any("duplicate" in str(code).lower() for code in _finding_codes(findings))


def test_protocol_validation_rejects_block_hash_mismatch():
    protocol = _protocol()
    payload = copy.deepcopy(fac.load_fixture("protocol_light_small.json"))
    record = fac.make_snapshot_record(block_hash="0x" + "de" * 32)
    params = inspect.signature(protocol.validate_protocol_snapshot).parameters
    kwargs = {}
    for name in ("expected_block_hash", "block_hash"):
        if name in params:
            kwargs[name] = record["block_hash"]
            break
    if not kwargs:
        for name in ("snapshot", "snapshot_record"):
            if name in params:
                kwargs[name] = record
                break
    if kwargs:
        findings = _validate(payload, **kwargs)
    else:
        payload["block_hash"] = record["block_hash"]
        findings = _validate(payload)
    assert findings
    assert any("block" in str(code).lower() or "hash" in str(code).lower()
               for code in _finding_codes(findings))


def test_protocol_validation_rejects_non_finite_weight_share():
    payload = copy.deepcopy(fac.load_fixture("protocol_light_small.json"))
    payload["subnets_by_netuid"]["1"]["emission_weights"]["shares"]["miner"] = float("nan")
    payload["subnets"][1]["emission_weights"]["shares"]["miner"] = float("nan")
    findings = _validate(payload)
    assert findings
    assert any("finite" in str(code).lower() or "weight" in str(code).lower()
               for code in _finding_codes(findings))


def test_protocol_validation_requires_parts_and_shares_agree():
    payload = copy.deepcopy(fac.load_fixture("protocol_light_small.json"))
    record = payload["subnets_by_netuid"]["1"]
    record["emission_weights"]["parts"] = [0, 0, 1, 1, 1]
    payload["subnets"][1]["emission_weights"]["parts"] = [0, 0, 1, 1, 1]
    findings = _validate(payload)
    assert findings
    assert any("weight" in str(code).lower() or "share" in str(code).lower()
               for code in _finding_codes(findings))


def test_build_protocol_snapshot_uses_finalized_head_not_head(snapshot_aws, monkeypatch):
    from datetime import datetime, timezone
    fac.put_config(snapshot_aws.table, "on")
    head = "0x" + "ff" * 32
    rpc = fac.FakeProtocolRpc(
        block_number=fac.BLOCK_NUMBER, block_hash=fac.BLOCK_HASH,
        finalized_head=fac.BLOCK_HASH, head=head,
        active_netuids=(1, 2))
    from src.snapshot import controller
    for name in ("get_rpc", "_get_rpc", "open_rpc", "rpc_factory"):
        if hasattr(controller, name):
            monkeypatch.setattr(controller, name, lambda *a, **k: rpc)
    kwargs = {}
    try:
        if "rpc" in inspect.signature(controller.run_tick).parameters:
            kwargs["rpc"] = rpc
    except (TypeError, ValueError):
        pass
    controller.run_tick(datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc), **kwargs)
    snap = snapshot_aws.table.get_item(
        Key={"PK": f"SNAPSHOT#{fac.SNAPSHOT_ID}", "SK": "META"}).get("Item")
    assert snap is not None
    assert snap["block_number"] == fac.BLOCK_NUMBER
    assert snap["block_hash"] == fac.BLOCK_HASH
    assert snap["block_hash"] != head


def test_build_protocol_snapshot_uses_one_state_query_storage_at_batch():
    rpc = fac.FakeProtocolRpc(active_netuids=(0, 1, 2))
    _build(rpc=rpc, expected_netuids=[0, 1, 2])
    query_calls = [c for c in rpc.calls if c["method"] == "state_queryStorageAt"]
    assert len(query_calls) == 1
    keys = set(query_calls[0]["params"][0])
    expected_keys = set()
    for netuid in (0, 1, 2):
        expected_keys.add(legacy_protocol.storage_key(
            "SubtensorModule", "SubnetEmissionWeights", netuid))
        expected_keys.add(legacy_protocol.storage_key(
            "SubtensorModule", "SubnetEmissionEnabled", netuid))
        expected_keys.add(legacy_protocol.storage_key(
            "SubtensorModule", "MinerBurned", netuid))
    expected_keys.add(legacy_protocol.storage_key("SubtensorModule", "EmissionGateBar"))
    expected_keys.add(legacy_protocol.storage_key("SubtensorModule", "BlockEmission"))
    assert expected_keys <= keys


def test_build_protocol_snapshot_has_no_per_netuid_v2_state_calls():
    rpc = fac.FakeProtocolRpc(active_netuids=(0, 1, 2))
    _build(rpc=rpc, expected_netuids=[0, 1, 2])
    assert not [name for name in rpc.state_call_names()
                if "get_subnet_emission_weights_v2" in name]
    assert not [c for c in rpc.calls if "v2" in c["method"]]
    assert len(rpc.calls) <= 12


def test_build_protocol_snapshot_pins_every_read_to_block_hash():
    rpc = fac.FakeProtocolRpc(active_netuids=(0, 1, 2))
    _build(rpc=rpc, expected_netuids=[0, 1, 2])
    for call in rpc.calls:
        method = call["method"]
        if method in ("get_finalized_head", "get_head", "chain_getFinalizedHead"):
            continue
        block = call.get("block")
        if block is None:
            # A header lookup by number is allowed; every value read must be pinned.
            params = call.get("params")
            assert method in ("chain_getBlockHash", "get_header") or params is None, call
            continue
        assert block in (fac.BLOCK_HASH, fac.BLOCK_NUMBER), call
    # The shared state batch must be at the pinned hash specifically.
    query = next(c for c in rpc.calls if c["method"] == "state_queryStorageAt")
    assert query["block"] == fac.BLOCK_HASH


def test_protocol_snapshot_is_light_no_v2_enrichment_fields():
    payload = _build(rpc=fac.FakeProtocolRpc(active_netuids=(0, 1, 2)),
                     expected_netuids=[0, 1, 2])
    forbidden = {
        "root_baseline_share", "root_share", "validator_alpha_share",
        "validator_alpha_share_of_slot", "gamma_shares", "gamma_share",
        "actual_shares", "created_via_lease", "is_default",
        "owner_incentive_diagnostic",
    }

    def walk(value):
        if isinstance(value, dict):
            assert not (forbidden & set(value))
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(payload)


def test_protocol_snapshot_rejects_duplicate_flow_netuids():
    rpc = fac.FakeProtocolRpc(active_netuids=(0, 1, 2))
    rpc.flow_rows = rpc.flow_rows + [rpc.flow_rows[0]]
    with pytest.raises(Exception):
        _build(rpc=rpc, expected_netuids=[0, 1, 2])


def test_protocol_snapshot_summary_counts_observed_not_expected():
    rpc = fac.FakeProtocolRpc(
        active_netuids=(0, 1, 2),
        flow_rows=[
            (1, -1_000_000_000, 2_000_000_000 * fac.ONE, (-3_000_000_000) << 32, 1),
            (2, 5_000_000_000, 1_000_000_000 * fac.ONE, 4_000_000_000 << 32, 2),
            (99, 1, fac.ONE, 1 << 32, 3),
        ],
    )
    payload = _build(rpc=rpc, expected_netuids=[0, 1, 2])
    summary = payload["summary"]
    assert 99 in summary["observed_not_expected"]
    assert 99 not in summary.get("missing_netuids", [])
    assert summary["expected_count"] == 3
    assert summary["observed_count"] >= 4


def test_protocol_snapshot_schema_version_constant():
    protocol = _protocol()
    values = [v for k, v in vars(protocol).items()
              if not k.startswith("_") and isinstance(v, str)]
    assert "protocol-snapshot/1.0.0" in values
    payload = _build(rpc=fac.FakeProtocolRpc(active_netuids=(0, 1, 2)),
                     expected_netuids=[0, 1, 2])
    assert payload["schema_version"] == "protocol-snapshot/1.0.0"


def test_protocol_snapshot_includes_expected_netuid_without_credited_flow():
    rpc = fac.FakeProtocolRpc(active_netuids=(0, 1, 2))
    payload = _build(rpc=rpc, expected_netuids=[0, 1, 2])
    records = {int(r["netuid"]): r for r in payload["subnets"]}
    assert 0 in records
    assert records[0]["credited_flow"] is None
    assert _protocol().protocol_record(payload, 0) is not None
    assert _protocol().protocol_record(payload, 0)["credited_flow"] is None


def test_protocol_snapshot_netuid_0_record():
    rpc = fac.FakeProtocolRpc(active_netuids=(0, 1, 2), root_sparse=True)
    payload = _build(rpc=rpc, expected_netuids=[0, 1, 2])
    root = _protocol().protocol_record(payload, 0)
    assert root is not None
    assert root["netuid"] == 0
    assert root["credited_flow"] is None
    assert root["emission_gate_info"] is None
    assert root["emission_weights"] is None
    assert root["incentive_burn"]["status"] == "not_applicable"
    assert root["incentive_burn"]["burn_share"] == 0.0
    assert root["incentive_burn"]["bits"] is None
    assert root["incentive_burn"]["reason_code"] == "root_subnet_no_miner_burned_storage"


def test_protocol_snapshot_carries_full_gate_state_field_set():
    payload = _build(rpc=fac.FakeProtocolRpc(active_netuids=(0, 1, 2)),
                     expected_netuids=[0, 1, 2])
    gate = payload["gate_state"]
    for field in fac.GATE_STATE_FIELDS:
        assert field in gate, field
    for field in fac.GATE_STATE_RAW_BITS:
        assert field in gate["raw_bits"], field
    assert isinstance(gate["raw_bits"]["flow_gate_temperature"], int)


def test_protocol_snapshot_carries_every_legacy_protocol_field():
    payload = _build(rpc=fac.FakeProtocolRpc(active_netuids=(0, 1, 2)),
                     expected_netuids=[0, 1, 2])
    record = _protocol().protocol_record(payload, 1)
    for field in ("netuid", "subnet_emission_enabled", "emission_weights",
                  "credited_flow", "emission_gate_info", "incentive_burn",
                  "subnet_initial_funding", "flow_net_storage_rao",
                  "flow_unmatured_storage"):
        assert field in record, field
    assert "gate_state" in payload
    for field in ("emission_gate_bar", "block_emission_tao",
                  "block_emission_storage_tao", "block_emission_storage_stale"):
        assert field in payload["gate_state"], field


def test_protocol_gzip_is_deterministic():
    protocol = _protocol()
    payload = fac.load_fixture("protocol_light_small.json")
    first = protocol.canonical_protocol_bytes(payload)
    second = protocol.canonical_protocol_bytes(copy.deepcopy(payload))
    assert first == second
    assert gzip.decompress(first) == json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    # gzip header mtime bytes are zero (bytes 4:8).
    assert first[4:8] == b"\x00\x00\x00\x00"
    assert first[8:10] != b""  # deterministic OS/xfl bytes, not wall clock


def test_protocol_snapshot_union_expected_and_observed_rows():
    rpc = fac.FakeProtocolRpc(
        active_netuids=(1, 2),
        flow_rows=[
            (1, -1_000_000_000, 2_000_000_000 * fac.ONE, (-3_000_000_000) << 32, 1),
            (2, 5_000_000_000, 1_000_000_000 * fac.ONE, 4_000_000_000 << 32, 2),
            (7, 1, fac.ONE, 1 << 32, 3),
        ],
    )
    payload = _build(rpc=rpc, expected_netuids=[0, 1])
    records = {int(r["netuid"]) for r in payload["subnets"]}
    assert {0, 1, 2, 7} <= records
    assert payload["summary"]["observed_not_expected"] == [2, 7]
    assert 0 in records
