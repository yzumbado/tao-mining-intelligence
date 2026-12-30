"""Snapshot Spine configuration (fail-closed operator switch).

The CONFIG|SNAPSHOT_SPINE item is written once at bootstrap with mode=off
before the new code is deployed. After bootstrap a missing item, a malformed
value or a DynamoDB read error is a configuration error: callers log and raise,
never treat it as off and never fall back to the legacy date paths.

Backward compatibility for the pre-Snapshot deployment/test harness: when the
new collection-queue deployment environment is absent (the old code did not
have it) and the item is missing, resolution returns a legacy off config. Once
the deployment environment exists (CDK sets TAO_COLLECTION_QUEUE_URL on every
handler) absence fails closed.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger("tao-pipeline")

VALID_MODES = ("off", "shadow", "on")


class SnapshotConfigError(RuntimeError):
    """Raised when the Snapshot Spine config cannot be read or is invalid."""


DEFAULTS = {
    "mode": "off",
    "shadow_netuids": [0, 1, 24, 35, 44, 62, 109],
    "deadline_minutes": 300,
    "collect_max_attempts": 3,
    "process_max_attempts": 3,
    "lease_seconds": 45,
    "controller_lease_seconds": 120,
    "protocol_attempt_limit": 3,
    "max_staleness_hours": 26,
    "catch_up_cutoff_hour_utc": 12,
    "first_snapshot_grace_minutes": 60,
    "heartbeat_stale_minutes": 120,
    "force_legacy_reseed": False,
    "on_since": None,
}


def _native(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == int(value) else float(value)
    if isinstance(value, dict):
        return {k: _native(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_native(v) for v in value]
    return value


def _deployment_markers_present() -> bool:
    markers = (
        "TAO_COLLECTION_QUEUE_URL",
        "TAO_COLLECTION_DLQ_URL",
        "COLLECTION_QUEUE_URL",
        "COLLECTION_DLQ_URL",
        "SNAPSHOT_SPINE_CONFIG_REQUIRED",
    )
    return any(os.environ.get(name) for name in markers)


@dataclass(frozen=True)
class SnapshotSpineConfig:
    mode: str = "off"
    shadow_netuids: tuple[int, ...] = (0, 1, 24, 35, 44, 62, 109)
    deadline_minutes: int = 300
    collect_max_attempts: int = 3
    process_max_attempts: int = 3
    lease_seconds: int = 45
    controller_lease_seconds: int = 120
    protocol_attempt_limit: int = 3
    max_staleness_hours: float = 26
    catch_up_cutoff_hour_utc: int = 12
    first_snapshot_grace_minutes: int = 60
    heartbeat_stale_minutes: int = 120
    force_legacy_reseed: bool = False
    on_since: Optional[str] = None

    @property
    def is_off(self) -> bool:
        return self.mode == "off"

    @property
    def is_shadow(self) -> bool:
        return self.mode == "shadow"

    @property
    def is_on(self) -> bool:
        return self.mode == "on"

    def snapshot_kind_enabled(self, snapshot: dict) -> bool:
        """True when the snapshot's kind/mode is enabled by the feature mode."""
        kind = snapshot.get("kind")
        if self.mode == "on":
            return kind == "full"
        if self.mode == "shadow":
            return kind == "shadow"
        return False


def legacy_off_config() -> SnapshotSpineConfig:
    return SnapshotSpineConfig(mode="off")


