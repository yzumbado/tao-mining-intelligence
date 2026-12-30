"""Finalizer Lambda handler — generates briefing, rankings, and site.

Triggered by EventBridge schedule (twice daily: 06:00 + 18:00 UTC).
Reads all derived metrics (today with yesterday fallback), generates
rankings, briefing, staking rankings, and HTML site. Uploads to S3 + CloudFront.

Outputs:
- S3: derived/rankings/{date}.json
- S3: derived/briefings/{date}.json
- DynamoDB: RANKING|LATEST
- DynamoDB: BRIEFING|{date}
- Site bucket: rankings.json, briefing.json, llms.txt, HTML pages
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import boto3

from src.config import PipelineConfig, get_config
from src.execution_budget import acquire_invocation_budget, budget_exhausted
from src.instrumentation import set_trace_id, instrument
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
    """Lambda entry point; on-mode uses the snapshot publication path."""
    _init_clients()
    set_trace_id("", "")
    from src.snapshot import config as snapshot_config
    snapshot_cfg = snapshot_config.load_snapshot_config()
    if snapshot_cfg.mode == "on":
        return _handle_snapshot_mode(event, context, snapshot_cfg)
    return _handle_legacy(event, context)


def _handle_snapshot_mode(event: dict, context: Any, config) -> dict:
    import time
    from src.snapshot.ledger import SnapshotLedger
    from src.snapshot import publication

    if not acquire_invocation_budget("finalizer", _state_manager, _config.is_aws):
        return budget_exhausted("finalizer")
    ledger = SnapshotLedger(_config)
    targeted = None
    if isinstance(event, dict):
        targeted = event.get("snapshot_id")
    candidate = ledger.get_candidate()
    if targeted and not candidate:
        candidate = {"snapshot_id": targeted}
    if not candidate or not candidate.get("snapshot_id"):
        return {"status": "no_change"}
    snapshot_id = candidate["snapshot_id"]
    snapshot = ledger.get_snapshot(snapshot_id)
    if snapshot is None:
        return {"status": "no_change"}
    state = snapshot.get("state")
    if state == "PUBLISHED":
        return {"status": "no_change"}
    if state == "INVALID":
        restored = publication.recover_invalid_candidate(ledger, snapshot)
        if restored is None:
            return {"status": "no_change"}
        snapshot_id = restored["snapshot_id"]
        snapshot = ledger.get_snapshot(snapshot_id)
        if snapshot is None or snapshot.get("state") not in ("VALIDATED", "PUBLISHING"):
            return {"status": "no_change"}
    if state in ("VALIDATED", "PUBLISHING") or \
            snapshot.get("state") in ("VALIDATED", "PUBLISHING"):
        result = publication.publish_snapshot(snapshot_id, now=time.time())
        if result.get("status") == "complete":
            return {"status": "complete", "snapshot_id": snapshot_id,
                    "rankings_generated": len(
                        [r for r in (snapshot.get("expected_netuids") or [])])}
        return result
    return {"status": "no_change"}


def _handle_legacy(event: dict, context: Any) -> dict:
    """Lambda entry point. Recomputes rankings and briefing from current profiles."""
    _init_clients()
    set_trace_id("", "")

    if not acquire_invocation_budget("finalizer", _state_manager, _config.is_aws):
        return budget_exhausted("finalizer")

    # Parse event — accepts SQS (legacy), direct invoke, or any trigger
    try:
        if "Records" in event:
            record = event["Records"][0]
            body = json.loads(record["body"])
            message = json.loads(body.get("Message", body)) if isinstance(body, dict) else json.loads(body)
            date = message.get("date", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            cycle_id = message.get("cycle_id", date)
            trace_id = message.get("trace_id", "")
        else:
            date = event.get("date", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            cycle_id = event.get("cycle_id", date)
            trace_id = event.get("trace_id", f"aggregator-{date}")
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
        logger.error(f"Failed to parse event: {e}")
        return {"status": "error", "error": f"malformed event: {e}"}

    set_trace_id(trace_id, cycle_id)

    with instrument("finalizer", "handle", cycle_id=cycle_id) as ctx:
        # Read all derived metrics from S3 (whatever exists for today)
        active_subnets = _state_manager.get_active_subnets()
        all_metrics = _read_all_derived_metrics(date, active_subnets)

        # Compute the net-flow EMA from the live SubnetTaoFlow counter's daily deltas.
        flow_emas = _compute_flow_emas(list(all_metrics.keys()), date)

        # Compute 7-day price trends from Market Observer history
        price_trends = _compute_price_trends(list(all_metrics.keys()))

        # Generate rankings
        rankings = _generate_rankings(all_metrics, flow_emas, price_trends)

        # Generate briefing
        briefing = _generate_briefing(date, cycle_id, all_metrics, active_subnets)

        # Store active subnets for next briefing's new-subnet detection
        _state_manager.set_previous_active_subnets(active_subnets)

        # Store rankings to S3
        _storage.store_snapshot(
            _storage.get_date_path("derived/rankings", date),
            rankings)

        # Store briefing to S3
        _storage.store_snapshot(
            _storage.get_date_path("derived/briefings", date),
            briefing)

        # Store RANKING|LATEST in DynamoDB
        _state_manager.store_ranking(date, rankings)

        # Store BRIEFING|{date} in DynamoDB
        _state_manager.store_briefing(date, briefing)

        # Mark cycle complete (best-effort, for observability only)
        try:
            _state_manager.mark_cycle_complete(cycle_id)
        except Exception as e:
            logger.warning(f"mark_cycle_complete failed (non-critical): {e}")

        # Upload agent-consumable files to site bucket (AD18)
        _upload_agent_files(rankings, briefing, all_metrics, date)

        # Post-condition verification (Conformance Phase A)
        # Logs findings as structured JSON; does NOT block pipeline.
        _verify_outputs(rankings, briefing, all_metrics, date)

        # Optionally trigger Strategizer (Stage 3) if enabled
        _maybe_invoke_strategizer(date, cycle_id)

        ctx["rankings_count"] = len(rankings)
        ctx["alerts_count"] = len(briefing.get("alerts", []))

        return {
            "status": "complete",
            "cycle_id": cycle_id,
            "rankings_generated": len(rankings),
            "briefing_generated": True,
        }


# ---------------------------------------------------------------------------
# Metrics reading
# ---------------------------------------------------------------------------


def _read_all_derived_metrics(date: str, netuids: list[int]) -> dict[int, dict]:
    """Read derived metrics for all subnets from S3.

    Falls back to previous days' data (up to 7 days) when today's file
    doesn't exist yet. This handles both normal schedule timing gaps and
    multi-day outages.

    Uses ThreadPoolExecutor for parallel S3 reads.
    """
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta

    today_dt = datetime.strptime(date, "%Y-%m-%d")
    fallback_dates = [(today_dt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(1, 8)]

    def _read_one(netuid: int) -> tuple[int, dict | None]:
        path = _storage.get_date_path("derived/metrics", date, netuid)
        data = _storage.read_snapshot(path)
        if data is None:
            for fallback in fallback_dates:
                path = _storage.get_date_path("derived/metrics", fallback, netuid)
                data = _storage.read_snapshot(path)
                if data is not None:
                    break
            data = _storage.read_snapshot(path)
        return (netuid, data)

    metrics = {}
    with ThreadPoolExecutor(max_workers=16) as executor:
        results = executor.map(_read_one, netuids)
        for netuid, data in results:
            if data is not None:
                metrics[netuid] = data
    return metrics


# ---------------------------------------------------------------------------
# Ranking generation
# ---------------------------------------------------------------------------


import math


def _safe_float(value, default: float = 0.0) -> float:
    """Sanitize a float value — replace NaN/Inf with default."""
    if value is None:
        return default
    f = float(value)
    if math.isnan(f) or math.isinf(f):
        return default
    return f


_FLOW_HISTORY_DAYS = 30


def _compute_flow_emas(netuids: list[int], date: str) -> dict[int, float]:
    """Compute TAO flow EMA from daily deltas of the cumulative SubnetTaoFlow."""
    from concurrent.futures import ThreadPoolExecutor

    end = datetime.strptime(date, "%Y-%m-%d")
    dates = [
        (end - timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(_FLOW_HISTORY_DAYS - 1, -1, -1)
    ]

    def _compute_one(netuid: int) -> tuple[int, float]:
        levels_tao: list[float] = []
        for day in dates:
            try:
                path = _storage.get_date_path("raw/chain-data", day, netuid)
                snapshot = _storage.read_snapshot(path)
            except Exception as e:
                logger.warning(f"Flow history read failed for SN{netuid} {day}: {e}")
                continue
            if not snapshot:
                continue
            raw_rao = (snapshot.get("data") or {}).get("subnet_tao_flow")
            if raw_rao is None:
                continue
            try:
                levels_tao.append(float(raw_rao) / 1e9)
            except (TypeError, ValueError):
                continue
        if len(levels_tao) < 2:
            return (netuid, 0.0)
        return (netuid, MetricsEngine.compute_net_tao_flow(levels_tao)["ema_flow"])

    emas: dict[int, float] = {}
    with ThreadPoolExecutor(max_workers=16) as executor:
        results = executor.map(_compute_one, netuids)
        for netuid, ema in results:
            emas[netuid] = ema
    return emas


def _compute_price_trends(netuids: list[int]) -> dict[int, dict]:
    """Compute 7-day price trends for all subnets from Market Observer history."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone

    since_iso = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()

    def _compute_one(netuid: int) -> tuple[int, dict]:
        history = _state_manager.query_market_history(netuid, since_iso)
        if len(history) >= 2:
            prices = [float(item["alpha_price"]) for item in history]
            return (netuid, MetricsEngine.compute_price_trend(prices))
        return (netuid, {"price_trend_7d": 0.0, "price_volatility_7d": 0.0, "trend_direction": "stable"})

    trends: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=16) as executor:
        results = executor.map(_compute_one, netuids)
        for netuid, trend in results:
            trends[netuid] = trend
    return trends


