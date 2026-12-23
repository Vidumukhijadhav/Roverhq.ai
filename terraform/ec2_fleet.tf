# ======================= EC2 Spot host fleet (pull model) =======================
# Hosts run a long-lived agent that pulls jobs from SQS and starts one gVisor-sandboxed container per
# job. Capacity is the number of hosts; the scaler Lambda sizes the Auto Scaling group from the backlog.
locals {
  metric_ns    = "CIRunners"
  asg_name     = "ci-runner-hosts"
  hook_name    = "drain-jobs"
  agent_key    = "agent/host_agent-${substr(filesha256("${path.module}/../agent/host_agent.py"), 0, 12)}.py"
  runner_image = "${aws_ecr_repository.runner.repository_url}:${var.runner_image_tag}"
  fixed_types  = length(var.host_instance_types) > 0
  # T-family only: pin CPU credits to "standard" so a busy test host cannot run up surplus-credit charges.
  burstable = local.fixed_types && alltrue([for t in var.host_instance_types : startswith(t, "t")])
}

resource "aws_ecr_repository" "runner" {
  name                 = "ci-runner"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "runner" {
  repository = aws_ecr_repository.runner.name
  policy = jsonencode({ rules = [{
    rulePriority = 1, description = "Keep the latest ten runner images",
    selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 },
    action       = { type = "expire" }
  }] })
}

resource "aws_s3_object" "agent" {
  bucket = aws_s3_bucket.cache.id
  key    = local.agent_key
  source = "${path.module}/../agent/host_agent.py"
  etag   = filemd5("${path.module}/../agent/host_agent.py")
}

