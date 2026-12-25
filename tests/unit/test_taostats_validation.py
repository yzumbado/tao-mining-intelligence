"""Offline tests for scripts/validate_taostats.py (R5, design 4).

Black-box CLI tests use tests/fixtures/taostats-validation-2026-12-24.json.
No test performs network I/O; socket/urlopen are poisoned in the offline helper.
"""

from __future__ import annotations

import copy
import json
import socket
import sys
from pathlib import Path

import pytest

from scripts import validate_taostats as vt


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "taostats-validation-2026-12-24.json"
BASE = json.loads(FIXTURE.read_text())


def _fixture():
    return copy.deepcopy(BASE)


def _aligned():
    """Delta 0, shared block hash, provider numbers equal to the snapshot."""
    f = _fixture()
    f["provider"]["block_number"] = f["snapshot"]["block_number"]
    f["provider"]["block_hash"] = f["snapshot"]["block_hash"]
    f["provider"]["block_timestamp"] = f["snapshot"]["block_timestamp"]
    for row in f["rows"]:
        snap = row["snapshot"]
        prov = row["provider"]
        prov["subnet_emission_enabled"] = snap["subnet_emission_enabled"]
        prov["emission_shares"] = dict(snap["emission_shares"])
        prov["etao_split"] = dict(snap["etao_split"])
        prov["tao_emission_total"] = snap["final_weight"] * 0.5 * 7200
        prov["tao_emission_total_pct"] = snap["final_weight"] * 100
        prov["incentive_burn_pct"] = snap["incentive_burn"]["burn_share"] * 100
    return f


def _run(tmp_path, fixture_path=FIXTURE, extra=(), monkeypatch=None):
    out = tmp_path / "report.json"
    argv = ["--offline", str(fixture_path), "--out", str(out), *extra]
    rc = vt.main(argv)
    report = json.loads(out.read_text())
    return rc, report


def _run_fixture(tmp_path, fixture, extra=()):
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(fixture))
    return _run(tmp_path, path, extra)


def _walk(obj):
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk(value)


def _statuses(report):
    values = set()
    for node in _walk(report):
        if not isinstance(node, dict):
            continue
        for k, v in node.items():
            if isinstance(v, str) and k.lower() in (
                    "status", "overall", "overall_status", "verdict", "result",
                    "severity"):
                values.add(v.upper())
    return values


def _has_fail(report):
    return "FAIL" in _statuses(report) or '"FAIL"' in json.dumps(report).upper()


def _has_abort(report):
    return "ABORT" in _statuses(report) or '"ABORT"' in json.dumps(report).upper()


def _has_warn(report):
    return "WARN" in _statuses(report) or "WARN" in json.dumps(report).upper()


class _NoNetwork:
    """Poison every socket/urlopen path for the duration of the offline run."""

    def __enter__(self):
        self._connect = socket.socket.connect
        self._create = socket.create_connection
        import urllib.request
        self._urlopen = urllib.request.urlopen

        def boom(*a, **k):
            raise AssertionError("offline validation must not use the network")

        socket.socket.connect = boom
        socket.create_connection = boom
        urllib.request.urlopen = boom
        return self

    def __exit__(self, *exc):
        socket.socket.connect = self._connect
        socket.create_connection = self._create
        import urllib.request
        urllib.request.urlopen = self._urlopen
        return False


# ---------------------------------------------------------------------------
# Fixture contents and offline/no-network requirement
# ---------------------------------------------------------------------------