def _incentive_burn_score_input(data: dict) -> float | None:
    """Return the measured incentive_burn scalar, or None when unmeasured.

    R2 missing policy: a missing/unreadable MinerBurned is NEVER zero-filled
    into an incentive_burn=0.0 score bonus. The caller excludes the netuid from
    the ranking for this run; an old payload that has a numeric burn_share with
    no status still ranks as before (backward compatible).
    """
    if "incentive_burn" not in data:
        # Pre-R2/old payload compatibility: the old default was 0.0 (the
        # field did not exist at all). Only an EXPLICIT missing record from
        # the new Collector is excluded, never zero-filled.
        return 0.0
    record = data.get("incentive_burn")
    if isinstance(record, dict):
        if record.get("status") == "missing":
            return None
        value = record.get("burn_share")
    else:
        value = record
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0.0:
        return None
    return number


def _generate_rankings(all_metrics: dict[int, dict],
                       flow_emas: dict[int, float] | None = None,
                       price_trends: dict[int, dict] | None = None) -> list[dict]:
    """Generate subnet rankings sorted by attractiveness score."""
    rankings = []
    # TAO-normalize emissions before computing shares (different alpha tokens)
    total_emission_tao = sum(
        _safe_float(m.get("data", {}).get("emission_trend", {}).get("current_total_emission", 0.0))
        * _safe_float(m.get("data", {}).get("roi_estimate", {}).get("alpha_tao_rate", 0.0))
        for m in all_metrics.values()
    )

    for netuid, metrics in all_metrics.items():
        data = metrics.get("data", {})
        roi = data.get("roi_estimate", {})

        net_tao_yield = _safe_float(roi.get("net_tao_yield_per_day", 0.0))
        alpha_price = _safe_float(roi.get("alpha_tao_rate", 0.0))

        # Emission share: this subnet's TAO-value emission / total network TAO emission
        current_emission = _safe_float(
            data.get("emission_trend", {}).get("current_total_emission", 0.0))
        emission_share = (current_emission * alpha_price / total_emission_tao
                          if total_emission_tao > 0 else 0.0)

        # Pool depth from actual pool TAO liquidity
        pool_depth = _safe_float(roi.get("pool_tao_liquidity", 0.0))

        # Self-mining risk
        sm_risk = _safe_float(
            data.get("self_mining_risk", {}).get("risk_score", 0.0))

        # Incentive Burn = MinerBurned[netuid].bits / 2**32 (R2). The owner
        # incentive diagnostic is not the burn and is never a score input.
        # Missing/unmeasured burn is never zero-filled: exclude the row from
        # the ranking instead of granting the no-burn score bonus.
        incentive_burn = _incentive_burn_score_input(data)
        if incentive_burn is None:
            logger.warning(
                "Skipping netuid %s ranking: incentive_burn missing/unmeasured "
                "(no zero-fill)", netuid)
            continue

        # Net flow EMA from stake history
        net_flow_ema = (flow_emas or {}).get(netuid, 0.0)

        # Risk-adjusted attractiveness score
        score = MetricsEngine.compute_attractiveness_score(
            net_tao_yield=net_tao_yield,
            emission_share=emission_share,
            pool_depth_tao=pool_depth,
            self_mining_risk=sm_risk,
            net_flow_ema=net_flow_ema,
            incentive_burn=incentive_burn,
        )

        rankings.append({
            "netuid": netuid,
            "net_tao_yield": net_tao_yield,
            "days_to_recoup": _safe_float(roi.get("days_to_recoup", 0.0), default=9999.0),
            "thirty_day_projection": _safe_float(roi.get("thirty_day_projected_tao", 0.0)),
            "competitive_density": _safe_float(data.get("competitive_density", 1.0)),
            "emission_trend": _safe_float(
                data.get("emission_trend", {}).get("change_percent", 0.0)),
            "alpha_price": alpha_price,
            "attractiveness_score": score,
            "self_mining_risk": sm_risk,
            "real_apy_percent": _safe_float(data.get("real_apy_percent", 0.0)),
            "alpha_apr_gross_percent": _safe_float(data.get("alpha_apr_gross_percent", 0.0)),
            "root_proportion": _safe_float(data.get("root_proportion", 0.0)),
            "concentration_risk": data.get("concentration_risk", {}),
            "pool_tao_liquidity": _safe_float(roi.get("pool_tao_liquidity", 0.0)),
            "registration_cost_tao": _safe_float(roi.get("registration_cost_tao", 0.0)),
            "earning_miners_count": int(_safe_float(roi.get("earning_miners_count", 0))),
            "liquidity_warning": _safe_float(roi.get("pool_tao_liquidity", 0.0)) < 5000.0,
            "reward_model": data.get("reward_distribution", {}).get("model", "unknown"),
            "gini_coefficient": _safe_float(data.get("reward_distribution", {}).get("gini_coefficient", 0.0)),
            "price_trend_7d": (price_trends or {}).get(netuid, {}).get("price_trend_7d", 0.0),
            "price_volatility_7d": (price_trends or {}).get(netuid, {}).get("price_volatility_7d", 0.0),
            "trend_direction": (price_trends or {}).get(netuid, {}).get("trend_direction", "stable"),
            "incentive_burn": incentive_burn,
            "incentive_burn_source": data.get("incentive_burn_source"),
            "incentive_burn_block": data.get("incentive_burn_block"),
            "incentive_burn_status": data.get("incentive_burn_status"),
            "net_tao_flow_ema": net_flow_ema,
            # v481/v509 protocol state, present only after the new collector
            # fields exist (None for older derived metrics).
            "emission_weights": data.get("emission_weights"),
            "credited_flow": data.get("credited_flow"),
            "emission_gate_info": data.get("emission_gate_info"),
            "gate_state": data.get("gate_state"),
        })
        owner_diag = data.get("owner_incentive_diagnostic")
        if owner_diag is not None:
            rankings[-1]["owner_incentive"] = owner_diag

    # Sort by attractiveness score descending
    rankings.sort(key=lambda r: r["attractiveness_score"], reverse=True)
    return rankings



