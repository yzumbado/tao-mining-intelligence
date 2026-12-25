"""Offline tests for the DynamoDB RANKING|LATEST item-size guard (R4).

Spec: requirements.md R4.1-R4.5 / design.md 3.1-3.5.
AWS accounting: string=UTF-8 bytes, bool/null=1, number=ceil(digits/2)+1,
List/Map=3 bytes container ONCE + 1 byte per element + nested sizes.
"""

from __future__ import annotations

import copy
import json
import math
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.state import item_size as size_mod
from src.state.item_size import (
    DDB_MAX_ITEM_BYTES,
    RANKING_SOFT_LIMIT_BYTES,
    RankingItemTooLarge,
    prepare_ranking_item,
)


if hasattr(size_mod, "dynamodb_item_size"):
    dynamodb_item_size = size_mod.dynamodb_item_size
else:  # design 3.1 reference name
    dynamodb_item_size = size_mod.item_size


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
# Current-schema fixture (R2 fields incl owner_incentive): 361,574 B.
FIXTURE = FIXTURES / "ranking-item-representative-current.json"
SIZE_FIXTURE = FIXTURES / "ranking-item-representative-current-size.json"
# Explicitly pre-R2 fixture (330,902 B); do not quote as the current payload.
LEGACY_FIXTURE = FIXTURES / "ranking-item-representative.json"
LEGACY_SIZE_FIXTURE = FIXTURES / "ranking-item-representative-size.json"
DETAIL = "derived/rankings/2026-12-24.json"


PROTECTED = (
    "netuid", "attractiveness_score", "real_apy_percent",
    "alpha_apr_gross_percent", "net_tao_yield", "incentive_burn",
    "net_tao_flow_ema", "emission_trend", "pool_tao_liquidity",
    "earning_miners_count", "reward_model", "gini_coefficient",
    "competitive_density", "alpha_price", "root_proportion",
    "days_to_recoup", "thirty_day_projection", "registration_cost_tao",
    "self_mining_risk",
)


def _raw_fixture():
    return json.loads(FIXTURE.read_text())


def _fixture():
    """The fixture after the same float -> Decimal conversion as the writer."""
    from src.state.state_manager import _float_to_decimal
    return _float_to_decimal(_raw_fixture())


def _pad_to(item, target):
    out = copy.deepcopy(item)
    out["padding"] = ""
    n = target - dynamodb_item_size(out)
    assert n >= 0, (target, dynamodb_item_size(out))
    out["padding"] = "x" * n
    assert dynamodb_item_size(out) == target
    return out


def _minimal_row(netuid=1):
    return {
        "netuid": netuid, "attractiveness_score": 0.5,
        "real_apy_percent": 1.0, "alpha_apr_gross_percent": 2.0,
        "net_tao_yield": 1.0, "incentive_burn": 0.0,
        "net_tao_flow_ema": 0.0, "emission_trend": 0.0,
        "pool_tao_liquidity": 1000.0, "earning_miners_count": 1,
        "reward_model": "UNKNOWN", "gini_coefficient": 0.0,
        "competitive_density": 0.1, "alpha_price": 0.01,
        "root_proportion": 0.1, "days_to_recoup": 10.0,
        "thirty_day_projection": 10.0, "registration_cost_tao": 0.01,
        "self_mining_risk": 0.0,
    }


def _minimal_item():
    return {
        "PK": "RANKING", "SK": "LATEST",
        "date": "2026-12-24", "last_updated": "2026-12-24T00:00:00+00:00",
        "ranked_subnets": [_minimal_row()],
    }


# ---------------------------------------------------------------------------
# R4.1 AWS-accurate estimator: documented unit examples
# ---------------------------------------------------------------------------


