# Cloud Proof (Part 2)

## Environment and Timestamp

- **AWS Region:** `us-east-1` (`variables.tf` default)
- **Timestamp (UTC):** `2026-12-07T17:05:04Z`
- **Terraform version:** `Terraform v1.16.5` (`darwin_arm64`)
- **AWS CLI version:** `aws-cli/2.37.13`

## Local Validation Performed

### 1. `terraform fmt -check` and `terraform validate`

Command:

```bash
cd cloud
terraform fmt -check -diff
terraform init
terraform validate
```

Output:

```text
Initializing the backend...

Initializing provider plugins...
- Finding hashicorp/archive versions matching "~> 2.4"...
- Finding hashicorp/random versions matching "~> 3.6"...
- Finding hashicorp/aws versions matching "~> 5.0"...
- Installing hashicorp/archive v2.8.1...
- Installed hashicorp/archive v2.8.1 (signed by HashiCorp)
- Installing hashicorp/random v3.9.1...
- Installed hashicorp/random v3.9.1 (signed by HashiCorp)
- Installing hashicorp/aws v5.100.0...
- Installed hashicorp/aws v5.100.0 (signed by HashiCorp)

Terraform has created a lock file .terraform.lock.hcl to record the provider
selections it made above.
...
Success! The configuration is valid.
```

### 2. Lambda Handler Idempotency Unit Test

Command:

```bash
cd cloud
../.venv/bin/python -m pytest test_lambda.py -v
```

Output:

```text
test_lambda.py::test_record_page_is_idempotent PASSED                    [100%]

============================== 1 passed in 0.01s ===============================
```

## Live AWS Blocker (`terraform apply`, Execution, Query, `terraform destroy`)

Live deployment and smoke execution on AWS could not run because the local AWS profile credentials are invalid/expired.

Command:

```bash
aws sts get-caller-identity
```

Exact error observed:

```text
aws: [ERROR]: An error occurred (InvalidClientTokenId) when calling the GetCallerIdentity operation: The security token included in the request is invalid.
```

Because `sts:GetCallerIdentity` failed with `InvalidClientTokenId`, `terraform apply`, `smoke.sh`, the DynamoDB `query` checks, and `terraform destroy` were not executed against a live AWS account.

## Exact Commands to Run Once AWS Credentials Are Valid

```bash
cd cloud
terraform fmt -check
terraform validate
terraform apply -auto-approve

# Runs execution 1 (pages [1, 2, 3]), queries DynamoDB by job_id,
# replays with a new execution name and the same job_id, and queries again:
./smoke.sh "demo-job-$(date -u +%Y%m%dT%H%M%SZ)"

terraform destroy -auto-approve

# Confirm managed resources are gone:
aws dynamodb describe-table --region us-east-1 --table-name "<dynamodb_table_name>" || true
aws stepfunctions describe-state-machine --region us-east-1 --state-machine-arn "<state_machine_arn>" || true
```

## What Could Not Be Verified and Next Cloud Failure Mode to Test

- **Could not verify live:** IAM trust/resource policies in real AWS evaluation (specifically Step Functions `Map` inline `ItemSelector`/`ItemProcessor` invoking the Lambda function, DynamoDB conditional `PutItem` returning `ConditionalCheckFailedException` against real DynamoDB, and `terraform destroy` tearing down the log group and IAM roles cleanly).
- **Cloud failure mode to test next:** Simulated Lambda throttling or partial DynamoDB write failure inside one `Map` iteration (for example, triggering a Lambda `TooManyRequestsException` or transient `ProvisionedThroughputExceededException` on page 2 while pages 1 and 3 succeed) to verify that Step Functions retries only the failed `InvokePageWorker` task and that pages 1 and 3 remain idempotent without overwriting or duplicating items.
