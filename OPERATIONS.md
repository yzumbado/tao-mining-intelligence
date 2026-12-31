# TAO Mining Intelligence — Operations Manual

## Prerequisites

| Tool | Install | Verify |
|------|---------|--------|
| Python 3.12+ | `brew install python@3.12` | `python3.12 --version` |
| AWS CLI | `brew install awscli` | `aws --version` |
| CDK CLI | `npm install -g aws-cdk` | `cdk --version` |
| Docker (colima) | `brew install docker colima && colima start` | `docker --version` |
| Node.js (for CDK) | `brew install node` | `node --version` |

## AWS Account Setup

### 1. Create IAM user (if needed)

- AWS Console → IAM → Users → Create user
- Name: `<your-name>-admin`
- Attach policy: `AdministratorAccess`
- Create access key: Security credentials → Create access key → CLI

### 2. Configure profile

```bash
aws configure --profile tao
# Access Key ID: <from step 1>
# Secret Access Key: <from step 1>
# Region: us-east-1
# Output: json
```

### 3. Verify access

```bash
aws sts get-caller-identity --profile tao
# Should return your account ID and user ARN
```

## Deployment

### First-time deployment

```bash
cd /path/to/tao-mining-intelligence
source .venv/bin/activate

# 1. Run tests (must all pass)
pytest tests/ -q

# 2. Verify Docker image builds and imports resolve
docker build -t test-imports lambda/
docker run --rm --entrypoint python test-imports -c "from src.discovery.handler import handle; print('OK')"
docker run --rm --entrypoint python test-imports -c "from src.subnet_collector.handler import handle; print('OK')"
docker run --rm --entrypoint python test-imports -c "from src.processor.handler import handle; print('OK')"
docker run --rm --entrypoint python test-imports -c "from src.finalizer.handler import handle; print('OK')"

# 3. Bootstrap CDK (one-time per account/region)
AWS_PROFILE=tao cdk bootstrap aws://<ACCOUNT_ID>/us-east-1

# 4. Deploy
AWS_PROFILE=tao cdk deploy TaoPipeline --require-approval never
```

### Subsequent deployments (code changes)

Use the deploy script. It checks prerequisites, runs the tests, optionally the validation gate, runs
`cdk deploy`, and fails loudly unless the stack ends `UPDATE_COMPLETE`:

```bash
AWS_PROFILE=tao bash scripts/deploy.sh --skip-validation 2>&1 | tee output/deploy.txt
AWS_PROFILE=tao bash scripts/verify_deploy.sh          # SN1 and SN95 by default, or pass netuids
```

`--skip-validation` is the normal choice right after a formula change, because the gate compares fresh chain
values with the OLD deployed output. The gate's price tolerance (2%) also ignores data age (known defect).
`verify_deploy.sh` invokes the collector for the chosen subnets (spends collector budget), waits for the Processor,
and checks the derived values (price, pool, registration cost, yield, APR, `incentive_burn`). Zero miner yield is
accepted when `burn_share` is 0.99 or more. It writes `output/verify-deploy.md`.

The agent sandbox cannot run these (no access to `~/.aws`); the user runs them and pastes the output.

### Snapshot Spine v1 rollout (deployed 2026-12-31, mode=shadow)

Bootstrap and deploy are complete. `CONFIG|SNAPSHOT_SPINE` mode=off was written with a conditional PutItem and
read back before CDK deployed commit `d94afed` (stack `UPDATE_COMPLETE` 13:56:31 UTC; 10 alarms, 8
EventInvokeConfigs, 146 legacy schedules by 2026-12-31; 144 at deploy). Config is `mode=shadow`. The first controller tick at 14:05 UTC
completed in 6.963 s / 101 MB and wrote protocol snapshot `snap-20261230T14Z-b9833941` OBSERVED. Discovery at
14:24 UTC published 0 liveness findings and `tao-pipeline-liveness` is OK. The first daily shadow attach at
00:05 UTC on 2026-12-31 produced `snap-20261231T00Z-b9838122` INVALID with 3 non-finite findings at
`roi_estimate.days_to_recoup` for netuids 44/62/109; all 7 workers succeeded. The ROI finite-9999 sentinel,
same-snapshot Discovery status refresh and ActiveSchedules pagination fixes are live in commit `c9ee123`,
deployed 2026-12-31 15:55 UTC (stack UPDATE_COMPLETE, config shadow, 10 alarms OK). The next required shadow
cycles are 1 Jan and 2 Jan 2027 00:05 UTC; earliest cutover is 2027-01-03 00:05 UTC if both cycles reach
SHADOW_COMPLETE with ready evidence, and the full-pass, seal-tick and full publication gates pass.

