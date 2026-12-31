"""Discovery Lambda — hourly safety net for independent subnet refresh.

Responsibilities:
1. Query chain for active subnets (detect new ones)
2. Check each subnet's profile for staleness (processed_at vs now)
3. Create EventBridge schedules for new or stale subnets

This is NOT an orchestrator — it doesn't manage running subnets.
It only seeds loops that haven't started or have died.
"""

import asyncio
import json
import logging
import os
import random
from datetime import datetime, timezone
from typing import Any, Optional

import boto3

from src.config import PipelineConfig, get_config
from src.execution_budget import acquire_invocation_budget, budget_exhausted
from src.instrumentation import init_tracing, instrument
from src.state.state_manager import StateManager

logger = logging.getLogger("tao-pipeline")

_config: Optional[PipelineConfig] = None
_state_manager: Optional[StateManager] = None


def _init_clients() -> None:
    global _config, _state_manager
    if _config is not None:
        return
    _config = get_config()
    _state_manager = StateManager(_config)


def handle(event: dict, context: Any) -> dict:
    """Lambda entry point. Discovers new/stale subnets and seeds their schedules."""
    _init_clients()

    # Config is validated before budget, chain reads or any state write.
    from src.snapshot import config as snapshot_config
    snapshot_cfg = snapshot_config.load_snapshot_config(
        table_name=_config.dynamodb.table_name, region=_config.region)

    if not acquire_invocation_budget("discovery", _state_manager, _config.is_aws):
        return budget_exhausted("discovery")

    init_tracing("discovery")

    with instrument("discovery", "handle") as ctx:
        # Get refresh policy
        policy = _state_manager.get_refresh_policy()
        max_staleness_hours = policy["max_staleness_hours"]

        # Discover active subnets from chain
        netuids = asyncio.run(_discover_subnets())
        ctx["active_subnets"] = len(netuids)

        # Update active subnets list
        _state_manager.update_active_subnets(netuids)

        # Check each subnet's freshness
        stale = []
        new = []
        for netuid in netuids:
            profile = _get_profile(netuid)
            if profile is None:
                new.append(netuid)
            elif _is_stale(profile, max_staleness_hours):
                stale.append(netuid)

        # Seed schedules for new and stale subnets
        seeded = 0
        if snapshot_cfg.mode != "on":
            for netuid in new + stale:
                # Stagger to avoid thundering herd (random 0-60s delay)
                delay = random.randint(0, 60)
                if _create_schedule(netuid, delay):
                    seeded += 1

        # Rollback reseed: recreate every active subnet schedule once and clear flag.
        if snapshot_cfg.mode == "off" and snapshot_cfg.force_legacy_reseed:
            all_ok = True
            scheduler = boto3.client("scheduler", region_name=_config.region)
            for netuid in netuids:
                try:
                    scheduler.delete_schedule(Name=f"tao-subnet-{netuid}", GroupName="default")
                except Exception:
                    pass
                if not _create_schedule(netuid, random.randint(0, 60)):
                    all_ok = False
            if all_ok:
                try:
                    boto3.resource("dynamodb", region_name=_config.region).Table(
                        _config.dynamodb.table_name).update_item(
                        Key={"PK": "CONFIG", "SK": "SNAPSHOT_SPINE"},
                        UpdateExpression="SET force_legacy_reseed = :false",
                        ExpressionAttributeValues={":false": False})
                except Exception as exc:
                    logger.warning("Failed to clear force_legacy_reseed: %s", exc)

        # Publish staleness metric to CloudWatch
        _publish_staleness_metric(len(stale))

        # Check research staleness (Stage 2 — schedule researcher for stale subnets)
        research_seeded = _check_research_staleness(netuids)

        # Publish system health metrics
        _publish_health_metrics(len(netuids), seeded, len(stale))

        # Snapshot Spine liveness findings (all valid modes) and status refresh.
        try:
            from src.snapshot import liveness as snapshot_liveness
            from src.snapshot.ledger import SnapshotLedger
            ledger = SnapshotLedger(_config)
            snapshot_liveness.publish_liveness_findings(_config, ledger, snapshot_cfg)
            snapshot_liveness.refresh_snapshot_status(_config, ledger, snapshot_cfg)
        except Exception as exc:
            logger.warning("Snapshot liveness publish/refresh failed: %s", exc)

        ctx["new_subnets"] = len(new)
        ctx["stale_subnets"] = len(stale)
        ctx["seeded"] = seeded
        ctx["research_seeded"] = research_seeded

        return {
            "status": "complete",
            "active_subnets": len(netuids),
            "new_subnets": len(new),
            "stale_subnets": len(stale),
            "seeded": seeded,
            "research_seeded": research_seeded,
        }


