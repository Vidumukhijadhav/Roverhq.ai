# Control Lambda: job leases with fencing, result upload URLs, completion.
data "archive_file" "control" {
  type        = "zip"
  source_file = "${path.module}/../control/lambda_function.py"
  output_path = "${path.module}/build/control.zip"
}

data "aws_iam_policy_document" "lambda_assume_control" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "control" {
  name               = "ci-runner-control"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_control.json
}

resource "aws_iam_role_policy_attachment" "control_logs" {
  role       = aws_iam_role.control.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "control" {
  role = aws_iam_role.control.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"], Resource = aws_dynamodb_table.jobs.arn },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.cache.arn}/results/*" },
      { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.ci.arn }
    ]
  })
}

resource "aws_cloudwatch_log_group" "control" {
  name              = "/aws/lambda/ci-runner-control"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "control" {
  function_name    = "ci-runner-control"
  role             = aws_iam_role.control.arn
  runtime          = "python3.12"
  handler          = "lambda_function.handler"
  filename         = data.archive_file.control.output_path
  source_code_hash = data.archive_file.control.output_base64sha256
  timeout          = 15
  memory_size      = 256
  depends_on       = [aws_cloudwatch_log_group.control]

  environment {
    variables = {
      JOBS_TABLE = aws_dynamodb_table.jobs.name
      BUCKET     = aws_s3_bucket.cache.bucket
      SECRET_ARN = aws_secretsmanager_secret.ci.arn
    }
  }
}
