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
  for_each            = { scaler = aws_lambda_function.scaler.function_name, api = aws_lambda_function.api.function_name, broker = aws_lambda_function.broker.function_name, control = aws_lambda_function.control.function_name }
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
      { type = "metric", width = 12, height = 6, properties = { title = "Control Lambda errors", region = var.region, stat = "Sum", period = 300,
      metrics = [["AWS/Lambda", "Errors", "FunctionName", aws_lambda_function.control.function_name]] } },
      { type = "metric", width = 12, height = 6, properties = { title = "Job start latency (submit to running, ms)", region = var.region, period = 60, view = "timeSeries", yAxis = { left = { min = 0 } },
        annotations = { horizontal = [{ label = "2 s target", value = 2000 }] },
      metrics = [["${local.metric_ns}", "JobStartLatency", { stat = "p50", label = "p50" }], ["...", { stat = "p95", label = "p95" }], ["...", { stat = "p99", label = "p99" }]] } },
      { type = "metric", width = 12, height = 6, properties = { title = "Fleet: hosts and backlog", region = var.region, period = 60, stat = "Maximum",
      metrics = [["${local.metric_ns}/Fleet", "HostsInService"], [".", "HostsDesired"], [".", "QueueVisible", { yAxis = "right" }], [".", "JobsInFlight", { yAxis = "right" }]] } },
    ]
  })
}

# Cost guardrail (account level; tags are not used as a filter because cost-allocation tags must be
# activated manually). Alerts at 80% actual spend and 100% forecast.
resource "aws_budgets_budget" "monthly" {
  count        = var.alarm_email == "" ? 0 : 1
  name         = "ci-runners-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alarm_email]
  }
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alarm_email]
  }
}

# The headline SLO: p99 of submit-to-running stays under 2 s. Quiet when no jobs run.
resource "aws_cloudwatch_metric_alarm" "start_latency" {
  alarm_name          = "ci-start-latency-p99-high"
  alarm_description   = "p99 time from job submission to running exceeded 2 s for 5 minutes (not enough warm capacity)."
  namespace           = local.metric_ns
  metric_name         = "JobStartLatency"
  extended_statistic  = "p99"
  period              = 60
  evaluation_periods  = 5
  datapoints_to_alarm = 5
  threshold           = 2000
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "fleet_at_max" {
  alarm_name          = "ci-queue-never-drains"
  alarm_description   = "The queue has not been empty for 15 minutes: the fleet cannot keep up. Raise max_hosts and the Spot vCPU quota."
  namespace           = "${local.metric_ns}/Fleet"
  metric_name         = "QueueVisible"
  statistic           = "Minimum"
  period              = 300
  evaluation_periods  = 3
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
