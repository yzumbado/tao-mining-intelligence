#!/usr/bin/env bash
# Read-only inventory of the TAO Mining Intelligence AWS stack.
# Run from your own terminal (needs the 'tao' profile, which the agent sandbox cannot read):
#   cd /path/to/tao-mining-intelligence && AWS_PROFILE=tao bash scripts/aws_status_report.sh
# Writes output/aws-status.md for the Kiro agent to read.
set -uo pipefail

PROFILE="${AWS_PROFILE:-tao}"
REGION="${AWS_REGION:-us-east-1}"
OUT_DIR="output"
OUT="$OUT_DIR/aws-status.md"
mkdir -p "$OUT_DIR"
AWS=(aws --profile "$PROFILE" --region "$REGION" --no-cli-pager)
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# usage: section <title> <aws args...>  — appends output (or error) to report
section() {
  local title="$1"; shift
  printf '  -> %s ...\n' "$title" >&2
  {
    printf '\n## %s\n\n```\n' "$title"
    "${AWS[@]}" "$@" 2>&1 || true
    printf '```\n'
  } >> "$OUT"
}

printf 'Collecting AWS status into %s (read-only, this can take ~1-2 min)\n' "$OUT" >&2

cat > "$OUT" <<EOF
# AWS Status Report — TaoPipeline

- **Generated:** $NOW
- **Profile:** $PROFILE  **Region:** $REGION
- **Source:** read-only CLI calls. Paste this whole file to the Kiro agent.
EOF

section "Caller identity" sts get-caller-identity --output json

section "CloudFormation stack" cloudformation describe-stacks \
  --query 'Stacks[].[StackName,StackStatus,CreationTime,LastUpdatedTime]' --output table

section "Lambda functions" lambda list-functions \
  --query 'Functions[?starts_with(FunctionName,`tao-`)].[FunctionName,LastModified,State,LastUpdateStatus,MemorySize,Timeout]' \
  --output table

section "Lambda container images (deployed image URIs)" lambda list-functions \
  --query 'Functions[?starts_with(FunctionName,`tao-`)].[FunctionName,Code.ImageUri]' --output json

section "EventBridge rules (scheduled triggers)" events list-rules \
  --query 'Rules[].[Name,State,ScheduleExpression]' --output table

section "EventBridge Scheduler schedules" scheduler list-schedules \
  --query 'Schedules[].[Name,State,ScheduleExpression]' --output table

section "EventBridge Scheduler schedule count" scheduler list-schedules \
  --query 'length(Schedules)' --output text

section "SQS queues" sqs list-queues --query 'QueueUrls' --output text
for q in $("${AWS[@]}" sqs list-queues --query 'QueueUrls[]' --output text 2>/dev/null); do
  name=${q##*/}
  section "Queue attributes: $name" sqs get-queue-attributes \
    --queue-url "$q" \
    --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible RedrivePolicy \
    --query 'Attributes' --output json
 done

section "CloudWatch alarms" cloudwatch describe-alarms \
  --query 'MetricAlarms[].[AlarmName,StateValue,StateUpdatedTimestamp]' --output table

section "DynamoDB tables" dynamodb list-tables --query 'TableNames' --output text
section "DynamoDB tao-pipeline" dynamodb describe-table --table-name tao-pipeline \
  --query 'Table.[TableStatus,ItemCount,TableSizeBytes,CreationDateTime]' --output table

section "S3 buckets (tao-intelligence*)" s3api list-buckets \
  --query 'Buckets[?starts_with(Name,`tao-intelligence`)].[Name,CreationDate]' --output table
section "S3 data bucket latest objects" s3api list-objects-v2 \
  --bucket "tao-intelligence-site-$(${AWS[@]} sts get-caller-identity --query Account --output text 2>/dev/null)" \
  --query 'reverse(sort_by(Contents,&LastModified))[0:10].[Key,LastModified,Size]' --output table

section "CloudFront distributions" cloudfront list-distributions \
  --query 'DistributionList.Items[].[Id,DomainName,Status,LastModifiedTime,Enabled]' --output table

# Last 24h Lambda activity: proves what is actively running.
START=$(date -u -v-24H +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)
printf '  -> Lambda 24h activity (one metrics query per function)...\n' >&2
{
  printf '\n## Lambda activity last 24h (Invocations / Errors)\n\n```\n'
  printf '%-32s %12s %8s %12s\n' FUNCTION INVOCATIONS ERRORS LAST_EVENT
  for f in $("${AWS[@]}" lambda list-functions --query 'Functions[?starts_with(FunctionName,`tao-`)].FunctionName' --output text 2>/dev/null); do
    inv=$("${AWS[@]}" cloudwatch get-metric-statistics --namespace AWS/Lambda --metric-name Invocations \
      --dimensions Name=FunctionName,Value="$f" --start-time "$START" --end-time "$NOW" \
      --period 86400 --statistics Sum --query 'Datapoints[0].Sum' --output text 2>/dev/null)
    err=$("${AWS[@]}" cloudwatch get-metric-statistics --namespace AWS/Lambda --metric-name Errors \
      --dimensions Name=FunctionName,Value="$f" --start-time "$START" --end-time "$NOW" \
      --period 86400 --statistics Sum --query 'Datapoints[0].Sum' --output text 2>/dev/null)
    last=$("${AWS[@]}" logs describe-log-streams --log-group-name "/aws/lambda/$f" \
      --order-by LastEventTime --descending --limit 1 \
      --query 'logStreams[0].lastEventTimestamp' --output text 2>/dev/null)
    if [ -n "$last" ] && [ "$last" != "None" ]; then
      last=$(date -u -r "$((last/1000))" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo "$last")
    fi
    printf '%-32s %12s %8s %12s\n' "$f" "${inv:-None}" "${err:-None}" "${last:-None}"
  done
  printf '```\n'
} >> "$OUT"

printf '  -> Public live data freshness...\n' >&2
{
  printf '\n## Public live data (no AWS auth needed)\n\n```\n'
  curl -s https://dkfh19zkgqq18.cloudfront.net/data/metadata.json | python3 -c "
import json,sys,collections
from datetime import datetime,timezone
try:
    m=json.load(sys.stdin); now=datetime.now(timezone.utc)
    print('generated_at:', m.get('generated_at'), 'subnets_count:', m.get('subnets_count'))
    ages=[]
    for n,s in m.get('subnets',{}).items():
        t=datetime.fromisoformat(s['processed_at']); ages.append(((now-t).total_seconds()/3600,int(n)))
    buckets=collections.Counter('<26h' if a<26 else '26-72h' if a<72 else '3-30d' if a<720 else '>30d' for a,_ in ages)
    print('processed_at age buckets:', dict(buckets))
    print('oldest:', [(n,round(a)) for a,n in sorted(ages)[-5:]])
except Exception as e:
    print('metadata parse error:', e)
"
  curl -s https://dkfh19zkgqq18.cloudfront.net/data/rankings.json | python3 -c "
import json,sys
d=json.load(sys.stdin)
print('rankings count:', len(d))
print('has owner_concentration:', sum('owner_concentration' in r for r in d))
print('fields:', sorted(d[0].keys()) if d else [])
"
  printf '```\n'
} >> "$OUT"

echo "Report written to $OUT — tell the agent it is ready."
echo "---"
cat "$OUT"