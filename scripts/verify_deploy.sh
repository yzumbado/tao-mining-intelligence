#!/usr/bin/env bash
# Post-deploy verification: run the collector for two subnets, wait for the
# Processor, then check that economic data and incentive_burn are real.
# Run from your own terminal:
#   AWS_PROFILE=tao bash scripts/verify_deploy.sh [netuid ...]    (default: 1 95)
# Writes output/verify-deploy.md. Invokes the collector, so it spends a few
# of that day's 200 collector invocations. It changes no infrastructure.
set -uo pipefail

PROFILE="${AWS_PROFILE:-tao}"
REGION="us-east-1"
AWS=(aws --profile "$PROFILE" --region "$REGION" --no-cli-pager)
ACCOUNT=$("${AWS[@]}" sts get-caller-identity --query Account --output text 2>/dev/null)
BUCKET="tao-intelligence-$ACCOUNT"
NETUIDS=("$@"); [ ${#NETUIDS[@]} -eq 0 ] && NETUIDS=(1 95)
OUT="output/verify-deploy.md"
mkdir -p output
: > "$OUT"
say() { echo "$@" | tee -a "$OUT"; }

say "# Post-deploy verification"
say "- Generated: $(date -u +%Y-%m-%dT%H:%M:%SZ)  Account: $ACCOUNT  Bucket: $BUCKET"
say ""

say "## Deployed function configuration"
for f in tao-subnet-collector tao-processor tao-finalizer; do
  "${AWS[@]}" lambda get-function-configuration --function-name "$f" \
    --query '[FunctionName,LastModified,Timeout,MemorySize]' --output text 2>&1 | tee -a "$OUT"
done
"${AWS[@]}" lambda get-function-concurrency --function-name tao-subnet-collector \
  --query 'ReservedConcurrentExecutions' --output text 2>&1 | sed 's/^/collector reserved concurrency: /' | tee -a "$OUT"
say ""

FAIL=0
for N in "${NETUIDS[@]}"; do
  say "## SN$N"
  START=$(python3 -c "from datetime import datetime,timezone; print(datetime.now(timezone.utc).isoformat())")
  DATE=$(date -u +%Y-%m-%d)

  RESP=$(mktemp)
  "${AWS[@]}" lambda invoke --function-name tao-subnet-collector \
    --cli-binary-format raw-in-base64-out --payload "{\"netuid\": $N}" "$RESP" \
    --query '[StatusCode,FunctionError]' --output text 2>&1 | sed 's/^/invoke status: /' | tee -a "$OUT"
  say "collector response: $(head -c 300 "$RESP")"
  rm -f "$RESP"

  say "waiting for Processor (up to 150s) ..."
  FOUND=""
  for i in $(seq 1 30); do
    sleep 5
    TMP=$(mktemp)
    if "${AWS[@]}" s3api get-object --bucket "$BUCKET" \
        --key "derived/metrics/$DATE/$N.json" "$TMP" >/dev/null 2>&1; then
      if python3 - "$TMP" "$START" <<'PY'
import json,sys
d=json.load(open(sys.argv[1])); start=sys.argv[2]
sys.exit(0 if d["metadata"]["processed_at"] > start else 1)
PY
      then FOUND="$TMP"; break; fi
    fi
    rm -f "$TMP"
  done

  if [ -z "$FOUND" ]; then
    say "FAIL: no fresh derived metrics for SN$N after 150s"
    FAIL=1
    continue
  fi

  RAW=$(mktemp)
  "${AWS[@]}" s3api get-object --bucket "$BUCKET" \
    --key "raw/alpha-prices/$DATE/$N.json" "$RAW" >/dev/null 2>&1 || echo '{}' > "$RAW"
  python3 - "$FOUND" "$RAW" "$N" <<'PY' | tee -a "$OUT"
import json,sys
der=json.load(open(sys.argv[1]))["data"]; raw=json.load(open(sys.argv[2])).get("data",{})
n=sys.argv[3]
roi=der.get("roi_estimate",{})
oc=der.get("incentive_burn")
checks=[
 ("raw alpha_tao_price > 0", raw.get("alpha_tao_price",0)>0, raw.get("alpha_tao_price")),
 ("raw pool_tao_liquidity > 0", raw.get("pool_tao_liquidity",0)>0, raw.get("pool_tao_liquidity")),
 ("derived pool_tao_liquidity > 0", roi.get("pool_tao_liquidity",0)>0, roi.get("pool_tao_liquidity")),
 ("derived registration_cost_tao > 0", roi.get("registration_cost_tao",0)>0, roi.get("registration_cost_tao")),
 ("derived net_tao_yield_per_day > 0 (0 allowed when incentive is fully burned)", roi.get("net_tao_yield_per_day",0)>0 or (oc or {}).get("burn_share",0)>=0.99, roi.get("net_tao_yield_per_day")),
 ("derived real_apy_percent > 0", der.get("real_apy_percent",0)>0, der.get("real_apy_percent")),
 ("incentive_burn present", oc is not None, oc),
 ("alpha_apr_gross_percent >= real_apy_percent", der.get("alpha_apr_gross_percent",0)>=der.get("real_apy_percent",0)>0, der.get("alpha_apr_gross_percent")),
]
bad=0
for name,ok,val in checks:
    print(f"{'PASS' if ok else 'FAIL'}: {name} = {val}")
    bad+= (0 if ok else 1)
sys.exit(1 if bad else 0)
PY
  [ "${PIPESTATUS[0]}" -ne 0 ] && FAIL=1
  rm -f "$FOUND" "$RAW"
  say ""
done

say "## scale_info errors in collector logs (last 30 min)"
GROUP=$("${AWS[@]}" logs describe-log-groups --log-group-name-prefix TaoPipeline-SubnetCollectorLogs \
  --query 'logGroups[0].logGroupName' --output text 2>/dev/null)
SINCE=$(( ( $(date -u +%s) - 1800 ) * 1000 ))
HITS=$("${AWS[@]}" logs filter-log-events --log-group-name "$GROUP" --start-time "$SINCE" \
  --filter-pattern '"scale_info"' --query 'length(events)' --output text 2>/dev/null | head -1 | tr -d '[:space:]')
say "scale_info warnings: ${HITS:-unknown}"
case "${HITS:-x}" in 0) ;; *) FAIL=1 ;; esac

say ""
if [ "$FAIL" -eq 0 ]; then say "RESULT: PASS"; else say "RESULT: FAIL (see above)"; fi
exit $FAIL
