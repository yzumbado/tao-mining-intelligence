"""Snapshot controller: open, dispatch, seal, validate, promote, supersede."""

from __future__ import annotations

import gzip
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import boto3
from botocore.exceptions import ClientError

from src.config import get_config as get_app_config
from src.execution_budget import acquire_invocation_budget, budget_exhausted
from src.snapshot import ids
from src.snapshot import protocol as protocol_mod
from src.snapshot import validation as validation_mod
from src.snapshot.ledger import SnapshotLedger, TERMINAL_STATES
from src.snapshot.pin import (
    BlockPin, JsonRpcClient, active_netuids_at, block_pin_from_header, get_rpc,
)

logger = logging.getLogger("tao-pipeline")


def _iso_from_epoch(now) -> str:
    if isinstance(now, str):
        return now
    if isinstance(now, datetime):
        dt = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return datetime.fromtimestamp(float(now), tz=timezone.utc).isoformat()


def _as_datetime(value) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _s3(app):
    return boto3.client("s3", region_name=app.region)


def _sqs(app):
    return boto3.client("sqs", region_name=app.region)


def _collection_url() -> str:
    return os.environ.get("COLLECTION_QUEUE_URL") or os.environ.get("TAO_COLLECTION_QUEUE_URL", "")


def _process_url() -> str:
    return os.environ.get("PROCESS_QUEUE_URL", "")


def _work_body(snapshot_id: str, netuid: int) -> str:
    return json.dumps({"v": 1, "kind": "snapshot_subnet_work",
                       "snapshot_id": snapshot_id, "netuid": int(netuid)},
                      separators=(",", ":"))


def _process_body(snapshot_id: str, netuid: int, cycle_date: str) -> str:
    return json.dumps({
        "v": 1, "snapshot_id": snapshot_id, "netuid": int(netuid),
        "date": cycle_date, "cycle_id": snapshot_id,
        "trace_id": f"{snapshot_id}-{int(netuid)}",
    }, separators=(",", ":"))


def _send_work(app, snapshot_id: str, netuid: int, cycle_date: str = "") -> None:
    url = _collection_url()
    if not url:
        return
    _sqs(app).send_message(QueueUrl=url, MessageBody=_work_body(snapshot_id, netuid))


def _send_process(app, snapshot_id: str, netuid: int, cycle_date: str) -> None:
    url = _process_url()
    if not url:
        return
    _sqs(app).send_message(QueueUrl=url,
                           MessageBody=_process_body(snapshot_id, netuid, cycle_date))


def _put_bytes(s3, bucket: str, key: str, body: bytes) -> None:
    s3.put_object(Bucket=bucket, Key=key, Body=body,
                  ContentType="application/json")


def _get_bytes(s3, bucket: str, key: str) -> Optional[bytes]:
    try:
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def _get_json(s3, bucket: str, key: str):
    body = _get_bytes(s3, bucket, key)
    if body is None:
        return None, None
    try:
        return json.loads(body), body
    except Exception:
        return None, body


def _read_protocol(s3, data_bucket: str, snapshot: dict):
    key = snapshot.get("protocol_key") or ids.protocol_key(snapshot["snapshot_id"])
    body = _get_bytes(s3, data_bucket, key)
    if body is None:
        return None, None
    try:
        return json.loads(gzip.decompress(body)), body
    except Exception:
        return None, body


# ---------------------------------------------------------------------------
# Opening
# ---------------------------------------------------------------------------
def _pin_block(rpc) -> BlockPin:
    getter = getattr(rpc, "get_finalized_head", None)
    if getter is not None:
        head = getter()
    else:
        head = rpc.call("chain_getFinalizedHead")
    header_getter = getattr(rpc, "get_header", None) or getattr(rpc, "get_block_header", None)
    if header_getter is not None:
        header = header_getter(block_hash=head)
    else:
        header = rpc.call("chain_getHeader", [head], head)
    spec_version = header.get("spec_version", header.get("specVersion"))
    if spec_version is None:
        version_getter = getattr(rpc, "get_runtime_version", None)
        if version_getter is not None:
            version = version_getter(block_hash=head)
            if isinstance(version, dict):
                spec_version = version.get("specVersion", version.get("spec_version"))
    pin = block_pin_from_header(header, spec_version=spec_version)
    timestamp_value = None
    ts_getter = (getattr(rpc, "get_block_timestamp", None)
                 or getattr(rpc, "get_block_timestamp_ms", None))
    if ts_getter is not None:
        try:
            timestamp_value = ts_getter(block_hash=pin.hash)
        except Exception:
            timestamp_value = None
    if timestamp_value is None:
        try:
            from src.snapshot.protocol import storage_key
            raw = rpc.call(
                "state_getStorage",
                [storage_key("Timestamp", "Now"), pin.hash],
                pin.hash,
            )
            if raw:
                data = bytes.fromhex(raw[2:] if raw.startswith("0x") else raw)
                timestamp_value = int.from_bytes(data, "little") if data else None
        except Exception:
            timestamp_value = None
    if isinstance(timestamp_value, (int, float)):
        timestamp_iso = datetime.fromtimestamp(
            float(timestamp_value) / 1000.0, tz=timezone.utc).isoformat()
    elif isinstance(timestamp_value, str):
        timestamp_iso = timestamp_value
    else:
        raise ValueError("missing pinned block timestamp (Timestamp.Now)")
    return BlockPin(
        number=pin.number, hash=pin.hash, timestamp=timestamp_iso,
        spec_version=pin.spec_version)