Before deploying the fail-closed Snapshot Spine code, write `CONFIG|SNAPSHOT_SPINE` with `mode="off"` and the
DESIGN 2.7 defaults, then read it back and confirm `mode=off`. Missing, malformed or unreadable config is an
error after bootstrap, never off. Bootstrap is not part of the CDK deploy.

After deploy: `tao-snapshot-controller` runs hourly at minute 5 UTC with target retry 0 (cap 26/day, 60 s,
256 MB). The existing `tao-collection` queue feeds the collector as the snapshot work queue. Discovery
publishes `PipelineLivenessFindings` hourly in all valid modes and refreshes `data/snapshot_status.json`;
the alarm is `tao-pipeline-liveness` (replaces `tao-schedules-low`), with the same 10-alarm limit.

Operator rollout: set `mode=shadow` for the expanded cohort (default [0,1,24,35,44,62,109]); require at
least two consecutive `SHADOW_COMPLETE` snapshots plus a ready baseline comparison and shadow publication dry
run. Set `mode=on` before the UTC date's attach tick (00:05 or a same-date catch-up before 12:00); the
first full tick wins `FULL_DAY#<date>` and only then deletes legacy `tao-subnet-*` schedules. Do not switch
to on after that date's shadow attach; wait for the next UTC date. Rollback needs no deploy: set `mode=off`,
`on_since=null`, `force_legacy_reseed=true`; Discovery recreates every active subnet schedule and clears the
flag after all succeed. Monitoring resumes through `PipelineLivenessFindings` (legacy ActiveSchedules < 50).
The local suite is 1147 passed, including tests/unit/test_snapshot_remediation_contract.py (50),
tests/cdk/test_snapshot_remediation_stack.py (3), tests/unit/test_snapshot_review_r2_contract.py (5),
tests/unit/test_snapshot_archive_fallback.py (12, Gate 4 R4.9 primary-then-explicit-archive worker fallback),
tests/unit/test_snapshot_post_shadow_fixes.py (13, finite ROI sentinel, same-snapshot status refresh,
ActiveSchedules pagination) and tests/cdk/test_alarm_coverage.py (4, 2026-12-31 coverage adjustment);
the contract test enforces the <=12 light pin+build JSON-RPC call budget and the production light tick
measured 6.963 s / 101 MB. The full pass and full publication timing gates remain. The 2026-12-31 alarm
coverage adjustment is local only (commit `ed0bdb2`, array-form fix uncommitted): one `tao-dlq-not-empty`
metric-math alarm using `MAX([FILL(m_collection, 0), FILL(m_process, 0)])` replaces the two per-DLQ alarms and
`tao-snapshot-controller-errors` is added, keeping 10 alarms with existing thresholds and SNS actions. The first
deploy attempt was rejected by CloudWatch for positional MAX and rolled back; the array form was validated
read-only with CloudWatch GetMetricData (12 datapoints), and production still has the old 10-alarm composition
from `c9ee123` until a later successful deploy. Full pre-cutover live gates are in the handoff and
`kb/snapshot-spine.md`.