class TestDynamoDBItemSize:
    @pytest.mark.parametrize("value,expected", [
        (0, 2), (1, 2), (9, 2), (10, 2), (99, 2),
        # Decimal(str(v)).normalize() strips trailing zeros: 100 -> 1E+2 is
        # ONE significant digit, so 100, 1000 and 10000 are 2 bytes each.
        (100, 2), (999, 3), (1000, 2), (1234, 3),
        (10000, 2), (12345, 4), (123456789, 6),
        (-1, 2), (-123, 3),
        (0.0, 2), (0.1, 2), (1.0, 2), (1.23, 3),
    ])
    def test_number_size_is_ceil_significant_digits_over_two_plus_one(
            self, value, expected):
        # wrap in a one-byte name to isolate the value size
        assert dynamodb_item_size({"n": value}) == 1 + expected

    def test_zero_counts_as_one_significant_digit(self):
        # revision 2 wrongly special-cased zero to 1 byte; correct is 2
        assert dynamodb_item_size({"n": 0}) == 3

    def test_string_is_utf8_bytes(self):
        assert dynamodb_item_size({"s": "abc"}) == 1 + 3
        assert dynamodb_item_size({"s": "é"}) == 1 + 2
        assert dynamodb_item_size({"é": "é"}) == 2 + 2

    def test_bool_and_null_are_one_byte(self):
        assert dynamodb_item_size({"b": True}) == 2
        assert dynamodb_item_size({"b": False}) == 2
        assert dynamodb_item_size({"b": None}) == 2
        # bool must not be treated as a number (which would be 1+2=3)
        assert dynamodb_item_size({"b": True}) != 3

    def test_map_and_list_add_three_bytes_once_not_per_element(self):
        # {"m": {"x": 1}}: name 1 + container 3 + (1 + number 2 + 1) = 8
        assert dynamodb_item_size({"m": {"x": 1}}) == 8
        # {"l": [1, 2]}: name 1 + container 3 + 2*(number2 + 1) = 10
        assert dynamodb_item_size({"l": [1, 2]}) == 10
        assert dynamodb_item_size({"l": []}) == 1 + 3
        assert dynamodb_item_size({"m": {}}) == 1 + 3

    def test_nested_size_includes_names_container_and_element_overhead(self):
        # {"m": {"x": [1]}}: inner list = 3 + (2 + 1) = 6;
        # dict = 3 + (1 + 6 + 1) = 11; top name + 1 = 12
        assert dynamodb_item_size({"m": {"x": [1]}}) == 12

    def test_top_level_map_counts_its_own_names(self):
        assert dynamodb_item_size({}) == 0
        assert dynamodb_item_size({"a": 1, "bb": 2}) == 1 + 2 + 2 + 2

    def test_numbers_are_measured_after_float_to_decimal_not_by_float_repr(self):
        from src.state.state_manager import _float_to_decimal
        item = _float_to_decimal({"x": 0.1, "y": 100.0})
        assert dynamodb_item_size(item) == dynamodb_item_size({"x": 0.1, "y": 100.0})
        assert dynamodb_item_size({"x": Decimal(str(0.1))}) == 1 + 2


# ---------------------------------------------------------------------------
# R4.5 exact committed fixture: 330,902 bytes
# ---------------------------------------------------------------------------


class TestRepresentativeFixture:
    def test_fixture_is_142_rows(self):
        item = _raw_fixture()
        assert len(item["ranked_subnets"]) == 142
        assert item["PK"] == "RANKING" and item["SK"] == "LATEST"

    def test_current_schema_fixture_has_the_r2_fields(self):
        rows = _raw_fixture()["ranked_subnets"]
        for field in ("net_tao_flow_ema", "incentive_burn_source",
                      "incentive_burn_block", "incentive_burn_status",
                      "owner_incentive"):
            assert all(field in row for row in rows), field
        assert all(row["incentive_burn_source"] == "MinerBurned" for row in rows)
        assert all(row["incentive_burn_status"] == "measured" for row in rows)
        assert all(row["incentive_burn_block"] == 9793581 for row in rows)

    def test_exact_current_fixture_size_is_361574_bytes(self):
        assert dynamodb_item_size(_raw_fixture()) == 361574

    def test_fixture_size_after_float_to_decimal_conversion_is_unchanged(self):
        assert dynamodb_item_size(_fixture()) == 361574

    def test_current_schema_base_without_owner_incentive_is_346238_bytes(self):
        base = _raw_fixture()
        for row in base["ranked_subnets"]:
            row.pop("owner_incentive")
        assert dynamodb_item_size(base) == 346238

    def test_current_schema_size_metadata_matches(self):
        meta = json.loads(SIZE_FIXTURE.read_text())
        assert meta["item_size_bytes"] == 361574
        assert meta["base_without_owner_incentive_bytes"] == 346238
        assert meta["pre_r2_fixture_bytes"] == 330902
        assert meta["rows"] == 142
        assert meta["headroom_to_soft"] == 7066
        assert meta["headroom_to_hard"] == 48026
        assert meta["base_headroom_to_soft"] == 22402

    def test_pre_r2_fixture_is_explicitly_legacy_330902_bytes(self):
        legacy = json.loads(LEGACY_FIXTURE.read_text())
        assert dynamodb_item_size(legacy) == 330902
        meta = json.loads(LEGACY_SIZE_FIXTURE.read_text())
        assert meta["item_size_bytes"] == 330902
        assert meta["rows"] == 142
        assert sum(meta["contributions_bytes"].values()) == 330902
        assert "net_tao_flow_ema" not in legacy["ranked_subnets"][0]
        assert "owner_incentive" not in legacy["ranked_subnets"][0]

    def test_headroom_to_soft_and_hard_limits_is_exact(self):
        assert DDB_MAX_ITEM_BYTES == 409600
        assert RANKING_SOFT_LIMIT_BYTES == 368640
        assert RANKING_SOFT_LIMIT_BYTES == DDB_MAX_ITEM_BYTES * 9 // 10
        assert DDB_MAX_ITEM_BYTES - 361574 == 48026
        assert RANKING_SOFT_LIMIT_BYTES - 361574 == 7066

    def test_fixture_is_below_soft_limit(self):
        assert dynamodb_item_size(_fixture()) <= RANKING_SOFT_LIMIT_BYTES

    def test_fixture_without_protocol_blobs_component_matches(self):
        # the fixture includes gate_state in every one of the 142 rows
        item = _raw_fixture()
        assert all(r.get("gate_state") for r in item["ranked_subnets"])
        gate_states = {json.dumps(r["gate_state"], sort_keys=True)
                       for r in item["ranked_subnets"]}
        assert len(gate_states) == 1  # so the gate_state hoist is applicable


