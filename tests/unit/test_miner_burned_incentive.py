"""Offline tests for the MinerBurned-based Incentive Burn (R2).

Definition: incentive_burn = MinerBurned[netuid].bits / 2**32 at the pinned
protocol snapshot block. The owner-UID incentive is a separate diagnostic and
must never be used as the burn. Score/order changes are deliberate.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.chain_values import decode_miner_burned
from src.processor.metrics import MetricsEngine


ROOT = Path(__file__).resolve().parents[2]
VALIDATION = ROOT / "tests" / "fixtures" / "miner_burned_validation_2026-12-24.json"
ROWS = json.loads(VALIDATION.read_text())["rows"]
ONE_F32 = 1 << 32


class _ScaleInfo:
    """Minimal scale_info wrapper: value.bits."""

    def __init__(self, bits):
        self.value = {"bits": bits}


def _burn_value(bits):
    return _ScaleInfo(bits)


# ---------------------------------------------------------------------------
# chain_values.decode_miner_burned: U96F32 bits / 2**32
# ---------------------------------------------------------------------------


class TestDecodeMinerBurned:
    @pytest.mark.parametrize("bits,expected", [
        (0, 0.0),
        (1 << 31, 0.5),
        (1 << 32, 1.0),
        (3 << 30, 0.75),
    ])
    def test_bits_are_divided_by_2_pow_32(self, bits, expected):
        got_bits, share = decode_miner_burned(_burn_value(bits))
        assert got_bits == bits
        assert share == pytest.approx(expected)

    def test_returns_the_unrounded_integer_bits_and_the_share(self):
        bits, share = decode_miner_burned(_burn_value(2446799859))
        assert bits == 2446799859 and isinstance(bits, int)
        assert share == pytest.approx(2446799859 / ONE_F32, rel=1e-12)

    def test_accepts_a_plain_bits_dict_as_well_as_the_scale_info_wrapper(self):
        assert decode_miner_burned({"bits": 1 << 32})[1] == 1.0

    def test_96_bit_bits_still_decode_without_overflow(self):
        bits, share = decode_miner_burned(_burn_value((1 << 96) - 1))
        assert bits == (1 << 96) - 1
        assert math.isfinite(share) and share == bits / ONE_F32

    def test_none_is_missing_not_zero(self):
        out = decode_miner_burned(None)
        assert out is None or out == (None, None)
        if out is not None:
            assert out[0] is None and out[1] is None

    def test_invalid_shape_does_not_silently_return_zero(self):
        try:
            out = decode_miner_burned({"not_bits": 1})
        except (ValueError, KeyError, TypeError):
            return
        assert out is None or out == (None, None) or out[1] is None


# ---------------------------------------------------------------------------
# Validation rows: SN1, SN43, SN44, SN95, SN120 at block 9,794,193
# ---------------------------------------------------------------------------


class TestMinerBurnedValidation:
    @pytest.mark.parametrize("row", ROWS,
                             ids=lambda r: f"SN{r["netuid"]}@{r["block_number"]}")
    def test_decoded_share_matches_the_recorded_miner_burned_and_taostats(self, row):
        bits, share = decode_miner_burned(_burn_value(row["miner_burned_bits"]))
        assert bits == row["miner_burned_bits"]
        assert share == pytest.approx(row["miner_burned"], abs=1e-8)
        if row.get("taostats_incentive_burn") is not None:
            assert share == pytest.approx(row["taostats_incentive_burn"], abs=1e-5)

    @pytest.mark.parametrize("netuid", [44, 120])
    def test_old_owner_i_formula_fails_the_discriminators(self, netuid):
        row = next(r for r in ROWS if r["netuid"] == netuid)
        old_owner_i_burn = row["owner_i"]  # the old definition Incentive[i]/65535
        assert old_owner_i_burn == pytest.approx(row["owner_i"])
        assert abs(old_owner_i_burn - row["miner_burned"]) > 1e-4
        # SN44: owner I = 1.0 but MinerBurned = 0.0 and Taostats 0.00%
        # SN120: owner I = 0.0 but MinerBurned = 0.0008129459 and Taostats 0.0008117

    def test_sn44_owner_i_is_one_but_the_burn_is_zero(self):
        row = next(r for r in ROWS if r["netuid"] == 44 and r["block_number"] == 9794193)
        assert row["owner_i"] == 1.0
        assert row["miner_burned_bits"] == 0
        assert row["miner_burned"] == 0.0

    def test_sn120_is_the_nonzero_discriminator(self):
        row = next(r for r in ROWS if r["netuid"] == 120)
        assert row["owner_i"] == 0.0
        assert row["miner_burned"] > 0.0
        assert row["taostats_incentive_burn"] == pytest.approx(0.0008117180, abs=1e-10)

    def test_the_three_quantities_are_distinct_fields(self):
        for netuid in (1, 44, 120):
            row = next(r for r in ROWS if r["netuid"] == netuid
                       and r["block_number"] == 9794193)
            assert "owner_i" in row and "miner_burned" in row
            assert "weight_burn_share" in row
            assert row["weight_burn_share"] != pytest.approx(row["miner_burned"])
        sn44 = next(r for r in ROWS if r["netuid"] == 44)
        assert sn44["miner_burned"] == 0.0 and sn44["owner_i"] == 1.0
        assert sn44["weight_burn_share"] == pytest.approx(0.206)

    def test_sn1_drift_means_no_fixed_hard_tolerance(self):
        sn1_now = next(r for r in ROWS if r["netuid"] == 1
                       and r["block_number"] == 9794193)
        sn1_later = next(r for r in ROWS if r["netuid"] == 1
                         and r["block_number"] == 9794227)
        delta_pp = abs(sn1_now["miner_burned"] - sn1_later["miner_burned"]) * 100
        assert delta_pp == pytest.approx(0.954, abs=0.01)  # ~1.38pp over 513 blocks
        assert delta_pp > 0.05  # a 0.05 pp hard tolerance would be wrong


# ---------------------------------------------------------------------------
# The old owner-I MetricsEngine function must be renamed/removed
# ---------------------------------------------------------------------------


def _metric_neuron(uid, hotkey, incentive, emission=1.0, dividends=0.0):
    from src.models.schemas import Neuron
    return Neuron(uid=uid, hotkey=hotkey, coldkey=f"c{uid}", stake=1.0,
                  incentive=incentive, emission=emission, consensus=0.0,
                  validator_trust=0.0, dividends=dividends, active=True,
                  alpha_stake=0.0, total_stake=0.0, block_at_registration=0)


class TestOwnerIncentiveIsDiagnosticOnly:
    def test_old_owner_i_compute_incentive_burn_is_gone_or_renamed(self):
        assert not hasattr(MetricsEngine, "compute_incentive_burn"), (
            "the owner-I compute_incentive_burn must be replaced/renamed; it cannot be confused with the MinerBurned Incentive Burn")

    def test_owner_incentive_diagnostic_is_separate_and_not_the_burn(self):
        neurons = [
            _metric_neuron(0, "owner", 1.0),
            _metric_neuron(1, "miner", 0.5),
        ]
        diag = MetricsEngine.compute_owner_incentive_diagnostic("owner", neurons)
        assert diag["incentive"] == pytest.approx(1.0)
        assert diag["owner_uid"] == 0
        # the diagnostic is 1.0 while MinerBurned for the same SN44 row is 0
        row = next(r for r in ROWS if r["netuid"] == 44)
        assert row["miner_burned"] == 0.0
        assert diag["incentive"] != row["miner_burned"]

    def test_owner_diagnostic_is_null_when_owner_absent(self):
        neurons = [_metric_neuron(0, "someone", 0.5)]
        diag = MetricsEngine.compute_owner_incentive_diagnostic("ghost", neurons)
        assert diag["incentive"] is None
        assert diag["owner_uid"] is None

    def test_owner_diagnostic_uses_the_uid_lookup_but_never_the_burn_label(self):
        neurons = [_metric_neuron(0, "v", 0.2, dividends=0.4),
                   _metric_neuron(1, "owner", 0.7)]
        diag = MetricsEngine.compute_owner_incentive_diagnostic("owner", neurons)
        assert diag["owner_uid"] == 1
        assert "burn_share" not in diag


# ---------------------------------------------------------------------------
# Snapshot: scripts/protocol_snapshot.py reads MinerBurned[netuid] at pinned block
# ---------------------------------------------------------------------------


class _MinerBurnedChain:
    """Wrap tests.unit.test_protocol_snapshot._FakeChain with MinerBurned."""

    def __new__(cls, miner_burned):
        from tests.unit.test_protocol_snapshot import _FakeChain
        from scripts import protocol_snapshot as snap

        class Chain(_FakeChain):
            def __init__(self):
                super().__init__()
                for netuid, bits in miner_burned.items():
                    key = snap.storage_key("SubtensorModule", "MinerBurned", netuid)
                    self.storage[key] = "0x" + bits.to_bytes(16, "little").hex()

            def __call__(self, url, method, params=None):
                if method == "state_getStorage":
                    key = (params or [None])[0]
                    for netuid, bits in miner_burned.items():
                        if key == snap.storage_key("SubtensorModule", "MinerBurned", netuid):
                            return "0x" + bits.to_bytes(16, "little").hex()
                return super().__call__(url, method, params)

        return Chain()


class TestSnapshotMinerBurned:
    def test_snapshot_records_bits_share_block_and_status(self, monkeypatch):
        from scripts import protocol_snapshot as snap
        fake = _MinerBurnedChain({1: 2446799859})
        monkeypatch.setattr(snap, "rpc", fake)
        snapshot = snap.build_snapshot("mock://rpc")
        one = next(s for s in snapshot["subnets"] if s["netuid"] == 1)
        rec = one["incentive_burn"]
        assert rec["bits"] == 2446799859
        assert rec["burn_share"] == pytest.approx(2446799859 / ONE_F32, abs=1e-4)
        assert rec["source_block_number"] == 100  # BLOCK_NUMBER of the fake chain
        assert rec["status"] == "measured"

    def test_missing_miner_burned_is_status_missing_not_zero(self, monkeypatch):
        from scripts import protocol_snapshot as snap
        fake = _MinerBurnedChain({1: 2446799859})  # netuid 2 has no MinerBurned key
        monkeypatch.setattr(snap, "rpc", fake)
        snapshot = snap.build_snapshot("mock://rpc")
        two = next(s for s in snapshot["subnets"] if s["netuid"] == 2)
        rec = two["incentive_burn"]
        assert rec["status"] == "missing"
        assert rec.get("burn_share") in (None, 0.0)
        if rec.get("burn_share") == 0.0:
            assert rec["status"] == "missing"

    def test_field_sources_mentions_miner_burned(self):
        from scripts import protocol_snapshot as snap
        sources = snap._field_sources()
        assert any("MinerBurned" in str(v) for v in sources.values())
        assert any("incentive_burn" in k for k in sources)

    def test_snapshot_script_declares_the_owner_incentive_diagnostic_separately(self):
        text = (ROOT / "scripts" / "protocol_snapshot.py").read_text()
        assert "owner_incentive_diagnostic" in text
        assert "MinerBurned" in text

    def test_summary_includes_a_miner_burned_count(self, monkeypatch):
        from scripts import protocol_snapshot as snap
        fake = _MinerBurnedChain({1: 2446799859})
        monkeypatch.setattr(snap, "rpc", fake)
        snapshot = snap.build_snapshot("mock://rpc")
        summary = snapshot["summary"]
        assert any("incentive_burn" in k for k in summary)


# ---------------------------------------------------------------------------
# Collector: MinerBurned + get_block_hash inside the existing gather round
# ---------------------------------------------------------------------------


BURN_BITS = 2446799859
BURN_HASH = "0x" + "cd" * 32
BURN_BLOCK = 9794193


class _BitsValue(dict):
    def __init__(self, bits):
        super().__init__(bits=bits)
        self.bits = bits
        self.value = {"bits": bits}


def _substrate_class():
    from tests.unit.test_protocol_collection import FakeSubstrate

    class BurnedSubstrate(FakeSubstrate):
        def __init__(self, *, bits=BURN_BITS, gate=False, **kwargs):
            super().__init__(**kwargs)
            self.bits = bits
            self.gate = gate
            self.block_hash_started = asyncio.Event()
            self.block_hash_calls = []
            self.block_number_calls = 0
            self.query_block_hashes = []

        async def get_block_number(self, block_hash=None):
            self.block_number_calls += 1
            return BURN_BLOCK

        async def get_block_hash(self, block_id=None):
            self.block_hash_calls.append(block_id)
            self.block_hash_started.set()
            return BURN_HASH

        async def query(self, module, storage_function, params, block_hash=None, **kw):
            self.query_block_hashes.append((storage_function, block_hash))
            if storage_function == "MinerBurned":
                self.storage_calls.append((module, storage_function, params))
                if block_hash != BURN_HASH:
                    raise AssertionError(
                        "MinerBurned read must be pinned at the block hash")
                if self.bits is None:
                    return None
                return _BitsValue(self.bits)
            return await super().query(module, storage_function, params)

        async def runtime_call(self, api, method, params=None):
            if self.gate and method == "get_flow_params":
                # if the block hash read is sequential AFTER the gather this
                # times out and gate_state disappears from the output
                await asyncio.wait_for(self.block_hash_started.wait(), timeout=2.0)
            return await super().runtime_call(api, method, params)

    return BurnedSubstrate


def _burned_sub(*, bits=BURN_BITS, gate=False):
    from tests.unit.test_protocol_collection import (
        FakeSub, _runtime_values, _storage_values)
    from tests.unit.test_protocol_collection import (
        SN1_WEIGHTS_V2, SN1_CREDIT_ROW, SN1_GATE_ROW, GATE_BAR_BITS,
        OTHER_CREDIT_ROW, OTHER_GATE_ROW, RAW_FLOW_PARAMS,
    )
    substrate = _substrate_class()(
        storage=_storage_values(), runtime=_runtime_values(), bits=bits, gate=gate)
    sub = FakeSub(substrate)
    # AsyncSubtensor exposes get_block_hash on the high-level object too.
    async def _get_block_hash(block=None):
        substrate.block_hash_calls.append(block)
        substrate.block_hash_started.set()
        return BURN_HASH
    sub.get_block_hash = _get_block_hash
    sub.block = BURN_BLOCK
    substrate.last_block_number = BURN_BLOCK
    substrate.last_block_hash = BURN_HASH
    return sub


def _collect(sub, netuid=1):
    from src.subnet_collector import handler as collector
    return asyncio.run(collector._collect_protocol_fields(sub, netuid))


class TestCollectorMinerBurned:
    def test_collector_returns_miner_burned_record_and_protocol_block_number(self):
        sub = _burned_sub()
        out = _collect(sub)
        rec = out["incentive_burn"]
        assert rec["bits"] == BURN_BITS
        assert rec["burn_share"] == pytest.approx(BURN_BITS / ONE_F32, abs=1e-4)
        assert rec["status"] == "measured"
        assert rec["source_block_number"] == BURN_BLOCK
        assert out["protocol_block_number"] == BURN_BLOCK

    def test_miner_burned_query_is_pinned_to_the_resolved_block_hash(self):
        sub = _burned_sub()
        _collect(sub)
        assert sub.substrate.block_hash_calls == [BURN_BLOCK]
        burn_calls = [bh for name, bh in sub.substrate.query_block_hashes
                      if name == "MinerBurned"]
        assert burn_calls and all(bh == BURN_HASH for bh in burn_calls)

    def test_miner_burned_read_is_in_the_existing_gather_round(self):
        sub = _burned_sub(gate=True)
        out = _collect(sub)
        # get_flow_params only returned because the block hash coroutine was
        # running concurrently inside the same gather round
        assert out.get("gate_state", {}).get("flow_gate_enabled") is False
        assert out["incentive_burn"]["status"] == "measured"

    def test_missing_miner_burned_value_is_status_missing(self):
        sub = _burned_sub(bits=None)
        out = _collect(sub)
        assert out["incentive_burn"]["status"] == "missing"

    def test_collector_does_not_compute_burn_from_owner_incentive(self):
        sub = _burned_sub()
        out = _collect(sub)
        # the metagraph incentive array is not consulted for the burn
        assert out["incentive_burn"]["burn_share"] == pytest.approx(
            BURN_BITS / ONE_F32, abs=1e-4)
        assert "owner_incentive_diagnostic" not in out or \
            out["incentive_burn"].get("burn_share") != 1.0


# ---------------------------------------------------------------------------
# Processor and Finalizer carry the same value and provenance
# ---------------------------------------------------------------------------


def _derived(**overrides):
    from tests.unit.test_protocol_collection import _build_derived
    return _build_derived(**overrides)


def _derived_metric(netuid=1):
    from tests.unit.test_protocol_collection import _derived_metric as dm
    return dm(netuid)


class TestProcessorFinalizerBurnWiring:
    def test_processor_derived_carries_miner_burned_value_and_provenance(self):
        rec = {"burn_share": 0.5696899861, "bits": 2446799859,
               "source_block_number": 9794193, "status": "measured"}
        out = _derived(incentive_burn=rec)
        data = out["data"]
        assert data["incentive_burn"]["burn_share"] == pytest.approx(0.5696899861)
        assert data["incentive_burn_source"] == "MinerBurned"
        assert data["incentive_burn_block"] == 9794193
        assert data["incentive_burn_status"] == "measured"

    def test_finalizer_ranking_row_carries_same_value_and_provenance(self):
        from src.finalizer import handler as finalizer
        m = _derived_metric(1)
        data = m["data"]
        data["incentive_burn"] = {
            "burn_share": 0.5696899861, "bits": 2446799859,
            "source_block_number": 9794193, "status": "measured"}
        data["incentive_burn_source"] = "MinerBurned"
        data["incentive_burn_block"] = 9794193
        data["incentive_burn_status"] = "measured"
        row = finalizer._generate_rankings({1: m})[0]
        assert row["incentive_burn"] == pytest.approx(0.5696899861)
        assert row["incentive_burn_source"] == "MinerBurned"
        assert row["incentive_burn_block"] == 9794193
        assert row["incentive_burn_status"] == "measured"

    def test_old_payload_without_provenance_still_generates_a_ranking(self):
        from src.finalizer import handler as finalizer
        row = finalizer._generate_rankings({1: _derived_metric(1)})[0]
        assert row["incentive_burn"] == pytest.approx(0.1)
        assert row["attractiveness_score"] >= 0.0

    def test_only_incentive_burn_changed_the_score_regression(self):
        from src.finalizer import handler as finalizer
        old = _derived_metric(1)
        new = copy.deepcopy(old)
        old["data"]["incentive_burn"] = {"burn_share": 1.0}  # old owner-I SN44
        new["data"]["incentive_burn"] = {"burn_share": 0.0}  # MinerBurned SN44
        old_row = finalizer._generate_rankings({1: old})[0]
        new_row = finalizer._generate_rankings({1: new})[0]
        assert old_row["attractiveness_score"] == 0.0  # burn 1.0 zeroes the score
        assert new_row["attractiveness_score"] > 0.0
        assert new_row["attractiveness_score"] != old_row["attractiveness_score"]
        # every other ranking component is byte-identical
        for key in old_row:
            if key in ("attractiveness_score", "incentive_burn"):
                continue
            assert new_row[key] == old_row[key], key

    def test_score_change_is_deliberate_direction_lowest_burn_higher_score(self):
        from src.finalizer import handler as finalizer
        old = _derived_metric(1)
        new = copy.deepcopy(old)
        old["data"]["incentive_burn"] = {"burn_share": 1.0}
        new["data"]["incentive_burn"] = {"burn_share": 0.0}
        old_row = finalizer._generate_rankings({1: old})[0]
        new_row = finalizer._generate_rankings({1: new})[0]
        assert new_row["attractiveness_score"] > old_row["attractiveness_score"]
        # no unrelated component changed
        assert new_row["net_tao_yield"] == old_row["net_tao_yield"]
        assert new_row["real_apy_percent"] == old_row["real_apy_percent"]

    def test_is_burning_is_not_a_score_input(self):
        import inspect
        score_params = inspect.signature(
            MetricsEngine.compute_attractiveness_score).parameters
        assert "is_burning" not in score_params

    def test_only_incentive_burn_input_changes_compute_attractiveness_score(self):
        base = dict(net_tao_yield=40.0, emission_share=0.02,
                    pool_depth_tao=30000.0, self_mining_risk=0.0)
        a = MetricsEngine.compute_attractiveness_score(
            incentive_burn=0.5696899861, **base)
        b = MetricsEngine.compute_attractiveness_score(
            incentive_burn=0.5696803235, **base)
        assert a != b
        assert a == pytest.approx(b * (1 - 0.5696899861) / (1 - 0.5696803235))