def _delete_legacy_schedules(app) -> int:
    deleted = 0
    try:
        scheduler = boto3.client("scheduler", region_name=app.region)
        names = []
        kwargs = {"GroupName": "default", "MaxResults": 100}
        while True:
            response = scheduler.list_schedules(**kwargs)
            names.extend(s.get("Name") for s in response.get("Schedules", []))
            token = response.get("NextToken")
            if not token:
                break
            kwargs["NextToken"] = token
        for name in names:
            if name and name.startswith("tao-subnet-"):
                try:
                    scheduler.delete_schedule(Name=name, GroupName="default")
                    deleted += 1
                except Exception:
                    continue
    except Exception as exc:
        logger.warning("Legacy schedule deletion failed: %s", exc)
    return deleted


def _open_for_tick(ledger: SnapshotLedger, app, config, dt: datetime,
                   cycle_key: str, cycle_date: str, now_epoch: float, rpc):
    full_day = ledger.get_day_map(cycle_date)  # helper only for SNAPSHOT_DAY; use raw GET below
    # SNAPSHOT_DAY is the day map; FULL_DAY is the attach slot.
    try:
        full_day_item = ledger._get(f"FULL_DAY#{cycle_date}", "META")
    except Exception:
        full_day_item = None
    attach_allowed = (
        config.mode in ("on", "shadow")
        and full_day_item is None
        and dt.hour < int(config.catch_up_cutoff_hour_utc)
    )
    pin = _pin_block(rpc)
    kind = "protocol"
    expected = []
    if attach_allowed:
        if config.mode == "shadow":
            kind = "shadow"
            expected = sorted(set(int(n) for n in config.shadow_netuids) | {0})
        else:
            active = active_netuids_at(pin, rpc)
            if not active:
                return None, False
            kind = "full"
            expected = active
    if kind == "protocol":
        expected = []
    expected = sorted({int(n) for n in expected})
    deadline_at = int(now_epoch) + int(config.deadline_minutes) * 60
    snapshot_id, created = ledger.open_cycle(
        cycle_key=cycle_key,
        kind=kind,
        expected_netuids=expected,
        expected_sha256=ids.expected_sha256(expected),
        deadline_at=deadline_at,
        attach_full_day=(kind in ("full", "shadow")),
        pin=pin,
        created_at=dt.isoformat(),
        block_timestamp=pin.timestamp,
        spec_version=pin.spec_version,
    )
    if snapshot_id is None and kind in ("full", "shadow"):
        snapshot_id, created = ledger.open_cycle(
            cycle_key=cycle_key, kind="protocol", expected_netuids=[],
            expected_sha256=ids.expected_sha256([]), deadline_at=deadline_at,
            attach_full_day=False, pin=pin, created_at=dt.isoformat(),
        )
        return snapshot_id, created
    if snapshot_id and created and kind == "full" and config.mode == "on":
        deleted = _delete_legacy_schedules(app)
        ledger.update_snapshot_fields(snapshot_id, {"legacy_schedules_deleted": deleted})
    return snapshot_id, created


