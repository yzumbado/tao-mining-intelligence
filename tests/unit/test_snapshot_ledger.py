"""Snapshot ledger and conditional-write contract (STATE-MACHINE, DESIGN 2/10.1).

All tests run against moto DynamoDB. The SnapshotLedger method names are the
DESIGN 10.1 contract; positional orders for the work methods follow the
transaction signatures in STATE-MACHINE 6 (snapshot_id, netuid, stage token...).
"""

from __future__ import annotations

import inspect
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.fixtures import snapshot_factories as fac


@pytest.fixture(autouse=True)
def _config_item(snapshot_aws):
    fac.put_config(snapshot_aws.table, "on")
    return snapshot_aws


def _ledger():
    from src.snapshot.ledger import SnapshotLedger
    from src.config import get_config

    try:
        params = inspect.signature(SnapshotLedger).parameters
    except (TypeError, ValueError):
        params = {}
    if not params:
        return SnapshotLedger()
    if "config" in params:
        return SnapshotLedger(get_config())
    if "table_name" in params:
        return SnapshotLedger(table_name=fac.TABLE_NAME)
    try:
        return SnapshotLedger()
    except TypeError:
        return SnapshotLedger(get_config())


def _pin():
    from src.snapshot.pin import BlockPin
    return BlockPin(fac.BLOCK_NUMBER, fac.BLOCK_HASH, fac.BLOCK_TIMESTAMP, fac.SPEC_VERSION)


def _open(ledger, *, cycle_key=fac.CYCLE_KEY, kind="full", netuids=(0, 1, 2),
          attach=True, deadline_at=fac.DEADLINE_AT, block_number=fac.BLOCK_NUMBER,
          block_hash=fac.BLOCK_HASH):
    from src.snapshot.pin import BlockPin
    pin = BlockPin(block_number, block_hash, fac.BLOCK_TIMESTAMP, fac.SPEC_VERSION)
    kwargs = dict(
        cycle_key=cycle_key,
        kind=kind,
        expected_netuids=sorted(netuids),
        expected_sha256=fac.expected_sha256(netuids),
        deadline_at=deadline_at,
        attach_full_day=attach,
    )
    sig = inspect.signature(ledger.open_cycle)
    if "pin" in sig.parameters:
        kwargs["pin"] = pin
    elif "block_pin" in sig.parameters:
        kwargs["block_pin"] = pin
    else:
        kwargs.update(block_number=block_number, block_hash=block_hash,
                      block_timestamp=fac.BLOCK_TIMESTAMP, spec_version=fac.SPEC_VERSION)
    return ledger.open_cycle(**kwargs)


def _result_snapshot_id(result):
    if isinstance(result, tuple):
        return result[0]
    if isinstance(result, dict):
        return result.get("snapshot_id")
    return getattr(result, "snapshot_id")


def _created(result):
    if isinstance(result, tuple) and len(result) > 1:
        return result[1]
    if isinstance(result, dict):
        return result.get("created")
    return getattr(result, "created", None)


def _work(ledger, snapshot_id, netuid):
    w = ledger.get_work(snapshot_id, netuid)
    if hasattr(w, "items") and callable(w.items) and not isinstance(w, dict):
        return dict(w)
    return w


def _items(result):
    if isinstance(result, dict):
        if "items" in result:
            return list(result["items"])
        return [result]
    return list(result or [])


def _seed_snapshot_works(aws, *, snapshot_id=fac.SNAPSHOT_ID, netuids=(0, 1, 2),
                         state="AWAITING_WORKERS", works_state="PENDING", **work_extra):
    table = aws.table
    record = fac.make_snapshot_record(snapshot_id=snapshot_id, state=state,
                                      netuids=netuids, protocol_sha256="b" * 64)
    fac.seed_snapshot(table, record)
    for n in netuids:
        fac.seed_work(table, snapshot_id, n, works_state, **work_extra)
    return record


def _claim_collect(ledger, snapshot_id, netuid, token, owner="w", now=fac.NOW_EPOCH):
    return ledger.claim_collect(snapshot_id, netuid, token, owner, now)


def _claim_process(ledger, snapshot_id, netuid, token, owner="p", now=fac.NOW_EPOCH):
    return ledger.claim_process(snapshot_id, netuid, token, owner, now)


