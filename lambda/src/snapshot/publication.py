"""Candidate-driven snapshot publication (crash-safe, deterministic)."""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import boto3
from botocore.exceptions import ClientError

from src.config import get_config as get_app_config
from src.snapshot import ids
from src.snapshot import validation as validation_mod
from src.snapshot.ledger import SnapshotLedger

logger = logging.getLogger("tao-pipeline")

PUBLICATION_FILE_NAMES = ("rankings.json", "staking_rankings.json", "briefing.json",
                          "metadata.json")
LLMS_TXT = (
    "# TAO Mining Intelligence\n"
    "> Bittensor subnet mining/validating metrics.\n"
    "> Data refreshes once per subnet per day. Rankings recomputed twice daily (06:00 + 18:00 UTC).\n\n"
    "## Endpoints\n"
    "- /data/rankings.json - Subnet rankings sorted by attractiveness\n"
    "- /data/briefing.json - Latest daily briefing and alerts\n"
    "- /data/metadata.json - Per-subnet freshness timestamps\n"
    "- /index.html - Human-readable dashboard\n"
    "- /rankings.html - Sortable rankings table\n"
    "- /briefing.html - Daily briefing page\n"
)
TERMINAL = {
    "PUBLISHED", "SUPERSEDED", "OBSERVED", "SHADOW_COMPLETE", "PARTIAL",
    "INVALID", "FAILED",
}


def _clients():
    app = get_app_config()
    data_bucket = app.storage.bucket_name
    site_bucket = os.environ.get("SITE_BUCKET_NAME", "")
    region = app.region
    return (app, boto3.client("s3", region_name=region), data_bucket, site_bucket)


def _get_bytes(s3, bucket: str, key: str) -> Optional[bytes]:
    try:
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def _get_json(s3, bucket: str, key: str) -> Optional[dict]:
    body = _get_bytes(s3, bucket, key)
    if body is None:
        return None
    return json.loads(body)


def _put(s3, bucket: str, key: str, body: bytes, content_type: str = "application/json"):
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type,
                  CacheControl="public, max-age=1800, s-maxage=1800")


def _iso_from_epoch(now) -> str:
    if isinstance(now, str):
        return now
    if isinstance(now, datetime):
        dt = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return datetime.fromtimestamp(float(now), tz=timezone.utc).isoformat()


def _snapshot_config():
    from src.snapshot import config as snapshot_config
    return snapshot_config.load_snapshot_config()


def _max_staleness_hours() -> float:
    return float(_snapshot_config().max_staleness_hours)


def _flow_history(snapshot: dict, ledger: SnapshotLedger, s3, data_bucket: str) -> dict:
    expected = sorted(int(n) for n in snapshot.get("expected_netuids") or [])
    snapshot_id = snapshot["snapshot_id"]
    cycle_date = snapshot["cycle_date"]
    parsed_date = datetime.strptime(cycle_date, "%Y-%m-%d")
    dates = [(parsed_date - timedelta(days=offset)).strftime("%Y-%m-%d")
             for offset in range(29, -1, -1)]
    netuids_out = {}
    for netuid in expected:
        levels = []
        sources = []
        omitted = []
        for date in dates:
            entry = None
            if date == cycle_date:
                key = ids.snapshot_raw_key("chain-data", snapshot_id, netuid)
                doc = _get_json(s3, data_bucket, key)
                level = ((doc or {}).get("data") or {}).get("subnet_tao_flow")
                if level is not None:
                    entry = {
                        "date": date, "source": "current_snapshot",
                        "snapshot_id": snapshot_id,
                        "block_number": snapshot.get("block_number"),
                        "path": key, "level_tao": float(level) / 1e9,
                    }
                else:
                    omitted.append({"date": date, "reason": "current_chain_data_missing"})
            else:
                day = ledger.get_day_map(date)
                if day and day.get("snapshot_id"):
                    prior = ledger.get_snapshot(day["snapshot_id"])
                    prior_id = day["snapshot_id"]
                    prior_state = (prior or {}).get("state")
                    if prior and prior_state in ("VALIDATED", "PUBLISHED"):
                        key = ids.snapshot_raw_key("chain-data", prior_id, netuid)
                        doc = _get_json(s3, data_bucket, key)
                        level = ((doc or {}).get("data") or {}).get("subnet_tao_flow")
                        if level is not None:
                            entry = {
                                "date": date, "source": "snapshot_day",
                                "snapshot_id": prior_id,
                                "block_number": (prior or {}).get("block_number"),
                                "path": key, "level_tao": float(level) / 1e9,
                            }
                        else:
                            omitted.append({"date": date, "snapshot_id": prior_id,
                                            "reason": "prior_chain_data_missing"})
                    else:
                        omitted.append({"date": date, "snapshot_id": prior_id,
                                        "reason": f"prior_snapshot_{str(prior_state).lower()}"})
                else:
                    legacy_key = f"raw/chain-data/{date}/{netuid}.json"
                    doc = _get_json(s3, data_bucket, legacy_key)
                    level = ((doc or {}).get("data") or {}).get("subnet_tao_flow")
                    if level is not None:
                        entry = {
                            "date": date, "source": "legacy_pre_cutover_baseline",
                            "path": legacy_key, "level_tao": float(level) / 1e9,
                            "note": "labelled pre-cutover baseline; block unknown",
                        }
                    else:
                        omitted.append({"date": date, "reason": "missing_day_map"})
            if entry is not None:
                levels.append(entry["level_tao"])
                sources.append(entry)
        if len(levels) >= 2:
            from src.processor.metrics import MetricsEngine
            ema = MetricsEngine.compute_net_tao_flow(levels)["ema_flow"]
        else:
            ema = 0.0
        netuids_out[str(netuid)] = {
            "dates": dates,
            "levels_tao": levels,
            "ema_tao_flow": ema,
            "sources": sources,
            "omitted": omitted,
        }
    return {
        "window_days": 30,
        "cycle_date": cycle_date,
        "netuids": netuids_out,
    }