# ---------------------------------------------------------------------------
# Main entry points
# ---------------------------------------------------------------------------
def run_tick(event_time, rpc=None):
    app = get_app_config()
    ledger = SnapshotLedger(app)
    config = ledger.get_config()
    if config.mode == "off":
        return {"status": "disabled", "mode": "off"}
    from src.state.state_manager import StateManager
    state_manager = StateManager(app)
    if not acquire_invocation_budget("snapshot_controller", state_manager, app.is_aws):
        return budget_exhausted("snapshot_controller")
    dt = _as_datetime(event_time)
    now_epoch = dt.timestamp()
    rpc = rpc or get_rpc()
    cycle_key = ids.cycle_key(dt)
    cycle_date = ids.cycle_date(cycle_key)

    # Sweep the index (kept until terminal, includes VALIDATED/PUBLISHING).
    for snapshot in ledger.list_open():
        state = snapshot.get("state")
        if state in TERMINAL_STATES:
            if state == "SHADOW_COMPLETE" and snapshot.get("kind") == "shadow":
                ledger.set_shadow_latest(snapshot.get("snapshot_id"),
                                         snapshot.get("cycle_key"),
                                         snapshot.get("cycle_date"))
            ledger.remove_index(snapshot.get("cycle_key"))
            continue
        if state in ("VALIDATED", "PUBLISHING"):
            maintain_after_validate(snapshot["snapshot_id"], now_epoch, rpc=rpc)
        else:
            advance(snapshot["snapshot_id"], now_epoch, rpc=rpc)

    current_id = None
    cycle = ledger.get_cycle(cycle_key)
    if cycle and cycle.get("snapshot_id"):
        current_id = cycle["snapshot_id"]
    else:
        snapshot_id, created = _open_for_tick(
            ledger, app, config, dt, cycle_key, cycle_date, now_epoch, rpc)
        current_id = snapshot_id
        if snapshot_id:
            snapshot = ledger.get_snapshot(snapshot_id)
            if snapshot and snapshot.get("state") not in TERMINAL_STATES:
                if snapshot.get("state") in ("VALIDATED", "PUBLISHING"):
                    maintain_after_validate(snapshot_id, now_epoch, rpc=rpc)
                else:
                    advance(snapshot_id, now_epoch, rpc=rpc)
                    snapshot = ledger.get_snapshot(snapshot_id)
                    if snapshot and snapshot.get("state") == "DISPATCHING":
                        advance(snapshot_id, now_epoch, rpc=rpc)
    if current_id:
        snapshot = ledger.get_snapshot(current_id)
        if snapshot and snapshot.get("state") == "DISPATCHING":
            advance(current_id, now_epoch, rpc=rpc)
    # Release a controller-owned lease on normal completion so the next
    # invocation can progress at the same simulated/event timestamp. Never
    # clear a lease owned by another invocation.
    if current_id:
        snapshot = ledger.get_snapshot(current_id)
        if (snapshot and snapshot.get("lease_owner") == "controller"
                and snapshot.get("lease_token")
                and snapshot.get("state") not in TERMINAL_STATES):
            try:
                ledger.release_controller(current_id, snapshot["lease_token"])
            except Exception:
                pass
    if config.mode == "shadow":
        _run_shadow_evidence(app, ledger, now_epoch)
    ledger.heartbeat(now_epoch, snapshot_id=current_id, outcome="complete")
    return {"status": "complete", "cycle_key": cycle_key,
            "cycle_date": cycle_date, "snapshot_id": current_id}


def advance(snapshot_id: str, now, rpc=None):
    app = get_app_config()
    ledger = SnapshotLedger(app)
    config = ledger.get_config()
    snapshot = ledger.get_snapshot(snapshot_id)
    if not snapshot:
        return {"status": "noop", "reason": "unknown_snapshot"}
    state = snapshot.get("state")
    if state in TERMINAL_STATES:
        if ledger.index_entries():
            for entry in ledger.index_entries():
                if entry.get("snapshot_id") == snapshot_id:
                    ledger.remove_index(entry.get("cycle_key"))
        return {"status": "noop", "reason": "terminal"}
    if state in ("VALIDATED", "PUBLISHING"):
        return maintain_after_validate(snapshot_id, now, rpc=rpc)
    now_epoch = float(now)
    token = str(uuid.uuid4())
    if not ledger.claim_controller(snapshot_id, token, "controller", now_epoch,
                                   config.controller_lease_seconds):
        # SEALING classification is idempotent and deterministic; if a prior
        # sealer left the snapshot SEALING with an unexpired lease, continue
        # with that lease token (a crashed sealer must not block classification).
        current = ledger.get_snapshot(snapshot_id) or {}
        if current.get("state") == "SEALING" and current.get("lease_token"):
            token = current["lease_token"]
        else:
            return {"status": "noop", "reason": "lease_held"}
    rpc = rpc or get_rpc()
    outcome = {"status": "noop"}
    for _iteration in range(8):
        snapshot = ledger.get_snapshot(snapshot_id)
        if not snapshot:
            break
        state = snapshot.get("state")
        if state == "OPEN":
            outcome = _advance_open(snapshot, token, now_epoch, rpc, config, ledger, app)
            break
        if state == "DISPATCHING":
            outcome = _advance_dispatching(snapshot, token, now_epoch, rpc, config,
                                           ledger, app)
            if outcome.get("new_state") == "SEALING":
                continue
            break
        if state == "AWAITING_WORKERS":
            outcome = _advance_awaiting(snapshot, token, now_epoch, rpc, config,
                                        ledger, app)
            if outcome.get("new_state") == "SEALING":
                continue
            break
        if state == "SEALING":
            outcome = seal_and_validate(snapshot_id, token, now_epoch, rpc, config,
                                        ledger, app)
            break
        break
    snapshot = ledger.get_snapshot(snapshot_id)
    if (snapshot and snapshot.get("lease_owner") == "controller"
            and snapshot.get("lease_token")
            and snapshot.get("state") not in TERMINAL_STATES):
        try:
            ledger.release_controller(snapshot_id, snapshot["lease_token"])
        except Exception:
            pass
    return outcome


