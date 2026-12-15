#!/usr/bin/env bash
# Permanently delete AiDevDayStack and its remaining logs/buckets.
# Dry run (default, read-only):
#   AWS_PROFILE=tao bash scripts/teardown_aidevday.sh
# Execute (PERMANENTLY DELETES DATA):
#   AWS_PROFILE=tao bash scripts/teardown_aidevday.sh --execute
# Only touches AiDevDayStack, its two named buckets, its log groups, and its
# CloudFront distribution. Never touches TaoPipeline, CDKToolkit, or shared CDK assets.
set -uo pipefail

PROFILE="${AWS_PROFILE:-tao}"
REGION="${AWS_REGION:-us-east-1}"
EXPECTED_ACCOUNT="651484323929"
STACK="AiDevDayStack"
DATA_BUCKET="aidevdaystack-databuckete3889a50-wyyjc4vf3joy"
SITE_BUCKET="aidevdaystack-sitebucket397a1860-9kzdzqnevqz7"
DISTRIBUTION="EJI20IEK1QHKZ"
AWS=(aws --profile "$PROFILE" --region "$REGION" --no-cli-pager)
EXECUTE=false
[ "${1:-}" = "--execute" ] && EXECUTE=true

ACCOUNT=$("${AWS[@]}" sts get-caller-identity --query Account --output text 2>/dev/null)
if [ "$ACCOUNT" != "$EXPECTED_ACCOUNT" ]; then
  echo "ABORT: expected account $EXPECTED_ACCOUNT but got '${ACCOUNT:-unknown}'" >&2
  exit 1
fi

echo "Target account: $ACCOUNT"
echo "Target stack:   $STACK"
echo "S3 buckets:     $DATA_BUCKET, $SITE_BUCKET"
echo "CloudFront:     $DISTRIBUTION"
echo "Mode:           $([ "$EXECUTE" = true ] && echo EXECUTE || echo DRY-RUN)"
echo

if ! "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  echo "Stack $STACK does not exist. Checking leftovers only."
  STACK_EXISTS=false
else
  STACK_EXISTS=true
  echo "== Stack resources to be deleted =="
  "${AWS[@]}" cloudformation list-stack-resources --stack-name "$STACK" \
    --query 'StackResourceSummaries[].[ResourceType,PhysicalResourceId]' --output table
fi

echo
echo "== Buckets =="
for b in "$DATA_BUCKET" "$SITE_BUCKET"; do
  if "${AWS[@]}" s3api head-bucket --bucket "$b" 2>/dev/null; then
    echo "  exists: $b"
    "${AWS[@]}" s3api list-objects-v2 --bucket "$b" --max-items 1 \
      --query 'Contents[0].Key' --output text 2>/dev/null || true
  else
    echo "  absent: $b"
  fi
done

echo
echo "== Log groups =="
for prefix in /aws/lambda/AiDevDayStack- /aws/apigateway/welcome; do
  "${AWS[@]}" logs describe-log-groups --log-group-name-prefix "$prefix" \
    --query 'logGroups[].logGroupName' --output text 2>/dev/null
done

if [ "$EXECUTE" != true ]; then
  echo
  echo "DRY RUN ONLY. No resources were changed."
  echo "To permanently delete, run: AWS_PROFILE=$PROFILE bash scripts/teardown_aidevday.sh --execute"
  exit 0
fi

echo
read -r -p "Type DELETE AIDEVDAY to permanently remove this stack and its data: " confirm
if [ "$confirm" != "DELETE AIDEVDAY" ]; then
  echo "Confirmation mismatch. Aborting; nothing changed."
  exit 1
fi

if [ "$STACK_EXISTS" = true ]; then
  echo "Deleting CloudFormation stack $STACK ..."
  "${AWS[@]}" cloudformation delete-stack --stack-name "$STACK"
  echo "Waiting for deletion. CloudFront can take 15-30 minutes; leave this terminal open."
  while true; do
    status=$("${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" \
      --query 'Stacks[0].StackStatus' --output text 2>/dev/null)
    if [ -z "$status" ] || [ "$status" = "None" ]; then
      echo "Stack deleted."
      break
    fi
    echo "  $(date -u +%H:%M:%S) status=$status"
    if [[ "$status" == *FAILED* ]] || [ "$status" = "DELETE_FAILED" ]; then
      echo "Stack deletion failed. Recent events:"
      "${AWS[@]}" cloudformation describe-stack-events --stack-name "$STACK" \
        --query 'StackEvents[?ResourceStatus==`DELETE_FAILED`].[LogicalResourceId,ResourceStatusReason]' \
        --output table
      exit 1
    fi
    sleep 20
  done
fi

# CloudFormation does not manage Lambda/API Gateway auto-created log groups.
echo "Deleting leftover AiDevDay log groups ..."
for prefix in /aws/lambda/AiDevDayStack- /aws/apigateway/welcome; do
  for group in $("${AWS[@]}" logs describe-log-groups --log-group-name-prefix "$prefix" \
      --query 'logGroups[].logGroupName' --output text 2>/dev/null); do
    echo "  delete log group $group"
    "${AWS[@]}" logs delete-log-group --log-group-name "$group" 2>&1 || true
  done
done

# The stack's auto-delete custom resources normally remove these. This is a
# fallback for buckets left behind after a successful stack deletion.
for b in "$DATA_BUCKET" "$SITE_BUCKET"; do
  if "${AWS[@]}" s3api head-bucket --bucket "$b" 2>/dev/null; then
    echo "Deleting leftover bucket $b ..."
    "${AWS[@]}" s3 rm "s3://$b" --recursive
    "${AWS[@]}" s3api delete-bucket --bucket "$b"
  fi
done

echo
echo "== Verification =="
missing=0
if "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  echo "STILL EXISTS: CloudFormation stack $STACK"; missing=1
else
  echo "OK: stack $STACK is gone"
fi
for b in "$DATA_BUCKET" "$SITE_BUCKET"; do
  if "${AWS[@]}" s3api head-bucket --bucket "$b" 2>/dev/null; then
    echo "STILL EXISTS: bucket $b"; missing=1
  else
    echo "OK: bucket $b is gone"
  fi
done
for prefix in /aws/lambda/AiDevDayStack- /aws/apigateway/welcome; do
  left=$("${AWS[@]}" logs describe-log-groups --log-group-name-prefix "$prefix" \
    --query 'length(logGroups)' --output text 2>/dev/null)
  if [ "${left:-0}" != "0" ]; then echo "STILL EXISTS: log groups under $prefix"; missing=1; else echo "OK: no log groups under $prefix"; fi
done
if "${AWS[@]}" cloudfront get-distribution --id "$DISTRIBUTION" >/dev/null 2>&1; then
  echo "STILL EXISTS: CloudFront $DISTRIBUTION (deletion can continue asynchronously)"; missing=1
else
  echo "OK: CloudFront $DISTRIBUTION is gone"
fi

if [ "$missing" -ne 0 ]; then
  echo "Some resources still exist. Do not assume teardown is complete."
  exit 1
fi
echo "AiDevDayStack teardown complete."