class TestTaostatsFixture:
    def test_committed_fixture_covers_nine_rows_plus_sn120_discriminator(self):
        netuids = sorted(r["netuid"] for r in BASE["rows"])
        assert netuids == [1, 3, 4, 9, 35, 43, 44, 95, 104, 120]
        assert BASE["snapshot"]["block_number"] == 9793581
        assert BASE["provider"]["block_number"] == 9793680
        assert BASE["provider"]["block_hash"] is None
        assert BASE["burn_source"]["block_number"] == 9794193

    def test_snapshot_incentive_burn_is_real_miner_burned_not_provider_placeholder(self):
        for row in BASE["rows"]:
            rec = row["snapshot"]["incentive_burn"]
            assert rec["status"] == "measured"
            assert rec["source_block_number"] == 9794193
            assert rec["burn_share"] == pytest.approx(
                rec["bits"] / 2 ** 32, rel=1e-12)
        sn1 = next(r for r in BASE["rows"] if r["netuid"] == 1)
        assert sn1["snapshot"]["incentive_burn"]["bits"] == 2446799859
        assert sn1["snapshot"]["incentive_burn"]["burn_share"] == pytest.approx(
            0.5696899861, abs=1e-9)
        # ...and NOT the 16:12Z provider value for SN1 (58.35% = 0.5835)
        assert sn1["snapshot"]["incentive_burn"]["burn_share"] != pytest.approx(0.5835)

        sn120 = next(r for r in BASE["rows"] if r["netuid"] == 120)
        assert sn120["snapshot"]["incentive_burn"]["bits"] == 3491576
        assert sn120["snapshot"]["incentive_burn"]["burn_share"] > 0.0
        assert sn120["provider"]["incentive_burn_pct"] == pytest.approx(0.0811718)

    def test_base_fixture_burn_comparison_is_not_a_tautological_pass(self, tmp_path):
        rc, report = _run(tmp_path)
        assert rc == 0 and not _has_fail(report)
        mismatch = [c for c in report["checks"]
                    if c.get("code") == "incentive_burn_mismatch"
                    and c.get("netuid") == 1]
        assert mismatch and mismatch[0]["status"] == "WARN"
        # SN1 snapshot burn 56.969% vs provider 58.35% (delta 99 blocks)
        assert mismatch[0]["status"] != "PASS"

    def test_sn120_discriminator_is_pinned_in_the_miner_burned_fixture(self):
        burn = json.loads((ROOT / "tests" / "fixtures" /
                           "miner_burned_validation_2026-12-24.json").read_text())
        assert any(r["netuid"] == 120 for r in burn["rows"])

    def test_offline_run_does_not_touch_the_network(self, tmp_path):
        with _NoNetwork():
            rc, report = _run(tmp_path)
        assert rc == 0
        assert report

    def test_offline_entry_takes_only_the_fixture_and_does_not_require_snapshot(self, tmp_path):
        rc, report = _run(tmp_path)
        assert rc == 0


# ---------------------------------------------------------------------------
# Delta > 0: warnings/skips only, no FAIL, delta recorded, no hard window
# ---------------------------------------------------------------------------


class TestDriftIsWarnOnly:
    def test_base_fixture_at_delta_99_has_no_fail(self, tmp_path):
        rc, report = _run(tmp_path)
        assert rc == 0
        assert not _has_fail(report)
        assert _has_warn(report)

    def test_block_delta_in_blocks_and_minutes_is_recorded(self, tmp_path):
        rc, report = _run(tmp_path)
        blob = json.dumps(report)
        assert "99" in blob
        assert "delta" in blob.lower()
        assert "minute" in blob.lower()

    def test_there_is_no_360_block_or_57_minute_hard_window(self, tmp_path):
        f = _fixture()
        f["provider"]["block_number"] = f["snapshot"]["block_number"] + 5000
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0
        assert not _has_fail(report)


# ---------------------------------------------------------------------------
# Delta 0 + matching hash: FAIL is allowed and mutations must FAIL
# ---------------------------------------------------------------------------


