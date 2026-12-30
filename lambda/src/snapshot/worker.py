"""Slim snapshot worker: block-pinned per-subnet reads and raw adoption."""

from __future__ import annotations

import asyncio
import copy
import gzip
import json
import logging
import os
import time
import uuid
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError

from src.chain_values import (
    decode_credited_flow, decode_ema_tao_flow, decode_emission_gate_info,
    decode_emission_weights, decode_emission_weights_v2, decode_miner_burned,
    decode_u64f64, root_proportion as compute_root_proportion, to_int,
)
from src.config import get_config as get_app_config
from src.execution_budget import acquire_invocation_budget, budget_exhausted
from src.snapshot import ids
from src.snapshot import protocol as protocol_mod
from src.snapshot.ledger import SnapshotLedger
from src.validation import validate_metagraph

logger = logging.getLogger("tao-pipeline")

try:
    from bittensor import AsyncSubtensor
except Exception:  # pragma: no cover
    AsyncSubtensor = None

_PROTOCOL_CACHE: dict = {}

DENIED_STORAGE_ITEMS = frozenset({
    "SubnetEmissionWeights", "SubnetEmissionEnabled", "MinerBurned",
    "BlockEmission", "EmissionGateBar",
})
DENIED_RUNTIME_CALLS = frozenset({
    "get_all_credited_flow", "get_all_emission_gate_info", "get_flow_params",
    "get_block_emission", "get_all_subnets_netuid",
})
ALLOWED_STORAGE_ITEMS = frozenset({
    "SubnetEmaTaoFlow", "SubnetTaoFlow", "SubnetVolume",
    "RegistrationsThisInterval", "SubnetOwner", "SubnetOwnerHotkey",
    "SubnetTaoInEmission", "SubnetAlphaOutEmission", "TotalStake",
    "SubnetOwnerCut", "SubnetExcessTao", "SubnetLocked", "SubnetMovingPrice",
    "SubnetProtocolFlow", "Burn", "SubnetTAO", "SubnetAlphaIn",
    "SubnetAlphaOut", "TaoWeight",
})


class NonRetryableError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class TerminalProtocolError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class ChainReadError(RuntimeError):
    """A per-subnet chain read failed transiently (never zero-filled)."""


class BlockPinError(RuntimeError):
    """A read returned data for a block different from the snapshot pin."""


def _s3(app=None):
    app = app or get_app_config()
    return boto3.client("s3", region_name=app.region)


def _sqs(app=None):
    app = app or get_app_config()
    return boto3.client("sqs", region_name=app.region)


def _get_bytes(s3, bucket: str, key: str) -> Optional[bytes]:
    try:
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def _collection_url() -> str:
    return os.environ.get("COLLECTION_QUEUE_URL") or os.environ.get("TAO_COLLECTION_QUEUE_URL", "")


def _collection_dlq_url() -> str:
    return (os.environ.get("COLLECTION_DLQ_URL")
            or os.environ.get("TAO_COLLECTION_DLQ_URL", ""))


def _process_url() -> str:
    return os.environ.get("PROCESS_QUEUE_URL", "")


def work_body(snapshot_id: str, netuid: int) -> str:
    return json.dumps({"v": 1, "kind": "snapshot_subnet_work",
                       "snapshot_id": snapshot_id, "netuid": int(netuid)},
                      separators=(",", ":"))


def process_body(snapshot_id: str, netuid: int, cycle_date: str) -> str:
    return json.dumps({
        "v": 1, "snapshot_id": snapshot_id, "netuid": int(netuid),
        "date": cycle_date, "cycle_id": snapshot_id,
        "trace_id": f"{snapshot_id}-{int(netuid)}",
    }, separators=(",", ":"))


