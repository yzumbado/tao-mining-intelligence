"""Helpers for decoding values returned by Substrate storage queries.

Bittensor's runtime can return scale_info wrapper objects for integer storage
values. Calling int() on those wrappers raises TypeError. The actual integer
is exposed on the wrapper's ``value`` attribute.
"""

from typing import Any


# The on-chain emission weight vector is ``[burn, recycle, owner, validator,
# miner]``, in that order. Each slot is a u64 number of parts out of
# ``u64::MAX`` (the SubnetEmissionWeights storage item documents the same
# denominator). A subnet's five slots sum to one less its gamma emission
# shares, so divide by EMISSION_WEIGHT_ONE without re-normalising.
EMISSION_WEIGHT_SLOTS: tuple[str, ...] = (
    "burn", "recycle", "owner", "validator", "miner"
)
EMISSION_WEIGHT_ONE = (1 << 64) - 1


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


def decode_ema_tao_flow(value: Any) -> tuple[int, float]:
    """Decode SubnetEmaTaoFlow's scale wrapper and I64F64 value into TAO.

    The chain stores (last_update_block, {"bits": signed_i128}). The value is
    fixed point with 64 fractional bits. This storage item is frozen since
    runtime v421; it is retained only as historical data, not a live signal.
    """
    inner = getattr(value, "value", value)
    if not isinstance(inner, tuple) or len(inner) < 2:
        return (0, 0.0)
    try:
        block = to_int(inner[0])
    except (TypeError, ValueError):
        return (0, 0.0)
    bits = inner[1]
    if isinstance(bits, dict):
        bits = bits.get("bits", 0)
    try:
        bits_int = to_int(bits)
    except (TypeError, ValueError):
        return (block, 0.0)
    return (block, _signed_fixed(bits_int, 64))


# ---------------------------------------------------------------------------
# Fixed-point and v440-v602 protocol value helpers
# ---------------------------------------------------------------------------


def _fixed_bits(value: Any) -> int:
    """Return the integer bits of a fixed-point value.

    Accepts plain ints, scale_info wrappers exposing ``.value`` and the
    ``{"bits": n}`` dictionaries returned by the SDK for fixed-point fields.
    """
    inner = getattr(value, "value", value)
    if isinstance(inner, dict):
        inner = inner.get("bits", 0)
    return to_int(inner)


def _signed_fixed(bits: int, fractional_bits: int) -> float:
    """Decode two's-complement 128-bit fixed point bits into a float."""
    if bits >= (1 << 127):
        bits -= 1 << 128
    return float(bits) / float(1 << fractional_bits)


def decode_u64f64(value: Any) -> float:
    """Decode an unsigned U64F64 quantity (64 integer + 64 fractional bits).

    Runtime APIs return the raw ``u128`` bits (for example the fields of
    EmissionGateInfo and FlowParams). The SDK may wrap them in ``{"bits": n}``.
    """
    return float(_fixed_bits(value)) / float(1 << 64)


def decode_i64f64(value: Any) -> float:
    """Decode a signed I64F64 quantity (two's-complement i128, 64 frac bits)."""
    return _signed_fixed(_fixed_bits(value), 64)


def decode_i96f32(value: Any) -> float:
    """Decode a signed I96F32 quantity (two's-complement i128, 32 frac bits).

    v509 returns credited flow ``R`` as I96F32 bits. Decode via this helper
    instead of dividing the raw bits by 2**32 without the sign fix.
    """
    return _signed_fixed(_fixed_bits(value), 32)


MINER_BURNED_FRACTIONAL_BITS = 32
MINER_BURNED_DENOMINATOR = 1 << MINER_BURNED_FRACTIONAL_BITS


def decode_miner_burned(value: Any) -> tuple[int, float] | None:
    """Decode a U96F32 MinerBurned value into (bits, share).

    `MinerBurned[netuid]` is a U96F32 with 32 fractional bits; the share is
    `bits / 2**32`. Accepts the SDK scale_info wrapper (`value.value` is
    `{'bits': n}`), a plain `{'bits': n}` dict, a bare int, or None. A
    missing or unreadable value returns None (never a silent zero).
    """
    if value is None:
        return None
    inner = getattr(value, "value", value)
    if isinstance(inner, dict):
        bits = inner.get("bits")
    else:
        bits = inner
    if bits is None:
        return None
    try:
        bits_int = to_int(bits)
    except (TypeError, ValueError):
        return None
    if bits_int < 0:
        return None
    return bits_int, bits_int / MINER_BURNED_DENOMINATOR


