"""Market Observer Lambda — hourly price + liquidity cache and time-series.

Runs hourly via EventBridge. For each active subnet:
1. Queries chain via bittensor AsyncSubtensor (persistent websocket)
2. Writes latest price + pool_tao to DynamoDB cache (CACHE#{netuid}|MARKET_DATA)
3. Appends observation to DynamoDB history (HISTORY#{netuid}|{timestamp})

Cache: serves other Lambdas needing current market data without chain calls.
History: enables price volatility and net TAO flow analysis over time windows.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import boto3

from src.chain_values import to_int
from src.config import get_config, PipelineConfig
from src.execution_budget import acquire_invocation_budget, budget_exhausted
from src.state.state_manager import StateManager
from src.instrumentation import instrument

logger = logging.getLogger("tao-pipeline")

_config: Optional[PipelineConfig] = None
_state_manager: Optional[StateManager] = None
_cw_client = None


def _init_clients() -> None:
    global _config, _state_manager, _cw_client
    if _config is not None:
        return
    _config = get_config()
    _state_manager = StateManager(_config)
    if _config.is_aws:
        _cw_client = boto3.client("cloudwatch", region_name=_config.region)


def handle(event: dict, context: Any) -> dict:
    """Lambda entry point. Observes market data for all active subnets."""
    _init_clients()

    if not acquire_invocation_budget("market_observer", _state_manager, _config.is_aws):
        return budget_exhausted("market_observer")

    with instrument("market_observer", "handle") as ctx:
        active_subnets = _state_manager.get_active_subnets()
        if not active_subnets:
            return {"status": "no_subnets"}

        result = asyncio.run(_observe_all(active_subnets))

        _publish_metric(result["observed"])

        ctx["observed"] = result["observed"]
        ctx["errors"] = result["errors"]
        ctx["block"] = result["block"]

        if result["observed"] == 0:
            # Fail loudly: a successful Lambda with zero observations is the
            # silent-data-loss pattern that previously went unnoticed.
            raise RuntimeError(
                f"Market observer wrote 0/{len(active_subnets)} subnets "
                f"(errors={result['errors']}, block={result['block']})"
            )

        return result


async def _observe_all(active_subnets: list[int]) -> dict:
    """Query chain for all subnets via persistent websocket connection."""
    from bittensor import AsyncSubtensor

    now = datetime.now(timezone.utc)
    timestamp = now.isoformat()
    ttl_epoch = int(now.timestamp()) + (30 * 86400)

    observed = 0
    errors = 0
    block = 0

    try:
        async with AsyncSubtensor() as sub:
            block = int(await sub.substrate.get_block_number())  # type: ignore

            for netuid in active_subnets:
                try:
                    price = float(await sub.get_subnet_price(netuid))
                    pool_tao_raw = await sub.substrate.query(
                        "SubtensorModule", "SubnetTAO", [netuid])
                    pool_tao = to_int(pool_tao_raw) / 1e9 if pool_tao_raw is not None else 0.0

                    if price <= 0 or pool_tao <= 0:
                        errors += 1
                        continue

                    _state_manager.write_market_cache(netuid, {
                        "alpha_price": price,
                        "pool_tao": pool_tao,
                        "block": block,
                        "cached_at": timestamp,
                    })

                    _state_manager.append_market_history(netuid, timestamp, {
                        "alpha_price": price,
                        "pool_tao": pool_tao,
                        "block": block,
                    }, ttl_epoch)

                    observed += 1

                except Exception as e:
                    logger.warning(f"SN{netuid}: {str(e)[:80]}")
                    errors += 1

    except Exception as e:
        logger.error(f"Chain connection failed: {str(e)[:200]}")

    return {
        "status": "complete",
        "observed": observed,
        "errors": errors,
        "block": block,
    }


def _publish_metric(observed: int) -> None:
    """Publish SubnetsObserved metric for staleness alarming."""
    if not _cw_client:
        return
    try:
        _cw_client.put_metric_data(
            Namespace="TaoPipeline",
            MetricData=[{
                "MetricName": "MarketObserverSubnetsObserved",
                "Value": observed,
                "Unit": "Count",
            }],
        )
    except Exception as e:
        logger.warning(f"CloudWatch metric publish failed: {e}")
