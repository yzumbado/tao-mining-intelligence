"""Snapshot Spine v1 identity and path contract (DESIGN 2.1, 2.3, 10.1)."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from tests.fixtures.snapshot_factories import (
    BLOCK_NUMBER,
    CYCLE_KEY,
    SNAPSHOT_ID,
    expected_sha256 as factory_expected_sha256,
)


def _ids():
    from src.snapshot import ids
    return ids


def test_cycle_key_is_utc_hour_floor():
    ids = _ids()
    assert ids.cycle_key(datetime(2026, 12, 27, 0, 5, 59, tzinfo=timezone.utc)) == "20261227T00Z"
    assert ids.cycle_key(datetime(2026, 12, 27, 23, 59, 59, tzinfo=timezone.utc)) == "20261227T23Z"


def test_snapshot_id_embeds_cycle_and_block():
    ids = _ids()
    assert ids.make_snapshot_id(CYCLE_KEY, 9801685) == "snap-20261227T00Z-b9801685"
    assert ids.make_snapshot_id(CYCLE_KEY, BLOCK_NUMBER) == SNAPSHOT_ID


def test_work_sort_key_is_zero_padded():
    ids = _ids()
    assert ids.work_sk(1) == "WORK#0001"
    assert ids.work_sk(0) == "WORK#0000"
    assert ids.work_sk(144) == "WORK#0144"


def test_snapshot_paths_are_snapshot_scoped():
    ids = _ids()
    keys = [
        ids.snapshot_prefix(SNAPSHOT_ID),
        ids.protocol_key(SNAPSHOT_ID),
        ids.manifest_key(SNAPSHOT_ID),
        ids.validation_key(SNAPSHOT_ID),
        ids.derived_key(SNAPSHOT_ID, 1),
        ids.publication_root(SNAPSHOT_ID),
        ids.publication_inputs_key(SNAPSHOT_ID),
    ]
    keys += [ids.snapshot_raw_key(family, SNAPSHOT_ID, 1) for family in ids.WORK_FAMILIES]
    assert ids.WORK_FAMILIES == (
        "metagraph", "hyperparameters", "alpha-prices", "registration-costs", "chain-data",
    )
    for key in keys:
        assert key.startswith(("snapshots/" + SNAPSHOT_ID, "snapshot-raw/" + SNAPSHOT_ID))
        # The required snapshot id embeds the cycle key, so date digits inside
        # SNAPSHOT_ID are legitimate. No *separate* date segment may be added.
        suffix = key.replace(SNAPSHOT_ID, "")
        assert not re.search(r"20\d{2}-\d{2}-\d{2}", suffix)
        assert not re.search(r"20\d{6}", suffix)
    assert ids.protocol_key(SNAPSHOT_ID) == f"snapshots/{SNAPSHOT_ID}/protocol.json.gz"
    assert ids.manifest_key(SNAPSHOT_ID) == f"snapshots/{SNAPSHOT_ID}/manifest.json"
    assert ids.validation_key(SNAPSHOT_ID) == f"snapshots/{SNAPSHOT_ID}/validation.json"
    assert ids.derived_key(SNAPSHOT_ID, 1) == f"snapshots/{SNAPSHOT_ID}/derived/metrics/1.json"
    assert ids.publication_root(SNAPSHOT_ID) == f"snapshots/{SNAPSHOT_ID}/publication"
    assert ids.publication_inputs_key(SNAPSHOT_ID) == f"snapshots/{SNAPSHOT_ID}/publication_inputs.json"
    assert ids.snapshot_raw_key("chain-data", SNAPSHOT_ID, 1) == (
        f"snapshot-raw/{SNAPSHOT_ID}/chain-data/1.json")
    assert keys[0] == f"snapshots/{SNAPSHOT_ID}"


def test_expected_sha256_is_sorted_and_stable():
    ids = _ids()
    assert ids.expected_sha256([2, 0, 1]) == ids.expected_sha256([0, 1, 2])
    assert ids.expected_sha256([0, 1, 2]) == factory_expected_sha256([0, 1, 2])
    assert ids.expected_sha256([0, 1, 2]) != ids.expected_sha256([0, 1, 3])


def test_publication_seq_is_monotonic_across_hours():
    ids = _ids()
    a = ids.publication_seq("20261227T00Z")
    b = ids.publication_seq("20261227T01Z")
    c = ids.publication_seq("20261228T00Z")
    assert a < b < c
    assert (a, b, c) == (2026122700, 2026122701, 2026122800)


def test_snapshot_id_equals_cycle_plus_committed_block():
    ids = _ids()
    first = ids.make_snapshot_id(CYCLE_KEY, BLOCK_NUMBER)
    second = ids.make_snapshot_id(CYCLE_KEY, BLOCK_NUMBER)
    assert first == second == SNAPSHOT_ID
    assert ids.make_snapshot_id(CYCLE_KEY, BLOCK_NUMBER + 1) != first


def test_cycle_date_is_utc_calendar_date_not_block_date():
    ids = _ids()
    assert ids.cycle_date("20261227T00Z") == "2026-12-27"
    assert ids.cycle_date("20261227T23Z") == "2026-12-27"
    assert ids.cycle_date("20261228T00Z") == "2026-12-28"
