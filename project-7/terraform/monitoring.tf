resource "aws_sns_topic" "alerts" {
  name = "ci-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alarm_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name          = "ci-dlq-not-empty"
  alarm_description   = "Jobs exhausted queue delivery attempts. Inspect ci-jobs-dlq."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "queue_age" {
  alarm_name          = "ci-queue-wait-high"
  alarm_description   = "Oldest queued job has waited > 10 min (capacity, quota or task launch issue)."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  dimensions          = { QueueName = aws_sqs_queue.jobs.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 2
  threshold           = 600
  comparison_operator = "GreaterThanThreshold"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each            = { api = aws_lambda_function.api.function_name, broker = aws_lambda_function.broker.function_name, dispatcher = aws_lambda_function.dispatch.function_name, control = aws_lambda_function.control.function_name, reaper = aws_lambda_function.reaper.function_name }
  alarm_name          = "ci-${each.key}-errors"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = each.value }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 2
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_dashboard" "ci" {
  dashboard_name = "ci-runners"
  dashboard_body = jsonencode({
    widgets = [
      { type = "metric", width = 12, height = 6, properties = { title = "Queue depth", region = var.region, stat = "Maximum", period = 60,
      metrics = [["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.jobs.name], [".", "ApproximateNumberOfMessagesNotVisible", ".", "."]] } },
      { type = "metric", width = 12, height = 6, properties = { title = "Worker and dispatcher errors", region = var.region, stat = "Sum", period = 300,
      metrics = [["AWS/Lambda", "Errors", "FunctionName", aws_lambda_function.dispatch.function_name], [".", ".", ".", aws_lambda_function.control.function_name], [".", ".", ".", aws_lambda_function.reaper.function_name]] } },
    ]
  })
}