def _protocol_failure(snapshot, token, now, config, ledger, error_code="PROTOCOL_UNAVAILABLE"):
    current = ledger.get_snapshot(snapshot["snapshot_id"])
    attempts = int((current or snapshot).get("attempt_count", 0) or 0)
    deadline = float(snapshot.get("deadline_at", 0) or 0)
    if attempts >= int(config.protocol_attempt_limit) or float(now) >= deadline:
        ok = ledger.transition(
            snapshot["snapshot_id"], from_states=["OPEN"], to_state="FAILED",
            token=token, set_fields={"error_code": error_code})
        return {"status": "failed" if ok else "noop", "new_state": "FAILED" if ok else "OPEN"}
    try:
        ledger.release_controller(snapshot["snapshot_id"], token)
    except Exception:
        pass
    return {"status": "retry", "reason": error_code, "new_state": "OPEN"}


def _adopt_or_build_protocol(snapshot, rpc, app, s3, data_bucket):
    key = snapshot.get("protocol_key") or ids.protocol_key(snapshot["snapshot_id"])
    existing = _get_bytes(s3, data_bucket, key)
    if existing is not None:
        try:
            payload = json.loads(gzip.decompress(existing))
        except Exception:
            raise ValueError("existing protocol object is unreadable")
        if (payload.get("schema_version") != protocol_mod.SCHEMA_VERSION
                or payload.get("snapshot_id") != snapshot["snapshot_id"]
                or payload.get("block_number") != snapshot.get("block_number")
                or payload.get("block_hash") != snapshot.get("block_hash")):
            raise ValueError("existing protocol object identity mismatch")
        return payload, existing, ids.sha256_hex(existing)
    payload = protocol_mod.build_protocol_snapshot(
        rpc, snapshot["block_number"], snapshot["block_hash"],
        snapshot["snapshot_id"], snapshot["cycle_key"],
        snapshot.get("expected_netuids") or [], captured_at=snapshot.get("created_at"),
        block_timestamp=snapshot.get("block_timestamp"),
        spec_version=snapshot.get("spec_version"))
    findings = protocol_mod.validate_protocol_snapshot(
        payload, expected_block_hash=snapshot["block_hash"],
        expected_block_number=snapshot["block_number"], snapshot=snapshot,
        expected_netuids=snapshot.get("expected_netuids") or [])
    if findings:
        raise ValueError(f"protocol validation failed: {findings[0].get('code')}")
    body = protocol_mod.canonical_protocol_bytes(payload)
    try:
        s3.put_object(Bucket=data_bucket, Key=key, Body=body,
                      ContentType="application/gzip", IfNoneMatch="*")
        return payload, body, ids.sha256_hex(body)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("PreconditionFailed", "412"):
            existing = _get_bytes(s3, data_bucket, key)
            if existing is None:
                raise
            payload = json.loads(gzip.decompress(existing))
            return payload, existing, ids.sha256_hex(existing)
        raise


