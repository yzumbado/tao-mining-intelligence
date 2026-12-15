#!/usr/bin/env bash
# Lower the existing cost anomaly alert threshold from "$100 AND 40%" to "$1".
# Run from your own terminal. Dry run by default; pass --apply to change it.
#   AWS_PROFILE=tao bash scripts/tighten_anomaly_alerts.sh
#   AWS_PROFILE=tao bash scripts/tighten_anomaly_alerts.sh --apply
#
# Why not CDK: AWS allows one dimensional anomaly monitor per account and this
# account already has one, so creating another fails and rolls back the deploy.
# This modifies only the subscription threshold. The monitor, subscribers and
# frequency are left as they are.
set -uo pipefail

PROFILE="${AWS_PROFILE:-tao}"
AWS=(aws --profile "$PROFILE" --region us-east-1 --no-cli-pager)
SUB_NAME="Default-Services-Subscription"

ARN=$("${AWS[@]}" ce get-anomaly-subscriptions \
  --query "AnomalySubscriptions[?SubscriptionName=='$SUB_NAME'].SubscriptionArn | [0]" \
  --output text 2>/dev/null)

if [ -z "$ARN" ] || [ "$ARN" = "None" ]; then
  echo "Subscription '$SUB_NAME' not found. Nothing to change." >&2
  exit 1
fi

echo "Subscription: $ARN"
echo "Current threshold expression:"
"${AWS[@]}" ce get-anomaly-subscriptions \
  --query "AnomalySubscriptions[?SubscriptionArn=='$ARN'].ThresholdExpression | [0]" \
  --output json

if [ "${1:-}" != "--apply" ]; then
  echo
  echo "DRY RUN. To set the threshold to ANOMALY_TOTAL_IMPACT_ABSOLUTE >= 1.0 run:"
  echo "  AWS_PROFILE=$PROFILE bash scripts/tighten_anomaly_alerts.sh --apply"
  exit 0
fi

"${AWS[@]}" ce update-anomaly-subscription \
  --subscription-arn "$ARN" \
  --threshold-expression '{"Dimensions":{"Key":"ANOMALY_TOTAL_IMPACT_ABSOLUTE","Values":["1.0"],"MatchOptions":["GREATER_THAN_OR_EQUAL"]}}'

echo "Updated. New threshold expression:"
"${AWS[@]}" ce get-anomaly-subscriptions \
  --query "AnomalySubscriptions[?SubscriptionArn=='$ARN'].ThresholdExpression | [0]" \
  --output json
