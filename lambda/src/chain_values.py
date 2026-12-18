"""Helpers for decoding values returned by Substrate storage queries.

Bittensor's runtime can return scale_info wrapper objects for integer storage
values. Calling int() on those wrappers raises TypeError. The actual integer
is exposed on the wrapper's ``value`` attribute.
"""

from typing import Any


def to_int(value: Any, default: int = 0) -> int:
    """Convert a chain storage value to int, unwrapping scale_info objects.

    Args:
        value: Plain int/string, a scale_info wrapper, or None.
        default: Returned when value or its wrapped value is None.

    Returns:
        Integer value.

    Raises:
        TypeError/ValueError: If the value cannot be converted to int.
    """
    if value is None:
        return default
    inner = getattr(value, "value", value)
    if inner is None:
        return default
    return int(inner)

def root_proportion(tao_root: float, tao_weight: float, alpha_supply: float) -> float:
    """Share of a subnet's validator dividends paid to root (TAO) stakers.

    Matches Taostats "Root Proportion". Root stake counts only at ``tao_weight``
    against the subnet's alpha supply (pool alpha plus alpha outstanding).

    Args:
        tao_root: TAO staked on the root network.
        tao_weight: Root stake weight, fraction in [0, 1].
        alpha_supply: Subnet alpha in pool plus alpha outstanding (alpha units).

    Returns:
        Fraction in [0, 1]. 1.0 when the alpha supply is empty.
    """
    if alpha_supply <= 0:
        return 1.0
    root_weighted = max(0.0, tao_root) * max(0.0, tao_weight)
    total = root_weighted + alpha_supply
    return root_weighted / total if total > 0 else 1.0
