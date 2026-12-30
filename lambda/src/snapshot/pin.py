"""Block pin and read-only JSON-RPC client for the Snapshot Spine."""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

DEFAULT_RPC_URL = os.environ.get(
    "SNAPSHOT_RPC_URL", "https://entrypoint-finney.opentensor.ai"
)


@dataclass(frozen=True)
class BlockPin:
    number: int
    hash: str
    timestamp: str
    spec_version: Any

    @property
    def block_number(self) -> int:
        return self.number

    @property
    def block_hash(self) -> str:
        return self.hash

    @property
    def block_timestamp(self) -> str:
        return self.timestamp


class JsonRpcClient:
    """Minimal blocking JSON-RPC client used by the controller/pin code."""

    def __init__(self, url: Optional[str] = None):
        self.url = url or os.environ.get("SNAPSHOT_RPC_URL", DEFAULT_RPC_URL)
        self._counter = 0

    def call(self, method: str, params: Optional[list] = None, block_hash: Optional[str] = None):
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params or [])}
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            body = json.loads(response.read().decode())
        if body.get("error"):
            raise RuntimeError(f"RPC error {method}: {body['error']}")
        return body.get("result")

    def __call__(self, method: str, params: Optional[list] = None, block_hash: Optional[str] = None):
        return self.call(method, params, block_hash)

    def get_finalized_head(self) -> str:
        return self.call("chain_getFinalizedHead")

    def get_header(self, block_hash: Optional[str] = None, block: Optional[str] = None):
        target = block_hash or block
        header = self.call("chain_getHeader", [target] if target else [])
        if not isinstance(header, dict):
            raise RuntimeError(f"unexpected header response: {header!r}")
        return {
            "number": int(header["number"], 16) if isinstance(header["number"], str) else int(header["number"]),
            "hash": target or header.get("hash"),
            "timestamp": int(header["timestamp"], 16) if isinstance(header.get("timestamp"), str) else header.get("timestamp"),
            "spec_version": None,
        }

    get_block_header = get_header

    def get_runtime_version(self, block_hash: Optional[str] = None, block: Optional[str] = None):
        target = block_hash or block
        result = self.call("state_getRuntimeVersion", [target] if target else [])
        return {
            "specVersion": result.get("specVersion"),
            "spec_version": result.get("specVersion"),
            "specName": result.get("specName"),
        }

    def get_block_timestamp(self, block_hash: Optional[str] = None, block: Optional[str] = None):
        """Read Timestamp.Now (u64 milliseconds) at the pinned block hash."""
        target = block_hash or block
        from src.snapshot.protocol import storage_key
        raw = self.call(
            "state_getStorage",
            [storage_key("Timestamp", "Now"), target],
            target,
        )
        if not raw:
            return None
        data = bytes.fromhex(raw[2:] if raw.startswith("0x") else raw)
        return int.from_bytes(data, "little") if data else None

    get_block_timestamp_ms = get_block_timestamp

    def get_active_netuids(self, block_hash: Optional[str] = None, block: Optional[str] = None):
        return self.get_all_subnets_netuid(block_hash=block_hash, block=block)

    def get_all_subnets_netuid(self, block_hash: Optional[str] = None, block: Optional[str] = None):
        """Read SubtensorModule.NetworksAdded keys at the pinned block hash."""
        target = block_hash or block
        from src.snapshot.protocol import storage_key
        prefix = storage_key("SubtensorModule", "NetworksAdded")
        netuids = []
        start_key = None
        while True:
            params = [prefix, 1000, start_key, target]
            keys = self.call("state_getKeysPaged", params, target)
            if not isinstance(keys, list) or not keys:
                break
            for raw_key in keys:
                try:
                    data = bytes.fromhex(raw_key[2:] if raw_key.startswith("0x") else raw_key)
                    netuids.append(int.from_bytes(data[-2:], "little"))
                except Exception:
                    continue
            if len(keys) < 1000:
                break
            start_key = keys[-1]
        return sorted(set(n for n in netuids if 0 <= n < 100000))

    def state_query_storage_at(self, keys: list, block_hash: Optional[str] = None, block: Optional[str] = None):
        target = block_hash or block
        result = self.call("state_queryStorageAt", [list(keys), target], target)
        if not isinstance(result, list):
            return {}
        for item in result:
            if item.get("block") == target:
                return {entry[0]: entry[1] for entry in item.get("changes", [])}
        return {}

    query_storage_at = state_query_storage_at
    state_queryStorageAt = state_query_storage_at

    def get_subnet_emission_weights_v2(self, netuid: int, block_hash: Optional[str] = None,
                                      block: Optional[str] = None):
        import struct
        target = block_hash or block
        raw = self.call(
            "state_call",
            ["SubnetInfoRuntimeApi_get_subnet_emission_weights_v2",
             "0x" + struct.pack("<H", int(netuid)).hex(), target],
            target,
        )
        from src.snapshot.protocol import parse_emission_weights_v2
        return parse_emission_weights_v2(raw)


