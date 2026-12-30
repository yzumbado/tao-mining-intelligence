"""Processor Lambda handler — computes derived metrics from raw snapshots.

Triggered by SQS message (one per subnet per cycle). Reads raw data from S3,
runs MetricsEngine, stores derived metrics, updates split profiles in DynamoDB,
tracks hotkeys, and schedules the next collection.

Architecture decisions applied:
- Decision 11: Split profiles are single source of truth (no METRICS#latest)
- Decision 12: Tempo conversion happens here before calling MetricsEngine
- Decision 13: Taoflow returns HEALTHY when insufficient history
- Decision 14: Per-subnet FSM is best-effort (cycle counter is critical path)
- Decision 18: Self-perpetuating loops (schedules next collection at +24h)
"""

import json
import logging
import os
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import boto3

from src.config import PipelineConfig, get_config
from src.execution_budget import acquire_invocation_budget, budget_exhausted
from src.instrumentation import set_trace_id, instrument
from src.models.schemas import TaoflowHealth
from src.processor.metrics import MetricsEngine
from src.state.state_manager import StateManager
from src.storage.storage_layer import StorageLayer

logger = logging.getLogger("tao-pipeline")

# Module-level cold-start cache
_config: Optional[PipelineConfig] = None
_state_manager: Optional[StateManager] = None
_storage: Optional[StorageLayer] = None


def _init_clients() -> None:
    """Initialize AWS clients and config on cold start (cached)."""
    global _config, _state_manager, _storage
    if _config is not None:
        return
    _config = get_config()
    _state_manager = StateManager(_config)
    _storage = StorageLayer(_config)


def handle(event: dict, context: Any) -> dict:
    """Lambda entry point; snapshot messages take the snapshot branch."""
    _init_clients()
    try:
        record = event["Records"][0]
        body = json.loads(record["body"])
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
        logger.error(f"Failed to parse SQS message: {e}")
        return {"status": "error", "netuid": 0, "error": f"malformed message: {e}"}
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except Exception:
            pass
    from src.snapshot import config as snapshot_config
    snapshot_cfg = snapshot_config.load_snapshot_config()
    if isinstance(body, dict) and body.get("snapshot_id"):
        return _handle_snapshot(body, context, snapshot_cfg)
    if snapshot_cfg.mode == "on":
        return {"status": "legacy_path_disabled", "mode": "on"}
    return _handle_legacy(event, context)


def _handle_snapshot(body: dict, context: Any, config) -> dict:
    import time
    import uuid
    import boto3
    from src.snapshot import ids
    from src.snapshot.ledger import SnapshotLedger

    if config.mode == "off":
        return {"status": "noop", "reason": "snapshot_mode_off"}
    app = _config
    ledger = SnapshotLedger(app)
    snapshot_id = body.get("snapshot_id")
    netuid = int(body.get("netuid"))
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
        if not work.get("dlq_sent"):
            _send_process_dlq(app, snapshot_id, netuid,
                              work.get("failure_code") or "PROCESSING_ERROR",
                              int(work.get("process_attempts", 0) or 0))
            ledger.mark_dlq_sent(snapshot_id, netuid)
            return {"status": "dlq_repaired", "snapshot_id": snapshot_id,
                    "netuid": netuid}
        return {"status": "noop", "reason": "terminal"}
    if work.get("state") in ("SUCCEEDED", "DEAD_LETTERED"):
        return {"status": "noop", "reason": "terminal"}
    if work.get("state") == "PROCESS_RETRY_WAIT" and \
            int(work.get("next_attempt_at", 0) or 0) > now:
        return {"status": "noop", "reason": "retry_wait"}
    if work.get("state") == "PROCESSING" and \
            int(work.get("lease_expires_at", 0) or 0) >= now:
        return {"status": "noop", "reason": "lease_held"}
    if not acquire_invocation_budget("processor", _state_manager, app.is_aws):
        return budget_exhausted("processor")
    token = str(uuid.uuid4())
    if not ledger.claim_process(snapshot_id, netuid, token, "processor", now):
        return {"status": "noop", "reason": "claim_lost"}
    work = ledger.get_work(snapshot_id, netuid) or {}
    attempts = int(work.get("process_attempts", 1) or 1)
    max_attempts = int(work.get("process_max_attempts", config.process_max_attempts) or 3)
    s3 = boto3.client("s3", region_name=app.region)
    data_bucket = app.storage.bucket_name

    def _read(key):
        try:
            return json.loads(s3.get_object(Bucket=data_bucket, Key=key)["Body"].read())
        except Exception:
            return None

    date = snapshot.get("cycle_date")
    try:
        raw = {}
        for family in ids.WORK_FAMILIES:
            raw[family] = _read(ids.snapshot_raw_key(family, snapshot_id, netuid))
        if raw["metagraph"] is None:
            raise RuntimeError(f"raw metagraph missing for SN{netuid}")
        prev_snapshot = None
        try:
            from datetime import datetime as _dt, timedelta as _td
            prev_date = (_dt.strptime(date, "%Y-%m-%d") - _td(days=1)).strftime("%Y-%m-%d")
            day = ledger.get_day_map(prev_date)
            if day and day.get("snapshot_id"):
                prev = ledger.get_snapshot(day["snapshot_id"])
                if prev and prev.get("state") in ("VALIDATED", "PUBLISHED"):
                    prev_snapshot = _read(ids.snapshot_raw_key(
                        "metagraph", day["snapshot_id"], netuid))
        except Exception:
            prev_snapshot = None
        derived_data, extra = _compute_snapshot_derived(
            snapshot, netuid, raw, prev_snapshot, date,
            store_history=(config.mode == "on"))
        body_bytes = json.dumps(derived_data, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False).encode("utf-8")
        import hashlib
        sha = hashlib.sha256(body_bytes).hexdigest()
        s3.put_object(Bucket=data_bucket,
                      Key=ids.derived_key(snapshot_id, netuid),
                      Body=body_bytes, ContentType="application/json")
    except Exception as exc:
        logger.warning("Snapshot processor failed for SN%s: %s", netuid, exc)
        if attempts >= max_attempts:
            ok = ledger.dead_letter(snapshot_id, netuid, token,
                                    failure_code="PROCESSING_ERROR",
                                    failure_source="processor", now=now)
            if ok:
                _send_process_dlq(app, snapshot_id, netuid, "PROCESSING_ERROR", attempts)
                ledger.mark_dlq_sent(snapshot_id, netuid)
            return {"status": "dead_lettered", "netuid": netuid}
        delay = 60 if attempts <= 1 else 300
        ok = ledger.retry_wait(snapshot_id, netuid, stage="process", token=token,
                               now=now, delay_seconds=delay,
                               error_code="PROCESSING_ERROR",
                               error_message=str(exc)[:500])
        if ok:
            url = os.environ.get("PROCESS_QUEUE_URL", "")
            if url:
                try:
                    boto3.client("sqs", region_name=app.region).send_message(
                        QueueUrl=url, MessageBody=json.dumps({
                            "v": 1, "snapshot_id": snapshot_id, "netuid": netuid,
                            "date": date, "cycle_id": snapshot_id,
                            "trace_id": f"{snapshot_id}-{netuid}"},
                            separators=(",", ":")),
                        DelaySeconds=delay)
                except Exception as send_exc:
                    logger.error("Delayed process send failed: %s", send_exc)
                    raise
        return {"status": "retry_wait", "netuid": netuid, "delay_seconds": delay}

    if not ledger.complete_process(snapshot_id, netuid, token, sha, now,
                                   snapshot.get("created_at")):
        return {"status": "noop", "reason": "stale_lease"}
    if config.mode == "on":
        try:
            _write_split_profiles(netuid, extra["neurons"], extra["reward_model"],
                                  extra["gini"], extra["top_3"],
                                  extra["validator_landscape"], date,
                                  self_mining_risk=extra["self_mining_risk"],
                                  collected_at=(raw["metagraph"] or {}).get(
                                      "metadata", {}).get("collected_at"))
            _track_hotkeys(netuid, date, extra["neurons"], prev_snapshot)
            _state_manager.increment_cycle_progress(body.get("cycle_id", snapshot_id))
        except Exception as exc:
            logger.warning("Snapshot on-mode legacy profile write failed: %s", exc)
    return {"status": "complete", "netuid": netuid,
            "snapshot_id": snapshot_id, "trace_id": body.get("trace_id", "")}


