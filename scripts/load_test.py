#!/usr/bin/env python3
"""Spike load test against the LIVE stack. Produces the numbers to show in the demo.

  python scripts/load_test.py --phases "baseline:2:30,spike:100:20,baseline:2:30" --job-seconds 20

--phases is name:jobs-per-second:seconds, comma separated. The example is a 50x step (2/s -> 100/s).
Every job sleeps --job-seconds, so concurrency ~ rate x job-seconds (100/s x 20 s = 2,000 runners).
Env: CI_API_URL, CI_WEBHOOK_SECRET, CI_BUCKET (deploy.sh prints them).  Also needs: ASG_NAME (optional,
for the host-count timeline).  Costs money in proportion to rate x duration; start small (--phases
"warm:1:10,spike:10:10") and raise it.
"""
import argparse, json, os, statistics, sys, threading, time, uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import boto3  # noqa: E402
from submit import submit  # noqa: E402


def parse_phases(spec):
    out = []
    for part in spec.split(","):
        name, rate, secs = part.split(":")
        out.append((name, int(rate), int(secs)))
    return out


def pct(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(p * len(values)))] if values else float("nan")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phases", default="warm:1:10,spike:10:10,cool:1:10")
    ap.add_argument("--job-seconds", type=int, default=20)
    ap.add_argument("--wait-minutes", type=int, default=20)
    ap.add_argument("--asg", default=os.environ.get("ASG_NAME", "ci-runner-hosts"))
    a = ap.parse_args()
    api, secret, bucket = (os.environ.get(k) for k in ("CI_API_URL", "CI_WEBHOOK_SECRET", "CI_BUCKET"))
    if not (api and secret and bucket):
        sys.exit("set CI_API_URL, CI_WEBHOOK_SECRET, CI_BUCKET")
    s3, asg = boto3.client("s3"), boto3.client("autoscaling")
    phases = parse_phases(a.phases)
    total = sum(r * s for _, r, s in phases)
    print(f"{total} jobs over {sum(s for *_, s in phases)} s: {phases}")

    jobs, errors, lock, t_start = {}, [], threading.Lock(), time.time()
    timeline, stop = [], threading.Event()

    def sample_hosts():
        while not stop.is_set():
            try:
                g = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[a.asg])["AutoScalingGroups"][0]
                timeline.append((round(time.time() - t_start), sum(1 for i in g["Instances"] if i["LifecycleState"] == "InService"), g["DesiredCapacity"]))
            except Exception:
                pass
            stop.wait(10)

    threading.Thread(target=sample_hosts, daemon=True).start()

    def one(phase):
        payload = {"tenant": "load", "repo": "spike", "ref": "refs/heads/main", "is_fork": False,
                   "script": f"sleep {a.job_seconds}", "timeout": a.job_seconds + 120,
                   "ts": int(time.time()), "delivery_id": uuid.uuid4().hex}
        r = submit(api, secret, payload)
        with lock:
            if "job_id" in r:
                jobs[r["job_id"]] = (phase, time.time())
            else:
                errors.append(r.get("error", "?"))

    with ThreadPoolExecutor(max_workers=128) as pool:
        for name, rate, secs in phases:
            print(f"phase {name}: {rate}/s for {secs}s", flush=True)
            for _ in range(secs):
                tick = time.time()
                for _ in range(rate):
                    pool.submit(one, name)
                time.sleep(max(0, 1 - (time.time() - tick)))
    print(f"submitted {len(jobs)}/{total} (errors: {len(errors)}); waiting for results...", flush=True)

    done, deadline = {}, time.time() + a.wait_minutes * 60
    while len(done) < len(jobs) and time.time() < deadline:
        for jid in list(jobs):
            if jid in done:
                continue
            try:
                done[jid] = json.loads(s3.get_object(Bucket=bucket, Key=f"results/{jid}.json")["Body"].read())
            except s3.exceptions.NoSuchKey:
                pass
        print(f"  finished {len(done)}/{len(jobs)}", end="\r", flush=True)
        time.sleep(5)
    stop.set()

    print(f"\n\nfinished {len(done)}/{len(jobs)} jobs; failed exit codes: {sum(1 for r in done.values() if r.get('exit'))}; API errors: {len(errors)}")
    for phase in dict.fromkeys(p for p, _ in jobs.values()):
        ms = [r["timings"]["submit_to_running_ms"] for j, r in done.items() if jobs[j][0] == phase and "timings" in r]
        if ms:
            print(f"  {phase:<10} n={len(ms):<6} start latency p50={statistics.median(ms):>7.0f} ms  p95={pct(ms, .95):>7.0f} ms  "
                  f"p99={pct(ms, .99):>7.0f} ms  under 2 s: {sum(1 for m in ms if m < 2000) / len(ms):.1%}")
    print("\nhost timeline (seconds since start, in service, desired):")
    for t, n, d in timeline[:: max(1, len(timeline) // 15)]:
        print(f"  t={t:>4}s  hosts={n:<4} desired={d}")
    hosts = {r.get("host") for r in done.values()}
    print(f"\ndistinct hosts that ran jobs: {len(hosts)}; retried jobs (attempt>0): {sum(1 for r in done.values() if r.get('attempt', 0) > 0)}")


if __name__ == "__main__":
    main()
