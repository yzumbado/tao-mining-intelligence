"""DynamoDB item-size accounting and the RANKING|LATEST trim guard.

AWS DynamoDB on-demand item size accounting (CapacityUnitCalculations):

- a string costs its UTF-8 byte length;
- a boolean or null costs 1 byte;
- a number costs ceil(significant digits / 2) + 1 bytes, where significant
  digits are `len(Decimal(str(value)).normalize().as_tuple().digits)`
  (zero has one significant digit, so it costs 2 bytes);
- a Map or List costs 3 bytes for the container once, plus the attribute name
  bytes, plus 1 byte per element, plus the nested element sizes. Map keys are
  the element names and count in the element size.

The estimator is pure and is also used to enforce the soft limit: a
RANKING|LATEST write is allowed only at or below 368,640 bytes (90% of the
409,600 byte AWS item limit). There is no write band between the soft and the
hard limit: after the full trim ladder, an item still over the soft limit
raises RankingItemTooLarge and no put_item is attempted.
"""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any


# AWS hard item limit (approximate for the number estimate) and the enforced
# soft boundary (90%).
DDB_MAX_ITEM_BYTES = 409_600
RANKING_SOFT_LIMIT_BYTES = 368_640

# Fixed trim ladder, in order. Each entry is the id recorded in
# ranking_trimmed_fields when it actually removed something.
TRIM_LADDER: tuple[str, ...] = (
    "gate_state_hoisted",
    "emission_gate_info",
    "credited_flow",
    "emission_weights",
    "concentration_risk",
    "price_volatility_7d",
    "trend_direction",
    "price_trend_7d",
)

# The fields a trim must never remove (the numeric self_mining_risk included).
PROTECTED_FIELDS: tuple[str, ...] = (
    "netuid",
    "attractiveness_score",
    "real_apy_percent",
    "alpha_apr_gross_percent",
    "net_tao_yield",
    "incentive_burn",
    "net_tao_flow_ema",
    "emission_trend",
    "pool_tao_liquidity",
    "earning_miners_count",
    "reward_model",
    "gini_coefficient",
    "competitive_density",
    "alpha_price",
    "root_proportion",
    "days_to_recoup",
    "thirty_day_projection",
    "registration_cost_tao",
    "self_mining_risk",
)

# Per-row diagnostics dropped after the large protocol blobs, in this order.
_OPTIONAL_DROPS = TRIM_LADDER[4:]


class RankingItemTooLarge(Exception):
    """Raised when the trimmed RANKING|LATEST item still exceeds the soft limit."""

    def __init__(self, size_bytes: int):
        self.size_bytes = size_bytes
        # Convenience alias used by callers/diagnostics.
        self.size = size_bytes
        super().__init__(
            f"RANKING|LATEST item is {size_bytes} bytes after the full trim "
            f"ladder; the enforced soft limit is {RANKING_SOFT_LIMIT_BYTES} bytes"
        )


def _number_size(value: int | float | Decimal) -> int:
    """Return the DynamoDB byte size of a number value."""
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if not number.is_finite():
        raise ValueError(f"non-finite number cannot be sent to DynamoDB: {value!r}")
    digits = len(number.normalize().as_tuple().digits)
    return (digits + 1) // 2 + 1


def _value_size(value: Any) -> int:
    """Return the DynamoDB byte size of one attribute value."""
    if isinstance(value, bool) or value is None:
        return 1
    if isinstance(value, (int, float, Decimal)):
        return _number_size(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, dict):
        return 3 + sum(
            len(key.encode("utf-8")) + _value_size(item) + 1
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return 3 + sum(_value_size(item) + 1 for item in value)
    raise TypeError(f"unsupported DynamoDB attribute type: {type(value).__name__}")


def dynamodb_item_size(item: dict) -> int:
    """Estimate the DynamoDB item size in bytes for one top-level item.

    The top-level item is a map whose attribute names are part of the item.
    Calling this on the final post-`_float_to_decimal` object is what the
    writer enforces.
    """
    if not isinstance(item, dict):
        raise TypeError("a DynamoDB item must be a dict")
    return sum(
        len(key.encode("utf-8")) + _value_size(value)
        for key, value in item.items()
    )


# The design doc calls the reference estimator item_size; both names are the
# same function.
item_size = dynamodb_item_size


def _metadata_fields(out: dict, detail: str, applied: list[str]) -> None:
    """Set the trim metadata and solve the ranking_size_bytes fixed point."""
    out["ranking_trimmed_fields"] = list(applied)
    out["ranking_detail"] = detail
    # ranking_size_bytes includes its own byte size; iterate until the digit
    # count is stable (a fixed point of the final item).
    for _ in range(12):
        size = dynamodb_item_size(out)
        out["ranking_size_bytes"] = size
        if dynamodb_item_size(out) == size:
            break
    else:  # pragma: no cover - the digit count always converges
        raise RuntimeError("ranking_size_bytes fixed point did not converge")


def _hoist_gate_state(out: dict) -> bool:
    """Hoist a value-equal gate_state across every row; no partial hoist."""
    rows = out.get("ranked_subnets")
    if not isinstance(rows, list) or not rows:
        return False
    if not all(isinstance(row, dict) and "gate_state" in row for row in rows):
        return False
    first = rows[0]["gate_state"]
    if any(row["gate_state"] != first for row in rows[1:]):
        return False
    out["gate_state_shared"] = copy.deepcopy(first)
    for row in rows:
        del row["gate_state"]
    return True


def _drop_field(out: dict, field: str) -> bool:
    """Drop per-row `field` from every row that has it. True if anything went."""
    rows = out.get("ranked_subnets")
    if not isinstance(rows, list):
        return False
    removed = False
    for row in rows:
        if isinstance(row, dict) and field in row:
            del row[field]
            removed = True
    return removed


def prepare_ranking_item(item: dict, ranking_detail: str) -> dict:
    """Return a trimmed deep copy of a RANKING|LATEST item that fits the soft limit.

    An item at or below RANKING_SOFT_LIMIT_BYTES is returned unchanged (a deep
    copy with no new metadata and the same schema). Otherwise the fixed trim
    ladder runs on the copy. Metadata is added only after the first trim:
    `ranking_size_bytes` (measured AFTER metadata), `ranking_trimmed_fields`
    (the applied step ids) and `ranking_detail` (the exact S3 key).

    Raises:
        RankingItemTooLarge: the full ladder did not bring the item at or
            below the soft limit. Callers must not write the item.
    """
    out = copy.deepcopy(item)
    if dynamodb_item_size(out) <= RANKING_SOFT_LIMIT_BYTES:
        return out

    applied: list[str] = []
    for step in TRIM_LADDER:
        if step == "gate_state_hoisted":
            removed = _hoist_gate_state(out)
        else:
            removed = _drop_field(out, step)
        if not removed:
            continue
        applied.append(step)
        _metadata_fields(out, ranking_detail, applied)
        if dynamodb_item_size(out) <= RANKING_SOFT_LIMIT_BYTES:
            return out

    raise RankingItemTooLarge(dynamodb_item_size(out))