def _send_process_dlq(app, snapshot_id: str, netuid: int, code: str,
                      attempts: int) -> None:
    import boto3
    url = (os.environ.get("PROCESS_DLQ_URL")
           or os.environ.get("PROCESS_QUEUE_DLQ_URL", ""))
    if not url:
        return
    boto3.client("sqs", region_name=app.region).send_message(
        QueueUrl=url,
        MessageBody=json.dumps({
            "v": 1, "kind": "snapshot_subnet_dlq", "snapshot_id": snapshot_id,
            "netuid": netuid, "error_code": code,
            "process_attempts": attempts}, separators=(",", ":")),
        MessageAttributes={
            "snapshot_id": {"DataType": "String", "StringValue": str(snapshot_id)},
            "netuid": {"DataType": "Number", "StringValue": str(netuid)},
            "error_code": {"DataType": "String", "StringValue": str(code)},
            "process_attempts": {"DataType": "Number", "StringValue": str(attempts)},
        })


def _compute_snapshot_derived(snapshot: dict, netuid: int, raw: dict,
                              prev_snapshot, date: str,
                              store_history: bool = False):
    from src.processor.metrics import MetricsEngine
    snapshot_doc = raw["metagraph"]
    alpha_prices = raw["alpha-prices"]
    reg_costs = raw["registration-costs"]
    hyperparams = raw["hyperparameters"]
    chain_data = raw["chain-data"]
    alpha_price, pool_tao, root_proportion = _extract_alpha_price(alpha_prices, netuid)
    reg_cost_tao = _extract_reg_cost(reg_costs, netuid)
    tempo = _extract_tempo(hyperparams)
    immunity_period = _extract_immunity_period(hyperparams)
    neurons_raw = snapshot_doc.get("data", {}).get("neurons", [])
    tempos_per_day = 7200.0 / tempo
    neurons = _build_neurons(neurons_raw, tempos_per_day)
    chain_values = (chain_data or {}).get("data", {})
    owner_hotkey = chain_values.get("subnet_owner_hotkey", "")
    emission_weights = chain_values.get("emission_weights")
    credited_flow = chain_values.get("credited_flow")
    emission_gate_info = chain_values.get("emission_gate_info")
    gate_state = chain_values.get("gate_state")
    miner_neurons = MetricsEngine.real_miners(owner_hotkey, neurons)
    current_block = snapshot_doc.get("metadata", {}).get(
        "source_block_number", snapshot.get("block_number", 5000000))
    num_uids = snapshot_doc.get("metadata", {}).get("num_uids", len(neurons))
    max_uids = snapshot_doc.get("metadata", {}).get("max_uids", 256)
    dereg_risks = MetricsEngine.compute_deregistration_risk(
        neurons, current_block, immunity_period,
        recent_registrations_24h=_count_recent_registrations(neurons_raw, current_block),
        num_uids=num_uids, max_uids=max_uids)
    competitive_density = MetricsEngine.compute_competitive_density(miner_neurons, max_uids)
    emissions = _miner_emissions(miner_neurons)
    reward_model, gini, top_3 = MetricsEngine.detect_reward_distribution_model(emissions)
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    clock_value = snapshot.get("created_at") or snapshot.get("block_timestamp")
    try:
        clock_dt = _dt.fromisoformat(str(clock_value))
        if clock_dt.tzinfo is None:
            clock_dt = clock_dt.replace(tzinfo=_tz.utc)
    except (TypeError, ValueError):
        clock_dt = _dt.fromtimestamp(int(snapshot.get("block_number") or 0), tz=_tz.utc)
    since_iso = (clock_dt - _td(days=7)).isoformat()
    try:
        price_history = _state_manager.query_market_history(netuid, since_iso)
    except Exception:
        price_history = []
    historical_prices = [float(h["alpha_price"]) for h in price_history] if price_history else None
    roi = MetricsEngine.compute_roi_estimates(
        miner_neurons, reg_cost_tao, alpha_price, pool_tao, historical_prices)
    prev_total = _get_previous_total_emission(prev_snapshot, tempos_per_day)
    current_total = sum(n.emission for n in neurons)
    emission_trend = MetricsEngine.compute_emission_trend(current_total, prev_total)
    current_hotkeys = {n.hotkey for n in neurons if n.incentive > 0 or not n.is_validator}
    prev_hotkeys = _get_previous_hotkeys(prev_snapshot)
    churn = MetricsEngine.compute_miner_churn(
        current_hotkeys, prev_hotkeys,
        [{"block_at_registration": n.block_at_registration, "active": n.active}
         for n in neurons if current_block >= n.block_at_registration], current_block)
    validator_landscape = MetricsEngine.compute_validator_landscape(neurons, alpha_price)
    validators = [n for n in neurons if n.dividends > 0]
    total_val_emission = sum(v.emission for v in validators)
    total_val_stake = sum(v.alpha_stake for v in validators)
    avg_take = (sum(v.delegate_take for v in validators) / len(validators)
                if validators else 0.18)
    alpha_apr = MetricsEngine.compute_alpha_apr(
        total_val_emission, total_val_stake, root_proportion, avg_take)
    real_apy = alpha_apr["net_percent"]
    concentration_risk = MetricsEngine.compute_validator_concentration_risk(
        validator_landscape.active_validators, validator_landscape.top_1_stake_share)
    if store_history:
        _store_daily_stake(netuid, date, total_val_stake)
        _store_daily_emission(netuid, date, total_val_emission)
    try:
        taoflow = _compute_taoflow_health(netuid)
    except Exception:
        taoflow = MetricsEngine.compute_taoflow_health([], [])
    self_mining_risk = MetricsEngine.compute_self_mining_risk(neurons)
    incentive_burn = chain_values.get("incentive_burn")
    incentive_burn_source = "MinerBurned" if incentive_burn is not None else None
    incentive_burn_block = (incentive_burn or {}).get("source_block_number")
    incentive_burn_status = (incentive_burn or {}).get("status")
    owner_incentive_diagnostic = (snapshot_doc.get("metadata") or {}).get(
        "owner_incentive_diagnostic")
    if owner_incentive_diagnostic is None:
        owner_incentive_diagnostic = chain_values.get("owner_incentive_diagnostic")
    if owner_incentive_diagnostic is None:
        owner_diag = MetricsEngine.compute_owner_incentive_diagnostic(owner_hotkey, neurons)
        owner_incentive_diagnostic = {
            **owner_diag, "owner_hotkey": owner_hotkey or None,
            "source_block_number": current_block,
            "status": "measured" if owner_diag.get("owner_uid") is not None else "missing",
        }
    derived_data = _build_derived_output(
        netuid, date, dereg_risks, competitive_density, emission_trend,
        roi, reward_model, gini, top_3, taoflow, churn, validator_landscape,
        self_mining_risk=self_mining_risk,
        concentration_risk=concentration_risk,
        incentive_burn=incentive_burn, real_apy=real_apy,
        alpha_apr_gross=alpha_apr["gross_percent"],
        root_proportion=root_proportion, pool_tao_liquidity=pool_tao,
        registration_cost_tao=reg_cost_tao, source_block_number=current_block,
        emission_weights=emission_weights, credited_flow=credited_flow,
        emission_gate_info=emission_gate_info, gate_state=gate_state,
        incentive_burn_source=incentive_burn_source,
        incentive_burn_block=incentive_burn_block,
        incentive_burn_status=incentive_burn_status,
        owner_incentive_diagnostic=owner_incentive_diagnostic)
    derived_data["metadata"].update({
        "netuid": netuid,
        "source_snapshot_date": date,
        "processed_at": snapshot.get("created_at"),
        "computation_timestamp": snapshot.get("created_at"),
        "source_block_number": snapshot.get("block_number"),
        "source_block_hash": snapshot.get("block_hash"),
        "snapshot_id": snapshot.get("snapshot_id"),
        "schema_version": "1.0.0",
        "pipeline_version": "1.0.0",
    })
    derived_data["data"].setdefault("emission_weights", emission_weights)
    derived_data["data"].setdefault("credited_flow", credited_flow)
    derived_data["data"].setdefault("emission_gate_info", emission_gate_info)
    derived_data["data"].setdefault("gate_state", gate_state)
    extra = {
        "neurons": neurons, "reward_model": reward_model, "gini": gini,
        "top_3": top_3, "validator_landscape": validator_landscape,
        "self_mining_risk": self_mining_risk,
    }
    return derived_data, extra