def _send_dlq(app, snapshot_id: str, netuid: int, failure_code: str,
              attempts: int, body_text: Optional[str] = None) -> None:
    url = _collection_dlq_url()
    if not url:
        return
    body = body_text or json.dumps({
        "v": 1, "kind": "snapshot_subnet_dlq", "snapshot_id": snapshot_id,
        "netuid": int(netuid), "error_code": failure_code,
        "collect_attempts": int(attempts),
    }, separators=(",", ":"))
    _sqs(app).send_message(
        QueueUrl=url,
        MessageBody=body,
        MessageAttributes={
            "snapshot_id": {"DataType": "String", "StringValue": str(snapshot_id)},
            "netuid": {"DataType": "Number", "StringValue": str(int(netuid))},
            "error_code": {"DataType": "String", "StringValue": str(failure_code)},
            "collect_attempts": {"DataType": "Number", "StringValue": str(int(attempts))},
        },
    )


def get_protocol(snapshot_id: str, snapshot: Optional[dict] = None,
                 ledger: Optional[SnapshotLedger] = None, s3=None,
                 data_bucket: Optional[str] = None, app=None) -> dict:
    app = app or get_app_config()
    ledger = ledger or SnapshotLedger(app)
    s3 = s3 or _s3(app)
    data_bucket = data_bucket or app.storage.bucket_name
    snapshot = snapshot or ledger.get_snapshot(snapshot_id)
    if not snapshot:
        raise TerminalProtocolError("PROTOCOL_SNAPSHOT_MISSING")
    expected_sha = snapshot.get("protocol_sha256")
    cache_key = (snapshot_id, expected_sha)
    if cache_key in _PROTOCOL_CACHE:
        cached = _PROTOCOL_CACHE[cache_key]
        if (cached.get("snapshot_id") == snapshot_id
                and cached.get("block_hash") == snapshot.get("block_hash")):
            return cached
        _PROTOCOL_CACHE.pop(cache_key, None)
    key = snapshot.get("protocol_key") or ids.protocol_key(snapshot_id)
    body = _get_bytes(s3, data_bucket, key)
    if body is None:
        raise TerminalProtocolError("PROTOCOL_SNAPSHOT_MISSING")
    if expected_sha and ids.sha256_hex(body) != expected_sha:
        raise TerminalProtocolError("PROTOCOL_SHA_MISMATCH")
    try:
        payload = json.loads(gzip.decompress(body))
    except Exception:
        raise TerminalProtocolError("PROTOCOL_BLOCK_MISMATCH")
    if (payload.get("snapshot_id") != snapshot_id
            or payload.get("block_hash") != snapshot.get("block_hash")
            or payload.get("block_number") != snapshot.get("block_number")):
        raise TerminalProtocolError("PROTOCOL_BLOCK_MISMATCH")
    if len(_PROTOCOL_CACHE) >= 2:
        _PROTOCOL_CACHE.pop(next(iter(_PROTOCOL_CACHE)))
    _PROTOCOL_CACHE[cache_key] = payload
    return payload


_STORAGE_ABSENT = object()


async def _query(sub, storage_function: str, params: list, pin):
    if storage_function in DENIED_STORAGE_ITEMS:
        raise NonRetryableError("BLOCK_PIN_VIOLATION",
                                f"denied storage item {storage_function}")
    try:
        value = await sub.substrate.query(
            module="SubtensorModule", storage_function=storage_function,
            params=params, block_hash=pin.hash)
    except Exception as exc:
        raise ChainReadError(f"storage query {storage_function} failed: {exc}") from exc
    return _STORAGE_ABSENT if value is None else value


def _q(value):
    return None if value is _STORAGE_ABSENT else value


def _meta(snapshot: dict, netuid: int, extra: Optional[dict] = None) -> dict:
    metadata = {
        "netuid": int(netuid),
        "cycle_id": snapshot.get("cycle_date"),
        "collected_at": snapshot.get("created_at"),
        "source_block_number": snapshot.get("block_number"),
        "source_block_hash": snapshot.get("block_hash"),
        "snapshot_id": snapshot.get("snapshot_id"),
    }
    if extra:
        metadata.update(extra)
    return metadata


