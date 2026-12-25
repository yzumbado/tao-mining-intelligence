"""Properties of the MinerBurned incentive-burn signal and burn-neuron exclusion.

Incentive Burn = MinerBurned[netuid].bits / 2**32 (requirements 2.5, R2).
The old owner-UID incentive is only a diagnostic and is deliberately not the
burn: the validation fixture includes SN44 and SN120, the two discriminators.
"""

import json
import os
import sys

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambda"))

from src.chain_values import decode_miner_burned  # noqa: E402
from src.models.schemas import Neuron  # noqa: E402
from src.processor.metrics import MetricsEngine  # noqa: E402

BURN_VALIDATION = os.path.join(
    os.path.dirname(__file__), "..", "fixtures",
    "miner_burned_validation_2026-12-24.json")
with open(BURN_VALIDATION) as _f:
    BURN_ROWS = json.load(_f)["rows"]


def _n(uid, hotkey, incentive=0.0, emission=0.0):
    return Neuron(uid=uid, hotkey=hotkey, coldkey=f"ck{uid}", stake=1.0,
                  incentive=incentive, emission=emission, consensus=0.0,
                  validator_trust=0.0, dividends=0.0, active=True,
                  block_at_registration=0)


def _row(netuid, block_number=9794193):
    return next(r for r in BURN_ROWS
                if r["netuid"] == netuid and r["block_number"] == block_number)


class TestMinerBurnedValidation:
    @pytest.mark.parametrize("netuid", [1, 43, 44, 95, 120])
    def test_miner_burned_bits_match_taostats(self, netuid):
        row = _row(netuid)
        bits, share = decode_miner_burned({"bits": row["miner_burned_bits"]})
        assert bits == row["miner_burned_bits"]
        assert share == pytest.approx(row["miner_burned"], abs=1e-9)
        assert share == pytest.approx(row["taostats_incentive_burn"], abs=1e-5)

    @pytest.mark.parametrize("netuid", [44, 120])
    def test_owner_i_formula_fails_the_discriminators(self, netuid):
        row = _row(netuid)
        assert abs(row["owner_i"] - row["miner_burned"]) > 1e-4
        # SN44: owner I = 1.0, MinerBurned = 0.0;
        # SN120: owner I = 0.0, MinerBurned = 0.0008129459
        if netuid == 44:
            assert row["owner_i"] == 1.0 and row["miner_burned"] == 0.0
        else:
            assert row["owner_i"] == 0.0 and row["miner_burned"] > 0.0

    def test_the_three_quantities_are_distinct(self):
        for netuid in (1, 44, 120):
            row = _row(netuid)
            assert row["weight_burn_share"] != pytest.approx(row["miner_burned"])
        assert _row(44)["weight_burn_share"] == pytest.approx(0.206)
        assert _row(1)["weight_burn_share"] == 0.0

    def test_sn1_burn_drifted_by_more_than_005_pp(self):
        now = _row(1)["miner_burned"]
        later = _row(1, block_number=9794227)["miner_burned"]
        assert abs(now - later) * 100 > 0.05


class TestMinerBurnedProperties:
    @given(bits=st.integers(min_value=0, max_value=(1 << 32)))
    @settings(max_examples=200, deadline=None)
    def test_share_is_bounded_zero_to_one(self, bits):
        got_bits, share = decode_miner_burned({"bits": bits})
        assert got_bits == bits
        assert 0.0 <= share <= 1.0

    @given(a=st.integers(min_value=0, max_value=(1 << 32)),
           b=st.integers(min_value=0, max_value=(1 << 32)))
    @settings(max_examples=100, deadline=None)
    def test_share_is_monotone_in_bits(self, a, b):
        lo, hi = sorted((a, b))
        assert decode_miner_burned({"bits": lo})[1] <= \
            decode_miner_burned({"bits": hi})[1]

    def test_missing_value_is_missing_not_zero(self):
        out = decode_miner_burned(None)
        assert out is None or out == (None, None) or out[1] is None

    def test_owner_diagnostic_is_not_called_the_burn(self):
        # the old owner-I MetricsEngine function must be gone or renamed
        assert not hasattr(MetricsEngine, "compute_incentive_burn")
        neurons = [_n(0, "owner", 1.0), _n(1, "miner", 0.5)]
        diag = MetricsEngine.compute_owner_incentive_diagnostic("owner", neurons)
        assert diag["incentive"] == pytest.approx(1.0)
        assert "burn_share" not in diag


class TestRealMiners:
    def test_excludes_only_owner_hotkey(self):
        ns = [_n(0, "owner"), _n(1, "m1"), _n(2, "m2")]
        assert [m.uid for m in MetricsEngine.real_miners("owner", ns)] == [1, 2]

    def test_no_owner_keeps_everyone(self):
        ns = [_n(0, "a"), _n(1, "b")]
        assert len(MetricsEngine.real_miners("", ns)) == 2