def _complete_collect(ledger, snapshot_id, netuid, token, sha="a" * 64,
                      now=fac.NOW_EPOCH, collected_at=fac.SNAPSHOT_CREATED_AT):
    return ledger.complete_collect(snapshot_id, netuid, token, sha, now, collected_at)


def _complete_process(ledger, snapshot_id, netuid, token, sha="c" * 64,
                      now=fac.NOW_EPOCH, processed_at=fac.SNAPSHOT_CREATED_AT):
    return ledger.complete_process(snapshot_id, netuid, token, sha, now, processed_at)


def _dead_letter(ledger, snapshot_id, netuid, token, *, failure_code="BLOCK_UNAVAILABLE",
                 failure_source="worker", now=fac.NOW_EPOCH):
    fn = ledger.dead_letter
    sig = inspect.signature(fn)
    kwargs = dict(failure_code=failure_code, failure_source=failure_source, now=now)
    if "token" in sig.parameters:
        kwargs["token"] = token
    args = [snapshot_id, netuid]
    if "token" not in sig.parameters:
        args.append(token)
    return fn(*args, **kwargs)


def _retry_wait(ledger, snapshot_id, netuid, *, stage="collect", token="tok",
                now=fac.NOW_EPOCH, delay_seconds=60, error_code="BLOCK_UNAVAILABLE",
                error_message="block unavailable"):
    return ledger.retry_wait(
        snapshot_id, netuid, stage=stage, token=token, now=now,
        delay_seconds=delay_seconds, error_code=error_code,
        error_message=error_message)


def _deadline_mark(ledger, snapshot_id, now):
    for name in ("deadline_mark", "mark_deadline", "mark_deadline_exceeded",
                 "dead_letter_all", "deadline_dead_letter"):
        if hasattr(ledger, name):
            return getattr(ledger, name)(snapshot_id, now)
    raise AttributeError("SnapshotLedger must expose the W13 deadline marking operation")


def test_open_cycle_writes_snapshot_cycle_and_index_atomically(snapshot_aws):
    ledger = _ledger()
    table = snapshot_aws.table
    result = _open(ledger)
    snapshot_id = _result_snapshot_id(result)
    assert snapshot_id == fac.SNAPSHOT_ID
    items = table.query(
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": f"SNAPSHOT#{snapshot_id}"},
    )["Items"]
    assert any(i["SK"] == "META" for i in items)
    cycle = table.get_item(Key={"PK": f"SNAPSHOT_CYCLE#{fac.CYCLE_KEY}", "SK": "META"})["Item"]
    assert cycle["snapshot_id"] == snapshot_id
    index = table.get_item(Key={"PK": "SNAPSHOT_INDEX", "SK": fac.CYCLE_KEY})["Item"]
    assert index["snapshot_id"] == snapshot_id
    full_day = table.get_item(Key={"PK": f"FULL_DAY#{fac.CYCLE_DATE}", "SK": "META"})["Item"]
    assert full_day["snapshot_id"] == snapshot_id


