"""Shadow cohort comparison and shadow publication dry run."""

from __future__ import annotations

import json
import logging

import boto3

from src.config import get_config as get_app_config
from src.snapshot import ids
from src.snapshot.ledger import SnapshotLedger

logger = logging.getLogger("tao-pipeline")


def _s3(app):
    return boto3.client("s3", region_name=app.region)


def _get_json(s3, bucket, key):
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    except Exception:
        return None


def _cohort(snapshot: dict) -> list[int]:
    return sorted(int(n) for n in snapshot.get("expected_netuids") or [])


def _shadow_snapshot_clock(snapshot: dict) -> dict:
    copy = dict(snapshot)
    copy["publication_started_at"] = (
        snapshot.get("publication_started_at") or snapshot.get("sealed_at")
        or snapshot.get("created_at"))
    return copy


def _ranking_comparison(snapshot, ledger, derived_docs, legacy_docs):
    try:
        from src.snapshot import publication as publication_mod
        clock_snapshot = _shadow_snapshot_clock(snapshot)
        inputs = publication_mod.capture_publication_inputs(
            clock_snapshot, ledger=ledger, now=None)
        flow_history = (inputs.get("flow_history") or {}).get("netuids") or {}
        price_history = (inputs.get("price_history") or {}).get("netuids") or {}
        flow_emas = {int(k): v.get("ema_tao_flow", 0.0)
                     for k, v in flow_history.items()}
        trends = {int(k): {
            "price_trend_7d": v.get("price_trend_7d", 0.0),
            "price_volatility_7d": v.get("price_volatility_7d", 0.0),
            "trend_direction": v.get("trend_direction", "stable"),
        } for k, v in price_history.items()}
        from src.finalizer import handler as finalizer_handler
        snap_rankings = finalizer_handler._generate_rankings(
            derived_docs, flow_emas, trends)
        legacy_rankings = finalizer_handler._generate_rankings(
            legacy_docs, flow_emas, trends)
        snap_by_id = {r.get("netuid"): r for r in snap_rankings}
        legacy_by_id = {r.get("netuid"): r for r in legacy_rankings}
        common = sorted(set(snap_by_id) & set(legacy_by_id))
        return {
            "snapshot_row_count": len(snap_rankings),
            "legacy_row_count": len(legacy_rankings),
            "row_count_delta": len(snap_rankings) - len(legacy_rankings),
            "key_parity": all(set(snap_by_id[n]) == set(legacy_by_id[n])
                              for n in common),
            "score_deltas": {
                str(n): float(snap_by_id[n].get("attractiveness_score", 0.0))
                - float(legacy_by_id[n].get("attractiveness_score", 0.0))
                for n in common
            },
        }
    except Exception as exc:
        return {"error": str(exc)}


