"""Block-pinned light protocol snapshot builder and validator."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import struct
from datetime import datetime, timezone
from typing import Any, Optional

from src.chain_values import (
    decode_emission_weights,
    decode_emission_weights_v2,
    decode_credited_flow,
    decode_emission_gate_info,
    decode_flow_params,
    decode_miner_burned,
    decode_u64f64,
    normalize_emission_weights,
)
from src.snapshot import ids

SCHEMA_VERSION = "protocol-snapshot/1.0.0"
RUNTIME_API = "SubnetInfoRuntimeApi"
ROOT_BURN_REASON = "root_subnet_no_miner_burned_storage"

GATE_STATE_FIELDS = (
    "flow_gate_enabled", "price_gate_enabled", "flow_price_maturity_lambda",
    "flow_gate_temperature", "emission_bar_rank", "emission_bar_quantile",
    "emission_gate_exponent", "flow_decay_rate", "flow_maturity_rate",
    "flow_start_block", "flow_burn_bonus_bps", "flow_lock_bonus_bps",
    "flow_short_min_hold", "flow_cover_cap_bps", "flow_pending_cover_bps",
    "emission_gate_bar", "block_emission_tao", "block_emission_storage_tao",
    "block_emission_storage_stale", "flow_params_source", "raw_bits",
)
GATE_STATE_RAW_BITS = (
    "flow_price_maturity_lambda", "flow_gate_temperature",
    "emission_bar_quantile", "emission_gate_exponent", "emission_gate_bar",
)


# ---------------------------------------------------------------------------
# Minimal SCALE readers for the runtime API return types
# ---------------------------------------------------------------------------


class ScaleReader:
    def __init__(self, data: bytes):
        self.data = data
        self.offset = 0

    @property
    def remaining(self) -> int:
        return len(self.data) - self.offset

    def take(self, size: int) -> bytes:
        if self.offset + size > len(self.data):
            raise ValueError("truncated SCALE payload")
        value = self.data[self.offset:self.offset + size]
        self.offset += size
        return value

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return int.from_bytes(self.take(2), "little")

    def u64(self) -> int:
        return int.from_bytes(self.take(8), "little")

    def u128(self) -> int:
        return int.from_bytes(self.take(16), "little")

    def i128(self) -> int:
        return int.from_bytes(self.take(16), "little", signed=True)

    def boolean(self) -> bool:
        value = self.u8()
        if value not in (0, 1):
            raise ValueError(f"invalid SCALE bool: {value}")
        return bool(value)

    def compact(self) -> int:
        first = self.u8()
        mode = first & 0b11
        if mode == 0:
            return first >> 2
        if mode == 1:
            return (first >> 2) | (self.u8() << 6)
        if mode == 2:
            return (first >> 2) | (int.from_bytes(self.take(3), "little") << 6)
        return int.from_bytes(self.take((first >> 2) + 4), "little")


def _hex_bytes(raw: str) -> bytes:
    return bytes.fromhex(raw[2:] if raw.startswith("0x") else raw)


def _twox128(data: bytes) -> bytes:
    import xxhash
    return (xxhash.xxh64(data, seed=0).intdigest().to_bytes(8, "little") +
            xxhash.xxh64(data, seed=1).intdigest().to_bytes(8, "little"))


def storage_key(module: str, item: str, netuid: Optional[int] = None) -> str:
    key = _twox128(module.encode()) + _twox128(item.encode())
    if netuid is not None:
        key += struct.pack("<H", netuid)
    return "0x" + key.hex()


def parse_flow_params(raw: str) -> dict:
    r = ScaleReader(_hex_bytes(raw))
    has_start = r.boolean()
    start_block = r.u64() if has_start else None
    api = {
        "start_block": start_block,
        "price_gate_enabled": r.boolean(),
        "flow_gate_enabled": r.boolean(),
        "price_maturity_lambda": r.u128(),
        "decay_rate": r.u64(),
        "maturity_rate": r.u64(),
        "bar_rank": r.u16(),
        "bar_quantile": r.u128(),
        "gate_exponent": r.u128(),
        "temperature": r.u128(),
        "burn_bonus_bps": r.u64(),
        "flow_lock_bonus_bps": r.u64(),
        "short_min_hold": r.u64(),
        "cover_cap_bps": r.u64(),
        "pending_cover_bps": r.u64(),
    }
    if r.remaining:
        raise ValueError(f"FlowParams has {r.remaining} trailing bytes")
    return decode_flow_params(api)


def parse_credited_flows(raw: str) -> list[dict]:
    r = ScaleReader(_hex_bytes(raw))
    count = r.compact()
    rows = []
    for _ in range(count):
        netuid = r.u16()
        net_rao = r.i128()
        unmatured_bits = r.u128()
        credited_bits = r.i128()
        flow_rank = r.u16()
        rows.append(decode_credited_flow(
            (netuid, net_rao, unmatured_bits, credited_bits, flow_rank)))
    if r.remaining:
        raise ValueError("credited flow payload has trailing bytes")
    return rows


def parse_gate_infos(raw: str) -> list[dict]:
    r = ScaleReader(_hex_bytes(raw))
    count = r.compact()
    rows = []
    for _ in range(count):
        api = {
            "netuid": r.u16(),
            "raw_price": r.u128(),
            "unmatured_u": r.u128(),
            "initial_funding_u": r.u128(),
            "effective_price": r.u128(),
            "price_gate_mult": r.u128(),
            "flow_rank": r.u16(),
            "flow_gate_mult": r.u128(),
            "final_weight": r.u128(),
        }
        rows.append(decode_emission_gate_info(api))
    if r.remaining:
        raise ValueError("emission gate payload has trailing bytes")
    return rows


def parse_emission_weights_v2(raw: str) -> Optional[dict]:
    if raw is None:
        return None
    r = ScaleReader(_hex_bytes(raw)) if isinstance(raw, str) else None
    if r is None:
        return None
    if r.remaining == 0:
        return None
    present = r.boolean()
    if not present:
        return None
    api = {
        "netuid": r.compact(),
        "weights": [r.compact() for _ in range(r.compact())],
        "burn": r.compact(),
        "recycle": r.compact(),
        "owner": r.compact(),
        "validator": r.compact(),
        "miner": r.compact(),
        "root_baseline_share": r.compact(),
        "root_share": r.compact(),
        "created_via_lease": r.boolean(),
    }
    api["gamma_shares"] = [(r.compact(), r.compact()) for _ in range(r.compact())]
    if r.remaining:
        raise ValueError("emission weights payload has trailing bytes")
    return decode_emission_weights_v2(api)


def parse_emission_weights_vec(raw: str) -> list[int]:
    r = ScaleReader(_hex_bytes(raw))
    parts = [r.u64() for _ in range(r.compact())]
    if r.remaining:
        raise ValueError("emission weights storage has trailing bytes")
    return parts


def parse_flow_unmatured(raw: str) -> dict:
    r = ScaleReader(_hex_bytes(raw))
    last_decay_bits = r.u128()
    last_maturity_bits = r.u128()
    withheld_bits = r.u128()
    covers_bits = r.u128()
    new_covers = r.u64()
    if r.remaining:
        raise ValueError("FlowUnmatured has trailing bytes")
    return {
        "last_decay_clock": decode_u64f64(last_decay_bits),
        "last_maturity_clock": decode_u64f64(last_maturity_bits),
        "withheld_rao": decode_u64f64(withheld_bits),
        "covers_rao": decode_u64f64(covers_bits),
        "new_covers_rao": new_covers,
        "raw_bits": {
            "last_decay_clock": last_decay_bits,
            "last_maturity_clock": last_maturity_bits,
            "withheld": withheld_bits,
            "covers": covers_bits,
        },
    }


def parse_initial_funding(raw: str) -> Optional[dict]:
    r = ScaleReader(_hex_bytes(raw))
    amount = r.u64()
    decay_clock = r.u128()
    maturity_clock = r.u128()
    if r.remaining:
        raise ValueError("SubnetInitialFunding has trailing bytes")
    return {
        "amount_rao": amount,
        "amount_tao": amount / 1e9,
        "decay_clock": decode_u64f64(decay_clock),
        "maturity_clock": decode_u64f64(maturity_clock),
    }


def parse_miner_burned(raw: Optional[str]):
    if not raw:
        return None
    data = _hex_bytes(raw)
    if not data:
        return None
    bits = int.from_bytes(data, "little")
    return decode_miner_burned({"bits": bits})


def _decode_bool(raw: Optional[str]) -> bool:
    if raw is None:
        return True
    return bool(int(raw, 16))


def _rpc_call(rpc, method: str, params: list, block_hash: str):
    if hasattr(rpc, "call"):
        return rpc.call(method, params, block_hash)
    return rpc(method, params, block_hash)


def _state_call(rpc, method: str, data: str, block_hash: str) -> str:
    result = _rpc_call(rpc, "state_call",
                       [f"{RUNTIME_API}_{method}", data, block_hash], block_hash)
    if not isinstance(result, str):
        raise RuntimeError(f"empty state_call result for {method}")
    return result


def _query_storage_at(rpc, keys: list, block_hash: str) -> dict:
    if hasattr(rpc, "query_storage_at"):
        return dict(rpc.query_storage_at(keys, block_hash=block_hash))
    result = _rpc_call(rpc, "state_queryStorageAt", [list(keys), block_hash], block_hash)
    if isinstance(result, dict):
        return result
    if isinstance(result, list):
        for item in result:
            if item.get("block") == block_hash:
                return {entry[0]: entry[1] for entry in item.get("changes", [])}
    raise RuntimeError("state_queryStorageAt returned no result at the pinned block")


def _value(changes: dict, key: str) -> Optional[str]:
    raw = changes.get(key)
    return raw if raw and raw != "0x" else None


def _parse_gate_state(flow_params: dict, changes: dict, block_emission_hex: str) -> dict:
    gate_bar_key = storage_key("SubtensorModule", "EmissionGateBar")
    block_emission_storage_key = storage_key("SubtensorModule", "BlockEmission")
    gate_state = dict(flow_params)
    gate_bar_raw = _value(changes, gate_bar_key)
    gate_bar_bits = None
    if gate_bar_raw is not None:
        gate_bar_bits = int.from_bytes(_hex_bytes(gate_bar_raw), "little")
        gate_state["emission_gate_bar"] = decode_u64f64(gate_bar_bits)
    else:
        gate_state["emission_gate_bar"] = None
    runtime_emission = int.from_bytes(_hex_bytes(block_emission_hex), "little") / 1e9
    gate_state["block_emission_tao"] = runtime_emission
    storage_raw = _value(changes, block_emission_storage_key)
    if storage_raw is not None:
        storage_emission = int.from_bytes(_hex_bytes(storage_raw), "little") / 1e9
        gate_state["block_emission_storage_tao"] = storage_emission
        gate_state["block_emission_storage_stale"] = (
            abs(storage_emission - runtime_emission) > 1e-9)
    else:
        gate_state["block_emission_storage_tao"] = None
        gate_state["block_emission_storage_stale"] = None
    gate_state["flow_params_source"] = (
        "state_call SubnetInfoRuntimeApi_get_flow_params at block_hash")
    raw_bits = dict(gate_state.get("raw_bits") or {})
    raw_bits["emission_gate_bar"] = gate_bar_bits
    gate_state["raw_bits"] = raw_bits
    return gate_state


def build_protocol_snapshot(rpc, block_number: int, block_hash: str,
                            snapshot_id: str, cycle_key: str,
                            expected_netuids, captured_at: Optional[str] = None,
                            block_timestamp: Optional[str] = None,
                            spec_version=None,
                            **kwargs) -> dict:
    """Build the deterministic shared light protocol object at the pin."""
    expected = sorted({int(n) for n in expected_netuids})
    flow_params = parse_flow_params(_state_call(rpc, "get_flow_params", "0x", block_hash))
    credited_rows = parse_credited_flows(
        _state_call(rpc, "get_all_credited_flow", "0x", block_hash))
    gate_rows = parse_gate_infos(
        _state_call(rpc, "get_all_emission_gate_info", "0x", block_hash))
    block_emission_hex = _state_call(rpc, "get_block_emission", "0x", block_hash)

    credited_netuids = [int(row["netuid"]) for row in credited_rows if row]
    if len(credited_netuids) != len(set(credited_netuids)):
        raise ValueError("duplicate netuids in get_all_credited_flow")
    gate_netuids = [int(row["netuid"]) for row in gate_rows if row]
    observed = set(credited_netuids) | set(gate_netuids)
    all_netuids = sorted(set(expected) | observed)
    credited_by = {int(row["netuid"]): row for row in credited_rows if row}
    gate_by = {int(row["netuid"]): row for row in gate_rows if row}

    keys: list[str] = []
    for netuid in all_netuids:
        keys.append(storage_key("SubtensorModule", "SubnetEmissionWeights", netuid))
        keys.append(storage_key("SubtensorModule", "SubnetEmissionEnabled", netuid))
        keys.append(storage_key("SubtensorModule", "FlowNet", netuid))
        keys.append(storage_key("SubtensorModule", "FlowUnmatured", netuid))
        keys.append(storage_key("SubtensorModule", "SubnetInitialFunding", netuid))
        keys.append(storage_key("SubtensorModule", "MinerBurned", netuid))
    keys.append(storage_key("SubtensorModule", "EmissionGateBar"))
    keys.append(storage_key("SubtensorModule", "BlockEmission"))
    changes = _query_storage_at(rpc, list(dict.fromkeys(keys)), block_hash)

    gate_state = _parse_gate_state(flow_params, changes, block_emission_hex)

    records = []
    for netuid in all_netuids:
        weights_raw = _value(changes, storage_key("SubtensorModule", "SubnetEmissionWeights", netuid))
        weights = None
        if weights_raw is not None:
            try:
                weights = decode_emission_weights(parse_emission_weights_vec(weights_raw))
            except (ValueError, IndexError, TypeError):
                weights = None
        enabled_raw = _value(changes, storage_key("SubtensorModule", "SubnetEmissionEnabled", netuid))
        enabled = _decode_bool(enabled_raw) if enabled_raw is not None else True
        burn_raw = _value(changes, storage_key("SubtensorModule", "MinerBurned", netuid))
        burn_decoded = parse_miner_burned(burn_raw)
        if burn_decoded is not None:
            burn_bits, burn_share = burn_decoded
            burn = {
                "burn_share": round(burn_share, 4),
                "bits": burn_bits,
                "source_block_number": int(block_number),
                "status": "measured",
            }
        elif netuid == 0:
            burn = {
                "burn_share": 0.0,
                "bits": None,
                "source_block_number": int(block_number),
                "status": "not_applicable",
                "reason_code": ROOT_BURN_REASON,
            }
        else:
            burn = {
                "burn_share": None,
                "bits": None,
                "source_block_number": int(block_number),
                "status": "missing",
            }
        flow_net_raw = _value(changes, storage_key("SubtensorModule", "FlowNet", netuid))
        flow_unmatured_raw = _value(changes, storage_key("SubtensorModule", "FlowUnmatured", netuid))
        funding_raw = _value(changes, storage_key("SubtensorModule", "SubnetInitialFunding", netuid))
        record = {
            "netuid": netuid,
            "subnet_emission_enabled": enabled,
            "emission_weights": weights,
            "credited_flow": credited_by.get(netuid),
            "emission_gate_info": gate_by.get(netuid),
            "incentive_burn": burn,
            "subnet_initial_funding": parse_initial_funding(funding_raw) if funding_raw is not None else None,
            "flow_net_storage_rao": (
                int.from_bytes(_hex_bytes(flow_net_raw), "little", signed=True)
                if flow_net_raw is not None else None),
            "flow_unmatured_storage": (
                parse_flow_unmatured(flow_unmatured_raw)
                if flow_unmatured_raw is not None else None),
            "quality_flags": (
                ["emission_weights_storage_missing_root"]
                if netuid == 0 and weights is None else []),
        }
        records.append(record)

    observed_not_expected = sorted(observed - set(expected))
    missing_netuids = [n for n in expected if n not in {r["netuid"] for r in records}]
    gate_missing = sorted({r["netuid"] for r in records
                           if r["emission_gate_info"] is None})
    burn_measured = [r["netuid"] for r in records
                     if r["incentive_burn"]["status"] == "measured"]
    burn_missing = [r["netuid"] for r in records
                    if r["incentive_burn"]["status"] == "missing"]
    burn_na = [r["netuid"] for r in records
               if r["incentive_burn"]["status"] == "not_applicable"]
    summary = {
        "expected_count": len(expected),
        "observed_count": len(records),
        "missing_count": len(missing_netuids),
        "missing_netuids": missing_netuids,
        "record_count": len(records),
        "observed_not_expected": observed_not_expected,
        "subnet_count": len(records),
        "emission_gate_info_count": len(records) - len(gate_missing),
        "emission_gate_info_missing_netuids": gate_missing,
        "incentive_burn_measured_count": len(burn_measured),
        "incentive_burn_missing_netuids": burn_missing,
        "incentive_burn_not_applicable_netuids": burn_na,
    }

    header: dict = {}
    if block_timestamp is None:
        timestamp = None
        ts_getter = (getattr(rpc, "get_block_timestamp", None)
                     or getattr(rpc, "get_block_timestamp_ms", None))
        if ts_getter is not None:
            try:
                timestamp = ts_getter(block_hash=block_hash)
            except Exception:
                timestamp = None
        if timestamp is None:
            try:
                raw_ts = _rpc_call(
                    rpc, "state_getStorage",
                    [storage_key("Timestamp", "Now"), block_hash], block_hash)
                if raw_ts:
                    ts_bytes = _hex_bytes(raw_ts)
                    timestamp = int.from_bytes(ts_bytes, "little") if ts_bytes else None
            except Exception:
                timestamp = None
        if isinstance(timestamp, (int, float)):
            block_timestamp = datetime.fromtimestamp(
                float(timestamp) / 1000.0, tz=timezone.utc).isoformat()
        elif isinstance(timestamp, str):
            block_timestamp = timestamp
        if not block_timestamp:
            raise ValueError("missing pinned block timestamp for protocol snapshot")
    if spec_version is None:
        try:
            getter = getattr(rpc, "get_header", None) or getattr(rpc, "get_block_header", None)
            if getter is not None:
                header = getter(block_hash=block_hash) or {}
        except Exception:
            header = {}
        spec_version = header.get("spec_version", header.get("specVersion"))
    if spec_version is None:
        try:
            version_getter = getattr(rpc, "get_runtime_version", None)
            if version_getter is not None:
                version = version_getter(block_hash=block_hash)
            else:
                version = _rpc_call(
                    rpc, "state_getRuntimeVersion", [block_hash], block_hash)
            if isinstance(version, dict):
                spec_version = version.get("specVersion", version.get("spec_version"))
        except Exception:
            spec_version = None
    if captured_at is None:
        cycle_date = ids.cycle_date(cycle_key)
        captured_at = f"{cycle_date}T{cycle_key[9:11]}:00:00+00:00"

    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": snapshot_id,
        "cycle_key": cycle_key,
        "cycle_date": ids.cycle_date(cycle_key),
        "block_number": int(block_number),
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "spec_version": spec_version,
        "captured_at": captured_at,
        "gate_state": gate_state,
        "subnets": records,
        "subnets_by_netuid": {str(r["netuid"]): r for r in records},
        "expected_netuids": expected,
        "summary": summary,
        "sources": {
            "subnets[].emission_weights.parts": "state_getStorage SubtensorModule.SubnetEmissionWeights[netuid]",
            "subnets[].credited_flow.flow_rank": "state_call SubnetInfoRuntimeApi.get_all_credited_flow",
            "gate_state.flow_gate_enabled": "state_call SubnetInfoRuntimeApi.get_flow_params",
        },
    }


def protocol_record(payload: dict, netuid: int) -> Optional[dict]:
    if not isinstance(payload, dict):
        return None
    by_netuid = payload.get("subnets_by_netuid") or {}
    record = by_netuid.get(str(int(netuid)))
    if record is not None:
        return record
    record = by_netuid.get(int(netuid))
    if record is not None:
        return record
    for item in payload.get("subnets") or []:
        if int(item.get("netuid", -1)) == int(netuid):
            return item
    return None


def canonical_protocol_json(payload: dict) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def canonical_protocol_bytes(payload: dict) -> bytes:
    return gzip.compress(canonical_protocol_json(payload), mtime=0)


def protocol_sha256(payload: dict) -> str:
    return hashlib.sha256(canonical_protocol_bytes(payload)).hexdigest()


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def validate_protocol_snapshot(payload: dict, expected_block_hash: Optional[str] = None,
                               block_hash: Optional[str] = None,
                               expected_block_number: Optional[int] = None,
                               snapshot: Optional[dict] = None,
                               snapshot_record: Optional[dict] = None,
                               expected_netuids=None, **kwargs) -> list[dict]:
    """Return findings for the shared protocol object; empty means valid."""
    findings: list[dict] = []
    if not isinstance(payload, dict):
        return [{"code": "protocol_payload_invalid", "netuid": None,
                 "message": "protocol payload is not an object"}]
    snapshot = snapshot or snapshot_record or {}
    if snapshot:
        expected_block_hash = expected_block_hash or snapshot.get("block_hash")
        expected_block_number = (expected_block_number
                                 if expected_block_number is not None
                                 else snapshot.get("block_number"))
    if expected_block_hash is None:
        expected_block_hash = block_hash
    if payload.get("block_hash") != expected_block_hash and expected_block_hash is not None:
        findings.append({"code": "protocol_block_hash_mismatch", "netuid": None,
                         "message": "protocol block_hash does not match the pin"})
    if snapshot.get("block_hash") and payload.get("block_hash") != snapshot.get("block_hash"):
        if not any(f["code"] == "protocol_block_hash_mismatch" for f in findings):
            findings.append({"code": "protocol_block_hash_mismatch", "netuid": None,
                             "message": "protocol block_hash does not match snapshot"})
    if expected_block_number is not None and payload.get("block_number") != expected_block_number:
        findings.append({"code": "protocol_block_number_mismatch", "netuid": None,
                         "message": "protocol block_number does not match the pin"})
    if snapshot.get("snapshot_id") and payload.get("snapshot_id") != snapshot.get("snapshot_id"):
        findings.append({"code": "protocol_snapshot_id_mismatch", "netuid": None,
                         "message": "protocol snapshot_id does not match snapshot"})

    gate_state = payload.get("gate_state")
    if not isinstance(gate_state, dict):
        findings.append({"code": "gate_state_missing", "netuid": None,
                         "message": "gate_state is missing"})
    else:
        missing = [name for name in GATE_STATE_FIELDS if name not in gate_state]
        if missing:
            findings.append({"code": "gate_state_missing_fields", "netuid": None,
                             "message": f"gate_state missing fields: {missing}"})
        raw_bits = gate_state.get("raw_bits")
        if not isinstance(raw_bits, dict):
            findings.append({"code": "gate_state_raw_bits_missing", "netuid": None,
                             "message": "gate_state.raw_bits missing"})
        else:
            missing_bits = [name for name in GATE_STATE_RAW_BITS if name not in raw_bits]
            if missing_bits:
                findings.append({"code": "gate_state_raw_bits_missing", "netuid": None,
                                 "message": f"raw_bits missing fields: {missing_bits}"})
            elif not isinstance(raw_bits.get("flow_gate_temperature"), int):
                findings.append({"code": "gate_state_raw_bits_not_int", "netuid": None,
                                 "message": "raw_bits fields must be integers"})

    subnets = payload.get("subnets")
    if not isinstance(subnets, list):
        findings.append({"code": "protocol_subnets_missing", "netuid": None,
                         "message": "subnets list missing"})
        subnets = []
    seen: set[int] = set()
    record_by_netuid: dict[int, dict] = {}
    for record in subnets:
        netuid = int(record.get("netuid", -1))
        if netuid in seen:
            findings.append({"code": "duplicate_netuid", "netuid": netuid,
                             "message": f"duplicate netuid {netuid}"})
        seen.add(netuid)
        record_by_netuid[netuid] = record

    expected = (expected_netuids if expected_netuids is not None
                else payload.get("expected_netuids") or [])
    expected_set = {int(n) for n in expected}
    for netuid, record in sorted(record_by_netuid.items()):
        weights = record.get("emission_weights")
        if weights is not None:
            parts = weights.get("parts")
            shares = weights.get("shares")
            if not isinstance(parts, list) or len(parts) != 5:
                findings.append({"code": "emission_weights_parts_invalid",
                                 "netuid": netuid,
                                 "message": "emission_weights parts must be five integers"})
            elif not isinstance(shares, dict):
                findings.append({"code": "emission_weights_shares_missing",
                                 "netuid": netuid,
                                 "message": "emission_weights shares missing"})
            else:
                non_finite = [k for k, v in shares.items() if not _finite(v)]
                if non_finite:
                    findings.append({"code": "weight_share_not_finite",
                                     "netuid": netuid,
                                     "message": f"non-finite weight shares: {non_finite}"})
                else:
                    try:
                        expected_shares = normalize_emission_weights(parts)
                        mismatch = any(
                            abs(float(shares.get(k, 0.0)) - v) > 1e-9
                            for k, v in expected_shares.items())
                    except (TypeError, ValueError):
                        mismatch = True
                    if mismatch:
                        findings.append({"code": "weight_parts_shares_mismatch",
                                         "netuid": netuid,
                                         "message": "emission weight parts and shares disagree"})
        elif netuid in expected_set and netuid != 0:
            findings.append({"code": "emission_weights_missing", "netuid": netuid,
                             "message": f"emission_weights missing for netuid {netuid}"})

        burn = record.get("incentive_burn") or {}
        status = burn.get("status")
        if netuid == 0 and netuid in expected_set:
            if status == "not_applicable":
                if burn.get("burn_share") != 0.0 or burn.get("bits") is not None:
                    findings.append({"code": "root_incentive_burn_invalid",
                                     "netuid": 0,
                                     "message": "root not_applicable burn must have burn_share 0.0 and bits null"})
                elif burn.get("reason_code") != ROOT_BURN_REASON:
                    findings.append({"code": "root_incentive_burn_reason_missing",
                                     "netuid": 0,
                                     "message": "root not_applicable burn reason_code missing"})
            elif status == "measured":
                if not _finite(burn.get("burn_share")) or float(burn.get("burn_share")) < 0:
                    findings.append({"code": "protocol_burn_missing", "netuid": 0,
                                     "message": "root measured burn invalid"})
            else:
                findings.append({"code": "protocol_burn_missing", "netuid": 0,
                                 "message": "root incentive_burn not measured"})
        elif netuid in expected_set:
            if status != "measured" or not _finite(burn.get("burn_share")) or float(burn.get("burn_share")) < 0:
                findings.append({"code": "protocol_burn_missing", "netuid": netuid,
                                 "message": f"incentive_burn missing for netuid {netuid}"})

        if netuid in expected_set and ("subnet_emission_enabled" not in record or not isinstance(
                record.get("subnet_emission_enabled"), bool)):
            findings.append({"code": "protocol_enabled_missing", "netuid": netuid,
                             "message": "subnet_emission_enabled missing"})

    for netuid in sorted(expected_set):
        if netuid not in record_by_netuid:
            findings.append({"code": "expected_record_missing", "netuid": netuid,
                             "message": f"no protocol record for expected netuid {netuid}"})
    return findings
