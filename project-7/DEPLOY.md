# Deploy guide

## 0. Prerequisites
- `aws` CLI v2 configured for the target account, Terraform >= 1.5, Docker, Python 3, and OpenSSL.
- Request a **Fargate On-Demand vCPU** quota of at least 16 in the target region. Each worker task uses 2 vCPUs and `max_parallel_jobs` defaults to 8. This is a Fargate quota, not an EC2 quota.
- The default VPC must have public subnets with internet access; worker tasks receive public IPs to pull images and reach job package registries.
- For `--wait` in the client: Python's `venv` module and `client/requirements.txt`. On Debian/Ubuntu, install the matching `python3-venv` package if venv creation reports that `ensurepip` is unavailable.
- Production: copy `terraform/backend.tf.example` to `terraform/backend.tf` (remote encrypted state). Terraform state contains secrets.

Run the offline tests from the project directory:

```bash
cd /path/to/rover/project-7
python3 -m unittest discover -s tests -v
```
z

## 1. Create the infrastructure

```bash
export AWS_REGION=us-east-1
aws sts get-caller-identity
cd terraform
export CI_WEBHOOK_SECRET=$(openssl rand -hex 32)    # store this in your password manager
terraform init
terraform apply \
  -var webhook_secret="$CI_WEBHOOK_SECRET" \
  -var alarm_email=you@example.com \
  -var max_parallel_jobs=8
```

This creates the queue, Lambdas, Fargate task definition, and ECR repository. It does not launch worker tasks until jobs are submitted.

## 2. Build and publish the worker image

```bash
cd ..
./push_worker.sh
```

The script uses the ECR repository created by Terraform and pushes the worker image tagged `latest`.
The Python base image is pulled from Amazon ECR Public, avoiding Docker Hub authentication.

## 3. Smoke test

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r client/requirements.txt
cd terraform
export CI_API_URL=$(terraform output -raw api_url)
export CI_BUCKET=$(terraform output -raw bucket)
cd ..
.venv/bin/python client/submit.py --wait
```

The job runs in a one-job Fargate task. Worker and job output is available in CloudWatch Logs group `/ecs/ci-worker`.

## 4. Security checks

```bash
# Trust tier is decided server-side
python3 client/submit.py --ref refs/heads/main              # -> tier: trusted
python3 client/submit.py --ref refs/heads/main --fork       # -> tier: untrusted
# Only the API can submit jobs; the task reaper can only requeue previously signed jobs.
aws sqs send-message --queue-url "$(cd terraform && terraform output -raw queue_url)" --message-body '{}'
# Nobody but the broker can write the cache (expect AccessDenied)
echo x | aws s3 cp - "s3://$CI_BUCKET/cache/acme/demo/trusted/evil.tar"
```

## 5. Cache-poisoning test (must print `good`)

```bash
S=".venv/bin/python client/submit.py --cache-key k1 --cache-path .cache --wait"
$S --ref refs/heads/main --script 'mkdir -p .cache; echo good > .cache/x'
$S --ref refs/heads/evil --pr 7 --fork --script 'mkdir -p .cache; echo evil > .cache/x'
$S --ref refs/heads/main --script 'cat .cache/x'
```

## 6. Capacity and updates

`max_parallel_jobs` is capped at 8, so the Fargate workers use no more than 16 vCPUs. Lower it to reduce concurrency. When all slots are occupied, messages remain queued and are retried as tasks finish.

To update the worker, run `./deploy/push_worker.sh` again. To update Terraform-managed resources, run `terraform apply` from `terraform/`.

## Tear down

```bash
cd terraform
terraform apply \
  -target=aws_s3_bucket.cache \
  -var webhook_secret="$CI_WEBHOOK_SECRET" \
  -var force_destroy_bucket=true
terraform destroy \
  -var webhook_secret="$CI_WEBHOOK_SECRET" \
  -var force_destroy_bucket=true
```

Review the targeted apply plan before confirming; it should only update the cache bucket's `force_destroy` setting. The destroy plan should then show `force_destroy = true`. This permanently deletes objects in the cache/results bucket. Omit the flag if you need to preserve those objects; Terraform will leave the non-empty bucket behind.

The standalone AMI-bake bucket created by earlier versions is not managed by this Terraform stack. Remove it separately if you no longer need it.