async def _discover_subnets() -> list[int]:
    """Query chain for active subnet netuids."""
    try:
        from bittensor import AsyncSubtensor
        async with AsyncSubtensor() as sub:
            netuids = await sub.get_all_subnets_netuid()
            return [int(n) for n in netuids]
    except Exception as e:
        logger.error(f"Subnet discovery failed: {e}")
        # Fall back to stored list
        return _state_manager.get_active_subnets()


def _get_profile(netuid: int) -> Optional[dict]:
    """Read PROFILE#basic for a subnet."""
    return _state_manager.get_basic_profile(netuid)


def _is_stale(profile: dict, max_staleness_hours: float) -> bool:
    """Check if a profile is older than max_staleness_hours.

    Checks processed_at (set by Processor), collected_at (set by Collector
    after successful S3 storage), collection_attempt_at (set by Collector
    before any chain I/O), and last_updated (legacy). A fresh value in any
    field prevents re-scheduling.

    collection_attempt_at is the failure cooldown: if an attempt failed before
    writing collected_at, Discovery waits until the staleness window passes
    before trying again. This prevents hourly retry storms.
    """
    # Use the most recent of all freshness/attempt timestamps
    candidates = [
        profile.get("collected_at"),
        profile.get("processed_at"),
        profile.get("collection_attempt_at"),
        profile.get("last_updated"),
    ]

    most_recent = None
    for ts_str in candidates:
        if not ts_str:
            continue
        try:
            ts = datetime.fromisoformat(str(ts_str))
            if most_recent is None or ts > most_recent:
                most_recent = ts
        except (ValueError, TypeError):
            continue

    if most_recent is None:
        return True

    age_hours = (datetime.now(timezone.utc) - most_recent).total_seconds() / 3600
    return age_hours > max_staleness_hours



def _publish_staleness_metric(stale_count: int) -> None:
    """Publish StaleSubnets metric to CloudWatch for alarming."""
    try:
        cw = boto3.client("cloudwatch", region_name=_config.region)
        cw.put_metric_data(
            Namespace="TaoPipeline",
            MetricData=[{
                "MetricName": "StaleSubnets",
                "Value": stale_count,
                "Unit": "Count",
            }],
        )
    except Exception as e:
        logger.warning(f"Failed to publish staleness metric: {e}")


def _publish_health_metrics(total_subnets: int, seeded: int, stale: int) -> None:
    """Publish system health metrics to CloudWatch."""
    try:
        scheduler = boto3.client("scheduler", region_name=_config.region)
        active_schedules = 0
        try:
            paginator = scheduler.get_paginator("list_schedules")
            for page in paginator.paginate(NamePrefix="tao-subnet-"):
                active_schedules += len(page.get("Schedules", []))
        except AttributeError:
            token = None
            while True:
                params = {"NamePrefix": "tao-subnet-"}
                if token:
                    params["NextToken"] = token
                page = scheduler.list_schedules(**params)
                active_schedules += len(page.get("Schedules", []))
                token = page.get("NextToken")
                if not token:
                    break

        cw = boto3.client("cloudwatch", region_name=_config.region)
        cw.put_metric_data(
            Namespace="TaoPipeline",
            MetricData=[
                {"MetricName": "ActiveSchedules", "Value": active_schedules, "Unit": "Count"},
                {"MetricName": "TotalSubnets", "Value": total_subnets, "Unit": "Count"},
                {"MetricName": "SubnetsSeeded", "Value": seeded, "Unit": "Count"},
            ],
        )
    except Exception as e:
        logger.warning(f"Failed to publish health metrics: {e}")