async def _fetch_docs(sub, pin, snapshot: dict, netuid: int, record: dict):
    snapshot_id = snapshot["snapshot_id"]
    mg = await sub.metagraph(netuid=netuid, block=pin.number)
    observed_block = getattr(mg, "block", None)
    if observed_block is None:
        raise BlockPinError("metagraph did not expose its block number")
    try:
        observed_number = int(observed_block)
    except (TypeError, ValueError):
        raise BlockPinError("metagraph block number is unreadable")
    if observed_number != int(pin.number):
        raise BlockPinError(
            f"metagraph block {observed_number} != pin {pin.number}")
    neurons = []
    for i in range(int(mg.n)):
        neuron = {
            "uid": i,
            "hotkey": mg.hotkeys[i],
            "coldkey": mg.coldkeys[i],
            "stake": float(mg.S[i]),
            "incentive": float(mg.I[i]),
            "emission": float(mg.E[i]),
            "consensus": float(mg.C[i]),
            "dividends": float(mg.D[i]),
            "validator_trust": float(mg.Tv[i]),
            "active": bool(mg.active[i]),
            "alpha_stake": float(mg.AS[i]),
            "total_stake": float(mg.TS[i]),
            "block_at_registration": int(mg.block_at_registration[i]),
            "validator_permit": bool(mg.validator_permit[i]),
        }
        neurons.append(neuron)
    for neuron in neurons:
        if neuron["validator_permit"] and neuron["dividends"] > 0:
            try:
                take = await sub.get_delegate_take(
                    neuron["hotkey"], block=pin.number, block_hash=pin.hash)
                neuron["delegate_take"] = float(take)
            except Exception as exc:
                raise ChainReadError(
                    f"delegate_take read failed for {neuron['hotkey']}: {exc}") from exc
        else:
            neuron["delegate_take"] = None
    owner_hotkey = getattr(mg, "owner_hotkey", None)
    owner_diag = {
        "incentive": None, "owner_uid": None, "owner_hotkey": owner_hotkey,
        "source_block_number": int(mg.block), "status": "missing",
    }
    if owner_hotkey:
        for neuron in neurons:
            if neuron["hotkey"] == owner_hotkey:
                share = min(1.0, max(0.0, float(neuron["incentive"])))
                owner_diag = {
                    "incentive": share, "owner_uid": int(neuron["uid"]),
                    "owner_hotkey": owner_hotkey,
                    "source_block_number": int(mg.block), "status": "measured",
                }
                break
    metagraph_doc = {
        "metadata": _meta(snapshot, netuid, {
            "neuron_count": int(mg.n), "num_uids": int(mg.num_uids),
            "max_uids": int(mg.max_uids),
            "blocks_since_last_step": int(mg.blocks_since_last_step),
            "owner_incentive_diagnostic": owner_diag,
            "data_quality": "ok",
        }),
        "data": {"neurons": neurons},
    }

    hp = await sub.get_subnet_hyperparameters(
        netuid=netuid, block=pin.number, block_hash=pin.hash)
    hp_dict = {attr: getattr(hp, attr) for attr in dir(hp)
               if not attr.startswith("_") and not callable(getattr(hp, attr))}
    hyper_doc = {"metadata": _meta(snapshot, netuid), "data": hp_dict}

    alpha_price = float(await sub.get_subnet_price(
        netuid=netuid, block=pin.number, block_hash=pin.hash))
    pool_tao_rao = _q(await _query(sub, "SubnetTAO", [netuid], pin))
    pool_alpha_rao = _q(await _query(sub, "SubnetAlphaIn", [netuid], pin))
    alpha_out_rao = _q(await _query(sub, "SubnetAlphaOut", [netuid], pin))
    tao_weight_raw = _q(await _query(sub, "TaoWeight", [], pin))
    tao_root_rao = _q(await _query(sub, "SubnetTAO", [0], pin))
    tao_weight = to_int(tao_weight_raw) / 18446744073709551615
    alpha_supply = (to_int(pool_alpha_rao) + to_int(alpha_out_rao)) / 1e9
    root_proportion = compute_root_proportion(
        to_int(tao_root_rao) / 1e9, tao_weight, alpha_supply)
    alpha_doc = {
        "metadata": _meta(snapshot, netuid),
        "data": {
            "netuid": netuid,
            "alpha_tao_price": alpha_price,
            "pool_tao_liquidity": to_int(pool_tao_rao) / 1e9,
            "pool_alpha_liquidity": to_int(pool_alpha_rao) / 1e9,
            "alpha_out": to_int(alpha_out_rao) / 1e9,
            "alpha_supply": alpha_supply,
            "tao_weight": tao_weight,
            "root_proportion": root_proportion,
        },
    }
    burn_rao = _q(await _query(sub, "Burn", [netuid], pin))
    reg_doc = {
        "metadata": _meta(snapshot, netuid),
        "data": {
            "netuid": netuid,
            "registration_cost_rao": to_int(burn_rao),
            "registration_cost_tao": to_int(burn_rao) / 1e9,
        },
    }

    ema_flow = _q(await _query(sub, "SubnetEmaTaoFlow", [netuid], pin))
    tao_flow = _q(await _query(sub, "SubnetTaoFlow", [netuid], pin))
    volume = _q(await _query(sub, "SubnetVolume", [netuid], pin))
    regs = _q(await _query(sub, "RegistrationsThisInterval", [netuid], pin))
    owner = _q(await _query(sub, "SubnetOwner", [netuid], pin))
    owner_hotkey_val = _q(await _query(sub, "SubnetOwnerHotkey", [netuid], pin))
    tao_in_emission = _q(await _query(sub, "SubnetTaoInEmission", [netuid], pin))
    alpha_out_emission = _q(await _query(sub, "SubnetAlphaOutEmission", [netuid], pin))
    total_stake = _q(await _query(sub, "TotalStake", [], pin))
    owner_cut = _q(await _query(sub, "SubnetOwnerCut", [], pin))
    excess_tao = _q(await _query(sub, "SubnetExcessTao", [netuid], pin))
    locked = _q(await _query(sub, "SubnetLocked", [netuid], pin))
    moving_price = _q(await _query(sub, "SubnetMovingPrice", [netuid], pin))
    protocol_flow = _q(await _query(sub, "SubnetProtocolFlow", [netuid], pin))
    ema_flow_last_block, ema_flow_val = decode_ema_tao_flow(ema_flow)

    gate_state = copy.deepcopy(record.get("gate_state") or
                               (record.get("data") or {}).get("gate_state") or {})
    # The protocol record itself does not carry gate_state; the payload does.
    qualities = list(record.get("quality_flags") or [])
    shared_weights = record.get("emission_weights")
    if hasattr(sub, "get_subnet_emission_weights_v2"):
        # Test/older-SDK compatibility path. bittensor 10.5.0 has no such method;
        # production calls the runtime API through substrate.runtime_call.
        v2_raw = await sub.get_subnet_emission_weights_v2(
            netuid=netuid, block=pin.number, block_hash=pin.hash)
    else:
        v2_raw = await sub.substrate.runtime_call(
            "SubnetInfoRuntimeApi", "get_subnet_emission_weights_v2",
            [int(netuid)], block_hash=pin.hash)
    v2_decoded = decode_emission_weights_v2(v2_raw) if v2_raw is not None else None
    if v2_decoded is not None and shared_weights is not None:
        if list(v2_decoded.get("parts", [])) != list(shared_weights.get("parts", [])):
            raise NonRetryableError("WEIGHT_PARTS_CONFLICT",
                                    f"weight parts conflict for SN{netuid}")
    if v2_decoded is not None:
        if shared_weights is not None:
            weights = {**shared_weights, **v2_decoded}
        else:
            weights = dict(v2_decoded)
            if netuid == 0:
                weights["emission_weights_source"] = "v2"
                if "emission_weights_storage_missing_root" not in qualities:
                    qualities.append("emission_weights_storage_missing_root")
            else:
                raise NonRetryableError("EMISSION_WEIGHTS_MISSING")
    else:
        if shared_weights is not None:
            weights = dict(shared_weights)
            if "emission_weights_v2_unavailable" not in qualities:
                qualities.append("emission_weights_v2_unavailable")
        else:
            raise NonRetryableError("EMISSION_WEIGHTS_MISSING",
                                    f"no emission weights for SN{netuid}")
    burn = copy.deepcopy(record.get("incentive_burn") or {})
    if netuid != 0 and burn.get("status") != "measured":
        raise NonRetryableError("PROTOCOL_BURN_MISSING",
                                f"incentive burn missing for SN{netuid}")
    if netuid == 0 and burn.get("status") == "missing":
        raise NonRetryableError("PROTOCOL_BURN_MISSING")

    block_emission_storage_tao = 0.0
    data = {
        "netuid": netuid,
        "subnet_ema_tao_flow": ema_flow_val,
        "subnet_ema_tao_flow_last_block": ema_flow_last_block,
        "subnet_tao_flow": to_int(tao_flow) if tao_flow else 0,
        "subnet_volume": to_int(volume) / 1e9 if volume else 0,
        "registrations_this_interval": to_int(regs) if regs else 0,
        "subnet_owner": str(owner) if owner else "",
        "subnet_owner_hotkey": str(getattr(owner_hotkey_val, "value", owner_hotkey_val) or ""),
        "tao_in_emission_per_block": to_int(tao_in_emission) / 1e9 if tao_in_emission else 0,
        "alpha_out_emission_per_block": to_int(alpha_out_emission) / 1e9 if alpha_out_emission else 0,
        "block_emission_tao": gate_state.get("block_emission_tao", block_emission_storage_tao),
        "total_network_stake": to_int(total_stake) / 1e9 if total_stake else 0,
        "subnet_owner_cut_pct": to_int(owner_cut) / 65535 if owner_cut else 0,
        "subnet_excess_tao": to_int(excess_tao) / 1e9 if excess_tao else 0,
        "subnet_locked": to_int(locked) / 1e9 if locked else 0,
        "subnet_moving_price_raw": str(moving_price) if moving_price else "0",
        "subnet_protocol_flow": to_int(protocol_flow) if protocol_flow else 0,
        "gate_state": gate_state,
        "emission_weights": weights,
        "subnet_emission_enabled": bool(record.get("subnet_emission_enabled", True)),
        "credited_flow": copy.deepcopy(record.get("credited_flow")),
        "emission_gate_info": copy.deepcopy(record.get("emission_gate_info")),
        "incentive_burn": burn,
        "emission_gate_bar": gate_state.get("emission_gate_bar"),
        "block_emission_storage_tao": gate_state.get("block_emission_storage_tao"),
        "block_emission_storage_stale": gate_state.get("block_emission_storage_stale"),
        "block_emission_tao": gate_state.get("block_emission_tao", 0.5),
        "protocol_block_number": snapshot.get("block_number"),
        "protocol_block_hash": snapshot.get("block_hash"),
        "quality_flags": qualities,
    }
    chain_doc = {
        "metadata": _meta(snapshot, netuid, {"quality_flags": qualities}),
        "data": data,
    }
    return {
        "metagraph": metagraph_doc,
        "hyperparameters": hyper_doc,
        "alpha-prices": alpha_doc,
        "registration-costs": reg_doc,
        "chain-data": chain_doc,
    }, qualities


