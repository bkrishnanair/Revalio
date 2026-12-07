#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

REGION="$(terraform output -raw aws_region)"
STATE_MACHINE_ARN="$(terraform output -raw state_machine_arn)"
TABLE_NAME="$(terraform output -raw dynamodb_table_name)"

JOB_ID="${1:-smoke-$(date -u +%Y%m%dT%H%M%SZ)}"
INPUT_JSON="$(printf '{"job_id":"%s","pages":[1,2,3]}' "$JOB_ID")"

wait_execution() {
  local exec_arn="$1"
  while true; do
    local status
    status="$(aws stepfunctions describe-execution \
      --region "$REGION" \
      --execution-arn "$exec_arn" \
      --query 'status' \
      --output text)"
    if [[ "$status" == "SUCCEEDED" ]]; then
      echo "Execution succeeded: $exec_arn"
      return 0
    fi
    if [[ "$status" == "FAILED" || "$status" == "TIMED_OUT" || "$status" == "ABORTED" ]]; then
      echo "Execution failed with status $status: $exec_arn" >&2
      aws stepfunctions describe-execution --region "$REGION" --execution-arn "$exec_arn" >&2
      return 1
    fi
    sleep 1
  done
}

query_job() {
  aws dynamodb query \
    --region "$REGION" \
    --table-name "$TABLE_NAME" \
    --key-condition-expression "job_id = :jid" \
    --expression-attribute-values "{\":jid\":{\"S\":\"$JOB_ID\"}}" \
    --output json
}

echo "=== Execution 1 (job_id=$JOB_ID) ==="
EXEC_1_NAME="run-1-$JOB_ID"
EXEC_1_ARN="$(aws stepfunctions start-execution \
  --region "$REGION" \
  --state-machine-arn "$STATE_MACHINE_ARN" \
  --name "$EXEC_1_NAME" \
  --input "$INPUT_JSON" \
  --query 'executionArn' \
  --output text)"
wait_execution "$EXEC_1_ARN"

echo "=== DynamoDB query after execution 1 ==="
query_job

echo "=== Execution 2 replay (new execution name, same job_id=$JOB_ID) ==="
EXEC_2_NAME="run-2-$JOB_ID"
EXEC_2_ARN="$(aws stepfunctions start-execution \
  --region "$REGION" \
  --state-machine-arn "$STATE_MACHINE_ARN" \
  --name "$EXEC_2_NAME" \
  --input "$INPUT_JSON" \
  --query 'executionArn' \
  --output text)"
wait_execution "$EXEC_2_ARN"

echo "=== DynamoDB query after execution 2 ==="
query_job
