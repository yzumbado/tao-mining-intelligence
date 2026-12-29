# Snapshot Spine v1: State Machine (normative) — Revision 3

**Date:** 2026-12-29 (Revision 2, after independent Gate 1 review). This file is normative for state
names, transitions, guards, leases and conditional writes. REQUIREMENTS.md owns the "what";
DESIGN.md owns payloads, keys and wiring. Revision 2 supersedes Revision 1 wherever they differ.

Revision 2 changes at a glance: SUPERSEDED terminal added (VALIDATED/PUBLISHING can close);
SEALING to VALIDATED is a pure state transition; candidate/day-map are separate idempotent steps;
work-unit attempts are per stage (collect_attempts / process_attempts); W5/W11 retry-wait writes
carry the snapshot-active ConditionCheck; deadline sealing creates missing work rows before
marking; terminal DEAD_LETTERED paths distinguish DLQ (W6/W12) from deadline (W13); the controller
index remains until terminal; protocol attempt_count increments on the OPEN lease claim; day-map
date is the cycle UTC date, not block_timestamp date.

Every transition is a single-item conditional write unless marked TransactWriteItems. CAS means the
ConditionExpression includes the expected from-state (and the owner lease token where the
transition is lease-owned). A failed condition returns false/null; do not raise for it. Counters are
on SNAPSHOT#<snapshot_id>|META; work state is on SNAPSHOT#<snapshot_id>|WORK#<netuid:04d>.

---

## 1. Snapshot-level states

| State | Meaning | Owner | Terminal? |
|---|---|---|---|
| OPEN | Snapshot record and block pin committed; protocol snapshot not yet stored. | controller | no |
| DISPATCHING | Protocol object stored and validated; work units being created and messages sent. | controller | no |
| AWAITING_WORKERS | All expected work units exist and were dispatched at least once; waiting for work. | controller | no |
| SEALING | All work terminal, or deadline reached; manifest and validation being built. | controller | no |
| VALIDATED | All expected netuids SUCCEEDED and validation passed. Awaiting candidate promotion / publication. | controller promotion, Finalizer publish | no |
| PUBLISHING | Finalizer holds the publication lease, captures inputs, writes outputs. | Finalizer | no |
| PUBLISHED | Pointer advanced to this snapshot; stable site views written. Terminal success. | -- | yes |
| SUPERSEDED | VALIDATED/PUBLISHING snapshot superseded by a newer snapshot; never became current. Terminal. | controller or Finalizer | yes |
| OBSERVED | Protocol-only hourly snapshot completed. No work units. | -- | yes |
| SHADOW_COMPLETE | Shadow cohort snapshot validated; evidence only, never publishable. | -- | yes |
| PARTIAL | At least one expected netuid did not reach SUCCEEDED. Never published. | -- | yes |
| INVALID | All expected netuids SUCCEEDED but an integrity/required-field check failed. Never published. | -- | yes |
| FAILED | No usable protocol snapshot (failure limit/deadline before DISPATCHING). No work. | -- | yes |

Terminal set: PUBLISHED, SUPERSEDED, OBSERVED, SHADOW_COMPLETE, PARTIAL, INVALID, FAILED. No
transition out of a terminal state is allowed: every condition below includes the from-state.

Publish eligibility: only kind=full, mode=production, state VALIDATED and publish_eligible=true can
be claimed by the Finalizer. A shadow snapshot can never enter VALIDATED.

Every non-terminal snapshot either reaches a terminal state or is the current candidate /
publisher. Liveness is by the controller hourly sweep driven by SNAPSHOT_INDEX, kept until
terminal: it seals, promotes the candidate, and supersedes VALIDATED/PUBLISHING snapshots that a
newer snapshot has overtaken. VALIDATED stays in the index; it is NOT removed at S6.

---

## 2. Snapshot-level transitions

