"""Property tests for the realized-emission pure helper (R1).

These prove structure only: the disjoint partition is a partition, shares are
bounded and finite, and gross-up is monotone in an added observed amount.
"""

from __future__ import annotations

import math

import pytest

from hypothesis import given, settings, strategies as st

from src.processor.realized_emission import (
    classify_roles,
    realized_alpha_dividends,
)


class _Neuron(dict):
    def __getattr__(self, name):
        return self[name]


ROLE_KEYS = ("validators_only", "miners_only", "dual_role", "other")


def _role_ids(result):
    out = []
    for key in ROLE_KEYS:
        v = result[key]
        if isinstance(v, dict):
            v = v.get("uids", v)
            if isinstance(v, dict):
                v = [k for k, flag in v.items() if flag]
        out.append(set(v))
    return out


@given(st.lists(
    st.tuples(
        st.sampled_from([0.0, 0.01, 0.25, 0.5, 1.0]),
        st.sampled_from([0.0, 0.01, 0.25, 0.5, 1.0]),
        st.sampled_from([0.0, 1.0, 20.0]),
    ),
    min_size=0, max_size=25,
))
@settings(max_examples=60, deadline=None)
def test_four_role_sets_are_disjoint_and_sum_to_n(rows):
    neurons = [
        _Neuron(uid=i, hotkey=f"h{i}", incentive=i_inc, dividends=d,
                emission=e, alpha_stake=0.0)
        for i, (i_inc, d, e) in enumerate(rows)
    ]
    r = classify_roles(neurons, "owner")
    sets = _role_ids(r)
    assert sum(len(s) for s in sets) == len(neurons)
    assert set().union(*sets) == set(range(len(neurons)))
    for i in range(4):
        for j in range(i + 1, 4):
            assert not (sets[i] & sets[j])


@given(
    st.floats(min_value=0, max_value=1e6, allow_nan=False),
    st.floats(min_value=0, max_value=1e6, allow_nan=False),
    st.integers(min_value=1, max_value=10000),
    st.floats(min_value=0.0, max_value=0.99, allow_nan=False),
)
@settings(max_examples=80, deadline=None)
def test_shares_are_bounded_and_never_nan(a_gross, r_gross, tempo, take):
    weights = {
        "shares": {"validator": 0.41, "miner": 0.41, "burn": 0.0,
                   "owner": 0.18, "recycle": 0.0},
        "actual_shares": {"validator": 0.36, "root": 0.05, "miner": 0.41,
                          "owner": 0.18, "burn": 0.0, "recycle": 0.0,
                          "gamma": 0.0},
    }
    out = realized_alpha_dividends(
        alpha_rao_by_hotkey={"a": int(a_gross * 1e9)},
        root_rao_by_hotkey={"r": int(r_gross * 1e9)},
        take_by_hotkey={"a": take, "r": take},
        weights=weights, tempo=int(tempo), T_E=0.82 * tempo,
        epoch_spacing=int(tempo),
    )
    for key in ("r_alpha", "r_alpha_emission"):
        value = out[key]
        if value is not None:
            assert 0.0 <= value <= 1.0, (key, value)
            assert math.isfinite(value)
    for value in out.values():
        if isinstance(value, float):
            assert math.isfinite(value)


@given(st.floats(min_value=0.0, max_value=500.0, allow_nan=False))
@settings(max_examples=40, deadline=None)
def test_adding_an_observed_alpha_amount_monotonically_increases_gross(extra):
    weights = {
        "shares": {"validator": 0.41, "miner": 0.41, "burn": 0.0,
                   "owner": 0.18, "recycle": 0.0},
        "actual_shares": {"validator": 0.36, "root": 0.05, "miner": 0.41,
                          "owner": 0.18, "burn": 0.0, "recycle": 0.0,
                          "gamma": 0.0},
    }
    common = dict(
        root_rao_by_hotkey={"r": int(10 * 1e9)},
        take_by_hotkey={"a": 0.1, "r": 0.1, "extra": 0.1},
        weights=weights, tempo=360, T_E=0.82 * 360, epoch_spacing=360,
    )
    before = realized_alpha_dividends(
        alpha_rao_by_hotkey={"a": int(10 * 1e9)}, **common)
    after = realized_alpha_dividends(
        alpha_rao_by_hotkey={"a": int(10 * 1e9), "extra": int(extra * 1e9)},
        **common)
    assert after["A_gross"] >= before["A_gross"]
    assert after["A_gross"] == pytest.approx(
        before["A_gross"] + (extra / 0.9 if extra else 0))


@given(st.integers(min_value=0, max_value=20),
       st.lists(st.tuples(st.sampled_from([0.0, 0.1, 0.4]),
                          st.sampled_from([0.0, 0.1, 0.4]),
                          st.floats(min_value=0, max_value=100, allow_nan=False)),
                min_size=20, max_size=20))
@settings(max_examples=30, deadline=None)
def test_role_e_sums_conserve_total_emission(n, rows):
    from src.processor.realized_emission import metagraph_observation
    rows = rows[:n]
    neurons = [
        _Neuron(uid=i, hotkey=f"h{i}", incentive=i_inc, dividends=d,
                emission=e, alpha_stake=0.0)
        for i, (i_inc, d, e) in enumerate(rows)
    ]
    obs = metagraph_observation(neurons, "owner")
    expected_counts = {key: 0 for key in ROLE_KEYS}
    expected_e = {key: 0.0 for key in ROLE_KEYS}
    for inc, div, emission in rows:
        if div > 0 and inc > 0:
            role = "dual_role"
        elif div > 0:
            role = "validators_only"
        elif inc > 0:
            role = "miners_only"
        else:
            role = "other"
        expected_counts[role] += 1
        expected_e[role] += emission
    assert obs["role_counts"] == expected_counts
    for role in ROLE_KEYS:
        assert obs["role_e_sums"][role] == pytest.approx(expected_e[role])
    assert obs["T_E"] == pytest.approx(sum(e for _, _, e in rows))
    assert sum(obs["role_e_sums"].values()) == pytest.approx(
        sum(e for _, _, e in rows))