async def fetch_subnet(pin, netuid: int, snapshot: dict, payload: dict,
                       ledger=None, app=None):
    record = protocol_mod.protocol_record(payload, netuid)
    if record is None:
        raise TerminalProtocolError("PROTOCOL_RECORD_MISSING")
    if netuid != 0:
        if record.get("emission_weights") is None:
            raise TerminalProtocolError("EMISSION_WEIGHTS_MISSING")
        if (record.get("incentive_burn") or {}).get("status") != "measured":
            raise TerminalProtocolError("PROTOCOL_BURN_MISSING")
    # Attach the shared gate state for the chain-data mapping.
    record = dict(record)
    record["gate_state"] = payload.get("gate_state") or {}
    if AsyncSubtensor is None:
        raise RuntimeError("bittensor AsyncSubtensor unavailable")
    try:
        async with AsyncSubtensor() as sub:
            return await _fetch_docs(sub, pin, snapshot, netuid, record)
    except (TerminalProtocolError, BlockPinError, NonRetryableError):
        raise
    except Exception as primary_exc:
        # R4.9: a retryable primary read failure (for example UnknownBlock
        # after lite-state pruning) retries the same pinned block through an
        # explicit archive connection. Never re-pin and never catch
        # asyncio.CancelledError (BaseException).
        logger.warning(
            "Primary snapshot read failed for SN%s at block %s: %s; "
            "retrying explicit archive at the same pin",
            netuid, pin.number, primary_exc)
        async with AsyncSubtensor(network="archive") as sub:
            return await _fetch_docs(sub, pin, snapshot, netuid, record)