def _price_history(snapshot: dict, s3, data_bucket: str, app) -> dict:
    expected = sorted(int(n) for n in snapshot.get("expected_netuids") or [])
    clock = snapshot.get("publication_started_at")
    clock_dt = datetime.fromisoformat(clock)
    since_dt = clock_dt - timedelta(days=7)
    since_iso = since_dt.isoformat()
    try:
        from src.state.state_manager import StateManager
        state_manager = StateManager(app)
    except Exception:
        state_manager = None
    from src.processor.metrics import MetricsEngine
    netuids_out = {}
    for netuid in expected:
        rows = []
        if state_manager is not None:
            try:
                rows = state_manager.query_market_history(netuid, since_iso)
            except Exception:
                rows = []
        observations = []
        for row in rows or []:
            try:
                ts = row.get("SK") or row.get("timestamp") or row.get("collected_at")
                ts_dt = datetime.fromisoformat(str(ts))
                if ts_dt.tzinfo is None:
                    ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                if ts_dt < since_dt or ts_dt > clock_dt:
                    continue
                observations.append({
                    "timestamp": str(ts),
                    "alpha_price": float(row.get("alpha_price")),
                })
            except Exception:
                continue
        observations.sort(key=lambda x: x["timestamp"])
        if len(observations) >= 2:
            trend = MetricsEngine.compute_price_trend(
                [o["alpha_price"] for o in observations])
        else:
            trend = {"price_trend_7d": 0.0, "price_volatility_7d": 0.0,
                     "trend_direction": "stable"}
        netuids_out[str(netuid)] = {
            "observations": observations,
            "price_trend_7d": trend.get("price_trend_7d", 0.0),
            "price_volatility_7d": trend.get("price_volatility_7d", 0.0),
            "trend_direction": trend.get("trend_direction", "stable"),
        }
    return {
        "window_start": since_iso,
        "window_end": clock,
        "window_days": 7,
        "netuids": netuids_out,
    }


def _previous_active_netuids(snapshot: dict, ledger: SnapshotLedger) -> list[int]:
    previous_id = snapshot.get("previous_snapshot_id")
    if not previous_id:
        try:
            day = ledger.get_day_map(
                (datetime.strptime(snapshot["cycle_date"], "%Y-%m-%d")
                 - timedelta(days=1)).strftime("%Y-%m-%d"))
            if day:
                previous_id = day.get("snapshot_id")
        except Exception:
            previous_id = None
    if previous_id:
        prior = ledger.get_snapshot(previous_id)
        if prior:
            return sorted(int(n) for n in prior.get("expected_netuids") or [])
    return []


def capture_publication_inputs(snapshot: dict, ledger: Optional[SnapshotLedger] = None,
                               now=None, **kwargs) -> dict:
    app, s3, data_bucket, _site = _clients()
    ledger = ledger or SnapshotLedger(app)
    flow_history = _flow_history(snapshot, ledger, s3, data_bucket)
    price_history = _price_history(snapshot, s3, data_bucket, app)
    active = sorted(int(n) for n in snapshot.get("expected_netuids") or [])
    previous_active = _previous_active_netuids(snapshot, ledger)
    return validation_mod.build_publication_inputs(
        snapshot, flow_history, price_history, active, previous_active)


