"""Cross-provider metrics validation gate.

Queries live chain for reference subnets, fetches our live rankings output,
and asserts each metric matches within tolerance.

MUST pass before every deploy. Run with:
    source .venv/bin/activate
    python scripts/validate_all_metrics.py

Exit code 0 = all pass, 1 = failures found.

Architecture:
1. RPC fast pre-check (~2s): alpha_price via raw Substrate RPC.
   If price deviates >5%, fail immediately — no point pulling metagraphs.
2. Full validation (~30s): metagraph-based checks for yield, APY, density.

NOTE on APY check: the expected value is re-derived here from raw chain
storage (SubnetTAO(0), TaoWeight, SubnetAlphaIn/Out, metagraph) with the
formula written out inline, not by calling MetricsEngine. Root proportion and
the validator share were checked against Taostats (tests/unit/test_golden_chain.py).
Non-default v481 emission weights are not used to change this expected APR yet:
the weight vector alone omits unused miner budget that distribute_emission
routes to local alpha validators, so the realized share still needs Taostats
revalidation. The comparison remains the pre-v481 realized-emission formula.
"""

import asyncio
import json
import struct
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "lambda")
from src.processor.metrics import MetricsEngine

HISTORY_FILE = Path("data/validation_history.jsonl")

REFERENCE_SUBNETS = [44, 1, 11, 9, 64]
RANKINGS_URL = "https://dkfh19zkgqq18.cloudfront.net/data/rankings.json"
METADATA_URL = "https://dkfh19zkgqq18.cloudfront.net/data/metadata.json"
RPC_ENDPOINT = "https://entrypoint-finney.opentensor.ai"
ARCHIVE_RPC_ENDPOINT = "https://archive.chain.opentensor.ai"

# Tolerances (percent deviation allowed)
TOLERANCE = {
    "alpha_price": 2.0,
    "net_tao_yield": 30.0,
    "real_apy_percent": 40.0,
    "competitive_density": 30.0,
}

FAST_CHECK_PRICE_TOLERANCE = 5.0  # fail fast if price off by >5%


def _rpc_call_url(url: str, method: str, params: list = None) -> dict:
    """Raw Substrate JSON-RPC call to a specific endpoint (independent of SDK)."""
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1,
        "method": method, "params": params or []
    }).encode()
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def _rpc_call(method: str, params: list = None) -> dict:
    """Raw Substrate JSON-RPC call (independent of SDK)."""
    return _rpc_call_url(RPC_ENDPOINT, method, params)


def _archive_rpc_call(method: str, params: list = None) -> dict:
    """Archive-node lookup for block-pinned state the lite node has pruned."""
    return _rpc_call_url(ARCHIVE_RPC_ENDPOINT, method, params)


def _decode_alpha_price(raw: str) -> float | None:
    """Decode a SwapRuntimeApi u64 RAO result into TAO."""
    if not raw or raw == "0x":
        return None
    data = bytes.fromhex(raw[2:])
    return int.from_bytes(data[:8], "little") / 1e9 if len(data) >= 8 else None


def _rpc_alpha_price(netuid: int, block_hash: str | None = None, rpc_call=None) -> float | None:
    """Get alpha price via SwapRuntimeApi (no SDK needed)."""
    params_hex = struct.pack("<H", netuid).hex()
    params = ["SwapRuntimeApi_current_alpha_price", "0x" + params_hex]
    if block_hash:
        params.append(block_hash)
    result = (rpc_call or _rpc_call)("state_call", params)
    return _decode_alpha_price(result.get("result") or "")


def _rpc_alpha_price_at_block(netuid: int, block_number: int) -> float | None:
    """Read the price at the snapshot block from lite, then archive RPC."""
    for rpc_call in (_rpc_call, _archive_rpc_call):
        try:
            block_hash = rpc_call("chain_getBlockHash", [block_number]).get("result")
            if block_hash:
                price = _rpc_alpha_price(netuid, block_hash=block_hash, rpc_call=rpc_call)
                if price is not None:
                    return price
        except Exception:
            continue
    return None


def _canonical_earning_miners(mg, owner_hotkey: str) -> list[int]:
    """Match the Processor's miner set: incentive earning, non-validator, not owner."""
    return [
        i for i in range(int(mg.n))
        if float(mg.I[i]) > 0
        and float(mg.E[i]) > 0
        and float(mg.D[i]) == 0
        and str(mg.hotkeys[i]) != owner_hotkey
    ]


def _fast_pre_check(our_data: dict) -> bool:
    """RPC price check (~2s). Returns False if obvious failure detected."""
    print("--- Fast pre-check (RPC price) ---")
    for netuid in [44, 1, 64]:
        try:
            rpc_price = _rpc_alpha_price(netuid)
            our_price = our_data.get(netuid, {}).get("alpha_price", 0)
            if rpc_price and our_price > 0:
                delta = abs(rpc_price - our_price) / our_price * 100
                status = "✅" if delta <= FAST_CHECK_PRICE_TOLERANCE else "🔴"
                print(f"  SN{netuid} price: RPC={rpc_price:.6f} Ours={our_price:.6f} Δ={delta:.1f}% {status}")
                if delta > FAST_CHECK_PRICE_TOLERANCE:
                    print(f"\n🔴 FAST FAIL: SN{netuid} price deviation {delta:.1f}% > {FAST_CHECK_PRICE_TOLERANCE}%")
                    print("   Pipeline data is significantly stale. Skipping expensive metagraph checks.")
                    return False
        except Exception as e:
            print(f"  SN{netuid} price: RPC error ({e}) — skipping fast check")
            return True  # can't fast-check, proceed to full validation
    print("  Pre-check passed ✅")
    print()
    return True