def _canonical_doc_bytes(doc: dict) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _write_or_adopt_raw(s3, data_bucket: str, snapshot: dict, netuid: int,
                        docs: dict) -> str:
    snapshot_id = snapshot["snapshot_id"]
    actual = {}
    for family in ids.WORK_FAMILIES:
        key = ids.snapshot_raw_key(family, snapshot_id, netuid)
        body = _get_bytes(s3, data_bucket, key)
        if body is not None:
            try:
                existing = json.loads(body)
            except Exception:
                raise NonRetryableError("RESULT_CONFLICT",
                                        f"unreadable existing raw {key}")
            metadata = existing.get("metadata") or {}
            if (metadata.get("snapshot_id") != snapshot_id
                    or metadata.get("source_block_hash") != snapshot.get("block_hash")
                    or metadata.get("source_block_number") != snapshot.get("block_number")
                    or (metadata.get("netuid") is not None
                        and int(metadata.get("netuid")) != int(netuid))):
                raise NonRetryableError("RESULT_CONFLICT",
                                        f"conflicting existing raw object {key}")
            actual[family] = body
            continue
        body = _canonical_doc_bytes(docs[family])
        try:
            s3.put_object(Bucket=data_bucket, Key=key, Body=body,
                          ContentType="application/json", IfNoneMatch="*")
            actual[family] = body
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("PreconditionFailed", "412"):
                existing_body = _get_bytes(s3, data_bucket, key)
                if existing_body is None:
                    raise
                try:
                    existing = json.loads(existing_body)
                except Exception:
                    raise NonRetryableError("RESULT_CONFLICT", f"unreadable {key}")
                metadata = existing.get("metadata") or {}
                if (metadata.get("snapshot_id") != snapshot_id
                        or metadata.get("source_block_hash") != snapshot.get("block_hash")
                        or metadata.get("source_block_number") != snapshot.get("block_number")):
                    raise NonRetryableError("RESULT_CONFLICT", f"conflicting {key}")
                actual[family] = existing_body
            else:
                raise
    digest_payload = {family: ids.sha256_hex(actual[family])
                      for family in sorted(actual)}
    return ids.sha256_hex(json.dumps(digest_payload, sort_keys=True,
                                     separators=(",", ":")).encode())