def normalize_emission_weights(parts: Any) -> dict[str, float]:
    """Normalise five ``[burn, recycle, owner, validator, miner]`` parts.

    The chain's SubnetEmissionWeights vector is denominated in u64 parts of
    ``u64::MAX`` (not by the sum of the five slots: gamma shares are the
    remainder). Returns a slot -> fraction mapping in chain order.
    """
    values = [to_int(p) for p in parts]
    if len(values) != len(EMISSION_WEIGHT_SLOTS):
        raise ValueError(
            f"expected {len(EMISSION_WEIGHT_SLOTS)} emission weight parts, got {len(values)}"
        )
    denominator = float(EMISSION_WEIGHT_ONE)
    return {
        slot: value / denominator
        for slot, value in zip(EMISSION_WEIGHT_SLOTS, values)
    }


def decode_emission_weights(value: Any) -> dict | None:
    """Decode a ``SubnetEmissionWeights`` storage value.

    Returns ``{"parts": [...five ints...], "shares": {slot: fraction}, "sum":
    float}`` or None when the value is absent/unreadable. ``shares`` is not
    renormalised: its sum is 1 minus the subnet's gamma emission shares.
    """
    if value is None:
        return None
    inner = getattr(value, "value", value)
    if isinstance(inner, dict):
        inner = inner.get("weights", inner.get("parts", inner))
    try:
        parts = [to_int(p) for p in inner]
        if len(parts) != len(EMISSION_WEIGHT_SLOTS):
            return None
        shares = normalize_emission_weights(parts)
    except (TypeError, ValueError):
        return None
    return {
        "parts": parts,
        "shares": shares,
        "sum": sum(shares.values()),
    }


def decode_emission_weights_v2(value: Any) -> dict | None:
    """Decode ``SubnetInfoRuntimeApi.get_subnet_emission_weights_v2``.

    The runtime API adds root's baseline and paid share (both u64 parts) and
    the subnet's gamma emission shares. Derived fields:

    - ``validator_alpha_share`` = (validator - root_share) / u64::MAX: the
      fraction of total subnet emission alpha validators receive after root is
      paid off the top of the validator slot.
    - ``validator_alpha_share_of_slot`` = (validator - root_share) / validator:
      the share of the realized validator slot that reaches alpha validators.
    - ``actual_shares``: the paid split with root carved out of validator.
    """
    if not isinstance(value, dict) or "weights" not in value:
        return None
    decoded = decode_emission_weights(value["weights"])
    if decoded is None:
        return None

    try:
        denominator = float(EMISSION_WEIGHT_ONE)
        validator_part = decoded["parts"][EMISSION_WEIGHT_SLOTS.index("validator")]
        root_baseline_part = to_int(value.get("root_baseline_share", 0))
        root_share_part = to_int(value.get("root_share", 0))
        gamma_rows = []
        gamma_parts = 0
        for entry in value.get("gamma_shares", []) or []:
            target, share = entry[0], to_int(entry[1])
            gamma_parts += share
            gamma_rows.append({"netuid": int(target), "share": share / denominator})
    except (TypeError, ValueError, IndexError):
        return None

    alpha_part = max(0, validator_part - root_share_part)
    shares = decoded["shares"]
    root_share = root_share_part / denominator
    gamma_share = gamma_parts / denominator
    out = dict(decoded)
    out.update({
        "root_baseline_share": root_baseline_part / denominator,
        "root_share": root_share,
        "validator_alpha_share": alpha_part / denominator,
        "validator_alpha_share_of_slot": (
            alpha_part / validator_part if validator_part > 0 else 0.0
        ),
        "gamma_shares": gamma_rows,
        "gamma_share": gamma_share,
        "actual_shares": {
            "burn": shares["burn"],
            "recycle": shares["recycle"],
            "owner": shares["owner"],
            "root": root_share,
            "validator": alpha_part / denominator,
            "miner": shares["miner"],
            "gamma": gamma_share,
        },
        "created_via_lease": bool(value.get("created_via_lease", False)),
    })
    # A subnet is on the canonical pre-v481 split when its slots are the
    # 18/41/41 vector (u64 rounding included) and it has no gamma shares.
    out["is_default"] = (
        gamma_parts == 0
        and shares["burn"] == 0.0
        and shares["recycle"] == 0.0
        and abs(shares["owner"] - 0.18) < 1e-4
        and abs(shares["validator"] - 0.41) < 1e-4
        and abs(shares["miner"] - 0.41) < 1e-4
    )
    return out


def decode_credited_flow(value: Any) -> dict | None:
    """Decode one row of ``get_all_credited_flow``.

    Rust return type: ``(NetUid, i128, u128, i128, u16)`` = (netuid, N,
    U_bits, R_bits, flow_rank). N is signed decayed net RAO; U is the
    unmatured RAO as U64F64 bits; R is signed credited RAO as I96F32 bits.
    """
    if value is None:
        return None
    row = getattr(value, "value", value)
    try:
        netuid, flow_net_rao, unmatured_bits, credited_bits, flow_rank = row[:5]
        netuid = int(netuid)
        flow_net_rao = to_int(flow_net_rao)
        unmatured_bits = to_int(unmatured_bits)
        credited_bits = to_int(credited_bits)
        credited_rao = decode_i96f32(credited_bits)
        flow_rank = int(flow_rank)
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    return {
        "netuid": netuid,
        "flow_net_rao": flow_net_rao,
        "flow_net_tao": flow_net_rao / 1e9,
        "unmatured_bits": unmatured_bits,
        "unmatured_rao": decode_u64f64(unmatured_bits),
        "credited_flow_bits": credited_bits,
        "credited_flow_rao": credited_rao,
        "credited_flow_tao": credited_rao / 1e9,
        "flow_rank": flow_rank,
    }


