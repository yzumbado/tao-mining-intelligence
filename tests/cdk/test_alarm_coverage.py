"""CDK template tests for the approved alarm-coverage change.

Expected red until the two per-DLQ alarms are replaced by one math alarm and
the snapshot-controller Lambda error alarm is added.
"""

from __future__ import annotations

import json
import re

from tests.cdk.test_snapshot_spine_stack import _template


def _alarms(template):
    return {
        resource["Properties"].get("AlarmName"): resource["Properties"]
        for resource in template.find_resources("AWS::CloudWatch::Alarm").values()
    }


def _all_dicts(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _all_dicts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _all_dicts(item)


def _logical_function_id(template, function_name):
    for logical_id, resource in template.find_resources(
            "AWS::Lambda::Function").items():
        if resource["Properties"].get("FunctionName") == function_name:
            return logical_id
    raise AssertionError(f"lambda {function_name} not found")


def _alert_topic_logical_id(template):
    for logical_id, resource in template.find_resources(
            "AWS::SNS::Topic").items():
        if resource["Properties"].get("TopicName") == "tao-pipeline-alerts":
            return logical_id
    raise AssertionError("alert SNS topic not found")


def test_dlq_alarm_aggregates_both_queues_and_old_alarms_removed():
    template = _template()
    alarms = _alarms(template)
    assert "tao-dlq-not-empty" in alarms
    assert "tao-collection-dlq-not-empty" not in alarms
    assert "tao-process-dlq-not-empty" not in alarms
    props = alarms["tao-dlq-not-empty"]
    blob = json.dumps(props)
    assert "tao-collection-dlq" in blob
    assert "tao-process-subnet-dlq" in blob
    assert "AWS/SQS" in blob
    assert "ApproximateNumberOfMessagesVisible" in blob
    dimensions = {d.get("Value") for d in _all_dicts(props)
                  if d.get("Name") == "QueueName"}
    assert {"tao-collection-dlq", "tao-process-subnet-dlq"} <= dimensions
    expressions = [d.get("Expression") for d in _all_dicts(props)
                   if isinstance(d.get("Expression"), str)]
    assert expressions, "metric math expression missing from DLQ alarm"
    expression = " ".join(expressions)
    assert "MAX(" in expression.upper()
    assert expression.upper().count("FILL(") >= 2, (
        "both DLQ metrics must be wrapped in FILL(metric, 0)")
    assert props.get("Threshold") == 1
    assert props.get("EvaluationPeriods") == 1
    assert props.get("ComparisonOperator") == "GreaterThanOrEqualToThreshold"
    assert str(props.get("TreatMissingData", "")).lower() == "notbreaching"
    periods = {d.get("Period") for d in _all_dicts(props) if "Period" in d}
    assert 300 in periods
    assert props.get("AlarmActions")


def test_snapshot_controller_error_alarm_present():
    template = _template()
    alarms = _alarms(template)
    assert "tao-snapshot-controller-errors" in alarms
    props = alarms["tao-snapshot-controller-errors"]
    assert props.get("Namespace") == "AWS/Lambda"
    assert props.get("MetricName") == "Errors"
    assert props.get("Statistic") == "Sum"
    assert props.get("Period") == 900
    assert props.get("Threshold") == 1
    assert props.get("EvaluationPeriods") == 1
    assert props.get("ComparisonOperator") == "GreaterThanOrEqualToThreshold"
    assert str(props.get("TreatMissingData", "")).lower() == "notbreaching"
    assert props.get("AlarmActions")
    function_id = _logical_function_id(template, "tao-snapshot-controller")
    blob = json.dumps(props)
    assert function_id in blob or "tao-snapshot-controller" in blob
    dimensions = {d.get("Value") for d in _all_dicts(props)
                  if d.get("Name") == "FunctionName"}
    assert function_id in dimensions or "tao-snapshot-controller" in dimensions


def test_dlq_alarm_expression_uses_array_form_max_with_each_queue_fill():
    template = _template()
    props = _alarms(template)["tao-dlq-not-empty"]
    metric_ids = {}
    for item in _all_dicts(props):
        stat = item.get("MetricStat")
        if not isinstance(stat, dict) or not item.get("Id"):
            continue
        metric = stat.get("Metric") or {}
        for dim in metric.get("Dimensions") or []:
            if dim.get("Name") == "QueueName":
                metric_ids[dim.get("Value")] = item["Id"]
    assert {"tao-collection-dlq", "tao-process-subnet-dlq"} <= set(metric_ids)
    expressions = [d.get("Expression") for d in _all_dicts(props)
                   if isinstance(d.get("Expression"), str)]
    assert expressions
    expression = " ".join(expressions)
    assert re.search(r"MAX\s*\(\s*\[", expression, re.IGNORECASE), (
        "CloudWatch MAX metric math requires array form: "
        "MAX([FILL(m1, 0), FILL(m2, 0)]), not positional arguments: "
        f"{expression!r}")
    for queue in ("tao-collection-dlq", "tao-process-subnet-dlq"):
        metric_id = metric_ids[queue]
        assert re.search(
            rf"FILL\s*\(\s*{re.escape(metric_id)}\s*,\s*0\s*\)",
            expression, re.IGNORECASE), (
            f"{queue} metric {metric_id!r} is not FILL({metric_id}, 0) "
            f"in expression {expression!r}")


def test_alarm_set_is_exact_ten_and_routes_to_alert_topic():
    template = _template()
    alarms = _alarms(template)
    expected = {
        "tao-dlq-not-empty",
        "tao-collector-errors",
        "tao-processor-errors",
        "tao-finalizer-errors",
        "tao-discovery-errors",
        "tao-snapshot-controller-errors",
        "tao-conformance-findings",
        "tao-market-observer-failing",
        "tao-subnets-stale",
        "tao-pipeline-liveness",
    }
    assert set(alarms) == expected
    assert len(template.find_resources("AWS::CloudWatch::Alarm")) == 10
    topic_id = _alert_topic_logical_id(template)
    for name, props in alarms.items():
        actions = props.get("AlarmActions")
        assert actions, f"{name} has no alarm actions"
        assert topic_id in json.dumps(actions), (
            f"{name} does not route to the existing SNS alert topic")
    # Existing error-threshold coverage remains in force.
    assert alarms["tao-collector-errors"]["Threshold"] == 5
    assert alarms["tao-processor-errors"]["Threshold"] == 5
    assert alarms["tao-finalizer-errors"]["Threshold"] == 1
    assert alarms["tao-discovery-errors"]["Threshold"] == 1
