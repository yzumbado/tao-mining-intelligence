"""Tests for the live SubnetTaoFlow-derived net-flow signal."""

from unittest.mock import MagicMock

import pytest

from src.finalizer import handler as finalizer
from src.processor.metrics import MetricsEngine


def _snapshot(raw_rao):
    return {"data": {"subnet_tao_flow": raw_rao}}


def test_flow_ema_uses_tao_flow_deltas_and_converts_rao_to_tao(monkeypatch):
    storage = MagicMock()
    storage.get_date_path.side_effect = (
        lambda prefix, date, netuid: f"{prefix}/{date}/{netuid}.json")
    snapshots = {
        "raw/chain-data/2026-12-20/7.json": _snapshot(900_000_000_000),
        "raw/chain-data/2026-12-21/7.json": _snapshot(910_000_000_000),
        "raw/chain-data/2026-12-22/7.json": _snapshot(930_000_000_000),
    }
    storage.read_snapshot.side_effect = lambda path: snapshots.get(path)
    monkeypatch.setattr(finalizer, "_storage", storage)

    emas = finalizer._compute_flow_emas([7], "2026-12-22")

    expected = MetricsEngine.compute_net_tao_flow([900.0, 910.0, 930.0])["ema_flow"]
    assert emas[7] == pytest.approx(expected)
    assert emas[7] > 0


def test_flow_ema_does_not_read_alpha_stake_history(monkeypatch):
    storage = MagicMock()
    storage.get_date_path.side_effect = (
        lambda prefix, date, netuid: f"{prefix}/{date}/{netuid}.json")
    storage.read_snapshot.side_effect = lambda path: None
    state_manager = MagicMock()
    state_manager.get_stake_history.side_effect = AssertionError("old signal called")
    monkeypatch.setattr(finalizer, "_storage", storage)
    monkeypatch.setattr(finalizer, "_state_manager", state_manager)

    assert finalizer._compute_flow_emas([7], "2026-12-22") == {7: 0.0}


def test_flow_ema_is_zero_with_fewer_than_two_snapshots(monkeypatch):
    storage = MagicMock()
    storage.get_date_path.side_effect = (
        lambda prefix, date, netuid: f"{prefix}/{date}/{netuid}.json")
    storage.read_snapshot.side_effect = (
        lambda path: _snapshot(900_000_000_000) if path.endswith("22/7.json") else None)
    monkeypatch.setattr(finalizer, "_storage", storage)

    assert finalizer._compute_flow_emas([7], "2026-12-22") == {7: 0.0}

def test_flow_ema_survives_one_transient_snapshot_read_error(monkeypatch):
    storage = MagicMock()
    storage.get_date_path.side_effect = (
        lambda prefix, date, netuid: f"{prefix}/{date}/{netuid}.json")
    snapshots = {
        "raw/chain-data/2026-12-20/7.json": _snapshot(900_000_000_000),
        "raw/chain-data/2026-12-22/7.json": _snapshot(930_000_000_000),
    }

    def read(path):
        if path.endswith("21/7.json"):
            raise RuntimeError("transient S3 error")
        return snapshots.get(path)

    storage.read_snapshot.side_effect = read
    monkeypatch.setattr(finalizer, "_storage", storage)

    emas = finalizer._compute_flow_emas([7], "2026-12-22")

    expected = MetricsEngine.compute_net_tao_flow([900.0, 930.0])["ema_flow"]
    assert emas[7] == pytest.approx(expected)
