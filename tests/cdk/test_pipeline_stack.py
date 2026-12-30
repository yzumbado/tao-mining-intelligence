"""CDK assertion tests for the TAO Pipeline Stack.

Validates infrastructure configuration matches requirements:
- Lambda timeout/memory/container config (Req 13.1-13.6)
- EventBridge schedule expression
- SQS DLQ config, visibility timeout
- DynamoDB PITR enabled
- S3 BlockPublicAccess on both buckets
- CloudFront distribution exists
- No Lambda env var contains secrets (Req 38.4)
"""


import aws_cdk as cdk
from aws_cdk.assertions import Template, Match

from stacks.pipeline_stack import TaoPipelineStack


def _get_template() -> Template:
    """Synthesize the stack and return the CloudFormation template."""
    app = cdk.App()
    stack = TaoPipelineStack(app, "TestStack", env=cdk.Environment(
        account="123456789012", region="us-east-1"))
    return Template.from_stack(stack)


class TestLambdaConfiguration:
    """Assert Lambda functions are configured correctly."""

    def test_discovery_lambda_exists(self):
        template = _get_template()
        template.has_resource_properties("AWS::Lambda::Function", {
            "FunctionName": "tao-discovery",
            "Timeout": 60,
            "MemorySize": 256,
        })

    def test_subnet_collector_timeout_30_seconds(self):
        template = _get_template()
        template.has_resource_properties("AWS::Lambda::Function", {
            "FunctionName": "tao-subnet-collector",
            "Timeout": 30,
            "MemorySize": 1024,
        })

    def test_subnet_collector_reserved_concurrency(self):
        template = _get_template()
        template.has_resource_properties("AWS::Lambda::Function", {
            "FunctionName": "tao-subnet-collector",
            "ReservedConcurrentExecutions": 10,
        })

    def test_processor_timeout_15_seconds(self):
        template = _get_template()
        template.has_resource_properties("AWS::Lambda::Function", {
            "FunctionName": "tao-processor",
            "Timeout": 15,
            "MemorySize": 512,
        })

    def test_finalizer_timeout_2_minutes(self):
        template = _get_template()
        template.has_resource_properties("AWS::Lambda::Function", {
            "FunctionName": "tao-finalizer",
            "Timeout": 120,
            "MemorySize": 512,
        })

    def test_async_lambda_retries_disabled(self):
        """Every scheduled Lambda must not retry asynchronous invocations."""
        template = _get_template()
        configs = template.find_resources("AWS::Lambda::EventInvokeConfig")
        assert len(configs) == 8
        for resource in configs.values():
            assert resource["Properties"]["MaximumRetryAttempts"] == 0

    def test_no_lambda_env_contains_secrets(self):
        """No Lambda environment variable key contains KEY, SECRET, PASSWORD, TOKEN."""
        template = _get_template()
        resources = template.find_resources("AWS::Lambda::Function")
        forbidden = {"KEY", "SECRET", "PASSWORD", "TOKEN"}

        for _logical_id, resource in resources.items():
            env_vars = (resource.get("Properties", {})
                        .get("Environment", {})
                        .get("Variables", {}))
            for key, value in env_vars.items():
                # Key names should not contain secret indicators
                # (COINGECKO_API_KEY_PARAM is a parameter NAME, not a value)
                if key == "COINGECKO_API_KEY_PARAM":
                    continue
                for f in forbidden:
                    assert f not in key.upper() or "PARAM" in key.upper(), \
                        f"Lambda env var '{key}' may contain a secret"
                # Values should not be hardcoded secrets
                if isinstance(value, str):
                    assert not value.startswith("sk-"), \
                        f"Lambda env var '{key}' contains what looks like a secret"


class TestEventBridge:
    """Assert EventBridge schedule configuration."""

    def test_hourly_discovery_schedule(self):
        template = _get_template()
        template.has_resource_properties("AWS::Events::Rule", {
            "ScheduleExpression": "rate(1 hour)",
        })


