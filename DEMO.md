# Demo script and test plan

Slides first: open `docs/architecture.html`. Then run the demos below. Section A needs no AWS account.

## A. Offline (no AWS, about 3 minutes; needs Docker running for A2)

```bash
make test                       # unit tests and the 20 cache-poisoning attacks
python3 demo/local_e2e.py       # real API/broker/control code + real host agent + real Docker
python3 demo/spike_sim.py       # sizing model: 2k -> 100k runners, latency vs headroom vs cost
```

`local_e2e.py` shows, in about a minute:

1. **Start latency** on a warm host: p50 about 140 ms, p95 about 370 ms from submit to running (measured on a laptop with in-memory AWS).
2. **A burst** of 24 jobs onto 6 slots drains with no loss and no duplicates.
3. **The sandbox from inside a job**: non-root, read-only root, zero capabilities, `no_new_privs`, no AWS credentials, no Docker socket.
4. **Cache poisoning through real containers**: a fork job writes an evil cache; the trusted build still restores the good one.
5. **Spot reclaim**: host A gets a Spot notice mid-job and hands the job back; host B finishes it as attempt 1; a zombie A is fenced out and cannot write results.

## B. Live on AWS (about 45 minutes including deploy)

```bash
aws sso login                      # or aws configure
export ALARM_EMAIL=you@example.com
export MAX_HOSTS=10                # keep within your Spot vCPU quota
./deploy.sh                        # includes the live smoke test and a start-latency reading
```

Use `PROFILE=test ./deploy.sh` for a cheap functional run (t3.micro, at most 3 hosts). Its latency and spike numbers are not representative, so do the latency and 50x demo on the default profile. The first job on a fresh deploy waits for a host to boot (2 to 3 minutes). If anything stalls, run `./scripts/diagnose.sh`.

After deploy, `deploy.sh` prints the three environment variables the tools need. Then:

| Test | How | Pass criteria |
|---|---|---|
| Smoke (security + poisoning + latency) | runs inside `deploy.sh` | `ALL CHECKS PASSED`; the latency line is PASS or WARN |
| 50x spike | `.venv/bin/python scripts/load_test.py --phases "warm:2:30,spike:100:20,cool:2:30" --job-seconds 20` (start smaller: `"warm:1:10,spike:10:10"`; with `PROFILE=test` the 3-host cap limits how large a spike can drain) | all jobs finish; host timeline grows during the spike; p99 start latency printed per phase |
| Scale in drains safely | after the spike, watch hosts shrink (about 10% per minute) | no failed jobs; `retried jobs` stays near 0 |
| Spot interruption | AWS Console > Fault Injection Service > experiment with action `aws:ec2:send-spot-instance-interruptions` on instances tagged `Name=ci-runner-host`, duration 2 minutes, while jobs run | jobs complete; `retried jobs` greater than 0; no DLQ messages |
| Host crash | `aws ec2 terminate-instances --instance-ids <id>` during a long job | job is retried by another host within about 2 minutes (lease expiry) |
| Poisoning, live | part of the smoke test | trusted build restores `good` |
| Sandbox on the real host | `aws ssm start-session --target <id>`, then `docker run --rm --runtime runsc --network none <runner image> dmesg` (the host also logs this self-test in `/var/log/ci-bootstrap.log`) | shows a gVisor banner, not the host kernel |

Where to look: the CloudWatch dashboard (URL printed by `deploy.sh`) shows start latency p50/p95/p99 against the 2 s line, hosts and backlog.

## C. Talking points and likely questions

- **Why a host fleet and not one task or VM per job?** Provisioning per job takes tens of seconds; a pull model on warm hosts starts jobs in a fraction of a second and costs less. Numbers: `ARCHITECTURE.md`.
- **Where does under 2 s come from, and when does it break?** From free slots on hosts that already run. A spike larger than the warm headroom waits about a minute for new hosts to boot. `HEADROOM_PERCENT` and `WARM_SLOTS` set the trade-off; the p99 alarm tells you when it is too thin.
- **Is zero poisoning a guarantee?** Untrusted-to-trusted, yes, structurally (signed namespaces, write-once, broker-only writes). A compromised trusted branch can still poison trusted cache.
- **100k?** One stack is limited by Spot quota, Lambda concurrency and about 120k in-flight SQS messages. 100k means cells behind a router. Sized by `demo/spike_sim.py`; not load-tested at that scale and the deck says so.
- **Why gVisor and not Firecracker?** gVisor runs on ordinary EC2. Firecracker needs metal or nested virtualization; the agent interface would stay the same.