def build_publication(snapshot: dict, inputs: dict, derived_docs: dict[int, dict],
                      max_staleness_hours: float = 26.0) -> dict:
    from src.finalizer import handler as finalizer_handler
    flow_history = (inputs.get("flow_history") or {}).get("netuids") or {}
    price_history = (inputs.get("price_history") or {}).get("netuids") or {}
    flow_emas = {int(k): v.get("ema_tao_flow", 0.0) for k, v in flow_history.items()}
    price_trends = {
        int(k): {
            "price_trend_7d": v.get("price_trend_7d", 0.0),
            "price_volatility_7d": v.get("price_volatility_7d", 0.0),
            "trend_direction": v.get("trend_direction", "stable"),
        } for k, v in price_history.items()
    }
    rankings = finalizer_handler._generate_rankings(derived_docs, flow_emas, price_trends)
    staking = finalizer_handler._generate_staking_rankings(derived_docs)
    clock = inputs.get("publication_clock") or snapshot.get("publication_started_at")
    cycle_date = snapshot.get("cycle_date")
    active = sorted(int(n) for n in inputs.get("active_netuids") or [])
    previous_active = set(int(n) for n in inputs.get("previous_active_netuids") or [])
    new_subnets = [n for n in active if n not in previous_active]
    from src.thresholds import DEFAULT_THRESHOLDS
    alerts = []
    threshold = DEFAULT_THRESHOLDS["briefing_emission_change_pct"]
    for netuid in sorted(derived_docs):
        emission = (derived_docs[netuid].get("data") or {}).get("emission_trend") or {}
        change = emission.get("change_percent", 0.0)
        try:
            change = float(change)
        except (TypeError, ValueError):
            change = 0.0
        if abs(change) > threshold:
            alerts.append({
                "netuid": netuid,
                "alert_type": "emission_change",
                "severity": "warning" if abs(change) > 0.25 else "info",
                "message": f"Subnet {netuid} emission changed {change*100:.1f}% day-over-day",
                "metric_value": change,
            })
    for netuid in new_subnets:
        alerts.append({
            "netuid": netuid,
            "alert_type": "new_subnet",
            "severity": "info",
            "message": f"New subnet {netuid} detected",
        })
    briefing = {
        "date": cycle_date,
        "cycle_id": snapshot.get("snapshot_id"),
        "generated_at": clock,
        "summary": (f"Daily briefing for {cycle_date}: {len(derived_docs)} subnets processed, "
                    f"{len(alerts)} alerts, {len(new_subnets)} new subnets."),
        "alerts": alerts,
        "new_subnets": new_subnets,
        "removed_subnets": [],
        "subnets_processed": len(derived_docs),
        "subnets_failed": max(0, len(active) - len(derived_docs)),
    }
    subnets = {}
    for netuid, doc in derived_docs.items():
        meta = doc.get("metadata") or {}
        subnets[str(netuid)] = {
            "processed_at": meta.get("processed_at", meta.get("computation_timestamp", "")),
            "source_block": meta.get("source_block_number", 0),
        }
    block_timestamp = snapshot.get("block_timestamp")
    age = validation_mod.age_hours(block_timestamp, clock) if block_timestamp and clock else 0.0
    stale = validation_mod.compute_staleness(block_timestamp, clock, max_staleness_hours)         if block_timestamp and clock else False
    metadata = {
        "generated_at": clock,
        "checked_at": clock,
        "snapshot_id": snapshot.get("snapshot_id"),
        "cycle_key": snapshot.get("cycle_key"),
        "block_number": snapshot.get("block_number"),
        "block_hash": snapshot.get("block_hash"),
        "block_timestamp": block_timestamp,
        "data_age_hours": age,
        "max_staleness_hours": max_staleness_hours,
        "is_stale": stale,
        "subnets_count": len(derived_docs),
        "subnets": subnets,
    }
    files = {
        "rankings.json": validation_mod.canonical_bytes(rankings),
        "staking_rankings.json": validation_mod.canonical_bytes(staking),
        "briefing.json": validation_mod.canonical_bytes(briefing),
        "metadata.json": validation_mod.canonical_bytes(metadata),
    }
    return {
        "files": files,
        "payloads": {
            "rankings": rankings, "staking_rankings": staking,
            "briefing": briefing, "metadata": metadata,
        },
    }


def publication_sha_for(snapshot_id: str, block_hash: str, files: dict) -> str:
    payload = {
        "snapshot_id": snapshot_id,
        "block_hash": block_hash,
        "files": {name: ids.sha256_hex(body) for name, body in sorted(files.items())},
    }
    return ids.sha256_hex(validation_mod.canonical_bytes(payload))


