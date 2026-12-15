"""Regression tests for retry and failure-cooldown guardrails."""

from unittest.mock import MagicMock, patch

from src.execution_budget import acquire_invocation_budget, budget_exhausted


class TestSchedulerRetryPolicies:
    def test_processor_schedule_has_zero_retries(self):
        import src.processor.handler as mod

        scheduler = MagicMock()
        mod._config = MagicMock(is_aws=True)
        mod.os.environ["SUBNET_COLLECTOR_ARN"] = "collector-arn"
        mod.os.environ["SCHEDULER_ROLE_ARN"] = "role-arn"
        with patch.object(mod.boto3, "client", return_value=scheduler):
            assert mod._schedule_next_collection(1, 360) is True

        kwargs = scheduler.create_schedule.call_args[1]
        assert kwargs["Target"]["RetryPolicy"] == {
            "MaximumEventAgeInSeconds": 3600,
            "MaximumRetryAttempts": 0,
        }

    def test_discovery_collector_schedule_has_zero_retries(self):
        import src.discovery as mod

        scheduler = MagicMock()
        mod._config = MagicMock()
        mod.os.environ["SUBNET_COLLECTOR_ARN"] = "collector-arn"
        mod.os.environ["SCHEDULER_ROLE_ARN"] = "role-arn"
        with patch.object(mod.boto3, "client", return_value=scheduler):
            assert mod._create_schedule(1) is True

        kwargs = scheduler.create_schedule.call_args[1]
        assert kwargs["Target"]["RetryPolicy"] == {
            "MaximumEventAgeInSeconds": 3600,
            "MaximumRetryAttempts": 0,
        }

    def test_discovery_research_schedule_has_zero_retries(self):
        import src.discovery as mod

        scheduler = MagicMock()
        mod._config = MagicMock()
        mod.os.environ["SCHEDULER_ROLE_ARN"] = "role-arn"
        with patch.object(mod.boto3, "client", return_value=scheduler):
            assert mod._create_research_schedule(1, "researcher-arn") is True

        kwargs = scheduler.create_schedule.call_args[1]
        assert kwargs["Target"]["RetryPolicy"] == {
            "MaximumEventAgeInSeconds": 3600,
            "MaximumRetryAttempts": 0,
        }


class TestCollectionAttemptCooldown:
    def test_fresh_attempt_prevents_stale(self):
        from datetime import datetime, timedelta, timezone
        from src.discovery import _is_stale

        now = datetime.now(timezone.utc)
        profile = {
            "collection_attempt_at": (now - timedelta(hours=2)).isoformat(),
            "processed_at": (now - timedelta(hours=48)).isoformat(),
        }
        assert _is_stale(profile, max_staleness_hours=26) is False

    def test_old_attempt_is_stale(self):
        from datetime import datetime, timedelta, timezone
        from src.discovery import _is_stale

        now = datetime.now(timezone.utc)
        profile = {
            "collection_attempt_at": (now - timedelta(hours=27)).isoformat(),
        }
        assert _is_stale(profile, max_staleness_hours=26) is True


class TestBudgetExhaustedResponse:
    def test_response_shape(self):
        assert budget_exhausted("collector") == {
            "status": "budget_exhausted", "component": "collector"
        }

    def test_guard_fails_closed_on_state_error(self):
        sm = MagicMock()
        sm.try_acquire_invocation_budget.side_effect = RuntimeError("boom")
        assert acquire_invocation_budget("collector", sm, is_aws=True) is False