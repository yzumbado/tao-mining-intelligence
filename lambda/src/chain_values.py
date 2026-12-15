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