| # | From | To | Owner | Guard (in addition to from-state) | Written |
|---|---|---|---|---|---|
| S0 | none | OPEN | controller | TransactWriteItems: Put snapshot META attribute_not_exists(PK); Put SNAPSHOT_CYCLE#<cycle>|META attribute_not_exists(PK); Put SNAPSHOT_INDEX/<cycle> attribute_not_exists(PK); Put FULL_DAY#<cycle_date>|META only when this is the day full attachment (S0b). A loser re-reads the cycle snapshot_id; it does not create. | state=OPEN, counters=0, block pin, expected list+sha, deadline, kind, mode, state_version=0; attempt_count 0 |
| S0b | none | FULL_DAY#<date> | controller | conditional Put attribute_not_exists(PK) inside S0 transaction; value=snapshot_id, cycle_key. Exactly one full/shadow snapshot per UTC cycle date. | day slot |
| S1 | OPEN | DISPATCHING | controller lease holder | state=OPEN AND lease_token=:tok; protocol object written and validated, protocol_sha256 set. kind full/shadow. | state, protocol_key/sha, state_version+1 |
| S2 | OPEN | OBSERVED | controller lease holder | same as S1 but kind=protocol. | state=OBSERVED; terminal: delete index/lease |
| S3 | OPEN | FAILED | controller lease holder | state=OPEN AND lease_token=:tok AND (attempt_count >= protocol_attempt_limit OR now >= deadline_at) | error_code, state=FAILED, index/lease deleted |
| S4 | DISPATCHING | AWAITING_WORKERS | controller lease holder | state=DISPATCHING AND lease_token=:tok AND every expected work row exists AND every expected row has dispatch_count >= 1 | state, dispatch_complete_at |
| S5 | DISPATCHING or AWAITING_WORKERS | SEALING | controller lease holder | state IN (dispatching, awaiting_workers) AND lease_token=:tok AND (now >= deadline_at OR succeeded_count+failed_count = expected_count) | state=SEALING, sealed_at=:now if null, state_version+1 |
| S6 | SEALING | VALIDATED | controller lease holder | state=SEALING AND lease_token=:tok AND validation passed AND every expected work state SUCCEEDED; kind=full production. NO pointer/day-map condition in this write. | state, validation_status=passed, sealed_at, manifest_key/sha, validation fields; lease cleared; index REMAINS |
| S7 | SEALING | SHADOW_COMPLETE | controller lease holder | as S6 but kind=shadow | state; validation fields; terminal: index/lease cleared |
| S8 | SEALING | PARTIAL | controller lease holder | state=SEALING AND lease_token=:tok AND at least one expected netuid not SUCCEEDED (after deadline marking) | state, counts-from-Query, manifest_key/sha, findings; terminal index/lease cleared |
| S9 | SEALING | INVALID | controller lease holder | all expected SUCCEEDED but any validation check failed | state, validation_status=failed, findings; terminal index/lease cleared |
| S10 | VALIDATED | PUBLISHING | Finalizer | state=VALIDATED; claim sets lease_token, lease_expires_at=now+120, publication_attempts+1, publication_started_at if absent. Finalizer verifies it is still candidate (candidate INVALID -> recover 2.3; no longer candidate -> no-op/S13 only if CURRENT newer PUBLISHED). | state=PUBLISHING, lease, publication_started_at, attempts |
| S11 | PUBLISHING | PUBLISHING (reclaim) | Finalizer | state=PUBLISHING AND lease_expires_at < :now | new token/expiry, publication_attempts+1 |
| S12 | PUBLISHING | PUBLISHED | Finalizer lease holder | state=PUBLISHING AND lease_token=:tok AND pointer holds this snapshot_id | state=PUBLISHED, published_at, lease cleared; index deleted; state_version+1 |
| S13 | PUBLISHING | SUPERSEDED | controller or Finalizer | state=PUBLISHING AND SNAPSHOT_POINTER|CURRENT is a newer PUBLISHED snapshot; controller only after lease expiry. A merely newer candidate does not supersede. | state=SUPERSEDED, superseded_at/by, lease cleared; index deleted; no stable-site write |
| S14 | VALIDATED | SUPERSEDED | controller | state=VALIDATED AND SNAPSHOT_POINTER|CURRENT is a newer PUBLISHED snapshot. NOT a newer/VALIDATED or INVALID candidate. | state=SUPERSEDED, superseded_at/by; index deleted |
| S15 | PUBLISHING | INVALID | Finalizer lease holder | state=PUBLISHING AND lease_token=:tok AND a per-result derived SHA check fails before building | state=INVALID, validation_status=failed, findings; terminal, lease cleared, index deleted; conditional clear of SNAPSHOT_CANDIDATE if it names this snapshot, then restore prior VALIDATED candidate (section 2.3) |
| S16 | VALIDATED | INVALID | controller | state=VALIDATED AND a revalidation precondition detects a stored object mismatch | state=INVALID, terminal; conditional clear of SNAPSHOT_CANDIDATE if it names this snapshot, then restore prior VALIDATED candidate (section 2.3) |

Not allowed: any transition out of a terminal state; VALIDATED to PUBLISHED without PUBLISHING;
PUBLISHING to VALIDATED; any state change without the required token; any work terminal transition
after S5; S6 conditioned on candidate/day-map.

S6 is deliberately pure. VALIDATED is written before any candidate pointer or day-map write, so a
lost candidate/day-map condition cannot cancel VALIDATED or leave the snapshot stuck in SEALING.
Candidate and day-map writes are separate, idempotent steps (section 2.1).

### 2.1 Post-validation promotion (not part of S6; idempotent, loss does not block)

After S6 commits (snapshot VALIDATED), the controller calls, on the same tick or a later sweep:

1. Candidate promotion. Read SNAPSHOT_CANDIDATE|LATEST. If absent or its cycle_key older than this
   snapshot cycle_key: conditional UpdateItem with ConditionExpression attribute_not_exists(cycle_key)
   OR cycle_key < :cycle_key, setting snapshot_id, cycle_key, validated_at. On success, mark the old
   candidate snapshot (if different and still VALIDATED) is NOT superseded here: it stays VALIDATED
   as fallback (it is the rollback target if B becomes INVALID). If the promotion condition fails
   because a newer candidate exists, the older VALIDATED snapshot simply stays a fallback; no S14. Candidate pointer never points at a snapshot that is not VALIDATED/PUBLISHING/PUBLISHED.
