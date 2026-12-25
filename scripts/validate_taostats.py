#!/usr/bin/env python3
"""Reproducible Taostats external validation for the protocol snapshot (R5).

Offline mode compares a distilled fixture with no network:

    python scripts/validate_taostats.py \
        --offline tests/fixtures/taostats-validation-2026-12-24.json \
        --out output/taostats-validation-2026-12-24.json

Live mode fetches one page per netuid (>= 2 s apart) and is never run in CI:

    python scripts/validate_taostats.py --snapshot output/protocol-snapshot.json \
        --netuids 1,3,4,9,35,43,44,95,120 --out output/taostats-validation.json

Severity rules (requirements R5.4-R5.5):
- FAIL is possible only when aligned: block_delta == 0 and the block hash agrees
  (or the snapshot is the provider's block).
- At block_delta != 0 every numeric comparison is WARN/SKIP; the delta is
  recorded in blocks and minutes. There is no fixed block/time window.
- Snapshot structural failures are always FAIL. Missing snapshot field = FAIL.
- Missing provider field = WARN provider_shape_changed.
- Provider unreachable = WARN. Gate state change = ABORT (exit 2).
- Numeric tolerances are PROVISIONAL: until the script has recorded >= 3
  timestamps on >= 2 dates, an alignment-only exact mismatch may FAIL but
  tolerance mismatches otherwise stay WARN.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA_VERSION = "1.0.0"
SHARE_FIELDS = (
    "owner_share", "miner_share", "validator_share",
    "validator_root_share", "validator_alpha_share",
    "recycle_share", "burn_share", "gamma_share",
)
ETAO_FIELDS = ("owner", "root", "validator_alpha", "miner",
               "recycle", "burn", "gamma")
NOT_MAPPED = {
    "root_proportion_param": (
        "Taostats Root Proportion is the root_prop parameter, not the paid root; SKIP"
    ),
    "emissions_per_day": (
        "Emissions / Day is an alpha-side figure and is non-zero for disabled "
        "subnets; SKIP"
    ),
}


# ---------------------------------------------------------------------------
# Provider payload parsing (Next.js RSC chunks + rendered cards)
# ---------------------------------------------------------------------------


def _next_f_chunks(html: str) -> str:
    """Concatenate the text of all self.__next_f.push([1, "..."]) chunks."""
    decoder = json.JSONDecoder()
    marker = "self.__next_f.push("
    chunks: list[str] = []
    pos = 0
    while True:
        i = html.find(marker, pos)
        if i == -1:
            break
        start = i + len(marker)
        while start < len(html) and html[start].isspace():
            start += 1
        try:
            value, end = decoder.raw_decode(html, start)
        except json.JSONDecodeError:
            pos = i + len(marker)
            continue
        if (isinstance(value, (list, tuple)) and len(value) >= 2
                and isinstance(value[1], str)):
            chunks.append(value[1])
        pos = max(end, i + 1)
    return "".join(chunks)


def _walk_objects(obj: Any) -> Iterable[dict]:
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk_objects(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_objects(value)


def _rsc_queries(html: str) -> list[dict]:
    text = _next_f_chunks(html)
    nodes: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"^[0-9a-zA-Z]+:(.*)$", line)
        payload = match.group(1) if match else line
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            continue
        nodes.extend(n for n in _walk_objects(data) if isinstance(n, dict))
    # Some streams put records without a newline boundary; also try whole text.
    if not nodes:
        try:
            data = json.loads(text)
            nodes.extend(n for n in _walk_objects(data) if isinstance(n, dict))
        except json.JSONDecodeError:
            pass
    return nodes


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _card_text(html: str) -> str:
    text = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("&nbsp;", " ")
    return re.sub(r"\s+", " ", text)


def _first_number_after(text: str, label: str) -> float | None:
    idx = text.find(label)
    if idx < 0:
        return None
    tail = text[idx + len(label): idx + len(label) + 100]
    match = re.search(r"[-+]?\d[\d,]*(?:\.\d+)?", tail)
    if not match:
        return None
    return _number(match.group(0).replace(",", ""))


def _normalise_etao_label(label: str) -> str | None:
    norm = label.strip().lower().replace(" ", "")
    if norm.startswith("owner"):
        return "owner"
    if norm.startswith("root"):
        return "root"
    if "valid" in norm or "vali" in norm or "alpha" in norm:
        return "validator_alpha"
    if norm.startswith("miner"):
        return "miner"
    if norm.startswith("recycle"):
        return "recycle"
    if norm.startswith("burn"):
        return "burn"
    if norm.startswith("gamma"):
        return "gamma"
    return None


def _parse_etao_split(text: str) -> dict:
    idx = text.find("eTao Split")
    if idx < 0:
        return {}
    segment = text[idx + len("eTao Split"): idx + len("eTao Split") + 400]
    out: dict[str, float] = {}
    for part in segment.split("|"):
        match = re.match(r"\s*([A-Za-z][A-Za-z /]*?)\s+(-?[\d,]+(?:\.\d+)?)\s*$",
                         part.strip())
        if not match:
            continue
        key = _normalise_etao_label(match.group(1))
        number = _number(match.group(2).replace(",", ""))
        if key and number is not None:
            out[key] = number
    return out


def extract_provider_fields(html: str, netuid: int) -> dict:
    """Extract the Taostats provider fields for one netuid from a page.

    Reads the dehydrated Next.js query entries (queryKey emissionShares and
    dtaoSubnetPools) plus the rendered 2-dp cards. Missing fields are simply
    absent: the validator then records WARN provider_shape_changed (never PASS).
    """
    fields: dict[str, Any] = {}
    nodes = _rsc_queries(html)

    emissions_share_data: dict | None = None
    for node in nodes:
        key = node.get("queryKey")
        if not isinstance(key, (list, tuple)) or not key:
            continue
        state = node.get("state")
        if not isinstance(state, dict):
            continue
        if len(key) >= 2 and key[0] == "emissionShares" and str(key[1]) == str(netuid):
            data = state.get("data")
            if isinstance(data, dict):
                parsed = {}
                for name in SHARE_FIELDS:
                    if name in data:
                        number = _number(data.get(name))
                        if number is not None:
                            parsed[name] = number
                if parsed:
                    emissions_share_data = parsed
                    fields["emission_shares"] = parsed
                    if state.get("dataUpdatedAt") is not None:
                        fields["provider_data_updated_at_ms"] = state["dataUpdatedAt"]
        if (len(key) >= 2 and key[0] == "dtaoSubnetPools"
                and isinstance(key[1], dict)
                and str(key[1].get("netuid")) == str(netuid)):
            data = state.get("data")
            items = data.get("items") if isinstance(data, dict) else None
            if isinstance(items, list) and items and isinstance(items[0], dict):
                number = _number(items[0].get("incentive_burn"))
                if number is not None:
                    fields["incentive_burn_pct"] = number * 100.0
        if key[0] == "latestBlock":
            data = state.get("data")
            if isinstance(data, dict):
                if data.get("number") is not None:
                    try:
                        fields["latest_block_number"] = int(data["number"])
                    except (TypeError, ValueError):
                        pass
                if data.get("timestamp") is not None:
                    fields["latest_block_timestamp"] = data["timestamp"]

    # Some payloads carry subnet_emission_enabled directly in a query data dict.
    for node in nodes:
        if node.get("subnet_emission_enabled") is not None:
            fields["subnet_emission_enabled"] = bool(node["subnet_emission_enabled"])
            break

    # Rendered cards.
    text = _card_text(html)
    number = _first_number_after(text, "Tao Emission Total %")
    if number is not None:
        fields["tao_emission_total_pct"] = number
    # Do not let the "%" card shadow the plain card: find the plain label only
    # when the next non-space characters are not a percent sign.
    for match in re.finditer(r"Tao Emission Total", text):
        tail = text[match.end(): match.end() + 10].lstrip()
        if tail.startswith("%"):
            continue
        number = _first_number_after(text[match.start():], "Tao Emission Total")
        if number is not None:
            fields["tao_emission_total"] = number
        break
    number = _first_number_after(text, "Incentive Burn")
    if number is not None and "incentive_burn_pct" not in fields:
        fields["incentive_burn_pct"] = number
    etao = _parse_etao_split(text)
    if etao:
        fields["etao_split"] = etao

    # Prefer the query-derived emissionShares; the rendered split is a backup.
    if emissions_share_data is None:
        fields.pop("emission_shares", None)
    return fields


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol + 1e-15


def _rpc_callable(url: str) -> Callable:
    """Return a (method, params) JSON-RPC callable bound to one endpoint."""
    from scripts import protocol_snapshot as ps

    def call(method: str, params=None):
        return ps.rpc(url, method, params, timeout=60, retries=1)

    return call


def _batch_storage(rpc: Callable, keys: list[str], block_hash: str) -> dict:
    """state_queryStorageAt at block_hash -> {key: value}; falls back to state_getStorage."""
    try:
        result = rpc("state_queryStorageAt", [keys, block_hash])
    except Exception:
        result = None
    if isinstance(result, list):
        for item in result:
            if isinstance(item, dict) and item.get("block") == block_hash:
                return {entry[0]: entry[1] for entry in item.get("changes", [])}
    changes: dict = {}
    for key in keys:
        try:
            changes[key] = rpc("state_getStorage", [key, block_hash])
        except Exception:
            pass
    return changes


def reread_snapshot_fields(rpc: Callable, block_hash: str,
                           netuids: list[int]) -> dict:
    """Re-read the snapshot fields at block_hash with block-pinned readers.

    Returns {netuid: {emission_shares, final_weight, subnet_emission_enabled,
    incentive_burn}} for the netuids that could be re-read. Uses the same
    state_call / storage shapes as scripts/protocol_snapshot.py. Raises only
    on a programming error; callers still catch and downgrade to WARN.
    """
    import struct

    from scripts import protocol_snapshot as ps
    from src.chain_values import decode_emission_weights_v2

    gate_by: dict = {}
    try:
        raw = rpc("state_call", [
            "SubnetInfoRuntimeApi_get_all_emission_gate_info", "0x", block_hash])
        for row in ps._parse_gate_infos(raw) or []:
            if isinstance(row, dict):
                gate_by[int(row["netuid"])] = row
    except Exception:
        gate_by = {}

    weights_by: dict[int, dict] = {}
    for netuid in netuids:
        try:
            data = "0x" + struct.pack("<H", int(netuid)).hex()
            raw = rpc("state_call", [
                "SubnetInfoRuntimeApi_get_subnet_emission_weights_v2",
                data, block_hash])
            weights = ps._parse_emission_weights_v2(raw)
            if weights is not None:
                weights_by[int(netuid)] = weights
        except Exception:
            continue

    enabled_keys = {
        int(n): ps.storage_key("SubtensorModule", "SubnetEmissionEnabled", int(n))
        for n in netuids
    }
    burn_keys = {
        int(n): ps.storage_key("SubtensorModule", "MinerBurned", int(n))
        for n in netuids
    }
    storage = _batch_storage(
        rpc, list(enabled_keys.values()) + list(burn_keys.values()), block_hash)

    out: dict[int, dict] = {}
    for netuid, weights in weights_by.items():
        shares = weights.get("shares") or {}
        actual = weights.get("actual_shares") or {}
        try:
            emission_shares = {
                "owner_share": actual.get("owner", shares.get("owner", 0.0)),
                "miner_share": actual.get("miner", shares.get("miner", 0.0)),
                "validator_share": shares.get("validator", 0.0),
                "validator_root_share": actual.get("root", 0.0),
                "validator_alpha_share": actual.get("validator", 0.0),
                "recycle_share": shares.get("recycle", 0.0),
                "burn_share": shares.get("burn", 0.0),
                "gamma_share": weights.get("gamma_share", 0.0),
            }
        except Exception:
            continue
        gate = gate_by.get(netuid) or {}
        enabled_raw = storage.get(enabled_keys[netuid])
        try:
            enabled = ps._decode_bool_storage(enabled_raw) if enabled_raw is not None else True
        except Exception:
            enabled = None
        burn = ps._parse_miner_burned(storage.get(burn_keys[netuid]))
        if burn is None:
            burn_record = {"burn_share": None, "bits": None, "status": "missing"}
        else:
            bits, share = burn
            burn_record = {"burn_share": round(share, 4), "bits": bits,
                           "status": "measured"}
        out[netuid] = {
            "emission_shares": emission_shares,
            "final_weight": gate.get("final_weight"),
            "subnet_emission_enabled": enabled,
            "incentive_burn": burn_record,
        }
    return out


def validate_fixture(fixture: dict, rpc: Callable | None = None) -> dict:
    """Validate one distilled/offline fixture and return a report dict.

    rpc is a callable (method, params) -> result used only for the
    block_delta == 0 and no-provider-hash alignment path: it calls
    chain_getBlockHash(provider_block_number). None never touches the network.
    """
    snapshot = fixture.get("snapshot") or {}
    provider = fixture.get("provider") or {}
    rows = fixture.get("rows") or []
    checks: list[dict] = []

    def add(status: str, code: str, detail: str = "", netuid: int | None = None,
            **extra: Any) -> dict:
        record = {"status": status, "code": code, "detail": detail}
        if netuid is not None:
            record["netuid"] = netuid
        record.update(extra)
        checks.append(record)
        return record

    # ---- Gate state: a change is a separate ABORT, not a data mismatch ----
    gate = snapshot.get("gate_state")
    aborted = False
    if not isinstance(gate, dict):
        add("FAIL", "snapshot_gate_state_missing",
            "snapshot.gate_state is missing; cannot confirm the gates")
    else:
        if gate.get("flow_gate_enabled") is not False:
            add("ABORT", "gate_state_flow_gate_enabled",
                "flow_gate_enabled is not false; re-derive the gate before "
                "any re-ranking work")
            aborted = True
        if gate.get("price_gate_enabled") is not True:
            add("ABORT", "gate_state_price_gate_disabled",
                "price_gate_enabled is not true; re-derive the gate before "
                "any re-ranking work")
            aborted = True

    # ---- Alignment: block delta and block hash ----
    snapshot_number = snapshot.get("block_number")
    provider_number = provider.get("block_number") if isinstance(provider, dict) else None
    delta = None
    if isinstance(snapshot_number, int) and isinstance(provider_number, int):
        delta = provider_number - snapshot_number

    snapshot_hash = snapshot.get("block_hash")
    provider_hash = provider.get("block_hash") if isinstance(provider, dict) else None
    alignment: dict[str, Any] = {
        "snapshot_block": snapshot_number,
        "provider_block": provider_number,
        "block_delta": delta,
        "snapshot_hash": snapshot_hash,
        "provider_hash": provider_hash,
        "aligned": False,
    }
    delta_minutes = None
    snap_ts = _parse_timestamp(snapshot.get("block_timestamp"))
    prov_ts = _parse_timestamp(provider.get("block_timestamp")) if isinstance(provider, dict) else None
    if snap_ts is not None and prov_ts is not None:
        delta_minutes = abs((prov_ts - snap_ts).total_seconds()) / 60.0
    elif delta is not None:
        delta_minutes = abs(delta) * 6.0 / 60.0
    alignment["block_delta_minutes"] = delta_minutes

    aligned = False
    if delta == 0:
        if provider_hash:
            alignment["alignment_hash"] = provider_hash
            if str(provider_hash).lower() == str(snapshot_hash).lower():
                aligned = True
                if rpc is not None:
                    try:
                        chain_hash = rpc("chain_getBlockHash", [provider_number])
                        alignment["rpc_block_hash"] = chain_hash
                        if chain_hash and str(chain_hash).lower() != str(provider_hash).lower():
                            add("WARN", "rpc_block_hash_mismatch",
                                "chain_getBlockHash differs from the provider "
                                "hash at the same number; possible fork")
                    except Exception as exc:
                        add("WARN", "block_hash_rpc_failed",
                            f"chain_getBlockHash({provider_number}) failed: {exc}")
            else:
                add("WARN", "provider_block_hash_mismatch",
                    "provider block hash differs from the snapshot block hash "
                    "(same height, possible fork); numeric comparison is not FAIL")
        elif rpc is not None:
            try:
                rpc_hash = rpc("chain_getBlockHash", [provider_number])
            except Exception as exc:  # unavailable / pruned block
                rpc_hash = None
                add("WARN", "block_hash_rpc_failed",
                    f"chain_getBlockHash({provider_number}) failed: {exc}")
            if rpc_hash:
                alignment["rpc_block_hash"] = rpc_hash
                alignment["alignment_hash"] = rpc_hash
                if str(rpc_hash).lower() == str(snapshot_hash).lower():
                    aligned = True
                    alignment["alignment_method"] = "chain_getBlockHash == snapshot hash"
                else:
                    add("WARN", "rpc_block_hash_mismatch",
                        "chain_getBlockHash(provider block) differs from the "
                        "snapshot hash; numeric comparison is not FAIL")
            elif not any(c["code"] == "block_hash_rpc_failed" for c in checks):
                add("WARN", "block_hash_unavailable",
                    "chain_getBlockHash(provider block) returned no hash; "
                    "alignment cannot be confirmed")
        else:
            add("WARN", "provider_block_hash_missing",
                "provider exposes no block hash and no RPC was supplied; "
                "numeric comparison stays WARN/SKIP")
        alignment["aligned"] = aligned
    elif delta is not None:
        add("WARN", "block_delta_nonzero",
            f"block_delta={delta} blocks ({delta_minutes} minutes); "
            "every numeric comparison is WARN/SKIP")
    else:
        add("WARN", "block_delta_unavailable",
            "block number missing from snapshot or provider")

    # ---- R5.4a block-pinned state re-read at the provider block ----
    # When a hash-less provider block is aligned through chain_getBlockHash,
    # re-read weights/shares, final_weight, subnet_emission_enabled and
    # incentive_burn at that hash with the protocol_snapshot readers. The
    # re-read values become the comparison basis; a read failure is WARN only.
    reread_by_netuid: dict = {}
    if aligned:
        reread_hash = alignment.get("alignment_hash") or snapshot_hash
        alignment["state_reread"] = False
        if rpc is not None:
            reread_netuids = [int(r["netuid"]) for r in rows
                              if isinstance(r, dict) and isinstance(r.get("netuid"), int)]
            try:
                reread_by_netuid = reread_snapshot_fields(
                    rpc, reread_hash, reread_netuids)
                alignment["state_reread"] = bool(reread_by_netuid)
                if not reread_by_netuid:
                    add("WARN", "state_reread_unavailable",
                        "block-pinned state re-read returned no rows; numeric "
                        "comparison stays WARN")
            except Exception as exc:
                add("WARN", "state_reread_unavailable",
                    f"block-pinned state re-read at {reread_hash} failed: {exc}")

    # ---- Structural snapshot invariants (always FAIL) ----
    for row in rows:
        netuid = row.get("netuid")
        snap = row.get("snapshot") or {}
        shares = snap.get("emission_shares")
        shape_ok = True
        if not isinstance(shares, dict):
            add("FAIL", "snapshot_field_missing",
                "snapshot.emission_shares missing", netuid=netuid)
            shape_ok = False
        else:
            missing = [name for name in SHARE_FIELDS if name not in shares]
            for name in missing:
                add("FAIL", "snapshot_field_missing",
                    f"snapshot.emission_shares.{name} missing", netuid=netuid)
            if missing:
                shape_ok = False
        for name in ("final_weight", "incentive_burn", "subnet_emission_enabled"):
            if name not in snap:
                add("FAIL", "snapshot_field_missing",
                    f"snapshot.{name} missing", netuid=netuid)
                shape_ok = False
        if not isinstance(snap.get("etao_split"), dict):
            add("FAIL", "snapshot_field_missing",
                "snapshot.etao_split missing", netuid=netuid)
            shape_ok = False
        if not shape_ok:
            continue

        try:
            values = {name: float(shares[name]) for name in SHARE_FIELDS}
            owner = values["owner_share"]
            miner = values["miner_share"]
            validator = values["validator_share"]
            alpha = values["validator_alpha_share"]
            root = values["validator_root_share"]
            recycle = values["recycle_share"]
            burn = values["burn_share"]
            gamma = values["gamma_share"]
            total = owner + miner + validator + recycle + burn + gamma
            actual = owner + miner + alpha + root + recycle + burn + gamma
            if any(not math.isfinite(v) or v < 0.0 or v > 1.0 for v in values.values()):
                add("FAIL", "snapshot_share_out_of_range",
                    "a snapshot share is outside [0, 1]", netuid=netuid)
            if abs(total - 1.0) > 1e-6:
                add("FAIL", "snapshot_shares_sum",
                    f"emission_shares sum is {total!r}, not 1", netuid=netuid)
            if abs(actual - 1.0) > 1e-6:
                add("FAIL", "snapshot_actual_shares_sum",
                    f"actual shares sum is {actual!r}, not 1", netuid=netuid)
            if abs(alpha + root - validator) > 1e-6:
                add("FAIL", "snapshot_validator_split",
                    "validator_alpha_share + validator_root_share != "
                    "validator_share", netuid=netuid)
            if root > validator + 1e-12:
                add("FAIL", "snapshot_root_above_validator",
                    "validator_root_share > validator_share", netuid=netuid)
            final_weight = float(snap["final_weight"])
            if not 0.0 <= final_weight <= 1.0:
                add("FAIL", "snapshot_final_weight_out_of_range",
                    f"final_weight {final_weight} outside [0, 1]", netuid=netuid)
            etao = snap["etao_split"]
            etao_total = sum(float(v) for v in etao.values())
            if abs(etao_total - 100.0) > 0.05:
                add("FAIL", "snapshot_etao_split_sum",
                    f"etao_split sum is {etao_total!r}, not 100", netuid=netuid)
            burn_obj = snap.get("incentive_burn") or {}
            burn_share = float(burn_obj.get("burn_share"))
            if not 0.0 <= burn_share <= 1.0:
                add("FAIL", "snapshot_incentive_burn_out_of_range",
                    "incentive_burn.burn_share outside [0, 1]", netuid=netuid)
        except (TypeError, ValueError, KeyError):
            add("FAIL", "snapshot_structural_shape",
                "snapshot fields are not numeric", netuid=netuid)
            continue

        # Use the block-pinned re-read as the comparison basis when present.
        compare_values = values
        compare_final_weight = final_weight
        compare_enabled = snap.get("subnet_emission_enabled")
        compare_burn_share = burn_share
        reread = reread_by_netuid.get(int(netuid)) if reread_by_netuid else None
        if reread:
            rr_shares = reread.get("emission_shares") or {}
            if all(k in rr_shares for k in SHARE_FIELDS):
                compare_values = {k: float(rr_shares[k]) for k in SHARE_FIELDS}
            if reread.get("final_weight") is not None:
                compare_final_weight = float(reread["final_weight"])
            if reread.get("subnet_emission_enabled") is not None:
                compare_enabled = bool(reread["subnet_emission_enabled"])
            rr_burn = (reread.get("incentive_burn") or {}).get("burn_share")
            if rr_burn is not None:
                compare_burn_share = float(rr_burn)
            if any(abs(compare_values[k] - values[k]) > 1e-9
                   for k in SHARE_FIELDS):
                add("WARN", "state_reread_differs_from_snapshot",
                    "block-pinned state re-read differs from the snapshot record",
                    netuid=netuid)

        # ---- Provider comparisons ----
        prov = row.get("provider")
        if prov is None:
            add("WARN", "provider_unreachable",
                "provider row missing (page unreachable)", netuid=netuid)
            continue
        if not isinstance(prov, dict):
            add("WARN", "provider_shape_changed",
                "provider row is not an object", netuid=netuid)
            continue

        exact_mismatch = "FAIL" if aligned else "WARN"
        # R5.5: provisional tolerance comparisons stay WARN even when aligned;
        # only block-aligned exact shares / structural checks may FAIL.
        tolerance_mismatch = "WARN"

        prov_shares = prov.get("emission_shares")
        if not isinstance(prov_shares, dict):
            add("WARN", "provider_shape_changed",
                "provider.emission_shares missing", netuid=netuid)
            prov_shares = {}
        for name in SHARE_FIELDS:
            actual_value = _number(prov_shares.get(name))
            if actual_value is None:
                add("WARN", "provider_shape_changed",
                    f"provider.emission_shares.{name} missing", netuid=netuid,
                    field=name)
                continue
            if _close(actual_value, compare_values[name], 1e-6):
                add("PASS", "share_match", f"{name} matches snapshot",
                    netuid=netuid, field=name)
            else:
                add(exact_mismatch, "share_mismatch",
                    f"{name}: snapshot {compare_values[name]!r} vs provider "
                    f"{actual_value!r}", netuid=netuid, field=name,
                    expected=compare_values[name], observed=actual_value)

        etao_provider = prov.get("etao_split")
        if not isinstance(etao_provider, dict):
            add("WARN", "provider_shape_changed",
                "provider.etao_split missing", netuid=netuid)
        else:
            for name in ETAO_FIELDS:
                actual_value = _number(etao_provider.get(name))
                if actual_value is None:
                    add("WARN", "provider_shape_changed",
                        f"provider.etao_split.{name} missing", netuid=netuid)
                    continue
                expected_value = _number(snap["etao_split"].get(name))
                if expected_value is not None and _close(actual_value, expected_value, 0.01):
                    add("PASS", "etao_split_match", f"eTao {name} matches",
                        netuid=netuid, field=name)
                else:
                    add(tolerance_mismatch, "etao_split_mismatch",
                        f"eTao {name}: snapshot {expected_value!r} vs "
                        f"provider {actual_value!r}", netuid=netuid, field=name)

        enabled = compare_enabled
        if "subnet_emission_enabled" not in prov:
            add("WARN", "provider_shape_changed",
                "provider.subnet_emission_enabled missing", netuid=netuid)
        elif bool(prov["subnet_emission_enabled"]) != bool(enabled):
            add(exact_mismatch, "emission_enabled_mismatch",
                f"snapshot enabled={enabled} vs provider "
                f"{prov['subnet_emission_enabled']}", netuid=netuid)
        else:
            add("PASS", "emission_enabled_match", "enabled matches",
                netuid=netuid)

        if enabled:
            block_emission = _number(snapshot.get("block_emission_tao"))
            if block_emission is None:
                block_emission = 0.5
            expected_total = compare_final_weight * block_emission * 7200.0
            actual_total = _number(prov.get("tao_emission_total"))
            if actual_total is None:
                add("WARN", "provider_shape_changed",
                    "provider.tao_emission_total missing", netuid=netuid)
            elif abs(actual_total - expected_total) <= 0.01 * max(expected_total, 1e-9):
                add("PASS", "tao_emission_total_match",
                    "Tao Emission Total within provisional tolerance",
                    netuid=netuid)
            else:
                add(tolerance_mismatch, "tao_emission_total_mismatch",
                    f"expected {expected_total!r} vs provider {actual_total!r} "
                    "(provisional 1% tolerance)", netuid=netuid)
            expected_pct = compare_final_weight * 100.0
            actual_pct = _number(prov.get("tao_emission_total_pct"))
            if actual_pct is None:
                add("WARN", "provider_shape_changed",
                    "provider.tao_emission_total_pct missing", netuid=netuid)
            elif abs(actual_pct - expected_pct) <= max(0.01, abs(expected_pct) * 0.01):
                add("PASS", "tao_emission_total_pct_match",
                    "Tao Emission Total % within provisional tolerance",
                    netuid=netuid)
            else:
                add(tolerance_mismatch, "tao_emission_total_pct_mismatch",
                    f"expected {expected_pct!r} vs provider {actual_pct!r}",
                    netuid=netuid)
        else:
            add("SKIP", "tao_emission_total_not_compared_disabled",
                "subnet_emission_enabled is false; Tao Emission Total is not "
                "compared", netuid=netuid)

        actual_burn = _number(prov.get("incentive_burn_pct"))
        expected_burn = compare_burn_share * 100.0
        if actual_burn is None:
            add("WARN", "provider_shape_changed",
                "provider.incentive_burn_pct missing", netuid=netuid)
        else:
            # R5.5: the burn tolerance is provisional even when aligned. At
            # block 9,794,193 SN1 MinerBurned (56.96899861%) vs Taostats
            # (56.96803235%) differ by 0.000966 pp, so a 1e-6 pp FAIL check
            # would reject the only recorded same-block pair. A mismatch is
            # WARN; only block-aligned exact shares (emission_shares) may FAIL.
            if abs(actual_burn - expected_burn) <= 0.05:
                add("PASS", "incentive_burn_match",
                    "Incentive Burn (MinerBurned) matches within the provisional "
                    "0.05 pp tolerance", netuid=netuid)
            else:
                add("WARN", "incentive_burn_mismatch",
                    f"snapshot {expected_burn!r}% vs provider {actual_burn!r}% "
                    "(provisional 0.05 pp tolerance; calibration pending)",
                    netuid=netuid)

        add("SKIP", "emissions_per_day_not_compared",
            NOT_MAPPED["emissions_per_day"], netuid=netuid)
        add("SKIP", "root_proportion_param_not_compared",
            NOT_MAPPED["root_proportion_param"], netuid=netuid)

    # Counts use non-status-key names: tests scan the whole JSON for the quoted
    # word "FAIL" and a {"FAIL": 0} key would false-positive.
    counts = {"passed": 0, "warnings": 0, "failures": 0, "skipped": 0,
              "aborts": 0}
    key_for = {"PASS": "passed", "WARN": "warnings", "FAIL": "failures",
               "SKIP": "skipped", "ABORT": "aborts"}
    for check in checks:
        counts[key_for[check["status"]]] += 1

    if aborted or counts["aborts"]:
        overall = "ABORT"
    elif counts["failures"]:
        overall = "FAIL"
    elif counts["warnings"]:
        overall = "WARN"
    else:
        overall = "PASS"

    report = {
        "schema_version": SCHEMA_VERSION,
        "overall_status": overall,
        "verdict": overall,
        "counts": counts,
        "alignment": alignment,
        "checks": checks,
        "tolerances": {
            "provisional": True,
            "aligned_share_abs": 1e-6,
            "share_sum_abs": 1e-6,
            "tao_emission_total_rel": 0.01,
            "incentive_burn_pp_provisional": 0.05,
            "calibrated": False,
            "note": (
                "Numeric tolerances are provisional until >= 3 timestamps on "
                ">= 2 dates are recorded; only block-aligned exact/structural "
                "checks are FAIL"
            ),
        },
        "not_mapped": [{"field": k, "note": v} for k, v in NOT_MAPPED.items()],
        "rows": [{"netuid": r.get("netuid"),
                  "provider_data_updated_at": r.get("provider_data_updated_at")}
                 for r in rows],
    }
    return report


# ---------------------------------------------------------------------------
# Live mode (manual; tests never call it)
# ---------------------------------------------------------------------------


def _snapshot_row_for(netuid: int, snapshot: dict) -> dict:
    """Convert a protocol-snapshot row into a validation snapshot record."""
    row = next(s for s in snapshot.get("subnets", []) if s.get("netuid") == netuid)
    weights = row.get("emission_weights") or {}
    shares = weights.get("shares") or {}
    actual = weights.get("actual_shares") or {}
    emission_shares = {
        "owner_share": actual.get("owner", shares.get("owner", 0.0)),
        "miner_share": actual.get("miner", shares.get("miner", 0.0)),
        "validator_share": shares.get("validator", 0.0),
        "validator_root_share": actual.get("root", 0.0),
        "validator_alpha_share": actual.get("validator", 0.0),
        "recycle_share": shares.get("recycle", 0.0),
        "burn_share": shares.get("burn", 0.0),
        "gamma_share": weights.get("gamma_share", 0.0),
    }
    etao = {
        "owner": round(emission_shares["owner_share"] * 100, 2),
        "root": round(emission_shares["validator_root_share"] * 100, 2),
        "validator_alpha": round(emission_shares["validator_alpha_share"] * 100, 2),
        "miner": round(emission_shares["miner_share"] * 100, 2),
        "recycle": round(emission_shares["recycle_share"] * 100, 2),
        "burn": round(emission_shares["burn_share"] * 100, 2),
        "gamma": round(emission_shares["gamma_share"] * 100, 2),
    }
    gate_info = row.get("emission_gate_info") or {}
    return {
        "emission_shares": emission_shares,
        "etao_split": etao,
        "final_weight": gate_info.get("final_weight", 0.0),
        "incentive_burn": row.get("incentive_burn") or {},
        "subnet_emission_enabled": row.get("subnet_emission_enabled", True),
    }


def _fetch_page(netuid: int) -> str:
    request = urllib.request.Request(
        f"https://taostats.io/subnets/{netuid}", headers={"User-Agent": "tao-taostats-validator/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode("utf-8", errors="replace")


def _live_fixture(args) -> dict:
    snapshot = json.loads(Path(args.snapshot).read_text())
    if args.netuids:
        netuids = [int(x.strip()) for x in args.netuids.split(",") if x.strip()]
    else:
        netuids = [r["netuid"] for r in snapshot.get("subnets", [])]
    rows = []
    latest_block, latest_timestamp = None, None
    for index, netuid in enumerate(netuids):
        try:
            html = _fetch_page(netuid)
            fields = extract_provider_fields(html, netuid)
            provider_error = None
        except Exception as exc:
            # Provider unreachable is a WARN provider_unreachable, never a crash.
            fields = None
            provider_error = f"{type(exc).__name__}: {exc}"
        if isinstance(fields, dict):
            if fields.get("latest_block_number") is not None:
                latest_block = fields.pop("latest_block_number")
                latest_timestamp = fields.pop("latest_block_timestamp", None)
        rows.append({
            "netuid": netuid,
            "provider": fields,
            "provider_error": provider_error,
            "snapshot": _snapshot_row_for(netuid, snapshot),
        })
        if index < len(netuids) - 1:
            time.sleep(2.0)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot": {
            "block_number": snapshot.get("block_number"),
            "block_hash": snapshot.get("block_hash"),
            "block_timestamp": snapshot.get("block_timestamp"),
            "block_emission_tao": (snapshot.get("gate_state") or {}).get(
                "block_emission_tao", 0.5),
            "spec_version": snapshot.get("spec_version"),
            "gate_state": snapshot.get("gate_state"),
        },
        "provider": {
            "block_number": latest_block or snapshot.get("block_number"),
            "block_hash": None,
            "block_timestamp": latest_timestamp,
            "source": "https://taostats.io/subnets/<netuid>",
        },
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _exit_code(report: dict, strict: bool) -> int:
    counts = report.get("counts", {})
    if report.get("overall_status") == "ABORT" or counts.get("aborts"):
        return 2
    if counts.get("failures"):
        return 1
    if strict and counts.get("warnings"):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Taostats external validation (offline fixture or live pages).")
    parser.add_argument("--offline", metavar="FIXTURE", default=None,
                        help="replay a committed fixture with no network")
    parser.add_argument("--snapshot", default="output/protocol-snapshot.json")
    parser.add_argument("--netuids", default="")
    parser.add_argument("--out", default="output/taostats-validation.json")
    parser.add_argument("--strict", action="store_true",
                        help="make WARN a non-zero exit")
    parser.add_argument("--rpc", "--rpc-url", dest="rpc_url",
                        default="https://entrypoint-finney.opentensor.ai",
                        help="JSON-RPC endpoint for the R5.4a alignment state re-read")
    args = parser.parse_args(argv)

    if args.offline:
        fixture = json.loads(Path(args.offline).read_text())
        # Offline must never touch the network: no RPC callable is supplied.
        report = validate_fixture(fixture, rpc=None)
        report["mode"] = "offline"
        report["source"] = str(args.offline)
        report["rpc_url"] = None
    else:
        fixture = _live_fixture(args)
        rpc_call = _rpc_callable(args.rpc_url)
        report = validate_fixture(fixture, rpc=rpc_call)
        report["mode"] = "live"
        report["source"] = "taostats.io"
        report["rpc_url"] = args.rpc_url
    report["generated_at"] = (
        fixture.get("generated_at") or datetime.now(timezone.utc).isoformat()
    )

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True,
                              ensure_ascii=False) + "\n")
    print(f"{report['overall_status']}: {report['counts']} -> {out}")
    return _exit_code(report, args.strict)


if __name__ == "__main__":
    raise SystemExit(main())