def _handle_legacy(event: dict, context: Any) -> dict:
    """Lambda entry point. Processes a single subnet's raw data into derived metrics."""
    _init_clients()

    if not acquire_invocation_budget("processor", _state_manager, _config.is_aws):
        return budget_exhausted("processor")

    # Reset trace context immediately to avoid stale values from warm invocations
    set_trace_id("", "")

    # Parse SQS message
    try:
        record = event["Records"][0]
        body = json.loads(record["body"])
        netuid = body["netuid"]
        date = body["date"]
        cycle_id = body["cycle_id"]
        trace_id = body.get("trace_id", "")
    except (json.JSONDecodeError, KeyError, IndexError) as e:
        logger.error(f"Failed to parse SQS message: {e}")
        return {"status": "error", "netuid": 0, "error": f"malformed message: {e}"}

    set_trace_id(trace_id, cycle_id)

    with instrument("processor", "handle", netuid=netuid, cycle_id=cycle_id) as ctx:
        # Best-effort per-subnet state transition
        try:
            _state_manager.transition(netuid, "IDLE", "PROCESSING",
                                      metadata={"cycle_id": cycle_id})
        except Exception as e:
            logger.warning(f"Per-subnet state transition failed (best-effort): {e}")

        # Read raw metagraph snapshot
        snapshot = _storage.read_snapshot(
            _storage.get_date_path("raw/metagraph", date, netuid))
        if snapshot is None:
            _mark_error(netuid, cycle_id, "raw snapshot not found")
            return {"status": "error", "netuid": netuid, "cycle_id": cycle_id,
                    "error": "raw snapshot not found"}

        # Read supplementary data
        alpha_prices = _storage.read_snapshot(
            _storage.get_date_path("raw/alpha-prices", date, netuid))
        reg_costs = _storage.read_snapshot(
            _storage.get_date_path("raw/registration-costs", date, netuid))
        hyperparams = _storage.read_snapshot(
            _storage.get_date_path("raw/hyperparameters", date, netuid))

        # Read previous day snapshot for trend/churn
        prev_snapshot = _storage.get_previous_day_snapshot(netuid, date)

        # Extract subnet-specific data
        alpha_price, pool_tao, root_proportion = _extract_alpha_price(alpha_prices, netuid)
        reg_cost_tao = _extract_reg_cost(reg_costs, netuid)
        tempo = _extract_tempo(hyperparams)
        immunity_period = _extract_immunity_period(hyperparams)

        # Build Neuron objects with tempo-converted emissions
        from src.models.schemas import Neuron
        neurons_raw = snapshot.get("data", {}).get("neurons", [])
        tempos_per_day = 7200.0 / tempo
        neurons = _build_neurons(neurons_raw, tempos_per_day)

        # Chain-data supplies the subnet owner hotkey, whose neuron receives the
        # burned share of miner incentive. It is excluded from miner statistics.
        chain_data = _storage.read_snapshot(
            _storage.get_date_path("raw/chain-data", date, netuid))
        chain_values = (chain_data or {}).get("data", {})
        owner_hotkey = chain_values.get("subnet_owner_hotkey", "")
        emission_weights = chain_values.get("emission_weights")
        credited_flow = chain_values.get("credited_flow")
        emission_gate_info = chain_values.get("emission_gate_info")
        gate_state = chain_values.get("gate_state")
        miner_neurons = MetricsEngine.real_miners(owner_hotkey, neurons)

        # Compute all metrics
        metrics_computed = []
        current_block = snapshot.get("metadata", {}).get("source_block_number", 5000000)

        # Deregistration risk
        num_uids = snapshot.get("metadata", {}).get("num_uids", len(neurons))
        max_uids = snapshot.get("metadata", {}).get("max_uids", 256)
        dereg_risks = MetricsEngine.compute_deregistration_risk(
            neurons, current_block, immunity_period,
            recent_registrations_24h=_count_recent_registrations(neurons_raw, current_block),
            num_uids=num_uids,
            max_uids=max_uids)
        metrics_computed.append("deregistration_risk")

        # Competitive density
        competitive_density = MetricsEngine.compute_competitive_density(miner_neurons, max_uids)
        metrics_computed.append("competitive_density")

        # Reward distribution model
        emissions = _miner_emissions(miner_neurons)
        reward_model, gini, top_3 = MetricsEngine.detect_reward_distribution_model(emissions)
        metrics_computed.append("reward_distribution")

        # Read 7-day price history for hold_vs_swap recommendation
        from datetime import timedelta
        since_iso = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        price_history = _state_manager.query_market_history(netuid, since_iso)
        historical_prices = [float(h["alpha_price"]) for h in price_history] if price_history else None

        # ROI estimate (emissions already converted to daily by _build_neurons)
        roi = MetricsEngine.compute_roi_estimates(
            miner_neurons, reg_cost_tao, alpha_price, pool_tao, historical_prices)
        metrics_computed.append("roi_estimate")

        # Emission trend
        prev_total = _get_previous_total_emission(prev_snapshot, tempos_per_day)
        current_total = sum(n.emission for n in neurons)
        emission_trend = MetricsEngine.compute_emission_trend(current_total, prev_total)
        metrics_computed.append("emission_trend")

        # Miner churn
        current_hotkeys = {n.hotkey for n in neurons if n.incentive > 0 or not n.is_validator}
        prev_hotkeys = _get_previous_hotkeys(prev_snapshot)
        churn = MetricsEngine.compute_miner_churn(
            current_hotkeys, prev_hotkeys,
            [{"block_at_registration": n.block_at_registration, "active": n.active}
             for n in neurons if current_block >= n.block_at_registration],
            current_block)
        metrics_computed.append("churn")


        # Validator landscape
        validator_landscape = MetricsEngine.compute_validator_landscape(neurons, alpha_price)
        metrics_computed.append("validator_landscape")

        # Real 1D APY (from actual emission data)
        validators = [n for n in neurons if n.dividends > 0]
        total_val_emission = sum(v.emission for v in validators)
        total_val_stake = sum(v.alpha_stake for v in validators)  # for Net TAO Flow tracking
        avg_take = (sum(v.delegate_take for v in validators) / len(validators)
                    if validators else 0.18)
        # v481 caveat: the weight vector alone does not give the realized
        # validator/miner split. Unused miner budget is later routed to local
        # alpha validators (run_coinbase.distribute_emission), so the
        # weight-derived validator_alpha_share_of_slot is not the APR share.
        # Keep the pre-v481 realized-emission formula until a non-default
        # share has been revalidated against Taostats.
        alpha_apr = MetricsEngine.compute_alpha_apr(
            total_val_emission, total_val_stake, root_proportion, avg_take,
        )
        real_apy = alpha_apr["net_percent"]
        metrics_computed.append("real_apy")

        # Validator concentration risk (standalone metric for staking decisions)
        concentration_risk = MetricsEngine.compute_validator_concentration_risk(
            validator_landscape.active_validators, validator_landscape.top_1_stake_share)
        metrics_computed.append("concentration_risk")

        # Accumulate daily stake total for Net TAO Flow (one write per subnet per day)
        _store_daily_stake(netuid, date, total_val_stake)
        _store_daily_emission(netuid, date, total_val_emission)

        # Taoflow health uses the latest eight daily totals, including today's.
        taoflow = _compute_taoflow_health(netuid)
        metrics_computed.append("taoflow_health")

        # Self-mining risk detection
        self_mining_risk = MetricsEngine.compute_self_mining_risk(neurons)
        metrics_computed.append("self_mining_risk")

        # Incentive Burn = MinerBurned[netuid].bits / 2**32 from the pinned
        # protocol snapshot (R2). The owner-hotkey incentive is a separate
        # diagnostic only and is never used as the burn value.
        incentive_burn = chain_values.get("incentive_burn")
        incentive_burn_source = "MinerBurned" if incentive_burn is not None else None
        incentive_burn_block = (incentive_burn or {}).get("source_block_number")
        incentive_burn_status = (incentive_burn or {}).get("status")
        # Owner-incentive diagnostic: collected from the same metagraph snapshot
        # (R2). Fall back to the snapshot neurons for older payloads. It is a
        # diagnostic only, never the Incentive Burn and never a score input.
        owner_incentive_diagnostic = (
            snapshot.get("metadata") or {}).get("owner_incentive_diagnostic")
        if owner_incentive_diagnostic is None:
            owner_incentive_diagnostic = chain_values.get("owner_incentive_diagnostic")
        if owner_incentive_diagnostic is None:
            owner_diag = MetricsEngine.compute_owner_incentive_diagnostic(
                owner_hotkey, neurons)
            owner_incentive_diagnostic = {
                **owner_diag,
                "owner_hotkey": owner_hotkey or None,
                "source_block_number": current_block,
                "status": ("measured" if owner_diag.get("owner_uid") is not None
                           else "missing"),
            }
        metrics_computed.append("incentive_burn")

        # Store derived metrics to S3
        derived_data = _build_derived_output(
            netuid, date, dereg_risks, competitive_density, emission_trend,
            roi, reward_model, gini, top_3, taoflow, churn, validator_landscape,
            self_mining_risk=self_mining_risk,
            concentration_risk=concentration_risk,
            incentive_burn=incentive_burn,
            real_apy=real_apy,
            alpha_apr_gross=alpha_apr["gross_percent"],
            root_proportion=root_proportion,
            pool_tao_liquidity=pool_tao,
            registration_cost_tao=reg_cost_tao,
            source_block_number=current_block,
            emission_weights=emission_weights,
            credited_flow=credited_flow,
            emission_gate_info=emission_gate_info,
            gate_state=gate_state,
            incentive_burn_source=incentive_burn_source,
            incentive_burn_block=incentive_burn_block,
            incentive_burn_status=incentive_burn_status,
            owner_incentive_diagnostic=owner_incentive_diagnostic)
        _storage.store_snapshot(
            _storage.get_date_path("derived/metrics", date, netuid), derived_data)

        # Write split profiles to DynamoDB
        collected_at = snapshot.get("metadata", {}).get("collected_at")
        _write_split_profiles(netuid, neurons, reward_model, gini, top_3,
                              validator_landscape, date,
                              self_mining_risk=self_mining_risk,
                              collected_at=collected_at)

        # Track hotkeys
        _track_hotkeys(netuid, date, neurons, prev_snapshot)

        # Increment cycle progress (critical path)
        _state_manager.increment_cycle_progress(cycle_id)

        # Best-effort per-subnet state → COMPLETE
        try:
            _state_manager.transition(netuid, "PROCESSING", "COMPLETE")
        except Exception as e:
            logger.warning(f"Per-subnet COMPLETE transition failed (best-effort): {e}")

        # Finalizer now runs on a daily EventBridge schedule (cost optimization)
        # instead of being invoked after every subnet update.

        # Schedule next collection for this subnet (self-perpetuating loop)
        next_scheduled = _schedule_next_collection(netuid, tempo)

        ctx["metrics_computed"] = metrics_computed
        ctx["next_scheduled"] = next_scheduled

        return {
            "status": "complete",
            "netuid": netuid,
            "cycle_id": cycle_id,
            "trace_id": trace_id,
            "metrics_computed": metrics_computed,
            "next_scheduled": next_scheduled,
        }


