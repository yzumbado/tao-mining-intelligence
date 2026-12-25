"""Offline tests for the v440-v602 protocol value decoders.

These tests are independent of the builder's implementation: every expectation
is derived from the on-chain type definitions (U64F64 / I64F64 with 64
fractional bits, I96F32 with 32 fractional bits, u64 parts of u64::MAX) and
from the documented [burn, recycle, owner, validator, miner] slot order.

No network, AWS or snapshot file is read here.
"""

from __future__ import annotations

import pytest

from src.chain_values import (
    EMISSION_WEIGHT_ONE,
    EMISSION_WEIGHT_SLOTS,
    decode_credited_flow,
    decode_ema_tao_flow,
    decode_emission_gate_info,
    decode_emission_weights,
    decode_emission_weights_v2,
    decode_flow_params,
    decode_i64f64,
    decode_i96f32,
    decode_u64f64,
    normalize_emission_weights,
)

ONE = 1 << 64
U128 = 1 << 128


class Wrapped:
    """Minimal stand-in for a scale_info wrapper exposing .value."""

    def __init__(self, value):
        self.value = value


def _twos(value: int) -> int:
    """Return the unsigned 128-bit two's-complement representation."""
    return value + U128 if value < 0 else value


# ---------------------------------------------------------------------------
# Fixed-point decoding
# ---------------------------------------------------------------------------


