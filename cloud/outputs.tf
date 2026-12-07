output "state_machine_arn" {
  description = "ARN of the Step Functions Standard state machine"
  value       = aws_sfn_state_machine.takeoff.arn
}

output "dynamodb_table_name" {
  description = "Name of the DynamoDB results table"
  value       = aws_dynamodb_table.results.name
}

output "lambda_function_name" {
  description = "Name of the per-page Lambda worker"
  value       = aws_lambda_function.page_worker.function_name
}

output "aws_region" {
  description = "AWS region where the workflow is deployed"
  value       = var.aws_region
}
