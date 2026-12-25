# AGENTS.md: TAO Mining Intelligence

Read `.kiro/steering/handoff.md` first. It holds the current state, what is deployed, the open defects and the
next actions. This file is the short version of the rules.

## What this is
An AWS pipeline (Lambda, DynamoDB, S3, CloudFront, EventBridge Scheduler) that collects Bittensor subnet data once a day,
computes miner and staker metrics, and publishes `rankings.json` and `staking_rankings.json`. Account 651484323929,
us-east-1, CLI profile `tao`. Personal account, free-tier bound.

## State in one line
Production is `99ab7fd`, deployed 2026-12-24 05:43 UTC. 363 tests passed there; 759 pass in the local
working tree (not committed or deployed). The 06:00 UTC Finalizer run succeeded after the overflow fix:
143 rankings, fresh site at 06:00:52 UTC, alarm OK, zero Lambda Errors. Local batches add data-quality
fixes, v440-v602 protocol collection and Phase 2: Incentive Burn is now MinerBurned[netuid].bits/2**32
(owner_incentive_diagnostic separate; weight burn slot distinct), the RANKING|LATEST item-size guard
(soft 368,640 / hard 409,600 B), the local-only realized-emission study (R3 deferred), and the Taostats
validator. The R2.7 Collector timing gate and product sign-off are pending before deploy. 60 non-default
weights remain APR-unvalidated. See the handoff, `kb/protocol-snapshot.md` and
`.kiro/specs/realized-emission-2026-12/`.

## Rules
1. **Do not deploy, commit or push without the user's approval.** Approval can cover a named batch.
2. **The agent sandbox cannot use AWS** (`~/.aws` is unreadable and this is not an Isengard account). The user runs
   AWS commands in their terminal and pastes output. Scripts in `scripts/` are built for that.
3. **TDD.** Write the failing test first. Property tests prove structure only; **golden tests**
   (`tests/unit/test_golden_chain.py`, `tests/fixtures/chain_golden.json`) prove values against the chain and Taostats.
4. **After any formula change run** `python scripts/validate_chain_assumptions.py` (and, after a deploy and a Finalizer
   run, `python scripts/validate_all_metrics.py`). Both need only internet.
5. **Cost safety lives in code**: `lambda/src/execution_budget.py` (daily caps), CDK timeouts, zero retries, and a CDK test that
   recomputes the worst-case GB-seconds. Do not loosen a cap or timeout without re-running `pytest tests/cdk`.
   Manual invocations spend the daily caps (the Finalizer has exactly two a day).
6. **Never `int()` a chain storage value**; use `src.chain_values.to_int`.
7. **Keep docs in the same commit as the change** (`.kiro/steering/coding-standards.md`, Document Freshness Rule).
8. No em dashes in prose you write for the user.

## Commands
```bash
python3.12 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
pytest tests/ -q
python scripts/validate_chain_assumptions.py
python scripts/validate_all_metrics.py
python scripts/generate_metrics_reference.py     # regenerates kb/metrics-reference.md from docstrings
# user terminal only:
AWS_PROFILE=tao bash scripts/deploy.sh --skip-validation 2>&1 | tee output/deploy.txt
AWS_PROFILE=tao bash scripts/verify_deploy.sh
```

## Where things are
- Metrics: `lambda/src/processor/metrics.py`; handlers in `lambda/src/*/handler.py`; infra `cdk/stacks/pipeline_stack.py`.
- Visual explanations: `status-2026-12-18.html`, `math-and-test-review.html`, `apy-explained.html`, `architecture-review.html`
  (open in a browser; the user prefers this style for complex information).
- `output/` is gitignored local evidence and is absent on a fresh clone.
