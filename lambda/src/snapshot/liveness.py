"""Discovery-published pipeline liveness findings and snapshot status refresh."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

import boto3

from src.snapshot import config as snapshot_config
from src.snapshot import ids
from src.snapshot.ledger import SnapshotLedger
from src.snapshot import validation as validation_mod

logger = logging.getLogger("tao-pipeline")

STUCK_HOURS = 12

_ATTEMPT_STATE_ORDER = {
    "OPEN": 0, "DISPATCHING": 1, "AWAITING_WORKERS": 2, "SEALING": 3,
    "VALIDATED": 4, "PARTIAL": 4, "INVALID": 4, "SHADOW_COMPLETE": 4,
    "FAILED": 4, "PUBLISHING": 5, "PUBLISHED": 6, "SUPERSEDED": 6,
}


def _attempt_rank(state) -> int:
    return _ATTEMPT_STATE_ORDER.get(str(state), -1)


def _now(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


def _parse(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _count_active_schedules(app) -> int:
    try:
        scheduler = boto3.client("scheduler", region_name=app.region)
        count = 0
        kwargs = {"GroupName": "default", "MaxResults": 100}
        while True:
            response = scheduler.list_schedules(**kwargs)
            count += sum(1 for s in response.get("Schedules", [])
                         if str(s.get("Name", "")).startswith("tao-subnet-"))
            token = response.get("NextToken")
            if not token:
                break
            kwargs["NextToken"] = token
        return count
    except Exception as exc:
        logger.warning("Active schedule count failed: %s", exc)
        return 0


def compute_findings(ledger: SnapshotLedger, config, now=None,
                     active_schedules=None, app=None) -> list[dict]:
    now_dt = _now(now)
    findings: list[dict] = []
    if config.mode == "on":
        pointer = ledger.get_pointer()
        if not pointer:
            on_since = _parse(config.on_since)
            grace = timedelta(minutes=int(config.first_snapshot_grace_minutes))
            if on_since is None or now_dt > on_since + grace:
                findings.append({"code": "no_current_pointer",
                                 "message": "no published snapshot pointer after on_since + grace"})
        else:
            snap = ledger.get_snapshot(pointer.get("snapshot_id"))
            if snap:
                age = validation_mod.age_hours(
                    snap.get("block_timestamp"), now_dt.isoformat())
                if age > float(config.max_staleness_hours):
                    findings.append({"code": "current_snapshot_stale",
                                     "message": f"current snapshot age {age:.1f}h"})
        heartbeat = ledger.get_heartbeat()
        if not heartbeat or not heartbeat.get("last_tick_at"):
            findings.append({"code": "controller_heartbeat_missing",
                             "message": "SNAPSHOT_CONTROL|HEARTBEAT absent"})
        else:
            beat = _parse(heartbeat.get("last_tick_at"))
            if beat is None or (now_dt - beat).total_seconds() / 60.0 > float(
                    config.heartbeat_stale_minutes):
                findings.append({"code": "controller_heartbeat_stale",
                                 "message": "controller heartbeat is stale"})
        for snap in ledger.list_open():
            state = snap.get("state")
            if state in ("OPEN", "DISPATCHING", "AWAITING_WORKERS", "SEALING"):
                if float(now_dt.timestamp()) > float(snap.get("deadline_at", 0) or 0):
                    findings.append({"code": "snapshot_past_deadline",
                                     "snapshot_id": snap.get("snapshot_id"),
                                     "message": f"{state} snapshot {snap.get('snapshot_id')} past deadline"})
            elif state in ("VALIDATED", "PUBLISHING"):
                entered = _parse(snap.get("sealed_at") or snap.get("state_entered_at")
                                 or snap.get("created_at"))
                if entered is not None and (now_dt - entered).total_seconds() / 3600.0 > STUCK_HOURS:
                    findings.append({"code": "snapshot_stuck",
                                     "snapshot_id": snap.get("snapshot_id"),
                                     "message": f"{state} snapshot stuck > {STUCK_HOURS}h"})
    elif config.mode in ("off", "shadow"):
        if active_schedules is None and app is not None:
            active_schedules = _count_active_schedules(app)
        if active_schedules is None:
            active_schedules = 0
        if active_schedules < 50:
            findings.append({"code": "legacy_schedules_low",
                             "message": f"legacy ActiveSchedules {active_schedules} < 50"})
    return findings


def publish_liveness_findings(app, ledger: SnapshotLedger, config, now=None) -> int:
    findings = compute_findings(ledger, config, now=now, app=app)
    try:
        boto3.client("cloudwatch", region_name=app.region).put_metric_data(
            Namespace="TaoPipeline",
            MetricData=[{
                "MetricName": "PipelineLivenessFindings",
                "Value": len(findings),
                "Unit": "Count",
            }],
        )
    except Exception as exc:
        logger.warning("PipelineLivenessFindings publish failed: %s", exc)
    return len(findings)


def refresh_snapshot_status(app, ledger: SnapshotLedger, config, now=None) -> None:
    now_dt = _now(now)
    checked_at = now_dt.isoformat()
    site_bucket = os.environ.get("SITE_BUCKET_NAME", "")
    if not site_bucket:
        return
    s3 = boto3.client("s3", region_name=app.region)
    key = "data/snapshot_status.json"
    status = None
    try:
        response = s3.get_object(Bucket=site_bucket, Key=key)
        status = json.loads(response["Body"].read())
    except Exception:
        status = None
    if not isinstance(status, dict):
        pointer = ledger.get_pointer()
        current = {}
        if pointer:
            snapshot = ledger.get_snapshot(pointer.get("snapshot_id"))
            if snapshot:
                current = {
                    "snapshot_id": snapshot.get("snapshot_id"),
                    "cycle_key": snapshot.get("cycle_key"),
                    "block_number": snapshot.get("block_number"),
                    "block_hash": snapshot.get("block_hash"),
                    "block_timestamp": snapshot.get("block_timestamp"),
                    "published_at": pointer.get("published_at"),
                    "data_age_hours": validation_mod.age_hours(
                        snapshot.get("block_timestamp"), checked_at),
                    "is_stale": validation_mod.compute_staleness(
                        snapshot.get("block_timestamp"), checked_at,
                        config.max_staleness_hours),
                    "validation_status": snapshot.get("validation_status"),
                }
        attempt = ledger.get_latest_attempt()
        if attempt is None:
            latest_snapshot = None
            for entry in ledger.index_entries():
                snap = ledger.get_snapshot(entry.get("snapshot_id"))
                if snap and (latest_snapshot is None or
                             str(snap.get("cycle_key", "")) >
                             str(latest_snapshot.get("cycle_key", ""))):
                    latest_snapshot = snap
            if latest_snapshot is not None:
                attempt = {
                    "snapshot_id": latest_snapshot.get("snapshot_id"),
                    "cycle_key": latest_snapshot.get("cycle_key"),
                    "state": latest_snapshot.get("state"),
                    "attempt_kind": latest_snapshot.get("kind"),
                    "expected": latest_snapshot.get("expected_count"),
                    "succeeded": latest_snapshot.get("succeeded_count"),
                    "missing": [],
                    "sealed_at": latest_snapshot.get("sealed_at"),
                    "validation_findings_count": latest_snapshot.get(
                        "validation_findings_count", 0),
                }
        status = {
            "schema_version": "snapshot-status/1.0.0",
            "checked_at": checked_at,
            "current": current,
            "latest_attempt": attempt or {},
        }
    else:
        current = status.get("current") or {}
        snapshot = None
        if current.get("snapshot_id"):
            snapshot = ledger.get_snapshot(current.get("snapshot_id"))
        block_timestamp = current.get("block_timestamp") or (
            (snapshot or {}).get("block_timestamp"))
        status["checked_at"] = checked_at
        current["block_timestamp"] = block_timestamp
        current["data_age_hours"] = validation_mod.age_hours(block_timestamp, checked_at)
        current["is_stale"] = validation_mod.compute_staleness(
            block_timestamp, checked_at, config.max_staleness_hours)
        status["current"] = current
        # Preserve latest_attempt unless the ledger has a newer attempt.
        existing_attempt = status.get("latest_attempt") or {}
        ledger_attempt = ledger.get_latest_attempt()
        replace_attempt = False
        if not existing_attempt and ledger_attempt:
            replace_attempt = True
        elif ledger_attempt and existing_attempt:
            ledger_cycle = str(ledger_attempt.get("cycle_key", ""))
            existing_cycle = str(existing_attempt.get("cycle_key", ""))
            if ledger_cycle > existing_cycle:
                replace_attempt = True
            elif ledger_cycle == existing_cycle:
                if ledger_attempt.get("snapshot_id") != existing_attempt.get("snapshot_id"):
                    replace_attempt = True
                else:
                    ledger_rank = _attempt_rank(ledger_attempt.get("state"))
                    existing_rank = _attempt_rank(existing_attempt.get("state"))
                    if ledger_rank > existing_rank:
                        replace_attempt = True
                    elif ledger_rank == existing_rank and (
                            ledger_attempt.get("state") != existing_attempt.get("state")
                            or ledger_attempt.get("sealed_at") != existing_attempt.get("sealed_at")
                            or ledger_attempt.get("validation_findings_count")
                            != existing_attempt.get("validation_findings_count")):
                        replace_attempt = True
        if replace_attempt:
            status["latest_attempt"] = ledger_attempt
        elif not existing_attempt:
            latest_snapshot = None
            for entry in ledger.index_entries():
                snap = ledger.get_snapshot(entry.get("snapshot_id"))
                if snap and (latest_snapshot is None or
                             str(snap.get("cycle_key", "")) >
                             str(latest_snapshot.get("cycle_key", ""))):
                    latest_snapshot = snap
            if latest_snapshot is not None:
                status["latest_attempt"] = {
                    "snapshot_id": latest_snapshot.get("snapshot_id"),
                    "cycle_key": latest_snapshot.get("cycle_key"),
                    "state": latest_snapshot.get("state"),
                    "attempt_kind": latest_snapshot.get("kind"),
                    "expected": latest_snapshot.get("expected_count"),
                    "succeeded": latest_snapshot.get("succeeded_count"),
                    "missing": [],
                    "sealed_at": latest_snapshot.get("sealed_at"),
                    "validation_findings_count": latest_snapshot.get(
                        "validation_findings_count", 0),
                }
    s3.put_object(Bucket=site_bucket, Key=key,
                  Body=json.dumps(status, sort_keys=True, separators=(",", ":")).encode(),
                  ContentType="application/json")