# ---------------------------------------------------------------------------
# Briefing generation
# ---------------------------------------------------------------------------


def _generate_briefing(date: str, cycle_id: str,
                       all_metrics: dict[int, dict],
                       active_subnets: list[int]) -> dict:
    """Generate daily briefing with alerts."""
    from src.thresholds import DEFAULT_THRESHOLDS
    alerts = []

    emission_threshold = DEFAULT_THRESHOLDS["briefing_emission_change_pct"]

    # Detect emission changes exceeding threshold
    for netuid, metrics in all_metrics.items():
        emission = metrics.get("data", {}).get("emission_trend", {})
        change = emission.get("change_percent", 0.0)
        if abs(change) > emission_threshold:
            alerts.append({
                "netuid": netuid,
                "alert_type": "emission_change",
                "severity": "warning" if abs(change) > 0.25 else "info",
                "message": f"Subnet {netuid} emission changed {change*100:.1f}% day-over-day",
                "metric_value": change,
            })

    # Detect new subnets
    new_subnets = _detect_new_subnets(active_subnets)

    for netuid in new_subnets:
        alerts.append({
            "netuid": netuid,
            "alert_type": "new_subnet",
            "severity": "info",
            "message": f"New subnet {netuid} detected",
        })

    summary = (f"Daily briefing for {date}: "
               f"{len(all_metrics)} subnets processed, "
               f"{len(alerts)} alerts, "
               f"{len(new_subnets)} new subnets.")

    return {
        "date": date,
        "cycle_id": cycle_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "alerts": alerts,
        "new_subnets": new_subnets,
        "removed_subnets": [],
        "subnets_processed": len(all_metrics),
        "subnets_failed": len(active_subnets) - len(all_metrics),
    }