Read-only local Gate 4 measurements: `.venv/bin/python scripts/snapshot_gate4_measure.py all` (or `light`,
`worker`, `oldblock`). It uses public Finney and writes evidence to `output/snapshot-gate4-*.json`; it needs
no AWS credentials and makes no writes. The remaining live gates (full pass, seal tick, full publication
timing, shadow cycles and cutover) are tracked in the handoff and `kb/snapshot-spine.md`.

Manual path: `pytest tests/ -q`, `docker build -t test-imports lambda/`, `AWS_PROFILE=tao cdk deploy TaoPipeline --require-approval never`.

### Teardown (removes everything except DynamoDB and data bucket)

```bash
AWS_PROFILE=tao cdk destroy TaoPipeline
# DynamoDB table and data bucket have RemovalPolicy.RETAIN — delete manually if needed
```

## Deployment Verification Checklist

After `cdk deploy` succeeds, verify these signals:

### ✅ All resources exist

```bash
# Lambdas (7 functions, all Image type)
aws lambda list-functions --profile tao --region us-east-1 \
  --query "Functions[?starts_with(FunctionName, 'tao-')].{Name:FunctionName,Timeout:Timeout}" \
  --output table

# Expected (7 functions):
# tao-discovery          (60s timeout)
# tao-subnet-collector   (30s timeout, 1024MB)
# tao-processor          (15s timeout)
# tao-finalizer          (120s timeout)
# tao-researcher         (30s timeout)
# tao-market-observer    (120s timeout)
# tao-strategizer        (60s timeout, no trigger)
```

```bash
# DynamoDB table is ACTIVE
aws dynamodb describe-table --profile tao --region us-east-1 \
  --table-name tao-pipeline --query "Table.TableStatus" --output text
# Expected: ACTIVE
```

```bash
# S3 buckets exist
aws s3 ls --profile tao | grep tao-intelligence
# Expected: tao-intelligence-<account-id> and tao-intelligence-site-<account-id>
```

```bash
# SQS queues (2: processing queue + DLQ)
aws sqs list-queues --profile tao --region us-east-1 \
  --queue-name-prefix tao --query "QueueUrls | length(@)" --output text
# Expected: 2
```

```bash
# EventBridge rule is ENABLED (hourly Discovery)
aws events list-rules --profile tao --region us-east-1 \
  --name-prefix tao --query "Rules[].{Name:Name,State:State}" --output table
# Expected: tao-hourly-discovery | ENABLED
```

```bash
# CloudWatch alarms are OK (not in ALARM state)
aws cloudwatch describe-alarms --profile tao --region us-east-1 \
  --alarm-name-prefix Tao --query "MetricAlarms[].{Name:AlarmName,State:StateValue}" --output table
# Expected: All alarms in OK state (including TaoPipeline/StaleSubnets)
```

### ✅ CloudFront is accessible

```bash
# Get distribution URL
aws cloudfront list-distributions --profile tao --region us-east-1 \
  --query "DistributionList.Items[0].DomainName" --output text
# Visit https://dkfh19zkgqq18.cloudfront.net
```

## First Pipeline Run

### Manual trigger

```bash
aws lambda invoke --profile tao --region us-east-1 \
  --function-name tao-discovery \
  --payload '{}' \
  /tmp/discovery-response.json && cat /tmp/discovery-response.json
```

### Expected flow

```
tao-discovery (discovers active subnets, checks staleness)
    → creates one-time EventBridge schedule per subnet (zero retries)
        → tao-subnet-collector (collects one subnet, 30s cap)
            → records collection_attempt_at
            → stores raw snapshots to S3
            → sends message to tao-process-subnet queue
                → tao-processor (computes metrics, 15s cap)
                    → stores derived metrics to S3
                    → writes profiles to DynamoDB
                    → creates next one-time schedule (+24h ±10 min)
                        → loop continues indefinitely

tao-finalizer (EventBridge, 06:00 + 18:00 UTC, 120s cap)
    → reads derived metrics from S3
    → generates rankings + briefing + HTML site
    → uploads to site bucket → CloudFront

Every Lambda starts with an atomic daily invocation budget check and fails
closed if the counter cannot be read. See `src/execution_budget.py`.
```

