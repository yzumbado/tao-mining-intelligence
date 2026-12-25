"""Regression tests for the product review fixes.

1. get_stake_history must return the LATEST days, not the oldest.
2. The attractiveness score must be penalised by owner concentration.
3. The reward model must be classified from miners only.
4. Conformance findings must publish a metric so they can alarm.
"""

import os
from unittest.mock import MagicMock, patch

import boto3
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from moto import mock_aws

from src.models.enums import RewardModel
from src.models.schemas import Neuron
from src.processor.metrics import MetricsEngine

_AWS_ENV = {
    "PIPELINE_ENV": "aws",
    "AWS_DEFAULT_REGION": "us-east-1",
    "AWS_REGION": "us-east-1",
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_SESSION_TOKEN": "testing",
    "TABLE_NAME": "tao-pipeline-test",
    "BUCKET_NAME": "tao-intelligence-test",
}


@pytest.fixture(autouse=True)
def _isolate_module_state():
    """Reset every global these tests touch so later tests see a clean process.

    The config is a cached singleton and the handlers keep module-level
    clients. Leaving an AWS config or a MagicMock behind makes unrelated tests
    (for example the collector's) take the AWS code path.
    """
    import src.finalizer.handler as finalizer
    import src.processor.handler as processor
    from src import config as config_mod

    def reset():
        config_mod.reset_config()
        for mod in (finalizer, processor):
            mod._config = None
            mod._state_manager = None
            mod._storage = None

    reset()
    yield
    reset()


def _neuron(uid, incentive, dividends, emission):
    return Neuron(
        uid=uid, hotkey=f"5Hot{uid}", coldkey=f"5Cold{uid}", stake=0.0,
        incentive=incentive, emission=emission, consensus=0.0,
        validator_trust=0.0, dividends=dividends, active=True,
        alpha_stake=0.0, total_stake=0.0, block_at_registration=0,
    )


# ---------------------------------------------------------------------------
# 1. Stake history returns the latest days
# ---------------------------------------------------------------------------