def _generate_staking_rankings(all_metrics: dict[int, dict]) -> list[dict]:
    """Generate staking rankings sorted by net alpha APR.

    Net APR comes from the Processor (compute_alpha_apr): validator dividends
    after the root share, divided by alpha staked on validators, less the
    average validator take. Entry slippage uses the actual pool.
    """
    from src.processor.metrics import MetricsEngine

    staking_ranks = []
    for netuid, metrics in all_metrics.items():
        data = metrics.get("data", {})
        vl = data.get("validator_landscape", {})
        roi = data.get("roi_estimate", {})

        alpha_price = _safe_float(roi.get("alpha_tao_rate", 0.0))
        pool_tao = _safe_float(roi.get("pool_tao_liquidity", 0.0))
        total_stake = _safe_float(vl.get("total_validator_stake", 0.0))
        validators = vl.get("active_validators", 0)
        take_rate = _safe_float(vl.get("avg_delegate_take", 0.18))
        apy = _safe_float(data.get("real_apy_percent", 0.0))  # net alpha APR
        gross_apr = _safe_float(data.get("alpha_apr_gross_percent", 0.0))

        if validators == 0 or alpha_price <= 0 or total_stake <= 0 or pool_tao <= 0 or apy <= 0:
            continue

        # Daily yield per unit staked (alpha-denominated, shown per 10 units)
        yield_per_stake = apy / 100.0 / 365

        # Entry slippage for 10 TAO using actual pool liquidity
        entry_slippage = MetricsEngine._estimate_slippage(
            10.0 / alpha_price if alpha_price > 0 else 0,
            alpha_price, pool_tao) if pool_tao > 0 else 0.0

        # Break-even: how much can alpha drop annually before you lose money
        break_even = apy / 100.0

        staking_ranks.append({
            "netuid": netuid,
            "net_apy_percent": round(apy, 2),
            "gross_apr_percent": round(gross_apr, 2),
            "root_proportion": round(_safe_float(data.get("root_proportion", 0.0)), 4),
            "daily_tao_per_10_staked": round(yield_per_stake * 10, 6),
            "total_validator_stake": round(total_stake, 2),
            "active_validators": validators,
            "alpha_price": alpha_price,
            "avg_delegate_take": round(take_rate, 4),
            "concentrated": vl.get("concentrated", False),
            "top_1_stake_share": round(_safe_float(vl.get("top_1_stake_share", 0)), 4),
            "break_even_alpha_depreciation": round(break_even, 4),
            "entry_slippage_10tao": round(entry_slippage, 6),
            "slippage_model": "constant-product (upper bound)",
        })

    staking_ranks.sort(key=lambda r: r["net_apy_percent"], reverse=True)
    return staking_ranks