After the first Discovery invocation, subnets become self-scheduling. Each subnet creates its own next schedule after processing. Discovery only re-seeds subnets that stop self-scheduling.

### Monitor execution

```bash
# Watch Discovery logs
aws logs tail TaoPipeline-DiscoveryLogs3D5197B7-mOa7CLhtd4yS --profile tao --region us-east-1 --follow

# Watch collector logs (high volume — one invocation per subnet)
aws logs tail TaoPipeline-SubnetCollectorLogsB887CE49-ik3z09VrOeW7 --profile tao --region us-east-1 --follow

# Watch processor logs
aws logs tail TaoPipeline-ProcessorLogs811939FE-nu3mqrgicJMk --profile tao --region us-east-1 --follow

# Watch finalizer logs
aws logs tail TaoPipeline-FinalizerLogsE140009E-rAE2Bcqp5L1f --profile tao --region us-east-1 --follow

# Check active EventBridge schedules (self-scheduling loops)
aws scheduler list-schedules --profile tao --region us-east-1 \
  --query "Schedules | length(@)" --output text
# Expected: 100+ (one per actively self-scheduling subnet)
```

### Verify pipeline completed

```bash
# Check S3 for outputs
aws s3 ls --profile tao s3://tao-intelligence-651484323929/derived/ --recursive | tail -5

# Check site was generated
aws s3 ls --profile tao s3://tao-intelligence-site-651484323929/site/

# Check rankings exist
aws s3 cp --profile tao s3://tao-intelligence-site-651484323929/site/data/rankings.json - | python -m json.tool | head -20
```

## System Health Check

Run these commands to verify the autonomous system is operating correctly:

```bash
# 1. How many subnets are self-scheduling?
aws scheduler list-schedules --profile tao --region us-east-1 \
  --query "Schedules | length(@)" --output text
# Expected: 100+ (should match active subnet count)

# 2. Is the staleness alarm OK?
aws cloudwatch describe-alarms --profile tao --region us-east-1 \
  --alarm-names "TaoPipeline/StaleSubnets" \
  --query "MetricAlarms[0].StateValue" --output text
# Expected: OK

# 3. Any messages in DLQ?
aws sqs get-queue-attributes --profile tao --region us-east-1 \
  --queue-url "https://sqs.us-east-1.amazonaws.com/651484323929/tao-process-subnet-dlq" \
  --attribute-names ApproximateNumberOfMessages \
  --query "Attributes.ApproximateNumberOfMessages" --output text
# Expected: 0

# 4. When was the site last updated?
aws s3api head-object --profile tao --region us-east-1 \
  --bucket tao-intelligence-site-651484323929 --key site/index.html \
  --query "LastModified" --output text
# Expected: within last 4 hours

# 5. Recent Discovery Lambda invocations (should be hourly)
aws logs filter-log-events --profile tao --region us-east-1 \
  --log-group-name TaoPipeline-DiscoveryLogs3D5197B7-mOa7CLhtd4yS \
  --start-time $(date -v-6H +%s000) \
  --filter-pattern "subnets_seeded" \
  --query "events[].message" --output text | tail -5
```

## Daily Operations

The pipeline runs by itself. Check it with the commands above or `scripts/aws_status_report.sh`.

- **Discovery Lambda** runs hourly (cap 24 a day), detects new subnets and re-seeds stale loops
- **Self-scheduling loops** collect each subnet once every 24 hours (+/-10 min jitter)
- **Finalizer** builds rankings and the site at 06:00 and 18:00 UTC (cap 2 a day)
- **Staleness**: a subnet is stale when the newest of `collected_at`, `processed_at`, `collection_attempt_at` is
  older than `max_staleness_hours` (default 26, overridable in DynamoDB `CONFIG|REFRESH_POLICY`). The alarm
  `tao-subnets-stale` fires only when 10 or more subnets are stale for 2 hours, so one or two stuck subnets are
  silent. Check `metadata.json` for old `processed_at` values.

