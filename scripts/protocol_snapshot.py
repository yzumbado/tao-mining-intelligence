#!/usr/bin/env python3
"""Read-only Bittensor v440-v602 protocol snapshot from public Finney RPC.

The snapshot pins one block, then reads the runtime version, the v509 flow and
emission-gate parameters (SubnetInfoRuntimeApi.get_flow_params), every subnet's
SubnetEmissionWeights, v509 credited flow rows (get_all_credited_flow), the
three-stage emission gate view (get_all_emission_gate_info), and the raw
FlowNet / FlowUnmatured / SubnetInitialFunding storage values. It also reads
the issuance-derived get_block_emission value next to the stale BlockEmission
storage item.

The output is deterministic JSON (sorted keys, subnets sorted by netuid) with a
field-source map naming the exact RPC / runtime API / storage item behind each
field. It needs no AWS credentials and writes only under output/.

Usage:
    python scripts/protocol_snapshot.py
    python scripts/protocol_snapshot.py --rpc https://entrypoint-finney.opentensor.ai \
        --output output/protocol-snapshot.json

The v509 flow gate is currently OFF while the price gate and maturity lambda
are ON. flow_rank is still reported for every eligible subnet by the read-only
view; it only affects emission when FlowGateEnabled is true. Always keep the
gate_state block with any analysis that uses flow_rank, final_weight or the
emission weights: the state is a point-in-time chain observation.
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import xxhash

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "lambda"))

from src.chain_values import (  # noqa: E402
    EMISSION_WEIGHT_SLOTS,
    decode_credited_flow,
    decode_emission_gate_info,
    decode_emission_weights,
    decode_emission_weights_v2,
    decode_flow_params,
    decode_i96f32,
    decode_miner_burned,
    decode_u64f64,
    to_int,
)

DEFAULT_RPC_URL = "https://entrypoint-finney.opentensor.ai"
DEFAULT_OUTPUT = PROJECT_ROOT / "output" / "protocol-snapshot.json"
SCHEMA_VERSION = "1.0.0"
RUNTIME_API = "SubnetInfoRuntimeApi"


class RpcError(RuntimeError):
    """A JSON-RPC error response (as opposed to a transport failure)."""


# ---------------------------------------------------------------------------
# JSON-RPC and storage keys
# ---------------------------------------------------------------------------


def rpc(url: str, method: str, params: list | None = None, *,
        timeout: int = 90, retries: int = 3) -> Any:
    """Call one JSON-RPC method, retrying transport/timeout failures only."""
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or []
    }).encode()
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            request = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json",
                         "User-Agent": "tao-protocol-snapshot/1.0"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = json.loads(response.read())
            if "error" in body:
                raise RpcError(f"{method} failed: {body['error']}")
            return body.get("result")
        except RpcError:
            raise
        except urllib.error.HTTPError as exc:
            # Finney answers 429 when a burst is too wide. Back off, then retry.
            last_error = exc
            if attempt == retries:
                raise
            time.sleep(max(3.0 * (attempt + 1), 10.0 if exc.code == 429 else 1.5))
        except (urllib.error.URLError, TimeoutError, OSError,
                json.JSONDecodeError) as exc:
            last_error = exc
            if attempt == retries:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise last_error  # pragma: no cover


def _twox128(data: bytes) -> bytes:
    """Substrate twox128: two xxHash64 lanes, little-endian, seeds 0 and 1."""
    return (xxhash.xxh64(data, seed=0).intdigest().to_bytes(8, "little") +
            xxhash.xxh64(data, seed=1).intdigest().to_bytes(8, "little"))


def storage_key(module: str, item: str, netuid: int | None = None) -> str:
    """Return a storage key for an Identity-hasher map or StorageValue."""
    key = _twox128(module.encode()) + _twox128(item.encode())
    if netuid is not None:
        key += struct.pack("<H", netuid)
    return "0x" + key.hex()


def _state_call(url: str, method: str, data: str, block_hash: str) -> str:
    result = rpc(url, "state_call", [f"{RUNTIME_API}_{method}", data, block_hash])
    if not isinstance(result, str):
        raise RpcError(f"empty state_call result for {method}")
    return result


def _query_storage_at(url: str, keys: list[str], block_hash: str) -> dict[str, str | None]:
    """Read many storage keys at one pinned block via state_queryStorageAt."""
    result = rpc(url, "state_queryStorageAt", [keys, block_hash])
    if not isinstance(result, list) or not result:
        raise RpcError("state_queryStorageAt returned no result")
    chosen = None
    for item in result:
        if item.get("block") == block_hash:
            chosen = item
            break
    if chosen is None:
        # Older nodes can ignore the at argument; refuse a different block.
        raise RpcError(
            "state_queryStorageAt did not answer at the pinned block: "
            f"{[item.get('block') for item in result]}")
    return {entry[0]: entry[1] for entry in chosen.get("changes", [])}


# ---------------------------------------------------------------------------
# Minimal SCALE readers for the v602 runtime API return types
# ---------------------------------------------------------------------------


class ScaleReader:
    """Tiny little-endian SCALE reader for the fixed v602 API shapes."""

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


def _parse_flow_params(raw: str) -> dict:
    """Decode FlowParams from SubnetInfoRuntimeApi.get_flow_params (v602 layout)."""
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


def _parse_credited_flows(raw: str) -> list[dict]:
    """Decode Vec<(NetUid, i128, u128, i128, u16)> from get_all_credited_flow."""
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
            (netuid, net_rao, unmatured_bits, credited_bits, flow_rank)
        ))
    if r.remaining:
        raise ValueError(f"credited flow payload has {r.remaining} trailing bytes")
    return rows


def _parse_gate_infos(raw: str) -> list[dict]:
    """Decode Vec<EmissionGateInfo> from get_all_emission_gate_info."""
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
        raise ValueError(f"emission gate payload has {r.remaining} trailing bytes")
    return rows


def _parse_emission_weights_v2(raw: str) -> dict | None:
    """Decode Option<SubnetEmissionWeightsInfoV2> from state_call."""
    r = ScaleReader(_hex_bytes(raw))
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
        raise ValueError(f"emission weights payload has {r.remaining} trailing bytes")
    return decode_emission_weights_v2(api)


def _parse_emission_weights_vec(raw: str) -> list[int]:
    """Decode SubnetEmissionWeights storage: Vec<u64>, five parts of u64::MAX."""
    r = ScaleReader(_hex_bytes(raw))
    parts = [r.u64() for _ in range(r.compact())]
    if r.remaining:
        raise ValueError("emission weights storage has trailing bytes")
    return parts


def _parse_flow_unmatured(raw: str) -> dict:
    """Decode FlowUnmatured: ((U64F64, U64F64), U64F64, U64F64, u64)."""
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


def _parse_initial_funding(raw: str) -> dict | None:
    """Decode the stored (u64 RAO, (U64F64 clock, U64F64 clock)).

    SubnetInitialFunding is declared with OptionQuery: the Option is the
    storage API's missing-value convention, not a leading SCALE tag, so a
    present value is the raw 40-byte tuple.
    """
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



def _parse_miner_burned(raw: str | None) -> tuple[int, float] | None:
    """Decode SubtensorModule.MinerBurned[netuid] (U96F32, 32 frac bits).

    The raw storage value is the 16-byte little-endian U96F32 bits; the share
    is bits / 2**32. None means the key is absent (status missing, never 0).
    """
    if not raw:
        return None
    data = _hex_bytes(raw)
    if not data:
        return None
    bits = int.from_bytes(data, "little")
    return decode_miner_burned({"bits": bits})


def _account_from_raw(raw: str | None) -> bytes | None:
    """Return the 32-byte AccountId inside a SubnetOwnerHotkey value."""
    if not raw:
        return None
    account = _hex_bytes(raw)
    return account if len(account) == 32 else None


def _uids_storage_key(netuid: int, account: bytes) -> str:
    """Storage key for Uids[netuid][AccountId] (Identity, Blake2_128Concat)."""
    import hashlib
    prefix = _twox128(b"SubtensorModule") + _twox128(b"Uids")
    digest = hashlib.blake2b(account, digest_size=16).digest()
    return "0x" + (prefix + struct.pack("<H", netuid) + digest + account).hex()


def _incentive_storage_keys(netuid: int) -> list[str]:
    """Candidate storage keys for the main-mechanism Incentive[netuid] vector.

    v602 Incentive is a (netuid, mechanism) map whose main mechanism index is
    the subnet's own netuid. Older layouts use a plain netuid map; both
    candidates are queried and the first decodable Vec<u16> wins.
    """
    base = _twox128(b"SubtensorModule") + _twox128(b"Incentive")
    return [
        "0x" + (base + struct.pack("<HH", netuid, netuid)).hex(),
        "0x" + (base + struct.pack("<H", netuid)).hex(),
    ]


def _parse_u16_vec(raw: str | None) -> list[int] | None:
    """Decode a SCALE Vec<u16> (the Incentive vector for one mechanism)."""
    if not raw:
        return None
    try:
        reader = ScaleReader(_hex_bytes(raw))
        count = reader.compact()
        if count > 100_000:
            return None
        return [reader.u16() for _ in range(count)]
    except (ValueError, IndexError):
        return None


def _ss58_or_hex(account: bytes | None) -> str | None:
    if account is None:
        return None
    try:
        from scalecodec.utils.ss58 import ss58_encode
        return ss58_encode(account, 42)
    except Exception:
        return "0x" + account.hex()


def _decode_bool_storage(raw: str | None) -> bool:
    """Decode a bool storage read; absent SubnetEmissionEnabled means True."""
    if raw is None:
        return True
    return bool(int(raw, 16))


# ---------------------------------------------------------------------------
# Field sources
# ---------------------------------------------------------------------------


def _field_sources() -> dict[str, str]:
    """Exact RPC / runtime API / storage source for every snapshot field."""
    sources = {
        "chain.block_number": "chain_getHeader.number (hex -> int), latest, then pinned",
        "chain.block_hash": "chain_getBlockHash(block_number)",
        "chain.block_timestamp": "state_getStorage Timestamp.Now (u64 milliseconds, little-endian) at block_hash",
        "chain.spec_name": "state_getRuntimeVersion(block_hash).specName",
        "chain.spec_version": "state_getRuntimeVersion(block_hash).specVersion",
        "chain.impl_name": "state_getRuntimeVersion(block_hash).implName",
        "chain.impl_version": "state_getRuntimeVersion(block_hash).implVersion",
        "chain.transaction_version": "state_getRuntimeVersion(block_hash).transactionVersion",
        "chain.state_version": "state_getRuntimeVersion(block_hash).stateVersion",
        "gate_state.*": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams fields; see individual entries below",
        "gate_state.flow_gate_enabled": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.flow_gate_enabled (bool, Stage 3 master switch)",
        "gate_state.price_gate_enabled": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.price_gate_enabled (bool, v440 Hill price gate)",
        "gate_state.flow_price_maturity_lambda": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.price_maturity_lambda (U64F64 bits / 2^64)",
        "gate_state.flow_gate_temperature": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.temperature (U64F64 bits / 2^64, rank units)",
        "gate_state.emission_bar_rank": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.bar_rank (u16, K)",
        "gate_state.emission_bar_quantile": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.bar_quantile (U64F64 bits / 2^64)",
        "gate_state.emission_gate_exponent": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.gate_exponent (U64F64 bits / 2^64, Hill h)",
        "gate_state.flow_decay_rate": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.decay_rate (blocks)",
        "gate_state.flow_maturity_rate": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.maturity_rate (blocks)",
        "gate_state.flow_start_block": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.start_block (Option<u64>)",
        "gate_state.flow_burn_bonus_bps": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.burn_bonus_bps",
        "gate_state.flow_lock_bonus_bps": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.flow_lock_bonus_bps",
        "gate_state.flow_short_min_hold": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.short_min_hold (blocks)",
        "gate_state.flow_cover_cap_bps": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.cover_cap_bps",
        "gate_state.flow_pending_cover_bps": "state_call SubnetInfoRuntimeApi_get_flow_params -> FlowParams.pending_cover_bps",
        "gate_state.emission_gate_bar": "state_getStorage SubtensorModule.EmissionGateBar[netuid?] -> StorageValue U64F64 bits / 2^64 (v440 price gate bar theta)",
        "gate_state.block_emission_tao": "state_call SubnetInfoRuntimeApi_get_block_emission -> TaoBalance RAO / 1e9 (issuance-derived, live 0.5 TAO/block)",
        "gate_state.block_emission_storage_tao": "state_getStorage SubtensorModule.BlockEmission -> u64 RAO / 1e9 (STALE legacy storage item; 1.0 TAO/block)",
        "gate_state.block_emission_storage_stale": "derived: block_emission_tao and block_emission_storage_tao differ by > 1e-9 TAO",
        "gate_state.raw_bits.*": "raw U64F64 bits as returned by get_flow_params before / 2^64",
        "gate_state.flow_params_source": "SubnetInfoRuntimeApi.get_flow_params (state_call) at block_hash; see rust pallet_subtensor/rpc_info/flow_info.rs FlowParams",
        "subnets[].netuid": "state_call SubnetInfoRuntimeApi_get_all_credited_flow row[0] (NetUid u16)",
        "subnets[].subnet_emission_enabled": "state_getStorage SubtensorModule.SubnetEmissionEnabled[netuid] bool; absent key uses the chain default true",
        "subnets[].incentive_burn.bits": "state_getStorage SubtensorModule.MinerBurned[netuid] at block_hash -> U96F32 bits (unrounded integer)",
        "subnets[].incentive_burn.burn_share": "SubtensorModule.MinerBurned[netuid] U96F32 bits / 2**32, rounded 4 dp (the current Incentive Burn; NOT owner incentive)",
        "subnets[].incentive_burn.source_block_number": "the snapshot pinned block number (same block_hash as every other snapshot read)",
        "subnets[].incentive_burn.status": "measured when MinerBurned[netuid] exists at block_hash, else missing (never zero-filled)",
        "subnets[].owner_incentive_diagnostic.incentive": "SubnetOwnerHotkey -> Uids[netuid][account] -> Incentive[netuid] main mechanism vector[owner_uid] / 65535 (diagnostic only, never the burn)",
        "subnets[].owner_incentive_diagnostic.owner_uid": "Uids double map (Identity netuid + Blake2_128Concat AccountId -> u16) at block_hash",
        "subnets[].owner_incentive_diagnostic.owner_hotkey": "SubtensorModule.SubnetOwnerHotkey[netuid] at block_hash",
        "subnets[].owner_incentive_diagnostic.source_block_number": "the snapshot pinned block number",
        "summary.incentive_burn_measured_count": "count of subnets with incentive_burn.status == measured",
        "summary.incentive_burn_missing_netuids": "netuids whose MinerBurned key was absent at the pinned block",
        "subnets[].emission_weights.parts": "state_getStorage SubtensorModule.SubnetEmissionWeights[netuid] -> Vec<u64> = [burn, recycle, owner, validator, miner] parts of u64::MAX; cross-checked against get_subnet_emission_weights_v2.weights",
        "subnets[].emission_weights.shares": "parts / u64::MAX (u64::MAX = 18446744073709551615); sum is 1 minus gamma shares (not renormalised)",
        "subnets[].emission_weights.root_baseline_share": "state_call SubnetInfoRuntimeApi_get_subnet_emission_weights_v2 -> root_baseline_share / u64::MAX",
        "subnets[].emission_weights.root_share": "state_call SubnetInfoRuntimeApi_get_subnet_emission_weights_v2 -> root_share / u64::MAX = min(validator slot, baseline) paid root off the top",
        "subnets[].emission_weights.validator_alpha_share": "derived: (validator - root_share) parts / u64::MAX (fraction of total subnet emission paid to alpha validators)",
        "subnets[].emission_weights.validator_alpha_share_of_slot": "derived: (validator - root_share) / validator from get_subnet_emission_weights_v2 (APR alpha share of the validator slot)",
        "subnets[].emission_weights.gamma_shares": "state_call SubnetInfoRuntimeApi_get_subnet_emission_weights_v2 -> gamma_shares [(target netuid, parts / u64::MAX)]",
        "subnets[].emission_weights.gamma_share": "sum(gamma_shares parts) / u64::MAX",
        "subnets[].emission_weights.actual_shares": "derived paid split: burn/recycle/owner/miner slots, validator = validator_alpha_share, root = root_share, gamma = gamma_share (sums to ~1)",
        "subnets[].emission_weights.created_via_lease": "state_call SubnetInfoRuntimeApi_get_subnet_emission_weights_v2 -> created_via_lease",
        "subnets[].emission_weights.is_default": "derived heuristic: zero burn/recycle/gamma and shares equal 18/41/41 within 1e-4",
        "subnets[].credited_flow.netuid": "state_call SubnetInfoRuntimeApi_get_all_credited_flow row[0]",
        "subnets[].credited_flow.flow_net_rao": "state_call SubnetInfoRuntimeApi_get_all_credited_flow row[1] (N: signed decayed FlowNet RAO, i128)",
        "subnets[].credited_flow.flow_net_tao": "row[1] / 1e9",
        "subnets[].credited_flow.unmatured_bits": "state_call SubnetInfoRuntimeApi_get_all_credited_flow row[2] (u128 U64F64 bits)",
        "subnets[].credited_flow.unmatured_rao": "row[2] U64F64 bits / 2^64 (withheld + covers, RAO)",
        "subnets[].credited_flow.credited_flow_bits": "state_call SubnetInfoRuntimeApi_get_all_credited_flow row[3] (i128 I96F32 bits, signed)",
        "subnets[].credited_flow.credited_flow_rao": "row[3] I96F32 bits / 2^32 with two's-complement sign (R = N - U, RAO)",
        "subnets[].credited_flow.credited_flow_tao": "credited_flow_rao / 1e9",
        "subnets[].credited_flow.flow_rank": "state_call SubnetInfoRuntimeApi_get_all_credited_flow row[4] (1-based rank; 0 = unranked; populated even when flow gate is off)",
        "subnets[].emission_gate_info.netuid": "state_call SubnetInfoRuntimeApi_get_all_emission_gate_info -> EmissionGateInfo.netuid",
        "subnets[].emission_gate_info.raw_price": "get_all_emission_gate_info -> raw_price U64F64 bits / 2^64 (moving alpha price, TAO per alpha)",
        "subnets[].emission_gate_info.unmatured_u_rao": "get_all_emission_gate_info -> unmatured_u U64F64 bits / 2^64 (RAO)",
        "subnets[].emission_gate_info.initial_funding_u_rao": "get_all_emission_gate_info -> initial_funding_u U64F64 bits / 2^64 (RAO)",
        "subnets[].emission_gate_info.effective_price": "get_all_emission_gate_info -> effective_price U64F64 bits / 2^64 (after maturity discount, TAO per alpha)",
        "subnets[].emission_gate_info.price_gate_mult": "get_all_emission_gate_info -> price_gate_mult U64F64 bits / 2^64 (dimensionless, 0..1)",
        "subnets[].emission_gate_info.flow_rank": "get_all_emission_gate_info -> flow_rank (u16, informational while FlowGateEnabled=false)",
        "subnets[].emission_gate_info.flow_gate_mult": "get_all_emission_gate_info -> flow_gate_mult U64F64 bits / 2^64 (1.0 while flow gate is off)",
        "subnets[].emission_gate_info.final_weight": "get_all_emission_gate_info -> final_weight U64F64 bits / 2^64 (read-only view of post-gate normalized emission share)",
        "subnets[].emission_gate_info.raw_bits.*": "raw u128 U64F64 bits from get_all_emission_gate_info before / 2^64",
        "subnets[].flow_net_storage_rao": "state_getStorage SubtensorModule.FlowNet[netuid] (signed i128 RAO, decayed at last write; the runtime N is decayed to the snapshot block)",
        "subnets[].flow_unmatured_storage.*": "state_getStorage SubtensorModule.FlowUnmatured[netuid] -> Unmatured {last: (U64F64,U64F64), withheld: U64F64, covers: U64F64, new_covers: u64}; clocks and withheld/covers are /2^64, new_covers is RAO",
        "subnets[].subnet_initial_funding": "state_getStorage SubtensorModule.SubnetInitialFunding[netuid] -> Option<(amount u64 RAO, (decay U64F64 clock, maturity U64F64 clock))>; null if never set",
        "summary.*": "derived by this script from the per-subnet records (no additional chain source)",
        "schema_version": "constant of this snapshot writer",
        "captured_at": "local UTC clock at the time the snapshot JSON was written",
        "generated_at": "same as captured_at",
        "timestamp": "same as captured_at (snapshot write time); block time is block.timestamp / block_timestamp",
        "block.number": "same as block_number (chain_getHeader.number, hex -> int)",
        "block.hash": "same as block_hash (chain_getBlockHash(block_number))",
        "block.timestamp": "same as block_timestamp (Timestamp.Now storage, u64 ms -> UTC ISO)",
        "block.timestamp_ms": "same as block_timestamp_ms (Timestamp.Now storage, u64 ms)",
        "rpc_url": "command line/environment endpoint that served all reads",
    }
    return sources


# ---------------------------------------------------------------------------
# Snapshot assembly
# ---------------------------------------------------------------------------


def build_snapshot(rpc_url: str) -> dict:
    """Build the full protocol snapshot at one pinned block."""
    latest_header = rpc(rpc_url, "chain_getHeader")
    block_number = int(latest_header["number"], 16)
    block_hash = rpc(rpc_url, "chain_getBlockHash", [block_number])
    if not block_hash:
        raise RpcError(f"chain_getBlockHash returned no hash for block {block_number}")
    header = rpc(rpc_url, "chain_getHeader", [block_hash])
    if int(header["number"], 16) != block_number:
        raise RpcError("pinned block header number does not match block_number")

    runtime_version = rpc(rpc_url, "state_getRuntimeVersion", [block_hash])

    # Snapshot-time timestamp (block timestamp, not wall clock): Timestamp.Now.
    timestamp_raw = rpc(rpc_url, "state_getStorage",
                        [storage_key("Timestamp", "Now"), block_hash])
    block_timestamp_ms = (int.from_bytes(_hex_bytes(timestamp_raw), "little")
                          if timestamp_raw else None)
    block_timestamp = (
        datetime.fromtimestamp(block_timestamp_ms / 1000, tz=timezone.utc).isoformat()
        if block_timestamp_ms is not None else None
    )

    flow_params = _parse_flow_params(
        _state_call(rpc_url, "get_flow_params", "0x", block_hash))
    credited_rows = _parse_credited_flows(
        _state_call(rpc_url, "get_all_credited_flow", "0x", block_hash))
    gate_rows = _parse_gate_infos(
        _state_call(rpc_url, "get_all_emission_gate_info", "0x", block_hash))
    block_emission_hex = _state_call(rpc_url, "get_block_emission", "0x", block_hash)

    netuids = sorted(row["netuid"] for row in credited_rows if row is not None)
    if len(netuids) != len(set(netuids)):
        raise RpcError("duplicate netuids in get_all_credited_flow")
    credited_by_netuid = {row["netuid"]: row for row in credited_rows if row}
    gate_by_netuid = {row["netuid"]: row for row in gate_rows if row}

    # One batch storage read at the pinned block: all subnet weights, flow
    # storage and the global emission-gate bar.
    keys = []
    for netuid in netuids:
        keys.append(storage_key("SubtensorModule", "SubnetEmissionWeights", netuid))
        keys.append(storage_key("SubtensorModule", "SubnetEmissionEnabled", netuid))
        keys.append(storage_key("SubtensorModule", "FlowNet", netuid))
        keys.append(storage_key("SubtensorModule", "FlowUnmatured", netuid))
        keys.append(storage_key("SubtensorModule", "SubnetInitialFunding", netuid))
        # MinerBurned is the current Incentive Burn (U96F32 bits / 2**32).
        keys.append(storage_key("SubtensorModule", "MinerBurned", netuid))
        # Owner hotkey for the separate owner_incentive_diagnostic only.
        keys.append(storage_key("SubtensorModule", "SubnetOwnerHotkey", netuid))
    gate_bar_key = storage_key("SubtensorModule", "EmissionGateBar")
    block_emission_storage_key = storage_key("SubtensorModule", "BlockEmission")
    keys += [gate_bar_key, block_emission_storage_key]
    changes = _query_storage_at(rpc_url, keys, block_hash)

    def value(key: str) -> str | None:
        raw = changes.get(key)
        return raw if raw and raw != "0x" else None

    # Per-subnet v2 emission weight info has no all-subnet batch API. One
    # state_call per netuid in a thread pool, all pinned to the same block.
    def fetch_weights_v2(netuid: int) -> dict | None:
        data = "0x" + struct.pack("<H", netuid).hex()
        return _parse_emission_weights_v2(
            _state_call(rpc_url, "get_subnet_emission_weights_v2", data, block_hash))

    # Keep this low: Finney answers HTTP 429 to wider bursts (16 was too many;
    # 4 still tripped it once). The snapshot is a manual tool, so a minute is fine.
    with ThreadPoolExecutor(max_workers=2) as pool:
        v2_weights = list(pool.map(fetch_weights_v2, netuids))
    v2_by_netuid = {netuid: info for netuid, info in zip(netuids, v2_weights)}

    # Owner-incentive diagnostic (never the burn): SubnetOwnerHotkey -> Uids
    # -> Incentive[netuid] main mechanism vector. Every read is optional; an
    # absent owner gives a null diagnostic, never 0.
    owner_accounts: dict[int, bytes] = {}
    for netuid in netuids:
        account = _account_from_raw(
            value(storage_key("SubtensorModule", "SubnetOwnerHotkey", netuid)))
        if account is not None:
            owner_accounts[netuid] = account

    uid_changes: dict[str, str] = {}
    incentive_changes: dict[str, str] = {}
    if owner_accounts:
        extra_keys: list[str] = []
        uid_keys: dict[int, str] = {}
        incentive_keys: dict[int, list[str]] = {}
        for netuid, account in owner_accounts.items():
            uid_keys[netuid] = _uids_storage_key(netuid, account)
            extra_keys.append(uid_keys[netuid])
            incentive_keys[netuid] = _incentive_storage_keys(netuid)
            extra_keys.extend(incentive_keys[netuid])
        try:
            extra_changes = _query_storage_at(
                rpc_url, list(dict.fromkeys(extra_keys)), block_hash)
        except Exception:
            extra_changes = {}
        uid_changes = {uid_keys[n]: extra_changes.get(uid_keys[n]) or ""
                       for n in uid_keys}
        for netuid, candidates in incentive_keys.items():
            for key in candidates:
                if extra_changes.get(key):
                    incentive_changes[netuid] = extra_changes[key]
                    break

    subnet_records = []
    for netuid in netuids:
        storage_parts_raw = value(storage_key("SubtensorModule", "SubnetEmissionWeights", netuid))
        storage_weights = (
            decode_emission_weights(_parse_emission_weights_vec(storage_parts_raw))
            if storage_parts_raw is not None else None
        )
        weights = v2_by_netuid.get(netuid)
        if weights is not None and storage_weights is not None:
            if weights["parts"] != storage_weights["parts"]:
                raise RpcError(
                    f"SubnetEmissionWeights mismatch for SN{netuid}: "
                    "storage and get_subnet_emission_weights_v2 disagree")
        if weights is None:
            weights = storage_weights
        if weights is None:
            raise RpcError(f"no emission weights for SN{netuid}")

        flow_unmatured_raw = value(
            storage_key("SubtensorModule", "FlowUnmatured", netuid))
        funding_raw = value(storage_key("SubtensorModule", "SubnetInitialFunding", netuid))
        flow_net_raw = value(storage_key("SubtensorModule", "FlowNet", netuid))

        record = {
            "netuid": netuid,
            "subnet_emission_enabled": _decode_bool_storage(
                value(storage_key("SubtensorModule", "SubnetEmissionEnabled", netuid))
            ),
            "emission_weights": weights,
            "credited_flow": credited_by_netuid.get(netuid),
            "emission_gate_info": gate_by_netuid.get(netuid),
            "flow_net_storage_rao": (
                int.from_bytes(_hex_bytes(flow_net_raw), "little", signed=True)
                if flow_net_raw is not None else None
            ),
            "flow_unmatured_storage": (
                _parse_flow_unmatured(flow_unmatured_raw)
                if flow_unmatured_raw is not None else None
            ),
            "subnet_initial_funding": (
                _parse_initial_funding(funding_raw)
                if funding_raw is not None else None
            ),
        }

        burn_raw = value(storage_key("SubtensorModule", "MinerBurned", netuid))
        burn_decoded = _parse_miner_burned(burn_raw)
        if burn_decoded is None:
            record["incentive_burn"] = {
                "burn_share": None,
                "bits": None,
                "source_block_number": block_number,
                "status": "missing",
            }
        else:
            burn_bits, burn_share = burn_decoded
            record["incentive_burn"] = {
                "burn_share": round(burn_share, 4),
                "bits": burn_bits,
                "source_block_number": block_number,
                "status": "measured",
            }

        account = owner_accounts.get(netuid)
        owner_uid = None
        owner_incentive = None
        owner_hotkey = _ss58_or_hex(account)
        if account is not None:
            uid_raw = uid_changes.get(_uids_storage_key(netuid, account))
            if uid_raw:
                try:
                    owner_uid = int.from_bytes(_hex_bytes(uid_raw), "little")
                except ValueError:
                    owner_uid = None
            inc_vec = _parse_u16_vec(incentive_changes.get(netuid))
            if owner_uid is not None and inc_vec is not None and owner_uid < len(inc_vec):
                owner_incentive = max(0.0, min(1.0, inc_vec[owner_uid] / 65535.0))
        record["owner_incentive_diagnostic"] = {
            "incentive": owner_incentive,
            "owner_uid": owner_uid,
            "owner_hotkey": owner_hotkey,
            "source_block_number": block_number,
            "status": "measured" if owner_incentive is not None else "missing",
        }
        subnet_records.append(record)

    gate_state = dict(flow_params)
    if value(gate_bar_key) is not None:
        gate_state["emission_gate_bar"] = decode_u64f64(
            int.from_bytes(_hex_bytes(value(gate_bar_key)), "little"))
    gate_state["block_emission_tao"] = int.from_bytes(
        _hex_bytes(block_emission_hex), "little") / 1e9
    if value(block_emission_storage_key) is not None:
        storage_emission = int.from_bytes(
            _hex_bytes(value(block_emission_storage_key)), "little") / 1e9
        gate_state["block_emission_storage_tao"] = storage_emission
        gate_state["block_emission_storage_stale"] = (
            abs(storage_emission - gate_state["block_emission_tao"]) > 1e-9
        )
    gate_state["flow_params_source"] = (
        "state_call SubnetInfoRuntimeApi_get_flow_params at block_hash")
    gate_state["raw_bits"] = gate_state.get("raw_bits", {})
    gate_state["raw_bits"]["emission_gate_bar"] = int.from_bytes(
        _hex_bytes(value(gate_bar_key)), "little") if value(gate_bar_key) is not None else None

    non_default = sum(
        1 for r in subnet_records
        if not r["emission_weights"].get("is_default", False)
    )
    capped = sum(
        1 for r in subnet_records
        if r["emission_weights"].get("validator_alpha_share_of_slot") == 0.0
        and r["emission_weights"].get("root_share", 0) > 0
    )
    flow_ranks = [r["credited_flow"]["flow_rank"] for r in subnet_records
                  if r.get("credited_flow")]
    credited = [r["credited_flow"]["credited_flow_tao"] for r in subnet_records
                if r.get("credited_flow")]

    incentive_burn_measured = sum(
        1 for r in subnet_records
        if r.get("incentive_burn", {}).get("status") == "measured")
    incentive_burn_missing = sorted(
        r["netuid"] for r in subnet_records
        if r.get("incentive_burn", {}).get("status") != "measured")
    owner_diag_measured = sum(
        1 for r in subnet_records
        if r.get("owner_incentive_diagnostic", {}).get("status") == "measured")

    now = datetime.now(timezone.utc).isoformat()
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "captured_at": now,
        "generated_at": now,
        "timestamp": now,
        "rpc_url": rpc_url,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "block_timestamp_ms": block_timestamp_ms,
        "spec_version": runtime_version.get("specVersion"),
        "spec_name": runtime_version.get("specName"),
        "block": {
            "number": block_number,
            "hash": block_hash,
            "timestamp": block_timestamp,
            "timestamp_ms": block_timestamp_ms,
        },
        "chain": {
            "block_number": block_number,
            "block_hash": block_hash,
            "block_timestamp": block_timestamp,
            "block_timestamp_ms": block_timestamp_ms,
            "spec_name": runtime_version.get("specName"),
            "spec_version": runtime_version.get("specVersion"),
            "impl_name": runtime_version.get("implName"),
            "impl_version": runtime_version.get("implVersion"),
            "transaction_version": runtime_version.get("transactionVersion"),
            "state_version": runtime_version.get("stateVersion"),
        },
        "gate_state": gate_state,
        "summary": {
            "subnet_count": len(subnet_records),
            "emission_gate_info_count": len(gate_rows),
            "emission_gate_info_missing_netuids": sorted(
                set(netuids) - set(gate_by_netuid)),
            "non_default_emission_weights_count": non_default,
            "validator_alpha_share_capped_count": capped,
            "subnet_emission_enabled_false_count": sum(
                1 for r in subnet_records if not r["subnet_emission_enabled"]),
            "flow_ranked_count": sum(1 for rank in flow_ranks if rank > 0),
            "flow_rank_max": max(flow_ranks) if flow_ranks else 0,
            "positive_credited_flow_count": sum(1 for x in credited if x > 0),
            "negative_credited_flow_count": sum(1 for x in credited if x < 0),
            "total_credited_flow_tao": sum(credited),
            "total_flow_net_tao": sum(
                r["credited_flow"]["flow_net_tao"] for r in subnet_records
                if r.get("credited_flow")),
            "flow_gate_enabled": gate_state.get("flow_gate_enabled"),
            "price_gate_enabled": gate_state.get("price_gate_enabled"),
            "flow_price_maturity_lambda": gate_state.get(
                "flow_price_maturity_lambda"),
            "block_emission_tao": gate_state.get("block_emission_tao"),
            "block_emission_storage_tao": gate_state.get(
                "block_emission_storage_tao"),
            "incentive_burn_measured_count": incentive_burn_measured,
            "incentive_burn_missing_netuids": incentive_burn_missing,
            "owner_incentive_diagnostic_measured_count": owner_diag_measured,
        },
        "sources": _field_sources(),
        "subnets": subnet_records,
    }
    return snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write a deterministic read-only Bittensor protocol snapshot.")
    parser.add_argument("--rpc", default=DEFAULT_RPC_URL,
                        help=f"public RPC endpoint (default: {DEFAULT_RPC_URL})")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT),
                        help="JSON output path (default: output/protocol-snapshot.json)")
    args = parser.parse_args(argv)

    snapshot = build_snapshot(args.rpc)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    out_path.write_text(text)

    s = snapshot["summary"]
    print(f"Wrote {out_path}")
    print(f"  block {snapshot['block_number']} ({snapshot['block_hash']})")
    print(f"  specVersion {snapshot['spec_version']}  subnets {s['subnet_count']}")
    print(f"  price_gate_enabled={s['price_gate_enabled']} "
          f"flow_gate_enabled={s['flow_gate_enabled']} "
          f"lambda={s['flow_price_maturity_lambda']}")
    print(f"  non_default_weights={s['non_default_emission_weights_count']} "
          f"flow_ranked={s['flow_ranked_count']} "
          f"block_emission_tao={s['block_emission_tao']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
