data "aws_caller_identity" "current" {}

data "aws_vpc" "default" { default = true }

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
}

# ---------------- secrets (webhook HMAC key + job-signing key) ----------------
resource "random_password" "job_key" {
  length  = 48
  special = false
}

resource "aws_secretsmanager_secret" "ci" {
  name_prefix             = "ci-runners-"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "ci" {
  secret_id = aws_secretsmanager_secret.ci.id
  secret_string = jsonencode({
    webhook_secret = var.webhook_secret
    job_key        = random_password.job_key.result
  })
}

# ---------------- job queue ----------------
resource "aws_sqs_queue" "dlq" {
  name                      = "ci-jobs-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "jobs" {
  name                       = "ci-jobs"
  visibility_timeout_seconds = 180
  receive_wait_time_seconds  = 10
  message_retention_seconds  = 86400
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq.arn
    maxReceiveCount     = 1000
  })
}

# Only the API may submit jobs; the task reaper may requeue signed jobs after task failure.
resource "aws_sqs_queue_policy" "jobs" {
  queue_url = aws_sqs_queue.jobs.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyApiMaySend"
      Effect    = "Deny"
      Principal = "*"
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.jobs.arn
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = [aws_iam_role.api.arn, aws_iam_role.reaper.arn] } }
    }]
  })
}

# ---------------- job state (leases, replay protection) ----------------
resource "aws_dynamodb_table" "jobs" {
  name         = "ci-jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery { enabled = true }
}

# ---------------- cache + results bucket ----------------
resource "aws_s3_bucket" "cache" {
  bucket_prefix = "ci-cache-"
  force_destroy = var.force_destroy_bucket
}

resource "aws_s3_bucket_ownership_controls" "cache" {
  bucket = aws_s3_bucket.cache.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_public_access_block" "cache" {
  bucket                  = aws_s3_bucket.cache.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "cache" {
  bucket = aws_s3_bucket.cache.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "cache" {
  bucket = aws_s3_bucket.cache.id
  rule {
    id     = "expire-cache"
    status = "Enabled"
    filter { prefix = "cache/" }
    expiration { days = 14 }
  }
  rule {
    id     = "expire-results"
    status = "Enabled"
    filter { prefix = "results/" }
    expiration { days = 30 }
  }
  rule {
    id     = "expire-dispatch-payloads"
    status = "Enabled"
    filter { prefix = "dispatch/" }
    expiration { days = 1 }
  }
  rule {
    id     = "abort-mpu"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}

resource "aws_s3_bucket_policy" "cache" {
  bucket     = aws_s3_bucket.cache.id
  depends_on = [aws_s3_bucket_public_access_block.cache]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.cache.arn, "${aws_s3_bucket.cache.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        # Defence in depth: only the broker (via presigned URLs it signs) can write cache entries.
        Sid       = "OnlyBrokerWritesCache"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject", "s3:DeleteObject"]
        Resource  = "${aws_s3_bucket.cache.arn}/cache/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = aws_iam_role.broker.arn } }
      },
    ]
  })
}
