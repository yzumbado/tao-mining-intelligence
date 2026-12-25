"""Offline wiring tests for v440-v602 protocol collection and propagation.

Covers the collector field selection, partial runtime failures, optional
fallbacks for old snapshots, and the optional fields added by the Processor
and Finalizer. All chain values are synthetic fixtures; no network is used.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from src.chain_values import (
    EMISSION_WEIGHT_ONE,
    decode_emission_weights,
    decode_u64f64,
)
from src.finalizer import handler as finalizer
from src.processor import handler as processor
from src.subnet_collector import handler as collector


ONE = 1 << 64

# Canonical default emission-weight vector (SN1 at block 9793581).
SN1_PARTS = [0, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]

SN1_WEIGHTS_V2 = {
    "netuid": 1,
    "weights": SN1_PARTS,
    "burn": 0,
    "recycle": 0,
    "owner": 3320329489486196244,
    "validator": 7563207292111677685,
    "miner": 7563207292111677686,
    "root_baseline_share": 1026471572854013951,
    "root_share": 1026471572854013951,
    "created_via_lease": False,
    "gamma_shares": [],
}

SN1_CREDIT_ROW = (1, -17737902058, 1434814955105005153143636409368,
                  -410252598760057499736, 49)
OTHER_CREDIT_ROW = (2, -1000000000, 2000000000 * ONE,
                    -3000000000 << 32, 50)

SN1_GATE_ROW = {
    "netuid": 1,
    "raw_price": 90918625090732032,
    "unmatured_u": 0,
    "initial_funding_u": 0,
    "effective_price": 90918625090732032,
    "price_gate_mult": 6604746575459583242,
    "flow_rank": 49,
    "flow_gate_mult": ONE,
    "final_weight": 42279200597834598,
}
OTHER_GATE_ROW = dict(SN1_GATE_ROW, netuid=2, flow_rank=50)

RAW_FLOW_PARAMS = {
    "start_block": 9750434,
    "price_gate_enabled": True,
    "flow_gate_enabled": False,
    "price_maturity_lambda": ONE,
    "decay_rate": 432000,
    "maturity_rate": 216000,
    "bar_rank": 48,
    "bar_quantile": 13835058055282163712,
    "gate_exponent": 3 * ONE,
    "temperature": 50 * ONE,
    "burn_bonus_bps": 0,
    "flow_lock_bonus_bps": 0,
    "short_min_hold": 50400,
    "cover_cap_bps": 10000,
    "pending_cover_bps": 10000,
}

GATE_BAR_BITS = 103623270090909460
BLOCK_EMISSION_TAO_RAO = 500_000_000


class Wrapped:
    """Minimal scale_info wrapper."""

    def __init__(self, value):
        self.value = value


class FakeSubstrate:
    """Async substrate double: storage query + SubnetInfoRuntimeApi runtime_call."""

    def __init__(self, storage=None, runtime=None, storage_errors=(), runtime_errors=()):
        self.storage = dict(storage or {})
        self.runtime = dict(runtime or {})
        self.storage_errors = set(storage_errors)
        self.runtime_errors = set(runtime_errors)
        self.storage_calls = []
        self.runtime_calls = []

    async def query(self, module, storage_function, params):
        self.storage_calls.append((module, storage_function, params))
        if storage_function in self.storage_errors:
            raise RuntimeError("storage boom")
        return self.storage.get(storage_function)

    async def runtime_call(self, api, method, params=None):
        self.runtime_calls.append((api, method, params))
        if method in self.runtime_errors:
            raise RuntimeError("runtime boom")
        return self.runtime.get(method)


class FakeSub:
    def __init__(self, substrate):
        self.substrate = substrate


def _runtime_values():
    return {
        "get_subnet_emission_weights_v2": SN1_WEIGHTS_V2,
        "get_all_credited_flow": [OTHER_CREDIT_ROW, SN1_CREDIT_ROW],
        "get_all_emission_gate_info": [OTHER_GATE_ROW, SN1_GATE_ROW],
        "get_flow_params": RAW_FLOW_PARAMS,
        "get_block_emission": BLOCK_EMISSION_TAO_RAO,
    }


def _storage_values():
    return {
        "SubnetEmissionWeights": Wrapped(SN1_PARTS),
        "SubnetEmissionEnabled": Wrapped(True),
        "EmissionGateBar": GATE_BAR_BITS,
        "SubnetEmaTaoFlow": Wrapped((8466530, {"bits": -ONE})),
        "SubnetTaoFlow": Wrapped(900_000_000_000),
        "BlockEmission": 1_000_000_000,
    }


def _collect(sub, netuid=1):
    return asyncio.run(collector._collect_protocol_fields(sub, netuid))


# ---------------------------------------------------------------------------
# Collector: protocol field assembly
# ---------------------------------------------------------------------------


class TestCollectProtocolFields:
    def test_full_round_selects_this_netuid_from_batch_rows(self):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values()))

        out = _collect(sub)

        assert out["credited_flow"]["netuid"] == 1
        assert out["credited_flow"]["flow_rank"] == 49
        assert out["emission_gate_info"]["netuid"] == 1
        assert out["emission_gate_info"]["flow_rank"] == 49
        assert out["emission_weights"]["parts"] == SN1_PARTS
        assert out["emission_weights"]["root_share"] == pytest.approx(
            1026471572854013951 / EMISSION_WEIGHT_ONE)

    def test_weights_v2_fields_are_preferred_and_root_carve_out_is_derived(self):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values()))
        out = _collect(sub)

        w = out["emission_weights"]
        assert w["validator_alpha_share"] == pytest.approx(
            (SN1_PARTS[3] - SN1_WEIGHTS_V2["root_share"]) / EMISSION_WEIGHT_ONE)
        assert w["validator_alpha_share_of_slot"] == pytest.approx(
            (SN1_PARTS[3] - SN1_WEIGHTS_V2["root_share"]) / SN1_PARTS[3])
        assert w["root_baseline_share"] == pytest.approx(
            SN1_WEIGHTS_V2["root_baseline_share"] / EMISSION_WEIGHT_ONE)
        assert "actual_shares" in w
        assert w["actual_shares"]["root"] == pytest.approx(w["root_share"])

    def test_gate_state_uses_flow_params_plus_bar_and_live_block_emission(self):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values()))
        out = _collect(sub)

        gs = out["gate_state"]
        assert gs["flow_gate_enabled"] is False
        assert gs["price_gate_enabled"] is True
        assert gs["flow_price_maturity_lambda"] == pytest.approx(1.0)
        assert gs["flow_gate_temperature"] == pytest.approx(50.0)
        assert gs["emission_bar_rank"] == 48
        assert gs["flow_start_block"] == 9750434
        assert gs["emission_gate_bar"] == pytest.approx(
            decode_u64f64(GATE_BAR_BITS))
        assert gs["block_emission_tao"] == pytest.approx(0.5)
        assert out["block_emission_tao"] == pytest.approx(0.5)
        assert out["subnet_emission_enabled"] is True

    def test_each_batch_runtime_call_happens_once_and_v2_is_per_netuid(self):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values()))
        _collect(sub, netuid=1)

        methods = [call[1] for call in sub.substrate.runtime_calls]
        for method in ("get_all_credited_flow", "get_all_emission_gate_info",
                       "get_flow_params", "get_block_emission",
                       "get_subnet_emission_weights_v2"):
            assert methods.count(method) == 1
        v2_call = [c for c in sub.substrate.runtime_calls
                   if c[1] == "get_subnet_emission_weights_v2"][0]
        assert v2_call[0] == "SubnetInfoRuntimeApi"
        assert v2_call[2] == [1]

    def test_missing_netuid_in_batch_rows_leaves_fields_absent(self):
        runtime = _runtime_values()
        runtime["get_all_credited_flow"] = [OTHER_CREDIT_ROW]
        runtime["get_all_emission_gate_info"] = [OTHER_GATE_ROW]
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=runtime))

        out = _collect(sub, netuid=1)

        assert "credited_flow" not in out
        assert "emission_gate_info" not in out
        # The rest of the protocol fields still arrive.
        assert "emission_weights" in out
        assert "gate_state" in out

    def test_v2_weights_unavailable_falls_back_to_storage_vector(self):
        runtime = _runtime_values()
        runtime["get_subnet_emission_weights_v2"] = None
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=runtime))

        out = _collect(sub)

        assert out["emission_weights"] == decode_emission_weights(SN1_PARTS)
        # The v2-only derived fields are not guessed.
        assert "validator_alpha_share" not in out["emission_weights"]
        assert "actual_shares" not in out["emission_weights"]

    def test_runtime_call_exception_only_drops_its_own_field(self):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values(),
                                    runtime_errors={"get_flow_params"}))

        out = _collect(sub)

        assert "gate_state" not in out
        assert out["block_emission_tao"] == pytest.approx(0.5)
        assert out["emission_gate_bar"] == pytest.approx(decode_u64f64(GATE_BAR_BITS))
        assert out["credited_flow"]["netuid"] == 1
        assert out["emission_weights"]["parts"] == SN1_PARTS

    def test_storage_query_exception_still_uses_runtime_weights(self):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values(),
                                    storage_errors={"SubnetEmissionWeights"}))
        out = _collect(sub)
        assert out["emission_weights"]["validator_alpha_share"] > 0.0
        assert out["gate_state"]["price_gate_enabled"] is True

    def test_absent_enabled_key_uses_the_chain_default_true(self):
        storage = _storage_values()
        del storage["SubnetEmissionEnabled"]
        sub = FakeSub(FakeSubstrate(storage=storage, runtime=_runtime_values()))
        out = _collect(sub)
        # SubnetEmissionEnabled is ValueQuery<DefaultTrue>; absent means true.
        assert out["subnet_emission_enabled"] is True

    def test_failed_enabled_read_is_unknown_not_forced_true(self):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values(),
                                    storage_errors={"SubnetEmissionEnabled"}))
        out = _collect(sub)
        # A failed read is not the same as an absent ValueQuery key.
        assert "subnet_emission_enabled" not in out

    def test_substrate_without_runtime_call_returns_none(self):
        class NoRuntimeSubstrate:
            async def query(self, module, storage_function, params):
                return None

        class NoRuntimeSub:
            substrate = NoRuntimeSubstrate()

        assert asyncio.run(collector._runtime_call(NoRuntimeSub(), "get_flow_params")) is None


# ---------------------------------------------------------------------------
# Collector: _collect_subnet_chain_data integration and legacy fallback
# ---------------------------------------------------------------------------


class TestCollectorChainDataSnapshot:
    def test_protocol_fields_are_added_and_block_emission_is_the_live_value(self, monkeypatch):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values()))
        storage = MagicMock()
        monkeypatch.setattr(collector, "_storage", storage)

        asyncio.run(collector._collect_subnet_chain_data(sub, 1, "2026-12-24"))

        storage.store_snapshot.assert_called_once()
        _path, data = storage.store_snapshot.call_args[0]
        d = data["data"]

        assert d["block_emission_tao"] == pytest.approx(0.5)
        assert d["block_emission_storage_tao"] == pytest.approx(1.0)
        assert d["gate_state"]["block_emission_storage_tao"] == pytest.approx(1.0)
        assert d["gate_state"]["block_emission_storage_stale"] is True
        assert d["emission_weights"]["parts"] == SN1_PARTS
        assert d["credited_flow"]["flow_rank"] == 49
        assert d["emission_gate_info"]["netuid"] == 1
        assert d["gate_state"]["flow_gate_enabled"] is False
        assert d["subnet_ema_tao_flow"] == -1.0
        assert d["subnet_ema_tao_flow_last_block"] == 8466530

    def test_protocol_failure_never_loses_the_legacy_snapshot(self, monkeypatch):
        sub = FakeSub(FakeSubstrate(storage=_storage_values(), runtime=_runtime_values()))
        storage = MagicMock()
        monkeypatch.setattr(collector, "_storage", storage)

        async def boom(sub, netuid):
            raise RuntimeError("protocol boom")

        monkeypatch.setattr(collector, "_collect_protocol_fields", boom)

        asyncio.run(collector._collect_subnet_chain_data(sub, 1, "2026-12-24"))

        storage.store_snapshot.assert_called_once()
        _path, data = storage.store_snapshot.call_args[0]
        d = data["data"]
        assert "emission_weights" not in d
        assert "gate_state" not in d
        assert d["subnet_tao_flow"] == 900_000_000_000
        # Legacy fallback: the storage BlockEmission value is still present.
        assert d["block_emission_tao"] == pytest.approx(1.0)

    def test_old_pre_v509_collector_fixture_still_has_legacy_keys(self, monkeypatch):
        # A substrate with no runtime API at all must behave like the old collector.
        class LegacySubstrate:
            def __init__(self):
                self.values = {
                    "SubnetTaoFlow": Wrapped(900_000_000_000),
                    "BlockEmission": 1_000_000_000,
                }

            async def query(self, module, storage_function, params):
                return self.values.get(storage_function)

        class LegacySub:
            substrate = LegacySubstrate()

        storage = MagicMock()
        monkeypatch.setattr(collector, "_storage", storage)
        asyncio.run(collector._collect_subnet_chain_data(LegacySub(), 1, "2026-12-24"))

        storage.store_snapshot.assert_called_once()
        _path, data = storage.store_snapshot.call_args[0]
        d = data["data"]
        assert "emission_weights" not in d
        assert "gate_state" not in d
        assert d["subnet_tao_flow"] == 900_000_000_000
        assert d["block_emission_tao"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Processor: optional fields passed through unchanged
# ---------------------------------------------------------------------------


def _build_derived(**overrides):
    from src.models.enums import (
        Confidence, CompetitionTrend, HoldVsSwap, RewardModel, TaoflowStatus,
    )
    from src.models.schemas import (
        ChurnMetrics, EmissionTrend, ROIEstimate, TaoflowHealth,
        ValidatorLandscape,
    )

    emission_trend = EmissionTrend(
        current_total_emission=10.0, previous_total_emission=9.5,
        change_percent=0.05, direction="increasing",
    )
    roi = ROIEstimate(
        net_tao_yield_per_day=1.0, days_to_recoup=5.0,
        thirty_day_projected_tao=29.0, alpha_tao_rate=0.05,
        slippage_estimate_percent=0.01,
        hold_vs_swap_recommendation=HoldVsSwap.SWAP,
        confidence=Confidence.LOW,
    )
    taoflow = TaoflowHealth(
        status=TaoflowStatus.HEALTHY,
        net_staking_flow_tao=0.0, consecutive_negative_days=0,
    )
    churn = ChurnMetrics(
        daily_churn_rate=0.05, new_registrations=2, deregistrations=1,
        average_miner_lifespan_blocks=50000.0,
        competition_trend=CompetitionTrend.STABLE,
    )
    validator_landscape = ValidatorLandscape(
        active_validators=10, total_validator_stake=1000.0,
        top_1_stake_share=0.2, top_3_stake_share=0.5,
        concentrated=False, net_tao_yield_per_validator_per_day=0.1,
        avg_validator_activity_blocks=85,
    )
    kwargs = dict(
        netuid=1, date="2026-12-24", dereg_risks=[],
        competitive_density=0.3, emission_trend=emission_trend,
        roi=roi, reward_model=RewardModel.PROPORTIONAL,
        gini=0.4, top_3=0.5, taoflow=taoflow, churn=churn,
        validator_landscape=validator_landscape,
        source_block_number=9793581,
    )
    kwargs.update(overrides)
    return processor._build_derived_output(**kwargs)


class TestProcessorProtocolWiring:
    def test_old_call_without_protocol_arguments_has_no_new_keys(self):
        result = _build_derived()
        for key in ("emission_weights", "credited_flow",
                    "emission_gate_info", "gate_state"):
            assert key not in result["data"]

    def test_present_protocol_fields_are_copied_into_derived_data(self):
        blobs = {
            "emission_weights": {"parts": SN1_PARTS},
            "credited_flow": {"netuid": 1, "flow_rank": 49},
            "emission_gate_info": {"netuid": 1, "final_weight": 0.01},
            "gate_state": {"flow_gate_enabled": False},
        }
        result = _build_derived(**blobs)
        for key, value in blobs.items():
            assert result["data"][key] == value

    def test_none_protocol_fields_are_omitted_not_written_as_null(self):
        result = _build_derived(emission_weights={"parts": SN1_PARTS})
        assert result["data"]["emission_weights"] == {"parts": SN1_PARTS}
        for key in ("credited_flow", "emission_gate_info", "gate_state"):
            assert key not in result["data"]

    def test_add_protocol_fields_mutates_and_returns_same_dict(self):
        derived = {"data": {"real_apy_percent": 5.0}}
        out = processor._add_protocol_fields(
            derived, {"parts": [1]}, None, None, None)
        assert out is derived
        assert out["data"]["emission_weights"] == {"parts": [1]}
        assert out["data"]["real_apy_percent"] == 5.0
        assert "credited_flow" not in out["data"]


# ---------------------------------------------------------------------------
# Finalizer: protocol fields and flow EMA round-trip
# ---------------------------------------------------------------------------


def _derived_metric(netuid=1, *, protocol=False):
    data = {
        "competitive_density": 0.3,
        "emission_trend": {
            "current_total_emission": 10.0,
            "previous_total_emission": 10.0,
            "change_percent": 0.0,
            "direction": "stable",
        },
        "roi_estimate": {
            "net_tao_yield_per_day": 1.0,
            "days_to_recoup": 5.0,
            "thirty_day_projected_tao": 29.0,
            "alpha_tao_rate": 0.05,
            "earning_miners_count": 2,
            "pool_tao_liquidity": 10000.0,
            "registration_cost_tao": 0.01,
            "slippage_estimate_percent": 0.01,
            "hold_vs_swap_recommendation": "SWAP",
            "confidence": "LOW",
        },
        "reward_distribution": {
            "model": "PROPORTIONAL", "gini_coefficient": 0.3,
            "top_3_concentration": 0.4,
        },
        "self_mining_risk": {"risk_score": 0.0},
        "incentive_burn": {"burn_share": 0.1},
        "concentration_risk": {"risk": 0.0, "tier": "healthy"},
        "real_apy_percent": 5.0,
        "alpha_apr_gross_percent": 10.0,
        "root_proportion": 0.1,
    }
    if protocol:
        data.update({
            "emission_weights": {"parts": SN1_PARTS, "shares": {"burn": 0.0}},
            "credited_flow": {"netuid": netuid, "flow_rank": 1},
            "emission_gate_info": {"netuid": netuid, "final_weight": 0.01},
            "gate_state": {"flow_gate_enabled": False,
                           "price_gate_enabled": True},
        })
    return {"metadata": {"source_block_number": 9793581}, "data": data}


class TestFinalizerProtocolWiring:
    def test_ranking_row_copies_all_protocol_fields_and_flow_ema(self):
        all_metrics = {1: _derived_metric(1, protocol=True)}
        rows = finalizer._generate_rankings(
            all_metrics, flow_emas={1: 12.5},
            price_trends={1: {"price_trend_7d": 0.01,
                              "price_volatility_7d": 0.001,
                              "trend_direction": "up"}},
        )
        row = rows[0]
        assert row["emission_weights"] == all_metrics[1]["data"]["emission_weights"]
        assert row["credited_flow"] == all_metrics[1]["data"]["credited_flow"]
        assert row["emission_gate_info"] == all_metrics[1]["data"]["emission_gate_info"]
        assert row["gate_state"] == all_metrics[1]["data"]["gate_state"]
        assert row["net_tao_flow_ema"] == 12.5

    def test_old_payload_without_protocol_fields_still_generates_a_ranking(self):
        rows = finalizer._generate_rankings({1: _derived_metric(1)})
        row = rows[0]
        assert row["netuid"] == 1
        assert row.get("emission_weights") is None
        assert row.get("credited_flow") is None
        assert row.get("emission_gate_info") is None
        assert row.get("gate_state") is None
        assert row["net_tao_flow_ema"] == 0.0
        assert row["attractiveness_score"] >= 0.0

    def test_protocol_fields_do_not_change_the_attractiveness_score(self):
        without = finalizer._generate_rankings({1: _derived_metric(1)})[0]
        with_fields = finalizer._generate_rankings(
            {1: _derived_metric(1, protocol=True)})[0]
        assert with_fields["attractiveness_score"] == pytest.approx(
            without["attractiveness_score"], abs=1e-12)
        assert with_fields["net_tao_yield"] == without["net_tao_yield"]
        assert with_fields["real_apy_percent"] == without["real_apy_percent"]

    def test_flow_ema_is_the_only_flow_input_to_the_score(self):
        base = finalizer._generate_rankings({1: _derived_metric(1)})[0]
        with_flow = finalizer._generate_rankings(
            {1: _derived_metric(1)}, flow_emas={1: 500.0})[0]
        assert with_flow["attractiveness_score"] >= base["attractiveness_score"]
