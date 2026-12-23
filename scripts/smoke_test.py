#!/usr/bin/env python3
"""Post-deploy smoke test against the LIVE stack. Exit 0 only if every check passes.

Env: CI_API_URL, CI_WEBHOOK_SECRET, CI_BUCKET (deploy.sh sets these). Needs boto3 + S3 read access.
Checks: job runs unprivileged in a sandboxed container, unsigned requests are refused, and the cache-poisoning
sequence (trusted writes good, fork PR writes evil, trusted build still restores good).
"""
import json, os, sys, time, uuid, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import boto3  # noqa: E402
from submit import submit  # noqa: E402

API, SECRET, BUCKET = (os.environ.get(k) for k in ("CI_API_URL", "CI_WEBHOOK_SECRET", "CI_BUCKET"))
if not (API and SECRET and BUCKET):
    sys.exit("set CI_API_URL, CI_WEBHOOK_SECRET and CI_BUCKET")
s3 = boto3.client("s3")
fails = []


def check(name, ok, detail="", soft=False):
    tag = "PASS" if ok else ("WARN" if soft else "FAIL")
    print(f"  [{tag}] {name}" + (f"  ({detail})" if detail else ""), flush=True)
    if not ok and not soft:
        fails.append(name)


def run(script, timeout_s=900, **kw):
    """Submit a job and wait for its result. Returns (api_response, result_json, log_text)."""
    payload = {"tenant": "smoke", "repo": "selftest", "ref": "refs/heads/main", "is_fork": False,
               "script": script, "timeout": 120, "ts": int(time.time()), "delivery_id": uuid.uuid4().hex, **kw}
    resp = submit(API, SECRET, payload)
    if "job_id" not in resp:
        raise RuntimeError(f"submit failed: {resp}")
    jid, start = resp["job_id"], time.time()
    while time.time() - start < timeout_s:
        try:
            result = json.loads(s3.get_object(Bucket=BUCKET, Key=f"results/{jid}.json")["Body"].read())
            log = s3.get_object(Bucket=BUCKET, Key=f"results/{jid}.log")["Body"].read().decode(errors="replace")
            result["wall_s"] = round(time.time() - start, 1)
            return resp, result, log
        except s3.exceptions.NoSuchKey:
            time.sleep(3)
    raise TimeoutError(f"job {jid} did not finish in {timeout_s}s. Run ./scripts/diagnose.sh to see why "
                       "(host bootstrap log, agent log, queue and Lambda logs).")


print("1. Basic job")
resp, res, log = run("id -u; echo done")
check("job completes with exit 0", res.get("exit") == 0, f"end-to-end {res['wall_s']}s incl. start")
first = log.split()[:1]
check("runs as an unprivileged user (not root)", bool(first) and first[0] not in ("0", ""), f"uid {first[0] if first else '?'}")
check("trusted tier for protected branch", resp["tier"] == "trusted")

print("1b. Start latency once the fleet is warm (5 sequential jobs)")
starts = []
for _ in range(5):
    _, r, _ = run("true")
    if "timings" in r:
        starts.append(r["timings"]["submit_to_running_ms"])
if starts:
    starts.sort()
    check("median submit-to-running under 2 s", starts[len(starts) // 2] < 2000,
          f"samples ms: {starts}", soft=True)
else:
    print("  (no timings reported by the stack)")

print("2. Authentication")
req = urllib.request.Request(API, data=b"{}", method="POST", headers={"x-signature": "bad"})
try:
    urllib.request.urlopen(req, timeout=15)
    check("unsigned request refused", False, "got 2xx")
except urllib.error.HTTPError as e:
    check("unsigned request refused", e.code == 401, f"HTTP {e.code}")

print("3. Cache poisoning (unique key per run; entries are write-once)")
key = "smoke-" + uuid.uuid4().hex[:8]
cache = {"key": key, "paths": [".cache"]}
run("mkdir -p .cache; echo good > .cache/x", cache=cache)
_, res, _ = run("mkdir -p .cache; echo evil > .cache/x", ref="refs/heads/evil", pr="7", is_fork=True, cache=cache)
check("attacker's fork job ran", res.get("exit") == 0 and res.get("tier") == "untrusted")
_, _, log = run("cat .cache/x", cache=cache)
check("trusted build still restores 'good'", log.strip() == "good", repr(log.strip()))

print(f"\n{'ALL CHECKS PASSED' if not fails else 'FAILED: ' + ', '.join(fails)}")
sys.exit(1 if fails else 0)
