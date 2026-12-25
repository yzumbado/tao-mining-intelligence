#!/usr/bin/env python3
"""Local, read-only realized-emission split study (R1).

This script reads a pinned block from the public Finney RPC, records the
same-block metagraph, emission weights, payout maps, takes and epoch identity,
and writes the study artifact. It never writes chain state and never touches
AWS. The pure math lives in src.processor.realized_emission.

Offline replay (deterministic, no network):
    python scripts/realized_emission_study.py \
        --fixture tests/fixtures/realized_emission_golden.json \
        --no-network --out /tmp/replay.json
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import math
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "lambda") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "lambda"))

from src.chain_values import decode_emission_weights_v2, to_int  # noqa: E402
from src.processor.realized_emission import (  # noqa: E402
    Sample,
    SampleAnchor,
    metagraph_observation,
    read_take,
    realized_alpha_dividends,
    summarize_subnet,
)

SCHEMA_VERSION = "1.0.0"
DEFAULT_SNAPSHOT = PROJECT_ROOT / "output" / "protocol-snapshot.json"
DEFAULT_OUT = PROJECT_ROOT / "output" / "realized-emission-2026-12-24.json"
FIRST_ARCHIVE_BLOCK = 9793581
DEFAULT_ARCHIVE_RPC = "https://archive.chain.opentensor.ai"
DEFAULT_ARCHIVE_WS = "wss://archive.chain.opentensor.ai:443"
PLAN_STEP_BLOCKS = 800
PLAN_MAX_CANDIDATES = 26

# R1.3 forced watchlist (20), controls (3) and negative controls (2).
WATCHLIST = (51, 8, 44, 3, 120, 135, 114, 68, 92, 116, 84, 26, 113, 97,
             130, 141, 82, 99, 131, 36)
CONTROLS = (1, 64, 95)
NEGATIVE_CONTROLS = (35, 104)
NON_DEFAULT_POPULATION_COUNT = 60

SOURCES = {
    "anchor.block_hash": "chain_getBlockHash(block_number) at the pinned block",
    "anchor.block_timestamp": "Timestamp.Now storage at block_hash",
    "anchor.spec_version": "state_getRuntimeVersion(block_hash).specVersion",
    "neurons": "AsyncSubtensor.metagraph(netuid, block=N) (E, I, D, AS, hotkeys)",
    "owner_hotkey": "mg.owner_hotkey from the same metagraph info call",
    "epoch_index": "SubnetEpochIndex[netuid] at block_hash",
    "epoch_block": "LastEpochBlock[netuid] at block_hash",
    "tempo": "Tempo[netuid] at block_hash",
    "weights": "SubnetInfoRuntimeApi.get_subnet_emission_weights_v2 at block_hash; decode_emission_weights_v2",
    "alpha_rao_by_hotkey": "query_map AlphaDividendsPerSubnet[netuid] at block_hash (alpha RAO per hotkey)",
    "root_rao_by_hotkey": "query_map RootAlphaDividendsPerSubnet[netuid] at block_hash (alpha RAO per hotkey)",
    "take_by_hotkey": "Delegates[hotkey] at block_hash for every hotkey in either payout map; missing -> 11796/65535",
    "epoch_consensus": "SubnetEpochConsensus[netuid] at block_hash",
    "mechanism_count": "MechanismCountCurrent[netuid] at block_hash",
    "mechanism_emission_split": "MechanismEmissionSplit[netuid] at block_hash",
    "gate_state": "protocol snapshot gate_state (flow gate must be false)",
}


def _serialize_sample(sample: Sample) -> dict:
    record = asdict(sample)
    record["netuid"] = sample.anchor.netuid
    return record


def _combine_observation(fixture: dict) -> dict:
    """Rebuild the same-block observation for one golden fixture sample."""
    obs = metagraph_observation(fixture["neurons"], fixture["owner_hotkey"])
    div = realized_alpha_dividends(
        alpha_rao_by_hotkey=fixture["alpha_rao_by_hotkey"],
        root_rao_by_hotkey=fixture["root_rao_by_hotkey"],
        take_by_hotkey=fixture["take_by_hotkey"],
        weights=fixture["weights"],
        T_E=obs["T_E"],
        tempo=fixture["tempo"],
        epoch_spacing=fixture.get("epoch_spacing"),
    )
    weights = fixture["weights"]
    actual = weights.get("actual_shares") or {}
    obs.update(div)
    expected_observation = ((fixture.get("expected") or {}).get("observation")
                            or {})
    gate_state = expected_observation.get("gate_state")
    if not isinstance(gate_state, dict):
        gate_state = fixture.get("gate_state") or {}
    obs.update({
        "V": (weights.get("shares") or {}).get("validator", 0.0),
        "M": (weights.get("shares") or {}).get("miner", 0.0),
        "root": actual.get("root", weights.get("root_share", 0.0)),
        "s_alpha_weight": actual.get("validator", 0.0),
        "tempo": fixture["tempo"],
        "gate_state": gate_state,
    })
    return obs


def sample_from_fixture(fixture: dict) -> Sample:
    """Build the Sample from the committed replay fixture."""
    anchor_raw = fixture["anchor"]
    anchor = SampleAnchor(
        netuid=anchor_raw["netuid"],
        block_number=anchor_raw["block_number"],
        block_hash=anchor_raw["block_hash"],
        block_timestamp=anchor_raw["block_timestamp"],
        spec_version=anchor_raw["spec_version"],
    )
    return Sample(
        anchor=anchor,
        source_blocks=dict(fixture.get("source_blocks", {})),
        epoch_index=fixture.get("epoch_index"),
        epoch_block=fixture.get("epoch_block"),
        previous_epoch_block=fixture.get("previous_epoch_block"),
        epoch_spacing=fixture.get("epoch_spacing"),
        tempo=fixture["tempo"],
        epoch_consensus=fixture.get("epoch_consensus"),
        mechanism_count=fixture.get("mechanism_count", 1),
        mechanism_emission_split=fixture.get("mechanism_emission_split"),
        observation=_combine_observation(fixture),
        status="measured",
        reasons=[],
        missing_fields=[],
    )


def _verdict(per_subnet: dict, samples: list[Sample], population: list[int]) -> dict:
    """Overall verdict over the full non-default population from the snapshot.

    Threshold: >= 95% of the population must be a measured subnet. The sign of
    reroute is checked PER SUBNET (different subnets may legitimately move in
    opposite directions); it is not a single global sign. The unresolved list
    includes every population netuid that is not measured (inconclusive AND
    not_eligible).
    """
    pop = sorted({int(n) for n in (population or [])})
    status_by = {str(k): (v or {}).get("status") for k, v in per_subnet.items()}
    pop_set = set(pop)
    measured = sorted(
        int(k) for k, s in per_subnet.items()
        if s.get("status") == "measured" and int(k) in pop_set)
    required = math.ceil(0.95 * len(pop)) if pop else 0
    inconclusive = sorted(
        n for n in pop if status_by.get(str(n)) == "inconclusive")
    not_eligible = sorted(
        n for n in pop if status_by.get(str(n)) == "not_eligible")
    unresolved = sorted(pop_set - set(measured))

    signs_by_subnet: dict[int, set[int]] = {}
    for sample in samples:
        if sample.status != "measured":
            continue
        value = (sample.observation or {}).get("reroute_abs")
        if value is None:
            continue
        sign = 1 if value > 0 else (-1 if value < 0 else 0)
        signs_by_subnet.setdefault(int(sample.anchor.netuid), set()).add(sign)
    sign_unstable = sorted(
        n for n in measured if len(signs_by_subnet.get(n, set())) != 1)
    sign_stable = bool(measured) and not sign_unstable

    conclusive = bool(pop) and len(measured) >= required and sign_stable
    reasons = []
    if len(measured) < required:
        reasons.append({
            "code": "insufficient_measured_population",
            "detail": (f"{len(measured)} measured of {len(pop)} non-default "
                       f"subnets; need {required} (95%)"),
        })
    if sign_unstable:
        reasons.append({
            "code": "reroute_sign_unstable",
            "detail": f"reroute sign differs across samples for netuids {sign_unstable}",
        })
    return {
        "conclusive": conclusive,
        "measured_count": len(measured),
        "required_measured_count": required,
        "evaluated_population_count": len(pop),
        # inconclusive_netuids lists every unresolved netuid, including
        # not_eligible (kept also separately); unresolved_netuids is the same set.
        "inconclusive_netuids": unresolved,
        "inconclusive_only_netuids": inconclusive,
        "not_eligible_netuids": not_eligible,
        "unresolved_netuids": unresolved,
        "sign_unstable_netuids": sign_unstable,
        "reroute_confirmed": bool(conclusive and sign_stable),
        "reasons": reasons,
    }


def build_artifact(samples: list[Sample], *, generated_at: str, rpc_url: str,
                   snapshot: dict, population: list[int]) -> dict:
    per_subnet: dict[str, dict] = {}
    for sample in samples:
        key = str(sample.anchor.netuid)
        bucket = per_subnet.setdefault(key, [])
        if isinstance(bucket, list):
            bucket.append(sample)
    summaries = {
        key: summarize_subnet(bucket) for key, bucket in per_subnet.items()
    }
    plan: dict[str, dict] = {}
    for sample in samples:
        entry = plan.setdefault(str(sample.anchor.netuid), {
            "blocks": [], "epoch_indices": [], "dates": []})
        if sample.anchor.block_number not in entry["blocks"]:
            entry["blocks"].append(sample.anchor.block_number)
        if sample.epoch_index is not None and sample.epoch_index not in entry["epoch_indices"]:
            entry["epoch_indices"].append(sample.epoch_index)
        day = str(sample.anchor.block_timestamp)[:10]
        if day and day not in entry["dates"]:
            entry["dates"].append(day)
    for entry in plan.values():
        entry["blocks"].sort()
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "rpc_url": rpc_url,
        "snapshot": snapshot,
        "population": {
            "netuids": list(population),
            "watchlist": list(WATCHLIST),
            "controls": list(CONTROLS),
            "negative_controls": list(NEGATIVE_CONTROLS),
            "non_default_subnet_count": NON_DEFAULT_POPULATION_COUNT,
        },
        "samples": [_serialize_sample(s) for s in samples],
        "per_subnet": summaries,
        "verdict": _verdict(summaries, samples, population),
        "sampling_plan": plan,
        "sources": SOURCES,
    }


def _replay(fixture_path: str) -> tuple[list[Sample], dict, list[int], str, str]:
    fixture = json.loads(Path(fixture_path).read_text())
    sample = sample_from_fixture(fixture)
    anchor = fixture["anchor"]
    snapshot = {
        "block_number": anchor["block_number"],
        "block_hash": anchor["block_hash"],
        "block_timestamp": anchor["block_timestamp"],
        "spec_version": anchor["spec_version"],
        "source": fixture.get("provenance", {}).get("recorded_from", []),
    }
    generated_at = fixture.get("generated_at") or anchor["block_timestamp"]
    rpc_url = fixture.get("rpc_url") or "fixture"
    return [sample], snapshot, [anchor["netuid"]], generated_at, rpc_url


# ---------------------------------------------------------------------------
# Live read-only collection (public RPC; never run by tests)
# ---------------------------------------------------------------------------


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


def _rpc_callable(url: str):
    """Return a (method, params) JSON-RPC callable for the archive endpoint."""
    from scripts import protocol_snapshot as snapshot_module

    def call(method: str, params=None):
        return snapshot_module.rpc(url, method, params, timeout=60, retries=1)

    return call


def _hex_to_int(raw: Any) -> int | None:
    if not raw:
        return None
    from scripts import protocol_snapshot as snapshot_module
    return int.from_bytes(snapshot_module._hex_bytes(raw), "little")


def _build_sampling_plan(rpc_call, netuids: list[int], samples: int,
                         snapshot_block: int | None = None):
    """Build a date- and epoch-spanning block plan from archive state.

    Candidates are the head block, a backward grid (PLAN_STEP_BLOCKS) and the
    snapshot/spec-first block 9793581. SubnetEpochIndex is read for every
    netuid at every candidate via one state_queryStorageAt batch. For each
    netuid the most recent combination of `samples` blocks is chosen whose
    epoch_index values are all distinct and, for the 3-sample verdict gate,
    which spans at least two UTC dates. Returns (plan, issues).
    """
    from scripts import protocol_snapshot as snapshot_module

    header = rpc_call("chain_getHeader")
    head = int(header["number"], 16)
    candidates: list[int] = []

    def add(block):
        try:
            block = int(block)
        except (TypeError, ValueError):
            return
        if 0 < block <= head and block not in candidates:
            candidates.append(block)

    add(head)
    for index in range(1, PLAN_MAX_CANDIDATES):
        add(head - index * PLAN_STEP_BLOCKS)
    if snapshot_block:
        add(snapshot_block)
    add(FIRST_ARCHIVE_BLOCK)

    key_to_netuid = {
        snapshot_module.storage_key("SubtensorModule", "SubnetEpochIndex", n): n
        for n in netuids
    }
    epoch_maps: dict[int, dict[int, int]] = {}
    dates: dict[int, str] = {}
    for block in candidates:
        try:
            block_hash = rpc_call("chain_getBlockHash", [block])
            if not block_hash:
                continue
            ts_raw = rpc_call("state_getStorage", [
                snapshot_module.storage_key("Timestamp", "Now"), block_hash])
            ts_ms = _hex_to_int(ts_raw)
            if ts_ms is None:
                continue
            date = datetime.fromtimestamp(
                ts_ms / 1000, tz=timezone.utc).date().isoformat()
            result = rpc_call("state_queryStorageAt", [
                list(key_to_netuid), block_hash])
            changes = None
            if isinstance(result, list):
                for entry in result:
                    if isinstance(entry, dict) and entry.get("block") == block_hash:
                        changes = entry.get("changes")
                        break
            if changes is None:
                continue
            epochs: dict[int, int] = {}
            for key, value in changes:
                netuid = key_to_netuid.get(key)
                if netuid is None or not value:
                    continue
                epoch = _hex_to_int(value)
                if epoch is not None:
                    epochs[netuid] = epoch
            if epochs:
                epoch_maps[block] = epochs
                dates[block] = date
        except Exception:
            # An archive block may be unavailable; try the next candidate.
            continue

    if not epoch_maps:
        raise RuntimeError("no readable archive candidate blocks for epoch sampling")

    plan: dict[int, list[int]] = {}
    issues: dict[int, str] = {}
    for netuid in netuids:
        available = [b for b in candidates
                     if epoch_maps.get(b, {}).get(netuid) is not None]
        best = None
        if len(available) >= samples:
            for combo in itertools.combinations(available, samples):
                epochs = {epoch_maps[b][netuid] for b in combo}
                if len(epochs) != samples:
                    continue
                combo_dates = {dates[b] for b in combo}
                if samples >= 3 and len(combo_dates) < 2:
                    continue
                score = (
                    1 if snapshot_block and snapshot_block in combo else 0,
                    len(combo_dates), sum(combo),
                )
                if best is None or score > best[0]:
                    best = (score, list(combo))
        if best is not None:
            plan[netuid] = best[1]
        elif available:
            # Best effort: still collect measurable samples, but the summary
            # will report the failed verdict criteria rather than hide them.
            plan[netuid] = sorted(available, reverse=True)[:samples]
            issues[netuid] = (
                "no combination of readable candidates has distinct epochs on "
                "two UTC dates; verdict will be inconclusive"
            )
        else:
            plan[netuid] = []
            issues[netuid] = "no readable archive candidate for this netuid"
    return plan, issues


async def _storage(sub, item: str, netuid: int | None, block_hash: str) -> Any:
    params = [] if netuid is None else [netuid]
    return await sub.substrate.query(
        module="SubtensorModule", storage_function=item, params=params,
        block_hash=block_hash)


async def _query_map_at(sub, item: str, netuid: int, block_hash: str) -> dict:
    """query_map at the pinned hash -> {hotkey: raw amount}."""
    try:
        result = await sub.substrate.query_map(
            module="SubtensorModule", storage_function=item, params=[netuid],
            block_hash=block_hash)
    except TypeError:
        result = await sub.substrate.query_map(
            module="SubtensorModule", storage_function=item, params=[netuid])
    if hasattr(result, "retrieve_all_records"):
        # AsyncQueryMapResult (async_substrate_interface) must be drained.
        rows = await result.retrieve_all_records()
    elif isinstance(result, tuple):
        rows = result[0]
    else:
        rows = list(result)
    out: dict = {}
    for key, value in rows:
        hotkey = str(key)
        out[hotkey] = to_int(getattr(value, "value", value))
    return out


def _metagraph_neurons(mg) -> list[dict]:
    take = getattr(mg, "delegate_take", None)
    neurons = []
    for i in range(int(mg.n)):
        neurons.append({
            "uid": i, "hotkey": mg.hotkeys[i], "coldkey": mg.coldkeys[i],
            "stake": float(mg.S[i]), "incentive": float(mg.I[i]),
            "emission": float(mg.E[i]), "consensus": float(mg.C[i]),
            "dividends": float(mg.D[i]), "active": bool(mg.active[i]),
            "alpha_stake": float(mg.AS[i]),
            "total_stake": float(mg.TS[i]),
            "validator_trust": float(mg.Tv[i]),
            "block_at_registration": int(mg.block_at_registration[i]),
            "delegate_take": (float(take[i]) if take is not None else None),
        })
    return neurons


async def _block_spec_version(sub, block_hash: str) -> int:
    """Read the runtime specVersion at a block hash with an SDK API that exists.

    async_substrate_interface (2.0.4 used by bittensor 10.3.2, and 2.2.1 used
    by 10.5.0) expose get_block_runtime_info(block_hash) (alias
    get_block_runtime_version); there is no get_runtime_version method.
    """
    substrate = getattr(sub, "substrate", None)
    for name in ("get_block_runtime_info", "get_block_runtime_version"):
        fn = getattr(substrate, name, None)
        if fn is not None:
            info = await _maybe_await(fn(block_hash))
            if isinstance(info, dict) and info.get("specVersion") is not None:
                return int(info["specVersion"])
    rpc_request = getattr(substrate, "rpc_request", None)
    if rpc_request is not None:
        result = await _maybe_await(rpc_request(
            "state_getRuntimeVersion", [block_hash]))
        if isinstance(result, dict):
            version = result.get("result", result)
            if isinstance(version, dict) and version.get("specVersion") is not None:
                return int(version["specVersion"])
    raise AttributeError("no runtime-version API on the substrate interface")


def _gate_row_for_netuid(rows, netuid: int):
    """Return the get_all_emission_gate_info row for netuid, or None."""
    for row in rows or []:
        if isinstance(row, dict):
            value = row.get("netuid")
        elif isinstance(row, (list, tuple)) and row:
            value = row[0]
        else:
            value = getattr(row, "netuid", None)
        try:
            if value is not None and int(value) == int(netuid):
                return row
        except (TypeError, ValueError):
            continue
    return None


async def _sample_eligibility(sub, netuid: int, block_hash: str):
    """R1.5 eligibility from state at the sample block.

    Returns (eligible, reasons, missing_fields). subnet_emission_enabled false
    -> not_eligible (reason subnet_emission_enabled_false). A returned
    get_all_emission_gate_info list without this netuid -> not_eligible
    (reason gate_row_missing, missing_fields ['gate_row']). If the reads fail
    or the fake/older interface returns None we cannot determine eligibility
    and stay eligible (the sample then goes through the normal verdict gates).
    """
    reasons: list[dict] = []
    missing: list[str] = []
    enabled = None
    try:
        raw = await _storage(sub, "SubnetEmissionEnabled", netuid, block_hash)
        if raw is None:
            enabled = True  # ValueQuery DefaultTrue
        else:
            inner = getattr(raw, "value", raw)
            if isinstance(inner, dict):
                inner = inner.get("value", inner.get("bits"))
            enabled = bool(inner)
    except Exception:
        enabled = None
    if enabled is False:
        reasons.append({
            "code": "subnet_emission_enabled_false",
            "detail": f"SubnetEmissionEnabled[{netuid}] is false at the sample block",
        })
        return False, reasons, missing

    gate_rows = None
    try:
        gate_rows = await _maybe_await(sub.substrate.runtime_call(
            "SubnetInfoRuntimeApi", "get_all_emission_gate_info", [],
            block_hash=block_hash))
    except Exception:
        gate_rows = None
    if isinstance(gate_rows, (list, tuple)):
        if _gate_row_for_netuid(gate_rows, netuid) is None:
            reasons.append({
                "code": "gate_row_missing",
                "detail": f"get_all_emission_gate_info has no row for netuid {netuid}",
            })
            missing.append("gate_row")
            return False, reasons, missing
    return True, reasons, missing


async def _collect_live_sample(sub, netuid: int, block_number: int,
                               snapshot_gate_state: dict | None) -> Sample:
    """Read one same-block sample. Any read/shape failure -> incomplete."""
    reasons: list[dict] = []
    missing: list[str] = []
    anchor = SampleAnchor(netuid=netuid, block_number=block_number, block_hash="",
                          block_timestamp="", spec_version=0)
    obs: dict = {"gate_state": snapshot_gate_state or {}}
    source_blocks: dict[str, int] = {}
    epoch_index = epoch_block = previous_epoch_block = epoch_spacing = None
    tempo = 0
    consensus = None
    mechanism_count = 1
    mechanism_split = None
    try:
        block_hash = await sub.get_block_hash(block_number)
        anchor = SampleAnchor(
            netuid=netuid, block_number=block_number, block_hash=block_hash,
            block_timestamp=anchor.block_timestamp, spec_version=0)
        spec_version = await _block_spec_version(sub, block_hash)
        raw_ts = await _maybe_await(sub.substrate.query(
            module="Timestamp", storage_function="Now", params=[],
            block_hash=block_hash))
        ts_ms = to_int(raw_ts)
        block_timestamp = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).isoformat()
        anchor = SampleAnchor(netuid=netuid, block_number=block_number,
                              block_hash=block_hash, block_timestamp=block_timestamp,
                              spec_version=spec_version)
        eligible, elig_reasons, elig_missing = await _sample_eligibility(
            sub, netuid, block_hash)
        if eligible is False:
            return Sample(anchor=anchor, source_blocks={}, observation=obs,
                          status="not_eligible", reasons=elig_reasons,
                          missing_fields=elig_missing)
        mg = await sub.metagraph(netuid=netuid, block=block_number)
        neurons = _metagraph_neurons(mg)
        owner_hotkey = getattr(mg, "owner_hotkey", None)
        if owner_hotkey is None:
            raw_owner = await _storage(sub, "SubnetOwnerHotkey", netuid, block_hash)
            owner_hotkey = str(getattr(raw_owner, "value", raw_owner))
        meta = metagraph_observation(neurons, owner_hotkey)
        obs.update(meta)
        source_blocks["metagraph"] = block_number
        source_blocks["owner"] = block_number
        epoch_index = to_int(await _storage(sub, "SubnetEpochIndex", netuid, block_hash))
        epoch_block = to_int(await _storage(sub, "LastEpochBlock", netuid, block_hash))
        tempo = to_int(await _storage(sub, "Tempo", netuid, block_hash))
        # Measure the previous epoch block from archive state: read LastEpochBlock
        # at epoch_block - 1 (it still holds the previous epoch's start). Never
        # fabricate spacing == tempo.
        previous_epoch_block = None
        epoch_spacing = None
        if epoch_block and epoch_block > 1:
            try:
                previous_hash = await sub.get_block_hash(epoch_block - 1)
                previous_raw = await _storage(
                    sub, "LastEpochBlock", netuid, previous_hash)
                if previous_raw is not None:
                    previous_epoch_block = to_int(previous_raw)
                    previous_epoch_index = to_int(await _storage(
                        sub, "SubnetEpochIndex", netuid, previous_hash))
                    if (0 < previous_epoch_block < epoch_block
                            and previous_epoch_index == epoch_index - 1):
                        epoch_spacing = epoch_block - previous_epoch_block
                    else:
                        previous_epoch_block = None
            except Exception:
                previous_epoch_block = None
                epoch_spacing = None
        consensus_raw = await _storage(sub, "SubnetEpochConsensus", netuid, block_hash)
        consensus = str(getattr(consensus_raw, "value", consensus_raw))
        mechanism_count = to_int(await _storage(sub, "MechanismCountCurrent", netuid, block_hash)) or 1
        split_raw = await _storage(sub, "MechanismEmissionSplit", netuid, block_hash)
        split_val = getattr(split_raw, "value", split_raw)
        mechanism_split = [int(x) for x in split_val] if isinstance(split_val, (list, tuple)) else None
        weights_info = await _maybe_await(sub.substrate.runtime_call(
            "SubnetInfoRuntimeApi", "get_subnet_emission_weights_v2", [netuid],
            block_hash=block_hash))
        weights = decode_emission_weights_v2(weights_info)
        if weights is None:
            raise ValueError("emission weights v2 decode returned None")
        source_blocks["weights"] = block_number
        alpha_map = await _query_map_at(sub, "AlphaDividendsPerSubnet", netuid, block_hash)
        root_map = await _query_map_at(sub, "RootAlphaDividendsPerSubnet", netuid, block_hash)
        source_blocks["payout"] = block_number
        takes: dict[str, float] = {}
        for hotkey in set(alpha_map) | set(root_map):
            raw_take = await _maybe_await(sub.substrate.query(
                module="SubtensorModule", storage_function="Delegates",
                params=[hotkey], block_hash=block_hash))
            takes[hotkey] = read_take(raw_take)
        source_blocks["take"] = block_number
        div = realized_alpha_dividends(
            alpha_rao_by_hotkey=alpha_map, root_rao_by_hotkey=root_map,
            take_by_hotkey=takes, weights=weights, T_E=obs["T_E"], tempo=tempo,
            epoch_spacing=epoch_spacing)
        obs.update(div)
        actual = weights.get("actual_shares") or {}
        obs.update({
            "V": (weights.get("shares") or {}).get("validator", 0.0),
            "M": (weights.get("shares") or {}).get("miner", 0.0),
            "root": actual.get("root", weights.get("root_share", 0.0)),
            "s_alpha_weight": actual.get("validator", 0.0),
            "tempo": tempo,
        })
        status = "measured" if not div.get("reasons") else "incomplete"
        return Sample(anchor=anchor, source_blocks=source_blocks,
                      epoch_index=epoch_index, epoch_block=epoch_block,
                      previous_epoch_block=previous_epoch_block,
                      epoch_spacing=epoch_spacing, tempo=tempo,
                      epoch_consensus=consensus, mechanism_count=mechanism_count,
                      mechanism_emission_split=mechanism_split, observation=obs,
                      status=status, reasons=div.get("reasons", []),
                      missing_fields=[])
    except Exception as exc:
        reasons.append({"code": "read_failed", "detail": f"{type(exc).__name__}: {exc}"})
        for field in ("T_E", "A_gross", "R_gross", "r_alpha", "r_alpha_emission"):
            if field not in obs:
                missing.append(field)
        return Sample(anchor=anchor, source_blocks=source_blocks,
                      epoch_index=epoch_index, epoch_block=epoch_block,
                      previous_epoch_block=previous_epoch_block,
                      epoch_spacing=epoch_spacing, tempo=tempo,
                      epoch_consensus=consensus, mechanism_count=mechanism_count,
                      mechanism_emission_split=mechanism_split, observation=obs,
                      status="incomplete", reasons=reasons,
                      missing_fields=missing)


def _default_netuids(snapshot_data: dict) -> list[int]:
    """Default sampling population: 60 non-default UNION the 25 forced netuids.

    R1.3 requires all 60 non-default subnets plus the 20 forced watchlist, 3
    controls and 2 negative controls. They are not all non-default: the union
    is 71 netuids. The verdict population stays the 60 non-default subnets.
    """
    return sorted(set(_non_default_netuids(snapshot_data))
                  | set(WATCHLIST) | set(CONTROLS) | set(NEGATIVE_CONTROLS))


def _non_default_netuids(snapshot_data: dict) -> list[int]:
    """The 60 non-default subnets from the snapshot's emission_weights.is_default."""
    out = []
    for subnet in snapshot_data.get("subnets") or []:
        weights = subnet.get("emission_weights") or {}
        if not weights.get("is_default", False):
            out.append(int(subnet["netuid"]))
    return out