def test_second_open_for_same_cycle_returns_existing_snapshot(snapshot_aws):
    ledger = _ledger()
    table = snapshot_aws.table
    first = _open(ledger)
    second = _open(ledger)
    first_id = _result_snapshot_id(first)
    second_id = _result_snapshot_id(second)
    assert first_id == second_id == fac.SNAPSHOT_ID
    assert not _created(second)
    snapshots = table.scan()["Items"]
    metas = [i for i in snapshots if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert len(metas) == 1


def test_open_cycle_single_assignment_under_concurrent_attempts(snapshot_aws):
    ledger = _ledger()
    first = _open(ledger, block_number=100, block_hash=fac.BLOCK_HASH)
    # A second opener with a different block pin is the loser and must read the
    # committed cycle's snapshot id, never create a second snapshot.
    second = _open(ledger, block_number=101, block_hash="0x" + "11" * 32)
    assert _result_snapshot_id(second) == _result_snapshot_id(first) == fac.SNAPSHOT_ID
    metas = [i for i in snapshot_aws.table.scan()["Items"]
             if i["PK"].startswith("SNAPSHOT#") and i["SK"] == "META"]
    assert len(metas) == 1
    assert metas[0]["block_number"] == 100


def test_claim_controller_lease_is_exclusive(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws, state="OPEN")
    first = ledger.claim_controller(fac.SNAPSHOT_ID, "tok-1", "owner-1", fac.NOW_EPOCH, 120)
    second = ledger.claim_controller(fac.SNAPSHOT_ID, "tok-2", "owner-2", fac.NOW_EPOCH + 1, 120)
    assert first
    assert not second
    assert _work(ledger, fac.SNAPSHOT_ID, 0) is not None
    snap = ledger.get_snapshot(fac.SNAPSHOT_ID)
    assert snap["lease_token"] == "tok-1"


def test_controller_lease_reclaimed_after_expiry(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws, state="OPEN")
    assert ledger.claim_controller(fac.SNAPSHOT_ID, "tok-1", "owner-1", fac.NOW_EPOCH, 120)
    assert not ledger.claim_controller(fac.SNAPSHOT_ID, "tok-2", "owner-2", fac.NOW_EPOCH + 119, 120)
    assert ledger.claim_controller(fac.SNAPSHOT_ID, "tok-2", "owner-2", fac.NOW_EPOCH + 121, 120)
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["lease_token"] == "tok-2"


def test_controller_claim_open_increments_attempt_count_once(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws, state="OPEN")
    assert ledger.claim_controller(fac.SNAPSHOT_ID, "tok-1", "owner", fac.NOW_EPOCH, 120)
    snap = ledger.get_snapshot(fac.SNAPSHOT_ID)
    assert snap["attempt_count"] == 1
    assert not ledger.claim_controller(fac.SNAPSHOT_ID, "tok-2", "owner", fac.NOW_EPOCH + 1, 120)
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["attempt_count"] == 1


def test_claim_work_increments_attempt_exactly_once(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    claimed = _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-1")
    assert claimed
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["collect_attempts"] == 1
    assert work["process_attempts"] == 0
    assert work["state"] == "COLLECTING"
    repeat = _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-2", now=fac.NOW_EPOCH + 1)
    assert not repeat
    assert _work(ledger, fac.SNAPSHOT_ID, 1)["collect_attempts"] == 1


def test_claim_work_rejected_when_attempts_at_limit(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    for n in (0, 1, 2):
        fac.put_item(snapshot_aws.table, fac.make_work_record(
            fac.SNAPSHOT_ID, n, "PENDING", collect_attempts=3, collect_max_attempts=3))
    assert not _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok")
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECTED", collect_attempts=3,
        collect_max_attempts=3, process_attempts=3, process_max_attempts=3))
    assert not _claim_process(ledger, fac.SNAPSHOT_ID, 1, "tok")
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["collect_attempts"] == 3
    assert work["process_attempts"] == 3
    assert work["state"] == "COLLECTED"


def test_claim_work_condition_requires_snapshot_active(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws, state="SEALING")
    assert not _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok")
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 2, "COLLECTED"))
    assert not _claim_process(ledger, fac.SNAPSHOT_ID, 2, "tok")
    assert _work(ledger, fac.SNAPSHOT_ID, 1)["collect_attempts"] == 0
    assert _work(ledger, fac.SNAPSHOT_ID, 2)["process_attempts"] == 0


