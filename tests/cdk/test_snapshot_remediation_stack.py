"""CDK assertions for the Snapshot Spine IAM remediation (controller CloudWatch
and site-bucket scoping). Existing cost/alarm assertions remain in the main
CDK suites and are not duplicated here."""

from __future__ import annotations

import json

from tests.cdk.test_snapshot_spine_stack import (
    _actions,
    _statements_for,
    _template,
)


def _site_bucket_logical_id(template):
    buckets = template.find_resources("AWS::S3::Bucket")
    for logical_id, resource in buckets.items():
        if resource["Properties"].get("BucketName") == \
                "tao-intelligence-site-123456789012":
            return logical_id
    raise AssertionError("site bucket not found")


def _resources(statement):
    resource = statement.get("Resource")
    if resource is None:
        return []
    return resource if isinstance(resource, list) else [resource]


def test_controller_cloudwatch_put_metric_namespace_conditioned():
    template = _template()
    statements = list(_statements_for(template, "SnapshotController"))
    matches = [s for s in statements
               if "cloudwatch:PutMetricData" in _actions(s)]
    assert matches, "controller must have cloudwatch:PutMetricData"
    for statement in matches:
        assert statement.get("Condition", {}).get("StringEquals", {}).get(
            "cloudwatch:namespace") == "TaoPipeline"
        assert statement.get("Resource") == "*"


def test_controller_site_bucket_grants_scoped_to_snapshot_status_only():
    template = _template()
    site_id = _site_bucket_logical_id(template)
    statements = list(_statements_for(template, "SnapshotController"))
    site_statements = []
    for statement in statements:
        if not any(a.startswith("s3:") for a in _actions(statement)):
            continue
        for resource in _resources(statement):
            assert resource != "*", "S3 statements must not use a wildcard resource"
            blob = json.dumps(resource)
            if site_id in blob:
                site_statements.append(statement)
                assert "data/snapshot_status.json" in blob, (
                    "controller site-bucket grant must be scoped exactly to "
                    "data/snapshot_status.json")
                assert "/*" not in blob
                assert blob.count(site_id) == 1
    assert site_statements, "controller needs the snapshot_status site grant"


def test_discovery_site_bucket_grants_scoped_to_snapshot_status_only():
    template = _template()
    site_id = _site_bucket_logical_id(template)
    statements = list(_statements_for(template, "Discovery"))
    site_statements = []
    for statement in statements:
        if not any(a.startswith("s3:") for a in _actions(statement)):
            continue
        for resource in _resources(statement):
            assert resource != "*"
            blob = json.dumps(resource)
            if site_id in blob:
                site_statements.append(statement)
                assert "data/snapshot_status.json" in blob
                assert "/*" not in blob
                assert blob.count(site_id) == 1
    assert site_statements, "Discovery needs the scoped snapshot_status site grant"