**When to intervene**:
1. **Alarm email** (10 alarms route to SNS) → read the alarm name, check the matching Lambda log group
2. **DLQ has messages** → Inspect messages, fix root cause, redrive
3. **Site not updating** → Check Finalizer logs, verify derived metrics exist in S3
4. **A subnet's `processed_at` is more than 30 hours old** → see "Subnet stalled" below

### Daily invocation budgets (manual invocations spend them)

Every Lambda calls `acquire_invocation_budget` first. Caps per UTC day: collector 200, processor 400,
discovery 24, market observer 24, finalizer 2, researcher 200, strategizer 2. A call over the cap returns
`{"status": "budget_exhausted"}` and does no work. Consequences:

- The Finalizer has exactly the two scheduled runs. **A manual Finalizer invocation makes the next scheduled run
  fail with `budget_exhausted`.** To free a slot, delete the DynamoDB item `PK=BUDGET#<YYYY-MM-DD>, SK=finalizer`
  (or lower its `invocations`), or wait for the next UTC day. Raising the cap needs a code change and deploy.
- `verify_deploy.sh` and manual collector runs spend from the 200 a day, with about 59 spare over 141 subnets.
- Counters expire after 48 hours (DynamoDB TTL).

### Subnet stalled (`processed_at` older than about 30 h)

1. Look at the profile timestamps and the schedule: `aws scheduler get-schedule --name tao-subnet-<N>`.
2. A failed collection sets `collection_attempt_at`, and Discovery then waits the full 26 hours before
   re-seeding. Look for the failure in the collector logs: `aws logs filter-log-events --log-group-name
   TaoPipeline-SubnetCollectorLogsB887CE49-ik3z09VrOeW7 --filter-pattern "netuid=<N>"`.
3. `scripts/aws_log_audit.sh` summarises failures. As of 2026-12-18 SN5 and SN123 were about 45 h stale
   and their cause was not yet diagnosed.

### Checking correctness (no AWS needed)

```bash
python scripts/validate_chain_assumptions.py          # new math against the live chain, 15 subnets
python scripts/validate_all_metrics.py                # live output against values re-derived from raw chain storage
python scripts/protocol_snapshot.py                   # pinned v440-v602 snapshot: emission weights, flow/gate state -> output/protocol-snapshot.json
python scripts/realized_emission_study.py --fixture tests/fixtures/realized_emission_golden.json --no-network --out /tmp/replay.json  # R1 offline replay
python scripts/realized_emission_study.py --snapshot output/protocol-snapshot.json --netuids 51,44,3,120,135,114,8,1 --samples 3 --out output/realized-emission-2026-12-24.json  # R1 live read-only
python scripts/validate_taostats.py --offline tests/fixtures/taostats-validation-2026-12-24.json --out output/taostats-validation-2026-12-24.json  # R5 offline
python scripts/validate_taostats.py --snapshot output/protocol-snapshot.json --netuids 1,3,4,9,35,43,44,95,120 --strict  # R5 live, >= 2 s between pages
curl -s https://dkfh19zkgqq18.cloudfront.net/data/rankings.json | python -m json.tool | head
```

## Troubleshooting

### Subnet loop died (not self-scheduling)

1. Check if the subnet's schedule exists:
   ```bash
   aws scheduler list-schedules --profile tao --region us-east-1 \
     --query "Schedules[?contains(Name, 'subnet-<NETUID>')].{Name:Name,State:State}" --output table
   ```
2. If missing, Discovery will re-seed it within 1 hour. To force immediately:
   ```bash
   aws lambda invoke --profile tao --region us-east-1 \
     --function-name tao-discovery --payload '{}' /tmp/out.json
   ```
3. Check Processor logs for the subnet — the schedule creation may have failed:
   ```bash
   aws logs filter-log-events --profile tao --region us-east-1 \
     --log-group-name TaoPipeline-ProcessorLogs811939FE-nu3mqrgicJMk \
     --filter-pattern "netuid=<NETUID> schedule" \
     --start-time $(date -v-4H +%s000)
   ```