# ---------------------------------------------------------------------------
# Data extraction helpers
# ---------------------------------------------------------------------------


def _miner_emissions(neurons) -> list[float]:
    """Emissions of earning miners only (incentive > 0, no dividends).

    The reward distribution model describes how MINERS are paid. Validators
    earn about half of a subnet's emission as dividends, so including them
    inflates the Gini and mislabels the model (SN64 read TIERED, but its
    miners alone are PROPORTIONAL).
    """
    return [
        n.emission for n in neurons
        if n.incentive > 0 and n.dividends == 0 and n.emission > 0
    ]


def _build_neurons(neurons_raw: list[dict], tempos_per_day: float):
    """Build Neuron model objects with emissions converted to daily."""
    from src.models.schemas import Neuron
    neurons = []
    for n in neurons_raw:
        neurons.append(Neuron(
            uid=n["uid"],
            hotkey=n["hotkey"],
            coldkey=n["coldkey"],
            stake=n.get("stake", 0.0),
            incentive=n.get("incentive", 0.0),
            emission=n.get("emission", 0.0) * tempos_per_day,
            consensus=n.get("consensus", 0.0),
            validator_trust=n.get("validator_trust", 0.0),
            dividends=n.get("dividends", 0.0),
            active=n.get("active", True),
            alpha_stake=n.get("alpha_stake", 0.0),
            total_stake=n.get("total_stake", 0.0),
            block_at_registration=n.get("block_at_registration", 0),
            delegate_take=n.get("delegate_take") if n.get("delegate_take") is not None else 0.18,
        ))
    return neurons