RESEARCH_MAX_STALENESS_DAYS = 7


def _check_research_staleness(netuids: list[int]) -> int:
    """Check research profiles and schedule researcher for stale subnets."""
    researcher_arn = os.environ.get("RESEARCHER_ARN", "")
    if not researcher_arn:
        return 0  # Researcher not configured yet

    seeded = 0
    for netuid in netuids:
        research = _state_manager.get_research_profile(netuid)
        if research is None or _is_research_stale(research):
            if _create_research_schedule(netuid, researcher_arn):
                seeded += 1
            if seeded >= 20:  # Cap per discovery run to avoid thundering herd
                break
    return seeded


def _is_research_stale(research: dict) -> bool:
    """Check if research profile is older than 7 days."""
    last = research.get("last_researched")
    if not last:
        return True
    try:
        ts = datetime.fromisoformat(str(last))
        age_days = (datetime.now(timezone.utc) - ts).total_seconds() / 86400
        return age_days > RESEARCH_MAX_STALENESS_DAYS
    except (ValueError, TypeError):
        return True


def _create_research_schedule(netuid: int, researcher_arn: str) -> bool:
    """Create a one-time schedule to invoke the Researcher Lambda."""
    try:
        scheduler = boto3.client("scheduler", region_name=_config.region)
        scheduler_role_arn = os.environ.get("SCHEDULER_ROLE_ARN", "")
        if not scheduler_role_arn:
            return False

        from datetime import timedelta
        # Stagger: random 0-300s delay to spread GitHub API load
        delay = random.randint(60, 360)
        run_time = datetime.now(timezone.utc) + timedelta(seconds=delay)

        scheduler.create_schedule(
            Name=f"tao-research-{netuid}",
            GroupName="default",
            ScheduleExpression=f"at({run_time.strftime('%Y-%m-%dT%H:%M:%S')})",
            ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": researcher_arn,
                "RoleArn": scheduler_role_arn,
                "Input": json.dumps({"netuid": netuid}),
                "RetryPolicy": {
                    "MaximumEventAgeInSeconds": 3600,
                    "MaximumRetryAttempts": 0,
                },
            },
            ActionAfterCompletion="DELETE",
        )
        return True
    except Exception as e:
        if "Conflict" in str(e):
            return False  # Already scheduled
        logger.warning(f"Failed to schedule research for SN{netuid}: {e}")
        return False


def _create_schedule(netuid: int, delay_seconds: int = 0) -> bool:
    """Create a one-time EventBridge schedule to invoke SubnetCollector."""
    try:
        scheduler = boto3.client("scheduler", region_name=_config.region)
        collector_arn = os.environ.get("SUBNET_COLLECTOR_ARN", "")
        scheduler_role_arn = os.environ.get("SCHEDULER_ROLE_ARN", "")

        if not collector_arn or not scheduler_role_arn:
            logger.warning("SUBNET_COLLECTOR_ARN or SCHEDULER_ROLE_ARN not set")
            return False

        from datetime import timedelta
        run_time = datetime.now(timezone.utc) + timedelta(seconds=max(60, delay_seconds))

        scheduler.create_schedule(
            Name=f"tao-subnet-{netuid}",
            GroupName="default",
            ScheduleExpression=f"at({run_time.strftime('%Y-%m-%dT%H:%M:%S')})",
            ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": collector_arn,
                "RoleArn": scheduler_role_arn,
                "Input": json.dumps({"netuid": netuid}),
                "RetryPolicy": {
                    "MaximumEventAgeInSeconds": 3600,
                    "MaximumRetryAttempts": 0,
                },
            },
            ActionAfterCompletion="DELETE",
        )
        return True
    except Exception as e:
        # Schedule might already exist (subnet loop is running) — that's fine
        if "ConflictException" in str(type(e).__name__) or "Conflict" in str(e):
            return False
        logger.warning(f"Failed to create schedule for SN{netuid}: {e}")
        return False
