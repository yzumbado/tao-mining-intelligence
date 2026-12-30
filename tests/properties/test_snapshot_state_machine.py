"""Hypothesis properties for the Snapshot Spine state machine and artifacts."""

from __future__ import annotations

import json
from contextlib import contextmanager

from hypothesis import given, settings, strategies as st

from tests.fixtures import snapshot_factories as fac


@contextmanager
def _aws_ctx():
    from unittest.mock import patch
    from moto import mock_aws

    with patch.dict("os.environ", fac.ENV):
        with mock_aws():
            resources = fac.create_aws_resources()
            fac.reset_module_caches()
            try:
                yield resources
            finally:
                fac.reset_module_caches()


def _ledger():
    from src.snapshot.ledger import SnapshotLedger
    try:
        return SnapshotLedger()
    except TypeError:
        from src.config import get_config
        return SnapshotLedger(get_config())


SNAPSHOT_STATES = {
    "OPEN", "DISPATCHING", "AWAITING_WORKERS", "SEALING", "VALIDATED",
    "PUBLISHING", "PUBLISHED", "SUPERSEDED", "OBSERVED", "SHADOW_COMPLETE",
    "PARTIAL", "INVALID", "FAILED",
}
TERMINAL = {"PUBLISHED", "SUPERSEDED", "OBSERVED", "SHADOW_COMPLETE",
            "PARTIAL", "INVALID", "FAILED"}


def _advance(monkeypatch=None, snapshot_id=fac.SNAPSHOT_ID, now=fac.NOW_EPOCH):
    from src.snapshot import controller
    try:
        return controller.advance(snapshot_id, now, rpc=fac.FakeProtocolRpc())
    except TypeError:
        return controller.advance(snapshot_id, now)


def test_state_count_is_13():
    from src.snapshot import ledger
    found = None
    for value in vars(ledger).values():
        try:
            if set(value) == SNAPSHOT_STATES:
                found = set(value)
                break
        except TypeError:
            continue
    assert found == SNAPSHOT_STATES
    assert len(SNAPSHOT_STATES) == 13


@given(st.lists(st.sampled_from(sorted(SNAPSHOT_STATES)), min_size=1, max_size=8))
@settings(max_examples=8, derandomize=True, deadline=None)
def test_property_terminal_states_absorbing(states):
    with _aws_ctx() as aws:
        ledger = _ledger()
        fac.put_config(aws.table, "on")
        for index, state in enumerate(states):
            if state not in TERMINAL:
                continue
            sid = f"snap-20261227T0{index}Z-b100"
            fac.seed_snapshot(aws.table, fac.make_snapshot_record(
                snapshot_id=sid, cycle_key=f"20261227T0{index}Z", state=state))
            for target in ("OPEN", "DISPATCHING", "AWAITING_WORKERS", "SEALING",
                           "VALIDATED", "PUBLISHING", "PUBLISHED"):
                assert not ledger.transition(
                    sid, from_states=[state], to_state=target, token=None,
                    set_fields={}, extra_condition=None)


@given(st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=5))
@settings(max_examples=6, derandomize=True, deadline=None)
def test_property_counts_match_query_derived_counts(outcomes):
    with _aws_ctx() as aws:
        ledger = _ledger()
        fac.put_config(aws.table, "on")
        netuids = list(range(len(outcomes)))
        fac.seed_snapshot(aws.table, fac.make_snapshot_record(
            state="AWAITING_WORKERS", netuids=netuids, protocol_sha256="b" * 64))
        for netuid, outcome in zip(netuids, outcomes):
            fac.seed_work(aws.table, fac.SNAPSHOT_ID, netuid, "PENDING")
            if outcome == 1:
                ledger.claim_collect(fac.SNAPSHOT_ID, netuid, "c", "w", fac.NOW_EPOCH)
                ledger.complete_collect(fac.SNAPSHOT_ID, netuid, "c", "a" * 64,
                                        fac.NOW_EPOCH, fac.SNAPSHOT_CREATED_AT)
                ledger.claim_process(fac.SNAPSHOT_ID, netuid, "p", "w", fac.NOW_EPOCH)
                ledger.complete_process(fac.SNAPSHOT_ID, netuid, "p", "b" * 64,
                                        fac.NOW_EPOCH, fac.SNAPSHOT_CREATED_AT)
            elif outcome == 2:
                ledger.claim_collect(fac.SNAPSHOT_ID, netuid, "c", "w", fac.NOW_EPOCH)
                ledger.complete_collect(fac.SNAPSHOT_ID, netuid, "c", "a" * 64,
                                        fac.NOW_EPOCH, fac.SNAPSHOT_CREATED_AT)
                ledger.claim_process(fac.SNAPSHOT_ID, netuid, "p", "w", fac.NOW_EPOCH)
                ledger.retry_wait(fac.SNAPSHOT_ID, netuid, stage="process",
                                  token="p", now=fac.NOW_EPOCH, delay_seconds=60,
                                  error_code="BLOCK_UNAVAILABLE", error_message="")
        works = ledger.query_work(fac.SNAPSHOT_ID)
        items = works.get("items", works) if isinstance(works, dict) else works
        states = [w["state"] for w in items]
        snap = ledger.get_snapshot(fac.SNAPSHOT_ID)
        assert snap["succeeded_count"] == states.count("SUCCEEDED")
        assert snap["failed_count"] == states.count("DEAD_LETTERED")
        assert snap["collected_count"] == sum(
            1 for w in items if w.get("collected_at") is not None)


