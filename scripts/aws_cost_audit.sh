#!/usr/bin/env bash
# Read-only cost and free-tier audit for the personal TAO pipeline account.
# Run from your own terminal:
#   cd /path/to/tao-mining-intelligence && AWS_PROFILE=tao bash scripts/aws_cost_audit.sh
# Writes output/aws-cost-audit.md and output/aws-free-tier-usage.json (if supported).
# Cost Explorer API calls cost about $0.01 each; this script makes a few, so expect cents.
set -uo pipefail

PROFILE="${AWS_PROFILE:-tao}"
REGION="${AWS_REGION:-us-east-1}"
OUT_DIR="output"
OUT="$OUT_DIR/aws-cost-audit.md"
mkdir -p "$OUT_DIR"
AWS=(aws --profile "$PROFILE" --region "$REGION" --no-cli-pager)
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
START_30D=$(date -u -v-30d +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '30 days ago' +%Y-%m-%dT%H:%M:%SZ)
START_24H=$(date -u -v-24H +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)
START_MS=$(( $(date -u -v-24H +%s 2>/dev/null || date -u -d '24 hours ago' +%s) * 1000 ))
CE_START=$(date -u -v-6m +%Y-%m-01 2>/dev/null || date -u -d '6 months ago' +%Y-%m-01)
CE_END=$(date -u -v+1d +%Y-%m-%d 2>/dev/null || date -u -d 'tomorrow' +%Y-%m-%d)

section() {
  local title="$1"; shift
  printf '  -> %s ...\n' "$title" >&2
  {
    printf '\n## %s\n\n```\n' "$title"
    "${AWS[@]}" "$@" 2>&1 || true
    printf '```\n'
  } >> "$OUT"
}

cat > "$OUT" <<EOF
# AWS Cost & Free-Tier Audit — TaoPipeline

- **Generated:** $NOW
- **Profile:** $PROFILE  **Region:** $REGION
- **Scope:** last 30 days for usage metrics; last 6 months for Cost Explorer
- **Source:** read-only CLI calls. Paste this whole file to the Kiro agent.
EOF

printf 'Collecting cost audit into %s (read-only, ~2-3 min)\n' "$OUT" >&2

section "Caller identity" sts get-caller-identity --output json
ACCOUNT=$("${AWS[@]}" sts get-caller-identity --query Account --output text 2>/dev/null)

section "IAM user age (12-month free tier offers start near account creation)" iam get-user \
  --query 'User.[UserName,CreateDate]' --output table

# ---------------------------------------------------------------------------
# Billing: service costs and usage types
# ---------------------------------------------------------------------------
section "Monthly cost by service (last 6 months + current month to date)" \
  ce get-cost-and-usage --time-period "Start=$CE_START,End=$CE_END" \
  --granularity MONTHLY --metrics UnblendedCost UsageQuantity \
  --group-by Type=DIMENSION,Key=SERVICE --output json

section "Lambda usage types (GB-second and request quantities)" \
  ce get-cost-and-usage --time-period "Start=$CE_START,End=$CE_END" \
  --granularity MONTHLY --metrics UnblendedCost UsageQuantity \
  --filter '{"Dimensions":{"Key":"SERVICE","Values":["AWS Lambda"]}}' \
  --group-by Type=DIMENSION,Key=USAGE_TYPE --output json

section "S3 usage types (storage, requests, retrieval)" \
  ce get-cost-and-usage --time-period "Start=$CE_START,End=$CE_END" \
  --granularity MONTHLY --metrics UnblendedCost UsageQuantity \
  --filter '{"Dimensions":{"Key":"SERVICE","Values":["Amazon Simple Storage Service"]}}' \
  --group-by Type=DIMENSION,Key=USAGE_TYPE --output json

section "DynamoDB usage types" \
  ce get-cost-and-usage --time-period "Start=$CE_START,End=$CE_END" \
  --granularity MONTHLY --metrics UnblendedCost UsageQuantity \
  --filter '{"Dimensions":{"Key":"SERVICE","Values":["Amazon DynamoDB"]}}' \
  --group-by Type=DIMENSION,Key=USAGE_TYPE --output json

# AWS Free Tier API (newer accounts/CLI versions only).
printf '  -> Free Tier usage API ...\n' >&2
if "${AWS[@]}" freetier get-free-tier-usage --output json > "$OUT_DIR/aws-free-tier-usage.json" 2> "$OUT_DIR/aws-free-tier-error.txt"; then
  printf '\n## AWS Free Tier API usage\n\nSaved to `%s`.\n' "$OUT_DIR/aws-free-tier-usage.json" >> "$OUT"
else
  printf '\n## AWS Free Tier API usage\n\nNot available: ' >> "$OUT"
  cat "$OUT_DIR/aws-free-tier-error.txt" >> "$OUT"
  printf '\n' >> "$OUT"
fi
section "AWS account plan state (Free/Paid, credits, expiration)" \
  freetier get-account-plan-state --output json

section "Budgets" budgets describe-budgets --account-id "$ACCOUNT" --output json
section "Budget notifications" budgets describe-notifications-for-budget \
  --account-id "$ACCOUNT" --budget-name tao-pipeline-monthly-limit-v2 --output json
