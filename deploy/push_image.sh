#!/usr/bin/env bash
# Build and push an image under an immutable tag.   deploy/push_image.sh <terraform-output> <dir> <tag>
#   e.g.  deploy/push_image.sh runner_ecr_url runner r-1a2b3c4d5e6f
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REGION="${AWS_REGION:-us-east-1}"
OUTPUT="${1:?terraform output name}" DIR="${2:?build directory}" TAG="${3:?tag}"
REPOSITORY="$(terraform -chdir="$ROOT/terraform" output -raw "$OUTPUT")" \
  || { echo "No '$OUTPUT' output. Apply the Terraform stack first (./deploy.sh)." >&2; exit 1; }
REGISTRY="${REPOSITORY%%/*}"
[[ "$REGISTRY" == *.dkr.ecr.*.amazonaws.com ]] || { echo "Unexpected repository URL: $REPOSITORY" >&2; exit 1; }
grep -Eq '^FROM public\.ecr\.aws/' "$ROOT/$DIR/Dockerfile" || { echo "$DIR/Dockerfile must use a base image from Amazon ECR Public (no Docker Hub limits)." >&2; exit 1; }

if aws ecr describe-images --region "$REGION" --repository-name "${REPOSITORY#*/}" \
     --image-ids "imageTag=$TAG" >/dev/null 2>&1; then
  echo "Image $DIR:$TAG already in ECR; nothing to build."
  exit 0
fi

DOCKER_CONFIG="$(mktemp -d)"; export DOCKER_CONFIG
trap 'rm -rf "$DOCKER_CONFIG"' EXIT
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY"
# The hosts are x86_64. Build for that explicitly (an Apple-silicon Mac builds arm64 by default) and refuse
# to push anything else: an arm64 image fails on the hosts with "exec format error".
# --provenance=false keeps the push a single plain image instead of a multi-manifest index.
docker build --platform linux/amd64 --provenance=false --load -t "$REPOSITORY:$TAG" "$ROOT/$DIR" \
  || docker build --platform linux/amd64 -t "$REPOSITORY:$TAG" "$ROOT/$DIR"
ARCH="$(docker image inspect --format '{{.Architecture}}' "$REPOSITORY:$TAG")"
[[ "$ARCH" == "amd64" ]] || { echo "Built image is $ARCH, expected amd64. Not pushing." >&2; exit 1; }
echo "Built $DIR:$TAG for $ARCH"
docker push "$REPOSITORY:$TAG"
