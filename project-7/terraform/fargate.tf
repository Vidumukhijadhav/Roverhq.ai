data "archive_file" "dispatch" {
  type        = "zip"
  source_file = "${path.module}/../dispatch/lambda_function.py"
  output_path = "${path.module}/build/dispatch.zip"
}

data "archive_file" "control" {
  type        = "zip"
  source_file = "${path.module}/../control/lambda_function.py"
  output_path = "${path.module}/build/control.zip"
}

data "archive_file" "reaper" {
  type        = "zip"
  source_file = "${path.module}/../reaper/lambda_function.py"
  output_path = "${path.module}/build/reaper.zip"
}

resource "aws_ecr_repository" "worker" {
  name                 = "ci-worker"
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "worker" {
  repository = aws_ecr_repository.worker.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the latest ten worker images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 10
      }
      action = { type = "expire" }
    }]
  })
}

resource "aws_ecs_cluster" "runner" {
  name = "ci-runners"
}

resource "aws_security_group" "worker" {
  name        = "ci-fargate-worker"
  description = "Per-job Fargate tasks; no inbound connections."
  vpc_id      = data.aws_vpc.default.id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/ecs/ci-worker"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "worker_execution" {
  name               = "ci-worker-execution"
  assume_role_policy = data.aws_iam_policy_document.tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "worker_execution" {
  role       = aws_iam_role.worker_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role" "worker_task" {
  name               = "ci-worker-task"
  assume_role_policy = data.aws_iam_policy_document.tasks_assume.json
}

resource "aws_iam_role_policy" "worker_task" {
  role = aws_iam_role.worker_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["lambda:InvokeFunction"]
      Resource = [aws_lambda_function.control.arn, aws_lambda_function.broker.arn]
    }]
  })
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "ci-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "2048"
  memory                   = "4096"
  execution_role_arn       = aws_iam_role.worker_execution.arn
  task_role_arn            = aws_iam_role.worker_task.arn

  ephemeral_storage {
    size_in_gib = 30
  }

  container_definitions = jsonencode([{
    name      = "worker"
    image     = "${aws_ecr_repository.worker.repository_url}:latest"
    essential = true
    cpu       = 2048
    memory    = 4096
    environment = [
      { name = "CONTROL_FUNCTION", value = aws_lambda_function.control.function_name },
      { name = "BROKER_FUNCTION", value = aws_lambda_function.broker.function_name }
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.worker.name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = "task"
      }
    }
  }])
}

data "aws_iam_policy_document" "lambda_assume_tasks" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "dispatch" {
  name               = "ci-runner-dispatch"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_tasks.json
}

resource "aws_iam_role_policy_attachment" "dispatch_logs" {
  role       = aws_iam_role.dispatch.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "dispatch" {
  role = aws_iam_role.dispatch.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:ChangeMessageVisibility"], Resource = aws_sqs_queue.jobs.arn },
      { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"], Resource = aws_dynamodb_table.jobs.arn },
      { Effect = "Allow", Action = ["s3:PutObject", "s3:GetObject"], Resource = "${aws_s3_bucket.cache.arn}/dispatch/*" },
      {
        Effect    = "Allow"
        Action    = ["ecs:RunTask"]
        Resource  = [aws_ecs_task_definition.worker.arn, aws_ecs_cluster.runner.arn]
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.runner.arn } }
      },
      {
        Effect    = "Allow"
        Action    = ["ecs:TagResource"]
        Resource  = "*"
        Condition = { StringEquals = { "ecs:CreateAction" = "RunTask" } }
      },
      {
        Effect   = "Allow"
        Action   = ["iam:PassRole"]
        Resource = [aws_iam_role.worker_execution.arn, aws_iam_role.worker_task.arn]
        Condition = {
          StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" }
        }
      },
      { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.ci.arn }
    ]
  })
}

