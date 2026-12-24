# Deploy guide


## Prerequisites (once)

- AWS CLI v2 signed in to the target account, Terraform >= 1.10, Docker (running), Python 3.
- **Spot vCPU quota** (Service Quotas > EC2 > "All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests"). The default profile uses hosts of 4 to 16 vCPUs, so `MAX_HOSTS=10` needs up to 160 (the test profile uses 2-vCPU t3.micro hosts, so `MAX_HOSTS=3` needs 6). **Request an increase early; it can take hours.** Also check **Lambda concurrent executions** (each job makes about 5 control-plane calls; new accounts can be as low as 10) and the API throttle (`api_rate_limit`).
- IAM permissions to create VPC and EC2 (launch templates, Auto Scaling groups), ECR, Lambda, API Gateway, SQS, DynamoDB, S3, Secrets Manager, SSM (read public parameters), IAM roles and service-linked roles, EventBridge, CloudWatch, SNS and Budgets. An admin role is simplest for a test account.
- **Region and credentials:** `deploy.sh` uses `AWS_REGION` (default `us-east-1`), not your CLI default, and prints the account and region it will use. Check it before approving. Use `aws sso login` or `aws configure`; never paste access keys into chats, tickets or commits, and rotate any key that was exposed.

## Deploy (3 commands)

`deploy.sh` also creates the EC2 Spot service-linked role if your account has never used Spot (it is a no-op otherwise).

```bash
aws configure                           # or: aws sso login
export ALARM_EMAIL=you@example.com      # optional: alarm + budget emails (confirm the SNS subscription)
./deploy.sh                             # add -y to skip the Terraform approval prompt
```

`deploy.sh` does, in order: preflight checks and unit tests, creates the encrypted/versioned Terraform
state bucket, `terraform apply`, builds and pushes the runner image under a content-derived immutable tag
then runs `scripts/smoke_test.py` against the live
stack (unprivileged job, start latency, unsigned request refused, cache-poisoning sequence). It fails
loudly if any step fails. Re-running is safe: unchanged images are not rebuilt.

The first job after a fresh deploy waits for a host to boot (about 2 to 3 minutes: Docker, the pinned
gVisor release, the runner image pull), so the smoke test allows up to 15 minutes. If it times out, see
Troubleshooting.

Optional environment variables (default profile; the test profile is below):

| Variable | Default | Meaning |
|---|---|---|
| `PROFILE` | prod | `test` selects the cheap profile |
| `AWS_REGION` | us-east-1 | Region to deploy to |
| `ALARM_EMAIL` | none | Alarm and budget emails (confirm the SNS subscription) |
| `HOST_INSTANCE_TYPES` | any size matching 4-16 vCPU, 8+ GiB | Comma list; fixes the instance types instead |
| `SLOTS_PER_HOST` | 8 | Slots per host that the **scaler assumes** when it converts demand into a host count. It does not limit a host: each agent computes its real slots from its own CPU and memory. Keep it close to the real value for your instance types, or the fleet is over- or under-sized (the test profile sets 1) |
| `JOB_MEMORY_MB` | 1024 | Memory limit per job container |
| `HOST_DISK_GB` | 100 | Root volume size |
| `MIN_HOSTS` / `MAX_HOSTS` | 1 / 10 | Fleet bounds |
| `ON_DEMAND_BASE_HOSTS` | 1 | Hosts that are never Spot |
| `HEADROOM_PERCENT` / `WARM_SLOTS` | 25 / 4 | Spare capacity kept ahead of demand |
| `USE_SPOT` | true | `false` makes every host On-Demand |
| `JOB_RUNTIME` | runsc | `runc` only for testing; the agent refuses to start without the chosen runtime |
| `MONTHLY_BUDGET_USD` | 200 | Budget alert threshold |

Flags: `-y` skips the Terraform approval prompt, `--skip-smoke` skips the live test.

Cost note: one host runs all the time (`MIN_HOSTS=1`, plus warm slots). To scale to zero between demos
set `MIN_HOSTS=0 WARM_SLOTS=0 ON_DEMAND_BASE_HOSTS=0` (the first job then waits for a host boot; not
exercised live). Run `./destroy.sh` when finished.

The webhook secret is generated and stored in Secrets Manager; nobody has to handle it. To read it:

