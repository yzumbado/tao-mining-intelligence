"""Offline tests for scripts/protocol_snapshot.py.

Covers the hand-written SCALE readers and the pinned-block snapshot assembly
with a fake JSON-RPC endpoint. No network or snapshot output file is read.
"""

from __future__ import annotations

import struct

import pytest

from scripts import protocol_snapshot as snap


ONE = 1 << 64
U128 = 1 << 128
BLOCK_NUMBER = 100
BLOCK_HASH = "0x" + "ab" * 32

SN_PARTS = [0, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]
ROOT_BASELINE = 1026471572854013951


def _compact(value: int) -> bytes:
    if value < 64:
        return bytes([value << 2])
    if value < 1 << 14:
        return ((value << 2) | 1).to_bytes(2, "little")
    if value < 1 << 30:
        return ((value << 2) | 2).to_bytes(4, "little")
    raw = value.to_bytes(max(4, (value.bit_length() + 7) // 8), "little")
    return bytes([((len(raw) - 4) << 2) | 3]) + raw


# ---------------------------------------------------------------------------
# ScaleReader
# ---------------------------------------------------------------------------


class TestScaleReader:
    @pytest.mark.parametrize("value", [
        0, 1, 63, 64, 16383, 16384, (1 << 30) - 1, 1 << 30,
        (1 << 64) - 1,
    ])
    def test_compact_all_modes_round_trip(self, value):
        reader = snap.ScaleReader(_compact(value))
        assert reader.compact() == value
        assert reader.remaining == 0

    def test_unsigned_and_signed_integers(self):
        assert snap.ScaleReader(b"\x05").u8() == 5
        assert snap.ScaleReader(b"\x34\x12").u16() == 0x1234
        assert snap.ScaleReader((7).to_bytes(8, "little")).u64() == 7
        assert snap.ScaleReader(ONE.to_bytes(16, "little")).u128() == ONE
        assert snap.ScaleReader((-5).to_bytes(16, "little", signed=True)).i128() == -5

    def test_bool_rejects_non_binary_values(self):
        assert snap.ScaleReader(b"\x01").boolean() is True
        assert snap.ScaleReader(b"\x00").boolean() is False
        with pytest.raises(ValueError):
            snap.ScaleReader(b"\x02").boolean()

    def test_truncated_payload_raises(self):
        with pytest.raises(ValueError):
            snap.ScaleReader(b"\x01").u64()

    def test_hex_bytes_accepts_prefixed_and_plain(self):
        assert snap._hex_bytes("0x0102") == b"\x01\x02"
        assert snap._hex_bytes("0102") == b"\x01\x02"


# ---------------------------------------------------------------------------
# SCALE encoders for the v602 runtime API return types
# ---------------------------------------------------------------------------


def _enc_flow_params(*, start_block=9750434, price_gate=True, flow_gate=False,
                     lam=ONE, decay=432000, maturity=216000, bar_rank=48,
                     bar_quantile=13835058055282163712, exponent=3 * ONE,
                     temperature=50 * ONE, burn_bonus=0, lock_bonus=0,
                     short_hold=50400, cover_cap=10000, pending_cover=10000):
    out = bytearray()
    if start_block is None:
        out += b"\x00"
    else:
        out += b"\x01" + struct.pack("<Q", start_block)
    out += bytes([1 if price_gate else 0, 1 if flow_gate else 0])
    out += lam.to_bytes(16, "little")
    out += struct.pack("<QQH", decay, maturity, bar_rank)
    out += bar_quantile.to_bytes(16, "little")
    out += exponent.to_bytes(16, "little")
    out += temperature.to_bytes(16, "little")
    out += struct.pack("<QQQQQ", burn_bonus, lock_bonus, short_hold,
                       cover_cap, pending_cover)
    return "0x" + out.hex()


def _enc_credited(rows):
    out = bytearray(_compact(len(rows)))
    for netuid, n, ubits, rbits, rank in rows:
        out += struct.pack("<H", netuid)
        out += n.to_bytes(16, "little", signed=True)
        out += ubits.to_bytes(16, "little")
        out += rbits.to_bytes(16, "little", signed=True)
        out += struct.pack("<H", rank)
    return "0x" + out.hex()


def _enc_gate_rows(rows):
    out = bytearray(_compact(len(rows)))
    for row in rows:
        out += struct.pack("<H", row["netuid"])
        for field in ("raw_price", "unmatured_u", "initial_funding_u",
                      "effective_price", "price_gate_mult"):
            out += int(row[field]).to_bytes(16, "little")
        out += struct.pack("<H", row["flow_rank"])
        out += int(row["flow_gate_mult"]).to_bytes(16, "little")
        out += int(row["final_weight"]).to_bytes(16, "little")
    return "0x" + out.hex()


def _enc_weights_v2(netuid, parts, baseline=ROOT_BASELINE, root_share=ROOT_BASELINE,
                    lease=False, gamma=()):
    out = bytearray(b"\x01")
    out += _compact(netuid)
    out += _compact(len(parts))
    for part in parts:
        out += _compact(part)
    for part in parts:                       # named burn..miner slots
        out += _compact(part)
    out += _compact(baseline)
    out += _compact(root_share)
    out += b"\x01" if lease else b"\x00"
    out += _compact(len(gamma))
    for target, share in gamma:
        out += _compact(target) + _compact(share)
    return "0x" + out.hex()


def _enc_weights_vec(parts):
    return "0x" + (_compact(len(parts)) + b"".join(
        p.to_bytes(8, "little") for p in parts)).hex()


def _enc_flow_unmatured(decay=ONE, maturity=2 * ONE, withheld=3 * ONE,
                       covers=4 * ONE, new_covers=5):
    out = (decay.to_bytes(16, "little") + maturity.to_bytes(16, "little")
           + withheld.to_bytes(16, "little") + covers.to_bytes(16, "little")
           + struct.pack("<Q", new_covers))
    return "0x" + out.hex()


def _enc_initial_funding(amount=123_000_000_000, decay=ONE, maturity=2 * ONE):
    return "0x" + (struct.pack("<Q", amount) + decay.to_bytes(16, "little")
                   + maturity.to_bytes(16, "little")).hex()


# ---------------------------------------------------------------------------
# Runtime API payload parsers
# ---------------------------------------------------------------------------


class TestParseFlowParams:
    def test_decodes_the_v602_field_order(self):
        out = snap._parse_flow_params(_enc_flow_params())

        assert out["flow_gate_enabled"] is False
        assert out["price_gate_enabled"] is True
        assert out["flow_price_maturity_lambda"] == pytest.approx(1.0)
        assert out["flow_gate_temperature"] == pytest.approx(50.0)
        assert out["emission_bar_rank"] == 48
        assert out["emission_bar_quantile"] == pytest.approx(0.75)
        assert out["emission_gate_exponent"] == pytest.approx(3.0)
        assert out["flow_decay_rate"] == 432000
        assert out["flow_maturity_rate"] == 216000
        assert out["flow_start_block"] == 9750434
        assert out["flow_short_min_hold"] == 50400
        assert out["flow_cover_cap_bps"] == 10000
        assert out["flow_pending_cover_bps"] == 10000

    def test_start_block_option_none(self):
        assert snap._parse_flow_params(_enc_flow_params(start_block=None))[
            "flow_start_block"] is None

    def test_trailing_bytes_are_rejected(self):
        with pytest.raises(ValueError, match="trailing"):
            snap._parse_flow_params(_enc_flow_params() + "00")

    def test_different_bool_flags_are_not_swapped(self):
        out = snap._parse_flow_params(
            _enc_flow_params(price_gate=False, flow_gate=True))
        assert out["price_gate_enabled"] is False
        assert out["flow_gate_enabled"] is True


class TestParseCreditedFlows:
    def test_decodes_rows_and_units(self):
        rows = [
            (1, -1_000_000_000, 2_000_000_000 * ONE, (-3_000_000_000) << 32, 1),
            (2, 5_000_000_000, 1_000_000_000 * ONE, 4_000_000_000 << 32, 2),
        ]
        out = snap._parse_credited_flows(_enc_credited(rows))

        assert [row["netuid"] for row in out] == [1, 2]
        assert out[0]["flow_net_tao"] == pytest.approx(-1.0)
        assert out[0]["unmatured_rao"] == pytest.approx(2_000_000_000)
        assert out[0]["credited_flow_tao"] == pytest.approx(-3.0)
        assert out[0]["flow_rank"] == 1
        assert out[1]["credited_flow_tao"] == pytest.approx(4.0)

    def test_large_vector_uses_multi_byte_compact_length(self):
        rows = [(n, n, ONE, n << 32, n) for n in range(1, 144)]
        out = snap._parse_credited_flows(_enc_credited(rows))
        assert len(out) == 143
        assert out[-1]["netuid"] == 143

    def test_trailing_bytes_are_rejected(self):
        rows = [(1, 0, 0, 0, 0)]
        with pytest.raises(ValueError, match="trailing"):
            snap._parse_credited_flows(_enc_credited(rows) + "00")


class TestParseGateInfos:
    def test_decodes_in_struct_field_order(self):
        raw = [{
            "netuid": 1,
            "raw_price": ONE,
            "unmatured_u": 2 * ONE,
            "initial_funding_u": 3 * ONE,
            "effective_price": ONE // 2,
            "price_gate_mult": ONE // 4,
            "flow_rank": 9,
            "flow_gate_mult": ONE,
            "final_weight": ONE // 100,
        }]
        out = snap._parse_gate_infos(_enc_gate_rows(raw))[0]
        assert out["netuid"] == 1
        assert out["raw_price"] == pytest.approx(1.0)
        assert out["unmatured_u_rao"] == pytest.approx(2.0)
        assert out["initial_funding_u_rao"] == pytest.approx(3.0)
        assert out["effective_price"] == pytest.approx(0.5)
        assert out["price_gate_mult"] == pytest.approx(0.25)
        assert out["flow_rank"] == 9
        assert out["flow_gate_mult"] == pytest.approx(1.0)
        assert out["final_weight"] == pytest.approx(0.01)

    def test_trailing_bytes_are_rejected(self):
        one = {
            "netuid": 1, "raw_price": ONE, "unmatured_u": 0,
            "initial_funding_u": 0, "effective_price": ONE,
            "price_gate_mult": ONE, "flow_rank": 1,
            "flow_gate_mult": ONE, "final_weight": ONE,
        }
        with pytest.raises(ValueError, match="trailing"):
            snap._parse_gate_infos(_enc_gate_rows([one]) + "00")


class TestParseEmissionWeights:
    def test_v2_payload_round_trip(self):
        raw = _enc_weights_v2(1, SN_PARTS, gamma=[(51, 1000)], lease=True)
        out = snap._parse_emission_weights_v2(raw)
        assert out["parts"] == SN_PARTS
        assert out["created_via_lease"] is True
        assert out["gamma_shares"] == [{"netuid": 51,
                                        "share": pytest.approx(1000 / ((1 << 64) - 1))}]

    def test_absent_option_decodes_to_none(self):
        assert snap._parse_emission_weights_v2("0x00") is None

    def test_storage_vector(self):
        assert snap._parse_emission_weights_vec(_enc_weights_vec(SN_PARTS)) == SN_PARTS

    def test_trailing_bytes_are_rejected(self):
        raw = _enc_weights_v2(1, SN_PARTS)
        with pytest.raises(ValueError, match="trailing"):
            snap._parse_emission_weights_v2(raw + "00")


class TestParseStorageStructures:
    def test_flow_unmatured(self):
        out = snap._parse_flow_unmatured(_enc_flow_unmatured())
        assert out["last_decay_clock"] == pytest.approx(1.0)
        assert out["last_maturity_clock"] == pytest.approx(2.0)
        assert out["withheld_rao"] == pytest.approx(3.0)
        assert out["covers_rao"] == pytest.approx(4.0)
        assert out["new_covers_rao"] == 5

    def test_initial_funding(self):
        out = snap._parse_initial_funding(_enc_initial_funding())
        assert out["amount_rao"] == 123_000_000_000
        assert out["amount_tao"] == pytest.approx(123.0)
        assert out["decay_clock"] == pytest.approx(1.0)
        assert out["maturity_clock"] == pytest.approx(2.0)

    def test_bool_storage_absent_means_true(self):
        assert snap._decode_bool_storage(None) is True
        assert snap._decode_bool_storage("0x01") is True
        assert snap._decode_bool_storage("0x00") is False


# ---------------------------------------------------------------------------
# Pinned-block storage selection and a full fake-RPC snapshot
# ---------------------------------------------------------------------------


class TestQueryStorageAt:
    def test_requires_the_requested_block(self, monkeypatch):
        monkeypatch.setattr(snap, "rpc", lambda url, method, params: [
            {"block": "0xdead", "changes": []},
        ])
        with pytest.raises(snap.RpcError, match="different block|did not answer|pinned"):
            snap._query_storage_at("u", ["0x01"], BLOCK_HASH)

    def test_selects_the_matching_entry(self, monkeypatch):
        def fake(url, method, params):
            assert params[1] == BLOCK_HASH
            return [{"block": "0xother", "changes": [["0xbad", "0xbad"]]},
                    {"block": BLOCK_HASH,
                     "changes": [["0x01", "0x02"], ["0x03", "0x04"]]}]

        monkeypatch.setattr(snap, "rpc", fake)
        out = snap._query_storage_at("u", ["0x01", "0x03"], BLOCK_HASH)
        assert out == {"0x01": "0x02", "0x03": "0x04"}


class _FakeChain:
    """Fake JSON-RPC endpoint serving the pinned-block snapshot assembly."""

    def __init__(self, *, flow_rows=None, gate_rows=None, weights_v2=None,
                 flow_params_hex=None):
        self.flow_rows = flow_rows if flow_rows is not None else [
            (1, -1_000_000_000, 2_000_000_000 * ONE, (-3_000_000_000) << 32, 1),
            (2, 5_000_000_000, 1_000_000_000 * ONE, 4_000_000_000 << 32, 2),
        ]
        self.gate_rows = gate_rows if gate_rows is not None else [{
            "netuid": 1, "raw_price": ONE, "unmatured_u": 0,
            "initial_funding_u": 0, "effective_price": ONE,
            "price_gate_mult": ONE, "flow_rank": 1,
            "flow_gate_mult": ONE, "final_weight": ONE // 2,
        }]
        self.weights_v2 = weights_v2 if weights_v2 is not None else {
            1: _enc_weights_v2(1, SN_PARTS),
            2: _enc_weights_v2(2, SN_PARTS),
        }
        self.flow_params_hex = flow_params_hex or _enc_flow_params()
        self.storage = self._make_storage()
        self.calls = []

    def _make_storage(self):
        def key(item, netuid=None):
            return snap.storage_key("SubtensorModule", item, netuid)

        out = {
            key("EmissionGateBar"): "0x" + (12345).to_bytes(16, "little").hex(),
            key("BlockEmission"): "0x" + (1_000_000_000).to_bytes(8, "little").hex(),
        }
        for netuid in (1, 2):
            out[key("SubnetEmissionWeights", netuid)] = _enc_weights_vec(SN_PARTS)
            out[key("FlowNet", netuid)] = "0x" + (-1_000_000_000).to_bytes(
                16, "little", signed=True).hex()
            out[key("FlowUnmatured", netuid)] = _enc_flow_unmatured()
            out[key("SubnetEmissionEnabled", netuid)] = "0x01"
        out[key("SubnetEmissionEnabled", 2)] = "0x00"
        out[key("SubnetInitialFunding", 1)] = _enc_initial_funding()
        return out

    def __call__(self, url, method, params=None):
        params = params or []
        self.calls.append((method, params))
        if method == "chain_getHeader":
            return {"number": hex(BLOCK_NUMBER)}
        if method == "chain_getBlockHash":
            return BLOCK_HASH
        if method == "state_getRuntimeVersion":
            return {"specVersion": 602, "specName": "node-subtensor",
                    "implName": "substrate", "implVersion": "0",
                    "transactionVersion": 1, "stateVersion": 1}
        if method == "state_getStorage":
            return "0x" + (1766570000000).to_bytes(8, "little").hex()
        if method == "state_queryStorageAt":
            keys, block_hash = params
            assert block_hash == BLOCK_HASH
            return [{"block": block_hash,
                     "changes": [[k, self.storage[k]] for k in keys
                                 if k in self.storage]}]
        if method == "state_call":
            name = params[0]
            assert params[2] == BLOCK_HASH
            if name.endswith("get_flow_params"):
                return self.flow_params_hex
            if name.endswith("get_all_credited_flow"):
                return _enc_credited(self.flow_rows)
            if name.endswith("get_all_emission_gate_info"):
                return _enc_gate_rows(self.gate_rows)
            if name.endswith("get_block_emission"):
                return "0x" + (500_000_000).to_bytes(8, "little").hex()
            if name.endswith("get_subnet_emission_weights_v2"):
                # The call data is a SCALE u16 (little-endian), not a hex string
                # of the decimal netuid.
                netuid = int.from_bytes(bytes.fromhex(params[1][2:]), "little")
                return self.weights_v2[netuid]
        raise AssertionError(f"unexpected rpc {method} {params[0] if params else ''}")


class TestBuildSnapshotWithFakeRpc:
    def test_assembles_records_summary_and_gate_state(self, monkeypatch):
        fake = _FakeChain()
        monkeypatch.setattr(snap, "rpc", fake)

        s = snap.build_snapshot("mock://rpc")

        assert s["schema_version"] == "1.0.0"
        assert s["block_number"] == BLOCK_NUMBER
        assert s["block_hash"] == BLOCK_HASH
        assert s["spec_version"] == 602
        assert [r["netuid"] for r in s["subnets"]] == [1, 2]

        one, two = s["subnets"]
        assert one["emission_weights"]["parts"] == SN_PARTS
        assert one["credited_flow"]["flow_rank"] == 1
        assert one["emission_gate_info"]["netuid"] == 1
        assert one["subnet_emission_enabled"] is True
        assert one["subnet_initial_funding"]["amount_rao"] == 123_000_000_000
        assert one["flow_net_storage_rao"] == -1_000_000_000
        assert one["flow_unmatured_storage"]["withheld_rao"] == pytest.approx(3.0)

        assert two["emission_gate_info"] is None
        assert two["subnet_emission_enabled"] is False
        assert two["subnet_initial_funding"] is None
        assert two["credited_flow"]["flow_rank"] == 2

        summary = s["summary"]
        assert summary["subnet_count"] == 2
        assert summary["emission_gate_info_count"] == 1
        assert summary["emission_gate_info_missing_netuids"] == [2]
        assert summary["subnet_emission_enabled_false_count"] == 1
        assert summary["flow_ranked_count"] == 2
        assert summary["positive_credited_flow_count"] == 1
        assert summary["negative_credited_flow_count"] == 1

        gs = s["gate_state"]
        assert gs["flow_gate_enabled"] is False
        assert gs["price_gate_enabled"] is True
        assert gs["block_emission_tao"] == pytest.approx(0.5)
        assert gs["block_emission_storage_tao"] == pytest.approx(1.0)
        assert gs["block_emission_storage_stale"] is True
        assert gs["emission_gate_bar"] == pytest.approx(12345 / ONE)

        assert "subnets[].emission_weights.parts" in s["sources"]
        assert "subnets[].credited_flow.flow_rank" in s["sources"]

    def test_snapshot_netuids_come_from_the_credited_flow_rows(self, monkeypatch):
        fake = _FakeChain()
        fake.gate_rows = list(fake.gate_rows) + [{
            "netuid": 99, "raw_price": ONE, "unmatured_u": 0,
            "initial_funding_u": 0, "effective_price": ONE,
            "price_gate_mult": ONE, "flow_rank": 3,
            "flow_gate_mult": ONE, "final_weight": 0,
        }]
        monkeypatch.setattr(snap, "rpc", fake)

        s = snap.build_snapshot("mock://rpc")
        assert [r["netuid"] for r in s["subnets"]] == [1, 2]
        assert "99" not in s["summary"]["emission_gate_info_missing_netuids"]

    def test_storage_and_runtime_weight_mismatch_aborts(self, monkeypatch):
        fake = _FakeChain()
        wrong = list(SN_PARTS)
        wrong[4] += 1
        fake.weights_v2[1] = _enc_weights_v2(1, wrong)
        monkeypatch.setattr(snap, "rpc", fake)

        with pytest.raises(snap.RpcError, match="mismatch"):
            snap.build_snapshot("mock://rpc")

    def test_duplicate_netuid_in_credited_flow_aborts(self, monkeypatch):
        fake = _FakeChain()
        fake.flow_rows = fake.flow_rows + [fake.flow_rows[0]]
        monkeypatch.setattr(snap, "rpc", fake)

        with pytest.raises(snap.RpcError, match="duplicate"):
            snap.build_snapshot("mock://rpc")
