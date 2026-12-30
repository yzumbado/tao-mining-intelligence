"""Offline factories, fake chain clients and seeding helpers for Snapshot Spine v1 tests.

The Snapshot Spine contract (.kiro/specs/snapshot-spine-v1/) names the modules and
functions under test. Where the spec leaves the chain boundary implicit, these tests use
the following minimal fake interfaces; production code is expected to accept them through
the public functions named in DESIGN 10.1 (optional ``rpc=`` keyword on controller and
worker entry points where a chain client is needed, or the module-level client factory
used by the same modules).

* ``FakeProtocolRpc``: JSON-RPC-like callable *and* an object. It records every method
  call. Raw methods return the same SCALE hex payloads used by the existing
  ``scripts/protocol_snapshot.py`` tests. It also exposes named high-level getters
  returning decoded values for controller/pin code.
* ``FakeSubtensor``: async context manager mirroring the subset of ``AsyncSubtensor``
  used by the existing Collector (metagraph, hyperparameters, price, delegate take,
  substrate.query, substrate.runtime_call, get_subnet_emission_weights_v2). Every call
  records the block/block_hash it was made at and every denied read raises.

Everything here is synthetic. No network, no real AWS calls.
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import os
import struct
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable

from scripts import protocol_snapshot as legacy_protocol


ROOT = Path(__file__).resolve().parent.parent.parent
FIXTURE_DIR = Path(__file__).resolve().parent / "snapshot"

CYCLE_KEY = "20261227T00Z"
CYCLE_DATE = "2026-12-27"
BLOCK_NUMBER = 100
BLOCK_HASH = "0xabc"
SNAPSHOT_ID = "snap-20261227T00Z-b100"
SPEC_VERSION = 602
PROTOCOL_SCHEMA_VERSION = "protocol-snapshot/1.0.0"
MANIFEST_SCHEMA_VERSION = "snapshot-manifest/1.0.0"
BLOCK_TIMESTAMP = "2026-12-27T00:00:00+00:00"
BLOCK_TIMESTAMP_MS = 1_798_329_600_000  # 2026-12-27T00:00:00Z
CAPTURED_AT = "2026-12-27T00:05:00+00:00"
SNAPSHOT_CREATED_AT = "2026-12-27T00:05:00+00:00"
DEADLINE_AT = 1_798_347_600  # created_at + 5h in epoch seconds
NOW_EPOCH = 1_798_329_900
EXPECTED_NETUIDS = [0, 1, 2]

DATA_BUCKET = "tao-intelligence-123456789012"
SITE_BUCKET = "tao-intelligence-site-123456789012"
TABLE_NAME = "tao-pipeline"

ONE = 1 << 64
U128 = 1 << 128
SN_PARTS = [0, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]


# ---------------------------------------------------------------------------
# Canonical bytes and hashes
# ---------------------------------------------------------------------------


def canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def gzip_bytes(data: bytes) -> bytes:
    return gzip.compress(data, mtime=0)


def protocol_gzip_bytes(payload: dict) -> bytes:
    return gzip_bytes(canonical_json_bytes(payload))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def expected_sha256(netuids: Iterable[int]) -> str:
    """Exact rule from DESIGN 2.1."""
    return sha256_hex(json.dumps(sorted(int(n) for n in netuids), separators=(",", ":")).encode())


def load_fixture(name: str) -> Any:
    with open(FIXTURE_DIR / name, "r", encoding="utf-8") as handle:
        return json.load(handle)


# ---------------------------------------------------------------------------
# Synthetic protocol snapshots
# ---------------------------------------------------------------------------


def _weights(parts: list[int] | None = None) -> dict | None:
    if parts is None:
        return None
    parts = list(parts)
    denom = float((1 << 64) - 1)
    shares = {
        "burn": parts[0] / denom,
        "recycle": parts[1] / denom,
        "owner": parts[2] / denom,
        "validator": parts[3] / denom,
        "miner": parts[4] / denom,
    }
    return {"parts": parts, "shares": shares, "sum": sum(shares.values())}


def _gate_state() -> dict:
    return {
        "flow_gate_enabled": False,
        "price_gate_enabled": True,
        "flow_price_maturity_lambda": 1.0,
        "flow_gate_temperature": 50.0,
        "emission_bar_rank": 48,
        "emission_bar_quantile": 0.75,
        "emission_gate_exponent": 3.0,
        "flow_decay_rate": 432000,
        "flow_maturity_rate": 216000,
        "flow_start_block": 9750434,
        "flow_burn_bonus_bps": 0,
        "flow_lock_bonus_bps": 0,
        "flow_short_min_hold": 50400,
        "flow_cover_cap_bps": 10000,
        "flow_pending_cover_bps": 10000,
        "emission_gate_bar": 0.1,
        "block_emission_tao": 0.5,
        "block_emission_storage_tao": 1.0,
        "block_emission_storage_stale": True,
        "flow_params_source": "state_call SubnetInfoRuntimeApi.get_flow_params at block_hash",
        "raw_bits": {
            "flow_price_maturity_lambda": ONE,
            "flow_gate_temperature": 50 * ONE,
            "emission_bar_quantile": 13835058055282163712,
            "emission_gate_exponent": 3 * ONE,
            "emission_gate_bar": 1844674407370955,
        },
    }


GATE_STATE_FIELDS = tuple(_gate_state().keys())
GATE_STATE_RAW_BITS = tuple(_gate_state()["raw_bits"].keys())


def _credited_flow(netuid: int) -> dict:
    return {
        "netuid": netuid,
        "flow_net_rao": -1_000_000_000,
        "flow_net_tao": -1.0,
        "unmatured_bits": 2_000_000_000 * ONE,
        "unmatured_rao": 2_000_000_000.0,
        "credited_flow_bits": (-3_000_000_000) << 32,
        "credited_flow_rao": -3_000_000_000.0,
        "credited_flow_tao": -3.0,
        "flow_rank": netuid + 1,
    }


def _emission_gate_info(netuid: int) -> dict:
    return {
        "netuid": netuid,
        "raw_price": 1.0,
        "unmatured_u_rao": 2.0,
        "initial_funding_u_rao": 3.0,
        "effective_price": 0.5,
        "price_gate_mult": 0.25,
        "flow_rank": netuid + 1,
        "flow_gate_mult": 1.0,
        "final_weight": 0.01,
        "raw_bits": {
            "raw_price": ONE,
            "unmatured_u": 2 * ONE,
            "initial_funding_u": 3 * ONE,
            "effective_price": ONE // 2,
            "price_gate_mult": ONE // 4,
            "flow_gate_mult": ONE,
            "final_weight": ONE // 100,
        },
    }


def protocol_subnet_record(netuid: int, *, root_sparse: bool = False,
                          missing_burn: bool = False,
                          include_weights: bool = True,
                          gate_missing: bool = False,
                          flow_missing: bool = False) -> dict:
    root = netuid == 0
    weights = _weights(SN_PARTS) if include_weights else None
    enabled = True
    if root and root_sparse:
        weights = None
        enabled = True
    if missing_burn:
        burn = {"burn_share": None, "bits": None,
                "source_block_number": BLOCK_NUMBER, "status": "missing"}
    elif root and root_sparse:
        burn = {
            "burn_share": 0.0,
            "bits": None,
            "source_block_number": BLOCK_NUMBER,
            "status": "not_applicable",
            "reason_code": "root_subnet_no_miner_burned_storage",
        }
    else:
        burn = {"burn_share": 0.25, "bits": 1_073_741_824,
                "source_block_number": BLOCK_NUMBER, "status": "measured"}
    return {
        "netuid": netuid,
        "subnet_emission_enabled": enabled,
        "emission_weights": weights,
        "credited_flow": None if (root or flow_missing) else _credited_flow(netuid),
        "emission_gate_info": None if (root or gate_missing or netuid == 2) else _emission_gate_info(netuid),
        "incentive_burn": burn,
        "subnet_initial_funding": {"amount_rao": 123_000_000_000, "amount_tao": 123.0,
                                  "decay_clock": 1.0, "maturity_clock": 2.0},
        "flow_net_storage_rao": -1_000_000_000,
        "flow_unmatured_storage": {"last_decay_clock": 1.0, "last_maturity_clock": 2.0,
                                   "withheld_rao": 3e9, "covers_rao": 4e9,
                                   "new_covers_rao": 5},
        "quality_flags": (["emission_weights_storage_missing_root"] if (root and root_sparse) else []),
    }


def protocol_payload(
    netuids: Iterable[int] = (0, 1, 2),
    *,
    root_sparse: bool = False,
    expected_netuids: Iterable[int] | None = None,
    observed_not_expected: Iterable[int] = (),
    missing_burn: Iterable[int] = (),
    gate_missing: Iterable[int] = (0, 2),
    flow_missing: Iterable[int] = (0,),
    snapshot_id: str = SNAPSHOT_ID,
    cycle_key: str = CYCLE_KEY,
    block_number: int = BLOCK_NUMBER,
    block_hash: str = BLOCK_HASH,
    captured_at: str = CAPTURED_AT,
) -> dict:
    netuids = [int(n) for n in netuids]
    expected = sorted(int(n) for n in (expected_netuids if expected_netuids is not None else netuids))
    missing_burn = set(missing_burn)
    gate_missing = set(gate_missing)
    flow_missing = set(flow_missing)
    records = []
    for netuid in sorted(set(netuids) | set(observed_not_expected)):
        rec = protocol_subnet_record(
            netuid,
            root_sparse=root_sparse,
            missing_burn=netuid in missing_burn,
            gate_missing=netuid in gate_missing,
            flow_missing=netuid in flow_missing,
        )
        records.append(rec)
    observed_extra = sorted(set(observed_not_expected) - set(expected))
    subnets_by_netuid = {str(r["netuid"]): r for r in records}
    summary = {
        "expected_count": len(expected),
        "observed_count": len(records),
        "missing_count": 0,
        "missing_netuids": [],
        "record_count": len(records),
        "observed_not_expected": observed_extra,
        "subnet_count": len(records),
        "emission_gate_info_count": sum(1 for r in records if r["emission_gate_info"] is not None),
        "emission_gate_info_missing_netuids": [r["netuid"] for r in records if r["emission_gate_info"] is None],
        "incentive_burn_measured_count": sum(1 for r in records if r["incentive_burn"]["status"] == "measured"),
        "incentive_burn_missing_netuids": [r["netuid"] for r in records if r["incentive_burn"]["status"] == "missing"],
        "incentive_burn_not_applicable_netuids": [r["netuid"] for r in records if r["incentive_burn"]["status"] == "not_applicable"],
    }
    return {
        "schema_version": PROTOCOL_SCHEMA_VERSION,
        "snapshot_id": snapshot_id,
        "cycle_key": cycle_key,
        "cycle_date": CYCLE_DATE,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": BLOCK_TIMESTAMP,
        "spec_version": SPEC_VERSION,
        "captured_at": captured_at,
        "gate_state": _gate_state(),
        "subnets": records,
        "subnets_by_netuid": subnets_by_netuid,
        "expected_netuids": expected,
        "summary": summary,
        "sources": {
            "subnets[].emission_weights.parts": "state_getStorage SubtensorModule.SubnetEmissionWeights[netuid]",
            "subnets[].credited_flow.flow_rank": "state_call SubnetInfoRuntimeApi.get_all_credited_flow",
            "gate_state.flow_gate_enabled": "state_call SubnetInfoRuntimeApi.get_flow_params",
        },
    }


# ---------------------------------------------------------------------------
# SCALE encoders (copied from the existing protocol-snapshot tests)
# ---------------------------------------------------------------------------


def _compact(value: int) -> bytes:
    if value < 64:
        return bytes([value << 2])
    if value < 1 << 14:
        return ((value << 2) | 1).to_bytes(2, "little")
    if value < 1 << 30:
        return ((value << 2) | 2).to_bytes(4, "little")
    raw = value.to_bytes(max(4, (value.bit_length() + 7) // 8), "little")
    return bytes([((len(raw) - 4) << 2) | 3]) + raw


def enc_flow_params(*, start_block=9750434, price_gate=True, flow_gate=False,
                    lam=ONE, decay=432000, maturity=216000, bar_rank=48,
                    bar_quantile=13835058055282163712, exponent=3 * ONE,
                    temperature=50 * ONE, burn_bonus=0, lock_bonus=0,
                    short_hold=50400, cover_cap=10000, pending_cover=10000) -> str:
    out = bytearray()
    if start_block is None:
        out += b"\x00"
    else:
        out += b"\x01" + struct.pack("<Q", start_block)
    out += bytes([1 if price_gate else 0, 1 if flow_gate else 0])
    out += lam.to_bytes(16, "little")
    out += struct.pack("<QQH", decay, maturity, bar_rank)
    out += bar_quantile.to_bytes(16, "little")
    out += exponent.to_bytes(16, "little")
    out += temperature.to_bytes(16, "little")
    out += struct.pack("<QQQQQ", burn_bonus, lock_bonus, short_hold,
                       cover_cap, pending_cover)
    return "0x" + out.hex()


def enc_credited(rows) -> str:
    out = bytearray(_compact(len(rows)))
    for netuid, n, ubits, rbits, rank in rows:
        out += struct.pack("<H", netuid)
        out += n.to_bytes(16, "little", signed=True)
        out += ubits.to_bytes(16, "little")
        out += rbits.to_bytes(16, "little", signed=True)
        out += struct.pack("<H", rank)
    return "0x" + out.hex()


def enc_gate_rows(rows) -> str:
    out = bytearray(_compact(len(rows)))
    for row in rows:
        out += struct.pack("<H", row["netuid"])
        for field in ("raw_price", "unmatured_u", "initial_funding_u",
                      "effective_price", "price_gate_mult"):
            out += int(row[field]).to_bytes(16, "little")
        out += struct.pack("<H", row["flow_rank"])
        out += int(row["flow_gate_mult"]).to_bytes(16, "little")
        out += int(row["final_weight"]).to_bytes(16, "little")
    return "0x" + out.hex()


def enc_weights_v2(netuid, parts, baseline=0, root_share=0, lease=False, gamma=()) -> str:
    out = bytearray(b"\x01")
    out += _compact(netuid)
    out += _compact(len(parts))
    for part in parts:
        out += _compact(part)
    for part in parts:
        out += _compact(part)
    out += _compact(baseline)
    out += _compact(root_share)
    out += b"\x01" if lease else b"\x00"
    out += _compact(len(gamma))
    for target, share in gamma:
        out += _compact(target) + _compact(share)
    return "0x" + out.hex()


def enc_weights_vec(parts) -> str:
    return "0x" + (_compact(len(parts)) + b"".join(
        p.to_bytes(8, "little") for p in parts)).hex()


def enc_flow_unmatured(decay=ONE, maturity=2 * ONE, withheld=3 * ONE,
                       covers=4 * ONE, new_covers=5) -> str:
    out = (decay.to_bytes(16, "little") + maturity.to_bytes(16, "little")
           + withheld.to_bytes(16, "little") + covers.to_bytes(16, "little")
           + struct.pack("<Q", new_covers))
    return "0x" + out.hex()


def enc_initial_funding(amount=123_000_000_000, decay=ONE, maturity=2 * ONE) -> str:
    return "0x" + (struct.pack("<Q", amount) + decay.to_bytes(16, "little")
                   + maturity.to_bytes(16, "little")).hex()


# ---------------------------------------------------------------------------
# Fake chain clients
# ---------------------------------------------------------------------------


class FakeProtocolRpc:
    """Raw JSON-RPC fake with a complete call log.

    __call__ accepts either (url, method, params) (the signature used by
    scripts/protocol_snapshot.py), (method, params, block_hash) or
    (method, params, block_hash=...). Named methods expose both raw and
    high-level access for pin/controller code.
    """

    def __init__(self, *, block_number: int = BLOCK_NUMBER, block_hash: str = BLOCK_HASH,
                 finalized_head: str | None = None, head: str | None = None,
                 timestamp_ms: int = BLOCK_TIMESTAMP_MS, spec_version: int = SPEC_VERSION,
                 active_netuids: Iterable[int] = (1, 2),
                 flow_rows: list | None = None, gate_rows: list | None = None,
                 weights_v2: dict | None = None, flow_params_hex: str | None = None,
                 root_sparse: bool = False, enabled: dict | None = None,
                 block_pins: dict | None = None, active_by_block: dict | None = None):
        self.block_number = block_number
        self.block_hash = block_hash
        self.finalized_head = finalized_head or block_hash
        self.head = head or "0xhead"
        self.timestamp_ms = timestamp_ms
        self.spec_version = spec_version
        self.active_netuids = [int(n) for n in active_netuids]
        self.flow_rows = flow_rows if flow_rows is not None else [
            (1, -1_000_000_000, 2_000_000_000 * ONE, (-3_000_000_000) << 32, 1),
            (2, 5_000_000_000, 1_000_000_000 * ONE, 4_000_000_000 << 32, 2),
        ]
        self.gate_rows = gate_rows if gate_rows is not None else [{
            "netuid": 1, "raw_price": ONE, "unmatured_u": 0,
            "initial_funding_u": 0, "effective_price": ONE,
            "price_gate_mult": ONE, "flow_rank": 1,
            "flow_gate_mult": ONE, "final_weight": ONE // 2,
        }]
        self.flow_params_hex = flow_params_hex or enc_flow_params()
        self.root_sparse = root_sparse
        self.enabled = enabled or {}
        self.weights_v2 = weights_v2 if weights_v2 is not None else {
            n: (None if (root_sparse and n == 0) else enc_weights_v2(n, SN_PARTS))
            for n in set(self.active_netuids) | {0, 1, 2}
        }
        self.block_pins = block_pins or {}
        self.active_by_block = active_by_block or {}
        self.calls: list[dict] = []
        observed = sorted({int(r[0]) for r in self.flow_rows})
        self.storage_netuids = sorted(set(self.active_netuids) | {0, 1, 2} | set(observed)
                                      | set(self.weights_v2))
        self.storage = self._make_storage()

    # -- storage ---------------------------------------------------------
    def _make_storage(self) -> dict:
        key = lambda item, netuid=None: legacy_protocol.storage_key(
            "SubtensorModule", item, netuid)
        out = {
            key("EmissionGateBar"): "0x" + (12345).to_bytes(16, "little").hex(),
            key("BlockEmission"): "0x" + (1_000_000_000).to_bytes(8, "little").hex(),
        }
        for netuid in self.storage_netuids:
            if self.root_sparse and netuid == 0:
                pass
            else:
                out[key("SubnetEmissionWeights", netuid)] = enc_weights_vec(SN_PARTS)
                out[key("SubnetEmissionEnabled", netuid)] = (
                    "0x01" if self.enabled.get(netuid, True) else "0x00")
                burn_bits = int(0.25 * (1 << 32))
                out[key("MinerBurned", netuid)] = "0x" + burn_bits.to_bytes(16, "little").hex()
            out[key("FlowNet", netuid)] = "0x" + (-1_000_000_000).to_bytes(
                16, "little", signed=True).hex()
            out[key("FlowUnmatured", netuid)] = enc_flow_unmatured()
            if netuid == 1:
                out[key("SubnetInitialFunding", netuid)] = enc_initial_funding()
        return out

    # -- recording -------------------------------------------------------
    def _record(self, method: str, block: str | None = None, params: Any = None):
        self.calls.append({"method": method, "block": block, "params": params})

    def call_names(self) -> list[str]:
        return [c["method"] for c in self.calls]

    def state_call_names(self) -> list[str]:
        names = []
        for call in self.calls:
            if call["method"] == "state_call" and call.get("params"):
                names.append(str(call["params"][0]))
        return names

    # -- raw JSON-RPC ----------------------------------------------------
    def __call__(self, *args, **kwargs):
        if args and isinstance(args[0], str) and args[0].startswith(("mock://", "http://", "https://")):
            args = args[1:]
        method = args[0] if args else kwargs.pop("method")
        params = list(args[1]) if len(args) > 1 and args[1] is not None else list(kwargs.pop("params", []))
        block = args[2] if len(args) > 2 else kwargs.pop("block_hash", kwargs.pop("block", None))
        return self._dispatch(method, params, block)

    def call(self, method: str, params=None, block_hash=None):
        return self._dispatch(method, list(params or []), block_hash)

    def _dispatch(self, method: str, params: list, block: str | None):
        if method == "chain_getFinalizedHead":
            self._record(method, None, params)
            return self.finalized_head
        if method in ("chain_getHead", "chain_getBlockHash"):
            self._record(method, block, params)
            if method == "chain_getBlockHash" and params and isinstance(params[0], int):
                if params[0] != self.block_number:
                    return "0xhead"
                return self.block_hash
            return self.head if method == "chain_getHead" else self.block_hash
        if method == "chain_getHeader":
            self._record(method, block, params)
            return {"number": hex(self.block_number), "hash": self.block_hash,
                    "parentHash": "0x" + "00" * 32,
                    "timestamp": hex(self.timestamp_ms)}
        if method == "state_getRuntimeVersion":
            self._record(method, block, params)
            return {"specVersion": self.spec_version, "specName": "node-subtensor",
                    "implVersion": "0", "transactionVersion": 1, "stateVersion": 1}
        if method == "state_getStorage":
            self._record(method, block, params)
            keys = params or [None]
            key = keys[0]
            if key == legacy_protocol.storage_key("Timestamp", "Now"):
                return "0x" + self.timestamp_ms.to_bytes(8, "little").hex()
            return self.storage.get(key)
        if method == "state_queryStorageAt":
            self._record(method, block, params)
            keys = params[0] if params else []
            block_hash = params[1] if len(params) > 1 else block
            if block_hash != self.block_hash:
                raise AssertionError(f"query at wrong block {block_hash!r}")
            return [{"block": block_hash,
                     "changes": [[k, self.storage[k]] for k in keys if k in self.storage]}]
        if method == "state_call":
            name = params[0] if params else ""
            data = params[1] if len(params) > 1 else "0x"
            block_hash = params[2] if len(params) > 2 else block
            self._record(method, block_hash, params)
            if block_hash != self.block_hash:
                raise AssertionError(f"state_call at wrong block {block_hash!r}")
            if name.endswith("get_flow_params"):
                return self.flow_params_hex
            if name.endswith("get_all_credited_flow"):
                return enc_credited(self.flow_rows)
            if name.endswith("get_all_emission_gate_info"):
                return enc_gate_rows(self.gate_rows)
            if name.endswith("get_block_emission"):
                return "0x" + (500_000_000).to_bytes(8, "little").hex()
            if name.endswith("get_all_subnets_netuid"):
                return "0x" + (_compact(len(self.active_netuids)) + b"".join(
                    struct.pack("<H", n) for n in self.active_netuids)).hex()
            if name.endswith("get_subnet_emission_weights_v2"):
                netuid = int.from_bytes(bytes.fromhex(data[2:]), "little")
                value = self.weights_v2.get(netuid)
                return value if value is not None else "0x00"
            raise AssertionError(f"unexpected state_call {name}")
        raise AssertionError(f"unexpected rpc {method} {params}")

    # -- high-level helpers ----------------------------------------------
    def get_finalized_head(self):
        self._record("get_finalized_head", None, [])
        return self.finalized_head

    def get_head(self):
        self._record("get_head", None, [])
        return self.head

    def get_header(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_header", block, [block])
        if block == self.head:
            return {"number": self.block_number + 1, "hash": self.head,
                    "timestamp": self.timestamp_ms + 12000,
                    "spec_version": self.spec_version}
        if block in (None, self.block_hash):
            return {"number": self.block_number, "hash": self.block_hash,
                    "timestamp": self.timestamp_ms, "spec_version": self.spec_version}
        pin = self.block_pins.get(block)
        if pin:
            return dict(pin)
        raise AssertionError(f"unknown header {block!r}")

    get_block_header = get_header

    def get_block(self, block_hash=None, block=None):
        return self.get_header(block_hash=block_hash, block=block)

    def get_block_number(self, block_hash=None, block=None):
        return self.get_header(block_hash=block_hash, block=block)["number"]

    def get_runtime_version(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_runtime_version", block, [block])
        return {"specVersion": self.spec_version, "spec_version": self.spec_version}

    def get_block_timestamp(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_block_timestamp", block, [block])
        return self.timestamp_ms

    def get_block_timestamp_ms(self, block_hash=None, block=None):
        return self.get_block_timestamp(block_hash=block_hash, block=block)

    def get_active_netuids(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_active_netuids", block, [block])
        if block in self.active_by_block:
            return list(self.active_by_block[block])
        return list(self.active_netuids)

    def get_all_subnets_netuid(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_all_subnets_netuid", block, [block])
        if block in self.active_by_block:
            return list(self.active_by_block[block])
        return list(self.active_netuids)

    def get_flow_params(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_flow_params", block, [block])
        raw = self._dispatch("state_call", ["get_flow_params", "0x", block], block)
        return legacy_protocol._parse_flow_params(raw)

    def get_all_credited_flow(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_all_credited_flow", block, [block])
        raw = self._dispatch("state_call", ["get_all_credited_flow", "0x", block], block)
        return legacy_protocol._parse_credited_flows(raw)

    def get_all_emission_gate_info(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_all_emission_gate_info", block, [block])
        raw = self._dispatch("state_call", ["get_all_emission_gate_info", "0x", block], block)
        return legacy_protocol._parse_gate_infos(raw)

    def get_block_emission(self, block_hash=None, block=None):
        block = block_hash or block
        self._record("get_block_emission", block, [block])
        return 500_000_000

    def query_storage_at(self, keys, block_hash=None, block=None):
        block = block_hash or block
        self._record("state_queryStorageAt", block, [list(keys), block])
        if block != self.block_hash:
            raise AssertionError(f"query at wrong block {block!r}")
        return {k: self.storage[k] for k in keys if k in self.storage}

    def state_queryStorageAt(self, keys, block_hash=None, block=None):
        return self.query_storage_at(keys, block_hash=block_hash, block=block)

    def state_query_storage_at(self, keys, block_hash=None, block=None):
        return self.query_storage_at(keys, block_hash=block_hash, block=block)

    def get_subnet_emission_weights_v2(self, netuid, block_hash=None, block=None):
        block = block_hash or block
        self._record("state_call:get_subnet_emission_weights_v2", block, [netuid])
        value = self.weights_v2.get(int(netuid))
        return None if value is None else legacy_protocol._parse_emission_weights_v2(value)


class FakeSubtensor:
    """Async block-pinned fake of the AsyncSubtensor subset the worker uses."""

    DENIED_STORAGE = {
        "SubnetEmissionWeights", "SubnetEmissionEnabled", "MinerBurned",
        "BlockEmission", "EmissionGateBar",
    }
    DENIED_RUNTIME = {
        "get_all_credited_flow", "get_all_emission_gate_info", "get_flow_params",
        "get_block_emission", "get_all_subnets_netuid",
    }
    ALLOWED_STORAGE_VALUES = {
        "SubnetEmaTaoFlow": (1, {"bits": 0}),
        "SubnetTaoFlow": 2_000_000_000,
        "SubnetVolume": 3_000_000_000,
        "RegistrationsThisInterval": 4,
        "SubnetOwner": "5OwnerAccount",
        "SubnetOwnerHotkey": "5OwnerHotkey",
        "SubnetTaoInEmission": 1_000_000_000,
        "SubnetAlphaOutEmission": 2_000_000_000,
        "TotalStake": 9_000_000_000_000,
        "SubnetOwnerCut": 8300,
        "SubnetExcessTao": 5_000_000_000,
        "SubnetLocked": 6_000_000_000,
        "SubnetMovingPrice": 7_000_000_000,
        "SubnetProtocolFlow": 8_000_000_000,
        "Burn": 1_000_000_000,
        "SubnetTAO": 100_000_000_000,
        "SubnetAlphaIn": 200_000_000_000,
        "SubnetAlphaOut": 300_000_000_000,
        "TaoWeight": 1000,
    }

    def __init__(self, *, pin_number: int = BLOCK_NUMBER, pin_hash: str = BLOCK_HASH,
                 head_number: int = BLOCK_NUMBER + 1, head_hash: str = "0xhead",
                 weights_v2: dict | None = None, storage_values: dict | None = None,
                 metagraph_fails: bool = False, storage_raises: dict | None = None,
                 v2_raises: dict | None = None, delegate_take: float = 0.1):
        self.pin_number = pin_number
        self.pin_hash = pin_hash
        self.head_number = head_number
        self.head_hash = head_hash
        self.block = pin_number
        self.weights_v2 = weights_v2 if weights_v2 is not None else {
            0: {"weights": SN_PARTS, "root_baseline_share": 0,
                "root_share": 0, "gamma_shares": [], "created_via_lease": False},
            1: {"weights": SN_PARTS, "root_baseline_share": 0,
                "root_share": 0, "gamma_shares": [], "created_via_lease": False},
            2: {"weights": SN_PARTS, "root_baseline_share": 0,
                "root_share": 0, "gamma_shares": [], "created_via_lease": False},
        }
        self.storage_values = dict(self.ALLOWED_STORAGE_VALUES)
        if storage_values:
            self.storage_values.update(storage_values)
        self.metagraph_fails = metagraph_fails
        self.storage_raises = storage_raises or {}
        self.v2_raises = v2_raises or {}
        self.delegate_take = delegate_take
        self.init_kwargs: dict = {}
        self.calls: list[dict] = []
        self.substrate = _FakeSubstrate(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def _record(self, method: str, **kwargs):
        self.calls.append({"method": method, **kwargs})

    async def metagraph(self, netuid=None, block=None, block_hash=None, **kwargs):
        self._record("metagraph", netuid=netuid, block=block, block_hash=block_hash, **kwargs)
        if self.metagraph_fails:
            raise RuntimeError("metagraph unavailable")
        return FakeMetagraph(netuid=int(netuid), block=self.pin_number)

    async def get_subnet_hyperparameters(self, netuid=None, block=None, block_hash=None, **kwargs):
        self._record("get_subnet_hyperparameters", netuid=netuid, block=block, block_hash=block_hash)
        return SimpleNamespace(
            immunity_period=7200, tempo=360, max_validators=64,
            min_allowed_weights=1, activity_cutoff=5000, max_weight_limit=65535,
            min_burn=100000000, max_burn=100000000000, registration_allowed=True,
            commit_reveal_weights_enabled=False, liquid_alpha_enabled=True,
            bonds_moving_avg=900000, max_regs_per_block=1,
            target_regs_per_interval=2, adjustment_interval=112,
            weights_rate_limit=100, yuma_version=2,
        )

    async def get_subnet_price(self, netuid=None, block=None, block_hash=None, **kwargs):
        self._record("get_subnet_price", netuid=netuid, block=block, block_hash=block_hash)
        return 0.05

    async def get_delegate_take(self, hotkey=None, block=None, block_hash=None, **kwargs):
        self._record("get_delegate_take", hotkey=hotkey, block=block, block_hash=block_hash)
        return self.delegate_take

    async def get_subnet_emission_weights_v2(self, netuid=None, block=None,
                                             block_hash=None, **kwargs):
        self._record("get_subnet_emission_weights_v2", netuid=netuid,
                     block=block, block_hash=block_hash)
        if int(netuid) in self.v2_raises:
            raise self.v2_raises[int(netuid)]
        return self.weights_v2.get(int(netuid))

    async def get_all_credited_flow(self, *args, **kwargs):
        self._record("get_all_credited_flow", args=args, kwargs=kwargs)
        raise AssertionError("forbidden all-subnet call get_all_credited_flow")

    async def get_all_emission_gate_info(self, *args, **kwargs):
        self._record("get_all_emission_gate_info", args=args, kwargs=kwargs)
        raise AssertionError("forbidden all-subnet call get_all_emission_gate_info")

    async def get_flow_params(self, *args, **kwargs):
        self._record("get_flow_params", args=args, kwargs=kwargs)
        raise AssertionError("forbidden all-subnet call get_flow_params")

    async def get_block_emission(self, *args, **kwargs):
        self._record("get_block_emission", args=args, kwargs=kwargs)
        raise AssertionError("forbidden all-subnet call get_block_emission")

    async def get_all_subnets_netuid(self, *args, **kwargs):
        self._record("get_all_subnets_netuid", args=args, kwargs=kwargs)
        raise AssertionError("forbidden all-subnet call get_all_subnets_netuid")

    async def get_current_block(self):
        return self.head_number

    async def get_finalized_head(self):
        return self.pin_hash


class _FakeSubstrate:
    def __init__(self, parent: FakeSubtensor):
        self.parent = parent

    async def query(self, module=None, storage_function=None, params=None,
                    block=None, block_hash=None, **kwargs):
        parent = self.parent
        parent._record("storage", storage_function=storage_function,
                       params=list(params or []), block=block, block_hash=block_hash)
        if storage_function in parent.DENIED_STORAGE:
            raise AssertionError(f"forbidden global storage read {storage_function}")
        if storage_function in parent.storage_raises:
            raise parent.storage_raises[storage_function]
        return parent.storage_values.get(storage_function)

    async def runtime_call(self, module=None, method=None, params=None,
                           block=None, block_hash=None, **kwargs):
        parent = self.parent
        parent._record("runtime_call", method=method, params=list(params or []),
                       block=block, block_hash=block_hash)
        if method in parent.DENIED_RUNTIME:
            raise AssertionError(f"forbidden all-subnet runtime call {method}")
        if method == "get_subnet_emission_weights_v2":
            netuid = int((params or [0])[0])
            return parent.weights_v2.get(netuid)
        raise AssertionError(f"unexpected runtime call {method}")

    async def get_block_number(self):
        return self.parent.head_number

    async def get_block_hash(self, block_number):
        if int(block_number) == self.parent.pin_number:
            return self.parent.pin_hash
        return self.parent.head_hash

    def get_block_number_sync(self):
        return self.parent.head_number


class FakeMetagraph:
    def __init__(self, *, netuid: int = 1, block: int = BLOCK_NUMBER, n: int = 2,
                 owner_hotkey: str | None = None):
        self.netuid = netuid
        self.block = block
        self.n = n
        self.num_uids = n
        self.max_uids = 256
        self.blocks_since_last_step = 50
        self.hotkeys = [f"5Hot{netuid:03d}{i:04d}" for i in range(n)]
        self.owner_hotkey = owner_hotkey or self.hotkeys[-1]
        self.coldkeys = [f"5Cold{netuid:03d}{i:04d}" for i in range(n)]
        self.S = [100.0 + i for i in range(n)]
        self.I = [0.3, 0.1][:n]
        self.E = [0.5 + i * 0.1 for i in range(n)]
        self.C = [0.8] * n
        self.D = [0.5 if i == n - 1 else 0.0 for i in range(n)]
        self.Tv = [0.9 if i == n - 1 else 0.0 for i in range(n)]
        self.active = [True] * n
        self.AS = [50.0] * n
        self.TS = [150.0] * n
        self.block_at_registration = [1000 + i * 100 for i in range(n)]
        self.validator_permit = [i == n - 1 for i in range(n)]


def install_fake_subtensor(monkeypatch, fake: FakeSubtensor, archive_fake=None):
    """Patch the AsyncSubtensor factories used by collector/worker modules."""
    import importlib
    import bittensor

    def factory(*args, **kwargs):
        network = kwargs.get("network")
        if network is None and args and args[0] == "archive":
            network = "archive"
        if network == "archive":
            target = archive_fake if archive_fake is not None else fake
            calls = getattr(target, "archive_constructor_calls", None)
            if calls is None:
                calls = []
                target.archive_constructor_calls = calls
            calls.append((args, dict(kwargs)))
            return target
        fake.init_kwargs.update(kwargs)
        fake.init_kwargs["_args"] = args
        return fake

    monkeypatch.setattr(bittensor, "AsyncSubtensor", factory, raising=False)
    for name in ("src.subnet_collector.handler", "src.snapshot.worker",
                 "src.snapshot.pin", "src.snapshot.controller"):
        try:
            module = importlib.import_module(name)
        except Exception:
            continue
        if hasattr(module, "AsyncSubtensor"):
            monkeypatch.setattr(module, "AsyncSubtensor", factory, raising=False)


# ---------------------------------------------------------------------------
# AWS/moto harness
# ---------------------------------------------------------------------------


ENV = {
    "PIPELINE_ENV": "aws",
    "AWS_DEFAULT_REGION": "us-east-1",
    "AWS_REGION": "us-east-1",
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_SECURITY_TOKEN": "testing",
    "AWS_SESSION_TOKEN": "testing",
    "TABLE_NAME": TABLE_NAME,
    "BUCKET_NAME": DATA_BUCKET,
    "SITE_BUCKET_NAME": SITE_BUCKET,
    "PROCESS_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/tao-process-subnet",
    "COLLECTION_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/tao-collection",
    "COLLECTION_DLQ_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/tao-collection-dlq",
    "PROCESS_DLQ_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/tao-process-subnet-dlq",
    "TAO_COLLECTION_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/tao-collection",
    "TAO_COLLECTION_DLQ_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/tao-collection-dlq",
    "PROCESS_QUEUE_DLQ_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/tao-process-subnet-dlq",
    "SUBNET_PROCESSED_TOPIC_ARN": "",
    "CLOUDFRONT_DISTRIBUTION_ID": "",
}


def reset_module_caches() -> None:
    """Clear cached config/clients/module protocol caches between moto contexts."""
    import importlib
    try:
        from src import config as config_mod
        config_mod.reset_config()
    except Exception:
        pass
    for name in ("src.subnet_collector.handler", "src.processor.handler",
                 "src.finalizer.handler", "src.discovery", "src.discovery.handler",
                 "src.snapshot.controller", "src.snapshot.worker",
                 "src.snapshot.publication", "src.snapshot.liveness",
                 "src.snapshot.shadow", "src.snapshot.ledger"):
        try:
            module = importlib.import_module(name)
        except Exception:
            continue
        for attr in ("_config", "_state_manager", "_storage", "_sqs_client",
                     "_sns_client", "_scheduler_client", "_ledger", "_s3_client",
                     "_dynamodb_client", "_dynamo_client", "_table"):
            if hasattr(module, attr):
                try:
                    setattr(module, attr, None)
                except Exception:
                    pass
        cache = getattr(module, "_PROTOCOL_CACHE", None)
        if hasattr(cache, "clear"):
            try:
                cache.clear()
            except Exception:
                pass


def create_aws_resources():
    """Create the moto resources inside an active mock_aws context."""
    import boto3

    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    dynamodb.create_table(
        TableName=TABLE_NAME,
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"},
                   {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                              {"AttributeName": "SK", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=DATA_BUCKET)
    s3.create_bucket(Bucket=SITE_BUCKET)
    sqs = boto3.client("sqs", region_name="us-east-1")
    urls = {}
    for q in ("tao-collection", "tao-collection-dlq",
              "tao-process-subnet", "tao-process-subnet-dlq"):
        urls[q] = sqs.create_queue(QueueName=q)["QueueUrl"]
    return SimpleNamespace(
        dynamodb=dynamodb,
        table=dynamodb.Table(TABLE_NAME),
        s3=s3,
        sqs=sqs,
        queue_urls=urls,
        data_bucket=DATA_BUCKET,
        site_bucket=SITE_BUCKET,
    )


def _decimalize(value):
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _decimalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decimalize(v) for v in value]
    return value


def put_item(table, item: dict):
    table.put_item(Item=_decimalize(copy.deepcopy(item)))


CONFIG_DEFAULTS = {
    "mode": "on",
    "shadow_netuids": [0, 1, 24, 35, 44, 62, 109],
    "deadline_minutes": 300,
    "collect_max_attempts": 3,
    "process_max_attempts": 3,
    "lease_seconds": 45,
    "controller_lease_seconds": 120,
    "protocol_attempt_limit": 3,
    "max_staleness_hours": 26,
    "catch_up_cutoff_hour_utc": 12,
    "first_snapshot_grace_minutes": 60,
    "heartbeat_stale_minutes": 120,
    "force_legacy_reseed": False,
    "on_since": None,
}


def put_config(table, mode: str = "on", **overrides):
    item = {"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"}
    item.update(CONFIG_DEFAULTS)
    item["mode"] = mode
    item.update(overrides)
    put_item(table, item)
    return item


def make_snapshot_record(
    *,
    snapshot_id: str = SNAPSHOT_ID,
    cycle_key: str = CYCLE_KEY,
    cycle_date: str = CYCLE_DATE,
    kind: str = "full",
    mode: str = "production",
    state: str = "OPEN",
    netuids: Iterable[int] = (0, 1, 2),
    block_number: int = BLOCK_NUMBER,
    block_hash: str = BLOCK_HASH,
    block_timestamp: str = BLOCK_TIMESTAMP,
    protocol_sha256: str | None = None,
    protocol_key: str | None = None,
    succeeded_count: int = 0,
    failed_count: int = 0,
    collected_count: int = 0,
    deadline_at: int = DEADLINE_AT,
    created_at: str = SNAPSHOT_CREATED_AT,
    attempt_count: int = 0,
    lease_token: str | None = None,
    lease_expires_at: int | None = None,
    previous_snapshot_id: str | None = None,
    sealed_at: str | None = None,
    validation_status: str | None = None,
    publication_started_at: str | None = None,
    publish_eligible: bool | None = None,
    **extra,
) -> dict:
    netuids = sorted(int(n) for n in netuids)
    record = {
        "PK": f"SNAPSHOT#{snapshot_id}",
        "SK": "META",
        "snapshot_id": snapshot_id,
        "cycle_key": cycle_key,
        "cycle_date": cycle_date,
        "kind": kind,
        "mode": mode,
        "state": state,
        "state_entered_at": created_at,
        "updated_at": created_at,
        "state_version": 0,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "spec_version": SPEC_VERSION,
        "created_at": created_at,
        "protocol_key": protocol_key or f"snapshots/{snapshot_id}/protocol.json.gz",
        "protocol_sha256": protocol_sha256,
        "protocol_captured_at": created_at,
        "expected_count": len(netuids),
        "expected_sha256": expected_sha256(netuids),
        "expected_netuids": netuids,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
        "collected_count": collected_count,
        "attempt_count": attempt_count,
        "deadline_at": deadline_at,
        "publication_seq": int(cycle_key[:8] + cycle_key[9:11]),
        "publish_eligible": (kind == "full" and mode == "production") if publish_eligible is None else publish_eligible,
        "previous_snapshot_id": previous_snapshot_id,
    }
    for key, value in (("sealed_at", sealed_at), ("validation_status", validation_status),
                       ("publication_started_at", publication_started_at),
                       ("lease_token", lease_token), ("lease_expires_at", lease_expires_at)):
        if value is not None:
            record[key] = value
    record.update(extra)
    return record


def make_work_record(snapshot_id: str = SNAPSHOT_ID, netuid: int = 1,
                     state: str = "PENDING", **extra) -> dict:
    record = {
        "PK": f"SNAPSHOT#{snapshot_id}",
        "SK": f"WORK#{int(netuid):04d}",
        "snapshot_id": snapshot_id,
        "netuid": int(netuid),
        "state": state,
        "collect_attempts": 0,
        "collect_max_attempts": 3,
        "process_attempts": 0,
        "process_max_attempts": 3,
        "dispatch_count": 0,
        "dlq_sent": False,
        "source_block_number": BLOCK_NUMBER,
        "block_hash": BLOCK_HASH,
    }
    record.update(extra)
    return record


def seed_snapshot(table, record: dict, *, cycle_item: bool = True,
                  index_item: bool = True, full_day: bool = False):
    put_item(table, record)
    cycle = record["cycle_key"]
    if cycle_item:
        put_item(table, {"PK": f"SNAPSHOT_CYCLE#{cycle}", "SK": "META",
                         "snapshot_id": record["snapshot_id"],
                         "cycle_key": cycle})
    if index_item:
        put_item(table, {"PK": "SNAPSHOT_INDEX", "SK": cycle,
                         "snapshot_id": record["snapshot_id"],
                         "cycle_key": cycle})
    if full_day:
        put_item(table, {"PK": f"FULL_DAY#{record['cycle_date']}", "SK": "META",
                         "snapshot_id": record["snapshot_id"],
                         "cycle_key": cycle})
    return record


def seed_work(table, snapshot_id: str, netuid: int, state: str, **extra):
    record = make_work_record(snapshot_id, netuid, state, **extra)
    put_item(table, record)
    return record


def derived_metrics(
    netuid: int = 1,
    date: str = CYCLE_DATE,
    *,
    snapshot_id: str = SNAPSHOT_ID,
    block_number: int = BLOCK_NUMBER,
    block_hash: str = BLOCK_HASH,
    snapshot_created_at: str = SNAPSHOT_CREATED_AT,
    incentive_burn_status: str = "measured",
    incentive_burn: float | None = 0.25,
) -> dict:
    return {
        "metadata": {
            "netuid": netuid,
            "source_snapshot_date": date,
            "processed_at": snapshot_created_at,
            "computation_timestamp": snapshot_created_at,
            "source_block_number": block_number,
            "source_block_hash": block_hash,
            "snapshot_id": snapshot_id,
            "schema_version": "1.0.0",
            "pipeline_version": "1.0.0",
        },
        "data": {
            "deregistration_risk": [],
            "competitive_density": 0.3,
            "emission_trend": {
                "current_total_emission": 10.0,
                "previous_total_emission": 9.5,
                "change_percent": 0.05,
                "direction": "stable",
            },
            "roi_estimate": {
                "net_tao_yield_per_day": 0.5,
                "days_to_recoup": 10.0,
                "thirty_day_projected_tao": 14.0,
                "alpha_tao_rate": 0.05,
                "slippage_estimate_percent": 0.01,
                "hold_vs_swap_recommendation": "SWAP",
                "confidence": "LOW",
            },
            "reward_distribution": {
                "model": "PROPORTIONAL",
                "gini_coefficient": 0.3,
                "top_3_concentration": 0.4,
            },
            "taoflow_health": {
                "status": "HEALTHY",
                "net_staking_flow_tao": 0.0,
                "consecutive_negative_days": 0,
            },
            "churn": {
                "daily_churn_rate": 0.05,
                "new_registrations": 2,
                "deregistrations": 1,
                "average_miner_lifespan_blocks": 50000.0,
                "competition_trend": "STABLE",
            },
            "validator_landscape": {
                "active_validators": 10,
                "total_validator_stake": 50000.0,
                "top_1_stake_share": 0.2,
                "top_3_stake_share": 0.5,
                "concentrated": False,
                "net_tao_yield_per_validator_per_day": 0.1,
                "avg_vtrust": 0.85,
                "min_vtrust": 0.6,
            },
            "self_mining_risk": {
                "risk_score": 0.0,
                "signals": [],
                "earning_miners": 10,
                "active_validators": 10,
                "unique_coldkeys": 15,
            },
            "real_apy_percent": 5.0,
            "concentration_risk": {
                "risk": 0.0,
                "tier": "healthy",
                "active_validators": 10,
                "top_1_stake_share": 0.15,
            },
            "incentive_burn": incentive_burn,
            "incentive_burn_status": incentive_burn_status,
            "incentive_burn_block": block_number,
            "incentive_burn_source": "MinerBurned",
            "net_tao_flow_ema": 0.0,
            "price_trend_7d": 0.0,
            "price_volatility_7d": 0.0,
            "trend_direction": "stable",
            "registration_cost_tao": 1.0,
            "pool_tao_liquidity": 1000.0,
            "alpha_price": 0.05,
            "earning_miners_count": 2,
            "net_tao_yield": 0.5,
            "thirty_day_projection": 14.0,
            "days_to_recoup": 10.0,
            "root_proportion": 0.1,
            "alpha_apr_gross_percent": 30.0,
            "liquidity_warning": None,
            "emission_weights": _weights(SN_PARTS),
            "credited_flow": _credited_flow(netuid),
            "emission_gate_info": None,
            "gate_state": _gate_state(),
            "reward_model": {"model": "PROPORTIONAL"},
            "gini_coefficient": 0.3,
        },
    }


def seed_derived(s3, snapshot_id: str = SNAPSHOT_ID, netuid: int = 1,
                 doc: dict | None = None, *, bucket: str = DATA_BUCKET,
                 body: bytes | None = None):
    doc = doc if doc is not None else derived_metrics(netuid, snapshot_id=snapshot_id)
    data = body if body is not None else json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    key = f"snapshots/{snapshot_id}/derived/metrics/{netuid}.json"
    s3.put_object(Bucket=bucket, Key=key, Body=data)
    return key, sha256_hex(data), doc


def raw_chain_data(netuid: int, *, snapshot_id: str = SNAPSHOT_ID,
                   date: str = CYCLE_DATE, block_number: int = BLOCK_NUMBER,
                   block_hash: str = BLOCK_HASH, snapshot_created_at: str = SNAPSHOT_CREATED_AT,
                   subnet_tao_flow: int = 2_000_000_000, root_sparse: bool = False) -> dict:
    record = protocol_subnet_record(netuid, root_sparse=root_sparse)
    data = {
        "netuid": netuid,
        "subnet_ema_tao_flow": 0.0,
        "subnet_ema_tao_flow_last_block": 1,
        "subnet_tao_flow": subnet_tao_flow,
        "subnet_volume": 3.0,
        "registrations_this_interval": 4,
        "subnet_owner": "5OwnerAccount",
        "subnet_owner_hotkey": "5OwnerHotkey",
        "tao_in_emission_per_block": 1.0,
        "alpha_out_emission_per_block": 2.0,
        "block_emission_tao": 0.5,
        "total_network_stake": 9000.0,
        "subnet_owner_cut_pct": 0.1,
        "subnet_excess_tao": 5.0,
        "subnet_locked": 6.0,
        "subnet_moving_price_raw": "7000000000",
        "subnet_protocol_flow": 8_000_000_000,
        "gate_state": copy.deepcopy(_gate_state()),
        "emission_weights": copy.deepcopy(record["emission_weights"]),
        "subnet_emission_enabled": True,
        "credited_flow": copy.deepcopy(record["credited_flow"]),
        "emission_gate_info": copy.deepcopy(record["emission_gate_info"]),
        "incentive_burn": copy.deepcopy(record["incentive_burn"]),
        "emission_gate_bar": 0.1,
        "block_emission_tao": 0.5,
        "block_emission_storage_tao": 1.0,
        "protocol_block_number": block_number,
        "protocol_block_hash": block_hash,
        "block_emission_storage_stale": True,
    }
    if root_sparse:
        data["emission_weights"] = {"parts": SN_PARTS, "shares": _weights(SN_PARTS)["shares"],
                                    "sum": _weights(SN_PARTS)["sum"],
                                    "emission_weights_source": "v2"}
        data["quality_flags"] = ["emission_weights_storage_missing_root"]
    return {
        "metadata": {
            "netuid": netuid,
            "cycle_id": date,
            "collected_at": snapshot_created_at,
            "source_block_number": block_number,
            "source_block_hash": block_hash,
            "snapshot_id": snapshot_id,
        },
        "data": data,
    }


def raw_metagraph(netuid: int, *, snapshot_id: str = SNAPSHOT_ID,
                  date: str = CYCLE_DATE, block_number: int = BLOCK_NUMBER,
                  block_hash: str = BLOCK_HASH, snapshot_created_at: str = SNAPSHOT_CREATED_AT,
                  neurons: list | None = None) -> dict:
    base = FakeMetagraph(netuid=netuid)
    if neurons is None:
        neurons = [
            {
                "uid": i,
                "hotkey": base.hotkeys[i],
                "coldkey": base.coldkeys[i],
                "stake": base.S[i],
                "incentive": base.I[i],
                "emission": base.E[i],
                "consensus": base.C[i],
                "validator_trust": base.Tv[i],
                "dividends": base.D[i],
                "active": True,
                "alpha_stake": base.AS[i],
                "total_stake": base.TS[i],
                "block_at_registration": base.block_at_registration[i],
                "validator_permit": base.validator_permit[i],
                "delegate_take": 0.1,
            }
            for i in range(base.n)
        ]
    return {
        "metadata": {
            "netuid": netuid,
            "cycle_id": date,
            "collected_at": snapshot_created_at,
            "source_block_number": block_number,
            "source_block_hash": block_hash,
            "snapshot_id": snapshot_id,
            "neuron_count": len(neurons),
            "num_uids": len(neurons),
            "max_uids": 256,
            "blocks_since_last_step": 50,
            "owner_incentive_diagnostic": {
                "incentive": 0.1, "owner_uid": len(neurons) - 1,
                "owner_hotkey": base.owner_hotkey,
                "source_block_number": block_number, "status": "measured",
            },
            "data_quality": "ok",
        },
        "data": {"neurons": neurons},
    }


def seed_snapshot_raw(s3, snapshot_id: str = SNAPSHOT_ID, netuids: Iterable[int] = (0, 1, 2),
                      *, bucket: str = DATA_BUCKET, date: str = CYCLE_DATE,
                      block_number: int = BLOCK_NUMBER, block_hash: str = BLOCK_HASH,
                      snapshot_created_at: str = SNAPSHOT_CREATED_AT,
                      subnet_tao_flow: int = 2_000_000_000, root_sparse: bool = False):
    keys = {}
    for netuid in netuids:
        fams = {
            "metagraph": raw_metagraph(netuid, snapshot_id=snapshot_id, date=date,
                                       block_number=block_number, block_hash=block_hash,
                                       snapshot_created_at=snapshot_created_at),
            "hyperparameters": {
                "metadata": {"netuid": netuid, "cycle_id": date,
                             "collected_at": snapshot_created_at,
                             "snapshot_id": snapshot_id, "source_block_number": block_number,
                             "source_block_hash": block_hash},
                "data": {"immunity_period": 7200, "tempo": 360, "max_validators": 64,
                         "min_allowed_weights": 1, "activity_cutoff": 5000,
                         "max_weight_limit": 65535, "min_burn": 100000000,
                         "max_burn": 100000000000, "registration_allowed": True,
                         "commit_reveal_weights_enabled": False,
                         "liquid_alpha_enabled": True, "bonds_moving_avg": 900000,
                         "max_regs_per_block": 1, "target_regs_per_interval": 2,
                         "adjustment_interval": 112, "weights_rate_limit": 100,
                         "yuma_version": 2},
            },
            "alpha-prices": {
                "metadata": {"netuid": netuid, "cycle_id": date,
                             "collected_at": snapshot_created_at,
                             "snapshot_id": snapshot_id, "source_block_number": block_number,
                             "source_block_hash": block_hash},
                "data": {"netuid": netuid, "alpha_tao_price": 0.05,
                         "pool_tao_liquidity": 1000.0, "pool_alpha_liquidity": 20000.0,
                         "alpha_out": 300.0, "alpha_supply": 400.0,
                         "tao_weight": 0.5, "root_proportion": 0.1},
            },
            "registration-costs": {
                "metadata": {"netuid": netuid, "cycle_id": date,
                             "collected_at": snapshot_created_at,
                             "snapshot_id": snapshot_id, "source_block_number": block_number,
                             "source_block_hash": block_hash},
                "data": {"netuid": netuid, "registration_cost_rao": 1_000_000_000,
                         "registration_cost_tao": 1.0},
            },
            "chain-data": raw_chain_data(netuid, snapshot_id=snapshot_id, date=date,
                                         block_number=block_number, block_hash=block_hash,
                                         snapshot_created_at=snapshot_created_at,
                                         subnet_tao_flow=subnet_tao_flow,
                                         root_sparse=root_sparse),
        }
        for family, doc in fams.items():
            key = f"snapshot-raw/{snapshot_id}/{family}/{netuid}.json"
            s3.put_object(Bucket=bucket, Key=key,
                          Body=json.dumps(doc, sort_keys=True, separators=(",", ":")).encode())
            keys[(family, netuid)] = key
    return keys


def seed_market_history(table, netuid: int = 1, *, count: int = 3,
                        prices: Iterable[float] = (0.04, 0.05, 0.06),
                        start: str = "2026-12-24T00:00:00+00:00",
                        ttl: int = 2_000_000_000):
    from datetime import datetime, timedelta
    base = datetime.fromisoformat(start)
    prices = list(prices)[:count]
    for index, price in enumerate(prices):
        ts = (base + timedelta(days=index)).isoformat()
        put_item(table, {
            "PK": f"HISTORY#{netuid}", "SK": ts,
            "alpha_price": Decimal(str(price)), "pool_tao": Decimal("1000"),
            "block": BLOCK_NUMBER, "ttl": ttl,
        })


def seed_ready_snapshot(table, s3, *, kind: str = "full", mode: str = "production",
                        state: str = "AWAITING_WORKERS", netuids: Iterable[int] = (0, 1, 2),
                        snapshot_id: str = SNAPSHOT_ID, cycle_key: str = CYCLE_KEY,
                        cycle_date: str = CYCLE_DATE, block_number: int = BLOCK_NUMBER,
                        block_hash: str = BLOCK_HASH, protocol_payload: dict | None = None,
                        root_sparse: bool = False, published: bool = False,
                        previous_snapshot_id: str | None = None,
                        lease_token: str | None = None, lease_expires_at: int | None = None,
                        deadline_at: int = DEADLINE_AT, attempts: int = 1,
                        created_at: str = SNAPSHOT_CREATED_AT, index_item: bool = True):
    netuids = sorted(int(n) for n in netuids)
    payload = protocol_payload or protocol_payload_base(
        netuids=netuids, snapshot_id=snapshot_id, cycle_key=cycle_key,
        block_number=block_number, block_hash=block_hash, root_sparse=root_sparse,
    )
    body = protocol_gzip_bytes(payload)
    sha = sha256_hex(body)
    key = f"snapshots/{snapshot_id}/protocol.json.gz"
    s3.put_object(Bucket=DATA_BUCKET, Key=key, Body=body)
    record = make_snapshot_record(
        snapshot_id=snapshot_id, cycle_key=cycle_key, cycle_date=cycle_date,
        kind=kind, mode=mode, state=state, netuids=netuids,
        block_number=block_number, block_hash=block_hash,
        protocol_sha256=sha, created_at=created_at, attempt_count=attempts,
        deadline_at=deadline_at, previous_snapshot_id=previous_snapshot_id,
    )
    if lease_token:
        record["lease_token"] = lease_token
        record["lease_expires_at"] = lease_expires_at
    seed_snapshot(table, record, index_item=index_item)
    works = []
    for netuid in netuids:
        works.append(seed_work(table, snapshot_id, netuid, "PENDING",
                               dispatch_count=1,
                               source_block_number=block_number,
                               block_hash=block_hash))
    seed_snapshot_raw(s3, snapshot_id, netuids, date=cycle_date,
                      block_number=block_number, block_hash=block_hash,
                      snapshot_created_at=created_at, root_sparse=root_sparse)
    if published:
        put_item(table, {"PK": "SNAPSHOT_POINTER", "SK": "CURRENT",
                         "snapshot_id": snapshot_id, "cycle_key": cycle_key,
                         "publication_seq": int(cycle_key[:8] + cycle_key[9:11]),
                         "block_number": block_number, "block_hash": block_hash,
                         "published_at": created_at, "publication_sha256": "0" * 64})
    return record, works, payload


def protocol_payload_base(**kwargs):
    return protocol_payload(**kwargs)


def make_ready_all_succeeded(table, s3, *, netuids: Iterable[int] = (0, 1, 2),
                             snapshot_id: str = SNAPSHOT_ID,
                             cycle_key: str = CYCLE_KEY, cycle_date: str = CYCLE_DATE,
                             kind: str = "full", mode: str = "production",
                             state: str = "AWAITING_WORKERS",
                             block_number: int = BLOCK_NUMBER,
                             block_hash: str = BLOCK_HASH,
                             root_sparse: bool = False,
                             previous_snapshot_id: str | None = None,
                             deadline_at: int = DEADLINE_AT,
                             derived_override=None,
                             skip_derived_netuid: int | None = None,
                             index_item: bool = True):
    """Seed a snapshot whose work units are all SUCCEEDED with matching derived."""
    netuids = sorted(int(n) for n in netuids)
    record, works, payload = seed_ready_snapshot(
        table, s3, kind=kind, mode=mode, state=state, netuids=netuids,
        snapshot_id=snapshot_id, cycle_key=cycle_key, cycle_date=cycle_date,
        block_number=block_number, block_hash=block_hash, root_sparse=root_sparse,
        previous_snapshot_id=previous_snapshot_id, deadline_at=deadline_at,
        index_item=index_item)
    for netuid in netuids:
        if skip_derived_netuid == netuid:
            derived_sha = "0" * 64
            key = f"snapshots/{snapshot_id}/derived/metrics/{netuid}.json"
        else:
            doc = derived_metrics(netuid, cycle_date, snapshot_id=snapshot_id,
                                  block_number=block_number, block_hash=block_hash,
                                  snapshot_created_at=record["created_at"])
            if derived_override:
                doc = derived_override(doc, netuid) if callable(derived_override) else derived_override
            key, derived_sha, _ = seed_derived(s3, snapshot_id, netuid, doc)
        put_item(table, make_work_record(
            snapshot_id, netuid, "SUCCEEDED", collect_attempts=1, process_attempts=1,
            dispatch_count=1, derived_sha256=derived_sha, raw_sha256="a" * 64,
            source_block_number=block_number, block_hash=block_hash, quality="ok",
            quality_flags=[], failure_code=None, failure_source=None,
            collected_at=record["created_at"], processed_at=record["created_at"]))
    record["succeeded_count"] = len(netuids)
    put_item(table, record)
    return record, payload, netuids


def stable_site_keys():
    return [
        "data/rankings.json", "data/staking_rankings.json", "data/briefing.json",
        "data/metadata.json", "data/snapshot_status.json",
    ]


def fixture_ranking_row(netuid: int = 1) -> dict:
    """One compact live-shape ranking row: 31 required keys + optional owner_incentive."""
    return {
        "netuid": netuid,
        "attractiveness_score": 0.5,
        "real_apy_percent": 5.0,
        "alpha_apr_gross_percent": 30.0,
        "net_tao_yield": 0.5,
        "incentive_burn": 0.25,
        "net_tao_flow_ema": 0.0,
        "emission_trend": {"current_total_emission": 10.0,
                           "previous_total_emission": 9.5,
                           "change_percent": 0.05, "direction": "stable"},
        "pool_tao_liquidity": 1000.0,
        "earning_miners_count": 2,
        "reward_model": "PROPORTIONAL",
        "gini_coefficient": 0.3,
        "competitive_density": 0.3,
        "alpha_price": 0.05,
        "root_proportion": 0.1,
        "days_to_recoup": 10.0,
        "thirty_day_projection": 14.0,
        "registration_cost_tao": 1.0,
        "self_mining_risk": 0.0,
        "credited_flow": _credited_flow(netuid),
        "emission_gate_info": None,
        "emission_weights": _weights(SN_PARTS),
        "gate_state": _gate_state(),
        "concentration_risk": {"risk": 0.0, "tier": "healthy",
                               "active_validators": 10, "top_1_stake_share": 0.15},
        "price_trend_7d": 0.0,
        "price_volatility_7d": 0.0,
        "trend_direction": "stable",
        "incentive_burn_status": "measured",
        "incentive_burn_block": BLOCK_NUMBER,
        "incentive_burn_source": "MinerBurned",
        "liquidity_warning": None,
        "owner_incentive": 0.1,
    }


def manifest_payload(
    *,
    snapshot_id: str = SNAPSHOT_ID,
    cycle_key: str = CYCLE_KEY,
    cycle_date: str = CYCLE_DATE,
    kind: str = "full",
    mode: str = "production",
    sealed_at: str = "2026-12-27T01:05:22Z",
    block_number: int = BLOCK_NUMBER,
    block_hash: str = BLOCK_HASH,
    netuids: Iterable[int] = (0, 1, 2),
    results: list | None = None,
    counts: dict | None = None,
    validation: dict | None = None,
    observed_not_expected: list | None = None,
) -> dict:
    netuids = sorted(int(n) for n in netuids)
    if results is None:
        results = [
            {"netuid": n, "state": "succeeded", "collect_attempts": 1,
             "process_attempts": 1, "quality": "ok", "quality_flags": [],
             "derived_key": f"snapshots/{snapshot_id}/derived/metrics/{n}.json",
             "derived_sha256": "a" * 64, "source_block_number": block_number}
            for n in netuids
        ]
    if counts is None:
        succeeded = sum(1 for r in results if r.get("state") == "succeeded")
        failed = sum(1 for r in results if r.get("state") == "dead_lettered")
        counts = {"expected": len(netuids), "succeeded": succeeded,
                  "failed": failed, "missing": max(0, len(netuids) - succeeded - failed)}
    if validation is None:
        validation = {"status": "passed", "checks": ["block_identity",
                      "expected_identity", "coverage", "complete_results",
                      "result_present", "result_identity", "protocol_hash",
                      "required_fields", "protocol_field_set", "counts",
                      "hash_integrity", "ranking_rows", "freshness"],
                      "findings_count": 0}
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "snapshot_id": snapshot_id,
        "cycle_key": cycle_key,
        "cycle_date": cycle_date,
        "kind": kind,
        "mode": mode,
        "sealed_at": sealed_at,
        "block": {"number": block_number, "hash": block_hash,
                  "timestamp": BLOCK_TIMESTAMP, "spec_version": SPEC_VERSION},
        "protocol": {"key": f"snapshots/{snapshot_id}/protocol.json.gz",
                     "sha256": "b" * 64, "captured_at": CAPTURED_AT},
        "expected": {"count": len(netuids), "sha256": expected_sha256(netuids),
                     "netuids": netuids},
        "counts": counts,
        "results": results,
        "validation": validation,
        "notes": {"observed_not_expected": observed_not_expected or []},
    }


def sqs_work_body(snapshot_id: str = SNAPSHOT_ID, netuid: int = 1) -> str:
    return json.dumps({"v": 1, "kind": "snapshot_subnet_work",
                       "snapshot_id": snapshot_id, "netuid": int(netuid)},
                      separators=(",", ":"))


def sqs_process_body(snapshot_id: str = SNAPSHOT_ID, netuid: int = 1,
                     date: str = CYCLE_DATE) -> str:
    return json.dumps({"v": 1, "snapshot_id": snapshot_id, "netuid": int(netuid),
                       "date": date, "cycle_id": snapshot_id,
                       "trace_id": f"{snapshot_id}-{int(netuid)}"},
                      separators=(",", ":"))


def sqs_event(sqs_client, queue_url: str, body: str, *, message_id: str = "m-1",
              receive_count: int = 1, receipt_handle: str = "rh-1") -> dict:
    arn = sqs_client.get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    return {"Records": [{
        "messageId": message_id,
        "receiptHandle": receipt_handle,
        "body": body,
        "eventSource": "aws:sqs",
        "eventSourceARN": arn,
        "awsRegion": "us-east-1",
        "attributes": {
            "ApproximateReceiveCount": str(receive_count),
            "SentTimestamp": "1798329900000",
        },
        "messageAttributes": {},
        "md5OfBody": hashlib.md5(body.encode()).hexdigest(),
    }]}


def lambda_context(request_id: str = "req-1", remaining_ms: int = 30000):
    return SimpleNamespace(
        function_name="tao-test",
        aws_request_id=request_id,
        get_remaining_time_in_millis=lambda: remaining_ms,
        invoked_function_arn="arn:aws:lambda:us-east-1:123456789012:function:tao-test",
        memory_limit_in_mb=512,
    )


def decode_s3_json(s3, key: str, *, bucket: str = DATA_BUCKET):
    obj = s3.get_object(Bucket=bucket, Key=key)
    return json.loads(obj["Body"].read())


def finding_code(finding) -> str | None:
    if isinstance(finding, dict):
        return finding.get("code")
    return getattr(finding, "code", None)


def finding_netuid(finding):
    if isinstance(finding, dict):
        return finding.get("netuid")
    return getattr(finding, "netuid", None)


def status_of(result) -> str | None:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return result.get("status")
    return getattr(result, "status", None)


def findings_of(result) -> list:
    if isinstance(result, dict):
        return result.get("findings", []) or []
    return list(getattr(result, "findings", []) or [])


def crash_botocore(monkeypatch, predicate):
    """Patch botocore to raise once; caller supplies predicate(op, params, log)."""
    from botocore.client import BaseClient

    original = BaseClient._make_api_call
    state = {"operations": [], "tripped": False}

    def wrapper(self, operation_name, api_params):
        if predicate(operation_name, api_params, state):
            state["tripped"] = True
            raise RuntimeError(f"injected crash at {operation_name}")
        result = original(self, operation_name, api_params)
        state["operations"].append((operation_name, copy.deepcopy(api_params)))
        return result

    monkeypatch.setattr(BaseClient, "_make_api_call", wrapper)
    return state


def operations_of_kind(state, operation_name: str) -> list:
    return [p for op, p in state["operations"] if op == operation_name]


def put_objects_of_key(state, key: str) -> list:
    return [p for op, p in state["operations"]
            if op == "PutObject" and p.get("Key") == key]


# ---------------------------------------------------------------------------
# Fixture materialisation (run as a script, also used by tests)
# ---------------------------------------------------------------------------


def materialise_fixtures() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)

    light = protocol_payload()
    (FIXTURE_DIR / "protocol_light_small.json").write_text(
        json.dumps(light, indent=1, sort_keys=True) + "\n")
    (FIXTURE_DIR / "protocol_light_expected_sha.json").write_text(
        json.dumps({"expected_netuids": [0, 1, 2],
                    "expected_sha256": expected_sha256([0, 1, 2])}, indent=1) + "\n")
    (FIXTURE_DIR / "protocol_light_root_sparse.json").write_text(
        json.dumps(protocol_payload(root_sparse=True), indent=1, sort_keys=True) + "\n")

    meta = make_snapshot_record(state="OPEN", protocol_sha256=None)
    meta.pop("PK", None); meta.pop("SK", None)
    (FIXTURE_DIR / "snapshot_meta_open.json").write_text(
        json.dumps(meta, indent=1, sort_keys=True) + "\n")

    work = make_work_record(state="PENDING", dispatch_count=0)
    work.pop("PK", None); work.pop("SK", None)
    (FIXTURE_DIR / "work_unit_pending.json").write_text(
        json.dumps(work, indent=1, sort_keys=True) + "\n")

    complete = manifest_payload()
    (FIXTURE_DIR / "manifest_complete.json").write_text(
        json.dumps(complete, indent=1, sort_keys=True) + "\n")

    partial_results = [
        dict(complete["results"][0]),
        {"netuid": 1, "state": "succeeded", "collect_attempts": 1,
         "process_attempts": 1, "quality": "ok", "quality_flags": [],
         "derived_key": f"snapshots/{SNAPSHOT_ID}/derived/metrics/1.json",
         "derived_sha256": "a" * 64, "source_block_number": BLOCK_NUMBER},
        {"netuid": 2, "state": "dead_lettered", "collect_attempts": 3,
         "process_attempts": 0, "quality": "degraded", "quality_flags": [],
         "derived_key": None, "failure_code": "deadline_exceeded",
         "failure_source": "deadline"},
    ]
    partial = manifest_payload(results=partial_results, counts={
        "expected": 3, "succeeded": 2, "failed": 1, "missing": 0})
    partial["notes"]["missing"] = [{"netuid": 2, "reason_code": "deadline_exceeded"}]
    (FIXTURE_DIR / "manifest_partial_missing_62.json").write_text(
        json.dumps(partial, indent=1, sort_keys=True) + "\n")

    invalid_results = [dict(r) for r in complete["results"]]
    invalid_results[1]["source_block_number"] = BLOCK_NUMBER + 1
    invalid = manifest_payload(results=invalid_results, validation={
        "status": "failed", "checks": ["result_identity"], "findings_count": 1,
        "findings": [{"code": "result_block_mismatch", "netuid": 1}]})
    (FIXTURE_DIR / "manifest_invalid.json").write_text(
        json.dumps(invalid, indent=1, sort_keys=True) + "\n")

    legacy = derived_metrics(1)
    (FIXTURE_DIR / "legacy_derived_parity.json").write_text(
        json.dumps(legacy, indent=1, sort_keys=True) + "\n")

    (FIXTURE_DIR / "sqs_work_message.json").write_text(
        json.dumps({"v": 1, "kind": "snapshot_subnet_work",
                    "snapshot_id": SNAPSHOT_ID, "netuid": 1}) + "\n")
    (FIXTURE_DIR / "sqs_process_message.json").write_text(
        json.dumps({"v": 1, "snapshot_id": SNAPSHOT_ID, "netuid": 1,
                    "date": CYCLE_DATE, "cycle_id": SNAPSHOT_ID,
                    "trace_id": f"{SNAPSHOT_ID}-1"}) + "\n")

    rows = [fixture_ranking_row(n) for n in range(145)]
    ranking = {"PK": "RANKING", "SK": "LATEST", "date": CYCLE_DATE,
               "last_updated": SNAPSHOT_CREATED_AT, "ranked_subnets": rows,
               "snapshot_id": SNAPSHOT_ID, "block_number": BLOCK_NUMBER}
    (FIXTURE_DIR / "ranking_item_145rows_fixture.json").write_text(
        json.dumps(ranking, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    materialise_fixtures()
