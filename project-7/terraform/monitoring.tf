resource "aws_sns_topic" "alerts" {
  name = "ci-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alarm_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

locals {
  fleet_dim = { Fleet = local.asg_name }
}

resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name          = "ci-dlq-not-empty"
  alarm_description   = "Jobs failed 5 delivery attempts. Inspect ci-jobs-dlq."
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
  alarm_description   = "Oldest queued job has waited > 10 min (capacity, quota or Spot shortage)."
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

resource "aws_cloudwatch_metric_alarm" "cold_start_p99" {
  alarm_name          = "ci-cold-start-p99-over-2s"
  alarm_description   = "microVM cold start p99 exceeded the 2 s SLO."
  namespace           = local.metric_ns
  metric_name         = "ColdStartMs"
  dimensions          = local.fleet_dim
  extended_statistic  = "p99"
  period              = 300
  evaluation_periods  = 2
  threshold           = 2000
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "infra_failures" {
  alarm_name          = "ci-infra-failures"
  namespace           = local.metric_ns
  metric_name         = "InfraFailures"
  dimensions          = local.fleet_dim
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 20
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "cache_integrity" {
  alarm_name          = "ci-cache-integrity-failure"
  alarm_description   = "A cache object failed SHA-256 verification. Investigate possible tampering."
  namespace           = local.metric_ns
  metric_name         = "CacheIntegrityFailures"
  dimensions          = local.fleet_dim
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "guest_protocol" {
  alarm_name          = "ci-guest-protocol-violation"
  alarm_description   = "A guest sent a malformed/oversized response: possible in-VM privilege escalation."
  namespace           = local.metric_ns
  metric_name         = "GuestProtocolViolations"
  dimensions          = local.fleet_dim
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each            = { api = aws_lambda_function.api.function_name, broker = aws_lambda_function.broker.function_name, scaler = aws_lambda_function.scaler.function_name }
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
      { type = "metric", width = 12, height = 6, properties = { title = "Cold start (ms)", region = var.region, period = 60,
      metrics = [[local.metric_ns, "ColdStartMs", "Fleet", local.asg_name, { stat = "p50" }], ["...", { stat = "p99" }]] } },
      { type = "metric", width = 12, height = 6, properties = { title = "Fleet capacity (vCPU units)", region = var.region, stat = "Average", period = 60,
      metrics = [["AWS/AutoScaling", "GroupDesiredCapacity", "AutoScalingGroupName", local.asg_name], [".", "GroupInServiceCapacity", ".", "."]] } },
      { type = "metric", width = 12, height = 6, properties = { title = "Jobs", region = var.region, stat = "Sum", period = 60,
      metrics = [[local.metric_ns, "JobsSucceeded", "Fleet", local.asg_name], [".", "JobsFailed", ".", "."], [".", "InfraFailures", ".", "."]] } },
    ]
  })
}
