#!/usr/bin/env bash
# Focused, read-only log audit for the TAO pipeline custom CloudWatch log groups.
# Run from your own terminal:
#   cd /path/to/tao-mining-intelligence && AWS_PROFILE=tao bash scripts/aws_log_audit.sh
# Writes output/aws-log-audit.md for the Kiro agent to read.
set -uo pipefail

PROFILE="${AWS_PROFILE:-tao}"
REGION="${AWS_REGION:-us-east-1}"
OUT="output/aws-log-audit.md"
mkdir -p output
AWS=(aws --profile "$PROFILE" --region "$REGION" --no-cli-pager)
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
START_MS=$(( $(date -u -v-24H +%s 2>/dev/null || date -u -d '24 hours ago' +%s) * 1000 ))

resolve_group() {
  "${AWS[@]}" logs describe-log-groups --log-group-name-prefix "$1" \
    --query 'logGroups[0].logGroupName' --output text 2>/dev/null
}

COLLECTOR=$(resolve_group TaoPipeline-SubnetCollectorLogs)
PROCESSOR=$(resolve_group TaoPipeline-ProcessorLogs)
FINALIZER=$(resolve_group TaoPipeline-FinalizerLogs)
OBSERVER=$(resolve_group TaoPipeline-MarketObserverLogs)
RESEARCHER=$(resolve_group TaoPipeline-ResearcherLogs)
DISCOVERY=$(resolve_group TaoPipeline-DiscoveryLogs)

cat > "$OUT" <<EOF
# AWS Log Audit — TaoPipeline

- **Generated:** $NOW
- **Window:** last 24h
- **Collector group:** $COLLECTOR
- **Processor group:** $PROCESSOR
- **Finalizer group:** $FINALIZER
- **Market observer group:** $OBSERVER
- **Researcher group:** $RESEARCHER
- **Discovery group:** $DISCOVERY
EOF

sample() {
  local title="$1" group="$2" pattern="$3" limit="${4:-5}"
  printf '  -> %s ...\n' "$title" >&2
  {
    printf '\n## %s\n\n```\n' "$title"
    if [ -z "$group" ] || [ "$group" = "None" ]; then
      echo "Log group not found"
    else
      "${AWS[@]}" logs filter-log-events --log-group-name "$group" \
        --start-time "$START_MS" --filter-pattern "$pattern" --limit "$limit" \
        --query 'events[*].[timestamp,message]' --output json 2>&1 || true
    fi
    printf '\n```\n'
  } >> "$OUT"
}

printf 'Collecting log samples into %s (read-only)\n' "$OUT" >&2
{
  printf '\n## Lambda concurrency configuration\n\n```\n'
  for f in $("${AWS[@]}" lambda list-functions \
      --query 'Functions[?starts_with(FunctionName,`tao-`)].FunctionName' --output text 2>/dev/null); do
    printf '%-28s ' "$f"
    "${AWS[@]}" lambda get-function-concurrency --function-name "$f" \
      --query 'ReservedConcurrentExecutions' --output text 2>/dev/null
  done
  printf '```\n'
} >> "$OUT"
sample "Collector Alpha price failures" "$COLLECTOR" '"Alpha price failed"'
sample "Collector registration-cost failures" "$COLLECTOR" '"Registration cost failed"'
sample "Collector chain-data failures" "$COLLECTOR" '"Chain data collection failed"'
sample "Collector errors (ERROR/exception/timeout)" "$COLLECTOR" '?ERROR ?Error ?timeout ?timed'
sample "Market observer ScaleType failures" "$OBSERVER" '"scale_info"'
sample "Market observer warnings" "$OBSERVER" '"SN"'
sample "Market observer all structured entries" "$OBSERVER" '{ $.component = "market_observer" }'
sample "Finalizer conformance findings" "$FINALIZER" '"conformance"'
sample "Finalizer errors" "$FINALIZER" '?ERROR ?Error ?Exception'
sample "Research profile write failures" "$RESEARCHER" '"Failed to store research profile"'
sample "Discovery research scheduling" "$DISCOVERY" '"research_seeded"'
sample "Discovery all structured entries" "$DISCOVERY" '{ $.component = "discovery" }'
sample "Processor scheduling failures" "$PROCESSOR" '"Failed to schedule"'
sample "Processor errors" "$PROCESSOR" '?ERROR ?Error ?Exception'

printf 'Log audit written to %s. Tell the agent it is ready.\n' "$OUT" >&2