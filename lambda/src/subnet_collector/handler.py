"""SubnetCollector Lambda — collects all data for ONE subnet per invocation.

Triggered by EventBridge Scheduler (one-time, per-subnet, self-perpetuating).
Also accepts the legacy SQS event shape. Collects metagraph, hyperparameters,
alpha price, and registration cost for a single subnet. Stores raw snapshots
to S3 and publishes a processing message to the processing queue.

Cost guardrails:
- Daily invocation budget and collection-attempt cooldown (via StateManager)
- EventBridge Scheduler target has zero retries
- Lambda async invoke config has zero retries
- 30s timeout and reserved concurrency 10 in CDK
"""

import asyncio
import inspect
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Optional

import boto3
from bittensor import AsyncSubtensor

from src.chain_values import (
    decode_credited_flow,
    decode_ema_tao_flow,
    decode_emission_gate_info,
    decode_emission_weights,
    decode_emission_weights_v2,
    decode_flow_params,
    decode_miner_burned,
    decode_u64f64,
    root_proportion as compute_root_proportion,
    to_int,
)
from src.config import PipelineConfig, get_config
from src.execution_budget import acquire_invocation_budget, budget_exhausted
from src.instrumentation import set_trace_id, instrument
from src.state.state_manager import StateManager
from src.storage.storage_layer import StorageLayer
from src.validation import validate_metagraph

logger = logging.getLogger("tao-pipeline")

_config: Optional[PipelineConfig] = None
_state_manager: Optional[StateManager] = None
_storage: Optional[StorageLayer] = None
_sqs_client: Optional[Any] = None


def _init_clients() -> None:
    global _config, _state_manager, _storage, _sqs_client
    if _config is not None:
        return
    _config = get_config()
    _state_manager = StateManager(_config)
    _storage = StorageLayer(_config)
    if _config.is_aws:
        _sqs_client = boto3.client("sqs", region_name=_config.region)


def handle(event: dict, context: Any) -> dict:
    """Lambda entry point. Collects data for one subnet."""
    return asyncio.run(_async_handle(event, context))


