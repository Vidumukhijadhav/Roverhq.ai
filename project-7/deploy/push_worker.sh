#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REGION="${AWS_REGION:-us-east-1}"
if ! REPOSITORY="$(terraform -chdir="$ROOT/terraform" output -raw worker_ecr_url)"; then
  echo "No worker ECR URL is available. Apply the Terraform stack first (see DEPLOY.md)." >&2
  exit 1
fi
if [[ -z "$REPOSITORY" ]]; then
  echo "The active Terraform workspace has no outputs. Apply the stack from $ROOT/terraform first." >&2
  exit 1
fi
REGISTRY="${REPOSITORY%%/*}"

if [[ "$REGISTRY" != *.dkr.ecr.*.amazonaws.com ]]; then
  echo "Expected a private Amazon ECR repository URL; got: $REPOSITORY" >&2
  exit 1
fi

if ! grep -Eq '^FROM public\.ecr\.aws/docker/library/python:' "$ROOT/worker/Dockerfile"; then
  echo "Worker Dockerfile must use the Python base image from Amazon ECR Public." >&2
  exit 1
fi

DOCKER_CONFIG="$(mktemp -d)"
export DOCKER_CONFIG
trap 'rm -rf "$DOCKER_CONFIG"' EXIT

echo "Logging in to Amazon ECR: $REGISTRY"
aws ecr get-login-password --region "$REGION" \
  | docker login --username AWS --password-stdin "$REGISTRY"
echo "Building worker image from $ROOT/worker"
docker build --platform linux/amd64 -t "$REPOSITORY:latest" "$ROOT/worker"
echo "Pushing worker image to Amazon ECR"
docker push "$REPOSITORY:latest"