def _advance_open(snapshot, token, now, rpc, config, ledger, app):
    s3 = _s3(app)
    data_bucket = app.storage.bucket_name
    snapshot_id = snapshot["snapshot_id"]
    try:
        payload, body, sha = _adopt_or_build_protocol(snapshot, rpc, app, s3, data_bucket)
    except Exception as exc:
        logger.warning("Protocol build/adopt failed for %s: %s", snapshot_id, exc)
        return _protocol_failure(snapshot, token, now, config, ledger,
                                 error_code="PROTOCOL_UNAVAILABLE")
    fields = {
        "protocol_sha256": sha,
        "protocol_key": snapshot.get("protocol_key") or ids.protocol_key(snapshot_id),
        "protocol_captured_at": snapshot.get("created_at"),
    }
    if snapshot.get("kind") == "protocol":
        ok = ledger.transition(snapshot_id, from_states=["OPEN"], to_state="OBSERVED",
                               token=token, set_fields=fields)
        return {"status": "observed" if ok else "noop",
                "new_state": "OBSERVED" if ok else "OPEN"}
    ok = ledger.transition(snapshot_id, from_states=["OPEN"], to_state="DISPATCHING",
                           token=token, set_fields=fields)
    if ok:
        try:
            ledger.release_controller(snapshot_id, token)
        except Exception:
            pass
    return {"status": "dispatching" if ok else "noop",
            "new_state": "DISPATCHING" if ok else "OPEN"}


def _try_seal(snapshot, token, now, ledger, from_states):
    snapshot_id = snapshot["snapshot_id"]
    sealed_at = snapshot.get("sealed_at") or _iso_from_epoch(now)
    succeeded = int(snapshot.get("succeeded_count", 0) or 0)
    failed = int(snapshot.get("failed_count", 0) or 0)
    expected = int(snapshot.get("expected_count", 0) or 0)
    deadline = float(snapshot.get("deadline_at", 0) or 0)
    if float(now) < deadline and succeeded + failed != expected:
        return False
    values = {
        ":now_seal": int(now),
        ":sc": succeeded,
        ":fc": failed,
        ":expected": expected,
    }
    ok = ledger.transition(
        snapshot_id, from_states=from_states, to_state="SEALING", token=token,
        set_fields={"sealed_at": sealed_at},
        extra_condition=(
            "deadline_at <= :now_seal OR "
            "(succeeded_count = :sc AND failed_count = :fc AND expected_count = :expected)"),
        extra_values=values,
    )
    return ok


def _advance_dispatching(snapshot, token, now, rpc, config, ledger, app):
    snapshot_id = snapshot["snapshot_id"]
    expected = snapshot.get("expected_netuids") or []
    ledger.ensure_work_units(snapshot_id, expected, config.collect_max_attempts,
                             config.process_max_attempts)
    if float(now) >= float(snapshot.get("deadline_at", 0) or 0):
        if _try_seal(snapshot, token, now, ledger, ["DISPATCHING"]):
            return {"status": "sealing", "new_state": "SEALING"}
        return {"status": "noop", "new_state": "DISPATCHING"}
    works = {int(w.get("netuid")): w for w in ledger.query_work(snapshot_id)}
    for netuid in sorted(int(n) for n in expected):
        work = works.get(netuid)
        if work and int(work.get("dispatch_count", 0) or 0) < 1:
            _send_work(app, snapshot_id, netuid, snapshot.get("cycle_date", ""))
            ledger.mark_dispatched(snapshot_id, netuid, now)
    works = {int(w.get("netuid")): w for w in ledger.query_work(snapshot_id)}
    all_dispatched = all(
        netuid in works and int(works[netuid].get("dispatch_count", 0) or 0) >= 1
        for netuid in (int(n) for n in expected)
    )
    if all_dispatched:
        ok = ledger.transition(
            snapshot_id, from_states=["DISPATCHING"], to_state="AWAITING_WORKERS",
            token=token, set_fields={"dispatch_complete_at": _iso_from_epoch(now)})
        return {"status": "awaiting" if ok else "noop",
                "new_state": "AWAITING_WORKERS" if ok else "DISPATCHING"}
    return {"status": "dispatching", "new_state": "DISPATCHING"}