2. Day map. Put SNAPSHOT_DAY#<cycle_date>|META = snapshot_id, cycle_key, block_number with condition
   attribute_not_exists(PK) OR cycle_key < :cycle_key. Failure (older than existing same-date
   value) is logged and ignored; never affects state. Date is the cycle UTC date (cycle_key[:8]
   formatted), not block_timestamp date (DESIGN 2.1).
3. Shadow snapshots do not do 1 or 2.

If the controller dies after S6 before 1/2, SNAPSHOT_INDEX still contains the snapshot (VALIDATED).
The next hourly tick repeats 1/2. S6 itself cannot be undone by these steps.

### 2.2 Superseded terminal path (liveness)

- If newer B validates while older A is VALIDATED: promotion of B does NOT supersede A. A stays
  VALIDATED as fallback (still in SNAPSHOT_INDEX) until a newer snapshot is PUBLISHED (S14) or A is
  restored as candidate after B becomes INVALID (2.3).
- If A is PUBLISHING and a newer PUBLISHED current pointer exists: controller (after A lease
  expiry) or the Finalizer itself performs S13 PUBLISHING to SUPERSEDED. A merely newer VALIDATED
  candidate does not supersede A. It must not write stable views after this outcome. The pointer
  condition (cycle_key <) is the backstop.
- Fallback VALIDATED snapshots (not the candidate) remain non-terminal until a newer snapshot is
  actually PUBLISHED (S14); this is what lets a valid older snapshot still publish after the newer
  candidate becomes INVALID. The liveness sweep alerts if this persists >12 h.
- A snapshot whose pointer flip lost (ConditionalCheckFailed because a newer pointer is current)
  must execute S13, not remain PUBLISHING (Revision 1 defect B-3 fixed).
- Bound: every non-terminal snapshot is touched once per hourly controller tick; an aged
  VALIDATED/PUBLISHING is alerted by Discovery PipelineLivenessFindings (DESIGN 8.3). No path
  leaves VALIDATED or PUBLISHING without a successor (candidate promotion or supersede).

### 2.3 INVALID candidate recovery (R2-B2)

- S15/S16 set state=INVALID. In the same or an immediately following idempotent step, the
  controller or Finalizer conditionally clears SNAPSHOT_CANDIDATE|LATEST only if its snapshot_id
  equals this invalid snapshot (ConditionExpression snapshot_id=:id; never delete a newer candidate).
- Then the controller (and the Finalizer when it reads a candidate in state INVALID) recomputes:
  Query SNAPSHOT_INDEX for VALIDATED non-superseded snapshots with cycle_key < this invalid one,
  choose the greatest cycle_key; conditional candidate put (attribute_not_exists(cycle_key) OR
  cycle_key < :cycle_key). If none exists, candidate stays absent and SNAPSHOT_POINTER|CURRENT
  remains the previous PUBLISHED snapshot; the Finalizer returns no_change (no date fallback).
  It must never special-case an INVALID candidate as current.
- S14 ignores INVALID candidates: its condition is only "CURRENT pointer is newer PUBLISHED".
  An older VALIDATED snapshot was not superseded at candidate promotion (it is a fallback), so it
  can still be promoted/published after the newer candidate becomes INVALID.
- Finalizer candidate state handling: VALIDATED -> S10; PUBLISHING -> retry/reclaim; PUBLISHED ->
  no-op; INVALID -> run recovery (clear/repoint) then no_change or publish the restored candidate;
  SUPERSEDED -> no_change. Any other state -> no_change.
- Tests: test_invalid_candidate_clears_candidate_and_restores_prior_valid,
  test_s14_ignores_invalid_candidate, test_finalizer_handles_invalid_candidate_explicitly,
  test_previous_valid_candidate_publishes_after_newer_invalid.

---

## 3. Snapshot-level lease and attempt semantics

- Fields: lease_token (uuid4), lease_owner (request id), lease_expires_at (epoch seconds).
  Missing token or expiry < now means no lease.
- Controller claim (one UpdateItem, before any branch work):

```
ConditionExpression:
  #state IN (:open, :dispatching, :awaiting_workers, :sealing)
  AND (attribute_not_exists(lease_token) OR lease_expires_at < :now)
UpdateExpression:
  SET lease_token = :tok, lease_owner = :owner,
      lease_expires_at = :now + :controller_lease_seconds,   -- 120
      lease_claimed_at = :now
      [when #state = :open: ADD attempt_count :one]           -- protocol build attempt
```

- Controller lease TTL 120 s, Lambda timeout 60 s. Healthy invocation finishes first; killed
  invocation lease is reclaimable by the next hourly tick via SNAPSHOT_INDEX.
