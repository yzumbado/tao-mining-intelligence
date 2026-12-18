"""Properties of the incentive burn signal and the burn-neuron exclusion."""

import os
import sys

from hypothesis import given, settings, strategies as st

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambda"))

from src.models.schemas import Neuron  # noqa: E402
from src.processor.metrics import MetricsEngine  # noqa: E402


def _n(uid, hotkey, incentive=0.0, emission=0.0):
    return Neuron(uid=uid, hotkey=hotkey, coldkey=f"ck{uid}", stake=1.0,
                  incentive=incentive, emission=emission, consensus=0.0,
                  validator_trust=0.0, dividends=0.0, active=True,
                  block_at_registration=0)


class TestIncentiveBurn:
    def test_owner_hotkey_incentive_is_the_burn(self):
        ns = [_n(0, "owner", 0.4, 10), _n(1, "m1", 0.6, 15)]
        r = MetricsEngine.compute_incentive_burn("owner", ns)
        assert r["burn_share"] == 0.4 and r["burn_uid"] == 0 and not r["is_burning"]

    def test_majority_burn_flagged(self):
        r = MetricsEngine.compute_incentive_burn("owner", [_n(0, "owner", 1.0, 10)])
        assert r["burn_share"] == 1.0 and r["is_burning"]

    def test_owner_not_in_metagraph_is_zero(self):
        r = MetricsEngine.compute_incentive_burn("ghost", [_n(0, "a", 1.0)])
        assert r["burn_share"] == 0.0 and r["burn_uid"] is None

    def test_missing_inputs_are_zero(self):
        assert MetricsEngine.compute_incentive_burn("", [_n(0, "a", 1.0)])["burn_share"] == 0.0
        assert MetricsEngine.compute_incentive_burn("a", [])["burn_share"] == 0.0

    def test_owner_coldkey_matching_a_real_miner_is_not_a_burn(self):
        """Only the owner HOTKEY burns; other neurons sharing the coldkey are miners."""
        owner = _n(0, "owner", 0.0)
        other = Neuron(uid=1, hotkey="m1", coldkey=owner.coldkey, stake=1.0, incentive=1.0,
                       emission=5, consensus=0.0, validator_trust=0.0, dividends=0.0,
                       active=True, block_at_registration=0)
        assert MetricsEngine.compute_incentive_burn("owner", [owner, other])["burn_share"] == 0.0

    @given(share=st.floats(min_value=0.0, max_value=1.0, allow_nan=False))
    @settings(max_examples=100)
    def test_burn_share_bounded(self, share):
        r = MetricsEngine.compute_incentive_burn("o", [_n(0, "o", share), _n(1, "m", 1 - share)])
        assert 0.0 <= r["burn_share"] <= 1.0


class TestRealMiners:
    def test_excludes_only_owner_hotkey(self):
        ns = [_n(0, "owner"), _n(1, "m1"), _n(2, "m2")]
        assert [m.uid for m in MetricsEngine.real_miners("owner", ns)] == [1, 2]

    def test_no_owner_keeps_everyone(self):
        ns = [_n(0, "a"), _n(1, "b")]
        assert len(MetricsEngine.real_miners("", ns)) == 2