def _extract_alpha_price(alpha_prices: Optional[dict], netuid: int) -> tuple[float, float, float]:
    """Extract alpha/TAO price, pool liquidity, and root_proportion for a subnet."""
    if not alpha_prices:
        return 0.0, 0.0, 0.0
    data = alpha_prices.get("data", {})
    # Per-subnet format: {data: {alpha_tao_price: ..., pool_tao_liquidity: ..., root_proportion: ...}}
    if "alpha_tao_price" in data:
        return (data.get("alpha_tao_price", 0.0),
                data.get("pool_tao_liquidity", 0.0),
                data.get("root_proportion", 0.0))
    # Consolidated format: {data: {prices: [{netuid: N, ...}]}}
    for p in data.get("prices", []):
        if p.get("netuid") == netuid:
            return (p.get("alpha_tao_price", 0.0),
                    p.get("pool_tao_liquidity", 0.0),
                    p.get("root_proportion", 0.0))
    return 0.0, 0.0, 0.0


def _extract_reg_cost(reg_costs: Optional[dict], netuid: int) -> float:
    """Extract registration cost in TAO for a specific subnet."""
    if not reg_costs:
        return 0.0
    data = reg_costs.get("data", {})
    # Per-subnet format: {data: {registration_cost_tao: ...}}
    if "registration_cost_tao" in data:
        return data.get("registration_cost_tao", 0.0)
    # Consolidated format: {data: {costs: [{netuid: N, ...}]}}
    for c in data.get("costs", []):
        if c.get("netuid") == netuid:
            return c.get("registration_cost_tao", 0.0)
    return 0.0