resource "aws_cloudwatch_log_group" "dispatch" {
  name              = "/aws/lambda/ci-runner-dispatch"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "dispatch" {
  function_name    = "ci-runner-dispatch"
  role             = aws_iam_role.dispatch.arn
  runtime          = "python3.12"
  handler          = "lambda_function.handler"
  filename         = data.archive_file.dispatch.output_path
  source_code_hash = data.archive_file.dispatch.output_base64sha256
  timeout          = 30
  memory_size      = 512
  depends_on       = [aws_cloudwatch_log_group.dispatch]

  environment {
    variables = {
      QUEUE_URL         = aws_sqs_queue.jobs.url
      JOBS_TABLE        = aws_dynamodb_table.jobs.name
      BUCKET            = aws_s3_bucket.cache.bucket
      SECRET_ARN        = aws_secretsmanager_secret.ci.arn
      ECS_CLUSTER       = aws_ecs_cluster.runner.arn
      TASK_DEFINITION   = aws_ecs_task_definition.worker.arn
      SUBNETS           = jsonencode(data.aws_subnets.default.ids)
      SECURITY_GROUP    = aws_security_group.worker.id
      MAX_PARALLEL_JOBS = tostring(var.max_parallel_jobs)
    }
  }
}

resource "aws_lambda_event_source_mapping" "dispatch" {
  event_source_arn        = aws_sqs_queue.jobs.arn
  function_name           = aws_lambda_function.dispatch.arn
  batch_size              = 1
  function_response_types = ["ReportBatchItemFailures"]
  scaling_config {
    maximum_concurrency = 2
  }
  depends_on = [aws_iam_role_policy.dispatch]
}

resource "aws_iam_role" "control" {
  name               = "ci-runner-control"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_tasks.json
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
      { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:UpdateItem"], Resource = aws_dynamodb_table.jobs.arn },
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

resource "aws_iam_role" "reaper" {
  name               = "ci-runner-reaper"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_tasks.json
}

resource "aws_iam_role_policy_attachment" "reaper_logs" {
  role       = aws_iam_role.reaper.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "reaper" {
  role = aws_iam_role.reaper.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["ecs:DescribeTasks", "ecs:ListTagsForResource"], Resource = "*" },
      { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:UpdateItem"], Resource = aws_dynamodb_table.jobs.arn },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.cache.arn}/dispatch/*" },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.cache.arn}/results/*" },
      { Effect = "Allow", Action = ["sqs:SendMessage"], Resource = [aws_sqs_queue.jobs.arn, aws_sqs_queue.dlq.arn] }
    ]
  })
}

resource "aws_cloudwatch_log_group" "reaper" {
  name              = "/aws/lambda/ci-runner-reaper"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "reaper" {
  function_name    = "ci-runner-reaper"
  role             = aws_iam_role.reaper.arn
  runtime          = "python3.12"
  handler          = "lambda_function.handler"
  filename         = data.archive_file.reaper.output_path
  source_code_hash = data.archive_file.reaper.output_base64sha256
  timeout          = 30
  memory_size      = 256
  depends_on       = [aws_cloudwatch_log_group.reaper]

  environment {
    variables = {
      ECS_CLUSTER = aws_ecs_cluster.runner.arn
      JOBS_TABLE  = aws_dynamodb_table.jobs.name
      QUEUE_URL   = aws_sqs_queue.jobs.url
      DLQ_URL     = aws_sqs_queue.dlq.url
      BUCKET      = aws_s3_bucket.cache.bucket
    }
  }
}

resource "aws_cloudwatch_event_rule" "worker_stopped" {
  name = "ci-worker-task-stopped"
  event_pattern = jsonencode({
    source        = ["aws.ecs"]
    "detail-type" = ["ECS Task State Change"]
    detail = {
      clusterArn = [aws_ecs_cluster.runner.arn]
      lastStatus = ["STOPPED"]
    }
  })
}

resource "aws_cloudwatch_event_target" "worker_stopped" {
  rule = aws_cloudwatch_event_rule.worker_stopped.name
  arn  = aws_lambda_function.reaper.arn
}

resource "aws_lambda_permission" "worker_stopped" {
  statement_id  = "AllowEcsTaskEvents"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.reaper.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.worker_stopped.arn
}