- Protocol attempt semantics: attempt_count counts protocol-build attempts. It increments inside the
  lease claim only when state=OPEN; the claim is the attempt (not the failure). A crash after the
  claim consumes one attempt. protocol_attempt_limit default 3. Protocol retry backoff is simply the
  next hourly tick (no separate 60/300 s). After 3 OPEN attempts, or deadline, S3 goes FAILED. A
  crash before claim does not increment; next tick claims and increments.
- Finalizer claim (S10) uses the same lease fields with TTL 120 s and only for VALIDATED/PUBLISHING.
- Snapshot-level attempt counters are separate from per-work-unit stage attempts:
  attempt_count (protocol builds), publication_attempts (Finalizer claims).
- Index lifetime: SNAPSHOT_INDEX holds a snapshot until terminal (through VALIDATED and
  PUBLISHING). It is not deleted at S6. S6 clears the lease but keeps the index. Terminal S2/S3/S7/
  S8/S9/S12/S13/S14/S15 remove it in the same transaction.
- Per-stage attempt fields: work unit has collect_attempts, collect_max_attempts,
  process_attempts, process_max_attempts (defaults 3 and 3 at W0). There is no shared attempts
  field. Each claim increments only its own stage counter and is blocked by that stage max: a
  successful collect on its third attempt does not prevent the Processor claim (W7 permits
  process_attempts 0 < 3). The invocation budget remains the hard ceiling.

---

## 4. Work-unit states

| State | Stage | Meaning | Terminal? |
|---|---|---|---|
| PENDING | collect | work record created; may or may not have been sent | no |
| COLLECTING | collect | a worker holds a lease | no |
| COLLECT_RETRY_WAIT | collect | transient collect failure; next_attempt_at set | no |
| COLLECTED | between | raw committed (raw_sha256), waiting for Processor | no |
| PROCESSING | process | Processor holds a lease | no |
| PROCESS_RETRY_WAIT | process | transient process failure; next_attempt_at set | no |
| SUCCEEDED | process | derived committed (derived_sha256); terminal success | yes |
| DEAD_LETTERED | any | attempts exhausted / non-retryable / deadline; terminal failure | yes |

Terminal set: SUCCEEDED, DEAD_LETTERED. A snapshot in a terminal state, or in SEALING/VALIDATED/
PUBLISHING/PUBLISHED, cannot change any work state: claim/W5/W11/W13 all have the snapshot
ConditionCheck or snapshot condition stated below.

---

## 5. Work-unit transitions

| # | From | To | Owner | Guard (plus snapshot ConditionCheck where marked) | Written |
|---|---|---|---|---|---|
| W0 | none | PENDING | controller | PutItem attribute_not_exists(PK); idempotent. Also called at sealing to create any expected row never created. | snapshot_id, netuid, state=PENDING, collect_attempts=0, process_attempts=0, collect_max_attempts=3, process_max_attempts=3, dispatch_count=0 |
| W1 | PENDING | COLLECTING | worker | state=PENDING AND collect_attempts < collect_max_attempts + snapshot active | state=COLLECTING, lease token/owner/expiry=now+45, collect_attempts+1, collect_claimed_at |
| W2 | COLLECT_RETRY_WAIT | COLLECTING | worker | state=COLLECT_RETRY_WAIT AND next_attempt_at <= now AND collect_attempts < collect_max_attempts + snapshot active | as W1 |
| W3 | COLLECTING | COLLECTING takeover | worker | state=COLLECTING AND lease_expires_at < now AND collect_attempts < collect_max_attempts + snapshot active | new token/owner/expiry, collect_attempts+1; old token invalid |
| W4 | COLLECTING | COLLECTED | worker | state=COLLECTING AND lease_token=:tok + snapshot active | state=COLLECTED, raw_sha256, collected_at, lease removed, snapshot collected_count+1 same tx |
| W5 | COLLECTING | COLLECT_RETRY_WAIT | worker | state=COLLECTING AND lease_token=:tok AND collect_attempts < collect_max_attempts + snapshot ConditionCheck active | state, next_attempt_at=now+backoff, last_error_*, lease removed (same tx) |
| W6 | COLLECTING | DEAD_LETTERED | worker | state=COLLECTING AND lease_token=:tok AND (collect_attempts >= collect_max_attempts OR non-retryable) + snapshot active | state=DEAD_LETTERED, failure_code, failure_source=worker; snapshot failed_count+1; dlq_sent=false then DLQ send |
| W7 | COLLECTED | PROCESSING | Processor | state=COLLECTED AND process_attempts < process_max_attempts + snapshot active | state=PROCESSING, lease, process_attempts+1, process_claimed_at |
| W8 | PROCESS_RETRY_WAIT | PROCESSING | Processor | state=PROCESS_RETRY_WAIT AND next_attempt_at <= now AND process_attempts < process_max_attempts + snapshot active | as W7 |
| W9 | PROCESSING | PROCESSING takeover | Processor | state=PROCESSING AND lease_expires_at < now AND process_attempts < process_max_attempts + snapshot active | new token/owner/expiry, process_attempts+1 |
| W10 | PROCESSING | SUCCEEDED | Processor | state=PROCESSING AND lease_token=:tok + snapshot active | state=SUCCEEDED, derived_sha256, processed_at; snapshot succeeded_count+1 same tx |
| W11 | PROCESSING | PROCESS_RETRY_WAIT | Processor | state=PROCESSING AND lease_token=:tok AND process_attempts < process_max_attempts + snapshot ConditionCheck active | state, next_attempt_at, last_error_*, lease removed (same tx) |
| W12 | PROCESSING | DEAD_LETTERED | Processor | state=PROCESSING AND lease_token=:tok AND (process_attempts >= process_max_attempts OR non-retryable) + snapshot active | state=DEAD_LETTERED, failure_source=processor; snapshot failed_count+1; dlq_sent=false then DLQ send |
| W13 | any nonterminal | DEAD_LETTERED | controller sealer at deadline | snapshot state=SEALING; unit state equals observed non-terminal state (no lease token after SEALING); missing expected rows created by W0 first | state=DEAD_LETTERED, failure_code=deadline_exceeded, failure_source=deadline; snapshot failed_count+1; NO DLQ send |

