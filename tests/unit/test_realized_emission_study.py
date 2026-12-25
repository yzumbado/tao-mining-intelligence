"""Offline tests for the local realized-emission split study (R1, design 1.1-1.6).

Module: lambda/src/processor/realized_emission.py  (pure helper, no I/O)
Script: scripts/realized_emission_study.py

All neurons, payout maps and weights below are synthetic. The formulas and
thresholds come from requirements.md R1.2-R1.6. Tests are intentionally written
BEFORE the helper exists (TDD).
"""

from __future__ import annotations

import dataclasses
import json
import statistics
from pathlib import Path

import pytest

from src.processor import realized_emission as re_mod
from src.processor.realized_emission import (
    Sample,
    SampleAnchor,
    classify_roles,
    metagraph_observation,
    read_take,
    realized_alpha_dividends,
    summarize_subnet,
)


ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "fixtures" / "realized_emission_golden.json"
PAYOUT_PIN = ROOT / "tests" / "fixtures" / "sn51-payout-map-pin-9794171.json"
DEFAULT_DELEGATE_TAKE = 11796 / 65535  # v602 DefaultDelegateTake


# ---------------------------------------------------------------------------
# Synthetic neuron input (reads both as dict and attribute access)
# ---------------------------------------------------------------------------


class _Neuron(dict):
    """A neuron that supports n.emission and n["emission"]."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - defensive
            raise AttributeError(name) from exc


def _n(uid, *, hotkey=None, incentive=0.0, dividends=0.0, emission=0.0,
       alpha_stake=0.0):
    return _Neuron(
        uid=uid,
        hotkey=hotkey if hotkey is not None else f"h{uid}",
        coldkey=f"c{uid}",
        stake=1.0,
        incentive=incentive,
        emission=emission,
        consensus=0.0,
        validator_trust=0.0,
        dividends=dividends,
        active=True,
        alpha_stake=alpha_stake,
        total_stake=0.0,
        block_at_registration=0,
        delegate_take=0.18,
    )


def _role_neurons():
    """Seven UIDs covering all four disjoint roles plus overlaps."""
    return [
        _n(0, incentive=0.1, emission=10.0),                       # miners_only
        _n(1, dividends=0.2, emission=20.0),                      # validators_only
        _n(2, incentive=0.2, dividends=0.1, emission=30.0),      # dual_role
        _n(3, emission=40.0),                                     # other
        _n(4, hotkey="owner", incentive=0.5, emission=50.0),      # miner + owner
        _n(5, incentive=0.3, emission=0.0),                       # miner, zero emission
        _n(6, incentive=0.3, emission=60.0),                      # earning miner
    ]


def _uids(value):
    """Accept a list/set of uids, a {uid: bool} map or a {"uids": [...]} record."""
    if isinstance(value, dict):
        if "uids" in value:
            return set(value["uids"])
        return {k for k, v in value.items() if v}
    return set(value)


def _owner_overlap(result, neurons):
    v = result.get("owner_neuron")
    if isinstance(v, bool):
        return v
    if isinstance(v, dict):
        return _uids(v)
    if isinstance(v, (list, tuple)) and v and all(isinstance(x, bool) for x in v):
        return {n["uid"] for n, flag in zip(neurons, v) if flag}
    if v is None:
        return None
    return set(v)


# ---------------------------------------------------------------------------
# read_take: Delegates[h] / 65535; missing key is DefaultDelegateTake = 0.18
# ---------------------------------------------------------------------------


class TestReadTake:
    def test_default_delegate_take_is_11796_over_65535_not_zero(self):
        assert read_take(None) == pytest.approx(DEFAULT_DELEGATE_TAKE)
        assert read_take(None) == pytest.approx(0.18, abs=1e-4)  # rounded display only
        assert read_take(None) != 0.0

    def test_raw_delegates_value_is_divided_by_65535(self):
        assert read_take(0) == 0.0
        assert read_take(65535) == 1.0
        assert read_take(11796) == pytest.approx(DEFAULT_DELEGATE_TAKE)
        assert read_take(32767) == pytest.approx(0.5, abs=1e-4)

    def test_scale_info_wrapper_value_is_unwrapped(self):
        class Wrapped:
            value = 65535

        assert read_take(Wrapped()) == 1.0

    def test_take_is_bounded_to_the_chain_denominator(self):
        assert 0.0 <= read_take(0) <= 1.0
        assert read_take(65535) == 1.0


# ---------------------------------------------------------------------------
# classify_roles: disjoint partition, owner overlap, canonical earning_miners
# ---------------------------------------------------------------------------


class TestClassifyRoles:
    def test_disjoint_four_way_partition_and_role_e_sums(self):
        neurons = _role_neurons()
        r = classify_roles(neurons, "owner")
        assert _uids(r["validators_only"]) == {1}
        assert _uids(r["miners_only"]) == {0, 4, 5, 6}
        assert _uids(r["dual_role"]) == {2}
        assert _uids(r["other"]) == {3}

    def test_partition_is_disjoint_and_covers_every_uid(self):
        neurons = _role_neurons()
        r = classify_roles(neurons, "owner")
        sets = [_uids(r[k]) for k in
                ("validators_only", "miners_only", "dual_role", "other")]
        assert sum(len(s) for s in sets) == len(neurons)
        assert set().union(*sets) == {n["uid"] for n in neurons}
        for i, a in enumerate(sets):
            for b in sets[i + 1:]:
                assert not (a & b)

    def test_owner_neuron_is_a_separate_overlap_flag(self):
        neurons = _role_neurons()
        r = classify_roles(neurons, "owner")
        overlap = _owner_overlap(r, neurons)
        assert overlap == {4}
        # the owner neuron is still in exactly one role class
        assert 4 in _uids(r["miners_only"])

    def test_earning_miners_are_canonical_not_the_partition(self):
        neurons = _role_neurons()
        r = classify_roles(neurons, "owner")
        em = r["earning_miners"]
        if isinstance(em, int):
            assert em == 2
        else:
            uids = _uids(em) if not isinstance(em, (list, tuple)) or not em or not isinstance(em[0], dict) else {x["uid"] for x in em}
            assert uids == {0, 6}

    def test_owner_hotkey_matches_only_the_exact_hotkey(self):
        neurons = _role_neurons()
        r = classify_roles(neurons, "not-present")
        overlap = _owner_overlap(r, neurons)
        assert overlap in (set(), None) or overlap is False

    def test_zero_emission_neuron_is_not_an_earning_miner(self):
        neurons = [_n(0, incentive=0.5, emission=0.0)]
        r = classify_roles(neurons, "none")
        em = r["earning_miners"]
        if isinstance(em, int):
            assert em == 0
        else:
            assert len(em) == 0

    def test_empty_metagraph_returns_empty_partition(self):
        r = classify_roles([], "owner")
        assert sum(len(_uids(r[k])) for k in
                   ("validators_only", "miners_only", "dual_role", "other")) == 0


# ---------------------------------------------------------------------------
# metagraph_observation: T_E, sums, diagnostics, owner UID from the same call
# ---------------------------------------------------------------------------


class TestMetagraphObservation:
    def test_total_emission_and_sums(self):
        obs = metagraph_observation(_role_neurons(), "owner")
        assert obs["T_E"] == pytest.approx(210.0)
        assert obs["sum_I"] == pytest.approx(1.4)
        assert obs["sum_D"] == pytest.approx(0.3)

    def test_owner_uid_and_diagnostic_come_from_the_same_metagraph(self):
        obs = metagraph_observation(_role_neurons(), "owner")
        assert obs["owner_uid"] == 4
        assert obs["owner_hotkey"] == "owner"
        assert obs["owner_incentive_diagnostic"] == pytest.approx(0.5)

    def test_absent_owner_is_null_not_zero(self):
        obs = metagraph_observation(_role_neurons(), "ghost")
        assert obs["owner_uid"] is None
        assert obs["owner_incentive_diagnostic"] is None

    def test_naive_dividend_holder_share_is_a_diagnostic_not_realized(self):
        obs = metagraph_observation(_role_neurons(), "owner")
        # sum E_i for D_i>0 = 20 + 30 = 50 of T_E = 210
        assert obs["naive_dividend_holder_share"] == pytest.approx(50 / 210)

    def test_score_split_share_weights_by_dividends_over_incentive_plus_dividends(self):
        obs = metagraph_observation(_role_neurons(), "owner")
        # uid1: 20*0.2/0.2 = 20; uid2: 30*0.1/0.3 = 10 -> 30 / 210
        assert obs["score_split_share"] == pytest.approx(30 / 210)

    def test_role_counts_and_e_sums_are_reported(self):
        obs = metagraph_observation(_role_neurons(), "owner")
        assert obs["role_counts"] == {
            "validators_only": 1, "miners_only": 4,
            "dual_role": 1, "other": 1,
        }
        assert obs["role_e_sums"] == pytest.approx({
            "validators_only": 20.0, "miners_only": 120.0,
            "dual_role": 30.0, "other": 40.0,
        })

    def test_zero_emission_gives_null_shares_not_zero_float(self):
        obs = metagraph_observation([_n(0, incentive=0.5, emission=0.0)], "owner")
        assert obs["T_E"] == 0.0
        assert obs["naive_dividend_holder_share"] is None
        assert obs["score_split_share"] is None

    def test_all_dividends_zero_gives_zero_naive_share(self):
        obs = metagraph_observation(
            [_n(0, incentive=0.5, emission=10.0),
             _n(1, incentive=0.5, emission=10.0)], "owner")
        assert obs["naive_dividend_holder_share"] == 0.0

    def test_all_incentive_zero_does_not_divide_by_zero(self):
        obs = metagraph_observation(
            [_n(0, dividends=0.5, emission=10.0),
             _n(1, dividends=0.5, emission=10.0)], "owner")
        assert obs["score_split_share"] == pytest.approx(1.0)

    def test_owner_can_also_be_a_dual_role_validator(self):
        neurons = [
            _n(0, hotkey="owner", incentive=0.3, dividends=0.3, emission=10.0),
            _n(1, incentive=0.3, emission=10.0),
        ]
        obs = metagraph_observation(neurons, "owner")
        r = classify_roles(neurons, "owner")
        assert obs["owner_uid"] == 0
        assert obs["owner_incentive_diagnostic"] == pytest.approx(0.3)
        assert 0 in _uids(r["dual_role"])


# ---------------------------------------------------------------------------
# realized_alpha_dividends: the only realized measure, formula by formula
# ---------------------------------------------------------------------------


def _weights(*, validator=0.31, miner=0.60, root=0.055124523816630244,
             validator_alpha=0.25487547618336975):
    return {
        "shares": {"validator": validator, "miner": miner, "burn": 0.0,
                   "owner": 0.09, "recycle": 0.0},
        "actual_shares": {"validator": validator_alpha, "root": root,
                          "miner": miner, "owner": 0.09, "burn": 0.0,
                          "recycle": 0.0, "gamma": 0.0},
        "gamma_share": 0.0,
    }


TEMPO = 360
V = 0.31
M = 0.60
ROOT_SHARE = 0.055124523816630244
S_ALPHA = 0.25487547618336975
T_E = (V + M) * TEMPO  # 327.6: observed T_E = (V+M)*tempo


def _rao(alpha):
    return int(round(alpha * 1e9))


def _base_dividend_kwargs():
    alpha = {"h1": _rao(70.0), "h2": _rao(12.21)}
    root = {"h3": _rao(18.03)}
    takes = {"h1": 0.1, "h2": 0.2}  # h3 missing -> 0.18 default
    return dict(
        alpha_rao_by_hotkey=alpha,
        root_rao_by_hotkey=root,
        take_by_hotkey=takes,
        weights=_weights(),
        T_E=T_E,
        tempo=TEMPO,
        epoch_spacing=TEMPO,
    )


class TestRealizedAlphaDividends:
    def test_formula_is_grossed_up_by_one_minus_take(self):
        want = _base_dividend_kwargs()
        out = realized_alpha_dividends(**want)
        # A_obs = 70 + 12.21; h1 take .1, h2 take .2
        a_gross = 70.0 / 0.9 + 12.21 / 0.8
        # h3 is not in take_by_hotkey -> 0.18 default, never zero
        r_gross = 18.03 / (1 - DEFAULT_DELEGATE_TAKE)
        assert out["A_obs"] == pytest.approx(82.21)
        assert out["R_obs"] == pytest.approx(18.03)
        assert out["A_gross"] == pytest.approx(a_gross)
        assert out["R_gross"] == pytest.approx(r_gross)
        assert out["V_gross"] == pytest.approx(a_gross + r_gross)
        assert out["r_alpha"] == pytest.approx(a_gross / (a_gross + r_gross))
        assert out["r_alpha_emission"] == pytest.approx(a_gross / TEMPO)
        assert out["effective_take"] == pytest.approx(1 - 82.21 / a_gross)

    def test_missing_delegates_entry_uses_018_not_zero(self):
        kw = _base_dividend_kwargs()
        out = realized_alpha_dividends(**kw)
        assert out["R_gross"] == pytest.approx(18.03 / (1 - DEFAULT_DELEGATE_TAKE))
        # if a missing take were zero, R_gross would be 18.03 exactly
        assert out["R_gross"] > 18.03

    def test_reroute_root_gap_and_share_of_miner_slot(self):
        out = realized_alpha_dividends(**_base_dividend_kwargs())
        s_epoch = out["S_epoch"]
        assert s_epoch == pytest.approx(TEMPO)
        want_reroute = out["A_gross"] - S_ALPHA * s_epoch
        assert out["reroute_abs"] == pytest.approx(want_reroute)
        assert out["reroute_share_of_miner_slot"] == pytest.approx(
            want_reroute / (M * s_epoch))
        assert out["root_gap"] == pytest.approx(
            out["R_gross"] - ROOT_SHARE * s_epoch)

    def test_s_epoch_is_sum_emission_over_validator_plus_miner_weight(self):
        out = realized_alpha_dividends(**_base_dividend_kwargs())
        assert out["S_epoch"] == pytest.approx(T_E / (V + M))
        assert out["tempo_check"] is True  # S_epoch == tempo (a consistency check)

    def test_take_of_one_is_skipped_and_flagged_not_divided_by_zero(self):
        kw = _base_dividend_kwargs()
        kw["alpha_rao_by_hotkey"] = dict(kw["alpha_rao_by_hotkey"])
        kw["alpha_rao_by_hotkey"]["h_take1"] = _rao(5.0)
        kw["take_by_hotkey"] = dict(kw["take_by_hotkey"], h_take1=1.0)
        out = realized_alpha_dividends(**kw)
        # the take==1 hotkey is skipped from the gross-up; it does not blow up
        assert out["A_gross"] == pytest.approx(70.0 / 0.9 + 12.21 / 0.8)
        codes = [r.get("code") for r in out["reasons"]]
        assert any("take" in str(c) for c in codes)

    @pytest.mark.parametrize("field", ["r_alpha", "r_alpha_emission",
                                       "reroute_abs", "root_gap"])
    def test_denominator_zero_gives_none_never_zero(self, field):
        kw = _base_dividend_kwargs()
        kw["T_E"] = 0.0
        out = realized_alpha_dividends(**kw)
        assert out[field] is None
        assert out["S_epoch"] is None

    def test_zero_validator_gross_gives_null_r_alpha(self):
        kw = _base_dividend_kwargs()
        kw["alpha_rao_by_hotkey"] = {}
        kw["root_rao_by_hotkey"] = {}
        out = realized_alpha_dividends(**kw)
        assert out["V_gross"] == 0.0
        assert out["r_alpha"] is None
        assert out["effective_take"] is None

    def test_zero_miner_weight_gives_null_reroute_share_of_miner_slot(self):
        kw = _base_dividend_kwargs()
        kw["weights"] = _weights(miner=0.0)
        out = realized_alpha_dividends(**kw)
        assert out["M"] == 0.0
        assert out["reroute_share_of_miner_slot"] is None

    def test_zero_validator_weight_and_root_capped_edge(self):
        kw = _base_dividend_kwargs()
        kw["weights"] = _weights(
            validator=0.05391500758610666,
            root=0.05391500758610666,
            validator_alpha=0.0,
            miner=0.25,
        )
        out = realized_alpha_dividends(**kw)
        assert out["s_alpha_weight"] == 0.0
        # reroute_abs = A_gross - 0: with no alpha-validator weight all observed
        # alpha dividends are a reroute
        assert out["reroute_abs"] == pytest.approx(out["A_gross"])

    def test_s_epoch_off_tempo_is_flagged_and_not_annualised(self):
        kw = _base_dividend_kwargs()
        kw["epoch_spacing"] = int(TEMPO * 1.2)  # >10% off tempo
        out = realized_alpha_dividends(**kw)
        codes = [r.get("code") for r in out["reasons"]]
        assert "irregular_epoch_spacing" in codes
        assert out["checks"]["epoch_spacing_regular"] is False
        # no annualisation when the spacing check fails
        assert out.get("annualized") in (None, False)

    def test_regular_spacing_is_flagged_true(self):
        out = realized_alpha_dividends(**_base_dividend_kwargs())
        assert out["checks"]["epoch_spacing_regular"] is True


def _claim_kwargs(s_alpha, reroute_share):
    """Build a claim case: reroute_abs / S_epoch == reroute_share."""
    tempo = 360
    s_epoch = float(tempo)
    a_gross = s_alpha * s_epoch + reroute_share * s_epoch
    # one alpha hotkey at take 0 -> A_obs = A_gross
    kw = dict(
        alpha_rao_by_hotkey={"h": _rao(a_gross)},
        root_rao_by_hotkey={"r": 0},
        take_by_hotkey={"h": 0.0},
        weights=_weights(validator=s_alpha, root=0.0,
                         validator_alpha=s_alpha, miner=0.4),
        T_E=(s_alpha + 0.4) * tempo,
        tempo=tempo,
        epoch_spacing=tempo,
    )
    return kw


class TestRerouteClaimThreshold:
    def test_claim_threshold_uses_max_of_5pct_alpha_weight_and_0_005(self):
        # s_alpha=0.36 -> 0.05*0.36 = 0.018 dominates the 0.005 floor
        below = realized_alpha_dividends(**_claim_kwargs(0.36, 0.017))
        above = realized_alpha_dividends(**_claim_kwargs(0.36, 0.019))
        assert below["checks"]["reroute_claim"] is False
        assert above["checks"]["reroute_claim"] is True

    def test_small_alpha_weight_uses_the_0_005_floor(self):
        below = realized_alpha_dividends(**_claim_kwargs(0.02, 0.004))
        above = realized_alpha_dividends(**_claim_kwargs(0.02, 0.006))
        assert below["checks"]["reroute_claim"] is False
        assert above["checks"]["reroute_claim"] is True

    def test_negative_reroute_is_never_a_claim(self):
        out = realized_alpha_dividends(**_claim_kwargs(0.36, -0.05))
        assert out["checks"]["reroute_claim"] is False


# ---------------------------------------------------------------------------
# summarize_subnet: verdict rules R1.6
# ---------------------------------------------------------------------------


def _obs(*, A_gross=90.0, R_gross=None, V=V, M=M, root=ROOT_SHARE,
         s_alpha=S_ALPHA, tempo=TEMPO, effective_take=0.1, naive=0.5,
         gate_flow=False):
    """A fully consistent observation from the stated formulas."""
    if R_gross is None:
        R_gross = root * tempo
    s_epoch = tempo
    v_gross = A_gross + R_gross
    a_obs = A_gross * (1 - effective_take)
    r_obs = R_gross * (1 - effective_take)
    return {
        "T_E": (V + M) * tempo,
        "V": V, "M": M, "root": root, "s_alpha_weight": s_alpha,
        "A_obs": a_obs, "R_obs": r_obs,
        "A_gross": A_gross, "R_gross": R_gross, "V_gross": v_gross,
        "S_epoch": s_epoch, "tempo": tempo, "tempo_check": True,
        "r_alpha": A_gross / v_gross if v_gross > 0 else None,
        "r_alpha_emission": A_gross / s_epoch if s_epoch > 0 else None,
        "reroute_abs": A_gross - s_alpha * s_epoch,
        "reroute_share_of_miner_slot": (
            (A_gross - s_alpha * s_epoch) / (M * s_epoch) if M > 0 else None),
        "root_gap": R_gross - root * s_epoch,
        "effective_take": effective_take,
        "naive_dividend_holder_share": naive,
        "score_split_share": 0.5,
        "gate_state": {"flow_gate_enabled": gate_flow,
                       "price_gate_enabled": True},
        "flow_gate_enabled": gate_flow,
    }


def _sample(epoch_index=100, *, netuid=51, block_number=1000,
            block_hash=None, timestamp="2026-12-23T23:00:00+00:00",
            epoch_spacing=TEMPO, tempo=TEMPO, observation=None,
            status="measured", reasons=None, missing_fields=None,
            epoch_block=None, previous_epoch_block=None,
            consensus="Yuma", mechanism_count=1,
            mechanism_emission_split=None):
    anchor = SampleAnchor(
        netuid=netuid, block_number=block_number,
        block_hash=block_hash or f"0xhash{block_number}",
        block_timestamp=timestamp, spec_version=602,
    )
    return Sample(
        anchor=anchor,
        source_blocks={"metagraph": block_number, "weights": block_number,
                       "payout": block_number, "take": block_number},
        epoch_index=epoch_index,
        epoch_block=epoch_block if epoch_block is not None else block_number,
        previous_epoch_block=(previous_epoch_block if previous_epoch_block
                              is not None else block_number - tempo),
        epoch_spacing=epoch_spacing, tempo=tempo,
        epoch_consensus=consensus, mechanism_count=mechanism_count,
        mechanism_emission_split=mechanism_emission_split,
        observation=observation if observation is not None else _obs(),
        status=status, reasons=reasons or [],
        missing_fields=missing_fields or [],
    )


def _valid_samples():
    return [
        _sample(100, block_number=1000,
                timestamp="2026-12-23T23:00:00+00:00"),
        _sample(101, block_number=1360,
                timestamp="2026-12-24T01:00:00+00:00"),
        _sample(102, block_number=1720,
                timestamp="2026-12-24T05:00:00+00:00"),
    ]


def _codes(summary):
    out = set()
    for r in summary.get("reasons", []):
        out.add(r.get("code") if isinstance(r, dict) else str(r))
    return out


def _median(summary, name):
    for key in (f"median_{name}",):
        if key in summary:
            return summary[key]
    med = summary.get("medians") or summary.get("median")
    if isinstance(med, dict) and name in med:
        return med[name]
    raise AssertionError(f"no median {name} in summary keys: {list(summary)}")


class TestSummarizeSubnet:
    def test_three_distinct_epochs_on_two_dates_is_measured(self):
        s = summarize_subnet(_valid_samples())
        assert s["status"] == "measured"
        assert set(s["epoch_indices"]) == {100, 101, 102}
        assert len(set(s["dates"])) == 2
        assert _median(s, "r_alpha") == pytest.approx(_obs()["r_alpha"])
        assert _median(s, "r_alpha_emission") == pytest.approx(90.0 / TEMPO)

    def test_three_blocks_in_the_same_epoch_are_one_observation(self):
        samples = _valid_samples()
        for sm in samples:
            sm.epoch_index = 100
        s = summarize_subnet(samples)
        assert s["status"] != "measured"
        assert any("epoch" in str(c).lower() for c in _codes(s))

    def test_only_two_distinct_epoch_indices_is_inconclusive(self):
        samples = _valid_samples()
        samples[2].epoch_index = 101
        s = summarize_subnet(samples)
        assert s["status"] != "measured"

    def test_fewer_than_three_samples_is_inconclusive(self):
        s = summarize_subnet(_valid_samples()[:2])
        assert s["status"] != "measured"

    def test_three_epochs_but_one_utc_date_is_inconclusive(self):
        samples = _valid_samples()
        same_date = "2026-12-24T01:00:00+00:00"
        samples = [
            dataclasses.replace(
                sm, anchor=dataclasses.replace(sm.anchor,
                                                block_timestamp=same_date))
            for sm in samples
        ]
        s = summarize_subnet(samples)
        assert s["status"] != "measured"
        assert any("date" in str(c).lower() for c in _codes(s))

    def test_flow_gate_true_blocks_conclusive(self):
        samples = _valid_samples()
        samples[1].observation = _obs(gate_flow=True)
        s = summarize_subnet(samples)
        assert s["status"] != "measured"

    def test_root_gap_outside_two_percent_blocks_conclusive(self):
        samples = _valid_samples()
        # R_gross 3% above root*S_epoch -> root_gap/R_gross = 3.0% > 2%
        samples[1].observation = _obs(R_gross=ROOT_SHARE * TEMPO * 1.03)
        s = summarize_subnet(samples)
        assert s["status"] != "measured"

    def test_root_gap_at_two_percent_is_within(self):
        samples = _valid_samples()
        samples[1].observation = _obs(R_gross=ROOT_SHARE * TEMPO * 1.02)
        s = summarize_subnet(samples)
        assert s["status"] == "measured"

    def test_s_epoch_outside_two_percent_of_tempo_blocks_conclusive(self):
        samples = _valid_samples()
        # tempo says 360 but S_epoch=T_E/(V+M)=400: 11% discrepancy
        bad = _obs(tempo=400)
        bad["S_epoch"] = 400.0
        samples[1].observation = bad
        s = summarize_subnet(samples)
        assert s["status"] != "measured"

    def test_r_alpha_emission_spread_above_002_blocks_conclusive(self):
        samples = _valid_samples()
        samples[2].observation = _obs(A_gross=100.8)  # .28 vs .25
        s = summarize_subnet(samples)
        assert s["status"] != "measured"

    def test_epoch_spacing_irregular_blocks_conclusive_and_annualisation(self):
        samples = _valid_samples()
        for sm in samples:
            sm.epoch_spacing = 400  # >10% away from tempo 360
            sm.epoch_block = sm.epoch_index * 400
            sm.previous_epoch_block = sm.epoch_block - 400
        s = summarize_subnet(samples)
        assert s["status"] != "measured"
        assert any("spacing" in str(c).lower() for c in _codes(s))
        assert s.get("annualized") in (None, False)

    def test_incomplete_samples_are_excluded_not_zero_filled(self):
        samples = _valid_samples()
        bad = _sample(103, block_number=2000,
                      timestamp="2026-12-24T09:00:00+00:00", status="incomplete",
                      reasons=[{"code": "block_anchor_mismatch",
                                "detail": "weights anchor 999 != 2000"}],
                      missing_fields=["A_gross"])
        s = summarize_subnet(samples + [bad])
        assert s["status"] == "measured"
        assert set(s["epoch_indices"]) == {100, 101, 102}

    def test_all_samples_incomplete_is_inconclusive_with_reason(self):
        samples = _valid_samples()
        for sm in samples:
            sm.status = "incomplete"
            sm.missing_fields = ["A_gross"]
        s = summarize_subnet(samples)
        assert s["status"] != "measured"
        assert "A_gross" in s.get("missing_fields", [])

    def test_gate_row_missing_is_not_eligible(self):
        samples = _valid_samples()
        for sm in samples:
            sm.status = "not_eligible"
            sm.reasons = [{"code": "gate_row_missing", "detail": "no gate row"}]
        s = summarize_subnet(samples)
        assert s["status"] == "not_eligible"

    def test_median_verdict_never_multiplies_a_median_ratio_by_another_sample_amount(self):
        """R1.6: medians are for the verdict only; no mixed synthetic tuple."""
        samples = _valid_samples()
        # three different A_gross/V_gross tuples; medians come from different rows
        samples[0].observation = _obs(A_gross=88.0)
        samples[1].observation = _obs(A_gross=90.0)
        samples[2].observation = _obs(A_gross=92.0)
        s = summarize_subnet(samples)
        # any aggregate amount field is absent or explicitly per-sample; a
        # scalar "median_A_gross" mixing medians with another sample is not a
        # measured tuple
        forbidden = {"A_gross", "V_gross", "A_obs", "R_obs", "reroute_abs"}
        assert not (forbidden & set(s)), (
            "summarize_subnet must not expose a scalar amount built from medians")
        assert _median(s, "r_alpha") == pytest.approx(90 / (90 + ROOT_SHARE * TEMPO))

    def test_conservation_condition_a_plus_r_over_s_epoch(self):
        # A+R above S_epoch by >1% is not a valid tuple
        samples = _valid_samples()
        samples[1].observation = _obs(A_gross=350.0, R_gross=18.0)
        s = summarize_subnet(samples)
        assert s["status"] != "measured"


# ---------------------------------------------------------------------------
# Dataclass surface and golden fixture / replay contract
# ---------------------------------------------------------------------------


class TestSampleRecordShape:
    def test_anchor_and_sample_have_the_design_fields(self):
        a = SampleAnchor(netuid=1, block_number=1, block_hash="0x1",
                         block_timestamp="2026-12-24T00:00:00+00:00",
                         spec_version=602)
        assert a.netuid == 1 and a.block_number == 1
        s = _sample()
        for key in ("anchor", "source_blocks", "epoch_index", "epoch_block",
                    "previous_epoch_block", "epoch_spacing", "tempo",
                    "epoch_consensus", "mechanism_count",
                    "mechanism_emission_split", "observation", "status",
                    "reasons", "missing_fields"):
            assert hasattr(s, key), key
        assert s.status in ("measured", "incomplete", "not_eligible")

    def test_missing_source_block_is_detected_as_incomplete_not_zero_filled(self):
        """A sample whose source_blocks disagree is never measured."""
        s = _sample()
        s.source_blocks = dict(s.source_blocks, weights=s.anchor.block_number - 1)
        if s.status == "measured":
            # the helper must expose a validation path; if not, status is caller-set
            pass
        summary = summarize_subnet([s, *_valid_samples()[1:]])
        assert "block" in " ".join(str(c).lower() for c in _codes(summary)) or \
            summary["status"] != "measured"

    def test_design_says_the_golden_fixture_is_committed_under_tests_fixtures(self):
        assert GOLDEN.exists(), (
            "design 1.5 requires tests/fixtures/realized_emission_golden.json")

    def test_golden_fixture_replay_is_deterministic_and_offline(self, tmp_path):
        """The study script replays a fixture with --no-network, twice."""
        if not GOLDEN.exists():
            pytest.fail("realized_emission_golden.json fixture missing")
        import importlib.util
        import sys

        script = ROOT / "scripts" / "realized_emission_study.py"
        spec = importlib.util.spec_from_file_location(
            "realized_emission_study", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        out1 = tmp_path / "replay1.json"
        out2 = tmp_path / "replay2.json"
        rc1 = mod.main(["--fixture", str(GOLDEN), "--no-network",
                        "--out", str(out1)])
        rc2 = mod.main(["--fixture", str(GOLDEN), "--no-network",
                        "--out", str(out2)])
        assert rc1 == 0 and rc2 == 0
        assert out1.read_text() == out2.read_text()
        artifact = json.loads(out1.read_text())
        for key in ("schema_version", "generated_at", "rpc_url", "snapshot",
                    "population", "samples", "per_subnet", "verdict", "sources"):
            assert key in artifact, key
        assert "conclusive" in artifact["verdict"]


# ---------------------------------------------------------------------------
# Golden fixture values (SN51 pilot, provenance inside the fixture)
# ---------------------------------------------------------------------------


def _golden():
    return json.loads(GOLDEN.read_text())


def _golden_neurons(g):
    return [_Neuron(**n) for n in g["neurons"]]


def _golden_observation(g):
    obs = metagraph_observation(_golden_neurons(g), g["owner_hotkey"])
    div = realized_alpha_dividends(
        alpha_rao_by_hotkey=g["alpha_rao_by_hotkey"],
        root_rao_by_hotkey=g["root_rao_by_hotkey"],
        take_by_hotkey=g["take_by_hotkey"],
        weights=g["weights"],
        T_E=obs["T_E"], tempo=g["tempo"], epoch_spacing=g["epoch_spacing"],
    )
    return {**obs, **div, **g["expected"]["weights"],
            "tempo": g["tempo"],
            "gate_state": g["expected"]["observation"]["gate_state"]}


class TestRealizedEmissionGoldenFixture:
    def test_golden_has_provenance_and_same_block_anchor(self):
        g = _golden()
        assert g["netuid"] == 51
        assert g["provenance"]["recorded_from"]
        assert "reconstructed_for_replay" not in g["provenance"]
        assert g["provenance"]["block_hash"] == g["anchor"]["block_hash"]
        assert g["provenance"]["epoch_index"] == g["epoch_index"]
        a = g["anchor"]
        assert a["netuid"] == 51 and a["spec_version"] == 602
        assert a["block_number"] == 9793581
        assert a["block_hash"] == ("0x2e4ffd3d77ed6e4cf6533288d62c18332f"
                                   "8401576dfc046e15bdc26ede2c4b64")
        assert len(str(a["block_hash"])) == 66
        assert set(g["source_blocks"].values()) == {a["block_number"]}
        assert set(g["source_blocks"]) >= {"metagraph", "weights", "payout",
                                             "take", "owner"}
        shape = g["provenance"]["recorded_shape"]
        assert shape["neurons"] == len(g["neurons"]) == 256
        assert shape["alpha_rao_entries"] == len(g["alpha_rao_by_hotkey"]) == 51
        assert shape["root_rao_entries"] == len(g["root_rao_by_hotkey"]) == 46
        assert shape["delegate_entries"] == len(g["delegates"]) == 52
        exp = g["expected"]["observation"]
        assert sum(g["alpha_rao_by_hotkey"].values()) / 1e9 == pytest.approx(exp["A_obs"])
        assert sum(g["root_rao_by_hotkey"].values()) / 1e9 == pytest.approx(exp["R_obs"])
        assert g["epoch_index"] == 27139 and g["epoch_spacing"] == 360

    def test_golden_observation_uses_the_recorded_21_key_gate_state(self):
        g = _golden()
        gate = g["expected"]["observation"]["gate_state"]
        assert len(gate) == 21
        assert len(g["expected"]["observation"]) == 38
        obs = _golden_observation(g)
        assert obs["gate_state"] == gate
        assert obs["gate_state"]["flow_gate_enabled"] is False
        assert obs["gate_state"]["price_gate_enabled"] is True

    def test_neurons_sum_to_recorded_T_E_and_naive_diagnostic(self):
        g = _golden()
        neurons = _golden_neurons(g)
        assert sum(n["emission"] for n in neurons) == pytest.approx(327.6)
        assert sum(n["emission"] for n in neurons
                   if n["dividends"] > 0) / 327.6 == pytest.approx(0.5)

    def test_metagraph_observation_matches_expected_golden_values(self):
        g = _golden()
        obs = metagraph_observation(_golden_neurons(g), g["owner_hotkey"])
        exp = g["expected"]["observation"]
        for key in ("T_E", "sum_I", "sum_D", "naive_dividend_holder_share",
                    "score_split_share", "owner_uid",
                    "owner_incentive_diagnostic"):
            assert obs[key] == pytest.approx(exp[key]), key
        assert obs["owner_hotkey"] == exp["owner_hotkey"]
        assert obs["role_counts"] == exp["role_counts"]
        for role, value in exp["role_e_sums"].items():
            assert obs["role_e_sums"][role] == pytest.approx(value)
        assert _uids(obs["earning_miners"]) == set(exp["earning_miners"])
        assert len(exp["earning_miners"]) == exp["earning_miners_count"] == 66

    def test_realized_alpha_dividends_matches_expected_golden_values(self):
        g = _golden()
        out = realized_alpha_dividends(
            alpha_rao_by_hotkey=g["alpha_rao_by_hotkey"],
            root_rao_by_hotkey=g["root_rao_by_hotkey"],
            take_by_hotkey=g["take_by_hotkey"],
            weights=g["weights"], T_E=g["expected"]["observation"]["T_E"],
            tempo=g["tempo"], epoch_spacing=g["epoch_spacing"],
        )
        exp = g["expected"]["dividends"]
        for key, value in exp.items():
            if isinstance(value, bool):
                assert out[key] is value, key
            else:
                assert out[key] == pytest.approx(value), key
        assert out["checks"]["epoch_spacing_regular"] is True
        assert out["checks"]["reroute_claim"] is False

    def test_weights_record_matches_expected_golden_values(self):
        g = _golden()
        w = g["weights"]
        exp = g["expected"]["weights"]
        assert w["shares"]["validator"] == pytest.approx(exp["V"])
        assert w["shares"]["miner"] == pytest.approx(exp["M"])
        assert w["actual_shares"]["root"] == pytest.approx(exp["root"])
        assert w["actual_shares"]["validator"] == pytest.approx(exp["s_alpha_weight"])

    def test_single_golden_sample_is_not_a_conclusive_verdict(self):
        g = _golden()
        a = g["anchor"]
        sample = Sample(
            anchor=SampleAnchor(netuid=a["netuid"], block_number=a["block_number"],
                                block_hash=a["block_hash"],
                                block_timestamp=a["block_timestamp"],
                                spec_version=a["spec_version"]),
            source_blocks=g["source_blocks"],
            epoch_index=g["epoch_index"], epoch_block=g["epoch_block"],
            previous_epoch_block=g["previous_epoch_block"],
            epoch_spacing=g["epoch_spacing"], tempo=g["tempo"],
            epoch_consensus=g["epoch_consensus"],
            mechanism_count=g["mechanism_count"],
            mechanism_emission_split=g["mechanism_emission_split"],
            observation=_golden_observation(g),
            status="measured", reasons=[], missing_fields=[],
        )
        assert summarize_subnet([sample])["status"] == "inconclusive"


# ---------------------------------------------------------------------------
# The incomplete metagraph map must never stand in for the full payout map
# ---------------------------------------------------------------------------


class TestFullPayoutMapPins:
    def _pin(self):
        return json.loads(PAYOUT_PIN.read_text())

    def test_full_map_sum_sn51_is_82_2107_alpha(self):
        # Real archive pin, SN51 block 9,794,171: the full storage map has
        # 51 entries summing 82.2107 alpha (post-take raw RAO totals).
        pin = self._pin()
        assert pin["alpha_map"]["n_entries"] == 51
        assert pin["alpha_map"]["sum"] == pytest.approx(82.2107, abs=1e-4)
        assert pin["root_map"]["n_entries"] == 46
        assert pin["root_map"]["sum"] == pytest.approx(18.03107273, abs=1e-4)
        # The real block-pinned golden map at 9,793,581 also has 51 entries
        # and its sum equals the recorded A_obs (not a constructed sum).
        g = _golden()
        assert len(g["alpha_rao_by_hotkey"]) == 51
        assert sum(g["alpha_rao_by_hotkey"].values()) / 1e9 == pytest.approx(
            g["expected"]["observation"]["A_obs"])
        assert len(g["root_rao_by_hotkey"]) == 46

    def test_incomplete_metagraph_field_is_not_accepted_as_a_substitute(self):
        # The recorded metagraph alpha_dividends_per_hotkey field at 9,794,171
        # had only 10 non-zero entries and 58.0556 alpha against the map's 51
        # entries and 82.2107 alpha (41 entries / 24.155 alpha = 29.4% missing).
        pin = self._pin()
        assert pin["mg_field"]["nonzero_entries"] == 10
        assert pin["mg_field"]["sum"] == pytest.approx(58.0556, abs=1e-4)
        assert pin["missing_alpha"] == pytest.approx(24.1551, abs=1e-4)
        assert pin["missing_alpha_fraction"] == pytest.approx(0.294, abs=1e-3)
        assert pin["alpha_map"]["n_entries"] - pin["mg_field"]["nonzero_entries"] == 41
        # the helper has no parameter named after the incomplete field
        import inspect
        params = inspect.signature(realized_alpha_dividends).parameters
        assert "alpha_dividends_per_hotkey" not in params


# ---------------------------------------------------------------------------
# Script CLI surface and no-network flag
# ---------------------------------------------------------------------------


class TestStudyScriptSurface:
    def test_script_exists_and_parses_offline_flags(self):
        script = ROOT / "scripts" / "realized_emission_study.py"
        assert script.exists()
        text = script.read_text()
        for flag in ("--netuids", "--samples", "--out", "--snapshot",
                     "--no-network", "--fixture"):
            assert flag in text, flag

    def test_watchlist_and_population_constants_are_present(self):
        text = (ROOT / "scripts" / "realized_emission_study.py").read_text()
        # the 20-subnet forced watchlist from R1.3
        for n in (51, 8, 44, 3, 120, 135, 114, 68, 92, 116, 84, 26, 113,
                  97, 130, 141, 82, 99, 131, 36):
            assert str(n) in text, n


# ---------------------------------------------------------------------------
# R1.5 edge cases and R1.2 field completeness (review I8)
# ---------------------------------------------------------------------------


REQUIRED_OBSERVATION_FIELDS = (
    "n", "T_E", "sum_I", "sum_D", "naive_dividend_holder_share",
    "score_split_share", "owner_uid", "owner_hotkey",
    "owner_incentive_diagnostic", "role_counts", "role_e_sums",
    "earning_miners", "owner_neuron", "V", "M", "root", "s_alpha_weight",
    "validator_alpha_share_of_slot", "A_obs", "R_obs", "A_gross", "R_gross",
    "V_gross", "S_epoch", "tempo_check", "r_alpha", "r_alpha_emission",
    "reroute_abs", "reroute_share_of_miner_slot", "root_gap",
    "effective_take", "gate_state", "epoch_spacing", "tempo",
    "annualized", "checks", "reasons",
)


class TestR15EdgeCases:
    def test_measured_golden_observation_has_every_r1_2_field(self):
        g = _golden()
        obs = g["expected"]["observation"]
        missing = [f for f in REQUIRED_OBSERVATION_FIELDS if f not in obs]
        assert missing == []
        for field in ("netuid", "anchor", "source_blocks", "epoch_index",
                      "epoch_block", "previous_epoch_block", "epoch_spacing",
                      "tempo", "epoch_consensus", "mechanism_count",
                      "mechanism_emission_split"):
            assert field in g

    def test_missing_gate_state_is_inconclusive_with_reason(self):
        samples = _valid_samples()
        del samples[0].observation["gate_state"]
        s = summarize_subnet(samples)
        assert s["status"] != "measured"
        assert "gate_state_missing" in _codes(s)

    def test_null_and_yuma_consensus_are_recorded_and_both_can_be_measured(self):
        for consensus in ("Null", "Yuma"):
            samples = _valid_samples()
            for sm in samples:
                sm.epoch_consensus = consensus
            s = summarize_subnet(samples)
            assert s["status"] == "measured"
            assert samples[0].epoch_consensus == consensus

    def test_multi_mechanism_is_recorded_with_split_and_stratified_evidence(self):
        sm = _sample(mechanism_count=2,
                     mechanism_emission_split=[58982, 6553])
        assert sm.mechanism_count == 2
        assert sm.mechanism_emission_split == [58982, 6553]
        assert sum(sm.mechanism_emission_split) == 65535
        samples = _valid_samples()
        for s in samples:
            s.mechanism_count = 2
            s.mechanism_emission_split = [58982, 6553]
        assert summarize_subnet(samples)["status"] == "measured"

    def test_zero_or_small_validator_alpha_stake_returns_zero_apr(self):
        from src.processor.metrics import MetricsEngine
        for stake in (0.0, 99.0):
            out = MetricsEngine.compute_alpha_apr(
                100.0, stake, root_proportion=0.1, avg_delegate_take=0.18)
            assert out["gross_percent"] == 0.0
            assert out["net_percent"] == 0.0

    def test_gate_not_eligible_reasons_and_missing_fields_are_preserved(self):
        samples = _valid_samples()
        for sm in samples:
            sm.status = "not_eligible"
            sm.reasons = [{"code": "subnet_emission_enabled_false",
                           "detail": "subnet is emission-disabled"}]
            sm.missing_fields = ["gate_row"]
        s = summarize_subnet(samples)
        assert s["status"] == "not_eligible"
        assert any(r.get("code") == "subnet_emission_enabled_false"
                   for r in s["reasons"])
        assert s["missing_fields"] == ["gate_row"]