def _state_manager_with_table():
    boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName="tao-pipeline-test",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"},
                   {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                              {"AttributeName": "SK", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    from src import config as config_mod
    from src.state.state_manager import StateManager

    config_mod.reset_config()
    return StateManager(config_mod.get_config())


class TestStakeHistoryReturnsLatest:
    @mock_aws
    def test_returns_latest_days_when_more_history_than_limit(self):
        with patch.dict(os.environ, _AWS_ENV):
            sm = _state_manager_with_table()
            for d in range(1, 31):
                sm.store_daily_stake(1, f"2026-11-{d:02d}", 1_000_000.0 + d * 1000)

            days = [item["SK"] for item in sm.get_stake_history(1, days=8)]

            assert days[-1] == "2026-11-30"
            assert days[0] == "2026-11-23"
            assert len(days) == 8

    @mock_aws
    def test_result_is_ascending_for_flow_computation(self):
        with patch.dict(os.environ, _AWS_ENV):
            sm = _state_manager_with_table()
            for d in range(1, 21):
                sm.store_daily_stake(2, f"2026-11-{d:02d}", float(d))

            days = [item["SK"] for item in sm.get_stake_history(2, days=5)]
            assert days == sorted(days)

    @mock_aws
    def test_fewer_days_than_limit_returns_all(self):
        with patch.dict(os.environ, _AWS_ENV):
            sm = _state_manager_with_table()
            for d in range(1, 4):
                sm.store_daily_stake(3, f"2026-11-{d:02d}", float(d))

            assert len(sm.get_stake_history(3, days=8)) == 3


# ---------------------------------------------------------------------------
# 2. Owner concentration penalises the score
# ---------------------------------------------------------------------------

_BASE = dict(net_tao_yield=40.0, emission_share=0.02, pool_depth_tao=30000.0)


class TestOwnerConcentrationPenalty:
    def test_default_incentive_burn_changes_nothing(self):
        without = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.2, **_BASE)
        with_zero = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.2, incentive_burn=0.0, **_BASE)
        assert without == with_zero

    def test_full_incentive_burn_zeroes_the_score(self):
        score = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.0, incentive_burn=1.0, **_BASE)
        assert score == 0.0

    def test_half_incentive_burn_halves_the_score(self):
        clean = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.0, incentive_burn=0.0, **_BASE)
        half = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.0, incentive_burn=0.5, **_BASE)
        assert half == pytest.approx(clean * 0.5)

    def test_penalty_uses_the_larger_risk_not_the_sum(self):
        owner_only = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.0, incentive_burn=0.5, **_BASE)
        both = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.3, incentive_burn=0.5, **_BASE)
        assert both == pytest.approx(owner_only)

    @given(
        owner=st.floats(0.0, 1.0, allow_nan=False),
        more=st.floats(0.0, 1.0, allow_nan=False),
    )
    @settings(max_examples=200)
    def test_score_never_increases_with_incentive_burn(self, owner, more):
        lo, hi = sorted((owner, more))
        s_lo = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.0, incentive_burn=lo, **_BASE)
        s_hi = MetricsEngine.compute_attractiveness_score(
            self_mining_risk=0.0, incentive_burn=hi, **_BASE)
        assert s_hi <= s_lo + 1e-12
        assert 0.0 <= s_hi <= 1.0

    def test_finalizer_ranking_uses_incentive_burn(self):
        from src.finalizer.handler import _generate_rankings

        def metrics(owner_risk):
            return {"data": {
                "roi_estimate": {"net_tao_yield_per_day": 40.0, "alpha_tao_rate": 0.01,
                                 "pool_tao_liquidity": 30000.0, "days_to_recoup": 1.0,
                                 "thirty_day_projected_tao": 1000.0,
                                 "registration_cost_tao": 0.0005,
                                 "earning_miners_count": 1},
                "emission_trend": {"current_total_emission": 1000.0, "change_percent": 0.0},
                "self_mining_risk": {"risk_score": 0.0},
                "incentive_burn": {"burn_share": owner_risk},
                "reward_distribution": {"model": "WINNER_TAKES_ALL", "gini_coefficient": 0.0},
            }}

        rankings = _generate_rankings({1: metrics(0.0), 2: metrics(1.0)})
        by_netuid = {r["netuid"]: r for r in rankings}
        assert by_netuid[1]["attractiveness_score"] > 0.0
        assert by_netuid[2]["attractiveness_score"] == 0.0
        assert rankings[0]["netuid"] == 1


# ---------------------------------------------------------------------------
# 3. Reward model is classified from miners only
# ---------------------------------------------------------------------------


class TestMinerOnlyRewardModel:
    def test_miner_emissions_exclude_validators(self):
        from src.processor.handler import _miner_emissions

        neurons = [
            _neuron(0, incentive=0.5, dividends=0.0, emission=10.0),   # miner
            _neuron(1, incentive=0.5, dividends=0.0, emission=30.0),   # miner
            _neuron(2, incentive=0.0, dividends=0.6, emission=100.0),  # validator
            _neuron(3, incentive=0.0, dividends=0.4, emission=80.0),   # validator
            _neuron(4, incentive=0.3, dividends=0.0, emission=0.0),    # earns nothing
        ]
        assert sorted(_miner_emissions(neurons)) == [10.0, 30.0]

    def test_validators_no_longer_inflate_the_gini(self):
        from src.processor.handler import _miner_emissions

        miners = [_neuron(i, 0.1, 0.0, 10.0) for i in range(10)]
        validators = [_neuron(100 + i, 0.0, 0.1, 500.0) for i in range(3)]
        mixed = [n.emission for n in miners + validators]
        _, gini_mixed, _ = MetricsEngine.detect_reward_distribution_model(mixed)
        model, gini_miners, _ = MetricsEngine.detect_reward_distribution_model(
            _miner_emissions(miners + validators))
        assert gini_miners == pytest.approx(0.0)
        assert gini_mixed > gini_miners
        assert model == RewardModel.PROPORTIONAL

    def test_one_or_two_earners_is_winner_takes_all(self):
        for emissions in ([100.0], [60.0, 40.0]):
            model, _, top3 = MetricsEngine.detect_reward_distribution_model(emissions)
            assert model == RewardModel.WINNER_TAKES_ALL
            assert top3 == pytest.approx(1.0)

    def test_no_earners_is_unknown(self):
        model, _, _ = MetricsEngine.detect_reward_distribution_model([])
        assert model == RewardModel.UNKNOWN
        model, _, _ = MetricsEngine.detect_reward_distribution_model([0.0, 0.0])
        assert model == RewardModel.UNKNOWN


