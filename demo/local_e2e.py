#!/usr/bin/env python3
"""End to end on this machine. REAL: API, cache broker and control Lambda code, the host agent, Docker
containers. FAKED: AWS itself (SQS, DynamoDB, S3) with in-memory stand-ins that honour visibility
timeouts and DynamoDB conditional writes.   Needs Docker running.

    python3 demo/local_e2e.py            # ~1 minute (first run pulls a ~50 MB image)

It demonstrates: job start latency on a warm host, a burst drained by limited slots, the sandbox as seen
from inside a job, cache poisoning through real containers, and Spot-interruption recovery with fencing.
"""
import hashlib, hmac, json, os, shutil, statistics, subprocess, sys, tempfile, threading, time, urllib.error, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for sub in ("tests", "demo"):
    sys.path.insert(0, str(ROOT / sub))
from unittest import mock  # noqa: E402
from helpers import load  # noqa: E402
from fakes import FakeDDB, FakeS3, FakeSQS  # noqa: E402

IMAGE = os.environ.get("E2E_IMAGE", "public.ecr.aws/docker/library/python:3.12-slim-bookworm")
if subprocess.run(["docker", "info"], capture_output=True).returncode:
    sys.exit("Docker is not running. Start Docker Desktop and retry.")
if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode:
    print(f"pulling {IMAGE} ...", flush=True)
    subprocess.run(["docker", "pull", "-q", IMAGE], check=True, capture_output=True)

ENV = {"QUEUE_URL": "q", "JOBS_TABLE": "t", "SECRET_ARN": "s", "BUCKET": "b"}
WEBHOOK, JOB_KEY = "w" * 40, "k" * 40
s3, ddb, queue = FakeS3(), FakeDDB(), FakeSQS()
api = load("e2e_api", "api/lambda_function.py", ENV)
broker = load("e2e_broker", "broker/lambda_function.py", ENV)
control = load("e2e_control", "control/lambda_function.py", ENV)
host = load("e2e_host", "agent/host_agent.py", {})
for m in (api, broker, control):
    m._secrets = {"webhook_secret": WEBHOOK, "job_key": JOB_KEY}
api.ddb, api.sqs = mock.MagicMock(), mock.MagicMock()
api.sqs.send_message.side_effect = lambda QueueUrl, MessageBody: queue.send(MessageBody)
broker.s3 = control.s3 = s3
control.ddb = ddb


class Resp:
    def __init__(self, data): self.data = data
    def read(self, n=None): return self.data if n is None else self.data[:n]
    def close(self): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass


def fake_urlopen(req, timeout=None):                  # presigned-URL traffic goes to FakeS3
    url = req if isinstance(req, str) else req.full_url
    if isinstance(req, str) or req.get_method() == "GET":
        return Resp(s3.get(url))
    if s3.put(url, req.data, dict(req.header_items())) == 412:
        raise urllib.error.HTTPError(url, 412, "exists", {}, None)
    return Resp(b"")


host.urllib.request.urlopen = fake_urlopen


class LocalBackend:
    """What AwsBackend does, minus the network: same interface, calls the real Lambda handlers."""
    def __init__(self): self.metrics = []
    def receive(self, n, wait): return queue.receive(n, wait)
    def delete(self, m): queue.delete(m)
    def set_visibility(self, m, s): queue.set_visibility(m, s)
    def put_metrics(self, data): self.metrics.extend(data)
    def lifecycle(self, action): pass

    def invoke(self, fn, payload):
        handler = control.handler if fn == "control" else broker.handler
        try:
            return json.loads(json.dumps(handler(payload, None)))
        except Exception as e:
            raise host.LambdaError(type(e).__name__, str(e))


WORK = tempfile.mkdtemp(prefix="ci-e2e-")
UID = os.getuid()


def start_agent(name, slots):
    cfg = host.Config({"CONTROL_FUNCTION": "control", "BROKER_FUNCTION": "broker", "RUNNER_IMAGE": IMAGE,
                       "JOB_RUNTIME": "runc", "WORKDIR_ROOT": WORK, "JOB_UID": str(UID), "JOB_MEMORY_MB": "256"})
    cfg.heartbeat_s, cfg.poll_wait = 2, 1
    agent = host.Agent(cfg, LocalBackend(), host.Docker(), name, slots=slots)
    agent.thread = threading.Thread(target=agent.run, daemon=True)
    agent.thread.start()
    return agent


def submit(script, **kw):
    body = {"tenant": "acme", "repo": "demo", "ref": "refs/heads/main", "is_fork": False, "script": script,
            "timeout": 60, "ts": int(time.time()), "delivery_id": uuid.uuid4().hex, **kw}
    raw = json.dumps(body)
    sig = hmac.new(WEBHOOK.encode(), raw.encode(), hashlib.sha256).hexdigest()
    r = api.handler({"body": raw, "headers": {"x-signature": sig}}, None)
    assert r["statusCode"] == 202, r
    return json.loads(r["body"])["job_id"]


def result(job_id, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        if f"results/{job_id}.json" in s3.objects:
            return (json.loads(s3.objects[f"results/{job_id}.json"][0]),
                    s3.objects[f"results/{job_id}.log"][0].decode(errors="replace"))
        time.sleep(0.05)
    raise TimeoutError(job_id)


def pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))]