# ---------------------------------------------------------------------------
# R4.2/R4.3 boundary and deep-copy semantics of prepare_ranking_item
# ---------------------------------------------------------------------------


class TestPrepareRankingItem:
    def test_untrimmed_write_adds_no_metadata_and_is_schema_unchanged(self):
        item = _pad_to(_fixture(), RANKING_SOFT_LIMIT_BYTES)
        before = json.dumps(item, sort_keys=True, default=str)
        out = prepare_ranking_item(item, DETAIL)
        assert dynamodb_item_size(out) == RANKING_SOFT_LIMIT_BYTES
        assert "ranking_size_bytes" not in out
        assert "ranking_trimmed_fields" not in out
        assert "ranking_detail" not in out
        assert out == item
        assert json.dumps(item, sort_keys=True, default=str) == before

    def test_soft_plus_one_is_trimmed_below_soft_with_metadata(self):
        item = _pad_to(_fixture(), RANKING_SOFT_LIMIT_BYTES + 1)
        out = prepare_ranking_item(item, DETAIL)
        assert dynamodb_item_size(out) <= RANKING_SOFT_LIMIT_BYTES
        assert out["ranking_size_bytes"] == dynamodb_item_size(out)
        assert out["ranking_detail"] == DETAIL
        assert out["ranking_trimmed_fields"] == ["gate_state_hoisted"]

    def test_metadata_is_only_added_when_a_trim_happened(self):
        out = prepare_ranking_item(_fixture(), DETAIL)
        assert out == _fixture()
        assert "ranking_trimmed_fields" not in out
        assert "ranking_size_bytes" not in out

    def test_hoist_equal_gate_state_one_copy_by_value_not_identity(self):
        item = _pad_to(_fixture(), RANKING_SOFT_LIMIT_BYTES + 1)
        expected = copy.deepcopy(item["ranked_subnets"][0]["gate_state"])
        out = prepare_ranking_item(item, DETAIL)
        assert out["gate_state_shared"] == expected
        assert all("gate_state" not in row for row in out["ranked_subnets"])
        # rows did not share identity before the hoist (json load made copies)
        assert item["ranked_subnets"][0]["gate_state"] is not (
            item["ranked_subnets"][1]["gate_state"])

    def test_hoist_skipped_when_any_row_differs_no_partial_hoist(self):
        item = _pad_to(_fixture(), RANKING_SOFT_LIMIT_BYTES + 1)
        item["ranked_subnets"][0]["gate_state"] = dict(
            item["ranked_subnets"][0]["gate_state"], flow_gate_enabled=True)
        out = prepare_ranking_item(item, DETAIL)
        assert "gate_state_shared" not in out
        assert all("gate_state" in row for row in out["ranked_subnets"])
        assert out["ranking_trimmed_fields"] == ["emission_gate_info"]

    def test_row_lacking_gate_state_can_drop_below_soft_without_any_trim(self):
        # gate_state is 716 bytes in the last fixture row. After the soft+1 pad
        # and popping it the item is 367,925 <= SOFT, so prepare must return the
        # untrimmed copy unchanged (no metadata, no partial hoist).
        item = _pad_to(_fixture(), RANKING_SOFT_LIMIT_BYTES + 1)
        item["ranked_subnets"][-1].pop("gate_state")
        assert dynamodb_item_size(item) == 367925
        out = prepare_ranking_item(item, DETAIL)
        assert dynamodb_item_size(out) <= RANKING_SOFT_LIMIT_BYTES
        assert out == item
        assert "ranking_trimmed_fields" not in out
        assert "ranking_size_bytes" not in out
        assert "gate_state_shared" not in out
        assert "gate_state" in out["ranked_subnets"][0]
        assert "gate_state" not in out["ranked_subnets"][-1]

    def test_hoist_skipped_when_a_row_lacks_gate_state(self):
        # pad enough that the item is still over soft after the 716-byte pop
        item = _pad_to(_fixture(), RANKING_SOFT_LIMIT_BYTES + 1000)
        item["ranked_subnets"][-1].pop("gate_state")
        assert dynamodb_item_size(item) > RANKING_SOFT_LIMIT_BYTES
        out = prepare_ranking_item(item, DETAIL)
        assert "gate_state_shared" not in out
        assert "gate_state" in out["ranked_subnets"][0]
        assert "gate_state" not in out["ranked_subnets"][-1]
        assert out["ranking_trimmed_fields"] == ["emission_gate_info"]

    def test_trim_ladder_order_stops_as_soon_as_size_is_under_soft(self):
        # pad enough that after hoist and emission_gate_info drop we reach soft
        item = _pad_to(_fixture(), 500000)
        out = prepare_ranking_item(item, DETAIL)
        assert out["ranking_trimmed_fields"] == [
            "gate_state_hoisted", "emission_gate_info"]
        assert dynamodb_item_size(out) <= RANKING_SOFT_LIMIT_BYTES
        # the fields after the stop are untouched
        assert "credited_flow" in out["ranked_subnets"][0]
        assert "emission_weights" in out["ranked_subnets"][0]

    def test_full_ladder_drops_fixed_order_and_never_drops_protected_fields(self):
        fixture = _fixture()
        assert "net_tao_flow_ema" in fixture["ranked_subnets"][0]
        item = _pad_to(fixture, 614606)
        out = prepare_ranking_item(item, DETAIL)
        assert out["ranking_trimmed_fields"] == [
            "gate_state_hoisted", "emission_gate_info", "credited_flow",
            "emission_weights", "concentration_risk"]
        for row in out["ranked_subnets"]:
            for field in PROTECTED:
                assert field in row, field
            assert "price_volatility_7d" in row
            assert "trend_direction" in row
            assert "price_trend_7d" in row
            assert "owner_incentive" in row

    def test_optional_diagnostics_are_dropped_in_the_fixed_order(self):
        # 635,000 leaves ~500 bytes for the fixed-point trim metadata after all
        # eight ladder steps. After seven steps the item is still over soft
        # (accounting for metadata), so the final price_trend_7d step is needed.
        item = _pad_to(_fixture(), 635000)
        out = prepare_ranking_item(item, DETAIL)
        order = ["gate_state_hoisted", "emission_gate_info", "credited_flow",
                 "emission_weights", "concentration_risk",
                 "price_volatility_7d", "trend_direction", "price_trend_7d"]
        assert out["ranking_trimmed_fields"] == order
        assert dynamodb_item_size(out) <= RANKING_SOFT_LIMIT_BYTES
        assert "self_mining_risk" in out["ranked_subnets"][0]

    def test_ranking_size_bytes_is_a_fixed_point_of_the_final_item(self):
        item = _pad_to(_fixture(), RANKING_SOFT_LIMIT_BYTES + 1)
        out = prepare_ranking_item(item, DETAIL)
        assert out["ranking_size_bytes"] == dynamodb_item_size(out)
        assert isinstance(out["ranking_size_bytes"], int)
        # re-measuring the returned item must keep the same size (fixed point)
        assert dynamodb_item_size(dict(out, x_pad="")) >= out["ranking_size_bytes"]

    def test_item_with_no_trimmable_fields_and_soft_plus_one_raises(self):
        item = _pad_to(_minimal_item(), RANKING_SOFT_LIMIT_BYTES + 1)
        with pytest.raises(RankingItemTooLarge):
            prepare_ranking_item(item, DETAIL)

    def test_oversize_protected_payload_raises_even_after_full_ladder(self):
        item = _minimal_item()
        item["ranked_subnets"][0]["reward_model"] = "x" * 400000
        with pytest.raises(RankingItemTooLarge):
            prepare_ranking_item(item, DETAIL)

    def test_prepare_does_not_mutate_its_input(self):
        item = _pad_to(_fixture(), RANKING_SOFT_LIMIT_BYTES + 1)
        before = json.dumps(item, sort_keys=True, default=str)
        out = prepare_ranking_item(item, DETAIL)
        assert json.dumps(item, sort_keys=True, default=str) == before
        assert out is not item
        assert out["ranked_subnets"][0] is not item["ranked_subnets"][0]

    def test_appending_rows_strictly_increases_item_size(self):
        base = _minimal_item()
        sizes = [dynamodb_item_size(base)]
        for i in range(1, 6):
            base = copy.deepcopy(base)
            base["ranked_subnets"].append(_minimal_row(i))
            sizes.append(dynamodb_item_size(base))
        assert all(b > a for a, b in zip(sizes, sizes[1:]))