class TestDeltaZeroMutations:
    def test_aligned_fixture_passes(self, tmp_path):
        f = _aligned()
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0
        assert not _has_fail(report)

    def test_mutated_share_at_delta_zero_is_fail(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"]["emission_shares"]["owner_share"] += 0.01
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 1
        assert _has_fail(report)

    def test_mutated_root_share_at_delta_zero_is_fail(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"]["emission_shares"]["validator_root_share"] += 1e-4
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 1 and _has_fail(report)

    def test_flipped_emission_enabled_at_delta_zero_is_fail(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"]["subnet_emission_enabled"] = not (
            f["rows"][0]["snapshot"]["subnet_emission_enabled"])
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 1 and _has_fail(report)

    def test_missing_provider_field_is_warn_provider_shape_changed(self, tmp_path):
        f = _aligned()
        del f["rows"][0]["provider"]["emission_shares"]["owner_share"]
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0
        blob = json.dumps(report)
        assert "provider_shape_changed" in blob
        assert not _has_fail(report)

    def test_missing_provider_field_with_strict_is_nonzero_warn(self, tmp_path):
        f = _aligned()
        del f["rows"][0]["provider"]["emission_shares"]["owner_share"]
        rc, report = _run_fixture(tmp_path, f, extra=("--strict",))
        assert rc != 0 and rc != 2
        assert "provider_shape_changed" in json.dumps(report)

    def test_deleted_snapshot_field_is_fail(self, tmp_path):
        f = _aligned()
        del f["rows"][0]["snapshot"]["emission_shares"]["owner_share"]
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 1 and _has_fail(report)

    def test_unreachable_provider_is_warn_not_fail(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"] = None
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0
        assert _has_warn(report)
        assert not _has_fail(report)


# ---------------------------------------------------------------------------
# Gate state changes are a separate ABORT (exit 2)
# ---------------------------------------------------------------------------


class TestGateAbort:
    def test_flow_gate_true_is_abort(self, tmp_path):
        f = _fixture()
        f["snapshot"]["gate_state"]["flow_gate_enabled"] = True
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 2
        assert _has_abort(report)

    def test_price_gate_false_is_abort(self, tmp_path):
        f = _fixture()
        f["snapshot"]["gate_state"]["price_gate_enabled"] = False
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 2
        assert _has_abort(report)

    def test_abort_is_not_a_data_mismatch(self, tmp_path):
        f = _fixture()
        f["snapshot"]["gate_state"]["flow_gate_enabled"] = True
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 2


# ---------------------------------------------------------------------------
# Deliberately not compared: Emissions / Day and Root Proportion
# ---------------------------------------------------------------------------


class TestNotMappedFields:
    def test_nonzero_emissions_per_day_does_not_fail(self, tmp_path):
        f = _aligned()
        for row in f["rows"]:
            row["provider"]["emissions_per_day"] = 99999.0
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0 and not _has_fail(report)

    def test_disabled_subnet_nonzero_tao_emission_total_is_not_compared(self, tmp_path):
        f = _fixture()
        row = next(r for r in f["rows"] if r["netuid"] == 35)
        assert row["snapshot"]["subnet_emission_enabled"] is False
        row["provider"]["tao_emission_total"] = 999.0
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0 and not _has_fail(report)

    def test_root_proportion_parameter_is_skipped_with_a_note(self, tmp_path):
        f = _aligned()
        f["provider"]["root_proportion_param"] = 99.0
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0 and not _has_fail(report)


# ---------------------------------------------------------------------------
# Provisional tolerances: numeric mismatches at delta>0 are WARN only
# ---------------------------------------------------------------------------


class TestProvisionalTolerances:
    def test_numeric_tolerance_mismatch_at_drift_is_warn_not_fail(self, tmp_path):
        f = _fixture()
        f["rows"][0]["provider"]["tao_emission_total"] = 999.0
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0 and not _has_fail(report)

    def test_strict_makes_warns_nonzero(self, tmp_path):
        f = _fixture()
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0
        rc_strict, _ = _run_fixture(tmp_path, f, extra=("--strict",))
        assert rc_strict != 0


# ---------------------------------------------------------------------------
# R5.2 exact provider payload paths: Next.js RSC chunk parsing
# ---------------------------------------------------------------------------


def _provider_html(netuid=1):
    shares = {
        "owner_share": "0.179995422293431",
        "miner_share": "0.4100022888532845",
        "validator_share": "0.4100022888532845",
        "validator_root_share": "0.05564420731877483",
        "validator_alpha_share": "0.3543580815345097",
        "recycle_share": "0",
        "burn_share": "0",
        "gamma_share": "0",
    }
    entries = [
        {"queryKey": ["emissionShares", netuid],
         "state": {"data": shares, "dataUpdatedAt": 1766583129424}},
        {"queryKey": ["dtaoSubnetPools", {"netuid": netuid}],
         "state": {"data": {"items": [{"incentive_burn": "0.5835"}]}}},
        {"queryKey": ["latestBlock"],
         "state": {"data": {"number": 9793680, "timestamp": "2026-12-24T16:10:12Z"}}},
    ]
    # Next.js app-router RSC stream: self.__next_f.push([1, "<chunk text>"])
    payload = "0:" + json.dumps({"queries": entries}) + "\n"
    mid = len(payload) // 2
    chunks = [payload[:mid], payload[mid:]]
    scripts = "".join(
        "<script>self.__next_f.push([1," + json.dumps(chunk) + "])</script>"
        for chunk in chunks)
    cards = (
        "<div class=\"card\"><span>Tao Emission Total</span><span>8.25</span></div>"
        "<div class=\"card\"><span>Tao Emission Total %</span><span>0.23</span></div>"
        "<div class=\"card\"><span>Incentive Burn %</span><span>58.35</span></div>"
        "<div class=\"card\"><span>eTao Split</span>"
        "<span>Owner 18 | Root 5.56 | Vali/Alpha 35.44 | Miner 41 | "
        "Recycle 0 | Burn 0 | Gamma 0</span></div>"
    )
    return "<html><body>" + cards + scripts + "</body></html>"


class TestProviderPayloadParsing:
    def test_extract_provider_fields_reads_both_query_keys(self):
        fields = vt.extract_provider_fields(_provider_html(1), 1)
        shares = fields["emission_shares"]
        assert shares["owner_share"] == pytest.approx(0.179995422293431)
        assert shares["validator_alpha_share"] == pytest.approx(0.3543580815345097)
        assert shares["miner_share"] == pytest.approx(0.4100022888532845)
        assert shares["validator_share"] == pytest.approx(0.4100022888532845)
        assert shares["validator_root_share"] == pytest.approx(0.05564420731877483)
        assert shares["recycle_share"] == 0.0
        assert shares["burn_share"] == 0.0
        assert shares["gamma_share"] == 0.0
        assert fields["incentive_burn_pct"] == pytest.approx(58.35)

    def test_extract_provider_fields_reads_the_rendered_cards(self):
        fields = vt.extract_provider_fields(_provider_html(1), 1)
        assert fields["tao_emission_total"] == pytest.approx(8.25)
        assert fields["tao_emission_total_pct"] == pytest.approx(0.23)
        assert "etao_split" in fields

    def test_extract_provider_fields_finds_no_fields_when_shape_is_unknown(self):
        fields = vt.extract_provider_fields("<html><body>nope</body></html>", 1)
        assert not fields or not fields.get("emission_shares")

    def test_wrong_netuid_is_not_taken_from_another_query(self):
        fields = vt.extract_provider_fields(_provider_html(1), 2)
        assert not fields or not fields.get("emission_shares")


# ---------------------------------------------------------------------------
# R5.4a no-provider-hash path: chain_getBlockHash + state re-read
# ---------------------------------------------------------------------------


class _FakeRpc:
    def __init__(self, served_hash):
        self.served_hash = served_hash
        self.calls = []

    def __call__(self, method, params=None):
        self.calls.append((method, list(params or [])))
        if method == "chain_getBlockHash":
            return self.served_hash
        raise RuntimeError("state re-read not stubbed in this probe")


class TestNoHashAlignmentPath:
    def test_delta_zero_without_provider_hash_uses_rpc_block_hash(self, tmp_path):
        f = _aligned()
        f["provider"]["block_hash"] = None
        rpc = _FakeRpc(f["snapshot"]["block_hash"])
        report = vt.validate_fixture(f, rpc=rpc)
        assert any(m == "chain_getBlockHash" for m, _ in rpc.calls)
        assert any(params and params[0] == f["snapshot"]["block_number"]
                   for m, params in rpc.calls if m == "chain_getBlockHash")
        blob = json.dumps(report)
        assert f["snapshot"]["block_hash"] in blob
        assert "provider_hash" in blob

    def test_unavailable_rpc_block_hash_is_warn_or_skip_not_fail(self, tmp_path):
        f = _aligned()
        f["provider"]["block_hash"] = None

        def no_hash(method, params=None):
            if method == "chain_getBlockHash":
                return None
            raise RuntimeError("unavailable")

        report = vt.validate_fixture(f, rpc=no_hash)
        assert not _has_fail(report)
        assert _has_warn(report)

    def test_provider_hash_mismatch_is_warn(self, tmp_path):
        f = _aligned()
        f["provider"]["block_hash"] = "0x" + "00" * 32
        report = vt.validate_fixture(f, rpc=None)
        assert not _has_fail(report)
        assert _has_warn(report)

    def test_matching_provider_hash_records_both(self, tmp_path):
        f = _aligned()
        report = vt.validate_fixture(f, rpc=None)
        blob = json.dumps(report)
        assert f["snapshot"]["block_hash"] in blob


# ---------------------------------------------------------------------------
# B3/B4 remediation: live alignment wiring, provider WARN, provisional tolerances
# ---------------------------------------------------------------------------


def _live_snapshot_doc():
    """Rebuild a protocol-snapshot doc from the fixture rows for _live_fixture."""
    snap = copy.deepcopy(BASE["snapshot"])
    subnets = []
    for row in BASE["rows"]:
        sh = row["snapshot"]["emission_shares"]
        subnets.append({
            "netuid": row["netuid"],
            "emission_weights": {
                "shares": {"validator": sh["validator_share"],
                           "miner": sh["miner_share"],
                           "owner": sh["owner_share"],
                           "burn": sh["burn_share"],
                           "recycle": sh["recycle_share"]},
                "actual_shares": {"owner": sh["owner_share"],
                                  "miner": sh["miner_share"],
                                  "validator": sh["validator_alpha_share"],
                                  "root": sh["validator_root_share"],
                                  "burn": sh["burn_share"],
                                  "recycle": sh["recycle_share"],
                                  "gamma": sh["gamma_share"]},
                "gamma_share": sh["gamma_share"],
            },
            "emission_gate_info": {
                "final_weight": row["snapshot"]["final_weight"]},
            "subnet_emission_enabled": row["snapshot"]["subnet_emission_enabled"],
            "incentive_burn": row["snapshot"]["incentive_burn"],
        })
    snap["subnets"] = subnets
    return snap


class TestLiveAlignmentWiring:
    def test_live_main_wires_rpc_and_reaches_aligned_fail(self, monkeypatch, tmp_path):
        f = _aligned()
        f["provider"]["block_hash"] = None
        # An exact share change is FAIL only when alignment is reached (R5.4).
        f["rows"][0]["provider"]["emission_shares"]["owner_share"] += 0.01
        calls = []

        def rpc(method, params=None):
            calls.append((method, list(params or [])))
            if method == "chain_getBlockHash":
                return f["snapshot"]["block_hash"]
            raise RuntimeError("state re-read not stubbed in this probe")

        monkeypatch.setattr(vt, "_live_fixture", lambda args: f)
        monkeypatch.setattr(vt, "_rpc_callable", lambda url: rpc)
        out = tmp_path / "live-report.json"
        rc = vt.main(["--snapshot", str(tmp_path / "snapshot.json"),
                      "--out", str(out), "--netuids", "1"])
        report = json.loads(out.read_text())
        assert report["mode"] == "live"
        assert report["alignment"]["aligned"] is True
        assert report["alignment"]["rpc_block_hash"] == f["snapshot"]["block_hash"]
        assert any(m == "chain_getBlockHash" for m, _ in calls)
        assert rc == 1
        assert report["counts"]["failures"] > 0

    def test_live_provider_unreachable_becomes_warn_not_crash(self, monkeypatch, tmp_path):
        snap = _live_snapshot_doc()
        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps(snap))
        args = type("Args", (), {"snapshot": str(path), "netuids": "1"})()

        def boom(netuid):
            raise OSError("provider unreachable")

        monkeypatch.setattr(vt, "_fetch_page", boom)
        fixture = vt._live_fixture(args)
        row = fixture["rows"][0]
        assert row["provider"] is None
        assert "unreachable" in row["provider_error"]
        report = vt.validate_fixture(fixture, rpc=None)
        assert report["counts"]["failures"] == 0
        assert any(c["code"] == "provider_unreachable" and c["status"] == "WARN"
                   for c in report["checks"])
        # and the CLI path catches the same failure without a traceback
        monkeypatch.setattr(vt, "_live_fixture", lambda a: fixture)
        monkeypatch.setattr(vt, "_rpc_callable", lambda url: (
            lambda method, params=None: None))
        out = tmp_path / "live-unreachable.json"
        rc = vt.main(["--snapshot", str(path), "--netuids", "1",
                      "--out", str(out)])
        assert rc == 0
        assert json.loads(out.read_text())["mode"] == "live"


class TestAlignedTolerancesStayWarn:
    def test_aligned_etao_split_mismatch_is_warn_not_fail(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"]["etao_split"]["owner"] += 1.0
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0 and not _has_fail(report)
        assert any(c["code"] == "etao_split_mismatch" and c["status"] == "WARN"
                   for c in report["checks"])

    def test_aligned_tao_emission_total_mismatch_is_warn_not_fail(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"]["tao_emission_total"] *= 1.02
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0 and not _has_fail(report)
        assert any(c["code"] == "tao_emission_total_mismatch"
                   and c["status"] == "WARN" for c in report["checks"])

    def test_aligned_tao_emission_total_pct_mismatch_is_warn_not_fail(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"]["tao_emission_total_pct"] += 0.5
        rc, report = _run_fixture(tmp_path, f)
        assert rc == 0 and not _has_fail(report)
        assert any(c["code"] == "tao_emission_total_pct_mismatch"
                   and c["status"] == "WARN" for c in report["checks"])


class TestStateRereadBasis:
    def test_block_pinned_reread_values_replace_the_snapshot_basis(self, monkeypatch):
        f = _aligned()
        # Shift 0.01 between two snapshot shares (still sums to 1). The
        # provider keeps the original values, so using the snapshot would FAIL.
        sh = f["rows"][0]["snapshot"]["emission_shares"]
        sh["owner_share"] -= 0.01
        sh["miner_share"] += 0.01
        provider_shares = dict(f["rows"][0]["provider"]["emission_shares"])
        called = {}

        def fake_reread(rpc, block_hash, netuids):
            called["block_hash"] = block_hash
            called["netuids"] = list(netuids)
            out = {}
            for row in f["rows"]:
                snap = row["snapshot"]
                out[int(row["netuid"])] = {
                    "emission_shares": dict(row["provider"]["emission_shares"]),
                    "final_weight": snap["final_weight"],
                    "subnet_emission_enabled": snap["subnet_emission_enabled"],
                    "incentive_burn": {"burn_share": snap["incentive_burn"]["burn_share"]},
                }
            return out

        monkeypatch.setattr(vt, "reread_snapshot_fields", fake_reread)
        report = vt.validate_fixture(
            f, rpc=lambda method, params=None: f["snapshot"]["block_hash"])
        assert called["block_hash"] == f["snapshot"]["block_hash"]
        assert 1 in called["netuids"]
        assert report["counts"]["failures"] == 0
        assert any(c["code"] == "state_reread_differs_from_snapshot"
                   and c["status"] == "WARN" for c in report["checks"])
        owner_checks = [c for c in report["checks"]
                        if c["netuid"] == 1 and c.get("field") == "owner_share"]
        assert any(c["status"] == "PASS" for c in owner_checks)
        assert not any(c["status"] == "FAIL" for c in owner_checks)


class TestAlignedBurnTolerance:
    def test_recorded_sn1_same_block_pair_passes_provisional_tolerance(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"]["incentive_burn_pct"] = 56.96803235
        expected = f["rows"][0]["snapshot"]["incentive_burn"]["burn_share"] * 100
        assert expected == pytest.approx(56.96899861, abs=1e-8)
        assert abs(expected - 56.96803235) == pytest.approx(0.000966, abs=1e-5)
        rc, report = _run_fixture(tmp_path, f)
        assert report["alignment"]["aligned"] is True
        assert rc == 0 and not _has_fail(report)
        matches = [c for c in report["checks"]
                   if c.get("code") == "incentive_burn_match" and c.get("netuid") == 1]
        assert matches and matches[0]["status"] == "PASS"
        assert "0.05" in matches[0]["detail"]
        assert report["counts"]["failures"] == 0

    def test_aligned_burn_mismatch_beyond_005pp_is_warn_not_fail(self, tmp_path):
        f = _aligned()
        f["rows"][0]["provider"]["incentive_burn_pct"] = 56.96899861 + 0.06
        rc, report = _run_fixture(tmp_path, f)
        assert report["alignment"]["aligned"] is True
        assert rc == 0 and not _has_fail(report)
        mism = [c for c in report["checks"]
                if c.get("code") == "incentive_burn_mismatch" and c.get("netuid") == 1]
        assert mism and mism[0]["status"] == "WARN"


class TestBatchStorageDirect:
    def test_uses_matching_block_entry_from_state_query_storage_at(self):
        calls = []

        def rpc(method, params=None):
            calls.append((method, params))
            if method == "state_queryStorageAt":
                return [{"block": "0xother", "changes": [["a", "bad"]]},
                        {"block": "0xabc", "changes": [["a", "1"], ["b", "2"]]}]
            raise AssertionError("fallback should not run")

        out = vt._batch_storage(rpc, ["a", "b"], "0xabc")
        assert out == {"a": "1", "b": "2"}
        assert calls == [("state_queryStorageAt", [["a", "b"], "0xabc"])]

    def test_falls_back_to_state_getStorage_when_batch_fails_or_has_no_block(self):
        seen = []

        def rpc(method, params=None):
            seen.append(method)
            if method == "state_queryStorageAt":
                raise RuntimeError("batch unavailable")
            if params[0] == "bad":
                raise RuntimeError("read failed")
            return "0x" + params[0]

        out = vt._batch_storage(rpc, ["a", "bad"], "0xabc")
        assert out == {"a": "0xa"}
        assert seen.count("state_getStorage") == 2
        assert seen[0] == "state_queryStorageAt"

    def test_batch_result_without_matching_block_falls_back(self):
        def rpc(method, params=None):
            if method == "state_queryStorageAt":
                return [{"block": "0xwrong", "changes": [["a", "x"]]}]
            return "0x" + params[0]

        assert vt._batch_storage(rpc, ["a"], "0xabc") == {"a": "0xa"}


class TestRereadSnapshotFieldsDirect:
    def _fake_rpc(self, *, enabled="0x01", burn_bits=2446799859, include_burn=True):
        from scripts import protocol_snapshot as ps
        from tests.unit.test_protocol_snapshot import (
            _enc_gate_rows, _enc_weights_v2, SN_PARTS, ROOT_BASELINE)
        from tests.unit.test_protocol_collection import SN1_GATE_ROW
        block_hash = "0x" + "ab" * 32
        enabled_key = ps.storage_key("SubtensorModule", "SubnetEmissionEnabled", 1)
        burn_key = ps.storage_key("SubtensorModule", "MinerBurned", 1)
        calls = []

        def rpc(method, params=None):
            calls.append(method)
            if method == "state_call":
                name = params[0]
                assert params[2] == block_hash
                if name.endswith("get_all_emission_gate_info"):
                    return _enc_gate_rows([SN1_GATE_ROW])
                if name.endswith("get_subnet_emission_weights_v2"):
                    assert params[1] == "0x0100"
                    return _enc_weights_v2(1, SN_PARTS, baseline=ROOT_BASELINE,
                                           root_share=ROOT_BASELINE)
            if method == "state_queryStorageAt":
                keys, bh = params
                assert bh == block_hash
                changes = [[enabled_key, enabled]]
                if include_burn:
                    changes.append([burn_key, "0x" + burn_bits.to_bytes(16, "little").hex()])
                return [{"block": block_hash, "changes": changes}]
            raise AssertionError((method, params))
        rpc.calls = calls
        rpc.block_hash = block_hash
        rpc.enabled_key = enabled_key
        rpc.burn_key = burn_key
        return rpc

    def test_rereads_shares_weights_enabled_and_burn_at_block_hash(self):
        rpc = self._fake_rpc()
        out = vt.reread_snapshot_fields(rpc, rpc.block_hash, [1])
        one = out[1]
        sh = one["emission_shares"]
        assert sh["owner_share"] == pytest.approx(0.179995422293431)
        assert sh["miner_share"] == pytest.approx(0.4100022888532845)
        assert sh["validator_share"] == pytest.approx(0.4100022888532845)
        assert sh["validator_root_share"] == pytest.approx(0.05564513546414673)
        assert sh["validator_alpha_share"] == pytest.approx(0.35435715338913776)
        assert one["final_weight"] == pytest.approx(0.0022919600569561356)
        assert one["subnet_emission_enabled"] is True
        assert one["incentive_burn"]["bits"] == 2446799859
        assert one["incentive_burn"]["burn_share"] == pytest.approx(0.5697)
        assert one["incentive_burn"]["status"] == "measured"
        assert rpc.calls.count("state_call") >= 2

    def test_reread_disabled_subnet_and_missing_burn(self):
        rpc = self._fake_rpc(enabled="0x00", include_burn=False)
        one = vt.reread_snapshot_fields(rpc, rpc.block_hash, [1])[1]
        assert one["subnet_emission_enabled"] is False
        assert one["incentive_burn"]["status"] == "missing"
        assert one["incentive_burn"]["burn_share"] is None

    def test_unparseable_gate_rows_are_absent_not_a_crash(self):
        rpc = self._fake_rpc()
        original = rpc

        def wrapped(method, params=None):
            if method == "state_call" and params[0].endswith("get_all_emission_gate_info"):
                raise RuntimeError("gate call failed")
            return original(method, params)

        out = vt.reread_snapshot_fields(wrapped, rpc.block_hash, [1])
        assert out[1]["final_weight"] is None
        assert out[1]["emission_shares"]["owner_share"] > 0.0