class _ScaleReader:
    def __init__(self, data: bytes):
        self.data = data
        self.offset = 0

    def take(self, size: int) -> bytes:
        value = self.data[self.offset:self.offset + size]
        self.offset += size
        return value

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return int.from_bytes(self.take(2), "little")

    def compact(self) -> int:
        first = self.u8()
        mode = first & 0b11
        if mode == 0:
            return first >> 2
        if mode == 1:
            return (first >> 2) | (self.u8() << 6)
        if mode == 2:
            return (first >> 2) | (int.from_bytes(self.take(3), "little") << 6)
        return int.from_bytes(self.take((first >> 2) + 4), "little")


def get_rpc(url: Optional[str] = None):
    return JsonRpcClient(url)


def pinned_kwargs(pin: BlockPin) -> dict:
    return {"block": pin.number, "block_hash": pin.hash}


def assert_block(pin: BlockPin, observed: dict) -> None:
    observed_hash = observed.get("hash") or observed.get("block_hash")
    observed_number = observed.get("number", observed.get("block_number"))
    if observed_hash != pin.hash or int(observed_number) != int(pin.number):
        raise ValueError(
            f"block pin violation: expected {pin.number}/{pin.hash}, "
            f"observed {observed_number}/{observed_hash}"
        )


def block_pin_from_header(header: dict, spec_version: Any = None) -> BlockPin:
    timestamp = header.get("timestamp")
    if isinstance(timestamp, (int, float)):
        ts = datetime.fromtimestamp(timestamp / 1000.0, tz=timezone.utc).isoformat()
    elif isinstance(timestamp, str) and timestamp.isdigit():
        ts = datetime.fromtimestamp(int(timestamp) / 1000.0, tz=timezone.utc).isoformat()
    else:
        ts = timestamp
    return BlockPin(
        number=int(header.get("number", header.get("block_number"))),
        hash=header.get("hash") or header.get("block_hash"),
        timestamp=ts,
        spec_version=spec_version if spec_version is not None else header.get("spec_version"),
    )


def active_netuids_at(pin: BlockPin, rpc) -> list[int]:
    getter = getattr(rpc, "get_all_subnets_netuid", None) or getattr(rpc, "get_active_netuids", None)
    if getter is not None:
        netuids = getter(block_hash=pin.hash)
    else:
        from src.snapshot.protocol import storage_key
        netuids = rpc.call(
            "state_getKeysPaged",
            [storage_key("SubtensorModule", "NetworksAdded"), 1000, None, pin.hash],
            pin.hash,
        )
        parsed = []
        for raw_key in netuids or []:
            try:
                data = bytes.fromhex(raw_key[2:] if raw_key.startswith("0x") else raw_key)
                parsed.append(int.from_bytes(data[-2:], "little"))
            except Exception:
                continue
        netuids = parsed
    values = {int(n) for n in (netuids or [])}
    values.add(0)
    return sorted(values)
