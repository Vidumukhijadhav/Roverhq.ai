# Roverhq.ai: Ephemeral, Sandboxed CI Runners on AWS Spot

A walkthrough of the whole codebase: what it is, why each piece exists, how a job flows through it, and how to prove it works. Diagrams are Mermaid, so they render in GitHub and in the VS Code Markdown preview.

Other docs in this repo go deeper on one topic each: `GUIDE.md` (deploy and test), `DEPLOY.md` (settings), `DEMO.md` (presenting), `ARCHITECTURE.md` (design notes), `docs/architecture.html` (diagram).

---

## Table of contents

1. [The 30-second pitch](#1-the-30-second-pitch)
2. [The problem and the requirements](#2-the-problem-and-the-requirements)
3. [Architecture diagram](#3-architecture-diagram), including [the end-to-end flow, step by step](#33-end-to-end-flow-step-by-step-follow-the-arrows-in-31)
4. [Life of one job (sequence diagram)](#4-life-of-one-job)
5. [Repo map](#5-repo-map)
6. [Component deep dive](#6-component-deep-dive)
7. [Security model](#7-security-model)
8. [Failure handling](#8-failure-handling)
9. [Scaling and cost](#9-scaling-and-cost)
10. [Infrastructure (Terraform)](#10-infrastructure-terraform)
11. [How to test that it works](#11-how-to-test-that-it-works)
12. [Design decisions (why this, not that)](#12-design-decisions-why-this-not-that)
13. [Limits and honest caveats](#13-limits-and-honest-caveats)
14. [Interview Q&A cheat sheet](#14-interview-qa-cheat-sheet)
15. [Suggested demo script](#15-suggested-demo-script)

---

## 1. The 30-second pitch

This is a **CI runner platform**, like the machinery behind GitHub Actions. A webhook arrives ("build this commit"). The platform runs the build script in a **fresh, locked-down container** and returns the exit code and logs.

Three things make it interesting:

- **Fast start.** A job starts in about 0.1 to 0.5 s, not 10 to 30 s, because hosts are already running with the image present. Each job is just `docker run`.
- **Cheap at 50x spikes.** The hosts are EC2 Spot instances (about 65% cheaper than On-Demand). A scaler Lambda sizes the fleet straight from the queue depth.
- **Safe with untrusted code.** Fork PRs run arbitrary code. Each job runs in gVisor with no credentials and no network path to AWS internals. The cache cannot be poisoned: untrusted jobs can never write anything a trusted build will read.

In one sentence: **a pull-based fleet of Spot hosts drains an SQS queue, runs one gVisor container per job, and is controlled by a small set of Lambdas that hold all the secrets and the trust decisions.**

---

## 2. The problem and the requirements

| Requirement | How the design meets it |
|---|---|
| Jobs start in under 2 s | Hosts are already up with the runner image pulled. A job is only a container start. Warm slots keep free capacity ahead of demand. |
| Survive a 50x spike | The scaler jumps straight to the needed host count and does not step up gradually. Warm slots absorb the first seconds while new hosts boot. |
| Tight budget | Spot hosts, slot overcommit (2 jobs per vCPU), gradual scale-in, no NAT gateway. |
| Run untrusted code safely | gVisor sandbox, no credentials in the job, a blocked metadata service, signed jobs, namespaced write-once cache. |
| No central bottleneck | There is no scheduler. SQS hands out work and hosts pull from it. |
| Survive hosts dying | Leases, heartbeats, fencing and SQS redelivery. See [section 8](#8-failure-handling). |

---

## 3. Architecture diagram

### 3.1 Components

```mermaid
flowchart LR
    GH["Webhook sender<br/>(GitHub / client/submit.py)"]

    subgraph CP["Control plane (Lambdas, hold ALL secrets)"]
        API["API Lambda<br/>auth + trust tier + sign job"]
        CTRL["Control Lambda<br/>leases, fencing, results"]
        BRK["Cache Broker Lambda<br/>namespaced presigned URLs"]
        SCL["Scaler Lambda<br/>sizes the fleet"]
    end

    APIGW["API Gateway<br/>POST /jobs (throttled)"]
    SQS[("SQS ci-jobs<br/>+ DLQ")]
    DDB[("DynamoDB ci-jobs<br/>leases + replay guard")]
    S3[("S3 bucket<br/>cache/ results/ agent/")]
    SM[("Secrets Manager<br/>webhook_secret, job_key")]
    ECR[("ECR<br/>runner image")]
    CW["CloudWatch<br/>metrics, alarms, dashboard"]

    subgraph FLEET["EC2 Spot fleet (Auto Scaling Group)"]
        direction TB
        subgraph H["Host (Amazon Linux 2023)"]
            AG["host_agent.py<br/>(root, systemd)"]
            C1["Job container<br/>gVisor, uid 20000, no creds"]
            C2["Job container"]
            AG --> C1
            AG --> C2
        end
    end

    GH -- "HMAC-signed JSON" --> APIGW --> API
    API --> SM
    API -- "conditional put: delivery_id" --> DDB
    API -- "signed envelope" --> SQS
    AG -- "long-poll receive" --> SQS
    AG -- "claim / heartbeat / finish" --> CTRL
    CTRL --> DDB
    CTRL --> SM
    AG -- "get / put cache URL" --> BRK
    BRK --> SM
    AG -- "presigned PUT/GET only" --> S3
    CTRL -- "presigned result URLs" --> S3
    SCL -- "read depth" --> SQS
    SCL -- "set desired capacity" --> FLEET
    SCL --> CW
    AG --> CW
    ECR -- "image pulled at boot" --> H
```

Reading rules:

- **Only the agent (root on the host) talks to AWS.** The job container is a sealed box.
- **The host has no direct S3 cache access.** It gets presigned URLs from the broker, and only for keys the signed job allows.
- **Only the control plane holds `job_key`.** A compromised host cannot forge or upgrade a job.

### 3.2 Network and trust boundaries

```text
                        INTERNET
                           |
                    API Gateway (throttled)
                           |
  ┌────────────────────────┼───────────────────── TRUST ZONE A: control plane ─┐
  │  API Lambda  Control Lambda  Broker Lambda  Scaler Lambda  Secrets Manager │
  │  (the only code that knows job_key / webhook_secret)                       │
  └────────────────────────┬───────────────────────────────────────────────────┘
                           │ signed jobs (SQS), IAM-authenticated Lambda invokes
  ┌────────────────────────┼───────────────── TRUST ZONE B: EC2 host (root) ───┐
  │  host_agent.py  — has an IAM role: SQS receive, invoke control+broker,     │
  │                   PutMetricData, lifecycle calls. NO S3 cache access.      │
  │                                                                            │
  │   ┌──────────────── TRUST ZONE C: job container ────────────────────────┐  │
  │   │ gVisor, uid 20000, caps dropped, read-only root, no env creds,       │  │
  │   │ iptables blocks 169.254.0.0/16 and the VPC CIDR. Internet allowed.   │  │
  │   └──────────────────────────────────────────────────────────────────────┘  │
  └────────────────────────────────────────────────────────────────────────────┘
```

Each zone trusts the one outside it less. Zone C is assumed fully hostile.

### 3.3 End-to-end flow, step by step (follow the arrows in 3.1)

The diagram shows the milestones in order. The numbered list under it (steps 1 to 28, grouped into Phases 0 to 6) gives the detail for each milestone and names which component from 3.1 is active.

```mermaid
flowchart TD
    P0["0. DEPLOY: deploy.sh runs Terraform, pushes the image to ECR, starts min_hosts"]
    P1["1. SUBMIT: sender signs the body and POSTs to API Gateway"]
    P2["2. API Lambda: verify, tier, sign, dedupe, enqueue, reply 202"]
    P3["3. SQS holds the job. Scaler Lambda sees the queue depth"]
    P4{"4. Free slots on existing hosts?"}
    P5["5a. Yes: an agent long-polling SQS receives it at once"]
    P6["5b. No: scaler raises the ASG desired count; new Spot hosts boot 1 to 3 min; warm slots cover the gap"]
    P7["6. Agent claims a lease via Control Lambda (DynamoDB conditional write)"]
    P8["7. Agent restores cache via Broker + S3 (SHA-256 checked)"]
    P9["8. Agent runs ONE gVisor container; heartbeats every 30 s"]
    P10["9. Agent saves cache (write-once), uploads result + log via presigned URLs"]
    P11["10. Agent calls finish (fenced), deletes the SQS message, removes the container"]
    P12["11. Sender reads results/id.json and .log from S3"]
    P13["12. Queue empties: scaler scales in about 10% per minute; hosts drain first"]

    P0 --> P1 --> P2 --> P3 --> P4
    P4 -- yes --> P5 --> P7
    P4 -- no --> P6 --> P5
    P7 --> P8 --> P9 --> P10 --> P11 --> P12 --> P13
```

**Phase 0: one-time setup (before any job exists)**

1. You run `./deploy.sh`. It checks credentials, runs the unit tests (and refuses to continue if they fail), creates the Terraform state bucket, and runs `terraform apply`.
2. Terraform builds everything in the 3.1 diagram: VPC, SQS and DLQ, DynamoDB, the S3 bucket, Secrets Manager (it generates `webhook_secret` and `job_key`), the four Lambdas, API Gateway, ECR, and the Auto Scaling group with at least `min_hosts` hosts. The scaler is scheduled by EventBridge every minute.
3. `deploy.sh` builds the runner image for amd64 and pushes it to ECR with a content-hash tag.
4. Each new EC2 host runs its bootstrap script: install Docker, install and checksum-verify gVisor, set iptables rules, pull the image, prove gVisor works, download `host_agent.py` from S3, and start it as a systemd service. The agent now long-polls SQS.
5. `deploy.sh` runs the smoke test. The system is now idle and waiting.

**Phase 1: a job arrives**

6. A sender (GitHub, or `client/submit.py`) builds the JSON body: tenant, repo, ref, `is_fork`, script, timeout, `ts`, `delivery_id`, optional cache. It signs the raw body with HMAC-SHA256 and sends `POST /jobs` with the `x-signature` header.
7. **API Gateway** throttles the request and passes it to the **API Lambda**.
8. The API Lambda checks, in this order: body size, HMAC signature (else 401), timestamp within ±5 minutes (else 401), then field validation (else 400).
9. It decides the trust tier from `is_fork` and the built ref, ignoring any `tier` the caller sent, and picks the cache scope.
10. It signs the job with `job_key`, writes `delivery#<id>` to DynamoDB with a conditional put (a repeat gets 409), and sends `{job, sig}` to SQS.
11. It replies **202** with `job_id` and `tier`. The sender's request is now finished. The rest is asynchronous.

**Phase 2: capacity (running in parallel, independent of any one job)**

12. Every ~10 s the **Scaler Lambda** reads the queue's visible and in-flight counts and computes `ceil((demand × (1 + headroom) + warm_slots) / slots_per_host)`.
13. If more hosts are needed it sets the ASG desired capacity to that number immediately. New Spot hosts then boot (Phase 0, step 4). If fewer are needed it scales in slowly. See Phase 6.
14. While new hosts boot, the already-running hosts and their warm slots serve the first jobs. This is why the start stays fast during a spike.

**Phase 3: a host picks up the job**

15. An agent with `free = total_slots − busy > 0` receives up to `min(free, 10)` messages from SQS. SQS hides each message for 120 s.
16. For each message the agent starts a thread. It parses the envelope and calls the **Control Lambda** with `claim_pull`.
17. The Control Lambda verifies the signature (a forged job is rejected permanently) and tries to take the lease in DynamoDB. The result is `claimed`, `busy` (another live agent owns it, so the message goes back for 30 s) or `done` (already finished, so the message is deleted).

**Phase 4: running it**

18. The agent starts a heartbeat thread. Every 30 s it extends the DynamoDB lease and the SQS visibility. If the Control Lambda answers `lost`, the agent kills the job.
19. The agent creates a private work directory and writes `job.sh` and a sanitized env file (no `AWS_*`).
20. **Cache restore** (only if the job asked for one): the agent calls the **Broker**, which derives the allowed keys from the signed job. The agent downloads the tar from S3 with a presigned URL, verifies the SHA-256, and extracts it as uid 20000.
21. The agent runs `docker run` with the hardened profile: gVisor, uid 20000, no capabilities, read-only root, CPU/memory/PID limits. This takes about 0.1 to 0.5 s. The submit-to-running latency is recorded as a metric.
22. The agent tails the logs (capped at 8 MB), enforces the timeout (exit 124) and the disk limit (exit 125), and waits for the exit code.

**Phase 5: finishing**

23. If the exit code is 0, the agent tars the cache paths and asks the Broker for a write-once upload URL. A second write to the same key is rejected with 412, which is fine.
24. The agent asks the Control Lambda for result URLs (only the current lease owner gets them) and uploads `results/<job_id>.json` and `results/<job_id>.log` to S3.
25. The agent calls `finish`. The Control Lambda marks the job `done` only if this agent still owns the lease. The agent then deletes the SQS message and removes the container and the work directory.
26. The sender polls S3 for `results/<job_id>.json` and `.log`. That is what `submit.py --wait` does.

**Phase 6: winding down**

27. As the backlog empties, the scaler lowers the desired count by at most 10% per minute.
28. The ASG picks a host to terminate. The lifecycle hook holds it in `Terminating:Wait`. The agent sees `Terminated` in IMDS, stops pulling, finishes its running jobs, then completes the lifecycle action, and only then does the host go away. A Spot reclaim notice follows the same path with a 90 s deadline (see [section 8](#8-failure-handling)).

**The same flow if something breaks**

- Host dies at step 22: heartbeats stop, the lease expires (≤120 s), SQS redelivers, another agent repeats steps 15 to 26. The dead host is fenced at step 25.
- The job crashes the agent every time: after 5 deliveries it moves to the DLQ and an alarm fires.

---

## 4. Life of one job

```mermaid
sequenceDiagram
    autonumber
    participant U as Webhook sender
    participant API as API Lambda
    participant DDB as DynamoDB
    participant Q as SQS
    participant A as Host agent
    participant CT as Control Lambda
    participant BR as Cache Broker
    participant D as Docker + gVisor
    participant S3 as S3

    U->>API: POST /jobs body + x-signature (HMAC)
    API->>API: verify HMAC, ts within ±5 min, validate fields
    API->>API: decide tier server-side (trusted only if not fork AND ref is protected)
    API->>API: sign job with job_key
    API->>DDB: put delivery#id if not exists (replay guard)
    API->>Q: send {job, sig}
    API-->>U: 202 {job_id, tier}

    A->>Q: long-poll receive (visibility 120 s)
    A->>CT: claim_pull (envelope)
    CT->>CT: verify signature
    CT->>DDB: conditional put/update: take the lease
    CT-->>A: claimed (or busy / done)
    loop every 30 s while running
        A->>CT: heartbeat (extends lease)
        A->>Q: change visibility (extend)
    end
    A->>BR: get (envelope)
    BR-->>A: presigned GET (namespace derived from signed job)
    A->>S3: download tar, verify SHA-256, extract as uid 20000
    A->>D: docker run (hardened profile)
    D-->>A: logs + exit code
    A->>BR: put (sha256, size)
    BR-->>A: presigned PUT with If-None-Match: *
    A->>S3: upload cache (write-once)
    A->>CT: result_urls
    CT-->>A: presigned PUTs for result.json and log
    A->>S3: upload result + log
    A->>CT: finish (must still be the lease owner)
    CT->>DDB: status = done
    A->>Q: delete message
```

Step by step:

1. **Webhook in.** The sender signs the raw body with HMAC-SHA256 using the shared `webhook_secret`. The API Lambda recomputes it and uses `hmac.compare_digest`, which is constant-time. A mismatch returns 401.
2. **Replay protection.** The body must have a `ts` within ±300 s and a unique `delivery_id`. The ID is stored in DynamoDB with a conditional put. A repeat returns 409.
3. **Trust tier.** The API sets it, never the caller. The job is `trusted` only if `is_fork is False` **and** `ref` is in `PROTECTED_BRANCHES` (default `main`). Anything else is `untrusted`. The `scope` (`trusted`, `pr-<n>` or `ref-<hash>`) names the job's private cache area.
4. **Sign and enqueue.** The job is serialised canonically (sorted keys) and signed with `job_key`. The queue message is `{job, sig}`. Fields are regex-validated so no path traversal or injection reaches later stages.
5. **Pull.** An agent with a free slot long-polls SQS. It gets up to 10 messages, never more than its free slots.
6. **Claim.** The agent calls the control Lambda. That Lambda verifies the signature and writes a DynamoDB lease with a conditional write, so only one agent can own the job.
7. **Heartbeat.** Every 30 s the agent extends the lease (120 s) and the SQS visibility timeout.
8. **Cache restore.** On the host, outside the container, the agent asks the broker for a URL, downloads the tar, **verifies the SHA-256**, and extracts it as uid 20000.
9. **Run.** One container with the [hardened profile](#71-the-job-sandbox). It has a timeout, a log cap (8 MB), and a disk cap (10 GB, checked every 10 s).
10. **Save cache.** Only on exit 0. The broker returns a URL that carries `If-None-Match: *`, so S3 rejects an overwrite with HTTP 412. That is fine.
11. **Report.** The agent uploads `results/<id>.json` and `.log` through presigned URLs, calls `finish`, and deletes the SQS message. `finish` is rejected if the agent no longer owns the lease.
12. **Cleanup.** The container and the work directory are removed. Containers are never reused.

---

## 5. Repo map

| Path | What it is | Read it for |
|---|---|---|
| [api/lambda_function.py](api/lambda_function.py) | Webhook ingestion (149 lines) | HMAC auth, replay guard, trust-tier decision, job signing |
| [control/lambda_function.py](control/lambda_function.py) | Lease and state manager (189 lines) | `claim_pull`, `heartbeat`, `release`, `result_urls`, `finish`, fencing |
| [broker/lambda_function.py](broker/lambda_function.py) | Cache URL broker (98 lines) | `keys_for()` namespace rules, write-once presigned URLs |
| [scaler/lambda_function.py](scaler/lambda_function.py) | Fleet sizing (73 lines) | `wanted_hosts()` formula, `next_capacity()` scale-out/in rule |
| [agent/host_agent.py](agent/host_agent.py) | The host daemon (562 lines) | Main loop, sandbox flags, drain, Spot handling, cache, results |
| [runner/Dockerfile](runner/Dockerfile) | Job image | Minimal Python image, uid 20000, no agent, no AWS SDK |
| [terraform/](terraform/) | All infrastructure | VPC, SQS, DDB, S3, Lambdas, ASG, IAM, alarms |
| [terraform/templates/host_user_data.sh.tpl](terraform/templates/host_user_data.sh.tpl) | Host bootstrap | Docker, gVisor, iptables, image pull, systemd unit |
| [deploy.sh](deploy.sh), [destroy.sh](destroy.sh), [scripts/common.sh](scripts/common.sh) | One-command deploy and teardown | Preflight, profiles, state bucket, image tags |
| [deploy/push_image.sh](deploy/push_image.sh) | Build and push the runner image | Immutable content-hash tags, amd64 check |
| [client/submit.py](client/submit.py) | CLI that submits signed jobs | How a webhook is signed |
| [scripts/](scripts/) | `smoke_test.py`, `load_test.py`, `diagnose.sh` | Live-stack verification |
| [tests/](tests/) | 59 offline unit tests | Behaviour of agent, API, broker, control, scaler |
| [demo/](demo/) | `poison_demo.py`, `local_e2e.py`, `spike_sim.py`, `fakes.py`, `coldstart_bench.sh` | Attack demo, local end-to-end on Docker, cost model |
| [.github/workflows/ci.yml](.github/workflows/ci.yml) | CI for this repo | Tests, attack suite, e2e, shellcheck, terraform fmt/validate |

---

## 6. Component deep dive

### 6.1 API Lambda: the front door

File: [api/lambda_function.py](api/lambda_function.py)

- **Auth:** HMAC-SHA256 over the raw body, compared in constant time.
- **Replay guard:** `ts` within ±5 minutes plus a unique `delivery_id`. The ID goes into DynamoDB with `attribute_not_exists(pk)` and a 1 h TTL.
- **Trust tier:** `trusted = (is_fork is False) and (ref in PROTECTED)`. The default for `is_fork` is `True`, so a missing field fails closed. The `ref` is the ref of the code **being built**, not the PR base. This closes the "fork PR claims it targets main" attack.
- **Validation:** `tenant`, `repo`, `pr` and the cache key must match `^[A-Za-z0-9._-]{1,128}$`. Cache paths forbid `..` and a leading `/`. The script is capped at 256 KB, env vars at 64, and timeout is clamped to `MAX_TIMEOUT`.
- **Output:** the signed envelope `{"job": "<canonical json>", "sig": "<hmac>"}`. The job carries `exp` (a 6 h TTL), after which every component refuses it.
- **Only this role may send to SQS.** The queue policy denies `SendMessage` from every other principal.

### 6.2 SQS: the only distributor

- Main queue `ci-jobs`: visibility 180 s, long-poll 10 s, retention 24 h, encrypted.
- Dead-letter queue after **5 receives** (`maxReceiveCount = 5`), with an alarm on a non-empty DLQ.
- A message **stays in flight while a job runs.** If the host dies, the visibility timeout lapses and the message reappears for another host. This is why no separate dispatcher is needed.

### 6.3 Host agent: the heart of the system

File: [agent/host_agent.py](agent/host_agent.py)

| Concern | Implementation |
|---|---|
| Slots | `compute_slots`: `min(ncpu × overcommit / job_cpus, mem × 0.9 / job_mem)`. For example 8 vCPU × 2 ÷ 1 = 16 slots, memory permitting. |
| Main loop | `run()`: if `free > 0`, receive up to `min(free, 10)` messages and start one thread per job. |
| Per-job handler | `handle()` → `claim_pull` → heartbeat thread → `_execute()`. |
| Sandbox | `docker_run_argv()`. Every flag is pinned by unit tests so it cannot silently weaken. |
| Env hygiene | `build_job_env()` strips `AWS_*` and `CONTAINER_*` names and rejects malformed keys and values. |
| Cache | `_restore_cache` / `_save_cache` run on the host after dropping to uid 20000 (`os.setuid`) before `tar`. |
| Supervision | `_supervise()` tails logs, enforces the timeout (exit 124), caps output, caps disk (exit 125), and kills the container if the lease is lost or the host is preempted. |
| Fail-safe | `ensure_ready()` refuses to start if the `runsc` runtime is missing. It never falls back to plain `runc` for untrusted code. |
| Metrics | Raw samples are bucketed into CloudWatch `Values/Counts` so percentiles like p99 `JobStartLatency` still work. |
| Spot/scale-in | `_monitor()` polls IMDSv2 every 5 s. See [section 8](#8-failure-handling). |

Error classification: Lambda errors of type `ValueError`, `PermissionError`, `KeyError`, `TypeError` or `JSONDecodeError` are **permanent**, so the message is discarded. Anything else is transient, so the message is left to be redelivered.

### 6.4 Control Lambda: leases and fencing

File: [control/lambda_function.py](control/lambda_function.py)

Every call re-verifies the job signature first. The state lives in one DynamoDB item, `pk = job#<id>`.

| Op | Behaviour |
|---|---|
| `claim_pull` | Conditional `PutItem`. If the item exists and is `done`, return `done`. Otherwise try a conditional update that succeeds only if the lease is expired, absent, or already ours. If not, return `busy`. |
| `heartbeat` | Extends `lease_until` only if `owner == me AND status == running AND attempt matches`. Otherwise return `lost`, and the agent kills the container. |
| `release` | Sets `lease_until = 0` so a graceful drain hands the job over at once. |
| `result_urls` | Presigned S3 PUT URLs (15 min) for `results/<id>.json` and `.log`, only for the current owner. |
| `finish` | Conditional update to `done` only if the caller still owns the lease. A zombie host gets `PermissionError`. |

**Fencing in plain words:** if host A freezes, its lease expires, and host B takes the job, then A wakes up and tries to report. A is rejected because `owner_task_arn` is now B. Two hosts can never both write the result.

### 6.5 Cache broker: preventing cache poisoning

File: [broker/lambda_function.py](broker/lambda_function.py)

The namespace is derived from fields **inside the signed job**. The caller never supplies a path.

| Job tier | Reads (in order) | Writes |
|---|---|---|
| trusted | `cache/<tenant>/<repo>/trusted/<key>.tar` | the same path |
| untrusted | `.../untrusted/<scope>/<key>.tar`, then `.../trusted/<key>.tar` (read-only) | `.../untrusted/<scope>/<key>.tar` |

Defences stacked on top of each other:

1. **Signed namespace.** A fork cannot name the trusted path.
2. **Write-once** (`If-None-Match: *`). An entry cannot be replaced.
3. **S3 bucket policy** denies `PutObject` and `DeleteObject` on `cache/*` to everything except the broker role.
4. **SHA-256** is stored as object metadata and verified by the agent on restore.
5. **Size cap** (512 MB) and a 15-minute URL TTL.
6. **Tenant isolation.** The tenant is part of the key, so another tenant cannot see it.

### 6.6 Scaler Lambda: why not ASG target tracking?

File: [scaler/lambda_function.py](scaler/lambda_function.py)

ASG target tracking reads 1-minute CloudWatch data and needs several datapoints, so it takes minutes to react. A 50x spike needs a reaction in seconds. So an EventBridge rule runs this Lambda every minute. Each run loops 5 times, 10 s apart, which gives about 10 s resolution. The Lambda reads the queue directly.

```text
demand      = visible + in_flight
hosts_wanted = ceil( (demand × (1 + headroom) + warm_slots) / slots_per_host )
               clamped to [min_hosts, max_hosts]
```

- **Scale out:** set the desired count to the full target at once.
- **Scale in:** at most 10% per minute (minimum 1), and only on the last loop iteration. This avoids flapping.
- **Safe scale-in:** the ASG lifecycle hook parks a terminating host, and the agent finishes its jobs first.
- `headroom_percent` (default 25) and `warm_slots` (default 4) are **the cost/latency dial**. More means faster starts and a higher bill.

Worked example with the defaults, 8 slots per host: 200 waiting plus 100 running gives `ceil((300 × 1.25 + 4) / 8)` = `ceil(47.4)` = **48 hosts**, capped by `max_hosts`.

### 6.7 Host bootstrap

File: [terraform/templates/host_user_data.sh.tpl](terraform/templates/host_user_data.sh.tpl)

Order: swap on small hosts → install Docker → install a **pinned gVisor release verified by SHA-512** → write `daemon.json` with the `runsc` runtime → iptables guard rails → pull the runner image from ECR (retrying, because the image may be pushed just after the stack is created) → **prove gVisor works** (`dmesg` shows gVisor's kernel) → fetch the agent from S3 → start it as a systemd service.

If bootstrap fails, a trap waits 5 minutes (time to inspect via SSM), then calls `set-instance-health Unhealthy` so the ASG replaces the host. A broken host never sits idle looking healthy. There is no SSH. Use SSM Session Manager.

### 6.8 Runner image

File: [runner/Dockerfile](runner/Dockerfile). A slim Python 3.12 image with `bash curl git tar build-essential`, a user with uid 20000, and nothing else. It has no agent, no AWS SDK and no credentials. The image tag is a hash of the directory contents, so identical code produces an identical tag and no needless rebuilds.

---

## 7. Security model

### 7.1 The job sandbox

From `docker_run_argv()` in the agent:

| Flag | Purpose |
|---|---|
| `--runtime runsc` | gVisor: a user-space kernel sits between job code and the host kernel. A kernel exploit has to break gVisor first. |
| `--user 20000:20000` | Non-root. |
| `--cap-drop ALL` | No Linux capabilities. |
| `--security-opt no-new-privileges` | setuid binaries cannot escalate. |
| `--read-only` + size-limited `tmpfs` | Immutable root, with bounded scratch space. |
| `--memory`, `--memory-swap`, `--cpus`, `--pids-limit 1024` | Resource limits, with no swap. This stops fork bombs and memory hogs. |
| no Docker socket mount | Cannot control the host Docker. |
| no AWS env vars | The agent drops `AWS_*` names. The container has no role either. |

### 7.2 Network guard rails

Three layers, any one of which would be enough against the metadata service:

1. **IMDSv2 required with hop limit 1**, so a packet from a container (one extra hop) cannot get credentials.
2. **iptables `DOCKER-USER`** drops `169.254.0.0/16` and the whole VPC CIDR. It allows DNS to the VPC resolver only.
3. **No inbound security-group rules**, and `INPUT` from `docker0` is dropped for new connections.

Internet egress stays open on purpose, because builds need package registries.

### 7.3 Identity and secrets

- `webhook_secret` authenticates callers. `job_key` authenticates jobs. Both are generated by Terraform into Secrets Manager, and only the API, control and broker Lambdas can read them.
- The **host IAM role is narrow**: SQS receive/delete, invoke exactly two Lambdas, read `agent/*` from S3, ECR pull, scoped `PutMetricData`, and lifecycle calls for its own ASG. It has no cache access and no secrets.
- Even a full host compromise cannot forge a job, because the host never sees `job_key`. It cannot read another job's cache, because URLs are derived from signed jobs.

### 7.4 Threat table

| Attack | Stopped by |
|---|---|
| Forge a webhook | HMAC, constant-time compare |
| Replay an old webhook | Timestamp window and unique `delivery_id` |
| Fork PR claims to be `main` | Tier is decided server-side from `is_fork` and the built ref |
| Caller sends `"tier":"trusted"` | The field is ignored |
| Tamper with a job in flight | Job HMAC fails in control and broker |
| Use an old job later | `exp` check |
| Fork poisons the trusted cache | Separate namespaces, bucket policy, write-once |
| Overwrite an existing cache entry | `If-None-Match: *` returns 412 |
| Tampered cache blob | SHA-256 verified on restore |
| Path traversal in cache key or paths | Regex validation at the API and again in the agent |
| Steal EC2 role credentials | IMDS hop limit 1, iptables, no creds in env |
| Container escape via the kernel | gVisor |
| Two hosts finishing one job | Lease plus fencing |
| Cross-tenant cache read | Tenant is part of the key |

---

## 8. Failure handling

```mermaid
flowchart TD
    S["Spot reclaim notice<br/>(IMDS spot/instance-action, 2 min warning)"] --> M["agent _monitor() sees it within 5 s"]
    M --> D["begin_drain('spot', deadline = now + 90 s)"]
    D --> STOP["stop pulling new messages"]
    STOP --> W{"jobs finish<br/>before deadline?"}
    W -- yes --> OK["finish normally, then exit"]
    W -- no --> P["preempt: kill container,<br/>stop heartbeat, control.release,<br/>set SQS visibility 0"]
    P --> R["another host receives the message<br/>claim_pull succeeds (lease released)"]
    R --> F["old host is fenced: its finish() would be rejected"]
```

| Event | What happens |
|---|---|
| **Spot reclaim, graceful** | The drain above. Jobs that cannot finish in 90 s are handed back instantly, not after the lease expires. |
| **Host crash or hard kill** | Heartbeats stop. The lease lapses in at most 120 s and the SQS visibility times out. Another agent claims it. |
| **Scale-in** | The ASG lifecycle hook holds the instance in `Terminating:Wait`. The agent drains, sends lifecycle heartbeats every 2 min, then completes the action. |
| **Lease lost** (network partition) | `heartbeat` returns `lost`, so the agent kills the container and stops. The zombie cannot write results. |
| **Poison job** (always crashes) | After 5 deliveries it goes to the DLQ, and an alarm fires. |
| **Malformed message** | Discarded and deleted, not retried forever. |
| **Job exceeds timeout** | Killed, exit 124, and the result is still reported. |
| **Job fills the disk** | Killed, exit 125. |
| **Cache failure** | Logged, and the job continues without cache. The cache is never a hard dependency. |
| **Host bootstrap fails** | The host marks itself Unhealthy after 5 min and the ASG replaces it. |
| **gVisor missing** | The agent refuses to start. It never runs untrusted code on plain runc. |

---

## 9. Scaling and cost

- **Why it starts in under 2 s:** the expensive work (EC2 boot, Docker install, image pull) happens once per host, in advance. A job only pays for `docker run`. Local measurement on real Docker: p50 about 140 ms and p95 about 160 to 370 ms from submit to running (varies by run; plain runc locally, not gVisor).
- **Why warm slots matter:** a brand-new host takes 1 to 3 minutes to boot, so the first seconds of a spike are served by capacity that already exists. The pool size is the dial: roughly `spike arrival rate × host boot time`. `demo/spike_sim.py` models this.
- **Cost levers:**
  - Spot hosts, about 0.35x the On-Demand price in the model. One On-Demand base host keeps a floor of capacity.
  - Slot overcommit (`cpu_overcommit = 2`), because CI jobs are often waiting on I/O.
  - Slow scale-in.
  - Public subnets with no NAT gateway, plus a free S3 gateway endpoint.
  - S3 lifecycle rules: cache 14 days, results 30 days. DynamoDB TTLs. A monthly AWS Budget alert.
- **Spot resilience:** many instance types (attribute-based selection, 4 to 16 vCPU), `price-capacity-optimized` allocation, and capacity rebalancing so hosts are replaced when AWS signals elevated risk.

---

## 10. Infrastructure (Terraform)

| File | Contents |
|---|---|
| `main.tf` | Secrets (random keys), SQS + DLQ + sender-only policy, DynamoDB (TTL, PITR), S3 (encrypted, public access blocked, TLS only, lifecycle, broker-only-writes policy) |
| `network.tf` | Dedicated VPC, 3 public subnets, IGW, S3 gateway endpoint, locked default SG |
| `api.tf` | HTTP API Gateway, `POST /jobs`, throttling, access logs |
| `lambdas.tf`, `control.tf` | API, broker and control Lambdas, least-privilege IAM, log groups |
| `ec2_fleet.tf` | ECR, agent upload to S3, host IAM role, launch template (IMDSv2, encrypted gp3), mixed-instances Spot ASG, drain lifecycle hook, scaler Lambda + EventBridge schedule |
| `monitoring.tf` | SNS alerts; alarms for DLQ, queue age, Lambda errors, start latency, fleet-at-max; dashboard; budget |
| `variables.tf` | All knobs (`max_hosts`, `warm_slots`, `headroom_percent`, `job_runtime`, ...) |

State is remote in an S3 bucket with locking. `deploy.sh` creates that bucket (versioned and encrypted). Terraform 1.10 or newer is needed.

Profiles: `./deploy.sh` is the default fleet (4 to 16 vCPU hosts, up to 10). `PROFILE=test ./deploy.sh` is a cheap fleet of up to 3 `t3.micro` hosts with one job per host.

---

## 11. How to test that it works

There are four levels, from free and instant to real AWS. Always start at level 1.

```mermaid
flowchart LR
    L1["Level 1<br/>Unit tests<br/>make test<br/>(no Docker, no AWS)"] --> L2["Level 2<br/>Local end-to-end<br/>make e2e<br/>(real Docker, fake AWS)"]
    L2 --> L3["Level 3<br/>Live smoke test<br/>./deploy.sh<br/>(real AWS)"]
    L3 --> L4["Level 4<br/>Load and chaos<br/>load_test.py, kill hosts,<br/>Spot interruption"]
```

### Level 1: offline, about 2 seconds, no setup

```bash
make test
# = python3 -m unittest discover -s tests  &&  python3 demo/poison_demo.py | tail -1
```

Expected, and verified on this repo:

- `Ran 59 tests ... OK`. The tests cover the agent (sandbox flags pinned, slots, drain, preemption, fencing), the API (tiering, replay, validation), the broker (namespaces), the control Lambda (leases) and the scaler (formula).
- `20/20 checks passed` from the attack demo. It runs the **real** API and broker code against an in-memory S3 and tries 20 attacks: forged tiers, fork cache poisoning, overwrite, tampered and expired jobs, cross-tenant reads, path traversal, unsigned and replayed webhooks.

### Level 2: local end-to-end with real containers

```bash
make e2e        # needs Docker running; the first run pulls a ~50 MB image
```

The **real** API, broker, control and agent code runs against **real Docker**, with SQS, DynamoDB and S3 faked in `demo/fakes.py`. The fakes honour SQS visibility timeouts and DynamoDB conditional writes. It demonstrates warm start latency, a burst drained by limited slots, the sandbox seen from inside a job, cache poisoning through real containers, and **Spot interruption recovery with lease takeover and fencing**.

`make demo` runs all of that plus `demo/spike_sim.py`, the 100k-runner sizing and cost model. That one is a **model, not a measurement**.

### Level 3: deploy and smoke test on AWS

```bash
export AWS_REGION=us-east-1          # plus credentials; check with `aws sts get-caller-identity`
PROFILE=test ./deploy.sh             # cheap t3.micro fleet; omit PROFILE for the default fleet
```

`deploy.sh` runs, in order: preflight → unit tests (refuses to deploy if they fail) → Terraform apply → build and push the amd64 runner image → `scripts/smoke_test.py`. Success prints `ALL CHECKS PASSED`. The first job waits 2 to 3 minutes for a host to boot.

Manual checks (after setting `CI_API_URL`, `CI_BUCKET`, `CI_WEBHOOK_SECRET` as in `GUIDE.md` section 3, with `alias sub='.venv/bin/python client/submit.py --wait'`):

| # | What it proves | Command | Pass if |
|---|---|---|---|
| 1 | The whole path works | `sub` | exit 0, a gVisor kernel in the log, `uid=20000`, `IMDS-blocked` |
| 2 | The sandbox | `sub --script 'id; grep Cap /proc/1/status; touch /x \|\| echo read-only-root; env \| grep -i aws \|\| echo no-aws-creds; curl -m3 http://169.254.169.254/ \|\| echo metadata-blocked'` | non-root, zero caps, read-only root, no AWS vars, metadata blocked |
| 3 | Failures are reported | `sub --script 'exit 7'` | result shows exit 7 |
| 4 | Timeouts are enforced | `sub --timeout 10 --script 'sleep 60'` | killed after about 10 s |
| 5 | Bad requests refused | `curl -s -o /dev/null -w '%{http_code}\n' -X POST "$CI_API_URL" -d '{}'` | 401 |
| 6 | Trust tiering | `sub --fork --pr 5` and `sub --ref refs/heads/main` | fork is untrusted, main is trusted |
| 7 | Security, latency, cache poisoning on live infra | `.venv/bin/python scripts/smoke_test.py` | ALL CHECKS PASSED |

`scripts/smoke_test.py` also runs 5 sequential jobs to measure warm start latency, and the live cache-poison sequence: trusted writes good, a fork PR writes evil, and the trusted build still restores the good copy.

### Level 4: load and chaos

```bash
# small first: costs money in proportion to rate x duration
.venv/bin/python scripts/load_test.py --phases "warm:1:10,spike:10:10" --job-seconds 20
# 50x step: --phases "baseline:2:30,spike:100:20,baseline:2:30"  (needs quota and MAX_HOSTS)
```

- Open the CloudWatch dashboard that `deploy.sh` prints. You should see **QueueVisible rise, HostsDesired jump in one step, HostsInService follow, and the backlog drain**.
- **Host crash:** run `sub --script 'sleep 90' &`, then `aws ec2 terminate-instances --instance-ids <id>`. Another host finishes the job within about 2 minutes.
- **Spot interruption:** use AWS Fault Injection Service, action `aws:ec2:send-spot-instance-interruptions`, on hosts named `ci-runner-host`. Jobs complete and the DLQ stays empty.
- **Cold start benchmark:** `demo/coldstart_bench.sh`.
- **Troubleshooting:** `./scripts/diagnose.sh` is read-only and prints no secrets.
- **Teardown:** `./destroy.sh` (type `destroy`).

### What "working fine" means

| Check | Healthy signal |
|---|---|
| Correctness | Smoke test passes, and exit codes and logs match what the script did |
| Latency | p50 `JobStartLatency` well under 2 s once a host is warm |
| Security | Sandbox probes all blocked, 20/20 attacks blocked |
| Elasticity | Hosts scale out in a single step and the backlog drains |
| Resilience | Killing a host or sending a Spot notice loses no jobs and the DLQ stays at 0 |
| Cost | Mostly Spot, scale-in follows the load down, the budget alarm is quiet |

### CI for this repo

[.github/workflows/ci.yml](.github/workflows/ci.yml) runs on every push: unit tests, the attack suite, the Docker end-to-end, `py_compile`, shellcheck, `terraform fmt -check` and `terraform validate`.

### What is and is not proven without AWS

Proven offline: the logic of every component, the sandbox flags, the cache rules, lease takeover and fencing (real Docker), and the Terraform and shell syntax. **Not proven until the live tests pass on a real account:** gVisor on a real host, real boot time, the scaler against real SQS and ASG, real Spot interruption, and behaviour at quota limits. Be upfront about this in an interview.

---

## 12. Design decisions (why this, not that)

| Decision | Alternative | Why this one |
|---|---|---|
| **Pull-based hosts + SQS** | A scheduler that launches a task per job | There is no scheduler to bottleneck or to be a single point of failure. SQS already gives redelivery and a DLQ. |
| **Long-lived hosts running containers** | Fargate or Lambda per job | A container start is about 0.3 s. Fargate needs 10 to 30 s, and Lambda has a 15-minute limit, no Docker and a worse fit for arbitrary builds. Spot EC2 is also cheapest per vCPU. |
| **EC2 Spot** | On-Demand | About 65% cheaper. CI jobs are retryable, so interruptions are tolerable. |
| **gVisor** | Plain Docker (runc), Firecracker | Plain runc shares the host kernel, which is too risky for fork code. Firecracker is stronger but needs metal or nested virtualisation. gVisor runs on ordinary instances, and the agent interface would not change if Firecracker replaced it. |
| **Custom scaler Lambda** | ASG target tracking | Target tracking reacts in minutes. The scaler reads the queue every ~10 s and scales out in one jump. |
| **Leases in DynamoDB with conditional writes** | Trusting SQS visibility alone | Visibility timeouts alone allow duplicate execution. Conditional writes with fencing give an exactly-one-owner guarantee on results. |
| **Signed job envelope** | Trusting the queue message | The host is in a lower trust zone. Only the control plane can mint or alter a job, so tier and namespace cannot be spoofed. |
| **Cache broker with presigned URLs** | Giving hosts S3 access | A compromised host cannot read or write arbitrary cache keys. |
| **Write-once, namespaced cache** | Last-writer-wins | A fork cannot overwrite what main will later trust. |
| **No NAT, public subnets without inbound** | NAT gateway | A NAT is about $32/month plus data charges per AZ. Hosts need no inbound access, and iptables blocks the VPC from jobs. |
| **Bootstrap self-heal** | Assuming the user data works | A broken host would otherwise sit healthy and idle, which hides capacity loss. |
| **Terraform + one-command deploy** | Console clicking | Repeatable, reviewable, destroyable. |
| **Agent fetched from S3 at boot** | Baking an AMI | Simpler to start with. Baking an AMI is the known next step to cut boot time. |

---

## 13. Limits and honest caveats

- **One stack has ceilings:** Spot vCPU quota, Lambda concurrency (each job makes about 5 control/broker calls), the API Gateway throttle (`api_rate_limit`), and SQS in-flight messages (about 120k). **100k concurrent runners means multiple "cells"**, which are copies of this stack, with each tenant assigned a cell and given that cell's webhook URL at onboarding (no request-time router), plus quota increases.
- **A fresh host takes 1 to 3 minutes to boot.** Warm slots hide that. A baked AMI would remove most of it.
- A **trusted** job that runs malicious code (a compromised `main`) can still poison the trusted cache, so protect the branch.
- **Internet egress is open** by design. Put a proxy in front if data exfiltration matters.
- The scaler Lambda runs on a 1-minute schedule and loops internally. If that Lambda stops, scale-out stops, so there is an alarm on Lambda errors.
- The deployed behaviour on real AWS is unproven until you run the live tests ([section 11](#what-is-and-is-not-proven-without-aws)).

---

## 14. Interview Q&A cheat sheet

**Q: Walk me through what happens when a webhook arrives.**
A: See [section 4](#4-life-of-one-job). API Lambda authenticates and tiers it, signs it, puts it on SQS. An agent pulls it, claims a DynamoDB lease via the control Lambda, restores the cache through the broker, runs one gVisor container, uploads results, finishes, and deletes the message.

**Q: How do you get sub-2-second starts?**
A: Hosts and the image are already there, so a job is only `docker run`, at 0.1 to 0.5 s. The scaler keeps warm slots ahead of demand.

**Q: How do you handle a 50x spike?**
A: The scaler reads SQS directly every ~10 s and jumps the ASG to the computed size in one step. Warm slots serve the first seconds while hosts boot. Many instance types spread the Spot risk.

**Q: What if a Spot instance is reclaimed mid-job?**
A: The agent sees the 2-minute notice, stops pulling, drains for up to 90 s, then kills and releases whatever is left and sets SQS visibility to 0. Another host claims it immediately. A hard crash gets the same outcome via lease expiry. The old owner is fenced.

**Q: What is fencing and why do you need it?**
A: A paused or partitioned host can wake up after another host took over its job. Every state-changing call checks the caller still owns the lease via a conditional write, so only the current owner can write results.

**Q: How do you stop a malicious fork PR from attacking you?**
A: Defence in depth. gVisor sandbox, non-root, caps dropped, read-only root, no credentials, metadata blocked three ways. The job is signed, so the fork cannot change its tier. The cache is namespaced and write-once, so it cannot poison trusted builds.

**Q: Who decides if a job is trusted?**
A: Only the API Lambda, from `is_fork` and the ref of the code being built. The caller's `tier` field is ignored. The decision is baked into the signed job and every later stage derives its behaviour from the signature.

**Q: What if the host is fully compromised?**
A: It still cannot mint jobs (no `job_key`), cannot read or write arbitrary cache keys (no S3 cache access, only presigned URLs for its own job's namespaces), and has a narrow IAM role. The blast radius is that host's own in-flight jobs.

**Q: Why not just use ASG scaling policies?**
A: Too slow. They work on 1-minute metrics with multiple datapoints. A queue-aware Lambda reacts in about 10 s.

**Q: Why DynamoDB for leases rather than relying on SQS?**
A: SQS is at-least-once, so duplicates and late deliveries happen. Conditional writes give a single linearisable owner, and that is what makes result writes safe.

**Q: How is it tested?**
A: Four levels: 59 unit tests, a 20-attack poisoning suite, a local end-to-end with real Docker and in-memory AWS, then live smoke, load and chaos tests. CI runs the first three on every push. The live tests need an AWS account.

**Q: What would you do next?**
A: Bake an AMI to cut host boot time, add a tenant-to-cell directory and cell module for 100k scale, add an egress proxy, consider Firecracker for stronger isolation, and add per-tenant quotas and fair queueing.

---

## 15. Suggested demo script

About 10 minutes, with no AWS account needed up to step 4.

1. **Show the diagram** ([section 3.1](#31-components)). Explain the three trust zones in one minute.
2. `make test`. Point out `20/20 checks passed` and name two attacks (fork poisoning, forged tier).
3. `make e2e`. Show the latency numbers, the sandbox output from inside a job, and the Spot-interruption recovery.
4. `python3 demo/spike_sim.py`. Show the warm-pool vs cost trade-off, and say plainly that it is a model.
5. **Walk the code in this order**, about 1 minute each: `api/` (tiering), `control/` (leases and fencing), `broker/` (namespaces), `agent/` (`docker_run_argv`, `_monitor`, `handle`), `scaler/` (formula), `terraform/ec2_fleet.tf` (ASG and hook).
6. If you have AWS access: `PROFILE=test ./deploy.sh`, then `sub` and the sandbox probe from [section 11](#level-3-deploy-and-smoke-test-on-aws), then `scripts/load_test.py` with the CloudWatch dashboard open. Finish with `./destroy.sh`.