Claim transaction (W1/W2/W3/W7/W8/W9): TransactWriteItems with (a) work UpdateItem and (b)
ConditionCheck on snapshot META state IN (dispatching, awaiting_workers). A claim can never succeed
after S5.

Retry-wait transaction (Revision 2 fix B-4): W5 and W11 are TransactWriteItems exactly like
success/terminal transitions: work UpdateItem plus ConditionCheck on snapshot META state IN
(dispatching, awaiting_workers). If the check fails (snapshot became SEALING), the work write is
cancelled: handler acks, sends no delayed message, writes no retry state. No work state mutates
after SEALING.

Success / terminal-failure / retry transactions. W4/W10/W6/W12 are TransactWriteItems with work CAS
and snapshot UpdateItem (ADD collected_count|succeeded_count|failed_count :one with snapshot active
condition). The counter cannot increment twice: duplicate completion fails the work condition in
the same transaction. W13 is a transaction: work state=observed -> DEAD_LETTERED and snapshot ADD
failed_count :one condition state=:sealing.

Attempts / backoff.

- Collect stage uses collect_attempts and collect_max_attempts; process stage uses process_attempts
  and process_max_attempts. Independent, default max 3, never reset. Successful collect on collect
  attempt 3 leaves process_attempts 0, so W7 can claim (test
  test_collect_third_attempt_still_allows_process_claim).
- Every successful claim increments its stage counter by exactly one. A failure does not change it.
- Backoff: after collect attempt 1 -> next_attempt_at=now+60; after 2 -> now+300; on attempt 3 the
  worker must W6 (collect_attempts >= max blocks W1/W2/W3). Same for process attempts.
- No path may reset an attempt counter. The invocation budget remains the hard cost ceiling.
- Retryability: transient RPC/timeout/throttle/S3 5xx/DDB throttle -> retry wait. Non-retryable:
  PROTOCOL_SNAPSHOT_MISSING, PROTOCOL_SHA_MISMATCH, PROTOCOL_BLOCK_MISMATCH,
  PROTOCOL_RECORD_MISSING, RESULT_CONFLICT, WEIGHT_PARTS_CONFLICT, BLOCK_PIN_VIOLATION,
  PROTOCOL_BURN_MISSING -> immediate W6/W12. BLOCK_UNAVAILABLE retryable until attempts run out
  (same block every time). Budget exhaustion -> no claim; unit stays non-terminal; PARTIAL at
  deadline.
- Work lease TTL 45 s; worker timeout 30 s, Processor 15 s; SQS visibility 120 s (collection) and
  900 s (process). Killed invocation message returns after visibility; lease expired -> W3/W9.

---

## 6. Conditional-write cookbook (exact expressions)

All :now integer epoch seconds computed once per invocation; use ExpressionAttributeNames for
reserved names. Field names are exactly DESIGN 2.5.

**6.1 Collect claim (W1/W2/W3):**

```
ConditionExpression:
  "((#state = :pending)
    OR (#state = :collect_retry_wait AND #next_attempt_at <= :now)
    OR (#state = :collecting AND #lease_expires_at < :now))
   AND #collect_attempts < #collect_max_attempts"
UpdateExpression:
  "SET #state = :collecting, lease_token = :tok, lease_owner = :owner,
       lease_expires_at = :expires, collect_attempts = #collect_attempts + :one,
       collect_claimed_at = :now, updated_at = :now"
```

6.2 Process claim (W7/W8/W9): identical with COLLECTED / PROCESS_RETRY_WAIT / PROCESSING,
process_attempts / process_max_attempts, process_claimed_at.

6.3 Snapshot ConditionCheck: same TransactWriteItems, on SNAPSHOT META: state IN (dispatching,
awaiting_workers). Used by claims, W4/W5/W6/W10/W11/W12.

