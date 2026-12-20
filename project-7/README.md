# Ephemeral microVM CI runners on AWS

Auto-scaling build infrastructure that runs every job in a fresh, isolated, rootless Firecracker
microVM restored from a snapshot (<2 s), on a Spot fleet of bare-metal hosts, with a cache design
that makes cross-trust cache poisoning structurally impossible.

```
 webhook/CI ──HMAC──▶ API Gateway ─▶ ingestion λ ──signed job──▶ SQS ──▶ host agent (Spot metal EC2)
                       (throttled)    • auth + replay check              • DynamoDB lease (run once)
                                      • decides trust tier               • Firecracker + jailer per job
                                      • signs job (control-plane key)    • own netns, default-deny egress
                                                                          │ presigned URLs only
 EventBridge(1m) ─▶ scaler λ ─▶ ASG (vCPU-weighted, Spot, 10 types)       ▼
                                                           cache broker λ ─▶ S3 (tiered namespaces)
                                                           • verifies job signature, derives keys
```

## Layout
| Path | What |
|---|---|
| `api/` | Ingestion Lambda: HMAC auth, replay protection, server-side tier, job signing |
| `broker/` | Cache broker Lambda: verifies signed job, issues presigned URLs for exact namespaces |
| `host/` | Host agent, Firecracker helpers, per-boot snapshot, host hardening, systemd unit, AMI build |
| `guest/` | microVM rootfs (Dockerfile), init, in-VM agent (runs jobs as unprivileged `runner`) |
| `scaler/` | Queue-driven scaler Lambda |
| `terraform/` | All infrastructure (queue, table, bucket, IAM, ASG, Lambdas, API, alarms, dashboard) |
| `deploy/bake_ami.sh` | One-command host AMI build |
| `client/submit.py` | Signed job submission / load test |
| `tests/` | Unit tests (run offline): API, broker namespace guarantees, host agent, scaler |

## How each requirement is met
| Requirement | Mechanism |
|---|---|
| **Isolated** | One microVM per job, destroyed afterwards. Firecracker under jailer: unique uid, chroot, seccomp, cgroup v2, own netns. SMT disabled (no cross-tenant sibling threads). Egress default-deny to private ranges + IMDS. Guest has no AWS credentials. |
| **Rootless** | VMM runs as an unprivileged per-VM uid; jobs run as uid 1000 with `no_new_privs` inside the guest. |
| **<2 s cold start** | Snapshot restore (not boot), reflink rootfs clone, hardlinked read-only memory file, all local to host. Measured per job (`cold_start_ms`) and alarmed at p99 > 2 s. |
| **50x spikes on Spot** | SQS absorbs bursts; scaler sizes the ASG from queue depth with headroom; 10 metal instance types, `price-capacity-optimized`, capacity rebalance. |
| **Spot interruptions** | Agent watches IMDS, stops pulling, lets short jobs finish, requeues the rest immediately; busy hosts are scale-in protected. |
| **Zero cache poisoning** | Tier decided by API from verified metadata and signed with a key hosts never see. Broker derives keys from the signed job: trusted jobs never read untrusted namespaces; untrusted jobs write only to their own per-PR/per-ref namespace. Write-once (`If-None-Match`), SHA-256 verified on read, bucket policy allows cache writes only via the broker. Host never extracts cache archives. |
| **Exactly-once** | DynamoDB lease per job; duplicate SQS deliveries are dropped. |
| **Operable** | CloudWatch metrics (cold start, durations, failures, cache hits, free slots), alarms to SNS, dashboard, centralized logs, rolling AMI updates via instance refresh. |

## Threat model: what "guaranteed" means
Cache isolation holds if: (1) the Firecracker/KVM boundary holds, (2) the control plane (API +
broker Lambdas and their secret) is not compromised, and (3) the system calling the API reports
`ref`/`is_fork` truthfully. A fully compromised **host** (VM escape) can at most write cache keys
of trusted jobs it is currently running, and only keys that are not yet written (write-once). It
cannot forge jobs, change tiers, or touch any other job's keys.

## Production-readiness status
**Done in code:** everything in the table above, least-privilege IAM per component, encryption at
rest (S3, SQS, EBS, DynamoDB) and in transit (TLS enforced), secrets in Secrets Manager, API
throttling, input validation at every boundary, 35 offline unit tests, CI pipeline, remote-state
template.

**Must be done on AWS before calling it production (cannot be done from code alone):**
1. Deploy to a staging account and run DEPLOY.md end to end.
2. Measure cold start p50/p99 on each instance type in the fleet.
3. Load test at your real peak (and 50x of baseline); tune `headroom`, `min_units`, quotas.
4. Game day: AWS FIS Spot interruptions and AZ loss while under load.
5. Independent security review / pen test of the VM boundary and the cache broker.
6. Request Spot vCPU quota for your peak (100k 2-vCPU jobs with SMT off ≈ 400k vCPU units).

## Known limitations / next steps
- Host boot takes minutes: spikes beyond current headroom wait in the queue. Keep `min_units` > 0 or add a per-host warm pool of pre-restored VMs.
- Host agent runs as root (needed to start the jailer, which then drops privileges).
- Logs are uploaded when the job finishes, not streamed.
- No per-tenant fairness or quotas yet: one tenant can fill the queue. Add per-tenant queues or admission limits in the API.
- A compromised host can upload a cache object whose content does not match its declared hash; readers detect it (alarm) and treat it as a miss, but the key stays unusable until it expires.
- Single region. x86 only (add an arm64 AMI + Graviton metal types for more Spot pools).