class TestSQS:
    """Assert SQS queue configuration."""

    def test_process_queue_visibility_timeout(self):
        template = _get_template()
        template.has_resource_properties("AWS::SQS::Queue", {
            "QueueName": "tao-process-subnet",
            "VisibilityTimeout": 900,
        })

    def test_dlq_retention_14_days(self):
        template = _get_template()
        template.has_resource_properties("AWS::SQS::Queue", {
            "QueueName": "tao-process-subnet-dlq",
            "MessageRetentionPeriod": 1209600,
        })


class TestDynamoDB:
    """Assert DynamoDB table configuration."""

    def test_pitr_enabled(self):
        template = _get_template()
        template.has_resource_properties("AWS::DynamoDB::Table", {
            "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
        })

    def test_on_demand_billing(self):
        template = _get_template()
        template.has_resource_properties("AWS::DynamoDB::Table", {
            "BillingMode": "PAY_PER_REQUEST",
        })

    def test_ttl_enabled_for_budget_counters(self):
        template = _get_template()
        template.has_resource_properties("AWS::DynamoDB::Table", {
            "TimeToLiveSpecification": {
                "AttributeName": "ttl",
                "Enabled": True,
            },
        })


class TestS3:
    """Assert S3 bucket configuration."""

    def test_data_bucket_blocks_public_access(self):
        template = _get_template()
        template.has_resource_properties("AWS::S3::Bucket", {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
        })

    def test_raw_data_expires_after_90_days(self):
        template = _get_template()
        buckets = template.find_resources("AWS::S3::Bucket")
        data_bucket = next(
            b for b in buckets.values()
            if b["Properties"].get("BucketName") == "tao-intelligence-123456789012"
        )
        rules = data_bucket["Properties"]["LifecycleConfiguration"]["Rules"]
        raw_rule = next(r for r in rules if r["Id"] == "compress-old-raw")
        assert raw_rule["ExpirationInDays"] == 90
        assert raw_rule["Transitions"][0]["TransitionInDays"] == 30

    def test_derived_metrics_expire_after_180_days(self):
        template = _get_template()
        buckets = template.find_resources("AWS::S3::Bucket")
        data_bucket = next(
            b for b in buckets.values()
            if b["Properties"].get("BucketName") == "tao-intelligence-123456789012"
        )
        rules = data_bucket["Properties"]["LifecycleConfiguration"]["Rules"]
        derived_rule = next(r for r in rules if r["Id"] == "expire-derived-metrics")
        assert derived_rule["ExpirationInDays"] == 180


class TestCostGuardrails:
    """Assert cost alerts and execution guardrails are present."""

    FUNCTION_TO_COMPONENT = {
        "tao-subnet-collector": "collector",
        "tao-processor": "processor",
        "tao-discovery": "discovery",
        "tao-market-observer": "market_observer",
        "tao-finalizer": "finalizer",
        "tao-researcher": "researcher",
        "tao-strategizer": "strategizer",
        "tao-snapshot-controller": "snapshot_controller",
    }

    def test_worst_case_lambda_usage_stays_within_free_tier(self):
        """Worst case = every allowed invocation runs to its timeout, all month.

        Computed from the synthesized template, not from documentation, so a
        timeout, memory or cap change cannot silently break the guarantee.
        Uses a 31-day month and requires 5% headroom under 400,000 GB-s.
        """
        from src.execution_budget import INVOCATION_LIMITS

        template = _get_template()
        total = 0.0
        seen = set()
        for resource in template.find_resources("AWS::Lambda::Function").values():
            props = resource["Properties"]
            component = self.FUNCTION_TO_COMPONENT[props["FunctionName"]]
            seen.add(component)
            total += (
                INVOCATION_LIMITS[component]
                * props["Timeout"]
                * props["MemorySize"] / 1024
                * 31
            )
        assert seen == set(INVOCATION_LIMITS), "every budgeted component must exist"
        assert total == 375_720, f"worst case {total:,.0f} GB-s != 375,720 GB-s"
        assert total <= 380_000, f"worst case {total:,.0f} GB-s exceeds safe ceiling"

    def test_every_lambda_has_an_invocation_budget(self):
        from src.execution_budget import INVOCATION_LIMITS

        template = _get_template()
        names = {
            r["Properties"]["FunctionName"]
            for r in template.find_resources("AWS::Lambda::Function").values()
        }
        assert names == set(self.FUNCTION_TO_COMPONENT)
        assert set(self.FUNCTION_TO_COMPONENT.values()) == set(INVOCATION_LIMITS)

    def test_budget_has_email_notifications(self):
        template = _get_template()
        budgets = template.find_resources("AWS::Budgets::Budget")
        budget = next(iter(budgets.values()))
        notifications = budget["Properties"]["NotificationsWithSubscribers"]
        assert len(notifications) == 2
        kinds = {
            n["Notification"]["NotificationType"] for n in notifications
        }
        assert kinds == {"ACTUAL", "FORECASTED"}

    def test_alarm_count_stays_within_free_tier(self):
        template = _get_template()
        template.resource_count_is("AWS::CloudWatch::Alarm", 10)

    def test_pipeline_resources_are_tagged(self):
        template = _get_template()
        resources = template.find_resources("AWS::Lambda::Function")
        for resource in resources.values():
            tags = {t["Key"]: t["Value"] for t in resource["Properties"]["Tags"]}
            assert tags["Project"] == "TaoMiningIntelligence"

    def test_no_cdk_managed_anomaly_monitor(self):
        """AWS allows one dimensional monitor per account and the account
        already has one. Creating another fails and rolls back the deploy."""
        template = _get_template()
        template.resource_count_is("AWS::CE::AnomalyMonitor", 0)
        template.resource_count_is("AWS::CE::AnomalySubscription", 0)


