# CI jobs on AWS Fargate

Webhook jobs are authenticated and signed by the API, queued in SQS, and dispatched as one Fargate task per job. Each task runs a job as an unprivileged `runner`, uses a narrowly scoped task role to call the cache broker and runner-control Lambda, and is destroyed after that job. The task reaper requeues tasks that stop before reporting completion.

```text
webhook ─HMAC─▶ API Lambda ─signed job─▶ SQS ─▶ dispatcher Lambda ─▶ one Fargate task/job
                  │                                         │
                  └── DynamoDB delivery guard                ├── runner-control Lambda
                                                            ├── cache broker Lambda ─▶ S3
ECS task-stop event ─▶ reaper Lambda ────────────────────────┘
```

## Layout

| Path | What |
|---|---|
| `api/` | Authenticates webhooks, decides trust tier, signs jobs |
| `dispatch/` | Verifies queued jobs and launches bounded Fargate tasks |
| `worker/` | One-job task agent and its container image |
| `control/` | Verifies task ownership, issues result upload URLs, records completion |
| `reaper/` | Retries signed jobs when a task stops before completion |
| `broker/` | Verifies job signatures and issues namespace-scoped cache URLs |
| `terraform/` | Queue, Lambdas, Fargate, IAM, ECR, S3, DynamoDB, alarms and dashboard |
| `deploy/push_worker.sh` | Builds and pushes the worker image to ECR |
| `tests/` | Offline unit tests |

## Isolation and cache rules

- Each job runs in its own non-privileged Fargate task; no EC2 host AMI or nested Firecracker setup is required.
- The worker task role can invoke only the runner-control and cache-broker Lambdas. It has no direct S3, SQS, DynamoDB, or EC2 permissions. The job subprocess runs as `runner` with AWS environment credentials filtered out.
- The broker derives cache namespaces from the signed job: trusted jobs use trusted cache; untrusted jobs write only to their own scope and may read trusted cache.
- Cache paths are resolved relative to the job working directory (`/home/runner/work`).
- Fargate uses a separate service quota from EC2. The default configuration is eight concurrent 2-vCPU tasks (16 Fargate vCPUs); lower `max_parallel_jobs` if the account's Fargate quota is lower.

## Operational tradeoffs

- Fargate task startup replaces local Firecracker snapshot restore; the previous under-2-second cold-start target and Spot fleet design no longer apply.
- Tasks need outbound access to package registries and AWS APIs. The worker security group has no inbound rules.
- The AWS account must have sufficient Fargate On-Demand vCPU quota. See `DEPLOY.md` before applying.
- This project still requires staging validation and load/security testing before production use.
