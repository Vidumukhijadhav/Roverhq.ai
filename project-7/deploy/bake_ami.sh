#!/usr/bin/env bash
# Builds the host AMI end to end: launches one metal instance, runs host/build_assets.sh via user-data,
# waits for it to finish, snapshots an AMI, terminates the builder. Prints the AMI id.
# Needs: aws cli configured, On-Demand Standard vCPU quota >= 96 (c7i.metal-24xl).
set -euo pipefail
export AWS_DEFAULT_REGION="${AWS_REGION:-us-east-1}"
TYPE="${BAKE_TYPE:-c7i.metal-24xl}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
ACCT=$(aws sts get-caller-identity --query Account --output text)
B="ci-bake-$ACCT-$AWS_DEFAULT_REGION"

if ! aws s3api head-bucket --bucket "$B" 2>/dev/null; then
  if [ "$AWS_DEFAULT_REGION" = us-east-1 ]; then aws s3api create-bucket --bucket "$B" >/dev/null
  else aws s3api create-bucket --bucket "$B" --create-bucket-configuration LocationConstraint="$AWS_DEFAULT_REGION" >/dev/null; fi
  aws s3api put-public-access-block --bucket "$B" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
fi

COPYFILE_DISABLE=1 tar -C "$REPO" --exclude=terraform --exclude=.git --exclude=.terraform -czf /tmp/ci-repo.tgz .
aws s3 cp /tmp/ci-repo.tgz "s3://$B/ci-repo.tgz" --only-show-errors
URL=$(aws s3 presign "s3://$B/ci-repo.tgz" --expires-in 3600)

UD=$(mktemp)
cat > "$UD" <<EOF
#!/bin/bash
exec > >(tee /var/log/bake.log) 2>&1
mkdir -p /root/repo && cd /root/repo && curl -fsSL "$URL" | tar xz
if bash host/build_assets.sh; then echo BAKE_DONE > /dev/console; else echo BAKE_FAILED > /dev/console; fi
EOF

BASE=$(aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64 \
  --query Parameter.Value --output text)
IID=$(aws ec2 run-instances --image-id "$BASE" --instance-type "$TYPE" --user-data "file://$UD" \
  --block-device-mappings '[{"DeviceName":"/dev/xvda","Ebs":{"VolumeSize":200,"VolumeType":"gp3","DeleteOnTermination":true}}]' \
  --metadata-options HttpTokens=required \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=ci-ami-builder}]' \
  --query 'Instances[0].InstanceId' --output text)
echo "builder instance: $IID (metal boot takes ~8-10 min, build ~10 min)"

for i in $(seq 1 240); do
  OUT=$(aws ec2 get-console-output --instance-id "$IID" --latest --output text 2>/dev/null || true)
  if echo "$OUT" | grep -q BAKE_DONE; then break; fi
  if echo "$OUT" | grep -q BAKE_FAILED; then
    echo "BUILD FAILED. Instance $IID left running; inspect with: aws ec2 get-console-output --instance-id $IID --latest"
    exit 1
  fi
  sleep 15
done
echo "$OUT" | grep -q BAKE_DONE || { echo "timed out; instance $IID left running"; exit 1; }

AMI=$(aws ec2 create-image --instance-id "$IID" --name "ci-host-$(date +%Y%m%d-%H%M%S)" --query ImageId --output text)
echo "creating AMI $AMI ..."
aws ec2 wait image-available --image-ids "$AMI"
aws ec2 terminate-instances --instance-ids "$IID" >/dev/null
echo "AMI READY: $AMI"
