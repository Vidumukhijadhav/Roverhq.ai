# Ephemeral CI runners on AWS Spot

**Start here:** `GUIDE.md` (deploy and test, step by step). **Deploy:** `./deploy.sh`, or `PROFILE=test ./deploy.sh` for a cheap t3.micro test fleet (see `DEPLOY.md`). **Diagram:** `docs/architecture.html`. **Demo and tests:** `DEMO.md`, `make test`.

Webhook jobs are authenticated, trust-tiered and HMAC-signed by the API, queued in SQS, and pulled by agents on a fleet of EC2 Spot hosts. Each job runs in its own gVisor-sandboxed container with no credentials. A scaler Lambda sizes the fleet from the queue depth. A namespaced, write-once cache keeps untrusted jobs from poisoning trusted builds. See `ARCHITECTURE.md`.

```text
webhook ─HMAC─▶ API Lambda ─signed job─▶ SQS ◀─pull─ host agent (EC2 Spot, ASG) ─▶ container per job
                  │                       │                    ├── control Lambda (leases, results)
                  └── DynamoDB            └── scaler Lambda    └── cache broker Lambda ─▶ S3
```

## Layout

| Path | What |
|---|---|
| `api/` | Authenticates webhooks, decides trust tier, signs jobs |
| `agent/` | Host agent that pulls jobs and runs one sandboxed container per job |
| `runner/` | The job container image (no agent, no credentials) |
| `scaler/` | Sizes the Spot fleet from the queue depth |
| `control/` | Job leases with fencing, result upload URLs, completion |
| `broker/` | Verifies job signatures and issues namespace-scoped cache URLs |
| `terraform/` | VPC, SQS, Lambdas, Spot Auto Scaling group and launch template, host bootstrap template, IAM, ECR, S3, DynamoDB, alarms and dashboard |
| `deploy.sh`, `destroy.sh`, `Makefile` | One-command deploy (state bucket, Terraform, runner image, smoke test) and teardown; `make test`, `make demo` |
| `deploy/` | `push_image.sh`: builds and pushes an image to ECR |
| `scripts/` | `common.sh` (preflight, profiles), `smoke_test.py`, `load_test.py` (50x spike), `diagnose.sh` (read-only troubleshooting) |
| `client/` | Submit a signed webhook job from the command line |
| `docs/` | Architecture diagram |
| `tests/` | Offline unit tests (also run by CI in `.github/workflows/ci.yml`) |
| `demo/` | Attack demo, local end-to-end on real Docker (`local_e2e.py`), spike/cost simulator, cold-start benchmark |

## Isolation and cache rules

- One container per job, never reused: gVisor, uid 20000, no capabilities, read-only root, no credentials, no route to the metadata service or the VPC.
- Only the host agent talks to AWS. The broker derives cache namespaces from the signed job: trusted jobs use trusted cache; untrusted jobs write only their own scope and may read trusted cache. Writes are write-once.
- Spot: the fleet is Spot-first (one On-Demand base host). A reclaim is recovered: the host drains, another takes the job over, the old lease holder is fenced out.

## Verify

`make test` runs the unit tests and the 20 cache-poisoning attacks; `make e2e` runs a local end-to-end on real Docker; `make demo` adds the 100k sizing model. `scripts/load_test.py` runs a 50x spike against the live stack, and `scripts/diagnose.sh` explains a stalled deploy. `DEMO.md` has the full plan.

## Limits

One stack is bounded by Spot vCPU quota, Lambda concurrency and SQS in-flight limits. 100k concurrent runners means multiple cells; see `ARCHITECTURE.md`.