6.4 Success (W4/W10): work condition state=:collecting AND lease_token=:tok (or :processing) ->
state=:collected/:succeeded, raw_sha256/derived_sha256, timestamp, lease removed; snapshot state IN
(dispatching, awaiting_workers) ADD collected_count / succeeded_count +1. Same tx.

6.5 Terminal failure (W6/W12): work condition stage+token and (collect_attempts>=collect_max_attempts
OR nonretryable; or process equivalent); snapshot active ADD failed_count+1. Same tx. Set
dlq_sent=false and send DLQ message after commit; on success conditionally set dlq_sent=true.

6.6 Retry wait (W5/W11): work condition stage+token+attempts<max -> state=*_RETRY_WAIT,
next_attempt_at=now+delay, last_error fields, lease removed. ALSO snapshot ConditionCheck active
same transaction. Then SendMessage DelaySeconds=delay. If ConditionCheck fails -> no write, ack,
no delayed message.

6.7 Deadline marking (W13): during SEALING, for each non-terminal work record:
ConditionExpression state=:observed_state; SET state=DEAD_LETTERED, failure_code=deadline_exceeded,
failure_source=deadline; snapshot state=:sealing ADD failed_count :one. (No lease token.)
Missing expected rows are first created by W0 (idempotent attribute_not_exists puts), then marked
W13. The sealer loops: after each batch it re-queries; if W13 condition failed because the observed
state changed (e.g. late completion committed), it re-reads and retries that unit until every
expected unit is SUCCEEDED or DEAD_LETTERED. It must never drop a unit. It may release the lease and
retry next tick if a conflict persists, but must not classify until succeeded+failed==expected.

6.8 Seal CAS (S5):
ConditionExpression: state IN (dispatching, awaiting_workers) AND lease_token = :tok
 AND (succeeded_count + failed_count = expected_count OR :now >= deadline_at).
After S5, S6/S7/S8/S9 evaluation reads Query-derived work states and runs ensure_work_units to
create any missing expected row (W0) before W13.

6.9 Classification CAS (S6/S7/S8/S9): guard state=:sealing AND lease_token=:tok plus the outcome
predicate; ONE outcome; no candidate/day-map condition in this transaction.

6.10 Pointer commit (S12 prerequisite): UpdateItem on SNAPSHOT_POINTER|CURRENT with
ConditionExpression attribute_not_exists(cycle_key) OR cycle_key < :cycle_key and set snapshot_id,
cycle_key, publication_seq, block_number, block_hash, published_at, publication_sha256. If this
fails because a newer pointer is current, execute S13.

6.11 Candidate / day map (separate idempotent steps after S6; see 2.1):
- candidate: condition attribute_not_exists(cycle_key) OR cycle_key < :cycle_key; on
  ConditionalCheckFailed the older VALIDATED snapshot stays a fallback (no SUPERSEDED). On success
  the old candidate snapshot (if still VALIDATED) stays VALIDATED fallback; it is superseded only
  by S14 after a newer snapshot is PUBLISHED.
- day map: condition attribute_not_exists(PK) OR cycle_key < :cycle_key; failure logged and ignored
  (index only). Neither can cancel S6.

6.12 Supersede (S13/S14): condition state in (VALIDATED,PUBLISHING) (for S13 also lease expired
unless Finalizer itself does it) and SNAPSHOT_POINTER|CURRENT is a newer PUBLISHED snapshot (NOT a
mere newer candidate). SET state=SUPERSEDED, superseded_at, superseded_by; clear lease; delete index.
No pointer/stable write.

---

## 7. Idempotency and failure matrix

Write = ledger write that records the outcome. Check = condition that decides it. Nothing else writes.