def verify_derived_shas(snapshot: dict, manifest: dict, s3, data_bucket: str):
    """Return (findings, derived_docs)."""
    findings = []
    docs = {}
    expected = sorted(int(n) for n in snapshot.get("expected_netuids") or [])
    results = {int(r.get("netuid")): r for r in manifest.get("results") or []}
    for netuid in expected:
        key = ids.derived_key(snapshot["snapshot_id"], netuid)
        body = _get_bytes(s3, data_bucket, key)
        entry = results.get(netuid) or {}
        expected_sha = entry.get("derived_sha256")
        if body is None:
            findings.append({"code": "result_missing", "netuid": netuid,
                             "message": f"derived object missing for {netuid}"})
            continue
        sha = ids.sha256_hex(body)
        if expected_sha and sha != expected_sha:
            findings.append({"code": "result_sha_mismatch", "netuid": netuid,
                             "message": f"derived sha changed after validation for {netuid}"})
            continue
        try:
            docs[netuid] = json.loads(body)
        except Exception:
            findings.append({"code": "result_invalid_json", "netuid": netuid,
                             "message": f"derived object unreadable for {netuid}"})
    return findings, docs


def _clear_and_restore_candidate(ledger: SnapshotLedger, snapshot: dict):
    ledger.clear_candidate_if(snapshot["snapshot_id"])
    bad_cycle = snapshot.get("cycle_key", "")
    best = None
    for entry in ledger.index_entries():
        cycle = entry.get("cycle_key", "")
        if cycle >= bad_cycle:
            continue
        candidate_snapshot = ledger.get_snapshot(entry.get("snapshot_id"))
        if candidate_snapshot and candidate_snapshot.get("state") == "VALIDATED":
            if best is None or cycle > best.get("cycle_key", ""):
                best = candidate_snapshot
    if best is not None:
        ledger.promote_candidate(best["snapshot_id"])
    return best


def recover_invalid_candidate(ledger: SnapshotLedger, snapshot: dict):
    return _clear_and_restore_candidate(ledger, snapshot)


def _mark_invalid(ledger: SnapshotLedger, snapshot: dict, token: str, findings: list):
    ok = ledger.transition(
        snapshot["snapshot_id"], from_states=["PUBLISHING"], to_state="INVALID",
        token=token,
        set_fields={
            "validation_status": "failed",
            "validation_findings_count": len(findings),
            "error_code": (findings[0].get("code") if findings else "publication_invalid"),
        },
    )
    _clear_and_restore_candidate(ledger, snapshot)
    return ok


def write_snapshot_status(app, ledger: SnapshotLedger, snapshot: dict,
                          manifest: Optional[dict] = None, clock: Optional[str] = None,
                          max_hours: Optional[float] = None, published: bool = False,
                          latest_attempt: Optional[dict] = None, s3=None,
                          site_bucket: Optional[str] = None) -> None:
    if s3 is None or site_bucket is None:
        app2, s3, _data, site_bucket = _clients()
        app = app or app2
    if max_hours is None:
        max_hours = _max_staleness_hours()
    clock = clock or _iso_from_epoch(datetime.now(timezone.utc).timestamp())
    manifest = manifest or {}
    missing = list((manifest.get("notes") or {}).get("missing") or [])
    if published:
        current = {
            "snapshot_id": snapshot.get("snapshot_id"),
            "cycle_key": snapshot.get("cycle_key"),
            "block_number": snapshot.get("block_number"),
            "block_hash": snapshot.get("block_hash"),
            "block_timestamp": snapshot.get("block_timestamp"),
            "published_at": clock,
            "data_age_hours": validation_mod.age_hours(
                snapshot.get("block_timestamp"), clock),
            "is_stale": validation_mod.compute_staleness(
                snapshot.get("block_timestamp"), clock, max_hours),
            "validation_status": snapshot.get("validation_status"),
        }
    else:
        pointer = ledger.get_pointer()
        current = {}
        if pointer:
            current_snapshot = ledger.get_snapshot(pointer.get("snapshot_id")) or {}
            block_timestamp = current_snapshot.get("block_timestamp")
            current = {
                "snapshot_id": pointer.get("snapshot_id"),
                "cycle_key": pointer.get("cycle_key"),
                "block_number": pointer.get("block_number"),
                "block_hash": pointer.get("block_hash"),
                "block_timestamp": block_timestamp,
                "published_at": pointer.get("published_at"),
                "data_age_hours": validation_mod.age_hours(block_timestamp, clock),
                "is_stale": validation_mod.compute_staleness(
                    block_timestamp, clock, max_hours),
                "validation_status": current_snapshot.get("validation_status"),
            }
    attempt = latest_attempt
    if attempt is None:
        attempt = ledger.get_latest_attempt()
    if attempt is None or attempt.get("snapshot_id") == snapshot.get("snapshot_id"):
        attempt = {
            "snapshot_id": snapshot.get("snapshot_id"),
            "cycle_key": snapshot.get("cycle_key"),
            "state": snapshot.get("state"),
            "attempt_kind": snapshot.get("kind"),
            "expected": snapshot.get("expected_count"),
            "succeeded": snapshot.get("succeeded_count"),
            "missing": missing,
            "sealed_at": snapshot.get("sealed_at"),
            "validation_findings_count": snapshot.get("validation_findings_count", 0),
        }
        try:
            ledger.set_latest_attempt(attempt)
        except Exception:
            pass
    status = {
        "schema_version": "snapshot-status/1.0.0",
        "checked_at": clock,
        "current": current,
        "latest_attempt": attempt,
    }
    _put(s3, site_bucket, "data/snapshot_status.json",
         validation_mod.canonical_bytes(status))