section "Cost anomaly monitors" ce get-anomaly-monitors --output json
section "Cost anomaly subscriptions" ce get-anomaly-subscriptions --output json

# ---------------------------------------------------------------------------
# Non-pipeline cost inventory (personal account may have other resources)
# ---------------------------------------------------------------------------
section "EC2 instances (any state except terminated)" ec2 describe-instances \
  --filters Name=instance-state-name,Values=pending,running,stopping,stopped \
  --query 'Reservations[].Instances[].[InstanceId,InstanceType,State.Name,LaunchTime,Tags[?Key==`Name`].Value|[0]]' \
  --output table
section "NAT gateways (common hidden hourly cost)" ec2 describe-nat-gateways \
  --filter Name=state,Values=available,pending \
  --query 'NatGateways[].[NatGatewayId,State,VpcId,SubnetId]' --output table
section "Elastic IP addresses (unattached public IPv4 can bill)" ec2 describe-addresses \
  --query 'Addresses[].[PublicIp,AllocationId,AssociationId,InstanceId]' --output table
section "EBS volumes" ec2 describe-volumes \
  --query 'Volumes[].[VolumeId,Size,State,VolumeType,CreateTime]' --output table
section "RDS instances" rds describe-db-instances \
  --query 'DBInstances[].[DBInstanceIdentifier,DBInstanceClass,DBInstanceStatus,Engine]' --output table
section "AiDevDayStack resources (non-pipeline stack)" cloudformation list-stack-resources \
  --stack-name AiDevDayStack \
  --query 'StackResourceSummaries[].[ResourceType,LogicalResourceId,PhysicalResourceId,ResourceStatus]' \
  --output table
section "Market observer alarm configuration (investigate ALARM state)" \
  cloudwatch describe-alarms --alarm-names tao-market-observer-failing --output json
section "Sample subnet schedule (target retry policy and DLQ)" scheduler get-schedule \
  --name tao-subnet-1 --query '{Schedule:Name,State:State,RetryPolicy:RetryPolicy,Target:Target}' \
  --output json

# ---------------------------------------------------------------------------
# Lambda usage and computed GB-seconds (the June overage driver)
# ---------------------------------------------------------------------------
{
  printf '\n## Lambda 30-day usage and computed GB-seconds\n\n```\n'
  printf '%-28s %8s %12s %14s %12s %10s %12s\n' FUNCTION MEMORY_MB INVOCATIONS DURATION_SUM_MS ERRORS THROTTLES GB_SECONDS
  for f in $("${AWS[@]}" lambda list-functions \
      --query 'Functions[?starts_with(FunctionName,`tao-`)].FunctionName' --output text 2>/dev/null); do
    mem=$("${AWS[@]}" lambda get-function-configuration --function-name "$f" \
      --query 'MemorySize' --output text 2>/dev/null)
    inv=$("${AWS[@]}" cloudwatch get-metric-statistics --namespace AWS/Lambda \
      --metric-name Invocations --dimensions Name=FunctionName,Value="$f" \
      --start-time "$START_30D" --end-time "$NOW" --period 86400 \
      --statistics Sum --query 'sum(Datapoints[].Sum)' --output text 2>/dev/null)
    dur=$("${AWS[@]}" cloudwatch get-metric-statistics --namespace AWS/Lambda \
      --metric-name Duration --dimensions Name=FunctionName,Value="$f" \
      --start-time "$START_30D" --end-time "$NOW" --period 86400 \
      --statistics Sum --query 'sum(Datapoints[].Sum)' --output text 2>/dev/null)
    err=$("${AWS[@]}" cloudwatch get-metric-statistics --namespace AWS/Lambda \
      --metric-name Errors --dimensions Name=FunctionName,Value="$f" \
      --start-time "$START_30D" --end-time "$NOW" --period 86400 \
      --statistics Sum --query 'sum(Datapoints[].Sum)' --output text 2>/dev/null)
    thr=$("${AWS[@]}" cloudwatch get-metric-statistics --namespace AWS/Lambda \
      --metric-name Throttles --dimensions Name=FunctionName,Value="$f" \
      --start-time "$START_30D" --end-time "$NOW" --period 86400 \
      --statistics Sum --query 'sum(Datapoints[].Sum)' --output text 2>/dev/null)
    for v in mem inv dur err thr; do
      eval "val=\$$v"
      case "$val" in ''|None|null) eval "$v=0" ;; esac
    done
    gbs=$(awk -v d="$dur" -v m="$mem" 'BEGIN { printf "%.1f", (d/1000)*(m/1024) }')
    printf '%-28s %8s %12s %14s %12s %10s %12s\n' "$f" "$mem" "$inv" "$dur" "$err" "$thr" "$gbs"
  done
  printf '```\n'
  printf '\nNote: Lambda always-free tier is 400,000 GB-seconds and 1,000,000 requests per month.\n'
  printf 'GB_SECONDS above is computed from CloudWatch Duration sums and configured memory.\n'
} >> "$OUT"
printf '  -> Lambda 30-day usage and GB-seconds ...\n' >&2