async def main():
    import bittensor

    # Fetch our live output
    with urllib.request.urlopen(RANKINGS_URL) as resp:
        our_data = {r["netuid"]: r for r in json.loads(resp.read())}
    with urllib.request.urlopen(METADATA_URL) as resp:
        our_metadata = json.loads(resp.read())

    # Fast pre-check: RPC price validation (~2s)
    # If price is way off, skip expensive metagraph pulls
    if not _fast_pre_check(our_data):
        _append_history([], ["FAST_FAIL: price deviation > 5%"])
        sys.exit(1)

    failures = []
    all_results = []

    async with bittensor.AsyncSubtensor() as sub:
        print(f"{'SN':>4} {'Metric':<22} {'Chain':>12} {'Ours':>12} {'Δ%':>6} {'Result'}")
        print("-" * 68)

        for netuid in REFERENCE_SUBNETS:
            mg = await sub.metagraph(netuid)
            hyper = await sub.get_subnet_hyperparameters(netuid)
            price = float(await sub.get_subnet_price(netuid))
            tempo = hyper.tempo
            tpd = 7200.0 / tempo
            n = int(mg.n)

            try:
                pool_raw = await sub.substrate.query(
                    "SubtensorModule", "SubnetTAO", [netuid]
                )
                pool_tao = float(pool_raw) / 1e9 if pool_raw else 0.0
            except Exception:
                pool_tao = 0.0

            # Independent root proportion from raw storage
            async def _q(fn, params):
                r = await sub.substrate.query("SubtensorModule", fn, params)
                return float(getattr(r, "value", r) or 0)
            tao_root = await _q("SubnetTAO", [0]) / 1e9
            tao_weight = await _q("TaoWeight", []) / 18446744073709551615
            alpha_supply = (await _q("SubnetAlphaIn", [netuid])
                            + await _q("SubnetAlphaOut", [netuid])) / 1e9
            weighted = tao_root * tao_weight
            root_prop = weighted / (weighted + alpha_supply) if alpha_supply > 0 else 1.0

            validators = [i for i in range(n) if float(mg.D[i]) > 0]
            owner_raw = await sub.substrate.query(
                "SubtensorModule", "SubnetOwnerHotkey", [netuid])
            owner_hotkey = str(getattr(owner_raw, "value", owner_raw) or "")
            earning_miners = _canonical_earning_miners(mg, owner_hotkey)

            # Expected values
            val_em = sum(float(mg.E[i]) * tpd for i in validators)
            miner_em = [float(mg.E[i]) * tpd for i in earning_miners]
            avg_m = sum(miner_em) / len(miner_em) if miner_em else 0

            val_stake = sum(float(mg.AS[i]) for i in validators)
            net_apr = ((1 - root_prop) * val_em / val_stake * 365 * 100 * (1 - 0.18)
                       if val_stake > 0 else 0.0)
            # Compare like with like: use the price at the subnet's snapshot block.
            # Public state is pruned on old blocks (e.g. SN1); fall back to latest there.
            source_block = (our_metadata.get("subnets", {}).get(str(netuid)) or {}).get("source_block")
            snapshot_price = (_rpc_alpha_price_at_block(netuid, source_block)
                              if source_block else None)
            comparison_price = snapshot_price if snapshot_price is not None else price
            if snapshot_price is not None:
                print(f"  SN{netuid}: using snapshot-block price at block {source_block}")
            expected = {
                "alpha_price": comparison_price,
                "net_tao_yield": avg_m * comparison_price,
                "real_apy_percent": net_apr,
                "competitive_density": len(earning_miners) / n if n > 0 else 0,
            }

            ours = our_data.get(netuid, {})

            for metric, exp_val in expected.items():
                our_val = ours.get(metric, 0)
                if exp_val == 0 and our_val == 0:
                    delta = 0
                elif exp_val == 0:
                    delta = 100
                else:
                    delta = abs(exp_val - our_val) / abs(exp_val) * 100

                tol = TOLERANCE[metric]
                passed = delta <= tol
                status = "✅" if passed else "🔴 FAIL"
                if not passed:
                    failures.append(f"SN{netuid} {metric}: {delta:.1f}% > {tol}%")

                all_results.append({
                    "netuid": netuid,
                    "metric": metric,
                    "expected": round(exp_val, 6),
                    "actual": round(our_val, 6),
                    "deviation_pct": round(delta, 2),
                })

                print(
                    f"{netuid:>4} {metric:<22} {exp_val:>12.4f} {our_val:>12.4f} "
                    f"{delta:>5.1f}% {status}"
                )

            print("-" * 68)

    # Append to history
    _append_history(all_results, failures)

    print()
    if failures:
        print(f"❌ {len(failures)} FAILURES:")
        for f in failures:
            print(f"   {f}")
        print("\nDo NOT deploy until these are resolved.")
        sys.exit(1)
    else:
        print("✅ ALL METRICS PASS — safe to deploy.")
        sys.exit(0)


def _append_history(results: list[dict], failures: list[str]):
    """Append validation run to JSONL history file."""
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "results": results,
        "pass": len(failures) == 0,
        "failures": failures,
    }
    with open(HISTORY_FILE, "a") as f:
        f.write(json.dumps(entry) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