def _advance_awaiting(snapshot, token, now, rpc, config, ledger, app):
    snapshot_id = snapshot["snapshot_id"]
    expected = snapshot.get("expected_netuids") or []
    works = ledger.query_work(snapshot_id)
    deadline = float(snapshot.get("deadline_at", 0) or 0)
    expected_count = int(snapshot.get("expected_count", len(expected)) or len(expected))
    query_succeeded = sum(1 for w in works if w.get("state") == "SUCCEEDED")
    query_failed = sum(1 for w in works if w.get("state") == "DEAD_LETTERED")
    stored_succeeded = int(snapshot.get("succeeded_count", 0) or 0)
    stored_failed = int(snapshot.get("failed_count", 0) or 0)
    ready = (query_succeeded + query_failed == expected_count
             or stored_succeeded + stored_failed >= expected_count)
    if float(now) < deadline and query_succeeded + query_failed == expected_count and \
            (stored_succeeded != query_succeeded or stored_failed != query_failed):
        # Preserve the advisory counter mismatch as validation evidence, then
        # make the S5 CAS use the Query-derived counts so the specified
        # succeeded+failed == expected guard can be satisfied.
        ledger.update_snapshot_fields(snapshot_id, {
            "pre_seal_counters": {
                "succeeded_count": stored_succeeded,
                "failed_count": stored_failed,
                "expected_count": expected_count,
            },
            "succeeded_count": query_succeeded,
            "failed_count": query_failed,
        })
        snapshot = ledger.get_snapshot(snapshot_id) or snapshot
    if float(now) >= deadline or ready:
        if _try_seal(snapshot, token, now, ledger, ["AWAITING_WORKERS"]):
            return {"status": "sealing", "new_state": "SEALING"}
    now_int = int(now)
    cycle_date = snapshot.get("cycle_date", "")
    for work in works:
        state = work.get("state")
        netuid = int(work.get("netuid"))
        if state == "PENDING":
            _send_work(app, snapshot_id, netuid, cycle_date)
        elif state == "COLLECT_RETRY_WAIT":
            if int(work.get("next_attempt_at", 0) or 0) <= now_int:
                _send_work(app, snapshot_id, netuid, cycle_date)
        elif state == "PROCESS_RETRY_WAIT":
            if int(work.get("next_attempt_at", 0) or 0) <= now_int:
                _send_process(app, snapshot_id, netuid, cycle_date)
        elif state == "COLLECTING":
            if int(work.get("lease_expires_at", 0) or 0) < now_int:
                _send_work(app, snapshot_id, netuid, cycle_date)
        elif state == "PROCESSING":
            if int(work.get("lease_expires_at", 0) or 0) < now_int:
                _send_process(app, snapshot_id, netuid, cycle_date)
        elif state == "COLLECTED":
            if not work.get("process_dispatched_at"):
                _send_process(app, snapshot_id, netuid, cycle_date)
    return {"status": "awaiting", "new_state": "AWAITING_WORKERS"}


def _publish_conformance(findings_count: int, app=None):
    try:
        app = app or get_app_config()
        boto3.client("cloudwatch", region_name=app.region).put_metric_data(
            Namespace="TaoPipeline",
            MetricData=[{"MetricName": "ConformanceFindings",
                         "Value": int(findings_count), "Unit": "Count"}])
    except Exception as exc:
        logger.warning("ConformanceFindings publish failed: %s", exc)