# ---------------------------------------------------------------------------
# Logs: storage and the silent-failure evidence
# ---------------------------------------------------------------------------
section "CloudWatch log groups (retention days and stored bytes)" logs describe-log-groups \
  --query 'logGroups[].[logGroupName,retentionInDays,storedBytes]' --output table

log_sample() {
  local title="$1" group="$2" pattern="$3"
  printf '  -> Log sample: %s ...\n' "$title" >&2
  {
    printf '\n## Log sample: %s\n\n```\n' "$title"
    "${AWS[@]}" logs filter-log-events --log-group-name "$group" \
      --start-time "$START_MS" --filter-pattern "$pattern" --limit 5 \
      --query 'events[*].[timestamp,message]' --output json 2>&1 || true
    printf '```\n'
  } >> "$OUT"
}

log_sample "collector alpha-price failures (24h)" /aws/lambda/tao-subnet-collector '"Alpha price failed"'
log_sample "collector registration-cost failures (24h)" /aws/lambda/tao-subnet-collector '"Registration cost failed"'
log_sample "collector chain-data failures (24h)" /aws/lambda/tao-subnet-collector '"Chain data collection failed"'
log_sample "market observer per-subnet warnings (24h)" /aws/lambda/tao-market-observer '"SN"'
log_sample "finalizer conformance findings (24h)" /aws/lambda/tao-finalizer '"conformance"'
log_sample "research profile write failures (24h)" /aws/lambda/tao-researcher '"Failed to store research profile"'
log_sample "processor scheduling failures (24h)" /aws/lambda/tao-processor '"Failed to schedule"'
log_sample "discovery research scheduling counts (24h)" /aws/lambda/tao-discovery '"research_seeded"'

# ---------------------------------------------------------------------------
# Storage growth and retention controls
# ---------------------------------------------------------------------------
for b in $("${AWS[@]}" s3api list-buckets \
    --query 'Buckets[?starts_with(Name,`tao-intelligence`)].Name' --output text 2>/dev/null); do
  section "S3 bucket $b: versioning" s3api get-bucket-versioning --bucket "$b" --output json
  section "S3 bucket $b: lifecycle" s3api get-bucket-lifecycle-configuration --bucket "$b" --output json
  printf '  -> S3 metrics: %s ...\n' "$b" >&2
  {
    printf '\n## S3 bucket %s: size and object count (CloudWatch daily metrics)\n\n```\n' "$b"
    for metric in BucketSizeBytes NumberOfObjects; do
      if [ "$metric" = BucketSizeBytes ]; then st=StandardStorage; else st=AllStorageTypes; fi
      "${AWS[@]}" cloudwatch get-metric-statistics --namespace AWS/S3 \
        --metric-name "$metric" --dimensions Name=BucketName,Value="$b" Name=StorageType,Value="$st" \
        --start-time "$START_30D" --end-time "$NOW" --period 86400 \
        --statistics Average \
        --query "reverse(sort_by(Datapoints,&Timestamp))[0:3].[Timestamp,Average]" --output json 2>&1 || true
    done
    printf '```\n'
  } >> "$OUT"
done

section "DynamoDB continuous backups (PITR)" dynamodb describe-continuous-backups \
  --table-name tao-pipeline --output json

printf '  -> DynamoDB 30-day consumed capacity ...\n' >&2
{
  printf '\n## DynamoDB consumed capacity (30-day sums)\n\n```\n'
  for metric in ConsumedReadCapacityUnits ConsumedWriteCapacityUnits; do
    printf '%s: ' "$metric"
    "${AWS[@]}" cloudwatch get-metric-statistics --namespace AWS/DynamoDB \
      --metric-name "$metric" --dimensions Name=TableName,Value=tao-pipeline \
      --start-time "$START_30D" --end-time "$NOW" --period 86400 \
      --statistics Sum --query 'sum(Datapoints[].Sum)' --output text 2>&1 || true
  done
  printf '```\n'
} >> "$OUT"

printf '  -> ECR repositories and image storage ...\n' >&2
{
  printf '\n## ECR repositories, image count and total stored bytes\n\n```\n'
  for repo in $("${AWS[@]}" ecr describe-repositories \
      --query 'repositories[].repositoryName' --output text 2>/dev/null); do
    count=$("${AWS[@]}" ecr describe-images --repository-name "$repo" \
      --query 'length(imageDetails)' --output text 2>/dev/null)
    bytes=$("${AWS[@]}" ecr describe-images --repository-name "$repo" \
      --query 'sum(imageDetails[].imageSizeInBytes)' --output text 2>/dev/null)
    printf '%-65s images=%-6s bytes=%s\n' "$repo" "$count" "$bytes"
  done
  printf '```\n'
} >> "$OUT"

section "Lambda account concurrency/code storage" lambda get-account-settings \
  --query 'AccountLimit' --output json
section "Lambda reserved concurrency" lambda list-functions \
  --query 'Functions[?starts_with(FunctionName,`tao-`)].[FunctionName,ReservedConcurrentExecutions]' \
  --output table

printf '\nAudit written to %s. Tell the agent it is ready.\n' "$OUT" >&2