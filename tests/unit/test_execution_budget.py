"""Tests for daily invocation budgets and failure-closed behavior."""

import os
from unittest.mock import MagicMock, patch

import boto3
from moto import mock_aws

from src.execution_budget import (
    INVOCATION_LIMITS,
    acquire_invocation_budget,
    budget_exhausted,
)

_AWS_ENV = {
    "PIPELINE_ENV": "aws",
    "AWS_DEFAULT_REGION": "us-east-1",
    "AWS_REGION": "us-east-1",
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_SECURITY_TOKEN": "testing",
    "AWS_SESSION_TOKEN": "testing",
    "TABLE_NAME": "tao-pipeline-test",
    "BUCKET_NAME": "tao-intelligence-test",
}


def _create_table():
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    return dynamodb.create_table(
        TableName="tao-pipeline-test",
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _state_manager():
    from src import config as config_mod
    from src.config import get_config
    from src.state.state_manager import StateManager

    config_mod.reset_config()
    return StateManager(get_config())


class TestInvocationLimits:
    def test_all_components_have_positive_limits(self):
        assert set(INVOCATION_LIMITS) == {
            "collector", "processor", "discovery", "market_observer",
            "finalizer", "researcher", "strategizer", "snapshot_controller",
        }
        assert all(v > 0 for v in INVOCATION_LIMITS.values())
        assert INVOCATION_LIMITS["snapshot_controller"] == 26

    def test_budget_exhausted_response(self):
        assert budget_exhausted("collector") == {
            "status": "budget_exhausted", "component": "collector"
        }


class TestAcquireInvocationBudget:
    def test_local_mode_always_allows(self):
        assert acquire_invocation_budget("collector", None, is_aws=False) is True

    def test_unknown_component_fails_closed(self):
        assert acquire_invocation_budget("unknown", MagicMock(), is_aws=True) is False

    def test_guard_exception_fails_closed(self):
        sm = MagicMock()
        sm.try_acquire_invocation_budget.side_effect = RuntimeError("ddb down")
        assert acquire_invocation_budget("collector", sm, is_aws=True) is False

    def test_delegates_limit_to_state_manager(self):
        sm = MagicMock()
        sm.try_acquire_invocation_budget.return_value = True
        assert acquire_invocation_budget("collector", sm, is_aws=True) is True
        sm.try_acquire_invocation_budget.assert_called_once_with(
            "collector", INVOCATION_LIMITS["collector"]
        )


class TestStateManagerBudgetCounter:
    @mock_aws
    def test_allows_up_to_limit_then_blocks(self):
        with patch.dict(os.environ, _AWS_ENV):
            _create_table()
            sm = _state_manager()

            assert sm.try_acquire_invocation_budget("collector", 3) is True
            assert sm.try_acquire_invocation_budget("collector", 3) is True
            assert sm.try_acquire_invocation_budget("collector", 3) is True
            assert sm.try_acquire_invocation_budget("collector", 3) is False

    @mock_aws
    def test_components_have_independent_counters(self):
        with patch.dict(os.environ, _AWS_ENV):
            _create_table()
            sm = _state_manager()

            assert sm.try_acquire_invocation_budget("collector", 1) is True
            assert sm.try_acquire_invocation_budget("collector", 1) is False
            assert sm.try_acquire_invocation_budget("processor", 1) is True

    @mock_aws
    def test_counter_has_ttl(self):
        with patch.dict(os.environ, _AWS_ENV):
            _create_table()
            sm = _state_manager()
            sm.try_acquire_invocation_budget("finalizer", 2)

            from datetime import datetime, timezone
            date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            item = sm._table.get_item(
                Key={"PK": f"BUDGET#{date}", "SK": "finalizer"}
            )["Item"]
            assert int(item["invocations"]) == 1
            assert int(item["ttl"]) > int(datetime.now(timezone.utc).timestamp())
