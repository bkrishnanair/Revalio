resource "random_id" "suffix" {
  byte_length = 4
}

locals {
  name_prefix = "${var.project_prefix}-${random_id.suffix.hex}"
}

resource "aws_dynamodb_table" "results" {
  name         = "${local.name_prefix}-results"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "job_id"
  range_key    = "page_no"

  attribute {
    name = "job_id"
    type = "S"
  }

  attribute {
    name = "page_no"
    type = "N"
  }
}

resource "aws_cloudwatch_log_group" "lambda_logs" {
  name              = "/aws/lambda/${local.name_prefix}-page-worker"
  retention_in_days = 7
}

data "archive_file" "page_worker" {
  type        = "zip"
  source_file = "${path.module}/lambda/page_worker.py"
  output_path = "${path.module}/dist/page_worker.zip"
}

resource "aws_iam_role" "lambda_exec" {
  name = "${local.name_prefix}-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
        Action = "sts:AssumeRole"
      }
    ]
  })
}

resource "aws_iam_role_policy" "lambda_policy" {
  name = "${local.name_prefix}-lambda-policy"
  role = aws_iam_role.lambda_exec.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem"]
        Resource = aws_dynamodb_table.results.arn
      },
      {
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents",
        ]
        Resource = "${aws_cloudwatch_log_group.lambda_logs.arn}:*"
      }
    ]
  })
}

resource "aws_lambda_function" "page_worker" {
  function_name    = "${local.name_prefix}-page-worker"
  role             = aws_iam_role.lambda_exec.arn
  handler          = "page_worker.lambda_handler"
  runtime          = "python3.12"
  filename         = data.archive_file.page_worker.output_path
  source_code_hash = data.archive_file.page_worker.output_base64sha256
  timeout          = 10
  memory_size      = 128

  environment {
    variables = {
      RESULTS_TABLE_NAME = aws_dynamodb_table.results.name
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.lambda_logs,
    aws_iam_role_policy.lambda_policy,
  ]
}

resource "aws_iam_role" "sfn_exec" {
  name = "${local.name_prefix}-sfn-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Service = "states.amazonaws.com"
        }
        Action = "sts:AssumeRole"
      }
    ]
  })
}

resource "aws_iam_role_policy" "sfn_policy" {
  name = "${local.name_prefix}-sfn-policy"
  role = aws_iam_role.sfn_exec.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = aws_lambda_function.page_worker.arn
      }
    ]
  })
}

resource "aws_sfn_state_machine" "takeoff" {
  name     = "${local.name_prefix}-workflow"
  role_arn = aws_iam_role.sfn_exec.arn
  type     = "STANDARD"

  definition = jsonencode({
    Comment = "Idempotent per-page takeoff demo workflow"
    StartAt = "ProcessPages"
    States = {
      ProcessPages = {
        Type           = "Map"
        ItemsPath      = "$.pages"
        MaxConcurrency = 5
        ItemSelector = {
          "job_id.$"  = "$.job_id"
          "page_no.$" = "$$.Map.Item.Value"
        }
        ItemProcessor = {
          ProcessorConfig = {
            Mode = "INLINE"
          }
          StartAt = "InvokePageWorker"
          States = {
            InvokePageWorker = {
              Type     = "Task"
              Resource = "arn:aws:states:::lambda:invoke"
              Parameters = {
                FunctionName = aws_lambda_function.page_worker.arn
                Payload = {
                  "job_id.$"  = "$.job_id"
                  "page_no.$" = "$.page_no"
                }
              }
              Retry = [
                {
                  ErrorEquals = [
                    "Lambda.ServiceException",
                    "Lambda.AWSLambdaException",
                    "Lambda.SdkClientException",
                    "Lambda.TooManyRequestsException"
                  ]
                  IntervalSeconds = 1
                  MaxAttempts     = 3
                  BackoffRate     = 2.0
                }
              ]
              OutputPath = "$.Payload"
              End        = true
            }
          }
        }
        End = true
      }
    }
  })

  depends_on = [aws_iam_role_policy.sfn_policy]
}
