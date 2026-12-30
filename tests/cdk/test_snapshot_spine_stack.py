"""CDK assertion tests for the Snapshot Spine v1 infrastructure changes."""

from __future__ import annotations

import json
import re

import aws_cdk as cdk
from aws_cdk.assertions import Template

from stacks.pipeline_stack import TaoPipelineStack


def _template() -> Template:
    app = cdk.App()
    stack = TaoPipelineStack(app, "TestStack", env=cdk.Environment(
        account="123456789012", region="us-east-1"))
    return Template.from_stack(stack)


def _logical_by_type_and_name(template, resource_type, key, value):
    out = {}
    for logical_id, resource in template.find_resources(resource_type).items():
        if resource.get("Properties", {}).get(key) == value:
            out[logical_id] = resource
    return out


def _flatten_text(value) -> str:
    return json.dumps(value, sort_keys=True)


def _statements_for(template, role_match: str):
    policies = template.find_resources("AWS::IAM::Policy")
    roles = template.find_resources("AWS::IAM::Role")
    matching_roles = {rid for rid in roles if role_match.lower() in rid.lower()}
    for policy in policies.values():
        refs = policy.get("Properties", {}).get("Roles", [])
        ref_names = set()
        for ref in refs:
            if isinstance(ref, dict) and "Ref" in ref:
                ref_names.add(ref["Ref"])
        if ref_names & matching_roles:
            for statement in policy["Properties"]["PolicyDocument"].get("Statement", []):
                yield statement
    # Inline policies live inside the role resource itself.
    for rid, role in roles.items():
        if role_match.lower() not in rid.lower():
            continue
        for policy in role.get("Properties", {}).get("Policies", []):
            for statement in policy.get("PolicyDocument", {}).get("Statement", []):
                yield statement


def _actions(statement) -> set[str]:
    actions = statement.get("Action", [])
    if isinstance(actions, str):
        actions = [actions]
    return set(actions)


def _resource_blob(statement) -> str:
    return _flatten_text(statement.get("Resource"))


def _queue_logical_ids(template):
    return {name: lid for lid, res in template.find_resources("AWS::SQS::Queue").items()
            for name in [res["Properties"].get("QueueName")]}


def _queue_arn_tokens(template, queue_name):
    lid = _queue_logical_ids(template)[queue_name]
    return lid


def test_snapshot_controller_lambda_timeout_memory():
    template = _template()
    fns = _logical_by_type_and_name(template, "AWS::Lambda::Function",
                                    "FunctionName", "tao-snapshot-controller")
    assert fns
    props = next(iter(fns.values()))["Properties"]
    assert props["Timeout"] == 60
    assert props["MemorySize"] == 256
    assert props.get("Architectures") == ["arm64"]
    assert "ReservedConcurrentExecutions" not in props


def test_snapshot_controller_hourly_schedule_at_minute_5():
    template = _template()
    rules = template.find_resources("AWS::Events::Rule")
    matching = [r for r in rules.values()
                if r["Properties"].get("ScheduleExpression") == "cron(5 * * * ? *)"]
    assert matching, "tao-hourly-snapshot-controller rule at minute 5 UTC is missing"
    assert any("SnapshotController" in _flatten_text(r["Properties"].get("Targets", []))
               or "snapshot-controller" in _flatten_text(r["Properties"].get("Targets", []))
               for r in matching)


def test_snapshot_controller_has_invocation_budget_key():
    from src.execution_budget import INVOCATION_LIMITS
    assert INVOCATION_LIMITS["snapshot_controller"] == 26
    template = _template()
    assert _logical_by_type_and_name(template, "AWS::Lambda::Function",
                                     "FunctionName", "tao-snapshot-controller")


def test_collection_queue_has_snapshot_work_event_source():
    template = _template()
    mappings = template.find_resources("AWS::Lambda::EventSourceMapping")
    collection_lid = _queue_logical_ids(template)["tao-collection"]
    found = False
    for mapping in mappings.values():
        props = mapping["Properties"]
        if props.get("BatchSize") == 1 and collection_lid in _flatten_text(
                props.get("EventSourceArn")):
            found = True
    assert found, "tao-collection needs an SQS event source mapping to the collector"


def test_controller_can_list_and_delete_legacy_schedules():
    template = _template()
    statements = list(_statements_for(template, "SnapshotController"))
    actions = set().union(*[_actions(s) for s in statements]) if statements else set()
    assert "scheduler:ListSchedules" in actions
    assert "scheduler:DeleteSchedule" in actions


def test_controller_list_schedules_uses_schedule_group_resource():
    template = _template()
    statements = list(_statements_for(template, "SnapshotController"))
    list_statements = [s for s in statements if "scheduler:ListSchedules" in _actions(s)]
    assert list_statements
    blob = _flatten_text([s.get("Resource") for s in list_statements])
    assert "schedule-group/default" in blob, "ListSchedules must target the schedule-group ARN"
    # DeleteSchedule is on the schedule resource, not the group.
    delete_statements = [s for s in statements
                         if "scheduler:DeleteSchedule" in _actions(s)]
    assert delete_statements
    assert any("schedule/default/tao-subnet-" in _flatten_text(s.get("Resource"))
               for s in delete_statements)


def test_snapshot_controller_has_needed_sqs_and_bucket_permissions():
    template = _template()
    statements = list(_statements_for(template, "SnapshotController"))
    actions = set().union(*[_actions(s) for s in statements]) if statements else set()
    for action in ("sqs:SendMessage", "dynamodb:GetItem", "dynamodb:PutItem",
                   "s3:GetObject", "s3:PutObject"):
        assert action in actions, action
    blob = _flatten_text([s.get("Resource") for s in statements])
    collection_lid = _queue_logical_ids(template)["tao-collection"]
    process_lid = _queue_logical_ids(template)["tao-process-subnet"]
    assert collection_lid in blob
    assert process_lid in blob


