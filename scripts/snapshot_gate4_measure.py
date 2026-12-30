#!/usr/bin/env python3
"""Gate 4 Snapshot Spine live measurement harness (read-only, public RPC).

Commands:
  light    pin + light protocol build at the finalized head, with RPC count,
           timing, peak RSS, validation, and the required-presence check.
  worker   real bittensor SDK worker fetch for SN24/SN1 at the pinned block.
  oldblock >=5h-old block state read via primary then archive, plus v2 at
           concurrency 10.
  all      light + worker + oldblock in one process per phase.

No AWS credentials, S3, DynamoDB, or writes are used. Payloads are saved under
output/ (gitignored) so the worker phase can reuse the exact pinned protocol.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import resource
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lambda" / "src"))
sys.path.insert(0, str(ROOT / "lambda"))

from src.snapshot import ids, protocol  # noqa: E402
from src.snapshot.controller import _pin_block  # noqa: E402
from src.snapshot.pin import JsonRpcClient, active_netuids_at  # noqa: E402

ARCHIVE_URL = "https://archive.chain.opentensor.ai"


class CountingRpc(JsonRpcClient):
    def __init__(self, url=None):
        super().__init__(url)
        self.calls = []

    def call(self, method, params=None, block_hash=None):
        self.calls.append(method)
        return super().call(method, params, block_hash)


def rss_mb() -> float:
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(value / (1024 * 1024), 1) if sys.platform == "darwin" else round(value / 1024, 1)


def payload_paths():
    return ROOT / "output" / "snapshot-gate4-protocol.json", ROOT / "output" / "snapshot-gate4-meta.json"


def dump(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True, default=str))


def light(args) -> dict:
    rpc = CountingRpc(args.rpc)
    t0 = time.perf_counter()
    pin = _pin_block(rpc)
    pin_elapsed = time.perf_counter() - t0
    netuids = active_netuids_at(pin, rpc)
    active_elapsed = time.perf_counter() - t0
    now = datetime.now(timezone.utc)
    cycle_key = ids.cycle_key(now)
    snapshot_id = ids.make_snapshot_id(cycle_key, pin.number)
    created_at = now.isoformat()
    payload = protocol.build_protocol_snapshot(
        rpc, pin.number, pin.hash, snapshot_id, cycle_key, netuids,
        captured_at=created_at, block_timestamp=pin.timestamp,
        spec_version=pin.spec_version)
    build_elapsed = time.perf_counter() - t0
    snapshot = {
        "snapshot_id": snapshot_id, "cycle_key": cycle_key,
        "cycle_date": ids.cycle_date(cycle_key), "created_at": created_at,
        "block_number": pin.number, "block_hash": pin.hash,
        "block_timestamp": pin.timestamp, "spec_version": pin.spec_version,
        "expected_netuids": netuids,
    }
    findings = protocol.validate_protocol_snapshot(
        payload, expected_block_hash=pin.hash, expected_block_number=pin.number,
        snapshot=snapshot, expected_netuids=netuids)
    by_netuid = {int(r["netuid"]): r for r in payload.get("subnets", [])}
    missing_weight = [n for n in netuids if n != 0 and by_netuid.get(n, {}).get("emission_weights") is None]
    missing_burn = [n for n in netuids if n != 0 and (by_netuid.get(n, {}).get("incentive_burn") or {}).get("status") != "measured"]
    missing_enabled = [n for n in netuids if (by_netuid.get(n, {}) or {}).get("subnet_emission_enabled") is None]
    root = by_netuid.get(0, {})
    root_v2 = None
    root_v2_error = None
    try:
        root_v2 = rpc.get_subnet_emission_weights_v2(0, block_hash=pin.hash)
    except Exception as exc:  # report, do not hide
        root_v2_error = str(exc)
    calls = list(rpc.calls)
    result = {
        "command": "light", "rpc_url": rpc.url,
        "pin": {"number": pin.number, "hash": pin.hash, "timestamp": pin.timestamp,
                "spec_version": pin.spec_version},
        "expected_count": len(netuids), "expected_netuids": netuids,
        "pin_elapsed_s": round(pin_elapsed, 3),
        "active_elapsed_s": round(active_elapsed, 3),
        "build_total_s": round(build_elapsed, 3),
        "peak_rss_mb": rss_mb(),
        "rpc_call_count": len(calls), "rpc_calls": calls,
        "protocol_sha256": protocol.protocol_sha256(payload),
        "protocol_gzip_bytes": len(protocol.canonical_protocol_bytes(payload)),
        "validation_findings": findings,
        "required_presence": {
            "missing_weights_excluding_root": missing_weight,
            "missing_measured_burn_excluding_root": missing_burn,
            "missing_emission_enabled": missing_enabled,
            "root_weights_present": root.get("emission_weights") is not None,
            "root_burn_status": (root.get("incentive_burn") or {}).get("status"),
            "root_burn_reason": (root.get("incentive_burn") or {}).get("reason_code"),
            "root_v2_present": root_v2 is not None,
            "root_v2_keys": sorted(root_v2) if isinstance(root_v2, dict) else type(root_v2).__name__,
            "root_v2_error": root_v2_error,
        },
    }
    protocol_out, meta_out = payload_paths()
    protocol_out.write_text(json.dumps(payload, sort_keys=True))
    dump(meta_out, {k: v for k, v in result.items() if k != "expected_netuids"} | {
        "expected_netuids": netuids, "cycle_key": cycle_key,
        "snapshot_id": snapshot_id, "created_at": created_at,
    })
    dump(ROOT / "output" / f"snapshot-gate4-light-{pin.number}.json", result)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(json.dumps({k: v for k, v in result.items() if k not in ("expected_netuids", "rpc_calls")}, indent=2, sort_keys=True))
    return result


def worker(args) -> dict:
    from src.snapshot import worker as worker_mod
    _, meta_out = payload_paths()
    protocol_out, _ = payload_paths()
    meta = json.loads(meta_out.read_text())
    payload = json.loads(protocol_out.read_text())
    from src.snapshot.pin import BlockPin
    pin = BlockPin(number=meta["pin"]["number"], hash=meta["pin"]["hash"],
                   timestamp=meta["pin"]["timestamp"], spec_version=meta["pin"]["spec_version"])
    snapshot = {
        "snapshot_id": meta["snapshot_id"], "cycle_key": meta["cycle_key"],
        "cycle_date": ids.cycle_date(meta["cycle_key"]), "created_at": meta["created_at"],
        "block_number": pin.number, "block_hash": pin.hash,
        "block_timestamp": pin.timestamp, "spec_version": pin.spec_version,
    }
    results = []
    for netuid in [int(n) for n in args.netuids]:
        t0 = time.perf_counter()
        error = None
        docs = None
        qualities = None
        try:
            fetched = asyncio.run(worker_mod.fetch_subnet(pin, netuid, snapshot, payload))
            if isinstance(fetched, tuple) and len(fetched) == 2:
                docs, qualities = fetched
            else:
                docs = fetched
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        entry = {
            "netuid": netuid,
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "error": error,
        }
        if docs is not None:
            entry["families"] = sorted(docs.keys()) if isinstance(docs, dict) else None
            entry["family_json_chars"] = {
                key: len(json.dumps(value)) for key, value in docs.items()
            } if isinstance(docs, dict) else None
            entry["qualities"] = qualities
        results.append(entry)
    result = {
        "command": "worker", "block_number": pin.number, "block_hash": pin.hash,
        "async_subtensor_module": getattr(worker_mod.AsyncSubtensor, "__module__", None),
        "peak_rss_mb": rss_mb(), "results": results,
    }
    dump(ROOT / "output" / f"snapshot-gate4-worker-{pin.number}.json", result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return result


def _read_at(url: str, block_hash: str, netuids: list[int], v2: bool) -> dict:
    from src.snapshot.protocol import storage_key
    rpc = CountingRpc(url)
    out = {"rpc_url": url, "block_hash": block_hash}
    t0 = time.perf_counter()
    try:
        header = rpc.get_header(block_hash=block_hash)
        out["header"] = header
        ts = rpc.call("state_getStorage",
                      [storage_key("Timestamp", "Now"), block_hash], block_hash)
        out["timestamp_storage_present"] = bool(ts)
        out["timestamp_ms"] = int.from_bytes(bytes.fromhex(ts[2:]), "little") if ts else None
        out["state_read_ok"] = bool(ts)
    except Exception as exc:
        out["state_read_ok"] = False
        out["error"] = f"{type(exc).__name__}: {exc}"
    out["state_read_elapsed_s"] = round(time.perf_counter() - t0, 3)
    if v2:
        def call(n):
            try:
                return {"netuid": n, "ok": True,
                        "weights": rpc.get_subnet_emission_weights_v2(n, block_hash=block_hash)}
            except Exception as exc:
                return {"netuid": n, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        t1 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=10) as pool:
            v2_results = list(pool.map(call, netuids))
        out["v2_concurrency_10_elapsed_s"] = round(time.perf_counter() - t1, 3)
        out["v2_concurrency_10"] = v2_results
    return out


def oldblock(args) -> dict:
    rpc = JsonRpcClient(args.rpc)
    head_hash = rpc.get_finalized_head()
    head = rpc.get_header(block_hash=head_hash)
    old_number = max(0, int(head["number"]) - int(args.blocks))
    old_hash = rpc.call("chain_getBlockHash", [old_number])
    if not old_hash:
        raise RuntimeError(f"no block hash for {old_number}")
    active_error = None
    try:
        active_at_old = set(rpc.get_all_subnets_netuid(block_hash=old_hash))
    except Exception as exc:
        active_error = f"{type(exc).__name__}: {exc}"
        try:
            active_at_old = set(JsonRpcClient(args.archive).get_all_subnets_netuid(block_hash=old_hash))
        except Exception as archive_exc:
            active_at_old = {0, 1, 2, 24, 35, 44, 62, 109, 144, 146}
            active_error += f"; archive active-set error: {archive_exc}"
    preferred = [0, 1, 2, 24, 35, 44, 62, 109, 144, 146]
    netuids = [n for n in preferred if n in active_at_old]
    for n in sorted(active_at_old):
        if len(netuids) >= 10:
            break
        if n not in netuids:
            netuids.append(n)
    primary = _read_at(rpc.url, old_hash, netuids, args.v2)
    archive = None
    archive_error = None
    if args.archive:
        try:
            archive = _read_at(args.archive, old_hash, netuids, args.v2)
        except Exception as exc:
            archive_error = f"{type(exc).__name__}: {exc}"
    result = {
        "command": "oldblock", "head_number": head["number"], "head_hash": head_hash,
        "old_number": old_number, "old_hash": old_hash,
        "age_blocks": int(head["number"]) - old_number,
        "primary_active_set_error": active_error,
        "primary": primary, "archive": archive, "archive_error": archive_error,
    }
    dump(ROOT / "output" / f"snapshot-gate4-oldblock-{old_number}.json", result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["light", "worker", "oldblock", "all"])
    parser.add_argument("--rpc", default=None)
    parser.add_argument("--archive", default=ARCHIVE_URL)
    parser.add_argument("--blocks", type=int, default=1500)
    parser.add_argument("--netuids", nargs="+", default=["24", "1"])
    parser.add_argument("--no-v2", dest="v2", action="store_false")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.command in ("light", "all"):
        light(args)
    if args.command in ("worker", "all"):
        worker(args)
    if args.command in ("oldblock", "all"):
        oldblock(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