### Staleness alarm in ALARM state

```bash
# Check which subnets are stale
aws s3 cp --profile tao s3://tao-intelligence-site-651484323929/site/data/metadata.json - \
  | python -c "import json,sys; d=json.load(sys.stdin); [print(f'SN{k}: {v[\"processed_at\"]}') for k,v in d.items() if 'processed_at' in v]" \
  | sort -t: -k2 | head -10
```

### Messages in DLQ

```bash
# Check DLQ message count
aws sqs get-queue-attributes --profile tao --region us-east-1 \
  --queue-url "https://sqs.us-east-1.amazonaws.com/651484323929/tao-process-subnet-dlq" \
  --attribute-names ApproximateNumberOfMessages \
  --query "Attributes.ApproximateNumberOfMessages" --output text

# Redrive DLQ messages back to main queue
aws sqs start-message-move-task --profile tao --region us-east-1 \
  --source-arn "arn:aws:sqs:us-east-1:651484323929:tao-process-subnet-dlq" \
  --destination-arn "arn:aws:sqs:us-east-1:651484323929:tao-process-subnet"
```

### Lambda timeout

- Discovery (60s): Chain query slow — check circuit breaker logs
- SubnetCollector (30s): Single subnet metagraph fetch — measured average ~14s
- Processor (15s): Measured average ~0.5s per subnet — check S3 read errors
- Finalizer (120s): Site generation, measured average ~12s (re-measure after the 2026-12-18 deploy)
- Researcher (30s): GitHub fetches and parsing
- Market Observer (120s): All-subnet chain query, measured average ~81s

### Pipeline not producing output

1. Check Discovery is running: `aws logs tail TaoPipeline-DiscoveryLogs3D5197B7-mOa7CLhtd4yS --since 2h`
2. Check schedules exist: `aws scheduler list-schedules --query "Schedules | length(@)"`
3. Check processing queue: `aws sqs get-queue-attributes` on `tao-process-subnet`
4. Check Finalizer invocations: `aws logs tail TaoPipeline-FinalizerLogsE140009E-rAE2Bcqp5L1f --since 2h`

## Cost

Measured 2026-12-31 (account 651484323929), month to date:

- Lambda: 78,615.59 GB-s (free: 400,000/month, 19.65%); 10,514 requests (free: 1,000,000/month, 1.05%)
- SQS: 307,950 requests (free: 1,000,000/month, 30.80%)
- EventBridge Scheduler: 4,763 invocations (free: 14,000,000/month, 0.03%)
- CloudWatch: 10 alarms (free limit 10; month average 9.73), 7 custom metrics (limit 10; average 4.88), 0.01 GB logs (free 5 GB). All log groups retain 30 days.
- CloudFront: 51 invalidations (free 1,000), 174 requests (free 10M), 0.01 GB transfer (free 1,024 GB)
- KMS: 135 requests (free 20,000)
- S3, DynamoDB, ECR and Cost Explorer are billed. December actual $0.538, forecast $0.555 against the $1 budget. Breakdown: S3 $0.2147, DynamoDB $0.1228, ECR $0.1088 before cleanup, Cost Explorer $0.0900, Payment Cryptography $0.0016.
- Account plan: PAID with $0 credits. Always-free limits still apply.
- Cost cleanup 2026-12-31: deleted 61 unused ECR images, keeping the current image plus two rollback images. ECR lifecycle now keeps the newest 3 tagged images and expires untagged images after 7 days. Site-bucket noncurrent versions expire after 30 days and incomplete uploads abort after 7 days. The data bucket already uses 90/180-day lifecycles. ECR savings will appear in future bills, not the current month.

The CDK test worst case is 375,720 GB-s per 31-day month (was 363,630 before Snapshot Spine) against the 400,000 free tier; measured usage above is far lower. The $1 budget notifies at 50% actual and 100% forecast. Re-run `scripts/aws_cost_audit.sh` about 7 days after a deploy; avoid ad hoc Cost Explorer calls because each costs about $0.01.