def seal_and_validate(snapshot_id: str, token: str, now, rpc,
                      config, ledger: SnapshotLedger, app):
    snapshot = ledger.get_snapshot(snapshot_id)
    if not snapshot:
        return {"status": "noop"}
    s3 = _s3(app)
    data_bucket = app.storage.bucket_name
    expected = sorted(int(n) for n in snapshot.get("expected_netuids") or [])
    ledger.ensure_work_units(snapshot_id, expected, config.collect_max_attempts,
                             config.process_max_attempts)
    ledger.deadline_mark(snapshot_id, now)
    works = ledger.query_work(snapshot_id)
    expected_set = set(expected)
    works_by_netuid = {int(w.get("netuid")): w for w in works}
    if any((works_by_netuid.get(n) or {}).get("state") not in
           ("SUCCEEDED", "DEAD_LETTERED") for n in expected_set) or \
            len(works) != len(expected):
        # SM 6.7: never classify while any expected work row is non-terminal.
        return {"status": "retry", "reason": "work_not_terminal"}
    payload, protocol_body = _read_protocol(s3, data_bucket, snapshot)
    protocol_sha_actual = ids.sha256_hex(protocol_body) if protocol_body is not None else None

    derived_results = {}
    chain_docs = {}
    for work in works:
        if work.get("state") != "SUCCEEDED":
            continue
        netuid = int(work.get("netuid"))
        body = _get_bytes(s3, data_bucket, ids.derived_key(snapshot_id, netuid))
        doc = None
        if body is not None:
            try:
                doc = json.loads(body)
            except Exception:
                doc = None
        derived_results[netuid] = {
            "present": body is not None and doc is not None,
            "sha256": ids.sha256_hex(body) if body is not None else None,
            "doc": doc,
        }
        chain_body = _get_bytes(
            s3, data_bucket, ids.snapshot_raw_key("chain-data", snapshot_id, netuid))
        if chain_body is not None:
            try:
                chain_docs[netuid] = json.loads(chain_body)
            except Exception:
                chain_docs[netuid] = None
    sealed_at = snapshot.get("sealed_at") or _iso_from_epoch(now)
    validation = validation_mod.build_validation(
        snapshot, works, payload, derived_results, protocol_sha_actual,
        config.max_staleness_hours, sealed_at, chain_docs=chain_docs)
    manifest = validation_mod.build_manifest(
        snapshot, works, validation,
        observed_not_expected=((payload or {}).get("summary") or {}).get(
            "observed_not_expected") or [],
        derived_results=derived_results)
    manifest_bytes = validation_mod.canonical_bytes(manifest)
    manifest_sha = ids.sha256_hex(manifest_bytes)
    _put_bytes(s3, data_bucket, ids.manifest_key(snapshot_id), manifest_bytes)
    _put_bytes(s3, data_bucket, ids.validation_key(snapshot_id),
               validation_mod.canonical_bytes(validation))

    query_succeeded = sum(1 for w in works if w.get("state") == "SUCCEEDED")
    query_failed = sum(1 for w in works if w.get("state") == "DEAD_LETTERED")
    query_collected = sum(1 for w in works if w.get("collected_at") is not None)
    if query_succeeded != len(expected):
        classification = "PARTIAL"
    elif validation.get("findings"):
        classification = "INVALID"
    elif snapshot.get("kind") == "shadow":
        classification = "SHADOW_COMPLETE"
    elif snapshot.get("kind") == "full" and snapshot.get("mode") == "production":
        classification = "VALIDATED"
    else:
        classification = "INVALID"
    validation_status = {
        "VALIDATED": "passed",
        "SHADOW_COMPLETE": "passed",
        "INVALID": "failed",
        "PARTIAL": "partial",
    }[classification]
    fields = {
        "sealed_at": sealed_at,
        "manifest_key": ids.manifest_key(snapshot_id),
        "manifest_sha256": manifest_sha,
        "validation_status": validation_status,
        "validation_findings_count": validation.get("findings_count", 0),
        "succeeded_count": query_succeeded,
        "failed_count": query_failed,
        "collected_count": query_collected,
    }
    if validation.get("findings"):
        fields["error_code"] = validation["findings"][0].get("code")
    ok = ledger.transition(
        snapshot_id, from_states=["SEALING"], to_state=classification,
        token=token, set_fields=fields)
    _publish_conformance(validation.get("findings_count", 0), app)
    updated = ledger.get_snapshot(snapshot_id) or snapshot
    attempt_record = {
        "snapshot_id": snapshot_id,
        "cycle_key": snapshot.get("cycle_key"),
        "state": updated.get("state", classification),
        "attempt_kind": snapshot.get("kind"),
        "expected": snapshot.get("expected_count"),
        "succeeded": query_succeeded,
        "missing": list((manifest.get("notes") or {}).get("missing") or []),
        "sealed_at": sealed_at,
        "validation_findings_count": validation.get("findings_count", 0),
    }
    ledger.set_latest_attempt(attempt_record)
    if snapshot.get("kind") != "shadow":
        try:
            from src.snapshot import publication
            publication.write_snapshot_status(
                app, ledger, updated, manifest=manifest, clock=sealed_at,
                max_hours=config.max_staleness_hours, published=False,
                latest_attempt=attempt_record)
        except Exception as exc:
            logger.warning("Snapshot status write at sealing failed: %s", exc)
    if ok and classification == "VALIDATED":
        # Post-validation candidate promotion is a separate idempotent step;
        # promote on the same tick so the 06:00 Finalizer sees the candidate.
        ledger.promote_candidate(snapshot_id, now)
    if ok and classification == "SHADOW_COMPLETE":
        ledger.set_shadow_latest(snapshot_id, snapshot.get("cycle_key"),
                                 snapshot.get("cycle_date"))
        try:
            from src.snapshot import shadow
            shadow.run_publication_dry_run(snapshot_id, now=now)
            shadow.run_comparison(snapshot_id, now=now)
        except Exception as exc:
            logger.warning("Shadow evidence run failed: %s", exc)
    return {"status": classification.lower(), "new_state": classification if ok else "SEALING",
            "manifest_sha256": manifest_sha}


def _run_shadow_evidence(app, ledger: SnapshotLedger, now) -> None:
    try:
        latest = ledger.get_shadow_latest()
        if not latest or not latest.get("snapshot_id"):
            return
        from src.snapshot import shadow
        try:
            shadow.run_publication_dry_run(latest["snapshot_id"], now=now)
        except Exception as exc:
            logger.warning("Shadow dry run failed: %s", exc)
        try:
            shadow.run_comparison(latest["snapshot_id"], now=now)
        except Exception as exc:
            logger.warning("Shadow comparison failed: %s", exc)
    except Exception as exc:
        logger.warning("Shadow evidence lookup failed: %s", exc)


