"""Check the new math's assumptions against the live chain, for many subnets.

Read-only. Uses public Finney RPC (no AWS). For each subnet it tests:
  1. Emission total per day vs 0.82 x 7200 alpha. The metagraph E is the LAST epoch
     scaled by 7200/tempo, so one snapshot can sit 10-25% off (SN3 0.72, SN51 0.91
     of 0.82 x 7200). Hard-fail only outside 50% to 130%; report the ratio.
  2. Validators (D > 0) receive about 50% of that emission (41% of the 82%).
  3. Root proportion from raw storage is in [0, 1] and matches the engine.
  4. Incentive burn from the owner-hotkey neuron equals the engine's value.
  5. Alpha APR from the engine equals an inline re-derivation and is in a sane range.
  6. Flags earners with zero incentive and zero dividends (unexplained, e.g. SN44).

Usage: source .venv/bin/activate && python scripts/validate_chain_assumptions.py [netuid ...]
Exit code 1 if a hard check fails.
"""

import asyncio
import json
import sys

sys.path.insert(0, "lambda")
from src.chain_values import root_proportion, to_int  # noqa: E402
from src.models.schemas import Neuron  # noqa: E402
from src.processor.metrics import MetricsEngine  # noqa: E402

DEFAULT = [1, 3, 9, 11, 28, 34, 39, 44, 51, 56, 64, 75, 95, 107, 136]


async def check(sub, netuid, tao_root, tao_weight):
    mg = await sub.metagraph(netuid)
    hyper = await sub.get_subnet_hyperparameters(netuid)
    tempo = hyper.tempo
    per_day = 7200.0 / tempo
    n = int(mg.n)

    async def q(fn):
        r = await sub.substrate.query("SubtensorModule", fn, [netuid])
        return getattr(r, "value", r)

    owner_hotkey = str(await q("SubnetOwnerHotkey"))
    alpha_in = to_int(await q("SubnetAlphaIn")) / 1e9
    alpha_out = to_int(await q("SubnetAlphaOut")) / 1e9

    neurons = [
        Neuron(uid=i, hotkey=mg.hotkeys[i], coldkey=mg.coldkeys[i],
               stake=float(mg.S[i]), incentive=min(1.0, float(mg.I[i])),
               emission=float(mg.E[i]) * per_day, consensus=0.0, validator_trust=0.0,
               dividends=min(1.0, float(mg.D[i])), active=True,
               alpha_stake=float(mg.AS[i]), block_at_registration=0)
        for i in range(n)
    ]
    total = sum(x.emission for x in neurons)
    val = [x for x in neurons if x.dividends > 0]
    val_em = sum(x.emission for x in val)
    val_stake = sum(x.alpha_stake for x in val)
    rp_engine = root_proportion(tao_root, tao_weight, alpha_in + alpha_out)
    rp_inline = (tao_root * tao_weight) / (tao_root * tao_weight + alpha_in + alpha_out)
    apr = MetricsEngine.compute_alpha_apr(val_em, val_stake, rp_engine, 0.18)
    inline_gross = (1 - rp_inline) * val_em / val_stake * 365 * 100 if val_stake > 0 else 0.0
    burn = MetricsEngine.compute_incentive_burn(owner_hotkey, neurons)
    owner_idx = list(mg.hotkeys).index(owner_hotkey) if owner_hotkey in mg.hotkeys else None
    inline_burn = float(mg.I[owner_idx]) if owner_idx is not None else 0.0
    ghosts = sum(1 for x in neurons if x.emission > 0 and x.incentive == 0 and x.dividends == 0)

    hard = []
    ratio = total / (0.82 * 7200)
    if not 0.5 <= ratio <= 1.3:
        hard.append(f"emission total ratio {ratio:.2f}")
    if not 0.0 <= rp_engine <= 1.0 or abs(rp_engine - rp_inline) > 1e-9:
        hard.append("root proportion mismatch")
    if abs(burn["burn_share"] - min(1.0, inline_burn)) > 1e-3:
        hard.append("burn mismatch")
    if abs(apr["gross_percent"] - inline_gross) > 1e-6 * max(1.0, inline_gross):
        hard.append("APR mismatch")
    if not 0.0 <= apr["gross_percent"] < 500:
        hard.append(f"APR out of range {apr['gross_percent']:.0f}")
    soft = []
    if abs(ratio - 1.0) > 0.05:
        soft.append(f"epoch emission is {ratio:.2f} of nominal")
    share = val_em / total if total else 0
    if not 0.45 <= share <= 0.55:
        soft.append(f"validator share {share:.2f} (expected 0.50)")
    if ghosts:
        soft.append(f"{ghosts} earners with zero incentive and zero dividends")
    return {
        "netuid": netuid, "block": int(mg.block), "root_prop_pct": round(rp_engine * 100, 2),
        "burn": burn["burn_share"], "gross_apr": round(apr["gross_percent"], 1),
        "net_apr": round(apr["net_percent"], 1), "val_share": round(share, 3),
        "hard": hard, "soft": soft,
    }


async def main(netuids):
    import bittensor
    results = []
    async with bittensor.AsyncSubtensor() as sub:
        r = await sub.substrate.query("SubtensorModule", "SubnetTAO", [0])
        tao_root = to_int(r) / 1e9
        w = await sub.substrate.query("SubtensorModule", "TaoWeight", [])
        tao_weight = to_int(w) / 18446744073709551615
        print(f"tao_root={tao_root:,.0f} tao_weight={tao_weight:.4f}")
        for nu in netuids:
            try:
                results.append(await check(sub, nu, tao_root, tao_weight))
            except Exception as e:  # report and continue
                results.append({"netuid": nu, "hard": [f"error: {e}"], "soft": []})
    print(f"{'SN':>4} {'rootP%':>7} {'burn':>5} {'grossAPR':>8} {'netAPR':>7} {'valShare':>8}  result")
    bad = 0
    for x in results:
        status = "FAIL " + "; ".join(x["hard"]) if x["hard"] else "ok"
        if x["soft"]:
            status += "  [note: " + "; ".join(x["soft"]) + "]"
        bad += bool(x["hard"])
        print(f"{x['netuid']:>4} {x.get('root_prop_pct', '-'):>7} {x.get('burn', '-'):>5} "
              f"{x.get('gross_apr', '-'):>8} {x.get('net_apr', '-'):>7} {x.get('val_share', '-'):>8}  {status}")
    json.dump(results, open("output/chain-assumptions.json", "w"), indent=1)
    print(f"\n{len(results) - bad}/{len(results)} subnets pass hard checks")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    asyncio.run(main([int(a) for a in sys.argv[1:]] or DEFAULT))