Do not assume the whole account is free: Free Tier usage is account-wide.
AiDevDayStack was a separate project in the same account; it was deleted and verified gone on 2026-12-13.
AWS Free Tier terms also prohibit using free-tier offers to mine cryptocurrency;
this pipeline is intelligence gathering, not mining compute.

### Cost audit scripts

Run from your own terminal (the agent sandbox cannot read `~/.aws`):

```bash
AWS_PROFILE=tao bash scripts/aws_status_report.sh
AWS_PROFILE=tao bash scripts/aws_cost_audit.sh
AWS_PROFILE=tao bash scripts/aws_log_audit.sh
```

## Key Configuration

### Update CoinGecko API key (optional, for TAO/USD price)

```bash
aws ssm put-parameter --profile tao --region us-east-1 \
  --name "/tao-pipeline/coingecko-api-key" \
  --value "your-actual-key" \
  --type String --overwrite
```

### Add tracked hotkeys

```bash
aws dynamodb put-item --profile tao --region us-east-1 \
  --table-name tao-pipeline \
  --item '{"PK":{"S":"CONFIG"},"SK":{"S":"TRACKED_HOTKEYS"},"hotkeys":{"L":[{"S":"5YourHotkeyHere..."}]}}'
```

### Adjust refresh policy

```bash
aws dynamodb put-item --profile tao --region us-east-1 \
  --table-name tao-pipeline \
  --item '{"PK":{"S":"CONFIG"},"SK":{"S":"REFRESH_POLICY"},"max_staleness_hours":{"N":"4"},"min_refresh_interval_minutes":{"N":"15"},"discovery_cadence_minutes":{"N":"60"}}'
```

## Deployment Lessons Learned

0. **Stack changes can fail on account limits.** A first deploy on 2026-12-15 rolled back because AWS allows one dimensional Cost Anomaly monitor per account and one already existed. It is not in CDK; its threshold is set by `scripts/tighten_anomaly_alerts.sh --apply`.

1. **Always run Docker import smoke test before deploying** — `pytest` passing doesn't guarantee Lambda can find handlers
2. **`cdk.json` is required** — without it, `cdk deploy` fails with `--app is required`
3. **Colima must be running** for CDK to build Docker images — `colima start`
4. **First deploy takes ~4 minutes** (CloudFront distribution creation is slow)
5. **The account was clean** — if deploying to an account with existing resources, verify no name collisions on S3 buckets (they're globally unique)
6. **`requests` version must satisfy bittensor SDK** — check `pip install` output during Docker build
7. **ARM64 architecture required** — Apple Silicon builds ARM64 images; Lambda must be configured with `architecture=ARM_64`
8. **HOME=/tmp is mandatory** — Bittensor SDK tries to create `~/.bittensor/wallets/` on import; Lambda's default HOME is read-only
9. **lambda_patch.py must load before bittensor** — patches multiprocessing.Queue (needs /dev/shm which Lambda lacks); loaded via `src/__init__.py` when `PIPELINE_ENV=aws`
10. **Validation must be relaxed for real-world data** — 27/129 subnets have non-standard incentive distributions; hard rejection blocks the entire pipeline
11. **Self-scheduling is self-healing** — if a loop dies, Discovery re-seeds it within 1 hour; no manual intervention needed
12. **Use `scripts/deploy.sh`**, which uses `pipefail` and checks for `UPDATE_COMPLETE`, instead of piping `cdk deploy` through `tee` (a failed deploy used to look successful).
13. **Property tests do not prove correct values.** Two silent failures (zero economic data, wrong APY) passed all tests. Use the golden tests and the two chain validation scripts after formula changes.
14. **Never `int()` a chain storage value.** Use `src.chain_values.to_int`.
15. **Fixed-name resources collide on replacement** (budget renamed to `tao-pipeline-monthly-limit-v2`).