def _detect_new_subnets(current_subnets: list[int]) -> list[int]:
    """Detect subnets that are new (not in previous active list)."""
    previous = _state_manager.get_previous_active_subnets()
    return [n for n in current_subnets if n not in previous]


# ---------------------------------------------------------------------------
# Agent-consumable files (AD18)
# ---------------------------------------------------------------------------


def _enrich_rankings_for_site(rankings: list[dict], all_metrics: dict[int, dict]) -> list[dict]:
    """Enrich ranking entries with profile fields needed by index.html template.

    Adds name, category, mining_style, taoflow_status from DynamoDB profiles
    and derived metrics. Missing fields default to empty string (template handles gracefully).
    """
    # Build lookup of taoflow_status from derived metrics
    taoflow_map = {}
    for netuid, metrics in all_metrics.items():
        status = metrics.get("data", {}).get("taoflow_health", {}).get("status", "")
        taoflow_map[netuid] = status

    # Batch-read profiles from DynamoDB
    profiles = _state_manager.scan_basic_profiles()

    enriched = []
    for r in rankings:
        entry = dict(r)
        netuid = r["netuid"]
        profile = profiles.get(netuid, {})
        entry["name"] = profile.get("name", "")
        entry["category"] = profile.get("category", "")
        entry["mining_style"] = profile.get("mining_style", "")
        entry["taoflow_status"] = taoflow_map.get(netuid, "")
        enriched.append(entry)
    return enriched