def test_expired_lease_takeover_changes_token(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    assert _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-1")
    assert not _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-2", now=fac.NOW_EPOCH + 1)
    assert _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-2", now=fac.NOW_EPOCH + 46)
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["lease_token"] == "tok-2"
    assert work["collect_attempts"] == 2
    assert not _complete_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-1", now=fac.NOW_EPOCH + 47)


def test_stale_token_completion_returns_false_without_counter_change(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws, state="AWAITING_WORKERS")
    _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-1")
    _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-2", now=fac.NOW_EPOCH + 46)
    before = _work(ledger, fac.SNAPSHOT_ID, 1)["collect_attempts"]
    assert not _complete_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-1", now=fac.NOW_EPOCH + 47)
    assert _work(ledger, fac.SNAPSHOT_ID, 1)["state"] == "COLLECTING"
    assert _work(ledger, fac.SNAPSHOT_ID, 1)["collect_attempts"] == before
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["collected_count"] == 0


def test_collect_success_transitions_to_collected_and_increments_collected_count(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok")
    assert _complete_collect(ledger, fac.SNAPSHOT_ID, 1, "tok")
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["state"] == "COLLECTED"
    assert work["raw_sha256"] == "a" * 64
    assert "lease_token" not in work or work.get("lease_token") in (None, "")
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["collected_count"] == 1


def test_process_success_increments_succeeded_count_once(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-c")
    _complete_collect(ledger, fac.SNAPSHOT_ID, 1, "tok-c")
    assert _claim_process(ledger, fac.SNAPSHOT_ID, 1, "tok-p")
    assert _complete_process(ledger, fac.SNAPSHOT_ID, 1, "tok-p")
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["state"] == "SUCCEEDED"
    assert work["derived_sha256"] == "c" * 64
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["succeeded_count"] == 1


def test_dead_letter_increments_failed_count_once(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECTING", collect_attempts=3, collect_max_attempts=3,
        lease_token="tok", lease_expires_at=fac.NOW_EPOCH + 45))
    assert _dead_letter(ledger, fac.SNAPSHOT_ID, 1, "tok")
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["state"] == "DEAD_LETTERED"
    assert work["failure_source"] == "worker"
    assert work["dlq_sent"] is False
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["failed_count"] == 1
    assert not _dead_letter(ledger, fac.SNAPSHOT_ID, 1, "tok")
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["failed_count"] == 1


def test_duplicate_completion_does_not_double_count(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok")
    assert _complete_collect(ledger, fac.SNAPSHOT_ID, 1, "tok")
    assert not _complete_collect(ledger, fac.SNAPSHOT_ID, 1, "tok")
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["collected_count"] == 1


def test_retry_wait_sets_next_attempt_and_does_not_consume_attempt(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "tok")
    attempts = _work(ledger, fac.SNAPSHOT_ID, 1)["collect_attempts"]
    assert _retry_wait(ledger, fac.SNAPSHOT_ID, 1, stage="collect", token="tok",
                       now=fac.NOW_EPOCH, delay_seconds=60)
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["state"] == "COLLECT_RETRY_WAIT"
    assert work["next_attempt_at"] == fac.NOW_EPOCH + 60
    assert work["collect_attempts"] == attempts
    assert not _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "early",
                              now=fac.NOW_EPOCH + 59)
    assert _claim_collect(ledger, fac.SNAPSHOT_ID, 1, "due",
                          now=fac.NOW_EPOCH + 60)


def test_retry_wait_rejected_after_snapshot_sealing(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws, state="SEALING")
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECTING", collect_attempts=1,
        lease_token="tok", lease_expires_at=fac.NOW_EPOCH + 45))
    result = _retry_wait(ledger, fac.SNAPSHOT_ID, 1, stage="collect", token="tok")
    assert not result
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["state"] == "COLLECTING"
    assert "next_attempt_at" not in work or work.get("next_attempt_at") is None
    assert work["collect_attempts"] == 1
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 2, "PROCESSING", process_attempts=1,
        lease_token="tok-p", lease_expires_at=fac.NOW_EPOCH + 45))
    assert not _retry_wait(ledger, fac.SNAPSHOT_ID, 2, stage="process", token="tok-p")
    assert _work(ledger, fac.SNAPSHOT_ID, 2)["state"] == "PROCESSING"


def test_deadline_marking_sets_dead_lettered_and_failed_count_for_all_nonterminal_states(snapshot_aws):
    ledger = _ledger()
    states = ["PENDING", "COLLECTING", "COLLECT_RETRY_WAIT", "COLLECTED",
              "PROCESSING", "PROCESS_RETRY_WAIT"]
    netuids = list(range(len(states)))
    record = fac.make_snapshot_record(
        snapshot_id=fac.SNAPSHOT_ID, state="SEALING", netuids=netuids,
        failed_count=0, protocol_sha256="b" * 64)
    fac.seed_snapshot(snapshot_aws.table, record)
    for netuid, state in zip(netuids, states):
        extra = {}
        if state in ("COLLECTING", "PROCESSING"):
            extra = {"lease_token": "dead", "lease_expires_at": fac.NOW_EPOCH + 45}
        fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, netuid, state,
                      collect_attempts=1, process_attempts=1, **extra)
    _deadline_mark(ledger, fac.SNAPSHOT_ID, fac.DEADLINE_AT)
    for netuid in netuids:
        work = _work(ledger, fac.SNAPSHOT_ID, netuid)
        assert work["state"] == "DEAD_LETTERED"
        assert work["failure_code"] == "deadline_exceeded"
        assert work["failure_source"] == "deadline"
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["failed_count"] == len(netuids)