# ---------------------------------------------------------------------------
# R4.3 one write choke point: StateManager.store_ranking deep-copies first
# ---------------------------------------------------------------------------


def _state_manager_with_mock_table():
    from src.state.state_manager import StateManager
    sm = object.__new__(StateManager)
    sm._table = MagicMock()
    return sm


def _captured_item(sm):
    call = sm._table.put_item.call_args
    if call is None:
        raise AssertionError("put_item was not called")
    if call.kwargs and "Item" in call.kwargs:
        return call.kwargs["Item"]
    return call.args[0]["Item"] if isinstance(call.args[0], dict) and "Item" in call.args[0] else call.args[0]


class TestStoreRankingGuard:
    def test_small_ranking_is_written_unchanged_without_new_metadata(self):
        sm = _state_manager_with_mock_table()
        rankings = [_minimal_row(1)]
        sm.store_ranking("2026-12-24", rankings)
        item = _captured_item(sm)
        assert "ranking_size_bytes" not in item
        assert "ranking_trimmed_fields" not in item
        assert item["PK"] == "RANKING" and item["SK"] == "LATEST"
        assert item["ranked_subnets"][0]["netuid"] == 1

    def test_store_ranking_trims_only_its_dynamodb_copy(self):
        sm = _state_manager_with_mock_table()
        rankings = copy.deepcopy(_raw_fixture()["ranked_subnets"])
        rankings[0]["padding"] = "x" * 100000
        s3_copy = json.dumps(rankings, sort_keys=True)
        before = copy.deepcopy(rankings)
        sm.store_ranking("2026-12-24", rankings)
        assert json.dumps(rankings, sort_keys=True) == s3_copy
        assert rankings == before
        item = _captured_item(sm)
        assert dynamodb_item_size(item) <= RANKING_SOFT_LIMIT_BYTES
        assert item["ranking_size_bytes"] == dynamodb_item_size(item)
        assert item["ranking_detail"] == DETAIL
        # The 100,000-byte pad lands in the gate_state hoist: equal gate_state is
        # lifted to one top-level copy, so the per-row key is gone.
        assert item["ranking_trimmed_fields"] == ["gate_state_hoisted"]
        assert item["gate_state_shared"] is not rankings[0]["gate_state"]
        assert all("gate_state" not in row for row in item["ranked_subnets"])
        assert rankings[0]["gate_state"] is not item["gate_state_shared"]
        from src.state.state_manager import _float_to_decimal
        assert item["gate_state_shared"] == _float_to_decimal(
            rankings[0]["gate_state"])
        assert item["ranked_subnets"][0] is not rankings[0]

    def test_refusal_raises_before_put_item(self):
        sm = _state_manager_with_mock_table()
        rankings = [_minimal_row(1)]
        rankings[0]["reward_model"] = "x" * 400000
        with pytest.raises(RankingItemTooLarge):
            sm.store_ranking("2026-12-24", rankings)
        sm._table.put_item.assert_not_called()

    def test_ranking_detail_matches_the_storage_layer_date_path(self):
        from src.storage.storage_layer import StorageLayer
        detail = StorageLayer.get_date_path(None, "derived/rankings", "2026-12-24")
        assert detail == DETAIL

    def test_generate_rankings_does_not_trim_or_add_guard_metadata(self):
        import inspect
        from src.finalizer import handler as finalizer
        source = inspect.getsource(finalizer._generate_rankings)
        assert "ranking_trimmed_fields" not in source
        assert "ranking_size_bytes" not in source
