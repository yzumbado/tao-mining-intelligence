"""Regression tests for the Phase 2 code-review remediation (B1-B4, I1, I3-I5, I8).

These are offline: fake substrates/RPCs reproduce the live paths without network.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts import realized_emission_study as study
from scripts import validate_chain_assumptions as vca
from src.chain_values import decode_miner_burned
from src.finalizer import handler as finalizer
from src.subnet_collector import handler as collector


ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# B1: the live runtime-version read must use the SDK API that exists
# ---------------------------------------------------------------------------


class TestBlockSpecVersion:
    def test_real_sdk_has_get_block_runtime_info_and_no_get_runtime_version(self):
        from async_substrate_interface import AsyncSubstrateInterface
        assert hasattr(AsyncSubstrateInterface, "get_block_runtime_info")
        assert hasattr(AsyncSubstrateInterface, "get_block_runtime_version")
        assert not hasattr(AsyncSubstrateInterface, "get_runtime_version")

    def test_helper_uses_get_block_runtime_info(self):
        seen = []

        async def info(block_hash):
            seen.append(block_hash)
            return {"specVersion": 602}

        sub = SimpleNamespace(substrate=SimpleNamespace(
            get_block_runtime_info=info))
        assert asyncio.run(study._block_spec_version(sub, "0xabc")) == 602
        assert seen == ["0xabc"]

    def test_helper_falls_back_to_get_block_runtime_version(self):
        async def version(block_hash):
            return {"specVersion": 603}

        sub = SimpleNamespace(substrate=SimpleNamespace(
            get_block_runtime_version=version))
        assert asyncio.run(study._block_spec_version(sub, "0xabc")) == 603

    def test_helper_falls_back_to_rpc_request_state_getRuntimeVersion(self):
        async def rpc_request(method, params):
            assert method == "state_getRuntimeVersion"
            assert params == ["0xabc"]
            return {"result": {"specVersion": 604}}

        sub = SimpleNamespace(substrate=SimpleNamespace(rpc_request=rpc_request))
        assert asyncio.run(study._block_spec_version(sub, "0xabc")) == 604

    def test_helper_raises_when_no_runtime_version_api_exists(self):
        sub = SimpleNamespace(substrate=SimpleNamespace())
        with pytest.raises(AttributeError):
            asyncio.run(study._block_spec_version(sub, "0xabc"))


# ---------------------------------------------------------------------------
# B2: archive sampling plan spans distinct epochs and UTC dates
# ---------------------------------------------------------------------------


def _bh(number):
    return "0x" + format(int(number), "064x")


class _PlannerRpc:
    """Fake JSON-RPC for _build_sampling_plan; states = {block: (epoch, date)}."""

    def __init__(self, states, head):
        self.states = states
        self.head = head
        self.calls = []
        self.by_hash = {_bh(b): b for b in states}

    def __call__(self, method, params=None):
        params = list(params or [])
        self.calls.append(method)
        if method == "chain_getHeader":
            return {"number": hex(self.head)}
        if method == "chain_getBlockHash":
            return _bh(int(params[0]))
        if method == "state_getStorage":
            block = self.by_hash.get(params[1])
            if block is None:
                return None
            date = self.states[block][1]
            ts = datetime.fromisoformat(date).replace(tzinfo=timezone.utc)
            return "0x" + int(ts.timestamp() * 1000).to_bytes(8, "little").hex()
        if method == "state_queryStorageAt":
            keys, block_hash = params
            block = self.by_hash.get(block_hash)
            if block is None:
                return []
            epoch = self.states[block][0]
            val = "0x" + int(epoch).to_bytes(4, "little").hex()
            return [{"block": block_hash,
                     "changes": [[key, val] for key in keys]}]
        raise AssertionError(f"unexpected planner rpc {method}")


class TestArchiveSamplingPlan:
    def test_plan_picks_distinct_epochs_on_two_utc_dates_and_prefers_snapshot(self):
        states = {10000: (105, "2026-12-24"),
                  9200: (104, "2026-12-23"),
                  8000: (102, "2026-12-23")}
        rpc = _PlannerRpc(states, head=10000)
        plan, issues = study._build_sampling_plan(
            rpc, [51], 3, snapshot_block=8000)
        assert set(plan[51]) == {10000, 9200, 8000}
        assert 8000 in plan[51]  # the required snapshot/archive block
        assert issues == {}
        epochs = [states[b][0] for b in plan[51]]
        dates = {states[b][1] for b in plan[51]}
        assert len(set(epochs)) == 3 and len(dates) >= 2

    def test_three_blocks_in_one_epoch_are_not_accepted(self):
        states = {10000: (105, "2026-12-24"),
                  9200: (105, "2026-12-23"),
                  8000: (105, "2026-12-23")}
        plan, issues = study._build_sampling_plan(
            _PlannerRpc(states, head=10000), [51], 3, snapshot_block=8000)
        assert "distinct epochs" in issues[51]

    def test_distinct_epochs_on_one_utc_date_are_not_accepted(self):
        states = {10000: (105, "2026-12-24"),
                  9200: (104, "2026-12-24"),
                  8000: (102, "2026-12-24")}
        plan, issues = study._build_sampling_plan(
            _PlannerRpc(states, head=10000), [51], 3, snapshot_block=8000)
        assert "two UTC dates" in issues[51]

    def test_single_sample_plan_can_take_the_snapshot_block(self):
        states = {10000: (105, "2026-12-24"),
                  9200: (104, "2026-12-23"),
                  8000: (102, "2026-12-23")}
        plan, issues = study._build_sampling_plan(
            _PlannerRpc(states, head=10000), [51], 1, snapshot_block=8000)
        assert plan[51] == [8000]
        assert issues == {}


# ---------------------------------------------------------------------------
# B2: epoch_spacing is measured from archive state, never set to tempo
# ---------------------------------------------------------------------------


CURRENT_HASH = "0x" + "11" * 32
PREV_HASH = "0x" + "22" * 32
LIVE_BLOCK = 10000
LIVE_EPOCH = 27139
LIVE_EPOCH_BLOCK = 5000


class _EpochSubstrate:
    def __init__(self, *, previous_epoch_block=4420, previous_epoch_index=27138,
                 epoch_block=LIVE_EPOCH_BLOCK, epoch_index=LIVE_EPOCH, tempo=360):
        self.previous_epoch_block = previous_epoch_block
        self.previous_epoch_index = previous_epoch_index
        self.epoch_block = epoch_block
        self.epoch_index = epoch_index
        self.tempo = tempo
        self.calls = []

    async def query(self, module=None, storage_function=None, params=None,
                    block_hash=None):
        self.calls.append((storage_function, block_hash))
        if storage_function == "Now":
            return 1798127424000
        if storage_function == "SubnetEpochIndex":
            return (self.epoch_index if block_hash == CURRENT_HASH
                    else self.previous_epoch_index)
        if storage_function == "LastEpochBlock":
            return (self.epoch_block if block_hash == CURRENT_HASH
                    else self.previous_epoch_block)
        if storage_function == "Tempo":
            return self.tempo
        if storage_function == "SubnetEpochConsensus":
            return "Yuma"
        if storage_function == "MechanismCountCurrent":
            return 1
        if storage_function == "MechanismEmissionSplit":
            return None
        if storage_function == "Delegates":
            return None
        raise AssertionError(f"unexpected storage read {storage_function}")

    async def runtime_call(self, api, method, params=None, block_hash=None):
        return None


class _EpochSub:
    def __init__(self, substrate):
        self.substrate = substrate
        self.hash_calls = []

    async def get_block_hash(self, block_number):
        self.hash_calls.append(block_number)
        if block_number == LIVE_BLOCK:
            return CURRENT_HASH
        if block_number == LIVE_EPOCH_BLOCK - 1:
            return PREV_HASH
        raise AssertionError(f"unexpected get_block_hash({block_number})")

    async def metagraph(self, netuid=None, block=None):
        assert netuid == 51 and block == LIVE_BLOCK
        return SimpleNamespace(owner_hotkey="owner-hotkey")


def _patch_live_sample_deps(monkeypatch, captured):
    async def spec_version(sub, block_hash):
        return 602

    def fake_meta(neurons, owner_hotkey):
        return {"T_E": 100.0, "owner_uid": 0, "owner_hotkey": owner_hotkey}

    async def fake_query_map(sub, item, netuid, block_hash):
        return {}

    def fake_div(**kwargs):
        captured["epoch_spacing"] = kwargs.get("epoch_spacing")
        return {"reasons": [], "checks": {}, "r_alpha": 0.5,
                "r_alpha_emission": 0.25, "reroute_abs": 0.0,
                "root_gap": 0.0, "S_epoch": 360.0, "R_gross": 1.0,
                "root": 0.05, "s_alpha_weight": 0.3, "tempo": 360,
                "V_gross": 1.0}

    monkeypatch.setattr(study, "_block_spec_version", spec_version)
    monkeypatch.setattr(study, "_metagraph_neurons", lambda mg: [])
    monkeypatch.setattr(study, "metagraph_observation", fake_meta)
    monkeypatch.setattr(study, "_query_map_at", fake_query_map)
    monkeypatch.setattr(study, "decode_emission_weights_v2",
                        lambda value: {"shares": {"validator": 0.31, "miner": 0.60},
                                       "actual_shares": {"root": 0.05,
                                                         "validator": 0.25},
                                       "gamma_share": 0.0})
    monkeypatch.setattr(study, "realized_alpha_dividends", fake_div)


class TestLiveEpochSpacing:
    def test_epoch_spacing_comes_from_previous_epoch_block_not_tempo(self, monkeypatch):
        captured = {}
        _patch_live_sample_deps(monkeypatch, captured)
        substrate = _EpochSubstrate()
        sub = _EpochSub(substrate)
        sample = asyncio.run(study._collect_live_sample(
            sub, 51, LIVE_BLOCK,
            {"flow_gate_enabled": False, "price_gate_enabled": True}))
        assert sample.status == "measured"
        assert sample.epoch_index == LIVE_EPOCH
        assert sample.epoch_block == LIVE_EPOCH_BLOCK
        assert sample.previous_epoch_block == 4420
        assert sample.epoch_spacing == LIVE_EPOCH_BLOCK - 4420 == 580
        assert sample.epoch_spacing != sample.tempo  # never fabricated == tempo
        assert captured["epoch_spacing"] == 580
        assert any(sf == "LastEpochBlock" and bh == PREV_HASH
                   for sf, bh in substrate.calls)
        assert set(sample.source_blocks) == {
            "metagraph", "owner", "weights", "payout", "take"}
        assert set(sample.source_blocks.values()) == {LIVE_BLOCK}

    def test_wrong_previous_epoch_index_makes_spacing_null_not_tempo(self, monkeypatch):
        captured = {}
        _patch_live_sample_deps(monkeypatch, captured)
        substrate = _EpochSubstrate(previous_epoch_index=27100)
        sample = asyncio.run(study._collect_live_sample(
            _EpochSub(substrate), 51, LIVE_BLOCK,
            {"flow_gate_enabled": False, "price_gate_enabled": True}))
        assert sample.previous_epoch_block is None
        assert sample.epoch_spacing is None
        assert captured["epoch_spacing"] is None


# ---------------------------------------------------------------------------
# I1: verdict over the real 60-subnet population with per-subnet signs
# ---------------------------------------------------------------------------


REAL_NON_DEFAULT = [
    3, 7, 8, 20, 22, 23, 24, 29, 31, 33, 41, 42, 43, 44, 47, 49, 50, 51, 54,
    59, 60, 66, 68, 69, 70, 72, 73, 74, 76, 78, 81, 87, 90, 91, 92, 93, 96,
    97, 98, 99, 103, 106, 111, 113, 114, 115, 116, 117, 118, 119, 120, 122,
    124, 130, 131, 133, 134, 136, 137, 139,
]


def _verdict_sample(netuid, reroute_abs):
    return SimpleNamespace(
        anchor=SimpleNamespace(netuid=netuid), status="measured",
        observation={"reroute_abs": reroute_abs})


def _summary_map(measured, inconclusive=(), not_eligible=()):
    out = {}
    for n in measured:
        out[str(n)] = {"status": "measured"}
    for n in inconclusive:
        out[str(n)] = {"status": "inconclusive"}
    for n in not_eligible:
        out[str(n)] = {"status": "not_eligible"}
    return out


class TestVerdictPopulation:
    def test_population_has_60_non_default_subnets(self):
        assert len(REAL_NON_DEFAULT) == 60 == len(set(REAL_NON_DEFAULT))

    def test_57_of_60_measured_with_mixed_per_subnet_signs_is_conclusive(self):
        measured = REAL_NON_DEFAULT[:57]
        per = _summary_map(measured, inconclusive=(REAL_NON_DEFAULT[57],
                                                   REAL_NON_DEFAULT[59]),
                           not_eligible=(REAL_NON_DEFAULT[58],))
        samples = [_verdict_sample(n, 0.02 if i % 2 else -0.02)
                   for i, n in enumerate(measured)]
        v = study._verdict(per, samples, REAL_NON_DEFAULT)
        assert v["conclusive"] is True
        assert v["measured_count"] == 57 == v["required_measured_count"]
        assert v["evaluated_population_count"] == 60
        assert v["sign_unstable_netuids"] == []
        assert v["reasons"] == []

    def test_56_measured_of_60_is_not_conclusive(self):
        per = _summary_map(REAL_NON_DEFAULT[:56],
                           inconclusive=REAL_NON_DEFAULT[56:])
        samples = [_verdict_sample(n, -0.02) for n in REAL_NON_DEFAULT[:56]]
        v = study._verdict(per, samples, REAL_NON_DEFAULT)
        assert v["conclusive"] is False
        assert v["required_measured_count"] == 57
        assert any(r["code"] == "insufficient_measured_population"
                   for r in v["reasons"])
        assert set(v["inconclusive_netuids"]) == set(REAL_NON_DEFAULT[56:])

    def test_unresolved_list_includes_not_eligible_as_well_as_inconclusive(self):
        per = _summary_map(REAL_NON_DEFAULT[:57],
                           inconclusive=(REAL_NON_DEFAULT[57], REAL_NON_DEFAULT[59]),
                           not_eligible=(REAL_NON_DEFAULT[58],))
        samples = [_verdict_sample(n, 0.02) for n in REAL_NON_DEFAULT[:57]]
        v = study._verdict(per, samples, REAL_NON_DEFAULT)
        assert v["not_eligible_netuids"] == [REAL_NON_DEFAULT[58]]
        assert v["inconclusive_only_netuids"] == sorted(
            [REAL_NON_DEFAULT[57], REAL_NON_DEFAULT[59]])
        assert v["inconclusive_netuids"] == sorted(REAL_NON_DEFAULT[57:])
        assert v["unresolved_netuids"] == v["inconclusive_netuids"]

    def test_one_subnet_with_opposite_reroute_signs_is_unstable(self):
        measured = REAL_NON_DEFAULT[:57]
        per = _summary_map(measured, inconclusive=REAL_NON_DEFAULT[57:])
        samples = [_verdict_sample(n, 0.02) for n in measured]
        samples += [_verdict_sample(measured[0], -0.02)]
        v = study._verdict(per, samples, REAL_NON_DEFAULT)
        assert v["conclusive"] is False
        assert v["sign_unstable_netuids"] == [measured[0]]
        assert any(r["code"] == "reroute_sign_unstable" for r in v["reasons"])

    def test_cli_subset_does_not_shrink_the_verdict_population(self):
        per = _summary_map(REAL_NON_DEFAULT[:25],
                           inconclusive=REAL_NON_DEFAULT[25:])
        samples = [_verdict_sample(n, 0.02) for n in REAL_NON_DEFAULT[:25]]
        v = study._verdict(per, samples, REAL_NON_DEFAULT)
        assert v["evaluated_population_count"] == 60
        assert v["required_measured_count"] == 57
        assert v["conclusive"] is False

    def test_non_default_netuids_comes_from_snapshot_is_default_flag(self):
        snapshot = {"subnets": [
            {"netuid": 1, "emission_weights": {"is_default": True}},
            {"netuid": 2, "emission_weights": {"is_default": False}},
            {"netuid": 3, "emission_weights": {"is_default": False}},
            {"netuid": 4, "emission_weights": {"is_default": True}},
        ]}
        assert study._non_default_netuids(snapshot) == [2, 3]


# ---------------------------------------------------------------------------
# I5: missing MinerBurned excludes the row, never a zero-burn score bonus
# ---------------------------------------------------------------------------


def _finalizer_metric(netuid):
    from tests.unit.test_protocol_collection import _derived_metric
    return _derived_metric(netuid)


class TestMissingMinerBurnedPolicy:
    def test_score_input_is_none_for_explicit_missing(self):
        assert finalizer._incentive_burn_score_input(
            {"incentive_burn": {"burn_share": None, "status": "missing"}}) is None
        assert finalizer._incentive_burn_score_input(
            {"incentive_burn": {"burn_share": 0.0, "status": "missing"}}) is None
        assert finalizer._incentive_burn_score_input(
            {"incentive_burn": {"burn_share": None}}) is None

    def test_score_input_keeps_measured_value_and_old_payload_default(self):
        assert finalizer._incentive_burn_score_input(
            {"incentive_burn": {"burn_share": 0.5, "status": "measured"}}) == 0.5
        assert finalizer._incentive_burn_score_input(
            {"incentive_burn": {"burn_share": 0.5}}) == 0.5
        assert finalizer._incentive_burn_score_input({}) == 0.0

    def test_missing_burn_netuid_is_excluded_from_rankings(self):
        measured = _finalizer_metric(1)
        missing = _finalizer_metric(2)
        missing["data"]["incentive_burn"] = {"burn_share": None,
                                             "status": "missing"}
        rows = finalizer._generate_rankings({1: measured, 2: missing})
        assert [r["netuid"] for r in rows] == [1]
        assert all(r["incentive_burn"] != 0.0 for r in rows)

    def test_missing_burn_does_not_receive_the_no_burn_bonus(self):
        measured = _finalizer_metric(1)
        measured["data"]["incentive_burn"] = {"burn_share": 0.0,
                                              "status": "measured"}
        zero_burn_row = finalizer._generate_rankings({1: measured})[0]
        missing = _finalizer_metric(2)
        missing["data"]["incentive_burn"] = {"burn_share": None,
                                             "status": "missing"}
        rows = finalizer._generate_rankings({1: measured, 2: missing})
        assert len(rows) == 1 and rows[0]["netuid"] == 1
        assert zero_burn_row["attractiveness_score"] > 0.0


# ---------------------------------------------------------------------------
# I3: owner_incentive_diagnostic production wiring (Collector -> derived -> ranking)
# ---------------------------------------------------------------------------


def _fake_metagraph(owner_hotkey="owner-hotkey", owner_incentive=0.42):
    return SimpleNamespace(
        n=2,
        hotkeys=["owner-hotkey", "miner-hotkey"],
        coldkeys=["cold-a", "cold-b"],
        S=[1.0, 1.0],
        I=[owner_incentive, 1.0 - owner_incentive],
        E=[1.0, 1.0],
        C=[0.0, 0.0],
        D=[0.0, 0.0],
        Tv=[0.0, 0.0],
        active=[True, True],
        AS=[0.0, 0.0],
        TS=[0.0, 0.0],
        block_at_registration=[0, 0],
        validator_permit=[False, False],
        block=9793581,
        num_uids=2,
        max_uids=2,
        blocks_since_last_step=10,
        owner_hotkey=owner_hotkey,
    )


class _CollectorSub:
    def __init__(self, mg):
        self.mg = mg

    async def metagraph(self, netuid=None):
        return self.mg


class TestOwnerIncentiveProductionWiring:
    def test_collector_writes_owner_diagnostic_to_metagraph_metadata(self, monkeypatch):
        storage = MagicMock()
        monkeypatch.setattr(collector, "_storage", storage)
        snap = asyncio.run(collector._collect_metagraph(
            _CollectorSub(_fake_metagraph()), 51, "2026-12-24"))
        assert snap is not None
        diag = snap["metadata"]["owner_incentive_diagnostic"]
        assert diag["incentive"] == pytest.approx(0.42)
        assert diag["owner_uid"] == 0
        assert diag["owner_hotkey"] == "owner-hotkey"
        assert diag["source_block_number"] == 9793581
        assert diag["status"] == "measured"
        storage.store_snapshot.assert_called_once()

    def test_collector_missing_owner_is_null_status_missing_not_zero(self, monkeypatch):
        monkeypatch.setattr(collector, "_storage", MagicMock())
        snap = asyncio.run(collector._collect_metagraph(
            _CollectorSub(_fake_metagraph(owner_hotkey="ghost")),
            51, "2026-12-24"))
        diag = snap["metadata"]["owner_incentive_diagnostic"]
        assert diag["incentive"] is None and diag["owner_uid"] is None
        assert diag["status"] == "missing"

    def test_processor_derived_carries_owner_diagnostic_separately(self):
        from tests.unit.test_miner_burned_incentive import _derived
        diag = {"incentive": 0.42, "owner_uid": 0, "owner_hotkey": "owner-hotkey",
                "source_block_number": 9793581, "status": "measured"}
        out = _derived(owner_incentive_diagnostic=diag)
        assert out["data"]["owner_incentive_diagnostic"] == diag
        assert "owner_incentive_diagnostic" not in out["data"]["incentive_burn"]

    def test_finalizer_ranking_carries_owner_incentive_diagnostic(self):
        diag = {"incentive": 0.42, "owner_uid": 0, "owner_hotkey": "owner-hotkey",
                "source_block_number": 9793581, "status": "measured"}
        m = _finalizer_metric(1)
        m["data"]["owner_incentive_diagnostic"] = diag
        row = finalizer._generate_rankings({1: m})[0]
        assert row["owner_incentive"] == diag
        # diagnostic is not the burn and does not change the score
        without = _finalizer_metric(1)
        assert finalizer._generate_rankings({1: without})[0][
            "attractiveness_score"] == pytest.approx(row["attractiveness_score"])


# ---------------------------------------------------------------------------
# I4: validate_chain_assumptions never compares burn across blocks
# ---------------------------------------------------------------------------


class _ChainAssumptionSubstrate:
    def __init__(self, burn_bits):
        self.burn_bits = burn_bits

    async def query(self, module, storage_function, params):
        values = {
            "SubnetOwnerHotkey": "owner-hotkey",
            "SubnetAlphaIn": 1_000_000_000,
            "SubnetAlphaOut": 1_000_000_000,
            "MinerBurned": (None if self.burn_bits is None
                            else {"bits": self.burn_bits}),
        }
        return values[storage_function]

    async def runtime_call(self, api, method, params=None):
        return None


class _ChainAssumptionSub:
    def __init__(self, burn_bits):
        self.substrate = _ChainAssumptionSubstrate(burn_bits)

    async def metagraph(self, netuid):
        return SimpleNamespace(
            n=2, hotkeys=["validator-hotkey", "miner-hotkey"],
            coldkeys=["c1", "c2"], S=[1.0, 1.0], I=[0.0, 1.0],
            E=[147.6, 147.6], D=[0.5, 0.0], AS=[1_000_000.0, 0.0],
            block=9794193)

    async def get_subnet_hyperparameters(self, netuid):
        return SimpleNamespace(tempo=360)


class TestValidateChainAssumptionsSameBlockRule:
    def test_no_cross_block_snapshot_comparison_symbol_remains(self):
        source = inspect.getsource(vca)
        assert "snapshot_burn" not in source
        assert "_snapshot_burn_shares" not in source

    def test_live_burn_differing_from_old_snapshot_is_not_a_hard_failure(self):
        result = asyncio.run(vca.check(_ChainAssumptionSub(2405808748),
                                       51, 1000.0, 0.18))
        assert result["burn_bits"] == 2405808748
        assert result["burn"] == pytest.approx(2405808748 / 2 ** 32, abs=1e-6)
        assert not any("snapshot" in h for h in result["hard"])
        assert not any("MinerBurned" in h for h in result["hard"])

    def test_missing_live_miner_burned_is_a_hard_failure(self):
        result = asyncio.run(vca.check(_ChainAssumptionSub(None),
                                       51, 1000.0, 0.18))
        assert any("MinerBurned missing" in h for h in result["hard"])


# ---------------------------------------------------------------------------
# Latest re-review: default union is 71 netuids, verdict population stays 60
# ---------------------------------------------------------------------------


FORCED_MISSING_FROM_NON_DEFAULT = [1, 26, 35, 36, 64, 82, 84, 95, 104, 135, 141]


def _snapshot_for_union():
    return {"block_number": 9793581, "block_hash": "0x" + "2e" * 32,
            "block_timestamp": "2026-12-24T15:50:24+00:00", "spec_version": 602,
            "gate_state": {"flow_gate_enabled": False, "price_gate_enabled": True,
                           "block_emission_tao": 0.5},
            "subnets": [{"netuid": n,
                         "emission_weights": {"is_default": False}}
                        for n in REAL_NON_DEFAULT]}


class TestDefaultNetuidUnion:
    def test_default_netuids_is_the_71_netuid_union(self):
        snap = _snapshot_for_union()
        union = study._default_netuids(snap)
        assert len(union) == 71
        assert set(union) == (set(REAL_NON_DEFAULT) | set(study.WATCHLIST)
                              | set(study.CONTROLS) | set(study.NEGATIVE_CONTROLS))
        assert sorted(set(union) - set(REAL_NON_DEFAULT)) == FORCED_MISSING_FROM_NON_DEFAULT
        assert len(study._non_default_netuids(snap)) == 60

    def test_live_run_default_samples_union_but_verdict_population_is_60(self, monkeypatch, tmp_path):
        import bittensor
        snap = _snapshot_for_union()
        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps(snap))
        captured = {}

        def fake_plan(rpc, netuids, samples, snapshot_block=None):
            captured["netuids"] = list(netuids)
            return {}, {}

        class FakeAsyncSubtensor:
            def __init__(self, *args, **kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(study, "_build_sampling_plan", fake_plan)
        monkeypatch.setattr(study, "_rpc_callable", lambda url: (lambda m, p=None: None))
        monkeypatch.setattr(bittensor, "AsyncSubtensor", FakeAsyncSubtensor)
        args = SimpleNamespace(snapshot=str(path), netuids="", samples=3,
                               archive_rpc="http://archive.invalid",
                               archive_ws="ws://archive.invalid")
        samples, snapshot, population, generated_at, rpc_url = asyncio.run(
            study._live_run(args))
        assert samples == []
        assert captured["netuids"] == study._default_netuids(snap)
        assert len(captured["netuids"]) == 71
        assert set(captured["netuids"]) - set(REAL_NON_DEFAULT) == set(
            FORCED_MISSING_FROM_NON_DEFAULT)
        assert population == sorted(REAL_NON_DEFAULT)
        assert len(population) == 60

    def test_explicit_netuid_subset_still_leaves_verdict_population_at_60(self, monkeypatch, tmp_path):
        import bittensor
        snap = _snapshot_for_union()
        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps(snap))
        captured = {}

        def fake_plan(rpc, netuids, samples, snapshot_block=None):
            captured["netuids"] = list(netuids)
            return {}, {}

        class FakeAsyncSubtensor:
            def __init__(self, *args, **kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(study, "_build_sampling_plan", fake_plan)
        monkeypatch.setattr(study, "_rpc_callable", lambda url: (lambda m, p=None: None))
        monkeypatch.setattr(bittensor, "AsyncSubtensor", FakeAsyncSubtensor)
        args = SimpleNamespace(snapshot=str(path), netuids="51,44", samples=3,
                               archive_rpc="http://archive.invalid",
                               archive_ws="ws://archive.invalid")
        _, _, population, _, _ = asyncio.run(study._live_run(args))
        assert captured["netuids"] == [51, 44]
        assert population == sorted(REAL_NON_DEFAULT) and len(population) == 60


# ---------------------------------------------------------------------------
# Latest re-review: sampler eligibility production path (SN95 / SN109)
# ---------------------------------------------------------------------------


ELIGIBILITY_HASH = "0x" + "44" * 32


class _EligibilitySubstrate:
    def __init__(self, *, enabled=True, gate_rows=None, enabled_error=False,
                 gate_error=False):
        self.enabled = enabled
        self.gate_rows = gate_rows
        self.enabled_error = enabled_error
        self.gate_error = gate_error
        self.calls = []

    async def query(self, module=None, storage_function=None, params=None,
                    block_hash=None):
        self.calls.append(storage_function)
        if storage_function == "SubnetEmissionEnabled":
            if self.enabled_error:
                raise RuntimeError("enabled read unavailable")
            return self.enabled
        if storage_function == "Now":
            return 1798127424000
        raise AssertionError(storage_function)

    async def runtime_call(self, api, method, params=None, block_hash=None):
        if method == "get_all_emission_gate_info":
            if self.gate_error:
                raise RuntimeError("gate rows unavailable")
            return self.gate_rows
        return None


class _EligibilitySub:
    def __init__(self, substrate):
        self.substrate = substrate

    async def get_block_hash(self, block_number):
        return ELIGIBILITY_HASH


class TestSamplerEligibility:
    def test_sn95_subnet_emission_enabled_false_is_not_eligible(self):
        sub = _EligibilitySub(_EligibilitySubstrate(
            enabled=False, gate_rows=[{"netuid": 95}]))
        eligible, reasons, missing = asyncio.run(study._sample_eligibility(
            sub, 95, ELIGIBILITY_HASH))
        assert eligible is False
        assert reasons[0]["code"] == "subnet_emission_enabled_false"
        assert missing == []

    def test_sn109_missing_gate_row_is_not_eligible(self):
        # live probe: SN109 is one of the four missing gate rows at 9,793,581
        sub = _EligibilitySub(_EligibilitySubstrate(
            enabled=True, gate_rows=[{"netuid": 1}]))
        eligible, reasons, missing = asyncio.run(study._sample_eligibility(
            sub, 109, ELIGIBILITY_HASH))
        assert eligible is False
        assert reasons[0]["code"] == "gate_row_missing"
        assert missing == ["gate_row"]

    @pytest.mark.parametrize("kw", [{"enabled_error": True}, {"gate_error": True}])
    def test_unreadable_gate_is_unknown_and_not_misclassified(self, kw):
        gate_rows = [{"netuid": 95}] if kw.get("enabled_error") else []
        sub = _EligibilitySub(_EligibilitySubstrate(enabled=True, gate_rows=gate_rows, **kw))
        eligible, reasons, missing = asyncio.run(study._sample_eligibility(
            sub, 95, ELIGIBILITY_HASH))
        assert eligible is True  # unknown: fall through to the normal verdict gates
        assert reasons == [] and missing == []

    def test_live_sample_returns_not_eligible_for_disabled_snet(self, monkeypatch):
        async def spec_version(sub, block_hash):
            return 602
        monkeypatch.setattr(study, "_block_spec_version", spec_version)
        sub = _EligibilitySub(_EligibilitySubstrate(enabled=False, gate_rows=[]))
        sample = asyncio.run(study._collect_live_sample(
            sub, 95, 9793581, {"flow_gate_enabled": False, "price_gate_enabled": True}))
        assert sample.status == "not_eligible"
        assert any(r["code"] == "subnet_emission_enabled_false"
                   for r in sample.reasons)
        assert sample.missing_fields == []

    def test_live_sample_returns_not_eligible_for_missing_gate_row(self, monkeypatch):
        async def spec_version(sub, block_hash):
            return 602
        monkeypatch.setattr(study, "_block_spec_version", spec_version)
        sub = _EligibilitySub(_EligibilitySubstrate(enabled=True, gate_rows=[{"netuid": 1}]))
        sample = asyncio.run(study._collect_live_sample(
            sub, 109, 9793581, {"flow_gate_enabled": False, "price_gate_enabled": True}))
        assert sample.status == "not_eligible"
        assert any(r["code"] == "gate_row_missing" for r in sample.reasons)
        assert sample.missing_fields == ["gate_row"]

    def test_eligibility_probe_fixture_matches_the_reference_netuids(self):
        probes = json.loads((ROOT / "tests" / "fixtures" /
                             "realized_emission_eligibility_probes.json").read_text())
        assert probes["snapshot_block"] == 9793581
        assert 95 in probes["emission_disabled_netuids"]
        assert 109 in probes["missing_gate_row_netuids"]
        assert probes["probe_netuids"]["subnet_emission_enabled_false"] == 95
        assert probes["probe_netuids"]["gate_row_missing"] == 109

