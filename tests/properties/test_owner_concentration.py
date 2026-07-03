# Feature: tao-mining-intelligence-pipeline, Property: Owner Concentration Detection
"""Property-based tests for owner-concentration risk detection.

Properties verified:
1. Result always in [0.0, 1.0]
2. Owner not mining → risk 0.0
3. Owner is sole earning miner → risk 1.0
4. Empty neurons or empty owner_coldkey → risk 0.0
5. Risk equals owner's share of total miner emission (linear)
6. Signals list is always a subset of known signals
7. owner_emission_share always in [0.0, 1.0]
"""

from hypothesis import given, settings, assume
from hypothesis import strategies as st

from src.processor.metrics import MetricsEngine
from src.models.schemas import Neuron


def _make_neuron(uid: int, hotkey: str, coldkey: str, incentive: float,
                 emission: float, dividends: float, stake: float = 0.0,
                 alpha_stake: float = 0.0) -> Neuron:
    """Helper to build a Neuron with minimal required fields."""
    return Neuron(
        uid=uid, hotkey=hotkey, coldkey=coldkey,
        stake=stake, incentive=incentive, emission=emission,
        consensus=0.0, validator_trust=0.0, dividends=dividends,
        active=True, alpha_stake=alpha_stake, total_stake=stake,
        block_at_registration=0,
    )


KNOWN_SIGNALS = {
    "owner_is_earning_miner",
    "owner_dominates_emission",
    "owner_majority_emission",
    "owner_is_sole_earner",
}


# Strategy: generate a list of neuron configs
neuron_strategy = st.lists(
    st.fixed_dictionaries({
        "coldkey_id": st.integers(min_value=0, max_value=10),
        "emission": st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
        "dividends": st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    }),
    min_size=0,
    max_size=64,
)


def _build_neurons_from_dicts(neuron_dicts: list[dict]) -> list[Neuron]:
    """Convert hypothesis-generated dicts to Neuron objects with unique UIDs."""
    neurons = []
    for i, d in enumerate(neuron_dicts):
        coldkey = f"5Cold{d['coldkey_id']:04d}"
        neurons.append(_make_neuron(
            uid=i,
            hotkey=f"5Hot{i:04d}",
            coldkey=coldkey,
            incentive=0.5 if d["dividends"] == 0 else 0.0,
            emission=d["emission"],
            dividends=d["dividends"],
            stake=50000.0 if d["dividends"] > 0 else 0.0,
            alpha_stake=50000.0 if d["dividends"] > 0 else 0.0,
        ))
    return neurons