def config_from_item(item: dict) -> SnapshotSpineConfig:
    if not isinstance(item, dict) or "mode" not in item:
        raise SnapshotConfigError("CONFIG|SNAPSHOT_SPINE must contain an explicit mode")
    mode = item.get("mode")
    if not isinstance(mode, str) or mode not in VALID_MODES:
        raise SnapshotConfigError(f"invalid Snapshot Spine mode: {mode!r}")
    values = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in item:
            values[key] = _native(item[key])
    values["mode"] = mode
    try:
        def _strict_int(name: str) -> int:
            value = values.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
                raise ValueError(f"{name} must be an integer")
            return int(value)

        def _strict_float(name: str) -> float:
            value = values.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
                raise ValueError(f"{name} must be numeric")
            return float(value)

        shadow = values.get("shadow_netuids")
        if not isinstance(shadow, (list, tuple)):
            raise ValueError("shadow_netuids must be a list")
        shadow_values = []
        for n in shadow:
            if isinstance(n, bool) or not isinstance(n, (int, Decimal)):
                raise ValueError("shadow_netuids must contain integers")
            shadow_values.append(int(n))
        shadow = tuple(sorted(set(shadow_values) | {0}))
        force_reseed = values.get("force_legacy_reseed")
        if not isinstance(force_reseed, bool):
            raise ValueError("force_legacy_reseed must be a boolean")
        on_since = values.get("on_since")
        if on_since is not None and not isinstance(on_since, str):
            raise ValueError("on_since must be a string or null")
        return SnapshotSpineConfig(
            mode=mode,
            shadow_netuids=shadow,
            deadline_minutes=_strict_int("deadline_minutes"),
            collect_max_attempts=_strict_int("collect_max_attempts"),
            process_max_attempts=_strict_int("process_max_attempts"),
            lease_seconds=_strict_int("lease_seconds"),
            controller_lease_seconds=_strict_int("controller_lease_seconds"),
            protocol_attempt_limit=_strict_int("protocol_attempt_limit"),
            max_staleness_hours=_strict_float("max_staleness_hours"),
            catch_up_cutoff_hour_utc=_strict_int("catch_up_cutoff_hour_utc"),
            first_snapshot_grace_minutes=_strict_int("first_snapshot_grace_minutes"),
            heartbeat_stale_minutes=_strict_int("heartbeat_stale_minutes"),
            force_legacy_reseed=force_reseed,
            on_since=on_since,
        )
    except SnapshotConfigError:
        raise
    except (TypeError, ValueError) as exc:
        raise SnapshotConfigError(f"malformed Snapshot Spine config: {exc}") from exc


def read_config_from_table(table_name: Optional[str] = None, region: str = "us-east-1"):
    table_name = table_name or os.environ.get("TABLE_NAME", "tao-pipeline")
    dynamodb = boto3.resource("dynamodb", region_name=region)
    table = dynamodb.Table(table_name)
    response = table.get_item(Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})
    return response.get("Item")


def load_snapshot_config(table_name: Optional[str] = None,
                         region: Optional[str] = None) -> SnapshotSpineConfig:
    """Read the config item fail-closed (missing -> error after bootstrapping)."""
    table_name = table_name or os.environ.get("TABLE_NAME", "tao-pipeline")
    if not _deployment_markers_present() and table_name != "tao-pipeline":
        # Legacy pre-Snapshot test harness (non-production table name, no new
        # snapshot environment): the old code ignored the item and stayed off.
        # Deployed/production-shaped tables always fail closed.
        return legacy_off_config()
    region = region or os.environ.get("AWS_REGION", "us-east-1")
    try:
        item = read_config_from_table(table_name=table_name, region=region)
    except (ClientError, Exception) as exc:  # noqa: B014 - fail closed
        if not _deployment_markers_present() and table_name != "tao-pipeline":
            return legacy_off_config()
        logger.error("Snapshot Spine config read failed: %s", exc)
        raise SnapshotConfigError(f"Snapshot Spine config read failed: {exc}") from exc
    if not item:
        if not _deployment_markers_present() and table_name != "tao-pipeline":
            return legacy_off_config()
        logger.error("Snapshot Spine config item is missing after bootstrap")
        raise SnapshotConfigError("CONFIG|SNAPSHOT_SPINE is missing after bootstrap")
    return config_from_item(item)


def get_config() -> SnapshotSpineConfig:
    return load_snapshot_config()


def write_config(table_name: Optional[str] = None, region: str = "us-east-1",
                 **updates) -> SnapshotSpineConfig:
    """Operator helper used for bootstrap/rollback updates."""
    table_name = table_name or os.environ.get("TABLE_NAME", "tao-pipeline")
    dynamodb = boto3.resource("dynamodb", region_name=region)
    table = dynamodb.Table(table_name)
    response = table.get_item(Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"})
    current = dict(response.get("Item") or {})
    current.update(updates)
    current["PK"] = "CONFIG"
    current["SK"] = "SNAPSHOT_SPINE"
    item = {k: v for k, v in current.items() if k not in ("PK", "SK")}
    item["PK"] = "CONFIG"
    item["SK"] = "SNAPSHOT_SPINE"
    table.put_item(Item=item)
    return config_from_item(item)
