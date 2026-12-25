"""Golden tests: our math against values recorded from the live chain and Taostats.

Fixture: tests/fixtures/chain_golden.json (SN1, SN64, SN95, 2026-12-15).
Taostats values were copied from taostats.io/subnets/<netuid> the same day, so
these tests pin our formulas to an independent source instead of to themselves.
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambda"))

from src.chain_values import root_proportion  # noqa: E402
from src.processor.metrics import MetricsEngine  # noqa: E402
from src.models.schemas import Neuron  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), "..", "fixtures", "chain_golden.json")


@pytest.fixture(scope="module")
def golden():
    with open(FIXTURE) as f:
        return json.load(f)


def _neurons(sub):
    per_day = 7200.0 / sub["tempo"]
    return [
        Neuron(
            uid=n["uid"], hotkey=n["hotkey"], coldkey=n["coldkey"],
            stake=n["stake"], incentive=n["incentive"],
            emission=n["emission"] * per_day, consensus=0.0, validator_trust=0.0,
            dividends=n["dividends"], active=True, alpha_stake=n["alpha_stake"],
            total_stake=0.0, block_at_registration=0,
        )
        for n in sub["neurons"]
    ]


def _rp(golden, sub):
    return root_proportion(golden["tao_root"], golden["tao_weight"],
                           sub["alpha_in"] + sub["alpha_out"])


@pytest.mark.parametrize("netuid", ["1", "64", "95"])
def test_emission_is_conserved(golden, netuid):
    """Sum of per-neuron emission per day equals 82% of 7200 alpha blocks."""
    sub = golden["subnets"][netuid]
    total = sum(n.emission for n in _neurons(sub))
    assert total == pytest.approx(0.82 * 7200, rel=0.01)


@pytest.mark.parametrize("netuid", ["1", "95"])
def test_root_proportion_matches_taostats(golden, netuid):
    sub = golden["subnets"][netuid]
    assert _rp(golden, sub) * 100 == pytest.approx(
        sub["taostats"]["root_proportion_pct"], abs=0.02)


@pytest.mark.parametrize("netuid", ["1", "95"])
def test_alpha_validator_share_matches_taostats(golden, netuid):
    """Validators' alpha share is (1 - root_proportion) x 41% of subnet emission."""
    sub = golden["subnets"][netuid]
    assert (1 - _rp(golden, sub)) * 41 == pytest.approx(
        sub["taostats"]["vali_alpha_pct"], abs=0.05)


@pytest.mark.parametrize("netuid", ["1", "95"])
def test_validator_tao_per_day_matches_taostats(golden, netuid):
    sub = golden["subnets"][netuid]
    val_em = sum(n.emission for n in _neurons(sub) if n.dividends > 0)
    assert val_em * sub["price"] == pytest.approx(
        sub["taostats"]["validator_tao_per_day"], rel=0.01)


BURN_VALIDATION = os.path.join(
    os.path.dirname(__file__), "..", "fixtures",
    "miner_burned_validation_2026-12-24.json")


def _burn_rows():
    with open(BURN_VALIDATION) as f:
        return json.load(f)["rows"]


@pytest.mark.parametrize("netuid", [1, 43, 44, 95, 120])
def test_incentive_burn_matches_taostats(netuid):
    """Incentive Burn = MinerBurned[netuid].bits / 2**32 (block 9,794,193).

    The old owner-UID incentive definition is deliberately not used: SN44 has
    owner I = 1.0 but MinerBurned 0.0, SN120 has owner I = 0.0 but
    MinerBurned 0.0008129459.  The 2026-12-24 validation fixture holds both.
    """
    from src.chain_values import decode_miner_burned

    row = next(r for r in _burn_rows()
               if r["netuid"] == netuid and r["block_number"] == 9794193)
    bits, share = decode_miner_burned({"bits": row["miner_burned_bits"]})
    assert bits == row["miner_burned_bits"]
    assert share == pytest.approx(row["miner_burned"], abs=1e-9)
    assert share == pytest.approx(row["taostats_incentive_burn"], abs=1e-5)