def _write_site_html(s3, app, site_bucket: str, snapshot: dict,
                     derived_docs: dict[int, dict], payloads: dict,
                     clock: str) -> None:
    cache = "public, max-age=1800, s-maxage=1800"
    try:
        from src.site_generator.generator import SiteGenerator
        gen = SiteGenerator()
        enriched = []
        profiles = {}
        try:
            from src.state.state_manager import StateManager
            profiles = StateManager(app).scan_basic_profiles()
        except Exception:
            profiles = {}
        taoflow_map = {
            netuid: ((doc.get("data") or {}).get("taoflow_health") or {}).get("status", "")
            for netuid, doc in derived_docs.items()
        }
        for row in payloads["rankings"]:
            entry = dict(row)
            profile = profiles.get(row.get("netuid"), {})
            entry["name"] = profile.get("name", "")
            entry["category"] = profile.get("category", "")
            entry["mining_style"] = profile.get("mining_style", "")
            entry["taoflow_status"] = taoflow_map.get(row.get("netuid"), "")
            enriched.append(entry)
        pages = {
            "index.html": gen.generate_index(enriched, last_updated=clock),
            "rankings.html": gen.generate_rankings_page(payloads["rankings"]),
            "briefing.html": gen.generate_briefing_page(payloads["briefing"]),
            "strategy.html": gen.generate_strategy_page(),
        }
        for name, html in pages.items():
            s3.put_object(Bucket=site_bucket, Key=name, Body=html.encode(),
                          ContentType="text/html", CacheControl=cache)
    except Exception as exc:
        logger.warning("Snapshot HTML site generation failed: %s", exc)


def _invalidate_cloudfront(app, snapshot_id: str, clock: str) -> None:
    distribution_id = os.environ.get("CLOUDFRONT_DISTRIBUTION_ID", "")
    if not distribution_id:
        return
    try:
        boto3.client("cloudfront", region_name=app.region).create_invalidation(
            DistributionId=distribution_id,
            InvalidationBatch={
                "Paths": {"Quantity": 1, "Items": ["/*"]},
                "CallerReference": f"snapshot-{snapshot_id}-{clock}",
            },
        )
    except Exception as exc:
        logger.warning("Snapshot CloudFront invalidation failed: %s", exc)


