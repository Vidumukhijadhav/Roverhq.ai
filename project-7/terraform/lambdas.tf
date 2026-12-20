data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ======================= API (job ingestion) =======================
data "archive_file" "api" {
  type        = "zip"
  source_file = "${path.module}/../api/lambda_function.py"
  output_path = "${path.module}/build/api.zip"
}

resource "aws_iam_role" "api" {
  name               = "ci-api"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "api_logs" {
  role       = aws_iam_role.api.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "api" {
  role = aws_iam_role.api.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["sqs:SendMessage"], Resource = aws_sqs_queue.jobs.arn },
      { Effect = "Allow", Action = ["dynamodb:PutItem"], Resource = aws_dynamodb_table.jobs.arn },
      { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.ci.arn },
    ]
  })
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/ci-api"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "api" {
  function_name    = "ci-api"
  role             = aws_iam_role.api.arn
  runtime          = "python3.12"
  handler          = "lambda_function.handler"
  filename         = data.archive_file.api.output_path
  source_code_hash = data.archive_file.api.output_base64sha256
  timeout          = 10
  memory_size      = 256
  depends_on       = [aws_cloudwatch_log_group.api]
  environment {
    variables = {
      QUEUE_URL          = aws_sqs_queue.jobs.url
      JOBS_TABLE         = aws_dynamodb_table.jobs.name
      SECRET_ARN         = aws_secretsmanager_secret.ci.arn
      PROTECTED_BRANCHES = var.protected_branches
      MAX_TIMEOUT        = tostring(var.max_job_timeout)
    }
  }
}

# ======================= cache broker =======================
data "archive_file" "broker" {
  type        = "zip"
  source_file = "${path.module}/../broker/lambda_function.py"
  output_path = "${path.module}/build/broker.zip"
}

resource "aws_iam_role" "broker" {
  name               = "ci-cache-broker"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "broker_logs" {
  role       = aws_iam_role.broker.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "broker" {
  role = aws_iam_role.broker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${aws_s3_bucket.cache.arn}/cache/*" },
      {
        # ListBucket makes HeadObject on a missing key return 404 instead of 403.
        Effect    = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.cache.arn
        Condition = { StringLike = { "s3:prefix" = ["cache/*"] } }
      },
      { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.ci.arn },
    ]
  })
}

resource "aws_cloudwatch_log_group" "broker" {
  name              = "/aws/lambda/ci-cache-broker"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "broker" {
  function_name    = "ci-cache-broker"
  role             = aws_iam_role.broker.arn
  runtime          = "python3.12"
  handler          = "lambda_function.handler"
  filename         = data.archive_file.broker.output_path
  source_code_hash = data.archive_file.broker.output_base64sha256
  timeout          = 10
  memory_size      = 256
  depends_on       = [aws_cloudwatch_log_group.broker]
  environment {
    variables = {
      BUCKET     = aws_s3_bucket.cache.bucket
      SECRET_ARN = aws_secretsmanager_secret.ci.arn
    }
  }
}

# ======================= scaler =======================
data "archive_file" "scaler" {
  type        = "zip"
  source_file = "${path.module}/../scaler/lambda_function.py"
  output_path = "${path.module}/build/scaler.zip"
}

resource "aws_iam_role" "scaler" {
  name               = "ci-scaler"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "scaler_logs" {
  role       = aws_iam_role.scaler.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "scaler" {
  role = aws_iam_role.scaler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["sqs:GetQueueAttributes"], Resource = aws_sqs_queue.jobs.arn },
      { Effect = "Allow", Action = ["autoscaling:DescribeAutoScalingGroups"], Resource = "*" },
      { Effect = "Allow", Action = ["autoscaling:SetDesiredCapacity"], Resource = aws_autoscaling_group.hosts.arn },
    ]
  })
}

resource "aws_cloudwatch_log_group" "scaler" {
  name              = "/aws/lambda/ci-scaler"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "scaler" {
  function_name    = "ci-scaler"
  role             = aws_iam_role.scaler.arn
  runtime          = "python3.12"
  handler          = "lambda_function.handler"
  filename         = data.archive_file.scaler.output_path
  source_code_hash = data.archive_file.scaler.output_base64sha256
  timeout          = 60
  depends_on       = [aws_cloudwatch_log_group.scaler]
  environment {
    variables = {
      QUEUE_URL     = aws_sqs_queue.jobs.url
      ASG_NAME      = aws_autoscaling_group.hosts.name
      MIN_UNITS     = tostring(var.min_units)
      MAX_UNITS     = tostring(var.max_units)
      UNITS_PER_JOB = tostring(var.units_per_job)
      HEADROOM      = tostring(var.headroom)
    }
  }
}

resource "aws_cloudwatch_event_rule" "tick" {
  name                = "ci-scaler-tick"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "tick" {
  rule = aws_cloudwatch_event_rule.tick.name
  arn  = aws_lambda_function.scaler.arn
}

resource "aws_lambda_permission" "tick" {
  statement_id  = "AllowEvents"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.scaler.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.tick.arn
}