```bash
aws secretsmanager get-secret-value --secret-id "$(terraform -chdir=terraform output -raw secret_arn)" \
  --query SecretString --output text
```

## Test profile (cheap)

```bash
PROFILE=test ./deploy.sh
```

Uses t3.micro hosts (2 vCPU, 1 GiB, CPU credits pinned to "standard"), one job per host at 512 MB,
a 20 GB disk, at most 3 hosts and a $25 budget alert. Hosts get 2 GB of swap. Any setting can still be
overridden, e.g. `PROFILE=test MAX_HOSTS=5` or `HOST_INSTANCE_TYPES=t3.small,t3a.small`. Use it for
functional testing; for latency and spike numbers deploy the default profile, because a 1 GiB burstable
host starts containers more slowly and runs out of CPU credits under sustained load.

Switching profiles on an existing stack replaces the hosts (instance refresh); jobs in flight are retried.

## Submit a job and run the load test

`deploy.sh` prints the exact submit command. For a spike against the live stack (the first phase warms
the fleet; keep `MAX_HOSTS` and your Spot quota in mind):

```bash
CI_API_URL=... CI_WEBHOOK_SECRET=... CI_BUCKET=... .venv/bin/python scripts/load_test.py --phases warm:2:30,spike:100:20,cool:2:30 --job-seconds 20
```

Each phase is `name:jobs-per-second:seconds`; add `ASG_NAME` if you changed the group name. Results and dashboard guidance are in `DEMO.md`.

## Verify

```bash
make test            # unit tests + the 20 attack checks (no AWS needed)
make e2e             # local end-to-end on real Docker (no AWS needed)
make demo            # attacks + end-to-end + the 100k spike/cost model
```

Live checks and the full test matrix are in `DEMO.md`. CloudWatch dashboard URL is printed by `deploy.sh`.

## Operate

- **Update code:** edit, then `./deploy.sh` (new agent or runner image rolls out through an ASG instance refresh). **Scale:** change `MAX_HOSTS` and redeploy; the scaler does the rest.
- **Look at a host:** `aws ssm start-session --target <instance-id>` then `journalctl -u ci-agent -f` and `/var/log/ci-bootstrap.log` (no SSH, no open ports).
- **Spot interruptions** are handled automatically: the host drains, hands jobs back, another host takes over (attempt + 1). One host is always On-Demand.
- **Host bootstrap is self-checking:** hosts install a pinned gVisor release (`gvisor_release` variable, checksum verified), run a gVisor self-test container, and mark themselves Unhealthy if bootstrap has not succeeded after 5 minutes, so the Auto Scaling group replaces them. Change `gvisor_release` only to a release that still publishes `gvisor.tar.bz2`.
- **Alarms:** p99 start latency over 2 s, queue not draining, DLQ not empty, queue wait over 10 minutes, any Lambda error, monthly budget.

## Troubleshooting

If the smoke test times out or jobs stay queued, run the read-only diagnostic (it prints queue depth,
Auto Scaling group and instance state, the bootstrap and agent logs fetched through SSM, and recent
Lambda errors; it prints no secrets, and credentials must be set in the same terminal):

```bash
./scripts/diagnose.sh
```

| Symptom | Likely cause | Fix |
|---|---|---|
| Queue has messages, no instances | Spot quota or capacity, or no service-linked role | Check Service Quotas; try `HOST_INSTANCE_TYPES` with more types; set `ON_DEMAND_BASE_HOSTS=1` |
| Instance running, no agent | Bootstrap failed (see `/var/log/ci-bootstrap.log` in the diagnose output) | Fix the cause and redeploy; the broken host replaces itself after about 5 minutes |
| `InvalidClientTokenId` or wrong region | Stale or wrong credentials or region | `aws sts get-caller-identity`; set `AWS_REGION` |
| 401 from the API | Wrong webhook secret | Read it with the command above |
| Test profile is slow | t3.micro, 1 GiB, burstable | Expected; use the default profile for numbers |

## Tear down

```bash
./destroy.sh        # asks you to type 'destroy'; -y skips the prompt
```

Hosts drain first, so teardown can take a few minutes (up to about 10 if a host's agent is not running).
This permanently deletes cached artifacts and job results. The Terraform state bucket
(`ci-runners-tfstate-<account>-<region>`) is kept; delete it manually when you no longer need it.
