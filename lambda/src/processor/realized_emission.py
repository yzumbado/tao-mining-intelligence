"""Pure helpers for the local realized-emission study (R1).

This module has no I/O. It turns one same-block metagraph observation and the
two registered alpha-dividend maps into the realized-validator-alpha measures
from requirements 2.4 / design 1.2.

The only accepted realized measure is the two payout maps grossed up by the
delegated take (A_gross, R_gross). The metagraph diagnostic shares
(naive_dividend_holder_share and score_split_share) are reported but are NOT
realized payments and must never feed an APR.

Every denominator <= 0 yields None, never 0.0. Amounts are alpha per epoch.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

# v602 DefaultDelegateTake: Delegates[hotkey] is a u16 over 65535 and a missing
# key uses the ValueQuery default 11,796 / 65,535 = 0.18 (never zero).
DELEGATE_TAKE_DENOMINATOR = 65535
DEFAULT_DELEGATE_TAKE_RAW = 11796
DEFAULT_DELEGATE_TAKE = DEFAULT_DELEGATE_TAKE_RAW / DELEGATE_TAKE_DENOMINATOR
RAO_PER_ALPHA = 1_000_000_000

# The two diagnostic estimator names are deliberately qualified so no caller
# can confuse them with the paid amounts.
_REROUTE_FLOOR = 0.005
_EPOCH_SPACING_TOLERANCE = 0.10


@dataclass(frozen=True)
class SampleAnchor:
    """One same-block anchor for a study sample."""

    netuid: int
    block_number: int
    block_hash: str
    block_timestamp: str
    spec_version: int


@dataclass
class Sample:
    """One per-subnet realized-emission sample at one pinned block."""

    anchor: SampleAnchor
    source_blocks: dict[str, int] = field(default_factory=dict)
    epoch_index: int | None = None
    epoch_block: int | None = None
    previous_epoch_block: int | None = None
    epoch_spacing: int | None = None
    tempo: int = 0
    epoch_consensus: str | None = None
    mechanism_count: int = 1
    mechanism_emission_split: list[int] | None = None
    observation: dict = field(default_factory=dict)
    status: Literal["measured", "incomplete", "not_eligible"] = "measured"
    reasons: list[dict[str, str]] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)


def _attr(neuron: Any, name: str, default: Any = 0.0) -> Any:
    """Read `name` from a dict-like or object neuron."""
    if isinstance(neuron, dict):
        value = neuron.get(name, default)
    else:
        value = getattr(neuron, name, default)
    return default if value is None else value


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _uid_of(neuron: Any, index: int) -> int:
    raw = _attr(neuron, "uid", index)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return index


def classify_roles(neurons: list, owner_hotkey: str | None) -> dict:
    """Disjoint role partition plus the canonical earning-miner set.

    Partition (every uid exactly once):
      validators_only: D_i > 0 and I_i == 0
      miners_only:     I_i > 0 and D_i == 0
      dual_role:       D_i > 0 and I_i > 0
      other:           the rest

    `owner_neuron` is a separate overlap flag (a list of owner uids), so an
    owner uid stays in exactly one role class. `earning_miners` is the
    Processor's canonical set: incentive > 0, dividends == 0, emission > 0
    and hotkey != owner_hotkey.
    """
    out: dict[str, Any] = {
        "validators_only": [],
        "miners_only": [],
        "dual_role": [],
        "other": [],
        "owner_neuron": [],
        "earning_miners": [],
        "role_counts": {},
        "role_e_sums": {},
    }
    owner_hotkey = owner_hotkey or ""
    for index, neuron in enumerate(neurons):
        uid = _uid_of(neuron, index)
        incentive = _as_float(_attr(neuron, "incentive", 0.0))
        dividends = _as_float(_attr(neuron, "dividends", 0.0))
        emission = _as_float(_attr(neuron, "emission", 0.0))
        hotkey = _attr(neuron, "hotkey", "")
        if dividends > 0 and incentive > 0:
            out["dual_role"].append(uid)
        elif dividends > 0:
            out["validators_only"].append(uid)
        elif incentive > 0:
            out["miners_only"].append(uid)
        else:
            out["other"].append(uid)
        is_owner = bool(owner_hotkey) and hotkey == owner_hotkey
        if is_owner:
            out["owner_neuron"].append(uid)
        if incentive > 0 and dividends == 0 and emission > 0 and not is_owner:
            out["earning_miners"].append(uid)

    for role in ("validators_only", "miners_only", "dual_role", "other"):
        ids = set(out[role])
        out["role_counts"][role] = len(out[role])
        out["role_e_sums"][role] = float(sum(
            _as_float(_attr(neuron, "emission", 0.0))
            for index, neuron in enumerate(neurons)
            if _uid_of(neuron, index) in ids
        ))
    return out


def metagraph_observation(neurons: list, owner_hotkey: str | None) -> dict:
    """Summarize per-uid metagraph quantities and the diagnostic shares.

    T_E = sum_i E_i; naive_dividend_holder_share = sum_{D_i>0} E_i / T_E;
    score_split_share = sum_i E_i*D_i/(I_i+D_i) / T_E. Both are DIAGNOSTIC
    ONLY and never a realized payment. A zero total emission yields None.
    """
    roles = classify_roles(neurons, owner_hotkey)
    # Accumulate the four role sums in the same order as the partition so the
    # reported T_E is exactly sum(role_e_sums.values()) (float addition is not
    # associative).
    role_totals = {"validators_only": 0.0, "miners_only": 0.0,
                   "dual_role": 0.0, "other": 0.0}
    sum_i = 0.0
    sum_d = 0.0
    naive_numerator = 0.0
    score_split_numerator = 0.0
    owner_uid: int | None = None
    owner_incentive: float | None = None
    uid_role: dict[int, str] = {}
    for role in role_totals:
        for uid in roles[role]:
            uid_role[uid] = role

    for index, neuron in enumerate(neurons):
        emission = _as_float(_attr(neuron, "emission", 0.0))
        incentive = _as_float(_attr(neuron, "incentive", 0.0))
        dividends = _as_float(_attr(neuron, "dividends", 0.0))
        role = uid_role.get(_uid_of(neuron, index))
        if role is not None:
            role_totals[role] += emission
        sum_i += incentive
        sum_d += dividends
        if dividends > 0:
            naive_numerator += emission
        if incentive + dividends > 0:
            score_split_numerator += emission * dividends / (incentive + dividends)
        if (owner_uid is None and owner_hotkey
                and _attr(neuron, "hotkey", "") == owner_hotkey):
            owner_uid = _uid_of(neuron, index)
            owner_incentive = incentive

    role_totals = {k: float(v) for k, v in role_totals.items()}
    total_e = sum(role_totals.values())

    return {
        "n": len(neurons),
        "T_E": total_e,
        "sum_I": sum_i,
        "sum_D": sum_d,
        "owner_uid": owner_uid,
        "owner_hotkey": owner_hotkey,
        "owner_incentive_diagnostic": owner_incentive,
        "owner_neuron": list(roles["owner_neuron"]),
        "earning_miners": list(roles["earning_miners"]),
        "earning_miners_count": len(roles["earning_miners"]),
        "role_counts": roles["role_counts"],
        "role_e_sums": role_totals,
        "naive_dividend_holder_share": (
            naive_numerator / total_e if total_e > 0 else None
        ),
        "score_split_share": (
            score_split_numerator / total_e if total_e > 0 else None
        ),
    }


def read_take(delegates_value: Any) -> float:
    """Decode Delegates[h] to a take fraction.

    Delegates is a u16 over 65535. None means the key is missing and uses the
    v602 ValueQuery DefaultDelegateTake: 11,796 / 65,535 = 0.18 (never zero).
    """
    if delegates_value is None:
        return DEFAULT_DELEGATE_TAKE
    inner = getattr(delegates_value, "value", delegates_value)
    if isinstance(inner, dict):
        inner = inner.get("bits", inner.get("value"))
    try:
        raw = int(inner)
    except (TypeError, ValueError):
        return DEFAULT_DELEGATE_TAKE
    return max(0.0, min(1.0, raw / DELEGATE_TAKE_DENOMINATOR))


def _finite(value: float | None) -> float | None:
    import math
    if value is None:
        return None
    if not math.isfinite(value):
        return None
    return value


def realized_alpha_dividends(
    alpha_rao_by_hotkey: dict[str, int],
    root_rao_by_hotkey: dict[str, int],
    take_by_hotkey: dict[str, float],
    weights: dict,
    T_E: float,
    tempo: int,
    epoch_spacing: int | None = None,
) -> dict:
    """Compute the realized alpha-validator dividend measures for one block.

    A_obs = sum_h alpha_map[h] / 1e9 (post-take)
    R_obs = sum_h root_map[h] / 1e9 (post-take)
    A_gross = sum_h A_obs[h] / (1 - t_h); R_gross likewise
    V_gross = A_gross + R_gross
    S_epoch = T_E / (V + M)
    r_alpha = A_gross / V_gross (share OF THE VALIDATOR POOL, pre-take gross)
    r_alpha_emission = A_gross / S_epoch (share of subnet emission)
    reroute_abs = A_gross - s_alpha_weight * S_epoch
    reroute_share_of_miner_slot = reroute_abs / (M * S_epoch)
    root_gap = R_gross - root * S_epoch
    reroute claim threshold: reroute_abs / S_epoch > max(0.05*s_alpha_weight, 0.005)
    effective_take = 1 - A_obs / A_gross (future R3 only)

    A missing Delegates entry uses 0.18. Any hotkey with take == 1 is skipped
    from the gross-up and flagged (never divided by zero). Every denominator
    <= 0 yields None, never 0.0. Annualisation is only valid when the observed
    epoch spacing is within 10% of tempo.
    """
    alpha = alpha_rao_by_hotkey or {}
    root_map = root_rao_by_hotkey or {}
    takes = take_by_hotkey or {}
    weights = weights or {}

    shares = weights.get("shares") or {}
    actual = weights.get("actual_shares") or {}
    V = _as_float(shares.get("validator", 0.0))
    M = _as_float(shares.get("miner", 0.0))
    root = _as_float(actual.get("root", weights.get("root_share", 0.0)))
    if "validator" in actual:
        s_alpha_weight = _as_float(actual.get("validator", 0.0))
    elif "validator_alpha_share" in weights:
        s_alpha_weight = _as_float(weights.get("validator_alpha_share", 0.0))
    else:
        s_alpha_weight = max(0.0, V - root)

    reasons: list[dict[str, str]] = []

    A_obs = sum(_as_float(v, 0.0) for v in alpha.values()) / RAO_PER_ALPHA
    R_obs = sum(_as_float(v, 0.0) for v in root_map.values()) / RAO_PER_ALPHA

    A_gross = 0.0
    R_gross = 0.0
    hotkeys = list(dict.fromkeys(list(alpha) + list(root_map)))
    for hotkey in hotkeys:
        take = takes.get(hotkey)
        if take is None:
            take = DEFAULT_DELEGATE_TAKE
        take = _as_float(take, DEFAULT_DELEGATE_TAKE)
        if take >= 1.0:
            reasons.append({
                "code": "take_equals_1",
                "detail": f"hotkey {hotkey} has take == 1; skipped from gross-up",
            })
            continue
        denom = 1.0 - take
        if denom <= 0:
            reasons.append({
                "code": "take_equals_1",
                "detail": f"hotkey {hotkey} has non-positive (1 - take); skipped",
            })
            continue
        if alpha.get(hotkey):
            A_gross += _as_float(alpha.get(hotkey)) / RAO_PER_ALPHA / denom
        if root_map.get(hotkey):
            R_gross += _as_float(root_map.get(hotkey)) / RAO_PER_ALPHA / denom

    V_gross = A_gross + R_gross

    S_epoch: float | None
    if T_E is None or _as_float(T_E, 0.0) <= 0:
        S_epoch = None
    elif V + M <= 0:
        S_epoch = None
    else:
        S_epoch = _as_float(T_E) / (V + M)

    tempo_ok = (
        S_epoch is not None
        and tempo is not None
        and _as_float(tempo, 0.0) > 0
        and abs(S_epoch - _as_float(tempo)) / _as_float(tempo) <= 0.02
    )

    if epoch_spacing is None:
        spacing_regular: bool | None = None
        reasons.append({
            "code": "epoch_spacing_unknown",
            "detail": "no observed epoch spacing; annualisation not performed",
        })
    elif _as_float(tempo, 0.0) <= 0:
        spacing_regular = False
        reasons.append({
            "code": "irregular_epoch_spacing",
            "detail": "tempo is not positive; annualisation not performed",
        })
    else:
        deviation = abs(_as_float(epoch_spacing) - _as_float(tempo)) / _as_float(tempo)
        spacing_regular = deviation <= _EPOCH_SPACING_TOLERANCE
        if not spacing_regular:
            reasons.append({
                "code": "irregular_epoch_spacing",
                "detail": (
                    f"observed epoch spacing {epoch_spacing} differs from tempo "
                    f"{tempo} by more than 10%; no annualisation"
                ),
            })

    if S_epoch is None:
        r_alpha = None
        r_alpha_emission = None
        reroute_abs = None
        reroute_share = None
        root_gap = None
        reroute_claim = False
        effective_take = None
    else:
        r_alpha = A_gross / V_gross if V_gross > 0 else None
        r_alpha_emission = A_gross / S_epoch if S_epoch > 0 else None
        if r_alpha_emission is not None and not 0.0 <= r_alpha_emission <= 1.0:
            # A share of subnet emission cannot exceed the whole emission.
            # Report the inconsistency instead of a meaningless share.
            reasons.append({
                "code": "r_alpha_emission_out_of_range",
                "detail": (
                    f"A_gross/S_epoch = {r_alpha_emission!r} is outside [0, 1]; "
                    "the tuple is inconsistent"
                ),
            })
            r_alpha_emission = None
        reroute_abs = A_gross - s_alpha_weight * S_epoch
        reroute_share = (
            reroute_abs / (M * S_epoch) if M * S_epoch > 0 else None
        )
        root_gap = R_gross - root * S_epoch
        threshold = max(0.05 * s_alpha_weight, _REROUTE_FLOOR)
        reroute_claim = (reroute_abs / S_epoch) > threshold
        effective_take = 1.0 - A_obs / A_gross if A_gross > 0 else None

    annualized: dict | None = None
    if spacing_regular and _as_float(tempo, 0.0) > 0:
        epochs_per_day = 7200.0 / _as_float(tempo)
        annualized = {
            "epochs_per_day": epochs_per_day,
            "A_gross_per_day": A_gross * epochs_per_day,
            "R_gross_per_day": R_gross * epochs_per_day,
            "V_gross_per_day": V_gross * epochs_per_day,
        }

    return {
        "T_E": _as_float(T_E),
        "tempo": tempo,
        "epoch_spacing": epoch_spacing,
        "V": V,
        "M": M,
        "root": root,
        "s_alpha_weight": s_alpha_weight,
        "validator_alpha_share_of_slot": (
            s_alpha_weight / V if V > 0 else None
        ),
        "A_obs": A_obs,
        "R_obs": R_obs,
        "A_gross": _finite(A_gross),
        "R_gross": _finite(R_gross),
        "V_gross": _finite(V_gross),
        "S_epoch": _finite(S_epoch),
        "tempo_check": bool(tempo_ok),
        "r_alpha": _finite(r_alpha),
        "r_alpha_emission": _finite(r_alpha_emission),
        "reroute_abs": _finite(reroute_abs),
        "reroute_share_of_miner_slot": _finite(reroute_share),
        "root_gap": _finite(root_gap),
        "effective_take": _finite(effective_take),
        "annualized": annualized,
        "checks": {
            "epoch_spacing_regular": spacing_regular,
            "tempo_check": bool(tempo_ok),
            "reroute_claim": bool(reroute_claim),
            "conservation": (
                S_epoch is not None and V_gross <= S_epoch * 1.01 + 1e-12
            ),
        },
        "reasons": reasons,
    }


# ---------------------------------------------------------------------------
# summarize_subnet: R1.6 verdict rules
# ---------------------------------------------------------------------------


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _pstdev(values: list[float]) -> float:
    return statistics.pstdev(values) if len(values) > 1 else 0.0


def _timestamp_date(timestamp: str | None) -> str | None:
    if not timestamp:
        return None
    try:
        text = str(timestamp).replace("Z", "+00:00")
        return datetime.fromisoformat(text).astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return str(timestamp)[:10] or None


def _anchor_ok(sample: Sample) -> bool:
    """Every source block must equal the sample anchor block."""
    blocks = sample.source_blocks or {}
    if not blocks:
        return False
    anchor_block = sample.anchor.block_number
    try:
        return all(int(v) == int(anchor_block) for v in blocks.values())
    except (TypeError, ValueError):
        return False


def _criterion_failure(reasons: list[dict[str, str]], code: str, detail: str) -> None:
    reasons.append({"code": code, "detail": detail})


def summarize_subnet(samples: list[Sample]) -> dict:
    """Aggregate per-subnet samples into a measured/inconclusive/not_eligible verdict.

    The verdict may use medians and spreads. Amount fields are deliberately NOT
    exposed as medians: any production value must be ONE same-block tuple, so
    never multiply a median ratio by another sample's amount.

    Conclusive (measured) requires all of R1.6: >= 3 valid samples on >= 3
    distinct epoch_index values, >= 2 UTC dates, flow gate false, root_gap
    within 2% of R_gross, S_epoch within 2% of tempo and conservation,
    r_alpha_emission spread <= 0.02 absolute and RSD <= 5%, same-sign reroute,
    agreeing block anchors and regular epoch spacing (within 10% of tempo).
    """
    samples = list(samples or [])
    reasons: list[dict[str, str]] = []
    missing: list[str] = []

    if not samples:
        return {
            "status": "inconclusive",
            "netuid": None,
            "epoch_indices": [],
            "dates": [],
            "n_samples": 0,
            "median_r_alpha": None,
            "median_r_alpha_emission": None,
            "medians": {},
            "reasons": [{"code": "no_samples", "detail": "no samples supplied"}],
            "missing_fields": [],
            "annualized": None,
        }

    netuid = samples[0].anchor.netuid
    if all(s.status == "not_eligible" for s in samples):
        for s in samples:
            reasons.extend(s.reasons or [])
            missing.extend(s.missing_fields or [])
        return {
            "status": "not_eligible",
            "netuid": netuid,
            "epoch_indices": [],
            "dates": [],
            "n_samples": len(samples),
            "median_r_alpha": None,
            "median_r_alpha_emission": None,
            "medians": {},
            "reasons": reasons,
            "missing_fields": sorted(set(missing)),
            "annualized": None,
        }

    valid: list[Sample] = []
    # Reasons coming from excluded samples are reported but never block a
    # verdict built from the remaining valid samples.
    excluded_reasons: list[dict[str, str]] = []
    for sample in samples:
        if (sample.status == "measured" and _anchor_ok(sample)
                and not (sample.missing_fields or [])):
            valid.append(sample)
        elif sample.status == "measured" and sample.missing_fields:
            excluded_reasons.append({
                "code": "missing_fields",
                "detail": f"sample has missing fields: {sorted(sample.missing_fields)}",
            })
            missing.extend(sample.missing_fields or [])
        elif sample.status == "measured":
            excluded_reasons.append({
                "code": "block_anchor_mismatch",
                "detail": (
                    f"source blocks {sample.source_blocks} do not all match "
                    f"anchor block {sample.anchor.block_number}"
                ),
            })
            missing.extend(sample.missing_fields or [])
        else:
            excluded_reasons.extend(sample.reasons or [])
            missing.extend(sample.missing_fields or [])

    epoch_indices = sorted({s.epoch_index for s in valid if s.epoch_index is not None})
    dates = sorted({d for d in (_timestamp_date(s.anchor.block_timestamp) for s in valid) if d})

    if len(valid) < 3:
        _criterion_failure(
            reasons, "insufficient_samples",
            f"only {len(valid)} valid measured sample(s); need 3 distinct epochs",
        )
    if len(epoch_indices) < 3:
        _criterion_failure(
            reasons, "insufficient_distinct_epochs",
            f"only {len(epoch_indices)} distinct epoch_index value(s) among valid samples; "
            "three blocks in one epoch are one observation",
        )
    if len(dates) < 2:
        _criterion_failure(
            reasons, "insufficient_utc_dates",
            f"valid samples cover {len(dates)} UTC date(s); need >= 2 dates",
        )

    for sample in valid:
        gate = (sample.observation or {}).get("gate_state")
        if not isinstance(gate, dict):
            _criterion_failure(reasons, "gate_state_missing",
                               f"sample {sample.epoch_index}: no gate_state")
        elif gate.get("flow_gate_enabled") is not False:
            _criterion_failure(
                reasons, "flow_gate_enabled",
                f"sample {sample.epoch_index}: flow_gate_enabled is not false",
            )

    for sample in valid:
        obs = sample.observation or {}
        # Criterion 2: root_gap within 2% of R_gross
        r_gross = obs.get("R_gross")
        root_gap = obs.get("root_gap")
        if r_gross is None or root_gap is None:
            _criterion_failure(reasons, "root_gap_missing",
                               f"sample {sample.epoch_index}: R_gross/root_gap missing")
        elif r_gross > 0 and abs(root_gap) / r_gross > 0.02 + 1e-9:
            _criterion_failure(
                reasons, "root_gap_outside_2pct",
                f"sample {sample.epoch_index}: |root_gap|/R_gross="
                f"{abs(root_gap) / r_gross:.4f} > 0.02",
            )
        elif r_gross <= 0 and root_gap != 0:
            _criterion_failure(reasons, "root_gap_outside_2pct",
                               f"sample {sample.epoch_index}: nonzero root_gap with zero R_gross")

        # Criterion 3: S_epoch within 2% of tempo, conservation
        s_epoch = obs.get("S_epoch")
        tempo = _as_float(sample.tempo, 0.0)
        if s_epoch is None or tempo <= 0:
            _criterion_failure(reasons, "s_epoch_missing",
                               f"sample {sample.epoch_index}: S_epoch or tempo missing")
        elif abs(s_epoch - tempo) / tempo > 0.02:
            _criterion_failure(
                reasons, "s_epoch_outside_2pct_of_tempo",
                f"sample {sample.epoch_index}: S_epoch {s_epoch} vs tempo {tempo}",
            )

        v_gross = obs.get("V_gross")
        if s_epoch is not None and v_gross is not None:
            if v_gross > s_epoch * 1.01 + 1e-12:
                _criterion_failure(
                    reasons, "conservation_A_plus_R_over_S_epoch",
                    f"sample {sample.epoch_index}: A_gross+R_gross {v_gross} > "
                    f"S_epoch {s_epoch} by more than 1%",
                )

    # Criterion 3b: within 5% of (s_alpha_weight + root) * S_epoch, or the
    # difference is explained by same-sign reroute_abs across all samples.
    within_five = True
    for sample in valid:
        obs = sample.observation or {}
        s_epoch = obs.get("S_epoch")
        v_gross = obs.get("V_gross")
        if s_epoch is None or v_gross is None:
            within_five = False
            break
        expected = (_as_float(obs.get("s_alpha_weight", 0.0))
                    + _as_float(obs.get("root", 0.0))) * s_epoch
        if expected <= 0:
            within_five = False
            break
        if abs(v_gross - expected) / expected > 0.05:
            within_five = False
            break
    if valid and not within_five:
        reroutes = [s.observation.get("reroute_abs") for s in valid]
        if any(r is None for r in reroutes):
            _criterion_failure(reasons, "conservation_vs_weight_slots",
                               "V_gross differs from (s_alpha_weight+root)*S_epoch by >5%")
        elif not (all(r > 0 for r in reroutes) or all(r < 0 for r in reroutes)):
            _criterion_failure(
                reasons, "conservation_vs_weight_slots",
                "V_gross differs by >5% and reroute_abs does not have the same sign",
            )

    # Criterion 4: r_alpha_emission spread and RSD
    r_emissions: list[float] = []
    for sample in valid:
        value = (sample.observation or {}).get("r_alpha_emission")
        if value is None:
            _criterion_failure(reasons, "r_alpha_emission_missing",
                               f"sample {sample.epoch_index}: r_alpha_emission missing")
        else:
            r_emissions.append(_as_float(value))
    spread = None
    rsd_pct = None
    if r_emissions:
        spread = max(r_emissions) - min(r_emissions)
        mean = _mean(r_emissions)
        rsd_pct = (_pstdev(r_emissions) / mean * 100.0) if mean > 0 else 0.0
        if spread > 0.02 + 1e-12:
            _criterion_failure(
                reasons, "r_alpha_emission_spread_above_0_02",
                f"r_alpha_emission spread {spread:.6f} > 0.02",
            )
        if rsd_pct > 5.0 + 1e-12:
            _criterion_failure(
                reasons, "r_alpha_emission_rsd_above_5pct",
                f"r_alpha_emission RSD {rsd_pct:.2f}% > 5%",
            )

    # Criterion 5: a reroute claim needs the threshold AND the same sign in all samples
    claims: list[bool] = []
    for sample in valid:
        obs = sample.observation or {}
        s_epoch = obs.get("S_epoch")
        reroute = obs.get("reroute_abs")
        if s_epoch is None or s_epoch <= 0 or reroute is None:
            claims.append(False)
            continue
        threshold = max(0.05 * _as_float(obs.get("s_alpha_weight", 0.0)), _REROUTE_FLOOR)
        claims.append((reroute / s_epoch) > threshold)
    if any(claims):
        reroutes = [s.observation.get("reroute_abs") for s in valid]
        if not (all(r is not None and r > 0 for r in reroutes)
                or all(r is not None and r < 0 for r in reroutes)):
            _criterion_failure(
                reasons, "reroute_sign_unstable",
                "a reroute claim requires reroute_abs with the same sign in every sample",
            )

    # Criterion 8: regular epoch spacing (within 10% of tempo)
    spacing_ok = True
    for sample in valid:
        tempo = _as_float(sample.tempo, 0.0)
        spacing = sample.epoch_spacing
        if tempo <= 0 or spacing is None or abs(_as_float(spacing) - tempo) / tempo > 0.10:
            spacing_ok = False
            _criterion_failure(
                reasons, "irregular_epoch_spacing",
                f"sample {sample.epoch_index}: epoch_spacing {spacing} vs tempo {sample.tempo}",
            )

    # Criterion 7: the naive diagnostic must be a different quantity
    naive_values = [
        (s.observation or {}).get("naive_dividend_holder_share") for s in valid
    ]
    naive_numeric = [float(v) for v in naive_values if isinstance(v, (int, float))]
    median_naive = statistics.median(naive_numeric) if naive_numeric else None
    median_r_emission = statistics.median(r_emissions) if r_emissions else None
    naive_differs = (
        median_naive is not None and median_r_emission is not None
        and abs(median_naive - median_r_emission) > 1e-12
    )
    if valid and not naive_differs and median_naive is not None:
        _criterion_failure(
            reasons, "naive_equals_realized",
            "naive_dividend_holder_share equals r_alpha_emission; they are not "
            "shown to be different quantities",
        )

    measured = not reasons and len(valid) >= 3 and spacing_ok
    all_reasons = list(reasons) + list(excluded_reasons)

    r_alphas = [
        _as_float((s.observation or {}).get("r_alpha"))
        for s in valid
        if (s.observation or {}).get("r_alpha") is not None
    ]
    median_r_alpha = statistics.median(r_alphas) if r_alphas else None
    median_r_emission = statistics.median(r_emissions) if r_emissions else None

    summary = {
        "status": "measured" if measured else "inconclusive",
        "netuid": netuid,
        "epoch_indices": epoch_indices,
        "dates": dates,
        "n_samples": len(samples),
        "n_valid_samples": len(valid),
        "median_r_alpha": median_r_alpha,
        "median_r_alpha_emission": median_r_emission,
        "medians": {
            "r_alpha": median_r_alpha,
            "r_alpha_emission": median_r_emission,
        },
        "spread_r_alpha_emission_abs": spread,
        "rsd_r_alpha_emission_pct": rsd_pct,
        "median_naive_dividend_holder_share": median_naive,
        "naive_differs_from_realized": naive_differs,
        "epoch_spacing_regular": spacing_ok,
        "annualized": (
            {"epochs_per_day": 7200.0 / _as_float(valid[0].tempo)}
            if measured and valid and _as_float(valid[0].tempo) > 0 else None
        ),
        "reasons": all_reasons,
        "missing_fields": sorted(set(missing)),
    }
    return summary