def maintain_after_validate(snapshot_id: str, now=None, rpc=None):
    app = get_app_config()
    ledger = SnapshotLedger(app)
    snapshot = ledger.get_snapshot(snapshot_id)
    if not snapshot:
        return {"status": "noop"}
    state = snapshot.get("state")
    now_epoch = float(now) if now is not None else time.time()
    candidate = ledger.get_candidate()
    if candidate:
        candidate_snapshot = ledger.get_snapshot(candidate.get("snapshot_id"))
        if candidate_snapshot and candidate_snapshot.get("state") == "INVALID":
            from src.snapshot.publication import recover_invalid_candidate
            recover_invalid_candidate(ledger, candidate_snapshot)
    pointer = ledger.get_pointer()
    newer_pointer = bool(
        pointer and pointer.get("cycle_key")
        and pointer.get("cycle_key") > snapshot.get("cycle_key", ""))
    if state == "VALIDATED":
        if newer_pointer:
            ok = ledger.transition(
                snapshot_id, from_states=["VALIDATED"], to_state="SUPERSEDED",
                token=None, set_fields={
                    "superseded_at": _iso_from_epoch(now_epoch),
                    "superseded_by": pointer.get("snapshot_id"),
                })
            return {"status": "superseded" if ok else "validated"}
        if snapshot.get("kind") == "full" and snapshot.get("mode") == "production":
            ledger.promote_candidate(snapshot_id, now_epoch)
            ledger.set_day_map(snapshot.get("cycle_date"), snapshot_id,
                               snapshot.get("cycle_key"),
                               snapshot.get("block_number"))
        return {"status": "validated"}
    if state == "PUBLISHING":
        lease_expires = snapshot.get("lease_expires_at")
        lease_expired = (lease_expires is None
                         or float(lease_expires) < now_epoch)
        if newer_pointer and lease_expired:
            ok = ledger.transition(
                snapshot_id, from_states=["PUBLISHING"], to_state="SUPERSEDED",
                token=None, set_fields={
                    "superseded_at": _iso_from_epoch(now_epoch),
                    "superseded_by": pointer.get("snapshot_id"),
                })
            return {"status": "superseded" if ok else "publishing"}
        return {"status": "publishing"}
    if state in TERMINAL_STATES:
        ledger.remove_index(snapshot.get("cycle_key"))
        return {"status": "terminal"}
    return {"status": "noop"}


def promote_candidate(snapshot_id: str, now=None, rpc=None):
    app = get_app_config()
    ledger = SnapshotLedger(app)
    snapshot = ledger.get_snapshot(snapshot_id)
    if not snapshot:
        return False
    if snapshot.get("kind") != "full" or snapshot.get("mode") != "production":
        return False
    if snapshot.get("state") not in ("VALIDATED", "PUBLISHING", "PUBLISHED"):
        return False
    now_epoch = float(now) if now is not None else time.time()
    promoted = ledger.promote_candidate(snapshot_id, now_epoch)
    ledger.set_day_map(snapshot.get("cycle_date"), snapshot_id,
                       snapshot.get("cycle_key"), snapshot.get("block_number"))
    return promoted


def supersede_old(snapshot_id: str, now=None, rpc=None):
    return maintain_after_validate(snapshot_id, now, rpc)


def sweep(rpc=None, now=None):
    app = get_app_config()
    ledger = SnapshotLedger(app)
    now_epoch = float(now) if now is not None else time.time()
    rpc = rpc or get_rpc()
    outcomes = []
    for entry in ledger.index_entries():
        snapshot = ledger.get_snapshot(entry.get("snapshot_id"))
        if not snapshot:
            ledger.remove_index(entry.get("cycle_key"))
            continue
        state = snapshot.get("state")
        if state in TERMINAL_STATES:
            ledger.remove_index(snapshot.get("cycle_key"))
            outcomes.append({"snapshot_id": snapshot.get("snapshot_id"),
                             "status": "terminal"})
            continue
        if state in ("VALIDATED", "PUBLISHING"):
            result = maintain_after_validate(snapshot["snapshot_id"], now_epoch, rpc=rpc)
        else:
            result = advance(snapshot["snapshot_id"], now_epoch, rpc=rpc)
        outcomes.append({"snapshot_id": snapshot.get("snapshot_id"),
                         "status": (result or {}).get("status")})
    return {"status": "complete", "outcomes": outcomes}


def heartbeat(now, snapshot_id=None, outcome=None):
    app = get_app_config()
    SnapshotLedger(app).heartbeat(now, snapshot_id=snapshot_id, outcome=outcome)
    return {"status": "heartbeat"}