def test_collector_has_collection_queue_and_dlq_send():
    template = _template()
    statements = list(_statements_for(template, "SubnetCollector"))
    assert any("sqs:SendMessage" in _actions(s) for s in statements)
    blob = _flatten_text([s.get("Resource") for s in statements])
    queues = _queue_logical_ids(template)
    assert queues["tao-collection"] in blob
    assert queues["tao-collection-dlq"] in blob


def test_processor_has_process_queue_and_dlq_send():
    template = _template()
    statements = list(_statements_for(template, "Processor"))
    assert any("sqs:SendMessage" in _actions(s) for s in statements)
    blob = _flatten_text([s.get("Resource") for s in statements])
    queues = _queue_logical_ids(template)
    assert queues["tao-process-subnet"] in blob
    assert queues["tao-process-subnet-dlq"] in blob


def test_discovery_has_site_bucket_get_put_and_delete_schedule():
    template = _template()
    statements = list(_statements_for(template, "Discovery"))
    actions = set().union(*[_actions(s) for s in statements]) if statements else set()
    assert "s3:GetObject" in actions
    assert "s3:PutObject" in actions
    assert "scheduler:DeleteSchedule" in actions
    blob = _flatten_text([s.get("Resource") for s in statements])
    site_lid = _logical_by_type_and_name(template, "AWS::S3::Bucket",
                                         "BucketName",
                                         "tao-intelligence-site-123456789012")
    assert site_lid and next(iter(site_lid)) in blob
    assert "tao-subnet-" in blob


def test_sqs_visibility_timeouts_exceed_lambda_timeouts():
    template = _template()
    queues = template.find_resources("AWS::SQS::Queue")
    props = {q["Properties"].get("QueueName"): q["Properties"] for q in queues.values()}
    assert props["tao-collection"]["VisibilityTimeout"] == 120
    assert props["tao-process-subnet"]["VisibilityTimeout"] == 900
    fns = {f["Properties"].get("FunctionName"): f["Properties"]
           for f in template.find_resources("AWS::Lambda::Function").values()}
    assert props["tao-collection"]["VisibilityTimeout"] > fns["tao-subnet-collector"]["Timeout"]
    assert props["tao-process-subnet"]["VisibilityTimeout"] > fns["tao-processor"]["Timeout"]


def test_snapshot_stale_alarm_replaces_schedule_alarm():
    template = _template()
    alarms = {a["Properties"].get("AlarmName"): a["Properties"]
              for a in template.find_resources("AWS::CloudWatch::Alarm").values()}
    assert "tao-schedules-low" not in alarms
    props = alarms["tao-pipeline-liveness"]
    assert props["MetricName"] == "PipelineLivenessFindings"
    assert props["Namespace"] == "TaoPipeline"
    assert props["Statistic"] == "Maximum"
    assert props["Period"] == 3600
    assert props["EvaluationPeriods"] == 1
    assert props["Threshold"] == 1
    assert props["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert props["TreatMissingData"] == "breaching"
    assert props.get("AlarmActions")


def test_snapshot_stale_alarm_fires_when_metric_missing_at_first_cutover():
    template = _template()
    alarms = {a["Properties"].get("AlarmName"): a["Properties"]
              for a in template.find_resources("AWS::CloudWatch::Alarm").values()}
    props = alarms["tao-pipeline-liveness"]
    # Missing data at first cutover (no controller pointer yet) must breach,
    # not be treated as OK / not breaching.
    assert props["TreatMissingData"].lower() == "breaching"
    assert props["Threshold"] <= 1


def test_controller_eventbridge_retry_policy_zero():
    template = _template()
    found = False
    for rule in template.find_resources("AWS::Events::Rule").values():
        props = rule["Properties"]
        if props.get("ScheduleExpression") != "cron(5 * * * ? *)":
            continue
        for target in props.get("Targets", []):
            found = True
            retry = target.get("RetryPolicy", {})
            assert int(retry.get("MaximumRetryAttempts", -1)) == 0
    assert found


def test_snapshot_lifecycle_rule_expires_180_days():
    template = _template()
    buckets = template.find_resources("AWS::S3::Bucket")
    data_bucket = next(b for b in buckets.values()
                       if b["Properties"].get("BucketName") ==
                       "tao-intelligence-123456789012")
    rules = data_bucket["Properties"]["LifecycleConfiguration"]["Rules"]
    matching = [r for r in rules
                if r.get("ExpirationInDays") == 180
                and "snapshots/" in str(r.get("Prefix", r.get("Filter", "")))]
    assert matching, "the snapshots/ prefix must expire after 180 days"


def test_snapshot_raw_lifecycle_is_90_days_or_costed():
    template = _template()
    buckets = template.find_resources("AWS::S3::Bucket")
    data_bucket = next(b for b in buckets.values()
                       if b["Properties"].get("BucketName") ==
                       "tao-intelligence-123456789012")
    rules = data_bucket["Properties"]["LifecycleConfiguration"]["Rules"]
    matching = [r for r in rules
                if r.get("ExpirationInDays") == 90
                and "snapshot-raw/" in str(r.get("Prefix", r.get("Filter", "")))]
    assert matching, "the snapshot-raw/ prefix must expire after 90 days"


def test_no_extra_alarm_or_metric_added():
    template = _template()
    alarms = template.find_resources("AWS::CloudWatch::Alarm")
    assert len(alarms) == 10
    names = {a["Properties"].get("AlarmName") for a in alarms.values()}
    assert "tao-pipeline-liveness" in names
    assert "tao-schedules-low" not in names
    # No alarm beyond the known 10 slots was introduced.
    assert len(names) == 10