| Scenario | What is written | What is checked / outcome |
|---|---|---|
| Duplicate SQS delivery while lease live | none | W1/W3 conditional fail (lease unexpired); log claim_lost; ack; live token owner continues |
| Duplicate after SUCCEEDED/DEAD_LETTERED | none | terminal no-op AFTER DLQ repair path (if DEAD_LETTERED and dlq_sent=false, retry DLQ send first) |
| Duplicate after snapshot terminal | none | handler reads snapshot terminal -> ack; no chain IO |
| Worker dies after S3 write before W4 | state stays COLLECTING with old token; after lease expiry + visibility the next delivery W3: new token, collect_attempts+1. Raw object adopted by identity (snapshot_id, netuid, block hash/number): validate schema, compute actual SHA, record it, do NOT require a rebuild to equal it. Then W4. | W3 condition; identity check; SHA recorded; no overwrite; collected_at pinned to snapshot.created_at so rebuild is deterministic too |
| Worker dies before S3 write | lease expiry, W3, rerun | no object -> proceed |
| Lease expiry while old worker runs | new claim W3 sets token B + collect_attempts+1. Old W4 condition lease_token=A fails whole transaction (no counter update); old W6/W5 also fail. Log stale_lease and ack. | no double counter; new token owner continues |
| Duplicate completion | only one W4/W10 transaction commits | state+lease_token fails for the other; no counter change |
| Worker times out after 30 s | nothing changes; lease 45 s expires; message visible at 120 s; W3 | claim requires lease_expires_at<now |
| Retry backoff | W5/W11 conditional + snapshot ConditionCheck; on success SendMessage DelaySeconds=60/300 and return success so ESM deletes current; if SendMessage throws raise -> SQS retry. Delivery arriving before next_attempt_at does not claim; re-sends one delayed message or raises. | next_attempt_at <= now in W2/W8; early delivery changes no state |
| Retry wait after SEALING (B-4) | no write; no delayed message | W5/W11 TransactWriteItems includes snapshot ConditionCheck state IN (dispatching, awaiting_workers); conditional failure cancels whole transaction |
| Attempts exhausted | W6/W12 + failed_count+1; set dlq_sent=false, SendMessage to collection/process DLQ (attrs snapshot_id netuid error_code). Success -> dlq_sent=true. If send fails raise; later delivery sees DEAD_LETTERED + dlq_sent=false and retries send BEFORE terminal no-op. | stage attempt condition; return success after DLQ send so ESM deletes source |
| Deadline dead-letter (B-5/I-13) | S5 -> SEALING; ensure missing expected rows W0; W13 every nonterminal -> DEAD_LETTERED deadline_exceeded; failed_count+1 each; classify PARTIAL. NO per-unit DLQ send; alert via ConformanceFindings (findings>=1). | W13 state=observed; sealer loops on conflict; manifest lists missing and failure_source=deadline |
| Controller dies mid-dispatch | state DISPATCHING, lease expires. Next hourly index sweep claims; ensure_work_units (idempotent) creates missing; Query PENDING dispatch_count=0; send; S4 when all rows exist + dispatch_count>=1. | repeated sends tolerated by claim conditions |
| Controller dies after protocol S3 Put before S1 (no protocol_sha recorded) | state OPEN. Next tick GETs existing object at canonical key, decodes, verifies snapshot_id, block number/hash, schema/block identity; computes SHA of actual stored bytes and conditionally records protocol_sha256; adopts it (no rebuild, no overwrite) -> S1. If object missing -> build deterministic bytes. | adoption by block identity; gzip deterministic; see DESIGN 3.5 |
| Controller dies after S5 before manifest | state SEALING, lease expiry; next tick reclaims, re-queries, rebuilds manifest deterministically (sealed_at stored) and classifies. | S5 committed; no re-open |
| Sealer crash after manifest before S6/S8/S9 | state SEALING; re-validate, rewrite identical manifest, classify | manifest hash stable |
| Work completion after SEALING | transaction snapshot ConditionCheck fails | no counter change; handler reads state and acks |
| INVALID candidate (S15/S16) | clear candidate if this snapshot, restore greatest older VALIDATED from index; older VALIDATED fallback may publish; invalid candidate never supersedes | test_invalid_candidate_clears_candidate_and_restores_prior_valid |
| newer VALIDATED candidate; older valid remains | older stays VALIDATED fallback; S14 ignores candidate-only; only CURRENT newer PUBLISHED supersedes | no candidate-based supersede; no fallback loss |
| PUBLISHING pointer loses to newer (B-3) | S13 PUBLISHING to SUPERSEDED (controller after lease expiry or Finalizer on read); index removed; no stable write | pointer condition backstop; state not left PUBLISHING |
| VALIDATED older than newer candidate | stays VALIDATED fallback; S14 only after a newer snapshot is PUBLISHED; if the newer candidate becomes INVALID it is restored | no candidate-based supersede; S14 checks CURRENT pointer only |
| Candidate pointer set before day map write fails/collides | day-map write separate conditional; failure logged+ignored; VALIDATED unaffected | day-map cycle date = cycle date; no midnight collision; condition newer only |
| Publisher crash before pointer flip | publication objects + PUBLICATION row, state PUBLISHING, old pointer | retry after lease expiry S11 verifies SHAs, rewrites if needed, flips pointer |
| Publisher crash after pointer flip before PUBLISHED | pointer == this snapshot; state PUBLISHING | retry ALWAYS rewrites stable site files (only immutable steps 4-5 skipped); sets S12 PUBLISHED (B-6 fix) |
| Publisher crash after stable files before PUBLISHED | same | S12 only |
| Publisher wants older than current | pointer CAS fails -> S13 SUPERSEDED; no stable write | read pointer, abort |
| Derived changed after validation (I-7) | PUBLISHING->INVALID S15; no pointer move | recompute SHA of every derived object vs manifest.derived_sha256 before building |
| Publisher crash / repeated submission | same bytes (publication inputs captured, fixed clock, inputs_sha256) | reuse stored publication_inputs.json; DESIGN 6.3 |
| Finalizer no candidate | none | status no_change; never date fallback |
| Finalizer 18:00 | if 06:00 published -> candidate PUBLISHED -> no-op; if 06:00 failed -> candidate VALIDATED/PUBLISHING -> retry | explicit |
| Config read error (B-8) | none; fail closed; raise after log; no legacy use | no branch falls back; off only via valid mode=off item |
| Mode off with in-flight SQS snapshot work (I-9) | none: worker/Processor snapshot branch reads mode first; unless snapshot kind enabled (shadow for shadow, full for on) -> ack no-op before budget and chain | mode gate before budget |
| Protocol snapshot object missing at worker | W6 DEAD_LETTERED PROTOCOL_SNAPSHOT_MISSING + failed_count+1 | no all-subnet API, no fallback |
| Protocol SHA/block mismatch | W6 PROTOCOL_SHA_MISMATCH / PROTOCOL_BLOCK_MISMATCH | no zero fill; snapshot not complete |
| gate row / credited_flow legitimately null | allowed nullable field; unit continues; quality flag | mapping table DESIGN 3.5 |
| non-root incentive_burn missing/unmeasured | protocol validation finding => snapshot FAILED/INVALID; worker never SUCCEEDED with missing burn | required-field check; _generate_rankings row skip cannot reduce rows. Netuid 0 is the narrow R2.5 root exception: incentive_burn.status=not_applicable with numeric burn_share 0.0 (from absent MinerBurned storage) and weights from its v2 call; row is kept, not skipped |
| Block unavailable | W5/W11 retry (ConditionCheck active), after attempts W6 BLOCK_UNAVAILABLE; same block only | no re-pin |
| Budget exhausted before claim | no claim write; unit PENDING/RETRY_WAIT | deadline -> PARTIAL; next full snapshot includes all |
| Claim after deadline SEALING | ConditionCheck active fails | no state change; ack |
| Deadline with pending work | S5 -> SEALING; W0 create missing expected rows; W13 all nonterminal; failed_count; S8 PARTIAL | after mark succeeded+failed==expected (INV-12) |
| 144/145 SUCCEEDED | S8 PARTIAL; findings; pointer unchanged; status shows missing | never VALIDATED |
| Two controller invocations overlap | one snapshot lease; other claim fails and skips | state CAS token prevents both |
| Two snapshots same cycle | S0 transaction: one commits; loser reads winner and continues | INV-1 |
| Controller misses 00:05 (I-20) | no snapshot for that tick; next hourly tick within UTC date claims FULL_DAY and opens catch-up full snapshot using its own cycle_key | exactly one full per cycle date; no backdating; no lost day before cutoff |
| Day-map midnight | day key=cycle UTC date, not block_timestamp date; single FULL_DAY slot per date | no collision; block_timestamp still recorded |