def _extract_tempo(hyperparams: Optional[dict]) -> int:
    """Extract tempo from hyperparameters, default 360. Minimum 1 to avoid division by zero."""
    if not hyperparams:
        return 360
    return max(1, hyperparams.get("data", {}).get("tempo", 360))


def _extract_immunity_period(hyperparams: Optional[dict]) -> int:
    """Extract immunity period from hyperparameters, default 7200."""
    if not hyperparams:
        return 7200
    return hyperparams.get("data", {}).get("immunity_period", 7200)


def _store_daily_stake(netuid: int, date: str, total_stake: float) -> None:
    """Store daily stake total for Net TAO Flow computation."""
    try:
        _state_manager.store_daily_stake(netuid, date, total_stake)
    except Exception as e:
        logger.warning(f"Failed to store daily stake for SN{netuid}: {e}")


def _store_daily_emission(netuid: int, date: str, total_emission: float) -> None:
    """Store daily emission total for taoflow_health computation."""
    try:
        _state_manager.store_daily_emission(netuid, date, total_emission)
    except Exception as e:
        logger.warning(f"Failed to store daily emission for SN{netuid}: {e}")


def _compute_taoflow_health(netuid: int) -> TaoflowHealth:
    """Compute Taoflow health from the latest stake and emission histories."""
    stake_rows = _state_manager.get_stake_history(netuid)
    emission_rows = _state_manager.get_emission_history(netuid)
    stake_history = [float(row["total_stake"]) for row in stake_rows]
    emission_history = [float(row["total_emission"]) for row in emission_rows]
    return MetricsEngine.compute_taoflow_health(stake_history, emission_history)



def _count_recent_registrations(neurons_raw: list[dict], current_block: int) -> int:
    """Count neurons registered in the last ~24h (7200 blocks)."""
    count = 0
    for n in neurons_raw:
        blocks_since = current_block - n.get("block_at_registration", 0)
        if 0 < blocks_since < 7200:
            count += 1
    return count


def _get_previous_total_emission(prev_snapshot: Optional[dict], tempos_per_day: float) -> float:
    """Get total emission from previous day snapshot, converted to daily."""
    if not prev_snapshot:
        return 0.0
    neurons = prev_snapshot.get("data", {}).get("neurons", [])
    return sum(n.get("emission", 0.0) * tempos_per_day for n in neurons)


def _get_previous_hotkeys(prev_snapshot: Optional[dict]) -> set[str]:
    """Extract miner hotkeys from previous day snapshot."""
    if not prev_snapshot:
        return set()
    neurons = prev_snapshot.get("data", {}).get("neurons", [])
    return {n["hotkey"] for n in neurons
            if n.get("incentive", 0) > 0 or n.get("dividends", 0) == 0}


# ---------------------------------------------------------------------------
# Output builders
# ---------------------------------------------------------------------------


