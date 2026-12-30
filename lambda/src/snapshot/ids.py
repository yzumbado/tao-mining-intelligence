"""Snapshot Spine identity and path helpers (pure)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Iterable

WORK_FAMILIES = (
    "metagraph",
    "hyperparameters",
    "alpha-prices",
    "registration-costs",
    "chain-data",
)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def cycle_key(dt_utc: datetime) -> str:
    dt = _as_utc(dt_utc)
    return dt.strftime("%Y%m%dT%HZ")


def cycle_date(cycle_key_value: str) -> str:
    return f"{cycle_key_value[0:4]}-{cycle_key_value[4:6]}-{cycle_key_value[6:8]}"


def make_snapshot_id(cycle_key_value: str, block_number: int) -> str:
    return f"snap-{cycle_key_value}-b{int(block_number)}"


def work_sk(netuid: int) -> str:
    return f"WORK#{int(netuid):04d}"


def expected_sha256(netuids: Iterable[int]) -> str:
    payload = json.dumps(sorted(int(n) for n in netuids), separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def publication_seq(cycle_key_value: str) -> int:
    return int(cycle_key_value[:8] + cycle_key_value[9:11])


def snapshot_prefix(snapshot_id: str) -> str:
    return f"snapshots/{snapshot_id}"


def protocol_key(snapshot_id: str) -> str:
    return f"{snapshot_prefix(snapshot_id)}/protocol.json.gz"


def manifest_key(snapshot_id: str) -> str:
    return f"{snapshot_prefix(snapshot_id)}/manifest.json"


def validation_key(snapshot_id: str) -> str:
    return f"{snapshot_prefix(snapshot_id)}/validation.json"


def derived_key(snapshot_id: str, netuid: int) -> str:
    return f"{snapshot_prefix(snapshot_id)}/derived/metrics/{int(netuid)}.json"


def publication_root(snapshot_id: str) -> str:
    return f"{snapshot_prefix(snapshot_id)}/publication"


def publication_inputs_key(snapshot_id: str) -> str:
    return f"{snapshot_prefix(snapshot_id)}/publication_inputs.json"


def shadow_comparison_key(snapshot_id: str) -> str:
    return f"{snapshot_prefix(snapshot_id)}/shadow_comparison.json"


def shadow_publication_root(snapshot_id: str) -> str:
    return f"{snapshot_prefix(snapshot_id)}/shadow_publication"


def snapshot_raw_key(family: str, snapshot_id: str, netuid: int) -> str:
    return f"snapshot-raw/{snapshot_id}/{family}/{int(netuid)}.json"


def canonical_json_bytes(payload) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
