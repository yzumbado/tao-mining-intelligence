"""Unit tests for chain storage value conversion.

The Bittensor runtime can return scale_info wrapper objects instead of plain
integers. int(wrapper) raises TypeError, which previously caused silent
snapshot loss across the pipeline.
"""

import pytest

from src.chain_values import decode_ema_tao_flow, to_int


class ScaleInfo:
    """Minimal stand-in for a substrate scale_info wrapper."""

    def __init__(self, value):
        self.value = value

    def __int__(self):
        raise TypeError("int() argument must be a string, not 'scale_info::6'")


class _FakeSubstrate:
    """Substrate double returning scale_info wrappers."""

    def __init__(self, values):
        self.values = values

    async def query(self, module, storage_function, params):
        return ScaleInfo(self.values[storage_function])


class _FakeSub:
    def __init__(self, values):
        self.substrate = _FakeSubstrate(values)

    async def get_subnet_price(self, netuid):
        return 0.005


class TestCollectorScaleInfoIntegration:
    def test_alpha_price_snapshot_uses_wrapped_values(self):
        import asyncio
        from unittest.mock import MagicMock, patch
        from src.subnet_collector import handler

        values = {
            "SubnetTAO": 20_239_487_220_442,
            "SubnetAlphaIn": 4_009_779_079_047_079,
            "SubnetAlphaOut": 1_000_000_000_000,
            "TaoWeight": 3_320_413_933_267_719_290,
        }
        # SubnetTAO is queried twice (netuid and root)
        storage = MagicMock()
        with patch.object(handler, "_storage", storage):
            asyncio.run(handler._collect_alpha_price(_FakeSub(values), 1, "2026-12-13"))

        storage.store_snapshot.assert_called_once()
        _path, data = storage.store_snapshot.call_args[0]
        assert data["data"]["alpha_tao_price"] == 0.005
        assert data["data"]["pool_tao_liquidity"] == 20239.487220442
        assert data["data"]["pool_alpha_liquidity"] == 4009779.079047079
        assert data["data"]["alpha_supply"] > 0
        assert data["data"]["root_proportion"] > 0

    def test_registration_cost_snapshot_uses_wrapped_values(self):
        import asyncio
        from unittest.mock import MagicMock, patch
        from src.subnet_collector import handler

        storage = MagicMock()
        with patch.object(handler, "_storage", storage):
            asyncio.run(
                handler._collect_registration_cost(
                    _FakeSub({"Burn": 500_000}), 1, "2026-12-13"
                )
            )

        storage.store_snapshot.assert_called_once()
        _path, data = storage.store_snapshot.call_args[0]
        assert data["data"]["registration_cost_rao"] == 500_000
        assert data["data"]["registration_cost_tao"] == 0.0005


class TestToInt:
    def test_plain_int_passes_through(self):
        assert to_int(42) == 42

    def test_numeric_string_converts(self):
        assert to_int("123456789") == 123456789

    def test_scale_info_wrapper_uses_value(self):
        assert to_int(ScaleInfo(20239487220442)) == 20239487220442

    def test_scale_info_wrapper_with_zero_value(self):
        assert to_int(ScaleInfo(0)) == 0

    def test_none_returns_default(self):
        assert to_int(None) == 0
        assert to_int(None, default=7) == 7

    def test_wrapper_with_none_value_returns_default(self):
        assert to_int(ScaleInfo(None), default=5) == 5

    def test_invalid_value_raises(self):
        with pytest.raises((TypeError, ValueError)):
            to_int("not-a-number")


class TestDecodeEmaTaoFlow:
    def test_unwraps_scale_info_and_converts_fixed_i128_to_tao(self):
        wrapped = ScaleInfo((8466530, {"bits": -(1 << 64)}))
        block, value = decode_ema_tao_flow(wrapped)
        assert block == 8466530
        assert value == pytest.approx(-1.0)

    def test_plain_tuple_positive_one(self):
        block, value = decode_ema_tao_flow((123, {"bits": 1 << 64}))
        assert block == 123
        assert value == pytest.approx(1.0)

    def test_missing_or_bad_value_is_zero(self):
        assert decode_ema_tao_flow(None) == (0, 0.0)
        assert decode_ema_tao_flow(42) == (0, 0.0)