# ---------------------------------------------------------------------------
# Conformance Phase A: Inline Post-Conditions
# ---------------------------------------------------------------------------


def _verify_outputs(rankings: list, briefing: dict,
                    all_metrics: dict, date: str) -> None:
    """Verify output quality after generation. Logs findings, never blocks.

    Checks:
    1. Rankings count matches metrics count
    2. No NaN/None in critical ranking fields
    3. Rankings sorted descending by score
    4. Briefing date matches expected date
    5. At least some subnets have source_block > 0
    """
    import math
    findings: list[dict] = []

    # Check 1: Rankings count == metrics count
    if len(rankings) != len(all_metrics):
        findings.append({
            "check": "rankings_count_mismatch",
            "severity": "warning",
            "expected": len(all_metrics),
            "actual": len(rankings),
            "message": f"Rankings has {len(rankings)} entries but {len(all_metrics)} subnets have metrics",
        })

    # Check 2: No NaN/None in critical fields
    critical_fields = ["netuid", "attractiveness_score", "net_tao_yield"]
    for i, entry in enumerate(rankings):
        for field in critical_fields:
            val = entry.get(field)
            if val is None:
                findings.append({
                    "check": "null_critical_field",
                    "severity": "error",
                    "field": field, "rank_position": i,
                    "message": f"Rank #{i} has None for {field}",
                })
            elif isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
                findings.append({
                    "check": "nan_critical_field",
                    "severity": "error",
                    "field": field, "rank_position": i,
                    "message": f"Rank #{i} has {val} for {field}",
                })

    # Check 3: Rankings sorted descending
    for i in range(1, len(rankings)):
        if rankings[i].get("attractiveness_score", 0) > rankings[i - 1].get("attractiveness_score", 0):
            findings.append({
                "check": "rankings_not_sorted",
                "severity": "error",
                "position": i,
                "message": f"Rank #{i} score {rankings[i]['attractiveness_score']:.4f} > "
                           f"rank #{i-1} score {rankings[i-1]['attractiveness_score']:.4f}",
            })
            break  # One violation is enough

    # Check 4: Briefing date matches
    briefing_date = briefing.get("date", "")
    if briefing_date != date:
        findings.append({
            "check": "briefing_date_mismatch",
            "severity": "warning",
            "expected": date, "actual": briefing_date,
            "message": f"Briefing date '{briefing_date}' != expected '{date}'",
        })

    # Check 5: At least some subnets have source_block > 0
    blocks_found = sum(
        1 for m in all_metrics.values()
        if m.get("metadata", {}).get("source_block_number", 0) > 0
    )
    if blocks_found == 0 and len(all_metrics) > 0:
        findings.append({
            "check": "no_source_blocks",
            "severity": "warning",
            "message": "No subnets have source_block_number > 0 in metadata",
        })

    # Phase B: Value-range conformance checks (catch silent-correctness bugs)
    if len(rankings) > 5:
        # Check 6: emission component contributing (not all zero)
        scores = [r.get("attractiveness_score", 0) for r in rankings]
        spread = max(scores) - min(scores) if scores else 0
        if spread < 0.1:
            findings.append({
                "check": "score_spread_too_low",
                "severity": "warning",
                "message": f"Attractiveness score spread is only {spread:.4f} (expected > 0.1)",
            })

        # Check 7: self_mining_risk > 0 for at least 1 subnet
        sm_nonzero = sum(1 for r in rankings if r.get("self_mining_risk", 0) > 0)
        if sm_nonzero == 0:
            findings.append({
                "check": "self_mining_risk_all_zero",
                "severity": "warning",
                "message": "No subnet has self_mining_risk > 0 — detection may be broken",
            })

        # Check 8: real_apy_percent > 0 for at least some subnets
        apy_nonzero = sum(1 for r in rankings if r.get("real_apy_percent", 0) > 0)
        if apy_nonzero == 0:
            findings.append({
                "check": "real_apy_all_zero",
                "severity": "warning",
                "message": "No subnet has real_apy_percent > 0 — APY computation may be broken",
            })

        # Check 9: No subnet should have APY > 5000% (overflow regression)
        apy_overflow = [r["netuid"] for r in rankings if r.get("real_apy_percent", 0) > 5000]
        if apy_overflow:
            findings.append({
                "check": "apy_overflow_detected",
                "severity": "error",
                "subnets": apy_overflow[:5],
                "message": f"{len(apy_overflow)} subnets have APY > 5000% — possible overflow",
            })

        # Check 10: At least 30% of subnets should have APY > 20% (sanity floor)
        apy_healthy = sum(1 for r in rankings if r.get("real_apy_percent", 0) > 20)
        if len(rankings) > 10 and apy_healthy < len(rankings) * 0.3:
            findings.append({
                "check": "apy_too_low_overall",
                "severity": "warning",
                "message": f"Only {apy_healthy}/{len(rankings)} subnets have APY > 20% — formula may be broken",
            })

    # Publish the count so an alarm can notify. Logging alone let an all-zero
    # APY run unnoticed for months.
    _publish_conformance_metric(len(findings))

    # Log findings as structured JSON
    if findings:
        logger.warning(json.dumps({
            "conformance": "post_condition_check",
            "date": date,
            "findings_count": len(findings),
            "findings": findings,
        }))
    else:
        logger.info(json.dumps({
            "conformance": "post_condition_check",
            "date": date,
            "status": "all_passed",
            "rankings_count": len(rankings),
        }))