def _build_derived_output(netuid, date, dereg_risks, competitive_density,
                          emission_trend, roi, reward_model, gini, top_3,
                          taoflow, churn, validator_landscape,
                          self_mining_risk: Optional[dict] = None,
                          concentration_risk: Optional[dict] = None,
                          incentive_burn: Optional[dict] = None,
                          real_apy: float = 0.0,
                          alpha_apr_gross: float = 0.0,
                          root_proportion: float = 0.0,
                          pool_tao_liquidity: float = 0.0,
                          registration_cost_tao: float = 0.0,
                          source_block_number: int = 0,
                          emission_weights: Optional[dict] = None,
                          credited_flow: Optional[dict] = None,
                          emission_gate_info: Optional[dict] = None,
                          gate_state: Optional[dict] = None,
                          incentive_burn_source: Optional[str] = None,
                          incentive_burn_block: Optional[int] = None,
                          incentive_burn_status: Optional[str] = None,
                          owner_incentive_diagnostic: Optional[dict] = None) -> dict:
    """Build the derived metrics JSON structure for S3 storage.

    The v481/v509 protocol fields are optional so derived metrics produced
    before the new collector fields existed still build and still work with
    old consumers. When present:

    - ``emission_weights``: SubnetEmissionWeights vector + chain root_share and
      ``actual_shares`` (alpha validator share after the root carve-out).
    - ``credited_flow``: the v509 get_all_credited_flow row for this subnet.
    - ``emission_gate_info``: the read-only 3-stage gate view at collection.
    - ``gate_state``: live v509 flags and parameters (flow gate off while the
      price gate is on).
    """
    now = datetime.now(timezone.utc).isoformat()
    result = {
        "metadata": {
            "netuid": netuid,
            "source_snapshot_date": date,
            "processed_at": now,
            "computation_timestamp": now,
            "source_block_number": source_block_number,
            "schema_version": "1.0.0",
            "pipeline_version": "1.0.0",
        },
        "data": {
            "deregistration_risk": [
                {"uid": r.uid, "hotkey": r.hotkey, "risk_score": r.risk_score,
                 "emission_rank": r.emission_rank, "immune": r.immune}
                for r in dereg_risks
            ],
            "competitive_density": competitive_density,
            "emission_trend": {
                "current_total_emission": emission_trend.current_total_emission,
                "previous_total_emission": emission_trend.previous_total_emission,
                "change_percent": emission_trend.change_percent,
                "direction": emission_trend.direction,
            },
            "roi_estimate": {
                "net_tao_yield_per_day": roi.net_tao_yield_per_day,
                "days_to_recoup": roi.days_to_recoup,
                "thirty_day_projected_tao": roi.thirty_day_projected_tao,
                "alpha_tao_rate": roi.alpha_tao_rate,
                "earning_miners_count": roi.earning_miners_count,
                "pool_tao_liquidity": pool_tao_liquidity,
                "registration_cost_tao": registration_cost_tao,
                "slippage_estimate_percent": roi.slippage_estimate_percent,
                "hold_vs_swap_recommendation": roi.hold_vs_swap_recommendation.value,
                "confidence": roi.confidence.value,
            },
            "reward_distribution": {
                "model": reward_model.value,
                "gini_coefficient": gini,
                "top_3_concentration": top_3,
            },
            "taoflow_health": {
                "status": taoflow.status.value,
                "net_staking_flow_tao": taoflow.net_staking_flow_tao,
                "consecutive_negative_days": taoflow.consecutive_negative_days,
            },
            "churn": {
                "daily_churn_rate": churn.daily_churn_rate,
                "new_registrations": churn.new_registrations,
                "deregistrations": churn.deregistrations,
                "average_miner_lifespan_blocks": churn.average_miner_lifespan_blocks,
                "competition_trend": churn.competition_trend.value,
            },
            "validator_landscape": {
                "active_validators": validator_landscape.active_validators,
                "total_validator_stake": validator_landscape.total_validator_stake,
                "top_1_stake_share": validator_landscape.top_1_stake_share,
                "top_3_stake_share": validator_landscape.top_3_stake_share,
                "concentrated": validator_landscape.concentrated,
                "net_tao_yield_per_validator_per_day": validator_landscape.net_tao_yield_per_validator_per_day,
                "avg_vtrust": validator_landscape.avg_vtrust,
                "min_vtrust": validator_landscape.min_vtrust,
                "avg_delegate_take": validator_landscape.avg_delegate_take,
            },
            "self_mining_risk": self_mining_risk or {"risk_score": 0.0, "signals": []},
            "concentration_risk": concentration_risk or {"risk": 0.0, "tier": "healthy"},
            "incentive_burn": incentive_burn or {"burn_share": 0.0, "burn_uid": None, "is_burning": False},
            "real_apy_percent": real_apy,
            "alpha_apr_gross_percent": alpha_apr_gross,
            "root_proportion": root_proportion,
        },
    }
    # MinerBurned provenance (R2). Derived from the record itself for callers
    # that pass incentive_burn only; old payloads without the record get the
    # legacy zero default and no provenance keys.
    if incentive_burn is not None:
        source = incentive_burn_source
        if source is None and ("bits" in incentive_burn
                               or "source_block_number" in incentive_burn):
            source = "MinerBurned"
        block = (incentive_burn_block if incentive_burn_block is not None
                 else incentive_burn.get("source_block_number"))
        status = (incentive_burn_status if incentive_burn_status is not None
                  else incentive_burn.get("status"))
        if source is not None:
            result["data"]["incentive_burn_source"] = source
        if block is not None:
            result["data"]["incentive_burn_block"] = block
        if status is not None:
            result["data"]["incentive_burn_status"] = status
    if owner_incentive_diagnostic is not None:
        result["data"]["owner_incentive_diagnostic"] = owner_incentive_diagnostic
    return _add_protocol_fields(result, emission_weights, credited_flow,
                                emission_gate_info, gate_state)


def _add_protocol_fields(derived: dict, emission_weights: Optional[dict],
                         credited_flow: Optional[dict],
                         emission_gate_info: Optional[dict],
                         gate_state: Optional[dict]) -> dict:
    """Attach optional v481/v509 fields without breaking old payloads."""
    for key, value in (
        ("emission_weights", emission_weights),
        ("credited_flow", credited_flow),
        ("emission_gate_info", emission_gate_info),
        ("gate_state", gate_state),
    ):
        if value is not None:
            derived["data"][key] = value
    return derived


# ---------------------------------------------------------------------------
# DynamoDB profile writes
# ---------------------------------------------------------------------------