def run_comparison(snapshot_id: str, now=None, **kwargs):
    app = get_app_config()
    ledger = SnapshotLedger(app)
    snapshot = ledger.get_snapshot(snapshot_id)
    if not snapshot:
        return {"status": "missing_snapshot", "snapshot_id": snapshot_id}
    s3 = _s3(app)
    data_bucket = app.storage.bucket_name
    cohort = _cohort(snapshot)
    date = snapshot.get("cycle_date")
    baseline = {}
    missing = []
    for netuid in cohort:
        legacy = _get_json(s3, data_bucket, f"derived/metrics/{date}/{netuid}.json")
        if legacy is None:
            missing.append(netuid)
        else:
            baseline[netuid] = legacy
    if missing:
        return {"status": "baseline_waiting", "baseline": "waiting",
                "snapshot_id": snapshot_id, "missing_baseline_netuids": missing}
    entries = []
    derived_docs = {}
    legacy_docs = {}
    for netuid in cohort:
        snap_doc = _get_json(s3, data_bucket, ids.derived_key(snapshot_id, netuid))
        legacy = baseline[netuid]
        if snap_doc is None:
            entries.append({"netuid": netuid, "present": False,
                            "field_set_parity": False})
            continue
        snap_data = snap_doc.get("data") or {}
        legacy_data = legacy.get("data") or {}
        field_parity = set(snap_data) == set(legacy_data)
        type_parity = all(
            type(snap_data.get(k)) is type(legacy_data.get(k))
            or (isinstance(snap_data.get(k), (int, float))
                and isinstance(legacy_data.get(k), (int, float)))
            for k in set(snap_data) & set(legacy_data))
        deltas = {}
        for key in sorted(set(snap_data) & set(legacy_data)):
            a, b = snap_data.get(key), legacy_data.get(key)
            if isinstance(a, (int, float)) and isinstance(b, (int, float)) \
                    and not isinstance(a, bool) and not isinstance(b, bool):
                deltas[key] = float(a) - float(b)
        entries.append({
            "netuid": netuid, "present": True,
            "field_set_parity": field_parity,
            "type_parity": type_parity,
            "field_set_delta": sorted(set(snap_data) ^ set(legacy_data)),
            "numeric_deltas": deltas,
            "ranking_key_sets": sorted(set(snap_doc.get("data", {}))),
        })
        derived_docs[netuid] = snap_doc
        legacy_docs[netuid] = legacy
    comparison = {
        "snapshot_id": snapshot_id,
        "cycle_date": date,
        "baseline_status": "ready",
        "cohort": cohort,
        "comparison": entries,
        "field_set_parity": all(e.get("field_set_parity") for e in entries),
        "type_parity": all(e.get("type_parity", True) for e in entries),
        "ranking_comparison": _ranking_comparison(
            snapshot, ledger, derived_docs, legacy_docs) if derived_docs else {},
    }
    s3.put_object(Bucket=data_bucket, Key=ids.shadow_comparison_key(snapshot_id),
                  Body=json.dumps(comparison, sort_keys=True,
                                  separators=(",", ":")).encode(),
                  ContentType="application/json")
    return {"status": "complete", "snapshot_id": snapshot_id,
            "baseline": "ready", "comparison": comparison}


def run_publication_dry_run(snapshot_id: str, now=None, **kwargs):
    app = get_app_config()
    ledger = SnapshotLedger(app)
    snapshot = ledger.get_snapshot(snapshot_id)
    if not snapshot:
        return {"status": "missing_snapshot"}
    s3 = _s3(app)
    data_bucket = app.storage.bucket_name
    cohort = _cohort(snapshot)
    derived_docs = {}
    for netuid in cohort:
        doc = _get_json(s3, data_bucket, ids.derived_key(snapshot_id, netuid))
        if doc is not None:
            derived_docs[netuid] = doc
    from src.snapshot import publication as publication_mod
    clock_snapshot = _shadow_snapshot_clock(snapshot)
    inputs = publication_mod.capture_publication_inputs(
        clock_snapshot, ledger=ledger, now=None)
    cfg = publication_mod._snapshot_config()
    max_hours = float(cfg.max_staleness_hours) if cfg else 26.0
    built = publication_mod.build_publication(
        clock_snapshot, inputs, derived_docs, max_hours)
    files = built["files"]
    clock = inputs.get("publication_clock")
    root = ids.shadow_publication_root(snapshot_id)
    publication_record = {
        "snapshot_id": snapshot_id,
        "publication_id": f"pub-{snapshot_id}",
        "shadow_dry_run": True,
        "publication_clock": clock,
        "publication_sha256": publication_mod.publication_sha_for(
            snapshot_id, snapshot.get("block_hash"), files),
        "files": {name: ids.sha256_hex(body) for name, body in sorted(files.items())},
    }
    for name, body in files.items():
        s3.put_object(Bucket=data_bucket, Key=f"{root}/{name}", Body=body,
                      ContentType="application/json")
    s3.put_object(Bucket=data_bucket, Key=f"{root}/publication.json",
                  Body=json.dumps(publication_record, sort_keys=True,
                                  separators=(",", ":")).encode(),
                  ContentType="application/json")
    return {"status": "complete", "snapshot_id": snapshot_id,
            "files": list(files) + ["publication.json"]}