def _publish_conformance_metric(findings_count: int) -> None:
    """Publish ConformanceFindings to CloudWatch (best effort, AWS only)."""
    if not _config.is_aws:
        return
    try:
        boto3.client("cloudwatch", region_name=_config.region).put_metric_data(
            Namespace="TaoPipeline",
            MetricData=[{
                "MetricName": "ConformanceFindings",
                "Value": findings_count,
                "Unit": "Count",
            }],
        )
    except Exception as e:
        logger.warning(f"Failed to publish conformance metric: {e}")


def _upload_agent_files(rankings: list, briefing: dict,
                        all_metrics: dict, date: str) -> None:
    """Upload llms.txt, metadata.json, rankings.json, and HTML site to site bucket."""
    if not _config.is_aws:
        return

    site_bucket = os.environ.get("SITE_BUCKET_NAME", "")
    if not site_bucket:
        return

    try:
        s3 = boto3.client("s3", region_name=_config.region)
        now = datetime.now(timezone.utc).isoformat()

        cache_control = "public, max-age=1800, s-maxage=1800"  # 30 min

        # llms.txt — machine-readable index for AI agents
        llms_txt = (
            "# TAO Mining Intelligence\n"
            "> Bittensor subnet mining/validating metrics.\n"
            "> Data refreshes once per subnet per day. Rankings recomputed twice daily (06:00 + 18:00 UTC).\n\n"
            "## Endpoints\n"
            "- /data/rankings.json — Subnet rankings sorted by attractiveness\n"
            "- /data/briefing.json — Latest daily briefing and alerts\n"
            "- /data/metadata.json — Per-subnet freshness timestamps\n"
            "- /index.html — Human-readable dashboard\n"
            "- /rankings.html — Sortable rankings table\n"
            "- /briefing.html — Daily briefing page\n"
        )
        s3.put_object(Bucket=site_bucket, Key="llms.txt",
                      Body=llms_txt.encode(), ContentType="text/plain",
                      CacheControl=cache_control)

        # metadata.json — per-subnet freshness
        subnet_freshness = {}
        for netuid, metrics in all_metrics.items():
            meta = metrics.get("metadata", {})
            subnet_freshness[str(netuid)] = {
                "processed_at": meta.get("processed_at", meta.get("computation_timestamp", "")),
                "source_block": meta.get("source_block_number", 0),
            }

        metadata = {
            "generated_at": now,
            "subnets_count": len(all_metrics),
            "subnets": subnet_freshness,
        }
        s3.put_object(Bucket=site_bucket, Key="data/metadata.json",
                      Body=json.dumps(metadata).encode(), ContentType="application/json",
                      CacheControl=cache_control)

        # rankings.json — current rankings
        s3.put_object(Bucket=site_bucket, Key="data/rankings.json",
                      Body=json.dumps(rankings).encode(), ContentType="application/json",
                      CacheControl=cache_control)

        # briefing.json — latest briefing
        s3.put_object(Bucket=site_bucket, Key="data/briefing.json",
                      Body=json.dumps(briefing).encode(), ContentType="application/json",
                      CacheControl=cache_control)

        # HTML site generation
        try:
            from src.site_generator.generator import SiteGenerator
            gen = SiteGenerator()
            enriched = _enrich_rankings_for_site(rankings, all_metrics)
            index_html = gen.generate_index(enriched, last_updated=now)
            rankings_html = gen.generate_rankings_page(rankings)
            briefing_html = gen.generate_briefing_page(briefing)

            s3.put_object(Bucket=site_bucket, Key="index.html",
                          Body=index_html.encode(), ContentType="text/html",
                          CacheControl=cache_control)
            s3.put_object(Bucket=site_bucket, Key="rankings.html",
                          Body=rankings_html.encode(), ContentType="text/html",
                          CacheControl=cache_control)
            s3.put_object(Bucket=site_bucket, Key="briefing.html",
                          Body=briefing_html.encode(), ContentType="text/html",
                          CacheControl=cache_control)
            strategy_html = gen.generate_strategy_page()
            s3.put_object(Bucket=site_bucket, Key="strategy.html",
                          Body=strategy_html.encode(), ContentType="text/html",
                          CacheControl=cache_control)
        except Exception as e:
            logger.warning(f"HTML site generation failed (non-critical): {e}")

        # Staking rankings
        try:
            staking_rankings = _generate_staking_rankings(all_metrics)
            s3.put_object(Bucket=site_bucket, Key="data/staking_rankings.json",
                          Body=json.dumps(staking_rankings).encode(),
                          ContentType="application/json",
                          CacheControl=cache_control)
        except Exception as e:
            logger.warning(f"Staking rankings generation failed (non-critical): {e}")

    except Exception as e:
        logger.warning(f"Failed to upload agent files to site bucket: {e}")

    # Invalidate CloudFront cache so new data is served immediately
    _invalidate_cloudfront()