class TestOwnerConcentrationProperties:
    """Property tests for compute_owner_concentration."""

    @given(neuron_dicts=neuron_strategy, owner_id=st.integers(min_value=0, max_value=10))
    @settings(max_examples=200)
    def test_risk_always_in_valid_range(self, neuron_dicts, owner_id):
        """Risk score must be in [0.0, 1.0]."""
        neurons = _build_neurons_from_dicts(neuron_dicts)
        owner_coldkey = f"5Cold{owner_id:04d}"
        result = MetricsEngine.compute_owner_concentration(owner_coldkey, neurons)
        assert 0.0 <= result["risk_score"] <= 1.0

    @given(neuron_dicts=neuron_strategy, owner_id=st.integers(min_value=0, max_value=10))
    @settings(max_examples=200)
    def test_emission_share_in_valid_range(self, neuron_dicts, owner_id):
        """Owner emission share must be in [0.0, 1.0]."""
        neurons = _build_neurons_from_dicts(neuron_dicts)
        owner_coldkey = f"5Cold{owner_id:04d}"
        result = MetricsEngine.compute_owner_concentration(owner_coldkey, neurons)
        assert 0.0 <= result["owner_emission_share"] <= 1.0

    @given(neuron_dicts=neuron_strategy, owner_id=st.integers(min_value=0, max_value=10))
    @settings(max_examples=200)
    def test_signals_are_known(self, neuron_dicts, owner_id):
        """All reported signals must be from the known set."""
        neurons = _build_neurons_from_dicts(neuron_dicts)
        owner_coldkey = f"5Cold{owner_id:04d}"
        result = MetricsEngine.compute_owner_concentration(owner_coldkey, neurons)
        assert set(result["signals"]).issubset(KNOWN_SIGNALS)

    @given(neuron_dicts=neuron_strategy, owner_id=st.integers(min_value=0, max_value=10))
    @settings(max_examples=200)
    def test_risk_equals_emission_share(self, neuron_dicts, owner_id):
        """Risk score should equal owner_emission_share (linear model)."""
        neurons = _build_neurons_from_dicts(neuron_dicts)
        owner_coldkey = f"5Cold{owner_id:04d}"
        result = MetricsEngine.compute_owner_concentration(owner_coldkey, neurons)
        assert abs(result["risk_score"] - result["owner_emission_share"]) < 1e-3

    def test_empty_neurons_returns_zero(self):
        """No neurons → risk 0."""
        result = MetricsEngine.compute_owner_concentration("5OwnerKey", [])
        assert result["risk_score"] == 0.0
        assert result["owner_is_mining"] is False
        assert result["signals"] == []

    def test_empty_owner_coldkey_returns_zero(self):
        """Empty owner coldkey → risk 0 (can't match)."""
        neurons = [
            _make_neuron(0, "5Hot1", "5Cold1", incentive=1.0,
                         emission=50.0, dividends=0.0),
        ]
        result = MetricsEngine.compute_owner_concentration("", neurons)
        assert result["risk_score"] == 0.0
        assert result["owner_is_mining"] is False

    def test_owner_not_mining_returns_zero(self):
        """Owner coldkey doesn't match any miner → risk 0."""
        neurons = [
            _make_neuron(0, "5HotMiner", "5MinerCold", incentive=1.0,
                         emission=50.0, dividends=0.0),
            _make_neuron(1, "5HotVal", "5ValCold", incentive=0.0,
                         emission=10.0, dividends=1.0, stake=100000.0,
                         alpha_stake=100000.0),
        ]
        result = MetricsEngine.compute_owner_concentration("5DifferentOwner", neurons)
        assert result["risk_score"] == 0.0
        assert result["owner_is_mining"] is False
        assert result["signals"] == []

    def test_owner_is_sole_earning_miner_maximum_risk(self):
        """SN95 pattern: owner == sole earning miner → risk 1.0."""
        neurons = [
            _make_neuron(0, "5HotMiner", "5OwnerKey", incentive=1.0,
                         emission=50.0, dividends=0.0),
            _make_neuron(1, "5HotVal", "5IndependentVal", incentive=0.0,
                         emission=10.0, dividends=1.0, stake=100000.0,
                         alpha_stake=100000.0),
        ]
        result = MetricsEngine.compute_owner_concentration("5OwnerKey", neurons)
        assert result["risk_score"] == 1.0
        assert result["owner_is_mining"] is True
        assert result["owner_emission_share"] == 1.0
        assert "owner_is_earning_miner" in result["signals"]
        assert "owner_dominates_emission" in result["signals"]
        assert "owner_is_sole_earner" in result["signals"]

    def test_owner_partial_emission_proportional_risk(self):
        """Owner earns 50% of miner emission → risk 0.5."""
        neurons = [
            _make_neuron(0, "5HotOwner", "5OwnerKey", incentive=0.5,
                         emission=25.0, dividends=0.0),
            _make_neuron(1, "5HotOther", "5OtherMiner", incentive=0.5,
                         emission=25.0, dividends=0.0),
            _make_neuron(2, "5HotVal", "5ValCold", incentive=0.0,
                         emission=10.0, dividends=1.0, stake=100000.0,
                         alpha_stake=100000.0),
        ]
        result = MetricsEngine.compute_owner_concentration("5OwnerKey", neurons)
        assert result["risk_score"] == 0.5
        assert result["owner_is_mining"] is True
        assert result["owner_emission_share"] == 0.5
        assert "owner_is_earning_miner" in result["signals"]
        assert "owner_majority_emission" in result["signals"]
        assert "owner_dominates_emission" not in result["signals"]
        assert "owner_is_sole_earner" not in result["signals"]

    def test_owner_minor_emission_low_risk(self):
        """Owner earns 10% of miner emission → risk 0.1."""
        neurons = [
            _make_neuron(0, "5HotOwner", "5OwnerKey", incentive=0.1,
                         emission=5.0, dividends=0.0),
        ]
        # Add 9 other miners each earning 5.0
        for i in range(1, 10):
            neurons.append(_make_neuron(
                i, f"5HotMiner{i}", f"5Miner{i}",
                incentive=0.1, emission=5.0, dividends=0.0,
            ))
        # Add a validator
        neurons.append(_make_neuron(
            10, "5HotVal", "5ValCold", incentive=0.0,
            emission=2.0, dividends=1.0, stake=100000.0,
            alpha_stake=100000.0,
        ))
        result = MetricsEngine.compute_owner_concentration("5OwnerKey", neurons)
        assert abs(result["risk_score"] - 0.1) < 0.01
        assert result["owner_is_mining"] is True
        assert "owner_dominates_emission" not in result["signals"]
        assert "owner_majority_emission" not in result["signals"]

    def test_owner_is_validator_only_not_flagged(self):
        """Owner runs a validator but not a miner → risk 0."""
        neurons = [
            _make_neuron(0, "5HotMiner", "5MinerCold", incentive=1.0,
                         emission=50.0, dividends=0.0),
            _make_neuron(1, "5HotVal", "5OwnerKey", incentive=0.0,
                         emission=10.0, dividends=1.0, stake=100000.0,
                         alpha_stake=100000.0),
        ]
        result = MetricsEngine.compute_owner_concentration("5OwnerKey", neurons)
        assert result["risk_score"] == 0.0
        assert result["owner_is_mining"] is False

    def test_owner_multiple_miners_sum_emission(self):
        """Owner runs 3 miners out of 5 → emission share is sum of all 3."""
        neurons = []
        # 3 owner miners each earning 10.0
        for i in range(3):
            neurons.append(_make_neuron(
                i, f"5HotOwner{i}", "5OwnerKey",
                incentive=0.2, emission=10.0, dividends=0.0,
            ))
        # 2 other miners each earning 10.0
        for i in range(2):
            neurons.append(_make_neuron(
                3 + i, f"5HotOther{i}", f"5Other{i}",
                incentive=0.2, emission=10.0, dividends=0.0,
            ))
        # Validator
        neurons.append(_make_neuron(
            5, "5HotVal", "5ValCold", incentive=0.0,
            emission=5.0, dividends=1.0, stake=100000.0,
            alpha_stake=100000.0,
        ))
        result = MetricsEngine.compute_owner_concentration("5OwnerKey", neurons)
        # Owner has 30/50 = 0.6 of miner emission
        assert abs(result["risk_score"] - 0.6) < 0.01
        assert result["owner_miners_count"] == 3
        assert result["earning_miners_total"] == 5
        assert "owner_majority_emission" in result["signals"]

    def test_no_earning_miners_returns_zero(self):
        """Subnet with only validators (no earning miners) → risk 0."""
        neurons = [
            _make_neuron(0, "5HotVal1", "5OwnerKey", incentive=0.0,
                         emission=10.0, dividends=1.0, stake=100000.0,
                         alpha_stake=100000.0),
            _make_neuron(1, "5HotVal2", "5Val2", incentive=0.0,
                         emission=5.0, dividends=0.5, stake=50000.0,
                         alpha_stake=50000.0),
        ]
        result = MetricsEngine.compute_owner_concentration("5OwnerKey", neurons)
        assert result["risk_score"] == 0.0
        assert result["owner_is_mining"] is False
