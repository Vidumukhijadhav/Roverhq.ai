output "api_url" {
  value = "${aws_apigatewayv2_api.ci.api_endpoint}/jobs"
}

output "bucket" {
  value = aws_s3_bucket.cache.bucket
}

output "queue_url" {
  value = aws_sqs_queue.jobs.url
}

output "dlq_url" {
  value = aws_sqs_queue.dlq.url
}

output "jobs_table" {
  value = aws_dynamodb_table.jobs.name
}

output "secret_arn" {
  value = aws_secretsmanager_secret.ci.arn
}

output "dashboard_url" {
  value = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards:name=${aws_cloudwatch_dashboard.ci.dashboard_name}"
}

output "region" {
  value = var.region
}

output "runner_ecr_url" {
  value = aws_ecr_repository.runner.repository_url
}

output "asg_name" {
  value = aws_autoscaling_group.hosts.name
}