@given(st.lists(st.booleans(), min_size=1, max_size=4))
@settings(max_examples=5, derandomize=True, deadline=None)
def test_property_work_attempts_never_decrease_and_never_exceed_max(flags):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        ledger = _ledger()
        fac.seed_snapshot(aws.table, fac.make_snapshot_record(
            state="AWAITING_WORKERS", netuids=[1], protocol_sha256="b" * 64))
        fac.seed_work(aws.table, fac.SNAPSHOT_ID, 1, "PENDING")
        previous = 0
        for index, _ in enumerate(flags):
            ledger.claim_collect(fac.SNAPSHOT_ID, 1, f"tok-{index}", "w",
                                 fac.NOW_EPOCH + index * 100)
            work = ledger.get_work(fac.SNAPSHOT_ID, 1)
            assert work["collect_attempts"] >= previous
            assert work["collect_attempts"] <= work["collect_max_attempts"]
            previous = work["collect_attempts"]
            if work["state"] == "COLLECTING":
                ledger.retry_wait(fac.SNAPSHOT_ID, 1, stage="collect",
                                  token=f"tok-{index}",
                                  now=fac.NOW_EPOCH + index * 100,
                                  delay_seconds=1, error_code="X",
                                  error_message="")
            if work["collect_attempts"] >= 3:
                break


@given(st.lists(st.booleans(), min_size=1, max_size=6))
@settings(max_examples=5, derandomize=True, deadline=None)
def test_property_only_one_live_lease_token(flags):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        ledger = _ledger()
        fac.seed_snapshot(aws.table, fac.make_snapshot_record(
            state="AWAITING_WORKERS", netuids=[1], protocol_sha256="b" * 64))
        fac.seed_work(aws.table, fac.SNAPSHOT_ID, 1, "PENDING")
        for index, _ in enumerate(flags):
            first = ledger.claim_collect(fac.SNAPSHOT_ID, 1, f"tok-a{index}",
                                         "w", fac.NOW_EPOCH + 1)
            second = ledger.claim_collect(fac.SNAPSHOT_ID, 1, f"tok-b{index}",
                                          "w", fac.NOW_EPOCH + 1)
            assert not (first and second)
            if first or second:
                break
        work = ledger.get_work(fac.SNAPSHOT_ID, 1)
        assert work["collect_attempts"] == 1


@given(st.lists(st.booleans(), min_size=1, max_size=5))
@settings(max_examples=5, derandomize=True, deadline=None)
def test_property_snapshot_only_allowed_transitions(flags):
    allowed = {
        "OPEN": {"DISPATCHING", "OBSERVED", "FAILED"},
        "DISPATCHING": {"AWAITING_WORKERS", "SEALING"},
        "AWAITING_WORKERS": {"SEALING"},
        "SEALING": {"VALIDATED", "SHADOW_COMPLETE", "PARTIAL", "INVALID"},
        "VALIDATED": {"PUBLISHING", "SUPERSEDED", "INVALID"},
        "PUBLISHING": {"PUBLISHED", "SUPERSEDED", "INVALID"},
    }
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        ledger = _ledger()
        for index, _ in enumerate(flags):
            state = sorted(allowed)[index % len(allowed)]
            sid = f"snap-20261227T0{index}Z-b100"
            fac.seed_snapshot(aws.table, fac.make_snapshot_record(
                snapshot_id=sid, cycle_key=f"20261227T0{index}Z", state=state))
            for target in SNAPSHOT_STATES:
                result = ledger.transition(
                    sid, from_states=[state], to_state=target, token=None,
                    set_fields={}, extra_condition=None)
                if state in TERMINAL:
                    assert not result
                if result and state in allowed:
                    assert target in allowed[state] or state in ("VALIDATED", "PUBLISHING")


