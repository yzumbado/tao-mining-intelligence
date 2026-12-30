"""Hard daily invocation ceilings for the autonomous pipeline.

Reserved concurrency only limits simultaneous executions. It does not stop a
scheduler or retry bug from invoking a function thousands of times per day.
Every handler calls ``acquire_invocation_budget`` before doing work.

The limits below are intentionally code-level constants, not runtime-tunable
thresholds. They form the cost safety boundary and must only change through
code review. Combined with the Lambda timeouts and memory in CDK, they bound the
pipeline to 351,900 GB-seconds per 30-day month (363,630 for 31 days) even if
every invocation times out. tests/cdk/test_pipeline_stack.py recomputes this
ceiling from the synthesized template and fails if it exceeds the free tier.
"""

import logging
from typing import Any

logger = logging.getLogger("tao-pipeline")

# component -> maximum invocations per UTC day.
INVOCATION_LIMITS: dict[str, int] = {
    "collector": 200,
    "processor": 400,
    "discovery": 24,
    "market_observer": 24,
    "finalizer": 2,
    "researcher": 200,
    "strategizer": 2,
    "snapshot_controller": 26,
}


def acquire_invocation_budget(
    component: str,
    state_manager: Any,
    is_aws: bool,
) -> bool:
    """Try to consume one invocation from a component's daily budget.

    Local/test mode has no budget enforcement. In AWS mode this fails closed:
    if the counter cannot be read or updated, the caller must not execute.

    Args:
        component: Key in INVOCATION_LIMITS.
        state_manager: StateManager instance with the atomic counter method.
        is_aws: Whether the handler is running in AWS mode.

    Returns:
        True if execution is allowed, False if the budget is exhausted or the
        guard could not be applied.
    """
    if not is_aws:
        return True

    limit = INVOCATION_LIMITS.get(component)
    if limit is None:
        logger.error(f"No invocation budget configured for component={component}")
        return False

    try:
        allowed = state_manager.try_acquire_invocation_budget(component, limit)
    except Exception as e:
        logger.error(f"Invocation budget guard failed for {component}: {e}")
        return False

    if not allowed:
        logger.warning(
            f"Daily invocation budget exhausted for {component} "
            f"(limit={limit}/day); skipping execution"
        )
    return allowed


def budget_exhausted(component: str) -> dict:
    """Standard response for a skipped invocation."""
    return {"status": "budget_exhausted", "component": component}
