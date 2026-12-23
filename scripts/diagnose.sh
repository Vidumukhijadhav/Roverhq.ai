#!/usr/bin/env bash
# Collects everything needed to see why jobs are not running. Read-only: changes nothing.
#   ./scripts/diagnose.sh 2>&1 | tee /tmp/ci-diagnose.txt
# Contains no secrets (no keys, no webhook secret), but does include instance IDs and log lines.
set -uo pipefail
export AWS_REGION="${AWS_REGION:-us-east-1}" AWS_DEFAULT_REGION="${AWS_REGION:-us-east-1}"
ASG=ci-runner-hosts
hr() { printf '\n===== %s =====\n' "$*"; }

hr "identity / region"
aws sts get-caller-identity --query Account --output text; echo "region=$AWS_REGION"

hr "queue"
Q=$(aws sqs get-queue-url --queue-name ci-jobs --query QueueUrl --output text)
D=$(aws sqs get-queue-url --queue-name ci-jobs-dlq --query QueueUrl --output text)
aws sqs get-queue-attributes --queue-url "$Q" --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible --query Attributes
aws sqs get-queue-attributes --queue-url "$D" --attribute-names ApproximateNumberOfMessages --query Attributes

hr "auto scaling group"
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names $ASG \
  --query 'AutoScalingGroups[0].[DesiredCapacity,MinSize,MaxSize]' --output text
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names $ASG \
  --query 'AutoScalingGroups[0].Instances[].[InstanceId,InstanceType,LifecycleState,HealthStatus]' --output text
hr "scaling activities (latest 6)"
aws autoscaling describe-scaling-activities --auto-scaling-group-name $ASG --max-items 6 \
  --query 'Activities[].[StartTime,StatusCode,StatusMessage,Description]' --output text

IDS=$(aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names $ASG \
  --query 'AutoScalingGroups[0].Instances[?LifecycleState==`InService`].InstanceId' --output text)
for ID in $IDS; do
  hr "host $ID: SSM registration"
  aws ssm describe-instance-information --filters "Key=InstanceIds,Values=$ID" \
    --query 'InstanceInformationList[].[PingStatus,AgentVersion]' --output text
  hr "host $ID: logs via SSM"
  CMD=$(aws ssm send-command --instance-ids "$ID" --document-name AWS-RunShellScript --parameters \
    'commands=["tail -n 60 /var/log/ci-bootstrap.log 2>&1","echo ---- agent","journalctl -u ci-agent -n 60 --no-pager 2>&1","echo ---- docker","systemctl is-active docker ci-agent 2>&1","docker info -f {{.Runtimes}} 2>&1","/usr/local/bin/runsc --version 2>&1 | head -1","docker images 2>&1 | head -5","echo ---- cloud-init","tail -n 30 /var/log/cloud-init-output.log 2>&1"]' \
    --query Command.CommandId --output text 2>&1)
  if [[ "$CMD" =~ ^[0-9a-f-]{36}$ ]]; then
    sleep 8
    aws ssm get-command-invocation --command-id "$CMD" --instance-id "$ID" \
      --query '[Status,StandardOutputContent,StandardErrorContent]' --output text
  else
    echo "SSM not available ($CMD); falling back to the serial console:"
    aws ec2 get-console-output --instance-id "$ID" --latest --output text --query Output 2>&1 | tail -n 60
  fi
done

hr "scaler (last 10 min)"
aws logs tail /aws/lambda/ci-runner-scaler --since 10m 2>&1 | tail -n 15
hr "control lambda (last 30 min)"
aws logs tail /aws/lambda/ci-runner-control --since 30m 2>&1 | tail -n 25
hr "broker lambda (last 30 min)"
aws logs tail /aws/lambda/ci-cache-broker --since 30m 2>&1 | tail -n 10
hr "api lambda (last 30 min)"
aws logs tail /aws/lambda/ci-api --since 30m 2>&1 | tail -n 10