async def _async_handle(event: dict, context: Any) -> dict:
    _init_clients()
    set_trace_id("", "")

    # Parse event BEFORE budget — supports both SQS trigger and direct invoke
    try:
        if "Records" in event:
            # SQS trigger (legacy orchestrator path)
            record = event["Records"][0]
            body = json.loads(record["body"])
        else:
            # Direct invoke (EventBridge Scheduler path)
            body = event
        if isinstance(body, str):
            body = json.loads(body)
    except (json.JSONDecodeError, IndexError, TypeError) as e:
        logger.error(f"Failed to parse event: {e}")
        return {"status": "error", "error": f"malformed event: {e}"}

    # Snapshot Spine mode gate / branch happens before budget and chain.
    from src.snapshot import config as snapshot_config
    snapshot_cfg = snapshot_config.load_snapshot_config()
    if isinstance(body, dict) and body.get("snapshot_id"):
        from src.snapshot import worker
        return await worker.handle_snapshot_work(body, context, config=snapshot_cfg)
    if snapshot_cfg.mode == "on":
        return {"status": "legacy_path_disabled", "mode": "on"}

    if not acquire_invocation_budget("collector", _state_manager, _config.is_aws):
        return budget_exhausted("collector")

    try:
        netuid = body["netuid"]
        date = body.get("date", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        cycle_id = body.get("cycle_id", date)
        trace_id = body.get("trace_id", f"subnet-{netuid}-{date}")
    except (json.JSONDecodeError, KeyError, IndexError) as e:
        logger.error(f"Failed to parse event: {e}")
        return {"status": "error", "error": f"malformed event: {e}"}

    set_trace_id(trace_id, cycle_id)

    with instrument("subnet_collector", "handle", netuid=netuid, cycle_id=cycle_id) as ctx:
        # Record the attempt before any chain I/O so Discovery can apply a
        # cooldown even when this invocation fails.
        try:
            _state_manager.mark_subnet_collection_attempt(netuid)
        except Exception as e:
            logger.warning(f"Failed to mark collection attempt for SN{netuid}: {e}")
        async with AsyncSubtensor() as sub:
            # Collect metagraph
            snapshot = await _collect_metagraph(sub, netuid, date)
            if snapshot is None:
                return {"status": "error", "netuid": netuid, "error": "metagraph collection failed"}

            # Collect supplementary data
            await _collect_hyperparameters(sub, netuid, date)
            await _collect_alpha_price(sub, netuid, date)
            await _collect_registration_cost(sub, netuid, date)
            await _collect_subnet_chain_data(sub, netuid, date)

        # Mark collection timestamp in DynamoDB BEFORE publishing SQS.
        # This prevents Discovery from re-scheduling this subnet while
        # the Processor is still working (race condition that caused 20x spikes).
        _mark_collected(netuid, date)

        # Publish processing message
        _publish_processing_message(netuid, date, cycle_id, trace_id)

        ctx["status"] = "complete"
        return {"status": "complete", "netuid": netuid, "cycle_id": cycle_id}


async def _collect_metagraph(sub, netuid: int, date: str) -> Optional[dict]:
    """Collect and store metagraph for one subnet."""
    with instrument("subnet_collector", "collect_metagraph", netuid=netuid):
        try:
            mg = await sub.metagraph(netuid=netuid)
        except Exception as e:
            logger.error(f"Metagraph fetch failed for netuid={netuid}: {e}")
            return None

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

        # Collect delegate take for validators (commission rate)
        for neuron in neurons:
            if neuron["validator_permit"] and neuron["dividends"] > 0:
                try:
                    take = await sub.get_delegate_take(neuron["hotkey"])
                    neuron["delegate_take"] = float(take)
                except Exception as e:
                    logger.debug(f"delegate_take lookup failed for {neuron['hotkey'][:12]}: {e}")
                    neuron["delegate_take"] = None
            else:
                neuron["delegate_take"] = None

        # Owner-incentive diagnostic from the SAME metagraph (R2). This is the
        # owner hotkey neuron's incentive only; it is NOT Incentive Burn
        # (MinerBurned) and is never a score input.
        owner_hotkey = getattr(mg, "owner_hotkey", None)
        owner_diag = {
            "incentive": None,
            "owner_uid": None,
            "owner_hotkey": owner_hotkey,
            "source_block_number": int(mg.block),
            "status": "missing",
        }
        if owner_hotkey:
            for neuron in neurons:
                if neuron["hotkey"] == owner_hotkey:
                    share = min(1.0, max(0.0, float(neuron["incentive"])))
                    owner_diag = {
                        "incentive": share,
                        "owner_uid": int(neuron["uid"]),
                        "owner_hotkey": owner_hotkey,
                        "source_block_number": int(mg.block),
                        "status": "measured",
                    }
                    break

        snapshot = {
            "metadata": {
                "netuid": netuid,
                "cycle_id": date,
                "collected_at": datetime.now(timezone.utc).isoformat(),
                "source_block_number": int(mg.block),
                "neuron_count": int(mg.n),
                "num_uids": int(mg.num_uids),
                "max_uids": int(mg.max_uids),
                "blocks_since_last_step": int(mg.blocks_since_last_step),
                "owner_incentive_diagnostic": owner_diag,
            },
            "data": {"neurons": neurons},
        }

        is_valid, errors = validate_metagraph(snapshot)
        if not is_valid:
            # Hard reject only for truly corrupt data (NaN/Inf, empty)
            hard_errors = [e for e in errors if "NaN/Inf" in e or "Empty" in e]
            if hard_errors:
                logger.error(f"Corrupt data for netuid={netuid}: {hard_errors}")
                return None
            # Soft warnings — data is usable but non-standard
            logger.warning(f"Validation warnings for netuid={netuid}: {errors}")
            snapshot["metadata"]["data_quality"] = "degraded"
            snapshot["metadata"]["quality_warnings"] = errors
        else:
            snapshot["metadata"]["data_quality"] = "ok"

        path = _storage.get_date_path("raw/metagraph", date, netuid)
        _storage.store_snapshot(path, snapshot)
        return snapshot


async def _collect_hyperparameters(sub, netuid: int, date: str) -> None:
    """Collect and store hyperparameters for one subnet."""
    try:
        hp = await sub.get_subnet_hyperparameters(netuid=netuid)
        hp_dict = {attr: getattr(hp, attr) for attr in dir(hp)
                   if not attr.startswith("_") and not callable(getattr(hp, attr))}
        data = {
            "metadata": {"netuid": netuid, "cycle_id": date,
                         "collected_at": datetime.now(timezone.utc).isoformat()},
            "data": hp_dict,
        }
        _storage.store_snapshot(_storage.get_date_path("raw/hyperparameters", date, netuid), data)
    except Exception as e:
        logger.warning(f"Hyperparameters failed for netuid={netuid}: {e}")


async def _collect_alpha_price(sub, netuid: int, date: str) -> None:
    """Collect and store alpha price, pool liquidity, and root proportion inputs."""
    try:
        alpha_price = float(await sub.get_subnet_price(netuid=netuid))
        pool_tao_rao = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetTAO", params=[netuid])
        pool_alpha_rao = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetAlphaIn", params=[netuid])
        alpha_out_rao = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetAlphaOut", params=[netuid])
        tao_weight_raw = await sub.substrate.query(
            module="SubtensorModule", storage_function="TaoWeight", params=[])
        tao_root_rao = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetTAO", params=[0])

        tao_weight = to_int(tao_weight_raw) / 18446744073709551615
        alpha_supply = (to_int(pool_alpha_rao) + to_int(alpha_out_rao)) / 1e9
        tao_root = to_int(tao_root_rao) / 1e9
        root_proportion = compute_root_proportion(tao_root, tao_weight, alpha_supply)

        data = {
            "metadata": {"netuid": netuid, "cycle_id": date,
                         "collected_at": datetime.now(timezone.utc).isoformat()},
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
        _storage.store_snapshot(_storage.get_date_path("raw/alpha-prices", date, netuid), data)
    except Exception as e:
        logger.warning(f"Alpha price failed for netuid={netuid}: {e}")


async def _collect_registration_cost(sub, netuid: int, date: str) -> None:
    """Collect and store registration cost for one subnet."""
    try:
        burn_rao = await sub.substrate.query(
            module="SubtensorModule", storage_function="Burn", params=[netuid])
        data = {
            "metadata": {"netuid": netuid, "cycle_id": date,
                         "collected_at": datetime.now(timezone.utc).isoformat()},
            "data": {
                "netuid": netuid,
                "registration_cost_rao": to_int(burn_rao),
                "registration_cost_tao": to_int(burn_rao) / 1e9,
            },
        }
        _storage.store_snapshot(_storage.get_date_path("raw/registration-costs", date, netuid), data)
    except Exception as e:
        logger.warning(f"Registration cost failed for netuid={netuid}: {e}")


async def _collect_subnet_chain_data(sub, netuid: int, date: str) -> None:
    """Collect per-subnet chain data (Tier 1: RED + YELLOW per-subnet items)."""
    try:
        # RED items
        ema_flow = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetEmaTaoFlow", params=[netuid])
        tao_flow = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetTaoFlow", params=[netuid])
        volume = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetVolume", params=[netuid])
        regs = await sub.substrate.query(
            module="SubtensorModule", storage_function="RegistrationsThisInterval", params=[netuid])
        owner = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetOwner", params=[netuid])
        owner_hotkey = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetOwnerHotkey", params=[netuid])
        tao_in_emission = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetTaoInEmission", params=[netuid])
        alpha_out_emission = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetAlphaOutEmission", params=[netuid])

        # RED globals (only query once — cached by substrate connection)
        block_emission = await sub.substrate.query(
            module="SubtensorModule", storage_function="BlockEmission", params=[])
        total_stake = await sub.substrate.query(
            module="SubtensorModule", storage_function="TotalStake", params=[])
        owner_cut = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetOwnerCut", params=[])

        # YELLOW per-subnet items
        excess_tao = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetExcessTao", params=[netuid])
        locked = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetLocked", params=[netuid])
        moving_price = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetMovingPrice", params=[netuid])
        protocol_flow = await sub.substrate.query(
            module="SubtensorModule", storage_function="SubnetProtocolFlow", params=[netuid])

        # SubnetEmaTaoFlow is a scale_info wrapper around (block, {bits: i128}).
        # Its writer is dead code since runtime v421; store it as frozen
        # historical context only. Never use it as the current flow signal.
        ema_flow_last_block, ema_flow_val = decode_ema_tao_flow(ema_flow)

        block_emission_storage_tao = (
            to_int(block_emission) / 1e9 if block_emission else 0
        )

        data = {
            "metadata": {"netuid": netuid, "cycle_id": date,
                         "collected_at": datetime.now(timezone.utc).isoformat()},
            "data": {
                "netuid": netuid,
                # RED
                "subnet_ema_tao_flow": ema_flow_val,
                "subnet_ema_tao_flow_last_block": ema_flow_last_block,
                "subnet_tao_flow": to_int(tao_flow) if tao_flow else 0,
                "subnet_volume": to_int(volume) / 1e9 if volume else 0,
                "registrations_this_interval": to_int(regs) if regs else 0,
                "subnet_owner": str(owner) if owner else "",
                "subnet_owner_hotkey": str(getattr(owner_hotkey, "value", owner_hotkey) or ""),
                "tao_in_emission_per_block": to_int(tao_in_emission) / 1e9 if tao_in_emission else 0,
                "alpha_out_emission_per_block": to_int(alpha_out_emission) / 1e9 if alpha_out_emission else 0,
                # Replaced with the runtime get_block_emission value below when
                # the v602 runtime API is available. The old storage item is
                # kept separately because it is stale (1.0 vs 0.5 TAO/block).
                "block_emission_tao": block_emission_storage_tao,
                "total_network_stake": to_int(total_stake) / 1e9 if total_stake else 0,
                "subnet_owner_cut_pct": to_int(owner_cut) / 65535 if owner_cut else 0,
                # YELLOW per-subnet
                "subnet_excess_tao": to_int(excess_tao) / 1e9 if excess_tao else 0,
                "subnet_locked": to_int(locked) / 1e9 if locked else 0,
                "subnet_moving_price_raw": str(moving_price) if moving_price else "0",
                "subnet_protocol_flow": to_int(protocol_flow) if protocol_flow else 0,
            },
        }

        try:
            protocol = await _collect_protocol_fields(sub, netuid)
        except Exception as e:
            # New fields are optional: never lose the legacy chain-data
            # snapshot because a v509 runtime API changed shape.
            logger.warning(f"Protocol field collection failed for netuid={netuid}: {e}")
            protocol = {}
        data["data"].update(protocol)
        data["data"]["block_emission_storage_tao"] = block_emission_storage_tao
        gate_state = data["data"].get("gate_state")
        if isinstance(gate_state, dict):
            gate_state["block_emission_storage_tao"] = block_emission_storage_tao
            runtime = gate_state.get("block_emission_tao")
            if runtime is not None:
                gate_state["block_emission_storage_stale"] = abs(
                    runtime - block_emission_storage_tao
                ) > 1e-9
        _storage.store_snapshot(_storage.get_date_path("raw/chain-data", date, netuid), data)
    except Exception as e:
        logger.warning(f"Chain data collection failed for netuid={netuid}: {e}")


_STORAGE_QUERY_FAILED = object()


async def _query_subtensor(sub, storage_function: str, params: list) -> Any:
    """Read one SubtensorModule storage item, returning None when absent."""
    try:
        return await sub.substrate.query(
            module="SubtensorModule", storage_function=storage_function, params=params
        )
    except Exception as e:
        logger.warning(f"Storage query {storage_function} failed: {e}")
        # Distinct from a successful read returning None (an absent key), which
        # matters for SubnetEmissionEnabled: absent means the DefaultTrue value.
        return _STORAGE_QUERY_FAILED


async def _runtime_call(sub, method: str, params: Optional[list] = None) -> Any:
    """Call a v509 SubnetInfoRuntimeApi method, or return None if unavailable.

    Some runtime APIs are newer than the SDK's decoded metadata. A missing
    method or a decoding failure must not fail the rest of the collection; the
    affected fields are simply left out of the snapshot (deployment
    transition).
    """
    runtime_call = getattr(sub.substrate, "runtime_call", None)
    if runtime_call is None:
        return None
    try:
        result = runtime_call("SubnetInfoRuntimeApi", method, params or [])
        return await result if inspect.isawaitable(result) else result
    except Exception as e:
        logger.warning(f"Runtime API SubnetInfoRuntimeApi.{method} failed: {e}")
        return None




def _accepts_block_hash(fn) -> bool:
    """True when a query callable accepts a block_hash keyword."""
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if "block_hash" in parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())


async def _collect_miner_burned(sub, netuid: int) -> dict:
    """Read MinerBurned[netuid] at the current protocol block (R2).

    Runs inside the existing _collect_protocol_fields asyncio.gather round.
    Resolves the current block hash with get_block_hash(block_number) and
    pins the MinerBurned read to that hash. protocol_block_number is THIS
    protocol round's block, not the metagraph snapshot block. A missing value
    is status missing (never zero).
    """
    substrate = getattr(sub, "substrate", None)
    block_number = None
    block_hash = None
    # AsyncSubtensor.block is an async property (accessing it would create an
    # unawaited coroutine); only use a plain int instance attribute.
    if not isinstance(getattr(type(sub), "block", None), property):
        candidate_block = getattr(sub, "block", None)
        if isinstance(candidate_block, int):
            block_number = candidate_block
    if block_number is None:
        getter = getattr(substrate, "get_block_number", None)
        if getter is None:
            getter = getattr(sub, "get_current_block", None)
        if getter is not None:
            try:
                value = getter()
                block_number = int(await value if inspect.isawaitable(value) else value)
            except Exception:
                block_number = None
    if block_number is not None:
        hash_getter = getattr(substrate, "get_block_hash", None)
        if hash_getter is None:
            hash_getter = getattr(sub, "get_block_hash", None)
        if hash_getter is not None:
            try:
                value = hash_getter(block_number)
                block_hash = await value if inspect.isawaitable(value) else value
            except Exception:
                block_hash = None

    decoded = None
    if block_hash is not None and substrate is not None:
        query = getattr(substrate, "query", None)
        if query is not None:
            try:
                if _accepts_block_hash(query):
                    raw = query(
                        module="SubtensorModule", storage_function="MinerBurned",
                        params=[netuid], block_hash=block_hash)
                else:
                    raw = query(
                        module="SubtensorModule", storage_function="MinerBurned",
                        params=[netuid])
                value = await raw if inspect.isawaitable(raw) else raw
                decoded = decode_miner_burned(value)
            except Exception as exc:
                logger.warning(f"MinerBurned read failed for netuid={netuid}: {exc}")
                decoded = None

    out: dict = {}
    if block_number is not None:
        out["protocol_block_number"] = block_number
    if block_hash is not None:
        out["protocol_block_hash"] = block_hash
    if decoded is None:
        out["incentive_burn"] = {
            "burn_share": None, "bits": None,
            "source_block_number": block_number, "status": "missing",
        }
    else:
        bits, share = decoded
        out["incentive_burn"] = {
            "burn_share": round(share, 4), "bits": bits,
            "source_block_number": block_number, "status": "measured",
        }
    return out


async def _collect_protocol_fields(sub, netuid: int) -> dict:
    """Collect v481 emission weights and v509 flow/gate state in one round.

    Uses the all-subnet batch runtime APIs (get_all_credited_flow,
    get_all_emission_gate_info, get_flow_params) and filters to this netuid,
    so each Collector invocation adds a single concurrent round rather than a
    large sequential query list. Every field is optional: pre-v509 runtimes or
    an SDK that cannot decode a new API leave the field absent.
    """
    results = await asyncio.gather(
        _query_subtensor(sub, "SubnetEmissionWeights", [netuid]),
        _query_subtensor(sub, "SubnetEmissionEnabled", [netuid]),
        _query_subtensor(sub, "EmissionGateBar", []),
        _runtime_call(sub, "get_subnet_emission_weights_v2", [netuid]),
        _runtime_call(sub, "get_all_credited_flow"),
        _runtime_call(sub, "get_all_emission_gate_info"),
        _runtime_call(sub, "get_flow_params"),
        _runtime_call(sub, "get_block_emission"),
        _collect_miner_burned(sub, netuid),
        return_exceptions=True,
    )
    (weights_raw, enabled_raw, gate_bar_raw, weights_info, flow_rows,
     gate_rows, flow_params_raw, block_emission_raw,
     miner_burned_raw) = results
    if weights_raw is _STORAGE_QUERY_FAILED:
        weights_raw = None
    if gate_bar_raw is _STORAGE_QUERY_FAILED:
        gate_bar_raw = None

    out: dict = {}

    weights = decode_emission_weights_v2(weights_info)
    if weights is None:
        weights = decode_emission_weights(weights_raw)
    if weights is not None:
        out["emission_weights"] = weights

    if enabled_raw is _STORAGE_QUERY_FAILED:
        # A failed read is unknown; do not overwrite it with the default.
        pass
    elif enabled_raw is None:
        # SubnetEmissionEnabled is a ValueQuery with DefaultTrue.
        out["subnet_emission_enabled"] = True
    else:
        inner = getattr(enabled_raw, "value", enabled_raw)
        out["subnet_emission_enabled"] = bool(inner)

    if flow_rows is not None:
        for row in flow_rows:
            if to_int(row[0]) == netuid:
                out["credited_flow"] = decode_credited_flow(row)
                break

    if gate_rows is not None:
        for row in gate_rows:
            if to_int(row.get("netuid", -1)) == netuid:
                out["emission_gate_info"] = decode_emission_gate_info(row)
                break

    gate_state = decode_flow_params(flow_params_raw) if flow_params_raw is not None else None
    gate_bar = decode_u64f64(gate_bar_raw) if gate_bar_raw is not None else None
    if gate_state is not None:
        if gate_bar is not None:
            gate_state["emission_gate_bar"] = gate_bar
        out["gate_state"] = gate_state
    if gate_bar is not None:
        out["emission_gate_bar"] = gate_bar
    if block_emission_raw is not None:
        runtime_emission = to_int(block_emission_raw) / 1e9
        out["block_emission_tao"] = runtime_emission
        if gate_state is not None:
            gate_state["block_emission_tao"] = runtime_emission

    if isinstance(miner_burned_raw, dict):
        if miner_burned_raw.get("protocol_block_number") is not None:
            out["protocol_block_number"] = miner_burned_raw["protocol_block_number"]
        if miner_burned_raw.get("protocol_block_hash") is not None:
            out["protocol_block_hash"] = miner_burned_raw["protocol_block_hash"]
        out["incentive_burn"] = miner_burned_raw.get("incentive_burn") or {
            "burn_share": None, "bits": None,
            "source_block_number": None, "status": "missing",
        }
    else:
        out["incentive_burn"] = {
            "burn_share": None, "bits": None,
            "source_block_number": None, "status": "missing",
        }

    return out


def _mark_collected(netuid: int, date: str) -> None:
    """Write collected_at timestamp to DynamoDB immediately after collection.

    This tells Discovery that this subnet was recently collected, even if the
    Processor hasn't run yet. Prevents the race condition where Discovery
    re-creates schedules for subnets that are merely awaiting processing.
    """
    try:
        _state_manager.mark_subnet_collected(netuid, date)
    except Exception as e:
        # Non-fatal: if this fails, Discovery might re-schedule us, but
        # the Processor will still update processed_at eventually.
        logger.warning(f"Failed to mark collected_at for SN{netuid}: {e}")


def _publish_processing_message(netuid: int, date: str, cycle_id: str, trace_id: str) -> None:
    """Publish message to processing queue for the Processor Lambda."""
    queue_url = os.environ.get("PROCESS_QUEUE_URL", "")
    if not queue_url or not _sqs_client:
        return
    try:
        _sqs_client.send_message(
            QueueUrl=queue_url,
            MessageBody=json.dumps({
                "netuid": netuid, "date": date,
                "cycle_id": cycle_id, "trace_id": trace_id,
            }),
        )
    except Exception as e:
        logger.error(f"Failed to publish processing message for netuid={netuid}: {e}")