@pytest.mark.parametrize("netuid", [44, 120])
def test_owner_i_formula_fails_the_miner_burned_discriminators(netuid):
    row = next(r for r in _burn_rows()
               if r["netuid"] == netuid and r["block_number"] == 9794193)
    assert abs(row["owner_i"] - row["miner_burned"]) > 1e-4


def test_burn_neuron_excluded_from_miner_yield(golden):
    """SN95 miners earn nothing: the one earning neuron is the burn."""
    sub = golden["subnets"]["95"]
    miners = MetricsEngine.real_miners(sub["owner_hotkey"], _neurons(sub))
    assert [m for m in miners if m.incentive > 0 and m.dividends == 0] == []


def test_real_miners_sn1_average_yield_excludes_burn_neuron(golden):
    sub = golden["subnets"]["1"]
    miners = MetricsEngine.real_miners(sub["owner_hotkey"], _neurons(sub))
    assert sub["owner_hotkey"] not in {m.hotkey for m in miners}
    earning = [m for m in miners if m.incentive > 0 and m.dividends == 0]
    assert len(earning) == 3
    tao_per_day = sum(m.emission for m in earning) / len(earning) * sub["price"]
    assert tao_per_day == pytest.approx(2.30, abs=0.1)


@pytest.mark.parametrize("netuid,expected", [("1", 67.1), ("64", 35.0), ("95", 82.4)])
def test_alpha_apr_gross(golden, netuid, expected):
    sub = golden["subnets"][netuid]
    neurons = _neurons(sub)
    val = [n for n in neurons if n.dividends > 0]
    apr = MetricsEngine.compute_alpha_apr(
        validator_emission_daily=sum(n.emission for n in val),
        alpha_staked_validators=sum(n.alpha_stake for n in val),
        root_proportion=_rp(golden, sub),
        avg_delegate_take=0.18,
    )
    assert apr["gross_percent"] == pytest.approx(expected, abs=0.5)
    assert apr["net_percent"] == pytest.approx(expected * 0.82, abs=0.5)


def test_alpha_apr_degenerate_inputs_return_zero():
    for args in [(0, 100, 0.1, 0.18), (100, 0, 0.1, 0.18), (100, 50, 0.1, 0.18)]:
        r = MetricsEngine.compute_alpha_apr(*args)
        assert r["gross_percent"] >= 0.0 and r["net_percent"] >= 0.0
    r = MetricsEngine.compute_alpha_apr(100, 0, 0.1, 0.18)
    assert r == {"gross_percent": 0.0, "net_percent": 0.0}


def test_alpha_apr_root_proportion_clamped():
    r = MetricsEngine.compute_alpha_apr(100, 1000, 1.5, 0.18)
    assert r["gross_percent"] == 0.0


def _density_neuron(uid, incentive, emission, dividends=0.0):
    return Neuron(uid=uid, hotkey=f"h{uid}", coldkey=f"c{uid}", stake=1.0,
                  incentive=incentive, emission=emission, consensus=0.0,
                  validator_trust=0.0, dividends=dividends, active=True,
                  block_at_registration=0)


def test_density_ignores_earners_without_incentive():
    """SN44-like: 13 neurons earn emission with zero incentive and zero dividends."""
    ns = [_density_neuron(i, 0.0, 5.0) for i in range(13)]
    assert MetricsEngine.compute_competitive_density(ns, 256) == 0.0


def test_density_counts_miners_with_incentive():
    ns = [_density_neuron(i, 0.2, 5.0) for i in range(4)]
    ns += [_density_neuron(10 + i, 0.0, 5.0) for i in range(10)]          # ghost earners
    ns += [_density_neuron(30, 0.0, 9.0, dividends=0.3)]                  # validator
    assert MetricsEngine.compute_competitive_density(ns, 256) == pytest.approx(4 / 256)


def test_density_on_golden_sn95_is_zero(golden):
    """SN95: the only incentive holder is the burn neuron, once excluded nobody competes."""
    sub = golden["subnets"]["95"]
    miners = MetricsEngine.real_miners(sub["owner_hotkey"], _neurons(sub))
    assert MetricsEngine.compute_competitive_density(miners, 256) == 0.0
