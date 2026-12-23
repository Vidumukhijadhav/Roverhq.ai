#!/usr/bin/env bash
# Tear everything down (irreversibly deletes cached artifacts and job results).  ./destroy.sh [-y]
set -euo pipefail
# shellcheck source=scripts/common.sh
source "$(dirname "$0")/scripts/common.sh"
preflight; tf_vars; tf_init
if [[ "${1:-}" != "-y" ]]; then
  read -r -p "Destroy ALL CI runner infrastructure in $AWS_REGION (account $ACCOUNT)? Type 'destroy': " ans
  [[ "$ans" == "destroy" ]] || die "aborted"
fi
say "Allowing the cache bucket to be emptied, then destroying"
terraform -chdir="$TF" apply -auto-approve -target=aws_s3_bucket.cache "${TF_VAR_ARGS[@]}" -var force_destroy_bucket=true
terraform -chdir="$TF" destroy -auto-approve "${TF_VAR_ARGS[@]}" -var force_destroy_bucket=true
echo "Done. The Terraform state bucket $STATE_BUCKET was kept; delete it manually if no longer needed."