def _write_split_profiles(netuid: int, neurons, reward_model, gini, top_3,
                          validator_landscape, date: str,
                          self_mining_risk: Optional[dict] = None,
                          collected_at: Optional[str] = None) -> None:
    """Write all 5 split profiles to DynamoDB via StateManager."""
    now = datetime.now(timezone.utc).isoformat()

    # Build top miners for winner profile
    miners = sorted([n for n in neurons if n.incentive > 0],
                    key=lambda n: n.emission, reverse=True)[:5]
    total_emission = sum(n.emission for n in neurons if n.incentive > 0)
    top_miners = [{
        "hotkey": m.hotkey[:12] + "...",
        "uid": m.uid,
        "emission_share": (m.emission / total_emission) if total_emission > 0 else 0.0,
        "stake": m.stake,
        "blocks_registered": m.block_at_registration,
        "incentive": m.incentive,
    } for m in miners]

    basic_profile = {
            "netuid": netuid,
            "reward_model": reward_model.value,
            "gini_coefficient": gini,
            "top_3_concentration": top_3,
            "processed_at": now,
            "last_updated": now,
        }
    if collected_at:
        basic_profile["collected_at"] = collected_at

    profiles = {
        "basic": basic_profile,
        "winner": {
            "netuid": netuid,
            "top_miners": top_miners,
            "last_updated": now,
        },
        "validator": {
            "netuid": netuid,
            "active_validators": validator_landscape.active_validators,
            "total_validator_stake": validator_landscape.total_validator_stake,
            "top_1_stake_share": validator_landscape.top_1_stake_share,
            "top_3_stake_share": validator_landscape.top_3_stake_share,
            "concentrated": validator_landscape.concentrated,
            "net_tao_yield_per_validator_per_day": validator_landscape.net_tao_yield_per_validator_per_day,
            "last_updated": now,
        },
        "intelligence": {
            "netuid": netuid,
            "anomalies": [],
            "strategy_observations": [],
            "risk_factors": [],
            "self_mining_risk": self_mining_risk or {"risk_score": 0.0, "signals": []},
            "last_updated": now,
        },
        "composability": {
            "netuid": netuid,
            "dependencies": [],
            "dependents": [],
            "composability_score": 0.0,
            "last_updated": now,
        },
    }

    _state_manager.write_subnet_profiles(netuid, profiles)


# ---------------------------------------------------------------------------
# Hotkey tracking
# ---------------------------------------------------------------------------


def _track_hotkeys(netuid: int, date: str, neurons, prev_snapshot: Optional[dict]) -> None:
    """Track earnings and detect deregistrations for watched hotkeys."""
    tracked = _state_manager.get_tracked_hotkeys()
    if not tracked:
        return

    current_hotkey_map = {n.hotkey: n for n in neurons}

    for hotkey in tracked:
        if hotkey in current_hotkey_map:
            neuron = current_hotkey_map[hotkey]
            _state_manager.record_hotkey_snapshot(hotkey, date, [{
                "netuid": netuid,
                "uid": neuron.uid,
                "emission": neuron.emission,
                "incentive": neuron.incentive,
                "rank": _get_emission_rank(neuron, neurons),
            }])


def _get_emission_rank(neuron, neurons) -> int:
    """Get a neuron's emission rank (0 = highest)."""
    miners = sorted([n for n in neurons if n.incentive > 0],
                    key=lambda n: n.emission, reverse=True)
    for i, m in enumerate(miners):
        if m.hotkey == neuron.hotkey:
            return i
    return len(miners)


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------

def _schedule_next_collection(netuid: int, tempo: int) -> bool:
    """Create a one-time EventBridge schedule for the next collection of this subnet.

    Fixed 24h cadence with +/-10 minutes of jitter — one collection per
    subnet per day to stay within Lambda free tier.
    Schedule self-deletes after firing (ActionAfterCompletion=DELETE).
    Scheduler retries are disabled (MaximumRetryAttempts=0).
    """
    if not _config.is_aws:
        return False

    try:
        scheduler = boto3.client("scheduler", region_name=_config.region)

        # Spread next-day collections by +/-10 minutes to avoid a thundering
        # herd against the collector's reserved concurrency.
        delay_seconds = 86400 + random.randint(-600, 600)
        next_run = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)

        collector_arn = os.environ.get("SUBNET_COLLECTOR_ARN", "")
        scheduler_role_arn = os.environ.get("SCHEDULER_ROLE_ARN", "")

        if not collector_arn or not scheduler_role_arn:
            logger.warning("SUBNET_COLLECTOR_ARN or SCHEDULER_ROLE_ARN not set, skipping schedule")
            return False

        schedule_name = f"tao-subnet-{netuid}"

        scheduler.create_schedule(
            Name=schedule_name,
            GroupName="default",
            ScheduleExpression=f"at({next_run.strftime('%Y-%m-%dT%H:%M:%S')})",
            ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": collector_arn,
                "RoleArn": scheduler_role_arn,
                "Input": json.dumps({"netuid": netuid}),
                # Do not let Scheduler retry failed invocations. Discovery is
                # the recovery mechanism; retrying here can multiply load.
                "RetryPolicy": {
                    "MaximumEventAgeInSeconds": 3600,
                    "MaximumRetryAttempts": 0,
                },
            },
            ActionAfterCompletion="DELETE",
        )
        logger.info(f"Scheduled next collection for SN{netuid} at {next_run.isoformat()} "
                    f"(delay={delay_seconds}s, tempo={tempo})")
        return True
    except Exception as e:
        logger.warning(f"Failed to schedule next collection for SN{netuid}: {e}")
        return False



# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def _mark_error(netuid: int, cycle_id: str, error: str) -> None:
    """Mark subnet as errored (best-effort)."""
    try:
        _state_manager.transition(netuid, "PROCESSING", "ERROR_RETRYABLE",
                                  metadata={"error": error[:500], "cycle_id": cycle_id})
    except Exception as e:
        logger.warning(f"_mark_error transition failed for SN{netuid}: {e}")
