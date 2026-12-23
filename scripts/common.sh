#!/usr/bin/env bash
# Shared helpers for deploy.sh / destroy.sh. Sourced, not executed.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TF="$ROOT/terraform"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_DEFAULT_REGION="$AWS_REGION"

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "'$1' is required but not installed. $2"; }

preflight() {
  need aws "https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html"
  need terraform "https://developer.hashicorp.com/terraform/install (>= 1.10)"
  need python3 "install Python 3.9+"
  ACCOUNT="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" \
    || die "AWS credentials are missing or invalid. Run 'aws configure' or 'aws sso login'."
  STATE_BUCKET="ci-runners-tfstate-${ACCOUNT}-${AWS_REGION}"
}

# Terraform variables come from environment variables so nothing sensitive is typed on a command line.
# PROFILE=test: smallest, cheapest fleet for trying things out (t3.micro hosts, one job per host).
# Any variable set explicitly still wins, e.g.  PROFILE=test MAX_HOSTS=5 ./deploy.sh
apply_profile() {
  case "${PROFILE:-prod}" in
    test)
      : "${HOST_INSTANCE_TYPES:=t3.micro}" "${JOB_MEMORY_MB:=512}" "${SLOTS_PER_HOST:=1}"
      : "${HOST_DISK_GB:=20}" "${MAX_HOSTS:=3}" "${WARM_SLOTS:=1}" "${HEADROOM_PERCENT:=0}" "${MONTHLY_BUDGET_USD:=25}" ;;
    prod) ;;
    *) die "unknown PROFILE '$PROFILE' (use test or prod)" ;;
  esac
}

tf_vars() {
  apply_profile
  local types="[]"
  if [[ -n "${HOST_INSTANCE_TYPES:-}" ]]; then   # comma-separated -> HCL list
    types="[\"${HOST_INSTANCE_TYPES//,/\",\"}\"]"
  fi
  TF_VAR_ARGS=(-var "region=$AWS_REGION" -var "use_spot=${USE_SPOT:-true}"
               -var "alarm_email=${ALARM_EMAIL:-}"
               -var "monthly_budget_usd=${MONTHLY_BUDGET_USD:-200}"
               -var "min_hosts=${MIN_HOSTS:-1}" -var "max_hosts=${MAX_HOSTS:-10}"
               -var "on_demand_base_hosts=${ON_DEMAND_BASE_HOSTS:-1}"
               -var "host_instance_types=$types"
               -var "host_disk_gb=${HOST_DISK_GB:-100}"
               -var "job_memory_mb=${JOB_MEMORY_MB:-1024}"
               -var "assumed_slots_per_host=${SLOTS_PER_HOST:-8}"
               -var "job_runtime=${JOB_RUNTIME:-runsc}"
               -var "headroom_percent=${HEADROOM_PERCENT:-25}" -var "warm_slots=${WARM_SLOTS:-4}"
               -var "runner_image_tag=${RUNNER_TAG:-unset}")
}

# Content-derived tag: identical code => identical tag => no needless rebuilds (ECR tags are immutable).
dir_tag() {  # dir_tag <dir> <prefix>
  local sum
  if command -v sha256sum >/dev/null 2>&1; then sum="sha256sum"; else sum="shasum -a 256"; fi
  # shellcheck disable=SC2086
  # The target platform is part of the hash: an image built for another CPU (e.g. arm64 on an M-series Mac)
  # must never be mistaken for the current one, because ECR tags are immutable and are not rebuilt.
  echo "$2-$(cd "$ROOT/$1" && { find . -type f -print0 | sort -z | xargs -0 $sum; echo "platform=linux/amd64"; } | $sum | cut -c1-12)"
}

ensure_state_bucket() {
  if aws s3api head-bucket --bucket "$STATE_BUCKET" 2>/dev/null; then return; fi
  say "Creating encrypted, versioned Terraform state bucket $STATE_BUCKET"
  if [[ "$AWS_REGION" == "us-east-1" ]]; then
    aws s3api create-bucket --bucket "$STATE_BUCKET" >/dev/null
  else
    aws s3api create-bucket --bucket "$STATE_BUCKET" \
      --create-bucket-configuration "LocationConstraint=$AWS_REGION" >/dev/null
  fi
  aws s3api put-bucket-versioning --bucket "$STATE_BUCKET" --versioning-configuration Status=Enabled
  aws s3api put-bucket-encryption --bucket "$STATE_BUCKET" --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
  aws s3api put-public-access-block --bucket "$STATE_BUCKET" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
}

tf_init() {
  terraform -chdir="$TF" init -input=false -reconfigure \
    -backend-config="bucket=$STATE_BUCKET" -backend-config="key=ci-runners/terraform.tfstate" \
    -backend-config="region=$AWS_REGION" -backend-config="encrypt=true" \
    -backend-config="use_lockfile=true" >/dev/null
}