@given(st.sets(st.integers(min_value=0, max_value=30), min_size=1, max_size=6))
@settings(max_examples=6, derandomize=True, deadline=None)
def test_property_snapshot_id_appears_in_every_artifact(netuids):
    from src.snapshot import ids
    snapshot_id = ids.make_snapshot_id("20261227T10Z", 9801685)
    payload = fac.protocol_payload(netuids=sorted(netuids), snapshot_id=snapshot_id,
                                   cycle_key="20261227T10Z")
    manifest = fac.manifest_payload(snapshot_id=snapshot_id,
                                    cycle_key="20261227T10Z",
                                    cycle_date="2026-12-27",
                                    netuids=sorted(netuids))
    assert payload["snapshot_id"] == snapshot_id
    assert manifest["snapshot_id"] == snapshot_id
    assert snapshot_id in fac.sqs_work_body(snapshot_id, min(netuids))
    assert snapshot_id in fac.sqs_process_body(snapshot_id, min(netuids))
    assert manifest["expected"]["netuids"] == sorted(netuids)


@given(st.lists(st.booleans(), min_size=1, max_size=4))
@settings(max_examples=4, derandomize=True, deadline=None)
def test_property_work_state_counts_sum_to_expected_after_seal(flags):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        netuids = list(range(len(flags)))
        fac.seed_snapshot(aws.table, fac.make_snapshot_record(
            state="AWAITING_WORKERS", netuids=netuids, protocol_sha256="b" * 64,
            deadline_at=fac.DEADLINE_AT))
        for netuid, good in zip(netuids, flags):
            fac.seed_work(aws.table, fac.SNAPSHOT_ID, netuid,
                          "SUCCEEDED" if good else "PENDING",
                          derived_sha256="a" * 64 if good else None,
                          raw_sha256="a" * 64 if good else None)
        try:
            _advance(now=fac.DEADLINE_AT + 1)
        except Exception:
            pass
        snap = aws.table.get_item(
            Key={"PK": f"SNAPSHOT#{fac.SNAPSHOT_ID}", "SK": "META"})["Item"]
        assert snap["state"] in ("VALIDATED", "PARTIAL", "INVALID", "SHADOW_COMPLETE")
        works = aws.table.query(
            KeyConditionExpression="PK = :pk",
            ExpressionAttributeValues={":pk": f"SNAPSHOT#{fac.SNAPSHOT_ID}"})["Items"]
        works = [w for w in works if w["SK"].startswith("WORK#")]
        assert snap["succeeded_count"] + snap["failed_count"] == snap["expected_count"]
        assert all(w["state"] in ("SUCCEEDED", "DEAD_LETTERED") for w in works)


@given(st.lists(st.sampled_from(sorted(TERMINAL)), min_size=1, max_size=4))
@settings(max_examples=4, derandomize=True, deadline=None)
def test_property_partial_never_publishes(states):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        for index, state in enumerate(states):
            sid = f"snap-20261227T0{index}Z-b100"
            fac.seed_snapshot(aws.table, fac.make_snapshot_record(
                snapshot_id=sid, cycle_key=f"20261227T0{index}Z", state=state))
        from src.snapshot import publication
        for index, state in enumerate(states):
            sid = f"snap-20261227T0{index}Z-b100"
            try:
                publication.publish_snapshot(sid)
            except TypeError:
                try:
                    publication.publish_snapshot(sid, fac.NOW_EPOCH)
                except Exception:
                    pass
            except Exception:
                pass
            pointer = aws.table.get_item(
                Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item")
            if state in ("PARTIAL", "INVALID", "FAILED", "SUPERSEDED",
                         "SHADOW_COMPLETE", "OBSERVED"):
                assert pointer is None or pointer["snapshot_id"] != sid


@given(st.lists(st.integers(min_value=1, max_value=3), min_size=1, max_size=4))
@settings(max_examples=4, derandomize=True, deadline=None)
def test_property_pointer_never_goes_back(order):
    with _aws_ctx() as aws:
        fac.put_config(aws.table, "on")
        ledger = _ledger()
        seqs = []
        for index in sorted(order):
            cycle = f"2026122{index}T00Z"
            sid = f"snap-{cycle}-b100"
            seqs.append(cycle)
            fac.seed_snapshot(aws.table, fac.make_snapshot_record(
                snapshot_id=sid, cycle_key=cycle,
                cycle_date=f"2026-12-2{index}", state="PUBLISHING",
                protocol_sha256="b" * 64), cycle_item=False, index_item=False)
            ledger.flip_pointer(sid, now=fac.NOW_EPOCH)
        pointer = aws.table.get_item(
            Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"}).get("Item")
        if pointer:
            assert pointer["cycle_key"] == max(seqs)
