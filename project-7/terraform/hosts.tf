# ---------------- host IAM: least privilege, NO cache access ----------------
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
  name               = "ci-host"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "host_ssm" {
  role       = aws_iam_role.host.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore" # shell via SSM, no SSH
}

resource "aws_iam_role_policy_attachment" "host_cwagent" {
  role       = aws_iam_role.host.name
  policy_arn = "arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy"
}

resource "aws_iam_role_policy" "host" {
  role = aws_iam_role.host.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"], Resource = aws_sqs_queue.jobs.arn },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.cache.arn}/results/*" },
      { Effect = "Allow", Action = ["dynamodb:UpdateItem", "dynamodb:GetItem", "dynamodb:DeleteItem"], Resource = aws_dynamodb_table.jobs.arn },
      { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = aws_lambda_function.broker.arn },
      { Effect = "Allow", Action = ["autoscaling:SetInstanceProtection"], Resource = aws_autoscaling_group.hosts.arn },
      {
        Effect    = "Allow", Action = ["cloudwatch:PutMetricData"], Resource = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = local.metric_ns } }
      },
    ]
  })
}

resource "aws_iam_instance_profile" "host" {
  name = "ci-host"
  role = aws_iam_role.host.name
}

resource "aws_security_group" "host" {
  name        = "ci-host"
  description = "CI runner hosts: no inbound, outbound only"
  vpc_id      = data.aws_vpc.default.id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_cloudwatch_log_group" "agent" {
  name              = "/ci/agent"
  retention_in_days = var.log_retention_days
}

# ---------------- spot fleet of bare-metal hosts ----------------
locals {
  # instance type => vCPUs, used as the ASG weight. Mixed CPU models are fine because every
  # host generates its own Firecracker snapshot at boot.
  host_types = {
    "c7i.metal-48xl" = 192, "c7i.metal-24xl" = 96, "m7i.metal-48xl" = 192, "m7i.metal-24xl" = 96,
    "r7i.metal-48xl" = 192, "c6i.metal" = 128, "m6i.metal" = 128, "r6i.metal" = 128,
    "c5.metal"       = 96, "m5.metal" = 96,
  }
}

resource "aws_launch_template" "host" {
  name_prefix            = "ci-host-"
  image_id               = var.ami_id
  instance_type          = "c7i.metal-48xl"
  update_default_version = true

  iam_instance_profile { name = aws_iam_instance_profile.host.name }

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    http_endpoint               = "enabled"
  }

  network_interfaces {
    associate_public_ip_address = true # guest egress is NATed by the host; no NAT Gateway cost
    security_groups             = [aws_security_group.host.id]
    delete_on_termination       = true
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = 200
      volume_type           = "gp3"
      iops                  = 6000
      throughput            = 500
      encrypted             = true
      delete_on_termination = true
    }
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "ci-host" }
  }

  user_data = base64encode(<<-EOT
    #!/bin/bash
    cat >/etc/ci-agent.env <<EOF
    SQS_URL=${aws_sqs_queue.jobs.url}
    RESULTS_BUCKET=${aws_s3_bucket.cache.bucket}
    JOBS_TABLE=${aws_dynamodb_table.jobs.name}
    BROKER_FUNCTION=${aws_lambda_function.broker.function_name}
    ASG_NAME=${local.asg_name}
    METRIC_NAMESPACE=${local.metric_ns}
    MAX_TIMEOUT=${var.max_job_timeout}
    AWS_REGION=${var.region}
    AWS_DEFAULT_REGION=${var.region}
    EOF
    /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c file:/opt/ci/cwagent.json || true
    systemctl enable --now ci-agent
  EOT
  )
}

resource "aws_autoscaling_group" "hosts" {
  name                  = local.asg_name
  min_size              = var.min_units
  max_size              = var.max_units
  desired_capacity      = var.min_units
  vpc_zone_identifier   = data.aws_subnets.default.ids
  capacity_rebalance    = true
  health_check_type     = "EC2"
  protect_from_scale_in = false

  mixed_instances_policy {
    instances_distribution {
      on_demand_base_capacity                  = 0
      on_demand_percentage_above_base_capacity = 0
      spot_allocation_strategy                 = "price-capacity-optimized"
    }
    launch_template {
      launch_template_specification {
        launch_template_id = aws_launch_template.host.id
        version            = "$Latest"
      }
      dynamic "override" {
        for_each = local.host_types
        content {
          instance_type     = override.key
          weighted_capacity = tostring(override.value)
        }
      }
    }
  }

  # Rolling AMI / config updates. Busy hosts drain (agent requeues jobs on SIGTERM).
  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage       = 50
      scale_in_protected_instances = "Refresh"
    }
  }

  tag {
    key                 = "Name"
    value               = "ci-host"
    propagate_at_launch = true
  }

  # Group metrics feed the dashboard's capacity widget.
  metrics_granularity = "1Minute"
  enabled_metrics     = ["GroupDesiredCapacity", "GroupInServiceCapacity", "GroupPendingCapacity", "GroupTotalCapacity"]

  lifecycle { ignore_changes = [desired_capacity] }
}