def _try_repair_dlq(app, ledger: SnapshotLedger, snapshot_id: str, netuid: int,
                    work: dict) -> bool:
    if work.get("dlq_sent"):
        return False
    attempts = int(work.get("collect_attempts", 0) or 0)
    _send_dlq(app, snapshot_id, netuid,
              work.get("failure_code") or "BLOCK_UNAVAILABLE",
              attempts)
    ledger.mark_dlq_sent(snapshot_id, netuid)
    return True


def _terminal_worker_fail(app, ledger: SnapshotLedger, snapshot_id: str,
                          netuid: int, token: str, code: str, now: int,
                          attempts: int) -> dict:
    ok = ledger.dead_letter(snapshot_id, netuid, token, failure_code=code,
                            failure_source="worker", now=now)
    if not ok:
        return {"status": "noop", "reason": "dead_letter_condition_failed"}
    work = ledger.get_work(snapshot_id, netuid) or {}
    _send_dlq(app, snapshot_id, netuid, code,
              int(work.get("collect_attempts", attempts) or attempts))
    ledger.mark_dlq_sent(snapshot_id, netuid)
    return {"status": "dead_lettered", "snapshot_id": snapshot_id,
            "netuid": netuid, "failure_code": code}


async def handle_snapshot_work(body: dict, context: Any = None, config=None):
    app = get_app_config()
    ledger = SnapshotLedger(app)
    if config is None:
        config = ledger.get_config()
    snapshot_id = body.get("snapshot_id")
    netuid = body.get("netuid")
    if snapshot_id is None or netuid is None:
        return {"status": "error", "error": "malformed snapshot work body"}
    netuid = int(netuid)
    if config.mode == "off":
        return {"status": "noop", "reason": "snapshot_mode_off"}
    snapshot = ledger.get_snapshot(snapshot_id)
    if snapshot is None:
        return {"status": "noop", "reason": "unknown_snapshot"}
    if not config.snapshot_kind_enabled(snapshot):
        return {"status": "noop", "reason": "snapshot_kind_disabled"}
    if snapshot.get("state") not in ("DISPATCHING", "AWAITING_WORKERS"):
        return {"status": "noop", "reason": "snapshot_not_active"}
    now = int(time.time())
    work = ledger.get_work(snapshot_id, netuid)
    if work is None:
        return {"status": "noop", "reason": "work_missing"}
    if work.get("state") == "DEAD_LETTERED":
        if _try_repair_dlq(app, ledger, snapshot_id, netuid, work):
            return {"status": "dlq_repaired", "snapshot_id": snapshot_id,
                    "netuid": netuid}
        return {"status": "noop", "reason": "terminal"}
    if work.get("state") == "SUCCEEDED":
        return {"status": "noop", "reason": "terminal"}
    if work.get("state") == "COLLECTED":
        if not work.get("process_dispatched_at"):
            url = _process_url()
            if url:
                try:
                    _sqs(app).send_message(
                        QueueUrl=url,
                        MessageBody=process_body(snapshot_id, netuid,
                                                 snapshot.get("cycle_date", "")))
                    ledger.mark_process_dispatched(snapshot_id, netuid, now)
                except Exception as exc:
                    logger.warning("Process re-dispatch failed: %s", exc)
        return {"status": "noop", "reason": "already_collected"}
    if work.get("state") == "COLLECT_RETRY_WAIT":
        next_attempt = int(work.get("next_attempt_at", 0) or 0)
        if next_attempt > now:
            url = _collection_url()
            if url:
                delay = min(900, max(0, next_attempt - now))
                _sqs(app).send_message(QueueUrl=url,
                                       MessageBody=work_body(snapshot_id, netuid),
                                       DelaySeconds=delay)
            return {"status": "noop", "reason": "retry_wait"}

    # A snapshot deadline is created_at + deadline_minutes. Reject a deadline
    # outside that legal window as expired/invalid; otherwise trust the ledger
    # (the controller seals at the deadline).
    try:
        from datetime import datetime as _dt
        created_dt = _dt.fromisoformat(str(snapshot.get("created_at")))
        if created_dt.tzinfo is None:
            from datetime import timezone as _tz
            created_dt = created_dt.replace(tzinfo=_tz.utc)
        created_epoch = created_dt.timestamp()
        deadline = int(snapshot.get("deadline_at", 0) or 0)
        configured = int(config.deadline_minutes) * 60
        if deadline > created_epoch + configured + 3600 or deadline < created_epoch:
            return {"status": "noop", "reason": "deadline_exceeded"}
    except Exception:
        pass

    from src.state.state_manager import StateManager
    state_manager = StateManager(app)
    if not acquire_invocation_budget("collector", state_manager, app.is_aws):
        return budget_exhausted("collector")
    token = str(uuid.uuid4())
    if not ledger.claim_collect(snapshot_id, netuid, token, "worker", now):
        return {"status": "noop", "reason": "claim_lost"}

    work = ledger.get_work(snapshot_id, netuid) or {}
    attempts = int(work.get("collect_attempts", 1) or 1)
    max_attempts = int(work.get("collect_max_attempts", config.collect_max_attempts) or 3)
    s3 = _s3(app)
    data_bucket = app.storage.bucket_name
    try:
        payload = get_protocol(snapshot_id, snapshot=snapshot, ledger=ledger,
                               s3=s3, data_bucket=data_bucket, app=app)
        pin = type("Pin", (), {
            "number": snapshot.get("block_number"),
            "hash": snapshot.get("block_hash"),
            "timestamp": snapshot.get("block_timestamp"),
            "spec_version": snapshot.get("spec_version"),
            "block_number": snapshot.get("block_number"),
            "block_hash": snapshot.get("block_hash"),
        })()
        docs, quality_flags = await fetch_subnet(
            pin, netuid, snapshot, payload, ledger=ledger, app=app)
        raw_sha = _write_or_adopt_raw(s3, data_bucket, snapshot, netuid, docs)
        if quality_flags or work.get("quality_flags"):
            ledger._update_work_fields(snapshot_id, netuid, {
                "quality_flags": list(quality_flags),
                "quality": "degraded" if quality_flags else "ok",
            })
    except TerminalProtocolError as exc:
        return _terminal_worker_fail(app, ledger, snapshot_id, netuid, token,
                                     exc.code, now, attempts)
    except NonRetryableError as exc:
        return _terminal_worker_fail(app, ledger, snapshot_id, netuid, token,
                                     exc.code, now, attempts)
    except BlockPinError as exc:
        logger.error("Block pin violation for SN%s: %s", netuid, exc)
        return _terminal_worker_fail(app, ledger, snapshot_id, netuid, token,
                                     "BLOCK_PIN_VIOLATION", now, attempts)
    except Exception as exc:
        logger.warning("Snapshot worker attempt failed for SN%s: %s", netuid, exc)
        if attempts >= max_attempts:
            return _terminal_worker_fail(app, ledger, snapshot_id, netuid, token,
                                         "BLOCK_UNAVAILABLE", now, attempts)
        delay = 60 if attempts <= 1 else 300
        ok = ledger.retry_wait(snapshot_id, netuid, stage="collect", token=token,
                               now=now, delay_seconds=delay,
                               error_code="BLOCK_UNAVAILABLE",
                               error_message=str(exc)[:500])
        if not ok:
            return {"status": "noop", "reason": "retry_wait_rejected"}
        url = _collection_url()
        if url:
            try:
                _sqs(app).send_message(
                    QueueUrl=url, MessageBody=work_body(snapshot_id, netuid),
                    DelaySeconds=delay)
            except Exception as send_exc:
                logger.error("Delayed work send failed: %s", send_exc)
                raise
        return {"status": "retry_wait", "snapshot_id": snapshot_id,
                "netuid": netuid, "delay_seconds": delay}

    completed = ledger.complete_collect(
        snapshot_id, netuid, token, raw_sha, now, snapshot.get("created_at"))
    if not completed:
        return {"status": "noop", "reason": "stale_lease"}
    url = _process_url()
    if url:
        try:
            _sqs(app).send_message(
                QueueUrl=url,
                MessageBody=process_body(snapshot_id, netuid,
                                         snapshot.get("cycle_date", "")))
            ledger.mark_process_dispatched(snapshot_id, netuid, now)
        except Exception as exc:
            logger.error("Process message send failed: %s", exc)
            raise
    return {"status": "complete", "snapshot_id": snapshot_id, "netuid": netuid}