checks = []


def check(name, ok, detail=""):
    checks.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""), flush=True)


agent = start_agent("host-A", slots=6)
time.sleep(1)

print("\n== 1. Start latency on a warm host (20 sequential jobs, slot always free) ==")
runs = []
for _ in range(20):
    res, _ = result(submit("echo hi"))
    runs.append(res["timings"])
cs, e2e = [t["container_start_ms"] for t in runs], [t["submit_to_running_ms"] for t in runs]
print(f"  container start      p50={statistics.median(cs):.0f}ms  p95={pct(cs, .95)}ms  max={max(cs)}ms")
print(f"  submit -> running    p50={statistics.median(e2e):.0f}ms  p95={pct(e2e, .95)}ms  max={max(e2e)}ms")
check("submit-to-running p95 under 2 s", pct(e2e, .95) < 2000, f"p95 {pct(e2e, .95)} ms")

print("\n== 2. Burst: 24 jobs onto 6 slots (capacity = hosts x slots) ==")
t0 = time.time()
ids = [submit("sleep 1; echo ok") for _ in range(24)]
outs = [result(i)[0] for i in ids]
waits = [o["timings"]["queue_wait_ms"] for o in outs]
print(f"  all 24 finished in {time.time()-t0:.1f}s; queue wait p50={statistics.median(waits):.0f}ms max={max(waits)}ms")
check("no job lost or duplicated", len(outs) == 24 and all(o["exit"] == 0 for o in outs) and len({o["job_id"] for o in outs}) == 24)
check("queue drained and message deleted per job", queue.depth() == 0)

print("\n== 3. The sandbox, seen from inside a job container ==")
probe = ("echo uid=$(id -u); touch /etc/pwned 2>/dev/null && echo rootfs=writable || echo rootfs=read-only; "
         "grep CapEff /proc/self/status; grep NoNewPrivs /proc/self/status; env | grep -c '^AWS_' || true; "
         "ls /var/run/docker.sock 2>/dev/null || echo no-docker-socket")
_, log = result(submit(probe, ref="refs/heads/evil", is_fork=True))
print("  " + log.strip().replace("\n", "\n  "))
check("non-root", f"uid={UID}" in log and "uid=0" not in log)
check("root filesystem read-only", "rootfs=read-only" in log)
check("zero capabilities", "CapEff:\t0000000000000000" in log)
check("no_new_privs set", "NoNewPrivs:\t1" in log)
check("no AWS credentials in the environment", "\n0\n" in "\n" + log.split("NoNewPrivs:\t1")[-1])
check("no docker socket", "no-docker-socket" in log)

print("\n== 4. Cache poisoning through real containers ==")
key = "e2e-" + uuid.uuid4().hex[:6]
cache = {"key": key, "paths": [".cache"]}
result(submit("mkdir -p .cache; echo good > .cache/x", cache=cache))
res, _ = result(submit("mkdir -p .cache; echo evil > .cache/x", ref="refs/heads/evil", pr="7", is_fork=True, cache=cache))
check("attacker's fork job ran as untrusted", res["tier"] == "untrusted")
_, log = result(submit("cat .cache/x", cache=cache))
check("trusted build still restores 'good'", log.strip() == "good", repr(log.strip()))
paths = sorted(k for k in s3.objects if k.startswith("cache/") and key in k)
print("  stored:", *paths, sep="\n    ")
check("evil entry lives only in the untrusted namespace", any("/untrusted/pr-7/" in p for p in paths))

print("\n== 5. Spot interruption: host A is reclaimed mid-job, host B finishes it ==")
jid = submit("sleep 6; echo finished", timeout=60)
for _ in range(200):
    if "job_id" in str(agent.jobs) or jid in agent.jobs:
        break
    time.sleep(0.05)
time.sleep(1.5)
owner_a = agent.jobs[jid].owner
_body = json.loads(queue.msgs[0]["body"])
zombie_envelope = {"job": _body["job"], "sig": _body["sig"]}
print("  host A running the job; sending Spot 2-minute notice (grace shortened to 1.5 s)")
agent.begin_drain("spot", time.time() + 1.5)
agent.thread.join(30)
check("host A stopped pulling and handed the job back", not agent.thread.is_alive() and queue.depth() == 1)
agent_b = start_agent("host-B", slots=2)
res, log = result(jid, 60)
check("host B completed the job", res["host"] == "host-B" and "finished" in log, f"host={res['host']} attempt={res['attempt']}")
check("recovered as a retry (attempt 1), exactly one result", res["attempt"] == 1)
try:
    control.handler({"op": "finish", "envelope": zombie_envelope, "attempt": 0, "task_arn": owner_a,
                     "result": {"exit": 0}}, None)
    fenced = False
except Exception as e:
    fenced = True
    print(f"  zombie finish refused: {type(e).__name__}: {e}")
check("a zombie host A cannot report results after takeover (fenced)", fenced)
agent_b.begin_drain("signal")
agent.begin_drain("signal")
time.sleep(1)

shutil.rmtree(WORK, ignore_errors=True)
print(f"\n{sum(checks)}/{len(checks)} checks passed")
sys.exit(0 if all(checks) else 1)