---

## 8. Invariants the ledger tests assert (state-machine level)

1. A terminal snapshot never appears as from in any successful transition; any attempt returns false.
2. Snapshot state is one of the 13 in section 1; work state one of the 8 in section 4. Unknown = validation finding.
3. succeeded_count increases only on W10; failed_count only on W6/W12/W13; collected_count on W4. Each terminal work record is counted exactly once (same transaction as the state write). No decrement.
4. After deadline marking before classification: succeeded_count + failed_count == expected_count; Query-derived counts equal counters; every expected netuid has exactly one WORK record (W0 at sealing creates missing ones). VALIDATED implies all expected SUCCEEDED.
5. SEALING never returns to an active state. PARTIAL/INVALID/FAILED/SUPERSEDED/SHADOW_COMPLETE/OBSERVED never become VALIDATED/PUBLISHED. VALIDATED/PUBLISHING only go forward (VALIDATED -> PUBLISHING -> PUBLISHED/SUPERSEDED/INVALID, VALIDATED -> SUPERSEDED/INVALID).
6. One work record per (snapshot_id, netuid); at most one Snapshot per cycle; at most one FULL_DAY per UTC date.
7. Each claim increments exactly one of collect_attempts/process_attempts by exactly one; neither decreases; no claim passes the stage max. After successful collect at collect_attempts=3, process_attempts=0 < 3 so W7 is allowed.
8. If a work record has lease_token T and state COLLECTING/PROCESSING, a transition away is conditioned on T or on a later claim replacing T after lease expiry. W5/W11 also require the snapshot active ConditionCheck; after SEALING none succeeds.
9. SEALING prevents claim, success, retry-wait, terminal-failure writes via snapshot ConditionCheck. All post-S5 transitions are blocked except W13.
10. Every non-terminal snapshot eventually reaches terminal or is candidate/publisher/fallback: a prior VALIDATED snapshot remains non-terminal fallback until a newer snapshot is PUBLISHED (then S14) or is restored as candidate after an INVALID newer candidate. PUBLISHING superseded when a newer pointer is PUBLISHED (S13). Controller sweep via SNAPSHOT_INDEX (kept until terminal) and liveness alert bound (12 h).
11. Candidate pointer never points at a snapshot in a state other than VALIDATED/PUBLISHING/PUBLISHED. On INVALID (S15/S16) the pointer is conditionally cleared and restored to the latest prior VALIDATED (section 2.3); S14 ignores INVALID candidates.
12. A config read error never produces an off-mode legacy action; off requires a valid mode=off item.