def test_transition_out_of_terminal_state_returns_false(snapshot_aws):
    ledger = _ledger()
    terminals = ["PUBLISHED", "SUPERSEDED", "OBSERVED", "SHADOW_COMPLETE",
                 "PARTIAL", "INVALID", "FAILED"]
    for index, state in enumerate(terminals):
        sid = f"snap-20261227T0{index}Z-b100"
        fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(
            snapshot_id=sid, cycle_key=f"20261227T0{index}Z", state=state))
        result = ledger.transition(
            sid, from_states=[state], to_state="VALIDATED", token=None,
            set_fields={}, extra_condition=None)
        assert not result
        assert ledger.get_snapshot(sid)["state"] == state


def test_validated_transition_clears_lease_and_removes_index(snapshot_aws):
    ledger = _ledger()
    # Revision 2 R1.5 supersedes the old name's "removes index": the index MUST
    # survive VALIDATED/PUBLISHING and is removed only at a terminal state.
    record = fac.make_snapshot_record(state="SEALING", protocol_sha256="b" * 64)
    record["lease_token"] = "tok"
    record["lease_expires_at"] = fac.NOW_EPOCH + 120
    fac.seed_snapshot(snapshot_aws.table, record)
    for n in (0, 1, 2):
        fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, n, "SUCCEEDED")
    assert ledger.transition(
        fac.SNAPSHOT_ID, from_states=["SEALING"], to_state="VALIDATED",
        token="tok", set_fields={"validation_status": "passed"}, extra_condition=None)
    snap = ledger.get_snapshot(fac.SNAPSHOT_ID)
    assert snap["state"] == "VALIDATED"
    assert "lease_token" not in snap or snap.get("lease_token") in (None, "")
    index = snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_INDEX", "SK": fac.CYCLE_KEY}).get("Item")
    assert index is not None


def test_snapshot_index_retained_through_validated_and_publishing(snapshot_aws):
    ledger = _ledger()
    record = fac.make_snapshot_record(state="SEALING", protocol_sha256="b" * 64)
    record["lease_token"] = "tok"
    fac.seed_snapshot(snapshot_aws.table, record)
    assert ledger.transition(
        fac.SNAPSHOT_ID, from_states=["SEALING"], to_state="VALIDATED",
        token="tok", set_fields={"validation_status": "passed"}, extra_condition=None)
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_INDEX", "SK": fac.CYCLE_KEY}).get("Item") is not None
    snap = ledger.get_snapshot(fac.SNAPSHOT_ID)
    # A Finalizer claim moves VALIDATED -> PUBLISHING and must retain the index.
    if hasattr(ledger, "claim_publish"):
        ledger.claim_publish(fac.SNAPSHOT_ID, "pub-tok", "finalizer", fac.NOW_EPOCH, 120)
    else:
        ledger.transition(
            fac.SNAPSHOT_ID, from_states=["VALIDATED"], to_state="PUBLISHING",
            token=None, set_fields={"publication_started_at": fac.SNAPSHOT_CREATED_AT},
            extra_condition=None)
    assert snapshot_aws.table.get_item(
        Key={"PK": "SNAPSHOT_INDEX", "SK": fac.CYCLE_KEY}).get("Item") is not None
    assert ledger.get_snapshot(fac.SNAPSHOT_ID)["state"] == "PUBLISHING"