def _invalidate_cloudfront() -> None:
    """Create a CloudFront invalidation for all site paths."""
    distribution_id = os.environ.get("CLOUDFRONT_DISTRIBUTION_ID", "")
    if not distribution_id:
        return
    try:
        cf = boto3.client("cloudfront", region_name=_config.region)
        cf.create_invalidation(
            DistributionId=distribution_id,
            InvalidationBatch={
                "Paths": {"Quantity": 1, "Items": ["/*"]},
                "CallerReference": datetime.now(timezone.utc).isoformat(),
            },
        )
    except Exception as e:
        logger.warning(f"CloudFront invalidation failed (non-critical): {e}")


def _maybe_invoke_strategizer(date: str, cycle_id: str) -> None:
    """Conditionally invoke Strategizer Lambda (Stage 3) after rankings update.

    Controlled by threshold 'strategy_auto_refresh' (default: False).
    Best-effort: failure does not affect Finalizer outcome.
    """
    if not _config.is_aws:
        return

    thresholds = _state_manager.get_thresholds()
    if not thresholds.get("strategy_auto_refresh", False):
        return

    strategizer_arn = os.environ.get("STRATEGIZER_ARN", "")
    if not strategizer_arn:
        return

    try:
        lambda_client = boto3.client("lambda", region_name=_config.region)
        lambda_client.invoke(
            FunctionName=strategizer_arn,
            InvocationType="Event",
            Payload=json.dumps({"date": date, "cycle_id": cycle_id,
                                "trigger": "finalizer"}).encode(),
        )
        logger.info("Strategizer invoked (async) after rankings update")
    except Exception as e:
        logger.warning(f"Failed to invoke Strategizer (best-effort): {e}")