def _heal_stable_from_pointer(app, ledger: SnapshotLedger, s3, data_bucket: str,
                              site_bucket: str, now_epoch) -> None:
    try:
        pointer = ledger.get_pointer()
        if not pointer or not pointer.get("snapshot_id"):
            return
        winner_id = pointer["snapshot_id"]
        root = ids.publication_root(winner_id)
        bodies = {}
        for name in PUBLICATION_FILE_NAMES:
            body = _get_bytes(s3, data_bucket, f"{root}/{name}")
            if body is not None:
                bodies[name] = body
        if len(bodies) == len(PUBLICATION_FILE_NAMES):
            cache = "public, max-age=1800, s-maxage=1800"
            for name in ("rankings.json", "staking_rankings.json", "briefing.json"):
                s3.put_object(Bucket=site_bucket, Key=f"data/{name}", Body=bodies[name],
                              ContentType="application/json", CacheControl=cache)
            s3.put_object(Bucket=site_bucket, Key="data/metadata.json",
                          Body=bodies["metadata.json"], ContentType="application/json",
                          CacheControl=cache)
        winner = ledger.get_snapshot(winner_id) or {}
        if len(bodies) == len(PUBLICATION_FILE_NAMES):
            payloads = {
                "rankings": json.loads(bodies["rankings.json"]),
                "staking_rankings": json.loads(bodies["staking_rankings.json"]),
                "briefing": json.loads(bodies["briefing.json"]),
                "metadata": json.loads(bodies["metadata.json"]),
            }
            derived_docs = {}
            for netuid in sorted(int(n) for n in winner.get("expected_netuids") or []):
                body = _get_bytes(s3, data_bucket, ids.derived_key(winner_id, netuid))
                if body is not None:
                    try:
                        derived_docs[netuid] = json.loads(body)
                    except Exception:
                        pass
            clock = payloads["metadata"].get("checked_at") or _iso_from_epoch(now_epoch)
            _write_site_html(s3, app, site_bucket, winner, derived_docs, payloads, clock)
            try:
                s3.put_object(Bucket=site_bucket, Key="llms.txt",
                              Body=LLMS_TXT.encode(), ContentType="text/plain",
                              CacheControl=cache)
            except Exception:
                pass
            _write_compat_views(s3, data_bucket, winner, bodies, payloads, derived_docs)
        winner_attempt = {
            "snapshot_id": winner.get("snapshot_id"),
            "cycle_key": winner.get("cycle_key"),
            "state": winner.get("state"),
            "attempt_kind": winner.get("kind"),
            "expected": winner.get("expected_count"),
            "succeeded": winner.get("succeeded_count"),
            "missing": [],
            "sealed_at": winner.get("sealed_at"),
            "validation_findings_count": winner.get(
                "validation_findings_count", 0),
        }
        write_snapshot_status(
            app, ledger, winner, latest_attempt=winner_attempt,
            clock=_iso_from_epoch(now_epoch), published=True, s3=s3,
            site_bucket=site_bucket)
    except Exception as exc:
        logger.warning("Stable view heal after supersede failed: %s", exc)


def _write_compat_views(s3, data_bucket: str, snapshot: dict, files: dict,
                        payloads: dict, derived_docs: dict[int, dict]):
    date = snapshot.get("cycle_date")
    snapshot_id = snapshot["snapshot_id"]
    for netuid in sorted(derived_docs):
        body = _get_bytes(s3, data_bucket, ids.derived_key(snapshot_id, netuid))
        if body is not None:
            _put(s3, data_bucket, f"derived/metrics/{date}/{netuid}.json", body)
    for family in ids.WORK_FAMILIES:
        for netuid in sorted(derived_docs):
            key = ids.snapshot_raw_key(family, snapshot_id, netuid)
            body = _get_bytes(s3, data_bucket, key)
            if body is not None:
                _put(s3, data_bucket, f"raw/{family}/{date}/{netuid}.json", body)
    _put(s3, data_bucket, f"derived/rankings/{date}.json", files["rankings.json"])
    _put(s3, data_bucket, f"derived/briefings/{date}.json", files["briefing.json"])


