# Deploy guide

## 0. Prerequisites
- Tools: `aws` CLI v2 (admin rights in the target account), `terraform` >= 1.5, `python3`, `openssl`.
  For `--wait` in the client: `pip install boto3`.
- **Quotas** (Service Quotas → EC2, in your region). Check first; new accounts are usually too low:
  - *Running On-Demand Standard instances*: ≥ 96 vCPU (AMI builder `c7i.metal-24xl`).
  - *All Standard Spot Instance Requests*: ≥ 192 vCPU per metal host you want to run concurrently.
- Production: copy `terraform/backend.tf.example` to `terraform/backend.tf` (remote encrypted state).
  Terraform state contains secrets.

```bash
export AWS_REGION=us-east-1
aws sts get-caller-identity
cd /home/vidumukhi/Desktop/rover
python3 -m unittest discover -s tests        # 35 tests, offline
```

## 1. Bake the host AMI (~25-30 min, automated)
```bash
./deploy/bake_ami.sh                         # ends with: AMI READY: ami-xxxxxxxx
```
On failure the builder instance is left running; the script prints how to read its console log.
Terminate it afterwards.

## 2. Deploy the infrastructure (~5 min)
```bash
cd terraform
export CI_WEBHOOK_SECRET=$(openssl rand -hex 32)    # store this in your password manager
terraform init
terraform apply \
  -var ami_id=ami-xxxxxxxx \
  -var webhook_secret="$CI_WEBHOOK_SECRET" \
  -var alarm_email=you@example.com \
  -var max_units=384                         # small cap for staging; raise later
export CI_API_URL=$(terraform output -raw api_url)
export CI_BUCKET=$(terraform output -raw bucket)
```
Confirm the SNS subscription email. Open `terraform output dashboard_url`.

## 3. Smoke test (first metal host boots in ~5-10 min)
```bash
python3 ../client/submit.py --wait
```
Expect JSON with `"exit": 0` and `cold_start_ms` < 2000; the log shows user `runner` and `IMDS-blocked`.
Debug a host: `aws ssm start-session --target <instance-id>`, then `tail -f /var/log/ci-agent.log`
(also in CloudWatch Logs group `/ci/agent`).

## 4. Security checks (must pass)
```bash
# Trust tier is decided server-side
python3 ../client/submit.py --ref refs/heads/main              # -> tier: trusted
python3 ../client/submit.py --ref refs/heads/main --fork       # -> tier: untrusted
# Nobody but the API can enqueue (expect AccessDenied)
aws sqs send-message --queue-url "$(terraform output -raw queue_url)" --message-body '{}'
# Nobody but the broker can write the cache (expect AccessDenied)
echo x | aws s3 cp - "s3://$CI_BUCKET/cache/acme/demo/trusted/evil.tar"
```

## 5. Cache-poisoning test (must print `good`)
```bash
S="python3 ../client/submit.py --cache-key k1 --cache-path .cache --wait"
$S --ref refs/heads/main --script 'mkdir -p .cache; echo good > .cache/x'
$S --ref refs/heads/evil --pr 7 --fork --script 'mkdir -p .cache; echo evil > .cache/x'
$S --ref refs/heads/main --script 'cat .cache/x'
```

## 6. Spike and Spot tests
```bash
python3 ../client/submit.py -n 500 --script 'sleep 30'
```
Watch the dashboard: queue depth rises, desired capacity follows within a minute, hosts join in minutes.
Spot: AWS FIS → action `aws:ec2:send-spot-instance-interruptions` targeting `ci-host` instances.
Jobs on that host must reappear in the queue and finish elsewhere; the DLQ must stay empty.

## 7. Rolling an update
Change code or the guest image → re-run `deploy/bake_ami.sh` → `terraform apply -var ami_id=<new>`.
The ASG instance refresh replaces hosts 50% at a time; draining hosts requeue their jobs.

## Tear down
```bash
terraform destroy -var ami_id=x -var webhook_secret="$CI_WEBHOOK_SECRET"
# Bucket must be empty, or apply once with -var force_destroy_bucket=true first.
aws ec2 deregister-image --image-id ami-xxxxxxxx        # then delete its EBS snapshot
aws s3 rb "s3://ci-bake-$(aws sts get-caller-identity --query Account --output text)-$AWS_REGION" --force
```