class TestU64F64:
    def test_whole_and_fractional_values(self):
        assert decode_u64f64(ONE) == 1.0
        assert decode_u64f64(ONE // 2) == 0.5
        assert decode_u64f64(0) == 0.0
        assert decode_u64f64(5 * ONE + ONE // 4) == pytest.approx(5.25)

    def test_high_bit_is_not_treated_as_a_sign_bit(self):
        # U64F64 is unsigned: 2**127 bits is 2**63, not a negative number.
        assert decode_u64f64(1 << 127) == pytest.approx(float(2 ** 63))

    def test_unwraps_scale_info_and_bits_dict(self):
        assert decode_u64f64(Wrapped(3 * ONE)) == 3.0
        assert decode_u64f64({"bits": 3 * ONE}) == 3.0

    def test_garbage_raises(self):
        with pytest.raises((TypeError, ValueError)):
            decode_u64f64("not-a-number")


class TestI64F64:
    def test_positive_value(self):
        assert decode_i64f64(ONE) == 1.0
        assert decode_i64f64(3 * ONE + ONE // 2) == 3.5

    def test_negative_one_uses_two_complement(self):
        assert decode_i64f64(_twos(-ONE)) == -1.0
        assert decode_i64f64(_twos(-3 * ONE - ONE // 2)) == -3.5

    def test_sign_boundary(self):
        # bits in [2**127, 2**128) are negative: -2**127 bits = -2**63.
        assert decode_i64f64(1 << 127) == pytest.approx(float(-(2 ** 63)))

    def test_wrapper_is_unwrapped(self):
        assert decode_i64f64(Wrapped(_twos(-ONE))) == -1.0


class TestI96F32:
    def test_snapshot_credited_flow_bits_decode_to_negative_rao(self):
        # Real 2026-12-24 block 9793581 SN1 value.
        bits = -410252598760057499736
        assert decode_i96f32(bits) == pytest.approx(-95519376629.9769, rel=1e-12)
        assert decode_i96f32(_twos(bits)) == pytest.approx(-95519376629.9769, rel=1e-12)

    def test_positive_and_negative_small_values(self):
        assert decode_i96f32(5 << 32) == 5.0
        assert decode_i96f32(_twos(-7 << 32)) == -7.0

    def test_sign_boundary(self):
        assert decode_i96f32(1 << 127) == pytest.approx(float(-(2 ** 95)))

    def test_wrapper_is_unwrapped(self):
        assert decode_i96f32(Wrapped(2 << 32)) == 2.0


class TestDecodeEmaTaoFlow:
    def test_unwraps_scale_info_and_decodes_i64f64(self):
        wrapped = Wrapped((8466530, {"bits": _twos(-ONE)}))
        assert decode_ema_tao_flow(wrapped) == (8466530, -1.0)

    def test_positive_plain_tuple(self):
        assert decode_ema_tao_flow((123, {"bits": ONE})) == (123, 1.0)

    def test_malformed_or_missing_is_zero(self):
        assert decode_ema_tao_flow(None) == (0, 0.0)
        assert decode_ema_tao_flow(42) == (0, 0.0)
        assert decode_ema_tao_flow((123,)) == (0, 0.0)


# ---------------------------------------------------------------------------
# Emission weights
# ---------------------------------------------------------------------------


class TestEmissionWeightNormalization:
    def test_slot_order_is_burn_recycle_owner_validator_miner(self):
        assert EMISSION_WEIGHT_SLOTS == ("burn", "recycle", "owner", "validator", "miner")
        only_validator = normalize_emission_weights(
            [0, 0, 0, EMISSION_WEIGHT_ONE, 0])
        assert only_validator["validator"] == 1.0
        assert only_validator["burn"] == 0.0
        assert only_validator["miner"] == 0.0

    def test_each_part_maps_to_its_named_slot(self):
        parts = [1, 2, 3, 4, 5]
        shares = normalize_emission_weights(parts)
        for slot, part in zip(EMISSION_WEIGHT_SLOTS, parts):
            assert shares[slot] == pytest.approx(part / EMISSION_WEIGHT_ONE)

    def test_denominator_is_u64_max_not_the_sum_of_the_five_slots(self):
        quarter = EMISSION_WEIGHT_ONE // 4
        shares = normalize_emission_weights([0, 0, 0, quarter, quarter])
        # If the five parts were renormalised the two slots would be 0.5 each.
        assert shares["validator"] == pytest.approx(0.25, abs=1e-12)
        assert shares["miner"] == pytest.approx(0.25, abs=1e-12)
        assert sum(shares.values()) == pytest.approx(0.5, abs=1e-12)

    def test_wrong_length_is_rejected(self):
        with pytest.raises(ValueError):
            normalize_emission_weights([1, 2, 3, 4])
        with pytest.raises(ValueError):
            normalize_emission_weights([1, 2, 3, 4, 5, 6])


class TestDecodeEmissionWeights:
    def test_plain_parts_list(self):
        parts = [0, 0, 100, 200, 300]
        out = decode_emission_weights(parts)
        assert out["parts"] == parts
        assert out["shares"]["owner"] == pytest.approx(100 / EMISSION_WEIGHT_ONE)
        assert out["sum"] == pytest.approx((600) / EMISSION_WEIGHT_ONE)

    def test_scale_info_wrapper_and_weights_dict(self):
        parts = [0, 0, 1, 2, 3]
        assert decode_emission_weights(Wrapped(parts))["parts"] == parts
        assert decode_emission_weights({"weights": parts})["parts"] == parts

    def test_absent_and_malformed_return_none(self):
        assert decode_emission_weights(None) is None
        assert decode_emission_weights([1, 2, 3]) is None
        assert decode_emission_weights(object()) is None


class TestDecodeEmissionWeightsV2:
    def _info(self, parts, baseline, root_share, gamma=(), lease=False):
        return {
            "netuid": 1,
            "weights": list(parts),
            "root_baseline_share": baseline,
            "root_share": root_share,
            "created_via_lease": lease,
            "gamma_shares": list(gamma),
        }

    def test_root_carve_out_and_gamma_arithmetic(self):
        burn = int(0.05 * EMISSION_WEIGHT_ONE)
        recycle = int(0.05 * EMISSION_WEIGHT_ONE)
        owner = int(0.10 * EMISSION_WEIGHT_ONE)
        validator = int(0.40 * EMISSION_WEIGHT_ONE)
        miner = int(0.30 * EMISSION_WEIGHT_ONE)
        gamma_parts = int(0.10 * EMISSION_WEIGHT_ONE)
        baseline = int(0.05 * EMISSION_WEIGHT_ONE)
        info = self._info(
            [burn, recycle, owner, validator, miner],
            baseline,
            baseline,
            gamma=[(51, gamma_parts)],
            lease=True,
        )

        out = decode_emission_weights_v2(info)

        assert out["parts"] == [burn, recycle, owner, validator, miner]
        assert out["root_baseline_share"] == pytest.approx(0.05, abs=1e-12)
        assert out["root_share"] == pytest.approx(0.05, abs=1e-12)
        assert out["validator_alpha_share"] == pytest.approx(0.35, abs=1e-12)
        assert out["validator_alpha_share_of_slot"] == pytest.approx(0.875, abs=1e-12)
        assert out["gamma_shares"] == [
            {"netuid": 51, "share": pytest.approx(0.10, abs=1e-12)}
        ]
        assert out["gamma_share"] == pytest.approx(0.10, abs=1e-12)
        assert out["created_via_lease"] is True
        assert out["actual_shares"]["root"] == pytest.approx(0.05, abs=1e-12)
        assert out["actual_shares"]["validator"] == pytest.approx(0.35, abs=1e-12)
        assert out["actual_shares"]["gamma"] == pytest.approx(0.10, abs=1e-12)
        assert sum(out["actual_shares"].values()) == pytest.approx(1.0, abs=1e-9)
        assert out["is_default"] is False

    def test_root_share_capped_by_validator_slot_gives_zero_alpha_share(self):
        parts = [0, 0, 0, 1000, 500]
        out = decode_emission_weights_v2(self._info(parts, 4000, 1000))
        assert out["validator_alpha_share"] == 0.0
        assert out["validator_alpha_share_of_slot"] == 0.0
        assert out["actual_shares"]["validator"] == 0.0
        assert out["actual_shares"]["root"] == pytest.approx(1000 / EMISSION_WEIGHT_ONE)

    def test_zero_validator_slot_does_not_divide_by_zero(self):
        out = decode_emission_weights_v2(self._info([0, 0, 10, 0, 10], 0, 0))
        assert out["validator_alpha_share"] == 0.0
        assert out["validator_alpha_share_of_slot"] == 0.0

    def test_default_vector_is_detected(self):
        # Canonical SN1 vector observed on chain.
        parts = [0, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]
        out = decode_emission_weights_v2(
            self._info(parts, 1026471572854013951, 1026471572854013951))
        assert out["is_default"] is True

    def test_gamma_shares_make_a_default_vector_non_default(self):
        parts = [0, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]
        out = decode_emission_weights_v2(
            self._info(parts, 1026471572854013951, 1026471572854013951,
                       gamma=[(51, 1)]))
        assert out["is_default"] is False

    def test_nonzero_burn_makes_vector_non_default(self):
        parts = [1, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]
        out = decode_emission_weights_v2(self._info(parts, 0, 0))
        assert out["is_default"] is False

    def test_missing_or_non_dict_is_none(self):
        assert decode_emission_weights_v2(None) is None
        assert decode_emission_weights_v2([]) is None
        assert decode_emission_weights_v2({"netuid": 1}) is None


# ---------------------------------------------------------------------------
# Credited flow and emission gate info
# ---------------------------------------------------------------------------


class TestDecodeCreditedFlow:
    def test_snapshot_like_row_units_and_relationship(self):
        row = (1, -17737902058, 1434814955105005153143636409368,
               -410252598760057499736, 49)
        out = decode_credited_flow(row)

        assert out["netuid"] == 1
        assert out["flow_net_rao"] == -17737902058
        assert out["flow_net_tao"] == pytest.approx(-17.737902058)
        assert out["unmatured_bits"] == 1434814955105005153143636409368
        assert out["unmatured_rao"] == pytest.approx(77781474571.9769)
        assert out["credited_flow_bits"] == -410252598760057499736
        assert out["credited_flow_rao"] == pytest.approx(-95519376629.9769)
        assert out["credited_flow_tao"] == pytest.approx(-95.5193766299769)
        assert out["flow_rank"] == 49
        assert out["flow_net_rao"] - out["unmatured_rao"] == pytest.approx(
            out["credited_flow_rao"], rel=1e-9)

    def test_positive_row_and_unsigned_two_complement_negative(self):
        n = 1_000_000_000
        u_bits = 2_000_000_000 * ONE
        r_bits = _twos(-1_000_000_000 << 32)
        out = decode_credited_flow((7, n, u_bits, r_bits, 1))
        assert out["flow_net_tao"] == 1.0
        assert out["unmatured_rao"] == pytest.approx(2_000_000_000)
        assert out["credited_flow_tao"] == pytest.approx(-1.0)
        assert out["flow_rank"] == 1

    def test_wrapper_value_is_unwrapped(self):
        row = Wrapped((2, 1, ONE, 0, 0))
        assert decode_credited_flow(row)["netuid"] == 2

    def test_malformed_tuple_returns_none(self):
        assert decode_credited_flow(None) is None
        assert decode_credited_flow((1, 2, 3)) is None

    def test_malformed_dict_row_returns_none_instead_of_raising_keyerror(self):
        # A dict is a plausible decoded shape if a future SDK names the tuple
        # fields. Malformed rows must consistently return None.
        assert decode_credited_flow({"netuid": 1}) is None
        assert decode_credited_flow(("bad", 0, 0, 0, 0)) is None
        assert decode_credited_flow((1, 0, 0, 0, "bad")) is None


class TestDecodeEmissionGateInfo:
    def _raw(self):
        return {
            "netuid": 7,
            "raw_price": 3 * (1 << 63),          # 1.5 TAO/alpha
            "unmatured_u": 12345 * ONE,
            "initial_funding_u": 6789 * ONE,
            "effective_price": 3 * (1 << 62),     # 0.75
            "price_gate_mult": ONE // 2,           # 0.5
            "flow_rank": 7,
            "flow_gate_mult": ONE,                 # 1.0
            "final_weight": ONE // 100,            # 0.01
        }

    def test_all_fields_are_mapped_to_the_right_units(self):
        out = decode_emission_gate_info(self._raw())

        assert out["netuid"] == 7
        assert out["raw_price"] == pytest.approx(1.5)
        assert out["unmatured_u_rao"] == pytest.approx(12345)
        assert out["initial_funding_u_rao"] == pytest.approx(6789)
        assert out["effective_price"] == pytest.approx(0.75)
        assert out["price_gate_mult"] == pytest.approx(0.5)
        assert out["flow_rank"] == 7
        assert out["flow_gate_mult"] == pytest.approx(1.0)
        assert out["final_weight"] == pytest.approx(0.01)

    def test_raw_bits_are_exactly_the_inputs(self):
        raw = self._raw()
        out = decode_emission_gate_info(raw)
        assert out["raw_bits"]["raw_price"] == raw["raw_price"]
        assert out["raw_bits"]["unmatured_u"] == raw["unmatured_u"]
        assert out["raw_bits"]["initial_funding_u"] == raw["initial_funding_u"]
        assert out["raw_bits"]["effective_price"] == raw["effective_price"]
        assert out["raw_bits"]["price_gate_mult"] == raw["price_gate_mult"]
        assert out["raw_bits"]["flow_gate_mult"] == raw["flow_gate_mult"]
        assert out["raw_bits"]["final_weight"] == raw["final_weight"]

    def test_missing_or_non_dict_is_none(self):
        assert decode_emission_gate_info(None) is None
        assert decode_emission_gate_info({}) is None
        assert decode_emission_gate_info([]) is None

    def test_zero_values_default_cleanly(self):
        out = decode_emission_gate_info({"netuid": 1})
        assert out["flow_rank"] == 0
        assert out["final_weight"] == 0.0


class TestDecodeFlowParams:
    def _raw(self):
        return {
            "start_block": 9750434,
            "price_gate_enabled": True,
            "flow_gate_enabled": False,
            "price_maturity_lambda": ONE,
            "decay_rate": 432000,
            "maturity_rate": 216000,
            "bar_rank": 48,
            "bar_quantile": 13835058055282163712,   # 0.75
            "gate_exponent": 3 * ONE,
            "temperature": 50 * ONE,
            "burn_bonus_bps": 0,
            "flow_lock_bonus_bps": 0,
            "short_min_hold": 50400,
            "cover_cap_bps": 10000,
            "pending_cover_bps": 10000,
        }

    def test_friendly_names_and_units(self):
        out = decode_flow_params(self._raw())

        assert out["flow_gate_enabled"] is False
        assert out["price_gate_enabled"] is True
        assert out["flow_price_maturity_lambda"] == pytest.approx(1.0)
        assert out["flow_gate_temperature"] == pytest.approx(50.0)
        assert out["emission_bar_rank"] == 48
        assert out["emission_bar_quantile"] == pytest.approx(0.75)
        assert out["emission_gate_exponent"] == pytest.approx(3.0)
        assert out["flow_decay_rate"] == 432000
        assert out["flow_maturity_rate"] == 216000
        assert out["flow_start_block"] == 9750434
        assert out["flow_short_min_hold"] == 50400
        assert out["flow_cover_cap_bps"] == 10000
        assert out["flow_pending_cover_bps"] == 10000

    def test_raw_bits_are_preserved(self):
        out = decode_flow_params(self._raw())
        assert out["raw_bits"]["flow_gate_temperature"] == 50 * ONE
        assert out["raw_bits"]["emission_bar_quantile"] == 13835058055282163712
        assert out["raw_bits"]["emission_gate_exponent"] == 3 * ONE
        assert out["raw_bits"]["flow_price_maturity_lambda"] == ONE

    def test_start_block_none_is_kept_as_none(self):
        raw = self._raw()
        raw["start_block"] = None
        assert decode_flow_params(raw)["flow_start_block"] is None

    def test_non_dict_returns_none(self):
        assert decode_flow_params(None) is None
        assert decode_flow_params([]) is None
