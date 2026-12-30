"""Snapshot ledger over the existing DynamoDB table (conditional writes)."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError

from src.config import get_config as get_app_config
from src.snapshot import ids
from src.snapshot import config as snapshot_config

logger = logging.getLogger("tao-pipeline")

SNAPSHOT_STATES = {
    "OPEN", "DISPATCHING", "AWAITING_WORKERS", "SEALING", "VALIDATED",
    "PUBLISHING", "PUBLISHED", "SUPERSEDED", "OBSERVED", "SHADOW_COMPLETE",
    "PARTIAL", "INVALID", "FAILED",
}
TERMINAL_STATES = {
    "PUBLISHED", "SUPERSEDED", "OBSERVED", "SHADOW_COMPLETE",
    "PARTIAL", "INVALID", "FAILED",
}
ACTIVE_STATES = {"DISPATCHING", "AWAITING_WORKERS"}
ALLOWED_TRANSITIONS = {
    "OPEN": {"DISPATCHING", "OBSERVED", "FAILED"},
    "DISPATCHING": {"AWAITING_WORKERS", "SEALING"},
    "AWAITING_WORKERS": {"SEALING"},
    "SEALING": {"VALIDATED", "SHADOW_COMPLETE", "PARTIAL", "INVALID"},
    "VALIDATED": {"PUBLISHING", "SUPERSEDED", "INVALID"},
    "PUBLISHING": {"PUBLISHED", "SUPERSEDED", "INVALID"},
}
WORK_TERMINAL_STATES = {"SUCCEEDED", "DEAD_LETTERED"}
NON_RETRYABLE_CODES = {
    "PROTOCOL_SNAPSHOT_MISSING", "PROTOCOL_SHA_MISMATCH", "PROTOCOL_BLOCK_MISMATCH",
    "PROTOCOL_RECORD_MISSING", "RESULT_CONFLICT", "WEIGHT_PARTS_CONFLICT",
    "BLOCK_PIN_VIOLATION", "PROTOCOL_BURN_MISSING", "EMISSION_WEIGHTS_MISSING",
}
LEASE_FIELDS = ("lease_token", "lease_owner", "lease_expires_at", "lease_claimed_at")
CLEAR_LEASE_TO = {
    "VALIDATED", "PUBLISHED", "SUPERSEDED", "OBSERVED", "SHADOW_COMPLETE",
    "PARTIAL", "INVALID", "FAILED",
}


def _native(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == int(value) else float(value)
    if isinstance(value, dict):
        return {k: _native(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_native(v) for v in value]
    return value


def _dynamo_safe(value: Any) -> Any:
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _dynamo_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dynamo_safe(v) for v in value]
    return value


def _iso_from_epoch(now) -> str:
    if isinstance(now, str):
        return now
    if isinstance(now, datetime):
        dt = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return datetime.fromtimestamp(float(now), tz=timezone.utc).isoformat()


def _conditional_error(exc: Exception) -> bool:
    if not isinstance(exc, ClientError):
        return False
    code = exc.response.get("Error", {}).get("Code", "")
    return code in ("ConditionalCheckFailedException", "TransactionCanceledException",
                    "TransactionConflictException", "PreconditionFailed")


class SnapshotLedger:
    def __init__(self, config=None):
        self._config = config or get_app_config()
        self.table_name = self._config.dynamodb.table_name
        self.region = self._config.region
        resource = boto3.resource("dynamodb", region_name=self.region)
        self._table = resource.Table(self.table_name)
        # A plain low-level client (not Table.meta.client, which carries the
        # resource's high-level transformations) is required for TransactWriteItems.
        self._client = boto3.client("dynamodb", region_name=self.region)

    # ------------------------------------------------------------------
    # Config / simple reads
    # ------------------------------------------------------------------
    def get_config(self):
        return snapshot_config.load_snapshot_config(table_name=self.table_name,
                                                    region=self.region)

    def _lease_seconds(self) -> int:
        try:
            return self.get_config().lease_seconds
        except Exception:
            return 45

    def _get(self, pk: str, sk: str) -> Optional[dict]:
        item = self._table.get_item(
            Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
        return _native(item) if item else None

    def get_snapshot(self, snapshot_id: str) -> Optional[dict]:
        return self._get(f"SNAPSHOT#{snapshot_id}", "META")

    def get_work(self, snapshot_id: str, netuid: int) -> Optional[dict]:
        return self._get(f"SNAPSHOT#{snapshot_id}", ids.work_sk(netuid))

    def get_cycle(self, cycle_key: str) -> Optional[dict]:
        return self._get(f"SNAPSHOT_CYCLE#{cycle_key}", "META")

    def get_pointer(self) -> Optional[dict]:
        return self._get("SNAPSHOT_POINTER", "CURRENT")

    def get_candidate(self) -> Optional[dict]:
        return self._get("SNAPSHOT_CANDIDATE", "LATEST")

    def get_day_map(self, cycle_date: str) -> Optional[dict]:
        return self._get(f"SNAPSHOT_DAY#{cycle_date}", "META")

    def get_heartbeat(self) -> Optional[dict]:
        return self._get("SNAPSHOT_CONTROL", "HEARTBEAT")

    def get_publication(self, snapshot_id: str) -> Optional[dict]:
        return self._get(f"SNAPSHOT#{snapshot_id}", "PUBLICATION")

    def query_work(self, snapshot_id: str) -> list[dict]:
        items = []
        kwargs = {
            "KeyConditionExpression": "PK = :pk",
            "ExpressionAttributeValues": {":pk": f"SNAPSHOT#{snapshot_id}"},
            "ConsistentRead": True,
        }
        while True:
            response = self._table.query(**kwargs)
            items.extend(response.get("Items", []))
            last = response.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        works = [_native(i) for i in items if str(i.get("SK", "")).startswith("WORK#")]
        works.sort(key=lambda w: int(w.get("netuid", 0)))
        return works

    def index_entries(self) -> list[dict]:
        items = []
        kwargs = {
            "KeyConditionExpression": "PK = :pk",
            "ExpressionAttributeValues": {":pk": "SNAPSHOT_INDEX"},
            "ConsistentRead": True,
        }
        while True:
            response = self._table.query(**kwargs)
            items.extend(response.get("Items", []))
            last = response.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        return [_native(i) for i in items]

    def list_open(self) -> list[dict]:
        snapshots = []
        for entry in self.index_entries():
            snap = self.get_snapshot(entry.get("snapshot_id"))
            if snap is not None:
                snapshots.append(snap)
        snapshots.sort(key=lambda s: s.get("cycle_key", ""))
        return snapshots

    def remove_index(self, cycle_key: str) -> bool:
        try:
            self._table.delete_item(Key={"PK": "SNAPSHOT_INDEX", "SK": cycle_key})
            return True
        except ClientError:
            return False

    # ------------------------------------------------------------------
    # Open cycle
    # ------------------------------------------------------------------
    def open_cycle(self, cycle_key: str, kind: str, expected_netuids,
                   expected_sha256: str, deadline_at: int, attach_full_day: bool,
                   pin=None, block_number: Optional[int] = None,
                   block_hash: Optional[str] = None,
                   block_timestamp: Optional[str] = None,
                   spec_version: Any = None, created_at: Optional[str] = None,
                   previous_snapshot_id: Optional[str] = None,
                   **kwargs):
        if pin is not None:
            block_number = pin.number
            block_hash = pin.hash
            block_timestamp = pin.timestamp
            spec_version = pin.spec_version
        if block_number is None or block_hash is None:
            raise ValueError("block pin is required")
        cycle_date = ids.cycle_date(cycle_key)
        snapshot_id = ids.make_snapshot_id(cycle_key, block_number)
        expected = sorted({int(n) for n in (expected_netuids or [])})
        if expected_sha256 is None:
            expected_sha256 = ids.expected_sha256(expected)
        if created_at is None:
            created_at = f"{cycle_date}T{cycle_key[9:11]}:00:00+00:00"
        mode = "shadow" if kind == "shadow" else "production"
        publish_eligible = kind == "full" and mode == "production"
        record = {
            "PK": f"SNAPSHOT#{snapshot_id}",
            "SK": "META",
            "snapshot_id": snapshot_id,
            "cycle_key": cycle_key,
            "cycle_date": cycle_date,
            "kind": kind,
            "mode": mode,
            "state": "OPEN",
            "state_entered_at": created_at,
            "updated_at": created_at,
            "state_version": 0,
            "block_number": int(block_number),
            "block_hash": block_hash,
            "block_timestamp": block_timestamp,
            "spec_version": spec_version,
            "created_at": created_at,
            "protocol_key": ids.protocol_key(snapshot_id),
            "protocol_captured_at": created_at,
            "expected_count": len(expected),
            "expected_sha256": expected_sha256,
            "expected_netuids": expected,
            "succeeded_count": 0,
            "failed_count": 0,
            "collected_count": 0,
            "attempt_count": 0,
            "deadline_at": int(deadline_at),
            "publication_seq": ids.publication_seq(cycle_key),
            "publish_eligible": publish_eligible,
            "shadow": kind == "shadow",
        }
        if previous_snapshot_id is not None:
            record["previous_snapshot_id"] = previous_snapshot_id
        record = {k: v for k, v in record.items() if v is not None}
        cycle_item = {
            "PK": f"SNAPSHOT_CYCLE#{cycle_key}", "SK": "META",
            "snapshot_id": snapshot_id, "cycle_key": cycle_key,
        }
        index_item = {
            "PK": "SNAPSHOT_INDEX", "SK": cycle_key,
            "snapshot_id": snapshot_id, "cycle_key": cycle_key,
        }
        items = [
            {"Put": {"TableName": self.table_name,
                     "Item": {k: _serialize(v) for k, v in record.items()},
                     "ConditionExpression": "attribute_not_exists(PK)"}},
            {"Put": {"TableName": self.table_name,
                     "Item": {k: _serialize(v) for k, v in cycle_item.items()},
                     "ConditionExpression": "attribute_not_exists(PK)"}},
            {"Put": {"TableName": self.table_name,
                     "Item": {k: _serialize(v) for k, v in index_item.items()},
                     "ConditionExpression": "attribute_not_exists(PK)"}},
        ]
        if attach_full_day:
            full_day = {
                "PK": f"FULL_DAY#{cycle_date}", "SK": "META",
                "snapshot_id": snapshot_id, "cycle_key": cycle_key,
            }
            items.append({"Put": {"TableName": self.table_name,
                                  "Item": {k: _serialize(v) for k, v in full_day.items()},
                                  "ConditionExpression": "attribute_not_exists(PK)"}})
        try:
            self._client.transact_write_items(TransactItems=items)
            return snapshot_id, True
        except ClientError as exc:
            if not _conditional_error(exc):
                raise
            cycle = self.get_cycle(cycle_key)
            if cycle and cycle.get("snapshot_id"):
                return cycle["snapshot_id"], False
            return None, False

    # ------------------------------------------------------------------
    # Controller lease / publish claim / transitions
    # ------------------------------------------------------------------
    def claim_controller(self, snapshot_id: str, token: str, owner: str,
                         now, ttl: int = 120) -> bool:
        expires = int(now) + int(ttl)
        names = {
            "#state": "state", "#lease_token": "lease_token",
            "#lease_owner": "lease_owner", "#lease_expires_at": "lease_expires_at",
            "#lease_claimed_at": "lease_claimed_at", "#updated_at": "updated_at",
        }
        set_base = ("SET #state = #state, #lease_token = :tok, #lease_owner = :owner, "
                    "#lease_expires_at = :expires, #lease_claimed_at = :now, "
                    "#updated_at = :now")
        # OPEN: claim is the protocol attempt (increments attempt_count).
        open_update = ("SET #state = #state, #lease_token = :tok, #lease_owner = :owner, "
                       "#lease_expires_at = :expires, #lease_claimed_at = :now, "
                       "#updated_at = :now, attempt_count = if_not_exists(attempt_count, :zero) + :one")
        open_values = {
            ":open": "OPEN", ":tok": token, ":owner": owner,
            ":expires": expires, ":now": int(now), ":zero": 0, ":one": 1,
        }
        try:
            self._table.update_item(
                Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"},
                UpdateExpression=open_update,
                ConditionExpression=(
                    "#state = :open AND (attribute_not_exists(#lease_token) OR #lease_expires_at < :now)"),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=open_values,
            )
            return True
        except ClientError as exc:
            if not _conditional_error(exc):
                raise
        other_names = {
            "#state": "state", "#lease_token": "lease_token",
            "#lease_owner": "lease_owner", "#lease_expires_at": "lease_expires_at",
            "#lease_claimed_at": "lease_claimed_at", "#updated_at": "updated_at",
        }
        other_values = {
            ":dispatching": "DISPATCHING", ":awaiting": "AWAITING_WORKERS",
            ":sealing": "SEALING", ":tok": token, ":owner": owner,
            ":expires": expires, ":now": int(now),
        }
        try:
            self._table.update_item(
                Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"},
                UpdateExpression=set_base,
                ConditionExpression=(
                    "#state IN (:dispatching, :awaiting, :sealing) AND "
                    "(attribute_not_exists(#lease_token) OR #lease_expires_at < :now)"),
                ExpressionAttributeNames=other_names,
                ExpressionAttributeValues=other_values,
            )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def release_controller(self, snapshot_id: str, token: str) -> bool:
        try:
            self._table.update_item(
                Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"},
                UpdateExpression="REMOVE lease_token, lease_owner, lease_expires_at, lease_claimed_at",
                ConditionExpression="lease_token = :tok",
                ExpressionAttributeValues={":tok": token},
            )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def claim_publish(self, snapshot_id: str, token: str, owner: str,
                      now, ttl: int = 120) -> bool:
        expires = int(now) + int(ttl)
        first_names = {
            "#state": "state",
            "#lease_token": "lease_token",
            "#lease_owner": "lease_owner",
            "#lease_expires_at": "lease_expires_at",
            "#lease_claimed_at": "lease_claimed_at",
            "#updated_at": "updated_at",
            "#started": "publication_started_at",
            "#attempts": "publication_attempts",
            "#sv": "state_version",
        }
        first_values = {
            ":validated": "VALIDATED", ":publishing": "PUBLISHING",
            ":tok": token, ":owner": owner, ":expires": expires,
            ":now": int(now), ":started": _iso_from_epoch(now),
            ":zero": 0, ":one": 1, ":iso": _iso_from_epoch(now),
        }
        try:
            self._table.update_item(
                Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"},
                UpdateExpression=(
                    "SET #state = :publishing, #lease_token = :tok, #lease_owner = :owner, "
                    "#lease_expires_at = :expires, #lease_claimed_at = :now, #updated_at = :iso, "
                    "#attempts = if_not_exists(#attempts, :zero) + :one, "
                    "#started = if_not_exists(#started, :started), "
                    "#sv = if_not_exists(#sv, :zero) + :one"),
                ConditionExpression="#state = :validated",
                ExpressionAttributeNames=first_names,
                ExpressionAttributeValues=first_values,
            )
            return True
        except ClientError as exc:
            if not _conditional_error(exc):
                raise
        second_names = {
            "#state": "state", "#lease_token": "lease_token",
            "#lease_owner": "lease_owner", "#lease_expires_at": "lease_expires_at",
            "#lease_claimed_at": "lease_claimed_at", "#updated_at": "updated_at",
            "#attempts": "publication_attempts",
        }
        second_values = {
            ":publishing": "PUBLISHING", ":tok": token, ":owner": owner,
            ":expires": expires, ":now": int(now), ":zero": 0, ":one": 1,
            ":iso": _iso_from_epoch(now),
        }
        try:
            self._table.update_item(
                Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"},
                UpdateExpression=(
                    "SET #state = :publishing, #lease_token = :tok, #lease_owner = :owner, "
                    "#lease_expires_at = :expires, #lease_claimed_at = :iso, #updated_at = :iso, "
                    "#attempts = if_not_exists(#attempts, :zero) + :one"),
                ConditionExpression=(
                    "#state = :publishing AND attribute_exists(#lease_expires_at) "
                    "AND #lease_expires_at < :now"),
                ExpressionAttributeNames=second_names,
                ExpressionAttributeValues=second_values,
            )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def transition(self, snapshot_id: str, from_states, to_state: str,
                   token: Optional[str] = None, set_fields: Optional[dict] = None,
                   extra_condition: Optional[str] = None,
                   extra_values: Optional[dict] = None,
                   pointer_guard_snapshot_id: Optional[str] = None) -> bool:
        snapshot = self.get_snapshot(snapshot_id)
        if not snapshot:
            return False
        from_states = list(from_states or [])
        if snapshot.get("state") not in from_states:
            return False
        if token is not None and snapshot.get("lease_token") != token:
            return False
        allowed = ALLOWED_TRANSITIONS.get(snapshot.get("state"), set())
        if to_state not in allowed:
            return False
        names = {"#state": "state", "#sv": "state_version"}
        values = {":to_state": to_state, ":zero": 0, ":one": 1}
        for index, state in enumerate(from_states):
            values[f":from{index}"] = state
        condition_parts = ["#state IN (" + ", ".join(
            f":from{i}" for i in range(len(from_states))) + ")"]
        if token is not None:
            condition_parts.append("#lease_token = :tok")
            values[":tok"] = token
            names["#lease_token"] = "lease_token"
        if extra_condition:
            condition_parts.append(f"({extra_condition})")
            for key, value in (extra_values or {}).items():
                values[key] = value
        set_parts = ["#state = :to_state",
                     "#sv = if_not_exists(#sv, :zero) + :one"]
        for index, (field, value) in enumerate((set_fields or {}).items()):
            if value is None:
                continue
            name_key = f"#set{index}"
            value_key = f":set{index}"
            names[name_key] = field
            values[value_key] = _dynamo_safe(value)
            set_parts.append(f"{name_key} = {value_key}")
        remove_parts = []
        if to_state in CLEAR_LEASE_TO:
            for field in ("lease_token", "lease_owner", "lease_expires_at",
                          "lease_claimed_at"):
                names[f"#rem_{field}"] = field
                remove_parts.append(f"#rem_{field}")
        update_expression = "SET " + ", ".join(set_parts)
        if remove_parts:
            update_expression += " REMOVE " + ", ".join(remove_parts)
        update_item = {
            "TableName": self.table_name,
            "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
            "UpdateExpression": update_expression,
            "ConditionExpression": " AND ".join(condition_parts),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": {k: _serialize(v) for k, v in values.items()},
        }
        try:
            if to_state in TERMINAL_STATES:
                cycle_key = snapshot.get("cycle_key")
                transact = [{"Update": update_item}]
                if pointer_guard_snapshot_id is not None:
                    transact.append({"ConditionCheck": {
                        "TableName": self.table_name,
                        "Key": {"PK": {"S": "SNAPSHOT_POINTER"},
                                "SK": {"S": "CURRENT"}},
                        "ConditionExpression": "snapshot_id = :guard_sid",
                        "ExpressionAttributeValues": {
                            ":guard_sid": _serialize(pointer_guard_snapshot_id)},
                    }})
                if cycle_key:
                    transact.append({"Delete": {
                        "TableName": self.table_name,
                        "Key": {"PK": {"S": "SNAPSHOT_INDEX"},
                                "SK": {"S": cycle_key}},
                    }})
                self._client.transact_write_items(TransactItems=transact)
            else:
                self._table.update_item(
                    Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"},
                    UpdateExpression=update_expression,
                    ConditionExpression=" AND ".join(condition_parts),
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=values,
                )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    # ------------------------------------------------------------------
    # Work units
    # ------------------------------------------------------------------
    def ensure_work_units(self, snapshot_id: str, netuids, collect_max_attempts: int = 3,
                          process_max_attempts: int = 3) -> int:
        snapshot = self.get_snapshot(snapshot_id)
        if not snapshot:
            return 0
        created = 0
        for netuid in sorted({int(n) for n in netuids}):
            item = {
                "PK": f"SNAPSHOT#{snapshot_id}", "SK": ids.work_sk(netuid),
                "snapshot_id": snapshot_id, "netuid": int(netuid),
                "state": "PENDING",
                "collect_attempts": 0,
                "collect_max_attempts": int(collect_max_attempts),
                "process_attempts": 0,
                "process_max_attempts": int(process_max_attempts),
                "dispatch_count": 0,
                "dlq_sent": False,
                "source_block_number": snapshot.get("block_number"),
                "block_hash": snapshot.get("block_hash"),
            }
            try:
                self._table.put_item(Item=item,
                                     ConditionExpression="attribute_not_exists(PK)")
                created += 1
            except ClientError as exc:
                if not _conditional_error(exc):
                    raise
        return created

    def _claim_stage(self, snapshot_id: str, netuid: int, token: str, owner: str,
                     now, stage: str) -> bool:
        now_int = int(now)
        ttl = self._lease_seconds()
        expires = now_int + ttl
        if stage == "collect":
            active_states = ("PENDING", "COLLECT_RETRY_WAIT", "COLLECTING")
            pending, retry, running = active_states
            retry_state = "collect_retry_wait_state"
            claim_state = "COLLECTING"
            attempts_field, max_field = "collect_attempts", "collect_max_attempts"
            claimed_field = "collect_claimed_at"
        else:
            pending, retry, running = ("COLLECTED", "PROCESS_RETRY_WAIT", "PROCESSING")
            claim_state = "PROCESSING"
            attempts_field, max_field = "process_attempts", "process_max_attempts"
            claimed_field = "process_claimed_at"
        names = {
            "#state": "state", "#next_attempt_at": "next_attempt_at",
            "#lease_expires_at": "lease_expires_at",
            "#attempts": attempts_field, "#max": max_field,
            "#lease_token": "lease_token", "#lease_owner": "lease_owner",
            "#claimed": claimed_field, "#updated_at": "updated_at",
        }
        values = {
            ":pending": pending, ":retry": retry, ":running": running,
            ":claim": claim_state, ":tok": token, ":owner": owner,
            ":expires": expires, ":now": now_int, ":one": 1,
        }
        condition = (
            "((#state = :pending) OR (#state = :retry AND #next_attempt_at <= :now) "
            "OR (#state = :running AND #lease_expires_at < :now)) "
            "AND #attempts < #max")
        update = (
            "SET #state = :claim, #lease_token = :tok, #lease_owner = :owner, "
            "#lease_expires_at = :expires, #attempts = #attempts + :one, "
            "#claimed = :now, #updated_at = :now")
        transact = [
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": ids.work_sk(netuid)}},
                "UpdateExpression": update,
                "ConditionExpression": condition,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {k: _serialize(v) for k, v in values.items()},
            }},
            {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
                "ConditionExpression": "#state IN (:dispatching, :awaiting)",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":dispatching": _serialize("DISPATCHING"),
                    ":awaiting": _serialize("AWAITING_WORKERS"),
                },
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=transact)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def claim_collect(self, snapshot_id: str, netuid: int, token: str,
                      owner: str, now) -> bool:
        return self._claim_stage(snapshot_id, netuid, token, owner, now, "collect")

    def claim_process(self, snapshot_id: str, netuid: int, token: str,
                      owner: str, now) -> bool:
        return self._claim_stage(snapshot_id, netuid, token, owner, now, "process")

    def _complete_stage(self, snapshot_id: str, netuid: int, token: str,
                        sha: str, now, timestamp_field: str, timestamp_value: str,
                        stage: str) -> bool:
        if stage == "collect":
            running_state, done_state = "COLLECTING", "COLLECTED"
            sha_field, counter = "raw_sha256", "collected_count"
        else:
            running_state, done_state = "PROCESSING", "SUCCEEDED"
            sha_field, counter = "derived_sha256", "succeeded_count"
        update = (
            f"SET #state = :done, {sha_field} = :sha, {timestamp_field} = :ts, "
            "updated_at = :now, #next_attempt_at = :now "
            "REMOVE lease_token, lease_owner, lease_expires_at, lease_claimed_at")
        # next_attempt_at may not exist; SET creates it only if needed. Use REMOVE instead.
        update = (
            f"SET #state = :done, {sha_field} = :sha, {timestamp_field} = :ts, "
            "updated_at = :now "
            "REMOVE lease_token, lease_owner, lease_expires_at, lease_claimed_at")
        transact = [
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": ids.work_sk(netuid)}},
                "UpdateExpression": update,
                "ConditionExpression": "#state = :running AND lease_token = :tok",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":done": _serialize(done_state),
                    ":running": _serialize(running_state),
                    ":sha": _serialize(sha),
                    ":ts": _serialize(timestamp_value),
                    ":now": _serialize(int(now)),
                    ":tok": _serialize(token),
                },
            }},
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
                "UpdateExpression": f"ADD {counter} :one",
                "ConditionExpression": "#state IN (:dispatching, :awaiting)",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":one": _serialize(1),
                    ":dispatching": _serialize("DISPATCHING"),
                    ":awaiting": _serialize("AWAITING_WORKERS"),
                },
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=transact)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def complete_collect(self, snapshot_id: str, netuid: int, token: str, sha: str,
                         now, collected_at: str) -> bool:
        return self._complete_stage(snapshot_id, netuid, token, sha, now,
                                    "collected_at", collected_at, "collect")

    def complete_process(self, snapshot_id: str, netuid: int, token: str, sha: str,
                         now, processed_at: str) -> bool:
        return self._complete_stage(snapshot_id, netuid, token, sha, now,
                                    "processed_at", processed_at, "process")

    def retry_wait(self, snapshot_id: str, netuid: int, *, stage: str, token: str,
                   now, delay_seconds: int, error_code: str,
                   error_message: str = "") -> bool:
        now_int = int(now)
        if stage == "collect":
            running_state, retry_state = "COLLECTING", "COLLECT_RETRY_WAIT"
            attempts_field, max_field = "collect_attempts", "collect_max_attempts"
        else:
            running_state, retry_state = "PROCESSING", "PROCESS_RETRY_WAIT"
            attempts_field, max_field = "process_attempts", "process_max_attempts"
        names = {
            "#state": "state", "#attempts": attempts_field, "#max": max_field,
            "#next_attempt_at": "next_attempt_at",
        }
        values = {
            ":running": running_state, ":retry": retry_state, ":tok": token,
            ":now": now_int, ":next": now_int + int(delay_seconds),
            ":code": error_code, ":message": str(error_message or ""),
        }
        condition = (
            "#state = :running AND lease_token = :tok AND #attempts < #max")
        update = (
            "SET #state = :retry, #next_attempt_at = :next, "
            "last_error_code = :code, last_error_message = :message, "
            "last_error_at = :now, updated_at = :now "
            "REMOVE lease_token, lease_owner, lease_expires_at, lease_claimed_at")
        transact = [
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": ids.work_sk(netuid)}},
                "UpdateExpression": update,
                "ConditionExpression": condition,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {k: _serialize(v) for k, v in values.items()},
            }},
            {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
                "ConditionExpression": "#state IN (:dispatching, :awaiting)",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":dispatching": _serialize("DISPATCHING"),
                    ":awaiting": _serialize("AWAITING_WORKERS"),
                },
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=transact)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def dead_letter(self, snapshot_id: str, netuid: int, token: str, *,
                    failure_code: str, failure_source: str, now) -> bool:
        if failure_source == "processor":
            running, attempts, max_field = "PROCESSING", "process_attempts", "process_max_attempts"
        else:
            running, attempts, max_field = "COLLECTING", "collect_attempts", "collect_max_attempts"
        names = {
            "#state": "state", "#attempts": attempts, "#max": max_field,
            "#failure_code": "failure_code",
        }
        values = {
            ":running": running, ":tok": token, ":dead": "DEAD_LETTERED",
            ":fc": failure_code, ":src": failure_source, ":now": int(now),
            ":false": False,
        }
        nonretry_clauses = []
        for index, code in enumerate(sorted(NON_RETRYABLE_CODES)):
            values[f":nr{index}"] = code
            nonretry_clauses.append(f":nr{index}")
        condition = (
            "#state = :running AND lease_token = :tok AND "
            f"(#attempts >= #max OR :fc IN ({', '.join(nonretry_clauses)}))")
        update = (
            "SET #state = :dead, #failure_code = :fc, failure_source = :src, "
            "failure_at = :now, dlq_sent = :false, updated_at = :now "
            "REMOVE lease_token, lease_owner, lease_expires_at, lease_claimed_at")
        transact = [
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": ids.work_sk(netuid)}},
                "UpdateExpression": update,
                "ConditionExpression": condition,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {k: _serialize(v) for k, v in values.items()},
            }},
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
                "UpdateExpression": "ADD failed_count :one",
                "ConditionExpression": "#state IN (:dispatching, :awaiting)",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":one": _serialize(1),
                    ":dispatching": _serialize("DISPATCHING"),
                    ":awaiting": _serialize("AWAITING_WORKERS"),
                },
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=transact)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def _deadline_mark_one(self, snapshot_id: str, netuid: int,
                           observed_state: str, now) -> bool:
        transact = [
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": ids.work_sk(netuid)}},
                "UpdateExpression": (
                    "SET #state = :dead, failure_code = :fc, failure_source = :src, "
                    "failure_at = :now, updated_at = :now "
                    "REMOVE lease_token, lease_owner, lease_expires_at, lease_claimed_at"),
                "ConditionExpression": "#state = :observed",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":dead": _serialize("DEAD_LETTERED"),
                    ":observed": _serialize(observed_state),
                    ":fc": _serialize("deadline_exceeded"),
                    ":src": _serialize("deadline"),
                    ":now": _serialize(int(now)),
                },
            }},
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
                "UpdateExpression": "ADD failed_count :one",
                "ConditionExpression": "#state = :sealing",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":one": _serialize(1),
                    ":sealing": _serialize("SEALING"),
                },
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=transact)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def deadline_mark(self, snapshot_id: str, now) -> int:
        marked = 0
        for _attempt in range(500):
            works = self.query_work(snapshot_id)
            nonterminal = [w for w in works
                           if w.get("state") not in WORK_TERMINAL_STATES]
            if not nonterminal:
                break
            progressed = False
            for work in nonterminal:
                ok = self._deadline_mark_one(snapshot_id, int(work["netuid"]),
                                             work["state"], now)
                if ok:
                    marked += 1
                    progressed = True
            if not progressed:
                # Re-query once more; a condition conflict may have been caused
                # by a state change which is now actionable.
                works = self.query_work(snapshot_id)
                if not [w for w in works if w.get("state") not in WORK_TERMINAL_STATES]:
                    break
        return marked

    # Alias used by the contract search in tests.
    mark_deadline = deadline_mark

    def mark_process_dispatched(self, snapshot_id: str, netuid: int, now) -> bool:
        transact = [
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": ids.work_sk(netuid)}},
                "UpdateExpression": "SET process_dispatched_at = :ts",
                "ExpressionAttributeValues": {":ts": _serialize(_iso_from_epoch(now))},
            }},
            {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
                "ConditionExpression": "#state IN (:dispatching, :awaiting)",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":dispatching": _serialize("DISPATCHING"),
                    ":awaiting": _serialize("AWAITING_WORKERS"),
                },
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=transact)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def mark_dispatched(self, snapshot_id: str, netuid: int, now) -> bool:
        transact = [
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": ids.work_sk(netuid)}},
                "UpdateExpression": "ADD dispatch_count :one SET dispatched_at = :ts",
                "ConditionExpression": "#state <> :succeeded AND #state <> :dead",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":one": _serialize(1),
                    ":ts": _serialize(_iso_from_epoch(now)),
                    ":succeeded": _serialize("SUCCEEDED"),
                    ":dead": _serialize("DEAD_LETTERED"),
                },
            }},
            {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
                "ConditionExpression": "#state IN (:dispatching, :awaiting)",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":dispatching": _serialize("DISPATCHING"),
                    ":awaiting": _serialize("AWAITING_WORKERS"),
                },
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=transact)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def mark_dlq_sent(self, snapshot_id: str, netuid: int) -> bool:
        try:
            self._table.update_item(
                Key={"PK": f"SNAPSHOT#{snapshot_id}", "SK": ids.work_sk(netuid)},
                UpdateExpression="SET dlq_sent = :true",
                ConditionExpression="#state = :dead",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={":true": True, ":dead": "DEAD_LETTERED"},
            )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def _update_work_fields(self, snapshot_id: str, netuid: int, fields: dict) -> bool:
        if not fields:
            return True
        names = {}
        values = {}
        clauses = []
        for index, (field, value) in enumerate(fields.items()):
            names[f"#f{index}"] = field
            values[f":v{index}"] = _dynamo_safe(value)
            clauses.append(f"#f{index} = :v{index}")
        transact = [
            {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"},
                        "SK": {"S": ids.work_sk(netuid)}},
                "UpdateExpression": "SET " + ", ".join(clauses),
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {
                    k: _serialize(v) for k, v in values.items()},
            }},
            {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": {"S": f"SNAPSHOT#{snapshot_id}"}, "SK": {"S": "META"}},
                "ConditionExpression": "#state IN (:dispatching, :awaiting)",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":dispatching": _serialize("DISPATCHING"),
                    ":awaiting": _serialize("AWAITING_WORKERS"),
                },
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=transact)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    # ------------------------------------------------------------------
    # Candidate / day map / pointer / publication helpers
    # ------------------------------------------------------------------
    def promote_candidate(self, snapshot_id: str, now=None) -> bool:
        snapshot = self.get_snapshot(snapshot_id)
        if not snapshot:
            return False
        if snapshot.get("kind") != "full" or snapshot.get("mode") != "production":
            return False
        if snapshot.get("state") not in ("VALIDATED", "PUBLISHING", "PUBLISHED"):
            return False
        current = self.get_candidate()
        if current and current.get("snapshot_id") == snapshot_id:
            return True
        if current and current.get("cycle_key", "") >= snapshot.get("cycle_key", ""):
            return False
        validated_at = snapshot.get("sealed_at") or _iso_from_epoch(now or 0)
        try:
            self._table.update_item(
                Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"},
                UpdateExpression=(
                    "SET snapshot_id = :sid, cycle_key = :ck, validated_at = :at"),
                ConditionExpression=(
                    "attribute_not_exists(cycle_key) OR cycle_key < :ck"),
                ExpressionAttributeValues={
                    ":sid": snapshot_id,
                    ":ck": snapshot.get("cycle_key"),
                    ":at": validated_at,
                },
            )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    set_candidate = promote_candidate

    def set_day_map(self, cycle_date: str, snapshot_id: str,
                    cycle_key: str, block_number: int) -> bool:
        try:
            self._table.put_item(
                Item={
                    "PK": f"SNAPSHOT_DAY#{cycle_date}", "SK": "META",
                    "snapshot_id": snapshot_id, "cycle_key": cycle_key,
                    "block_number": int(block_number),
                },
                ConditionExpression=(
                    "attribute_not_exists(PK) OR cycle_key < :ck"),
                ExpressionAttributeValues={":ck": cycle_key},
            )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def clear_candidate_if(self, snapshot_id: str) -> bool:
        try:
            self._table.delete_item(
                Key={"PK": "SNAPSHOT_CANDIDATE", "SK": "LATEST"},
                ConditionExpression="snapshot_id = :sid",
                ExpressionAttributeValues={":sid": snapshot_id},
            )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def flip_pointer(self, snapshot_id: str, now=None,
                     publication_sha256: Optional[str] = None) -> bool:
        snapshot = self.get_snapshot(snapshot_id)
        if not snapshot:
            return False
        cycle_key = snapshot.get("cycle_key")
        published_at = (snapshot.get("publication_started_at")
                        or snapshot.get("published_at")
                        or _iso_from_epoch(now or 0))
        sha = publication_sha256 or snapshot.get("publication_sha256") or ""
        try:
            self._table.update_item(
                Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"},
                UpdateExpression=(
                    "SET snapshot_id = :sid, cycle_key = :ck, publication_seq = :seq, "
                    "block_number = :bn, block_hash = :bh, published_at = :at, "
                    "publication_sha256 = :sha"),
                ConditionExpression=(
                    "attribute_not_exists(cycle_key) OR cycle_key < :ck"),
                ExpressionAttributeValues={
                    ":sid": snapshot_id,
                    ":ck": cycle_key,
                    ":seq": int(snapshot.get("publication_seq") or ids.publication_seq(cycle_key)),
                    ":bn": int(snapshot.get("block_number")),
                    ":bh": snapshot.get("block_hash"),
                    ":at": published_at,
                    ":sha": sha,
                },
            )
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def update_snapshot_fields(self, snapshot_id: str, fields: dict,
                               condition_state: Optional[str] = None) -> bool:
        if not fields:
            return True
        names = {}
        values = {}
        clauses = []
        for index, (field, value) in enumerate(fields.items()):
            if value is None:
                continue
            names[f"#f{index}"] = field
            values[f":v{index}"] = _dynamo_safe(value)
            clauses.append(f"#f{index} = :v{index}")
        if not clauses:
            return True
        kwargs = {
            "Key": {"PK": f"SNAPSHOT#{snapshot_id}", "SK": "META"},
            "UpdateExpression": "SET " + ", ".join(clauses),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }
        if condition_state:
            names["#state"] = "state"
            values[":state"] = condition_state
            kwargs["ConditionExpression"] = "#state = :state"
        try:
            self._table.update_item(**kwargs)
            return True
        except ClientError as exc:
            if _conditional_error(exc):
                return False
            raise

    def set_publication_inputs(self, snapshot_id: str, key: str, sha: str) -> bool:
        return self.update_snapshot_fields(snapshot_id, {
            "publication_inputs_key": key,
            "publication_inputs_sha256": sha,
        })

    def put_publication(self, snapshot_id: str, record: dict) -> None:
        item = dict(record)
        item["PK"] = f"SNAPSHOT#{snapshot_id}"
        item["SK"] = "PUBLICATION"
        self._table.put_item(Item=_dynamo_safe(item))

    def heartbeat(self, now, snapshot_id: Optional[str] = None,
                  outcome: Optional[str] = None) -> None:
        item = {
            "PK": "SNAPSHOT_CONTROL", "SK": "HEARTBEAT",
            "last_tick_at": _iso_from_epoch(now),
        }
        if snapshot_id is not None:
            item["snapshot_id"] = snapshot_id
        if outcome is not None:
            item["outcome"] = outcome
        self._table.put_item(Item=item)

    def set_shadow_latest(self, snapshot_id: str, cycle_key: str,
                          cycle_date: str) -> None:
        self._table.put_item(Item={
            "PK": "SNAPSHOT_SHADOW", "SK": "LATEST",
            "snapshot_id": snapshot_id, "cycle_key": cycle_key,
            "cycle_date": cycle_date,
        })

    def get_shadow_latest(self) -> Optional[dict]:
        return self._get("SNAPSHOT_SHADOW", "LATEST")

    def set_latest_attempt(self, record: dict) -> None:
        item = dict(record)
        item["PK"] = "SNAPSHOT_CONTROL"
        item["SK"] = "LATEST_ATTEMPT"
        self._table.put_item(Item=_dynamo_safe(item))

    def get_latest_attempt(self) -> Optional[dict]:
        return self._get("SNAPSHOT_CONTROL", "LATEST_ATTEMPT")


def _serialize(value: Any) -> Any:
    """Convert a Python value into a DynamoDB low-level AttributeValue."""
    from boto3.dynamodb.types import TypeSerializer
    return TypeSerializer().serialize(_dynamo_safe(value))