def publish_snapshot(snapshot_id: str, now=None, rpc=None, **kwargs):
    app, s3, data_bucket, site_bucket = _clients()
    ledger = SnapshotLedger(app)
    snapshot = ledger.get_snapshot(snapshot_id)
    if not snapshot:
        return {"status": "no_change", "reason": "snapshot_missing"}
    state = snapshot.get("state")
    if state in TERMINAL or state not in ("VALIDATED", "PUBLISHING"):
        return {"status": "no_change", "reason": f"state_{str(state).lower()}"}
    now_epoch = now if now is not None else datetime.now(timezone.utc).timestamp()
    token = str(uuid.uuid4())
    if not ledger.claim_publish(snapshot_id, token, "finalizer", now_epoch, 120):
        return {"status": "no_change", "reason": "publication_lease_held"}
    snapshot = ledger.get_snapshot(snapshot_id)
    max_hours = _max_staleness_hours()

    manifest_body = _get_bytes(s3, data_bucket, ids.manifest_key(snapshot_id))
    if manifest_body is None:
        findings = [{"code": "manifest_missing", "netuid": None,
                     "message": "manifest missing before publication"}]
        _mark_invalid(ledger, snapshot, token, findings)
        return {"status": "invalid", "reason": "manifest_missing"}
    if snapshot.get("manifest_sha256") and \
            ids.sha256_hex(manifest_body) != snapshot.get("manifest_sha256"):
        findings = [{"code": "manifest_sha_mismatch", "netuid": None,
                     "message": "manifest sha does not match snapshot"}]
        _mark_invalid(ledger, snapshot, token, findings)
        return {"status": "invalid", "reason": "manifest_sha_mismatch"}
    try:
        manifest = json.loads(manifest_body)
    except Exception:
        findings = [{"code": "manifest_invalid", "netuid": None,
                     "message": "manifest unreadable"}]
        _mark_invalid(ledger, snapshot, token, findings)
        return {"status": "invalid", "reason": "manifest_invalid"}
    if manifest.get("counts", {}).get("expected") != snapshot.get("expected_count") or \
            [int(r["netuid"]) for r in manifest.get("results", [])] != \
            sorted(int(n) for n in snapshot.get("expected_netuids") or []):
        findings = [{"code": "manifest_count_mismatch", "netuid": None,
                     "message": "manifest results/counts do not match expected"}]
        _mark_invalid(ledger, snapshot, token, findings)
        return {"status": "invalid", "reason": "manifest_count_mismatch"}

    findings, derived_docs = verify_derived_shas(snapshot, manifest, s3, data_bucket)
    if findings:
        _mark_invalid(ledger, snapshot, token, findings)
        return {"status": "invalid", "reason": findings[0]["code"]}

    # Publication inputs: freeze once and reuse byte-for-byte.
    inputs_key = ids.publication_inputs_key(snapshot_id)
    inputs_bytes = None
    inputs = None
    stored_sha = snapshot.get("publication_inputs_sha256")
    if stored_sha:
        inputs_bytes = _get_bytes(s3, data_bucket, inputs_key)
        if inputs_bytes is None:
            # DESIGN 6.3: rebuild deterministically from the frozen snapshots
            # and publication clock, then verify the stored sha.
            try:
                rebuilt = capture_publication_inputs(snapshot, ledger=ledger,
                                                     now=now_epoch)
                rebuilt_bytes = validation_mod.canonical_bytes(rebuilt)
                if ids.sha256_hex(rebuilt_bytes) != stored_sha:
                    raise ValueError("rebuilt inputs sha mismatch")
                inputs_bytes = rebuilt_bytes
                _put(s3, data_bucket, inputs_key, inputs_bytes)
            except Exception:
                findings = [{"code": "publication_inputs_sha_mismatch", "netuid": None,
                             "message": "publication inputs missing and rebuild does not match sha"}]
                _mark_invalid(ledger, snapshot, token, findings)
                return {"status": "invalid", "reason": "publication_inputs_sha_mismatch"}
        elif ids.sha256_hex(inputs_bytes) != stored_sha:
            findings = [{"code": "publication_inputs_sha_mismatch", "netuid": None,
                         "message": "stored publication inputs do not match their sha"}]
            _mark_invalid(ledger, snapshot, token, findings)
            return {"status": "invalid", "reason": "publication_inputs_sha_mismatch"}
        inputs = json.loads(inputs_bytes)
    else:
        inputs = capture_publication_inputs(snapshot, ledger=ledger, now=now_epoch)
        inputs_bytes = validation_mod.canonical_bytes(inputs)
        input_sha = ids.sha256_hex(inputs_bytes)
        _put(s3, data_bucket, inputs_key, inputs_bytes)
        ledger.set_publication_inputs(snapshot_id, inputs_key, input_sha)
        snapshot["publication_inputs_key"] = inputs_key
        snapshot["publication_inputs_sha256"] = input_sha

    built = build_publication(snapshot, inputs, derived_docs, max_hours)
    files = built["files"]
    payloads = built["payloads"]
    if len(payloads["rankings"]) != int(snapshot.get("expected_count", 0) or 0):
        findings = [{"code": "ranking_rows_mismatch", "netuid": None,
                     "message": (f"publication rankings {len(payloads['rankings'])} != "
                                 f"expected {snapshot.get('expected_count')}")}]
        _mark_invalid(ledger, snapshot, token, findings)
        return {"status": "invalid", "reason": "ranking_rows_mismatch"}
    publication_sha = publication_sha_for(snapshot_id, snapshot.get("block_hash"), files)
    publication_clock = inputs.get("publication_clock")

    pointer = ledger.get_pointer()
    pointer_matches = bool(pointer and pointer.get("snapshot_id") == snapshot_id)
    if not pointer_matches:
        publication_root = ids.publication_root(snapshot_id)
        for name in PUBLICATION_FILE_NAMES:
            _put(s3, data_bucket, f"{publication_root}/{name}", files[name])
        ledger.put_publication(snapshot_id, {
            "snapshot_id": snapshot_id,
            "publication_id": f"pub-{snapshot_id}",
            "publication_started_at": publication_clock,
            "published_at": publication_clock,
            "publication_sha256": publication_sha,
            "block_number": snapshot.get("block_number"),
            "block_hash": snapshot.get("block_hash"),
            "inputs_sha256": snapshot.get("publication_inputs_sha256"),
            "files": {name: ids.sha256_hex(body) for name, body in sorted(files.items())},
            "counts": {
                "expected": len(derived_docs),
                "rankings": len(payloads["rankings"]),
                "staking_rankings": len(payloads["staking_rankings"]),
            },
        })
        if not ledger.flip_pointer(snapshot_id, now=now_epoch,
                                   publication_sha256=publication_sha):
            ledger.transition(
                snapshot_id, from_states=["PUBLISHING"], to_state="SUPERSEDED",
                token=token,
                set_fields={"superseded_at": _iso_from_epoch(now_epoch),
                            "superseded_by": "newer_published_pointer"},
            )
            return {"status": "superseded"}
    else:
        if not publication_sha:
            publication_sha = pointer.get("publication_sha256")

    # A newer publication may have advanced CURRENT while this publisher was
    # building/uploading. Never overwrite its stable views.
    pointer = ledger.get_pointer()
    if not pointer or pointer.get("snapshot_id") != snapshot_id:
        ledger.transition(
            snapshot_id, from_states=["PUBLISHING"], to_state="SUPERSEDED",
            token=token,
            set_fields={"superseded_at": _iso_from_epoch(now_epoch),
                        "superseded_by": (pointer or {}).get("snapshot_id")},
        )
        return {"status": "superseded"}

    # ALWAYS rewrite stable views (metadata.json last among stable JSON files).
    cache = "public, max-age=1800, s-maxage=1800"
    _put(s3, site_bucket, "data/rankings.json", files["rankings.json"])
    s3.put_object(Bucket=site_bucket, Key="data/staking_rankings.json",
                  Body=files["staking_rankings.json"], ContentType="application/json",
                  CacheControl=cache)
    s3.put_object(Bucket=site_bucket, Key="data/briefing.json",
                  Body=files["briefing.json"], ContentType="application/json",
                  CacheControl=cache)
    s3.put_object(Bucket=site_bucket, Key="data/metadata.json",
                  Body=files["metadata.json"], ContentType="application/json",
                  CacheControl=cache)
    write_snapshot_status(
        app, ledger, snapshot, manifest=manifest, clock=publication_clock,
        max_hours=max_hours, published=True, s3=s3, site_bucket=site_bucket)

    _write_site_html(s3, app, site_bucket, snapshot, derived_docs, payloads,
                     publication_clock)

    # llms.txt (full legacy text; no site snapshot mirror).
    try:
        s3.put_object(Bucket=site_bucket, Key="llms.txt", Body=LLMS_TXT.encode(),
                      ContentType="text/plain", CacheControl=cache)
    except Exception as exc:
        logger.warning("llms.txt upload failed: %s", exc)

    _write_compat_views(s3, data_bucket, snapshot, files, payloads, derived_docs)

    # RANKING|LATEST via the existing size guard (best effort).
    try:
        from src.state.state_manager import StateManager
        StateManager(app).store_ranking(snapshot.get("cycle_date"), payloads["rankings"])
    except Exception as exc:
        logger.warning("RANKING|LATEST store failed: %s", exc)

    published = ledger.transition(
        snapshot_id, from_states=["PUBLISHING"], to_state="PUBLISHED",
        token=token,
        set_fields={
            "published_at": publication_clock,
            "publication_sha256": publication_sha,
            "publication_inputs_sha256": snapshot.get("publication_inputs_sha256"),
        },
        pointer_guard_snapshot_id=snapshot_id,
    )
    if not published:
        ledger.transition(
            snapshot_id, from_states=["PUBLISHING"], to_state="SUPERSEDED",
            token=token,
            set_fields={"superseded_at": _iso_from_epoch(now_epoch),
                        "superseded_by": "newer_published_pointer"},
        )
        _heal_stable_from_pointer(app, ledger, s3, data_bucket, site_bucket, now_epoch)
        return {"status": "superseded"}
    updated = ledger.get_snapshot(snapshot_id) or snapshot
    try:
        write_snapshot_status(
            app, ledger, updated, manifest=manifest, clock=publication_clock,
            max_hours=max_hours, published=True, s3=s3, site_bucket=site_bucket)
    except Exception as exc:
        logger.warning("Post-publication status update failed: %s", exc)
    _invalidate_cloudfront(app, snapshot_id, publication_clock)
    return {"status": "complete", "snapshot_id": snapshot_id,
            "publication_sha256": publication_sha}
