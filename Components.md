# Components: ephemeral CI runners at scale on a budget

## Why a pull-based host fleet

| Requirement | How the design meets it |
|---|---|
| Start in under 2 s | A job is a container start on a host that is already running with the image present: about 0.1 to 0.5 s. Warm slots keep free capacity ahead of demand. |
| 50x spike | The scaler sets the host count in one step; warm slots absorb the first seconds while new hosts boot. |
| Tight budget | EC2 Spot hosts (about 0.35x of On-Demand in `demo/spike_sim.py`), plus slot overcommit. Scale-in is gradual. |
| No scheduler bottleneck | None. SQS distributes work; hosts just pull. |

## Components

- **API Lambda** authenticates the webhook (HMAC, timestamp, unique delivery id), decides the trust tier server-side and signs the job. Only the control plane holds the signing key.
- **SQS** is the only work distributor. Messages stay in flight while a job runs; if a host dies the message reappears and another host takes over. After 5 deliveries it goes to the dead-letter queue (alarm).
- **Host agent** (`agent/host_agent.py`) runs on each EC2 Spot host. Per job: claim a lease, restore cache, run one container, save cache, upload results, delete the message. It publishes start-latency metrics.
- **Control Lambda** verifies the signature and owns job state. Claims are short leases renewed by heartbeat. `finish` requires the current owner, so a host that lost its lease (paused, partitioned) cannot write results (fencing).
- **Cache broker** derives the cache namespace from the signed job and returns presigned URLs. Writes are write-once and only the broker can sign them.
- **Scaler Lambda** reads the queue every 10 s and sets desired hosts = `ceil(((waiting + running) x (1 + headroom) + warm slots) / slots per host)`, clamped to the group's min and max. It scales out at once and in gradually. `headroom_percent` and `warm_slots` are the cost vs latency dial.
- **ASG** picks instance types by attributes (4 to 16 vCPU, 8+ GiB) or from a fixed list (`host_instance_types`, used by the test profile with t3.micro), Spot-first with one On-Demand base host, `price-capacity-optimized` allocation, capacity rebalancing. A lifecycle hook makes a host drain its jobs before it terminates on scale-in. The AMI is the latest Amazon Linux 2023 resolved from the public SSM parameter; hosts require IMDSv2 and use encrypted gp3 volumes.
- **Host bootstrap** (user data): Docker, a pinned gVisor release verified by checksum (`gvisor_release`), iptables rules for the job network, the runner image from ECR, the agent from S3 as a systemd service, then a gVisor self-test. If this has not succeeded after 5 minutes the host marks itself Unhealthy and the ASG replaces it. Small hosts get swap. There is no SSH; use SSM Session Manager.
- **Network**: dedicated VPC, public subnets without inbound, no NAT. Job containers are blocked (iptables plus IMDS hop-limit 1) from the metadata service and the rest of the VPC; they keep internet access for package registries.

## Isolation and cache guarantees

- Job container: gVisor (`runsc`) user-space kernel, uid 20000, all capabilities dropped, `no-new-privileges`, read-only root, size-limited tmpfs, PID/memory/CPU limits, no Docker socket, no AWS credentials in the environment. The agent refuses to start if the gVisor runtime is missing.
- Images are pushed under immutable tags derived from the directory contents; Terraform state is remote in S3 with locking; the webhook secret is generated into Secrets Manager.
- Cache: trusted jobs read and write `cache/<tenant>/<repo>/trusted/`; untrusted jobs write only `untrusted/<scope>/` and may read trusted. Namespaces come from the signed job, objects are write-once, and the restore verifies a SHA-256. Cache restore and save run on the host as an unprivileged uid, not inside the job.

## What is verified, and how

| Claim | Evidence |
|---|---|
| Poisoning blocked (20 attacks) | `python3 demo/poison_demo.py` |
| Same through real containers, lease takeover, fencing, Spot recovery | `python3 demo/local_e2e.py` (real Docker, in-memory AWS) |
| Warm-host start latency | local e2e: p50 about 140 ms, p95 about 160 to 370 ms submit-to-running across runs |
| Agent, scaler, control leases | `python3 -m unittest discover -s tests` |
| Live behaviour on AWS (gVisor, boot time, Spot, scaling) | `./deploy.sh` smoke test, `scripts/load_test.py`, `DEMO.md` section B |

Checked offline: the gVisor install steps inside an Amazon Linux 2023 container and the rendered host script (`bash -n`). Not verified until the live smoke test and load test pass on your account: gVisor starting jobs on a real host, host boot time, the scaler against real SQS and ASG, real Spot interruption, and the t3.micro test profile. Use `scripts/diagnose.sh` if a deploy stalls.

## Limits to know (and how to go further)

- **One stack** is bounded by your **Spot vCPU quota**, **Lambda concurrency** (each job makes about 5 control/broker invocations; new accounts often have low limits), the **API Gateway throttle** (`api_rate_limit`), and **SQS in-flight messages (about 120,000)**.
- **100k concurrent runners** therefore means cells: several copies of this stack, with each tenant given its own cell's webhook URL at onboarding (the tenant id is inside the signed body, so there is no request-time router), plus quota increases. Sizing: `demo/spike_sim.py`.
- **Fresh host boot** takes about one to three minutes depending on instance size (package install, gVisor, image pull), which is what the warm slots hide. Baking an AMI with Docker, gVisor and the image removes most of it.
- **Firecracker** microVMs are a stronger sandbox than gVisor but need metal or nested-virtualization instances; the agent interface would stay the same.
- A *trusted* job running malicious code (compromised `main`) can still poison the trusted cache; protect the branch.
- Job containers have internet egress by design; restrict it with a proxy if exfiltration matters.