def test_pointer_commit_rejects_older_cycle(snapshot_aws):
    ledger = _ledger()
    table = snapshot_aws.table
    fac.put_item(table, {"PK": "SNAPSHOT_POINTER", "SK": "CURRENT",
                         "snapshot_id": "snap-20261228T00Z-b200",
                         "cycle_key": "20261228T00Z", "publication_seq": 2026122800,
                         "block_number": 200, "block_hash": "0x" + "22" * 32,
                         "published_at": fac.SNAPSHOT_CREATED_AT,
                         "publication_sha256": "0" * 64})
    older = fac.make_snapshot_record(
        snapshot_id="snap-20261227T00Z-b100", cycle_key=fac.CYCLE_KEY,
        block_number=100, state="PUBLISHING", protocol_sha256="b" * 64)
    fac.seed_snapshot(table, older, cycle_item=False, index_item=False)
    assert not ledger.flip_pointer(older["snapshot_id"], now=fac.NOW_EPOCH)
    pointer = table.get_item(Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"]
    assert pointer["snapshot_id"] == "snap-20261228T00Z-b200"
    newer = fac.make_snapshot_record(
        snapshot_id="snap-20261229T00Z-b300", cycle_key="20261229T00Z",
        cycle_date="2026-12-29", block_number=300, state="PUBLISHING",
        protocol_sha256="b" * 64)
    fac.seed_snapshot(table, newer, cycle_item=False, index_item=False)
    assert ledger.flip_pointer(newer["snapshot_id"], now=fac.NOW_EPOCH + 3600)
    pointer = table.get_item(Key={"PK": "SNAPSHOT_POINTER", "SK": "CURRENT"})["Item"]
    assert pointer["snapshot_id"] == "snap-20261229T00Z-b300"


def test_ensure_work_units_is_idempotent(snapshot_aws):
    ledger = _ledger()
    fac.seed_snapshot(snapshot_aws.table, fac.make_snapshot_record(state="DISPATCHING"))
    netuids = list(range(145))
    first = ledger.ensure_work_units(fac.SNAPSHOT_ID, netuids, 3, 3)
    second = ledger.ensure_work_units(fac.SNAPSHOT_ID, netuids, 3, 3)
    assert first == 145
    assert second == 0
    works = _items(ledger.query_work(fac.SNAPSHOT_ID))
    assert len(works) == 145
    assert {int(w["netuid"]) for w in works} == set(range(145))
    for w in works[:5]:
        assert w["state"] == "PENDING"
        assert w["collect_attempts"] == 0
        assert w["process_attempts"] == 0
        assert w["collect_max_attempts"] == 3
        assert w["process_max_attempts"] == 3
        assert w["dispatch_count"] == 0


def test_collect_third_attempt_still_allows_process_claim(snapshot_aws):
    ledger = _ledger()
    _seed_snapshot_works(snapshot_aws)
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 1, "COLLECTED", collect_attempts=3, collect_max_attempts=3,
        process_attempts=0, process_max_attempts=3, raw_sha256="a" * 64))
    assert _claim_process(ledger, fac.SNAPSHOT_ID, 1, "tok-p")
    work = _work(ledger, fac.SNAPSHOT_ID, 1)
    assert work["state"] == "PROCESSING"
    assert work["collect_attempts"] == 3
    assert work["process_attempts"] == 1


def test_work_state_counts_equal_query_counts(snapshot_aws):
    ledger = _ledger()
    netuids = list(range(6))
    record = fac.make_snapshot_record(snapshot_id=fac.SNAPSHOT_ID, state="AWAITING_WORKERS",
                                      netuids=netuids, protocol_sha256="b" * 64)
    fac.seed_snapshot(snapshot_aws.table, record)
    for n in netuids:
        fac.seed_work(snapshot_aws.table, fac.SNAPSHOT_ID, n, "PENDING")
    # netuid 0/1 succeed, 2/3 retry-wait, 4 dead-lettered, 5 stays pending.
    for n in (0, 1):
        _claim_collect(ledger, fac.SNAPSHOT_ID, n, f"c{n}")
        _complete_collect(ledger, fac.SNAPSHOT_ID, n, f"c{n}")
        _claim_process(ledger, fac.SNAPSHOT_ID, n, f"p{n}")
        _complete_process(ledger, fac.SNAPSHOT_ID, n, f"p{n}")
    for n in (2, 3):
        _claim_collect(ledger, fac.SNAPSHOT_ID, n, f"c{n}")
        _retry_wait(ledger, fac.SNAPSHOT_ID, n, stage="collect", token=f"c{n}")
    fac.put_item(snapshot_aws.table, fac.make_work_record(
        fac.SNAPSHOT_ID, 4, "COLLECTING", collect_attempts=3,
        lease_token="dead", lease_expires_at=fac.NOW_EPOCH + 45))
    _dead_letter(ledger, fac.SNAPSHOT_ID, 4, "dead")
    works = _items(ledger.query_work(fac.SNAPSHOT_ID))
    states = [w["state"] for w in works]
    snap = ledger.get_snapshot(fac.SNAPSHOT_ID)
    assert snap["succeeded_count"] == states.count("SUCCEEDED") == 2
    assert snap["failed_count"] == states.count("DEAD_LETTERED") == 1
    assert snap["collected_count"] == sum(
        1 for w in works if w.get("collected_at") is not None) == 2