# ---------------------------------------------------------------------------
# 4. Conformance findings publish a metric
# ---------------------------------------------------------------------------


class TestConformanceMetric:
    def _setup(self):
        import src.finalizer.handler as mod

        mod._config = MagicMock(is_aws=True, region="us-east-1")
        return mod

    def test_publishes_finding_count(self):
        mod = self._setup()
        cw = MagicMock()
        with patch.object(mod.boto3, "client", return_value=cw):
            mod._publish_conformance_metric(2)

        kwargs = cw.put_metric_data.call_args[1]
        assert kwargs["Namespace"] == "TaoPipeline"
        point = kwargs["MetricData"][0]
        assert point["MetricName"] == "ConformanceFindings"
        assert point["Value"] == 2

    def test_publishes_zero_when_clean(self):
        mod = self._setup()
        cw = MagicMock()
        with patch.object(mod.boto3, "client", return_value=cw):
            mod._publish_conformance_metric(0)
        assert cw.put_metric_data.call_args[1]["MetricData"][0]["Value"] == 0

    def test_metric_failure_is_not_fatal(self):
        mod = self._setup()
        with patch.object(mod.boto3, "client", side_effect=RuntimeError("no cw")):
            mod._publish_conformance_metric(1)  # must not raise

    def test_local_mode_does_not_call_cloudwatch(self):
        import src.finalizer.handler as mod

        mod._config = MagicMock(is_aws=False)
        with patch.object(mod.boto3, "client") as client:
            mod._publish_conformance_metric(3)
        client.assert_not_called()

    def test_verify_outputs_reports_findings(self):
        mod = self._setup()
        with patch.object(mod, "_publish_conformance_metric") as publish:
            mod._verify_outputs([], {"date": "2026-12-15"}, {}, "2026-12-15")
        publish.assert_called_once()
        assert isinstance(publish.call_args[0][0], int)


class TestEmissionHistoryReturnsLatest:
    @mock_aws
    def test_returns_latest_emission_days_when_more_history_than_limit(self):
        with patch.dict(os.environ, _AWS_ENV):
            sm = _state_manager_with_table()
            for d in range(1, 31):
                sm.store_daily_emission(1, f"2026-11-{d:02d}", 1000.0 + d)
            days = [item["SK"] for item in sm.get_emission_history(1, days=8)]
            assert days == [f"2026-11-{d:02d}" for d in range(23, 31)]

    @mock_aws
    def test_fewer_emission_days_than_limit_returns_all(self):
        with patch.dict(os.environ, _AWS_ENV):
            sm = _state_manager_with_table()
            for d in range(1, 4):
                sm.store_daily_emission(3, f"2026-11-{d:02d}", float(d))
            assert len(sm.get_emission_history(3, days=8)) == 3


class TestTaoflowHistoryWiring:
    def test_processor_uses_stake_and_emission_history(self):
        from src.processor import handler as handler_mod
        from src.models.enums import TaoflowStatus

        sm = MagicMock()
        sm.get_stake_history.return_value = [
            {"total_stake": 1000.0 - i * 10} for i in range(9)]
        sm.get_emission_history.return_value = [
            {"total_emission": 100.0} for _ in range(9)]
        old = handler_mod._state_manager
        handler_mod._state_manager = sm
        try:
            result = handler_mod._compute_taoflow_health(7)
        finally:
            handler_mod._state_manager = old

        assert result.status == TaoflowStatus.DECLINING
        sm.get_stake_history.assert_called_once_with(7)
        sm.get_emission_history.assert_called_once_with(7)