async def _live_run(args) -> tuple[list[Sample], dict, list[int], str, str]:
    from bittensor import AsyncSubtensor

    snapshot_data = {}
    if args.snapshot and Path(args.snapshot).exists():
        snapshot_data = json.loads(Path(args.snapshot).read_text())
    snapshot_block = snapshot_data.get("block_number")
    gate_state = snapshot_data.get("gate_state")
    non_default = _non_default_netuids(snapshot_data)
    if args.netuids:
        netuids = [int(n.strip()) for n in args.netuids.split(",") if n.strip()]
    else:
        netuids = _default_netuids(snapshot_data)

    rpc_call = _rpc_callable(args.archive_rpc)
    plan, plan_issues = _build_sampling_plan(
        rpc_call, netuids, args.samples, snapshot_block)

    samples: list[Sample] = []
    async with AsyncSubtensor(network=args.archive_ws) as sub:
        for netuid in netuids:
            for block in plan.get(netuid, []):
                sample = await _collect_live_sample(
                    sub, netuid, block, gate_state)
                samples.append(sample)

    # The verdict population is ALWAYS the snapshot's 60 non-default subnets
    # (a CLI subset only selects which ones to sample, never the threshold).
    population = non_default or list(netuids)
    snapshot = {
        "block_number": snapshot_block,
        "block_hash": snapshot_data.get("block_hash"),
        "block_timestamp": snapshot_data.get("block_timestamp"),
        "spec_version": snapshot_data.get("spec_version"),
        "block_emission_tao": (snapshot_data.get("gate_state") or {}).get(
            "block_emission_tao"),
        "sampling_plan_issues": {str(k): v for k, v in plan_issues.items()},
        "archive_rpc": args.archive_rpc,
        "archive_ws": args.archive_ws,
    }
    generated_at = datetime.now(timezone.utc).isoformat()
    return samples, snapshot, population, generated_at, args.archive_rpc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only realized-emission split study (R1).")
    parser.add_argument("--snapshot", default=str(DEFAULT_SNAPSHOT))
    parser.add_argument("--netuids", default="")
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--no-network", action="store_true")
    parser.add_argument("--fixture", default="")
    parser.add_argument("--archive-rpc", "--rpc", dest="archive_rpc",
                        default=DEFAULT_ARCHIVE_RPC,
                        help="HTTP JSON-RPC archive endpoint for old state")
    parser.add_argument("--archive-ws", "--ws-endpoint", dest="archive_ws",
                        default=DEFAULT_ARCHIVE_WS,
                        help="websocket archive endpoint for metagraph reads")
    args = parser.parse_args(argv)

    if args.fixture:
        if not args.no_network:
            parser.error("--fixture requires --no-network (deterministic replay only)")
        samples, snapshot, population, generated_at, rpc_url = _replay(args.fixture)
    elif args.no_network:
        parser.error("--no-network requires --fixture")
    else:
        samples, snapshot, population, generated_at, rpc_url = asyncio.run(
            _live_run(args))
    artifact = build_artifact(samples, generated_at=generated_at, rpc_url=rpc_url,
                              snapshot=snapshot, population=population)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(artifact, indent=2, sort_keys=True,
                                   ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