class TestAlarmEffectiveness:
    """Alarms must be able to fire at the volume the function actually runs."""

    def _alarms(self):
        return _get_template().find_resources("AWS::CloudWatch::Alarm")

    def _by_name(self, name):
        for r in self._alarms().values():
            if r["Properties"].get("AlarmName") == name:
                return r["Properties"]
        raise AssertionError(f"alarm {name} not found")

    def test_finalizer_error_alarm_can_fire_at_two_runs_a_day(self):
        props = self._by_name("tao-finalizer-errors")
        assert props["Threshold"] == 1

    def test_discovery_error_alarm_can_fire_at_one_run_an_hour(self):
        props = self._by_name("tao-discovery-errors")
        assert props["Threshold"] == 1

    def test_high_volume_error_alarms_keep_the_burst_threshold(self):
        assert self._by_name("tao-collector-errors")["Threshold"] == 5
        assert self._by_name("tao-processor-errors")["Threshold"] == 5

    def test_conformance_findings_alarm_notifies(self):
        props = self._by_name("tao-conformance-findings")
        assert props["MetricName"] == "ConformanceFindings"
        assert props["Namespace"] == "TaoPipeline"
        assert props["Threshold"] == 1
        assert props["AlarmActions"], "conformance alarm must notify the SNS topic"

    def test_redundant_finalizer_duration_alarm_removed(self):
        names = {r["Properties"].get("AlarmName") for r in self._alarms().values()}
        assert "tao-finalizer-duration-high" not in names

    def test_finalizer_can_publish_custom_metrics(self):
        template = _get_template()
        policies = template.find_resources("AWS::IAM::Policy")
        found = False
        for res in policies.values():
            for stmt in res["Properties"]["PolicyDocument"]["Statement"]:
                actions = stmt["Action"]
                actions = actions if isinstance(actions, list) else [actions]
                roles = res["Properties"].get("Roles", [])
                if ("cloudwatch:PutMetricData" in actions
                        and any("FinalizerLambdaServiceRole" in str(r) for r in roles)):
                    found = True
                    assert stmt["Condition"]["StringEquals"]["cloudwatch:namespace"] == "TaoPipeline"
        assert found, "Finalizer role needs namespace-scoped PutMetricData"


class TestCloudFront:
    """Assert CloudFront distribution exists."""

    def test_distribution_exists(self):
        template = _get_template()
        template.resource_count_is("AWS::CloudFront::Distribution", 1)