def decode_emission_gate_info(value: Any) -> dict | None:
    """Decode one ``get_all_emission_gate_info`` record.

    All u128 fields from the runtime are U64F64 bits. Units: raw_price and
    effective_price are TAO per alpha; unmatured_u_rao / initial_funding_u_rao
    are RAO; the multipliers and final_weight are dimensionless fractions. The
    read-only view computes ranks even when FlowGateEnabled is false.
    """
    if not isinstance(value, dict) or "netuid" not in value:
        return None
    try:
        raw_price_bits = to_int(value.get("raw_price", 0))
        unmatured_bits = to_int(value.get("unmatured_u", 0))
        funding_bits = to_int(value.get("initial_funding_u", 0))
        effective_bits = to_int(value.get("effective_price", 0))
        price_mult_bits = to_int(value.get("price_gate_mult", 0))
        flow_mult_bits = to_int(value.get("flow_gate_mult", 0))
        final_weight_bits = to_int(value.get("final_weight", 0))
    except (TypeError, ValueError):
        return None
    return {
        "netuid": int(value["netuid"]),
        "raw_price": decode_u64f64(raw_price_bits),
        "unmatured_u_rao": decode_u64f64(unmatured_bits),
        "initial_funding_u_rao": decode_u64f64(funding_bits),
        "effective_price": decode_u64f64(effective_bits),
        "price_gate_mult": decode_u64f64(price_mult_bits),
        "flow_rank": int(value.get("flow_rank", 0)),
        "flow_gate_mult": decode_u64f64(flow_mult_bits),
        "final_weight": decode_u64f64(final_weight_bits),
        "raw_bits": {
            "raw_price": raw_price_bits,
            "unmatured_u": unmatured_bits,
            "initial_funding_u": funding_bits,
            "effective_price": effective_bits,
            "price_gate_mult": price_mult_bits,
            "flow_gate_mult": flow_mult_bits,
            "final_weight": final_weight_bits,
        },
    }


def decode_flow_params(value: Any) -> dict | None:
    """Decode ``SubnetInfoRuntimeApi.get_flow_params`` into friendly names.

    Returns the live gate flags and parameters (see docs in
    kb/protocol-snapshot.md). Fixed-point parameters are normalised and the
    raw U64F64 bits are kept under ``raw_bits``. ``flow_gate_enabled`` is the
    master flag for Stage 3; with it false, flow ranks are informational only.
    """
    if not isinstance(value, dict):
        return None
    try:
        out = {
            "flow_gate_enabled": bool(value.get("flow_gate_enabled", False)),
            "price_gate_enabled": bool(value.get("price_gate_enabled", False)),
            "flow_price_maturity_lambda": decode_u64f64(
                value.get("price_maturity_lambda", 0)),
            "flow_gate_temperature": decode_u64f64(value.get("temperature", 0)),
            "emission_bar_rank": int(value.get("bar_rank", 0)),
            "emission_bar_quantile": decode_u64f64(value.get("bar_quantile", 0)),
            "emission_gate_exponent": decode_u64f64(value.get("gate_exponent", 0)),
            "flow_decay_rate": int(value.get("decay_rate", 0)),
            "flow_maturity_rate": int(value.get("maturity_rate", 0)),
            "flow_start_block": (
                None if value.get("start_block") is None
                else int(value.get("start_block"))
            ),
            "flow_burn_bonus_bps": int(value.get("burn_bonus_bps", 0)),
            "flow_lock_bonus_bps": int(value.get("flow_lock_bonus_bps", 0)),
            "flow_short_min_hold": int(value.get("short_min_hold", 0)),
            "flow_cover_cap_bps": int(value.get("cover_cap_bps", 0)),
            "flow_pending_cover_bps": int(value.get("pending_cover_bps", 0)),
        }
        out["raw_bits"] = {
            "flow_price_maturity_lambda": _fixed_bits(value.get("price_maturity_lambda", 0)),
            "flow_gate_temperature": _fixed_bits(value.get("temperature", 0)),
            "emission_bar_quantile": _fixed_bits(value.get("bar_quantile", 0)),
            "emission_gate_exponent": _fixed_bits(value.get("gate_exponent", 0)),
        }
    except (TypeError, ValueError):
        return None
    return out
