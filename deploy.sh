#!/usr/bin/env bash
# One-command deploy:  ./deploy.sh [-y] [--skip-smoke]
# Optional env: PROFILE(test|prod) HOST_INSTANCE_TYPES(comma list) JOB_MEMORY_MB SLOTS_PER_HOST HOST_DISK_GB
#               AWS_REGION ALARM_EMAIL MAX_HOSTS MIN_HOSTS HEADROOM_PERCENT WARM_SLOTS JOB_RUNTIME USE_SPOT
#               MONTHLY_BUDGET_USD
set -euo pipefail
# shellcheck source=scripts/common.sh
source "$(dirname "$0")/scripts/common.sh"

AUTO=""; SMOKE=1
for a in "$@"; do case "$a" in -y|--yes) AUTO="-auto-approve";; --skip-smoke) SMOKE=0;; *) die "unknown option $a";; esac; done

say "1/4 Preflight"
preflight
need docker "Docker must be installed and running to build the runner image."
docker info >/dev/null 2>&1 || die "Docker daemon is not running."
echo "account=$ACCOUNT region=$AWS_REGION profile=${PROFILE:-prod}"
# A brand-new account has no EC2 Spot service-linked role; without it the Auto Scaling group cannot launch Spot hosts.
aws iam create-service-linked-role --aws-service-name spot.amazonaws.com >/dev/null 2>&1 || true
python3 -m unittest discover -s "$ROOT/tests" >/dev/null 2>&1 || die "unit tests fail; refusing to deploy"
echo "unit tests pass"

say "2/4 Infrastructure (Terraform)"
ensure_state_bucket
RUNNER_TAG="$(dir_tag runner r)"; tf_vars; tf_init
terraform -chdir="$TF" apply $AUTO "${TF_VAR_ARGS[@]}"

say "3/4 Container images"
"$ROOT/deploy/push_image.sh" runner_ecr_url runner "$RUNNER_TAG"

say "4/4 Live smoke test"
SECRET_ARN="$(terraform -chdir="$TF" output -raw secret_arn)"
export CI_API_URL CI_BUCKET CI_WEBHOOK_SECRET
CI_API_URL="$(terraform -chdir="$TF" output -raw api_url)"
CI_BUCKET="$(terraform -chdir="$TF" output -raw bucket)"
CI_WEBHOOK_SECRET="$(aws secretsmanager get-secret-value --secret-id "$SECRET_ARN" \
  --query SecretString --output text | python3 -c 'import json,sys;print(json.load(sys.stdin)["webhook_secret"])')"
if [[ $SMOKE == 1 ]]; then
  echo "The first job waits for a host to boot (about 2-3 minutes after a fresh deploy)."
  [[ -d "$ROOT/.venv" ]] || python3 -m venv "$ROOT/.venv"
  "$ROOT/.venv/bin/python" -m pip install -q -r "$ROOT/client/requirements.txt"
  "$ROOT/.venv/bin/python" "$ROOT/scripts/smoke_test.py"
else
  echo "skipped (--skip-smoke)"
fi

cat <<MSG

Deployed. 
  API endpoint : $CI_API_URL
  Dashboard    : $(terraform -chdir="$TF" output -raw dashboard_url)
  Webhook key  : aws secretsmanager get-secret-value --secret-id $SECRET_ARN --query SecretString --output text
  Submit a job : CI_API_URL=$CI_API_URL CI_WEBHOOK_SECRET=<key> CI_BUCKET=$CI_BUCKET .venv/bin/python client/submit.py --wait
MSG