resource "aws_security_group" "hosts" {
  name        = "ci-runner-hosts"
  description = "CI runner hosts: no inbound, outbound for AWS APIs and package registries."
  vpc_id      = aws_vpc.runners.id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "host" {
  name               = "ci-runner-host"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "host_ssm" {
  role       = aws_iam_role.host.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore" # shell access without SSH or open ports
}

resource "aws_iam_role_policy" "host" {
  role = aws_iam_role.host.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"], Resource = aws_sqs_queue.jobs.arn },
      { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = [aws_lambda_function.control.arn, aws_lambda_function.broker.arn] },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.cache.arn}/agent/*" },
      { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = "*" },
      { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"], Resource = aws_ecr_repository.runner.arn },
      { Effect = "Allow", Action = ["cloudwatch:PutMetricData"], Resource = "*", Condition = { StringEquals = { "cloudwatch:namespace" = local.metric_ns } } },
      { Effect = "Allow", Action = ["autoscaling:CompleteLifecycleAction", "autoscaling:RecordLifecycleActionHeartbeat", "autoscaling:SetInstanceHealth"], Resource = "arn:aws:autoscaling:${var.region}:${data.aws_caller_identity.current.account_id}:autoScalingGroup:*:autoScalingGroupName/${local.asg_name}" },
    ]
  })
}

resource "aws_iam_instance_profile" "host" {
  name = "ci-runner-host"
  role = aws_iam_role.host.name
}

# Latest Amazon Linux 2023 AMI, resolved by Terraform. (Auto Scaling rejects "resolve:ssm:" image IDs when
# the group uses attribute-based instance selection.) A newer AMI shows up as a new launch template
# version on the next deploy and rolls through the fleet via the instance refresh.
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

resource "aws_launch_template" "host" {
  name_prefix            = "ci-runner-host-"
  image_id               = nonsensitive(data.aws_ssm_parameter.al2023.value)
  update_default_version = true

  iam_instance_profile { arn = aws_iam_instance_profile.host.arn }

  dynamic "credit_specification" {
    for_each = local.burstable ? [1] : []
    content {
      cpu_credits = "standard"
    }
  }

  network_interfaces {
    associate_public_ip_address = true
    security_groups             = [aws_security_group.hosts.id]
  }

  # IMDSv2 only, hop limit 1: containers (one network hop further) cannot reach instance credentials.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = var.host_disk_gb
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  user_data = base64encode(templatefile("${path.module}/templates/host_user_data.sh.tpl", {
    region           = var.region
    registry         = split("/", aws_ecr_repository.runner.repository_url)[0]
    runner_image     = local.runner_image
    bucket           = aws_s3_bucket.cache.bucket
    agent_key        = local.agent_key
    queue_url        = aws_sqs_queue.jobs.url
    control_function = aws_lambda_function.control.function_name
    broker_function  = aws_lambda_function.broker.function_name
    asg_name         = local.asg_name
    hook_name        = local.hook_name
    job_runtime      = var.job_runtime
    job_cpus         = var.job_cpus
    job_memory_mb    = var.job_memory_mb
    cpu_overcommit   = var.cpu_overcommit
    gvisor_release   = var.gvisor_release
    vpc_cidr         = var.vpc_cidr
    dns_ip           = cidrhost(var.vpc_cidr, 2)
    metric_namespace = local.metric_ns
  }))

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "ci-runner-host" }
  }

  depends_on = [aws_s3_object.agent]
}

resource "aws_autoscaling_group" "hosts" {
  name                = local.asg_name
  min_size            = var.min_hosts
  max_size            = var.max_hosts
  desired_capacity    = var.min_hosts
  vpc_zone_identifier = aws_subnet.public[*].id
  capacity_rebalance  = true # replace hosts proactively when AWS signals elevated Spot reclaim risk
  health_check_type   = "EC2"
  # Zone rebalancing launches extra hosts just to even out Availability Zones; with jobs in flight that is churn.
  suspended_processes = ["AZRebalance"]

  mixed_instances_policy {
    instances_distribution {
      on_demand_base_capacity                  = var.on_demand_base_hosts
      on_demand_percentage_above_base_capacity = var.use_spot ? 0 : 100
      spot_allocation_strategy                 = "price-capacity-optimized"
    }
    launch_template {
      launch_template_specification {
        launch_template_id = aws_launch_template.host.id
        version            = aws_launch_template.host.latest_version
      }
      # Either exact instance types (host_instance_types, e.g. t3.micro for testing) or attribute-based
      # selection: any current-generation x86 type in range. More types = more Spot pools = fewer
      # interruptions and better odds of getting capacity in a spike.
      dynamic "override" {
        for_each = var.host_instance_types
        content {
          instance_type = override.value
        }
      }
      dynamic "override" {
        for_each = local.fixed_types ? [] : [1]
        content {
          instance_requirements {
            vcpu_count {
              min = var.host_vcpu_min
              max = var.host_vcpu_max
            }
            memory_mib {
              min = var.host_memory_mib_min
            }
            memory_gib_per_vcpu { min = 2 }
            burstable_performance = "excluded"
            cpu_manufacturers     = ["intel", "amd"]
            instance_generations  = ["current"]
            local_storage         = "excluded"
          }
        }
      }
    }
  }

  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = 50
    }
  }

  tag {
    key                 = "Name"
    value               = "ci-runner-host"
    propagate_at_launch = true
  }

  lifecycle {
    ignore_changes = [desired_capacity] # owned by the scaler Lambda
  }
}

# On scale-in the instance enters Terminating:Wait; the agent finishes its jobs, then completes the action.
resource "aws_autoscaling_lifecycle_hook" "drain" {
  name                   = local.hook_name
  autoscaling_group_name = aws_autoscaling_group.hosts.name
  lifecycle_transition   = "autoscaling:EC2_INSTANCE_TERMINATING"
  heartbeat_timeout      = 600
  default_result         = "CONTINUE"
}

# ---------------- scaler ----------------
data "archive_file" "scaler" {
  type        = "zip"
  source_file = "${path.module}/../scaler/lambda_function.py"
  output_path = "${path.module}/build/scaler.zip"
}

resource "aws_iam_role" "scaler" {
  name               = "ci-runner-scaler"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_control.json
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
      { Effect = "Allow", Action = ["cloudwatch:PutMetricData"], Resource = "*", Condition = { StringEquals = { "cloudwatch:namespace" = "${local.metric_ns}/Fleet" } } },
    ]
  })
}

resource "aws_cloudwatch_log_group" "scaler" {
  name              = "/aws/lambda/ci-runner-scaler"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "scaler" {
  function_name    = "ci-runner-scaler"
  role             = aws_iam_role.scaler.arn
  runtime          = "python3.12"
  handler          = "lambda_function.handler"
  filename         = data.archive_file.scaler.output_path
  source_code_hash = data.archive_file.scaler.output_base64sha256
  timeout          = 60
  memory_size      = 256
  depends_on       = [aws_cloudwatch_log_group.scaler]

  environment {
    variables = {
      QUEUE_URL        = aws_sqs_queue.jobs.url
      ASG_NAME         = aws_autoscaling_group.hosts.name
      SLOTS_PER_HOST   = tostring(var.assumed_slots_per_host)
      HEADROOM_PERCENT = tostring(var.headroom_percent)
      WARM_SLOTS       = tostring(var.warm_slots)
      METRIC_NAMESPACE = local.metric_ns
    }
  }
}

resource "aws_cloudwatch_event_rule" "scaler" {
  name                = "ci-runner-scaler"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "scaler" {
  rule = aws_cloudwatch_event_rule.scaler.name
  arn  = aws_lambda_function.scaler.arn
}

resource "aws_lambda_permission" "scaler" {
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.scaler.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.scaler.arn
}
