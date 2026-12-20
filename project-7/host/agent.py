#!/usr/bin/env python3
"""Per-host runner agent.

For each SQS job:
  1. claim it in DynamoDB (lease) so duplicate SQS deliveries never run twice,
  2. restore a fresh Firecracker microVM from this host's snapshot under the jailer
     (unique uid, chroot, seccomp, cgroup, own netns with default-deny egress),
  3. run the job over vsock, store the result, destroy the VM.

The host has NO direct access to the build cache. Cache transfers go through short-lived
presigned URLs issued by the cache broker, which derives namespaces from the
control-plane-signed job. The VM itself never holds any AWS credentials.
"""
import hashlib, json, logging, os, queue, re, shutil, signal, socket, subprocess, threading, time
import urllib.error, urllib.request
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
import fc

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

ROOT = os.environ.get("CI_ROOT", "/opt/ci")
JAIL = f"{ROOT}/jail"
SQS_URL = os.environ["SQS_URL"]
RESULTS_BUCKET = os.environ["RESULTS_BUCKET"]
JOBS_TABLE = os.environ["JOBS_TABLE"]
BROKER_FUNCTION = os.environ["BROKER_FUNCTION"]
ASG = os.environ.get("ASG_NAME")
METRIC_NS = os.environ.get("METRIC_NAMESPACE", "CI/Runners")
VM_VCPUS = int(os.environ.get("VM_VCPUS", "2"))
OVERSUB = float(os.environ.get("OVERSUB", "1"))
SLOTS = int(os.environ.get("SLOTS") or max(1, int((os.cpu_count() or 2) * OVERSUB) // VM_VCPUS))
MAX_TIMEOUT = int(os.environ.get("MAX_TIMEOUT", "3600"))
MAX_CACHE = int(os.environ.get("MAX_CACHE_BYTES", str(512 << 20)))
MAX_LOG = 8 << 20
LEASE_MARGIN = 240        # lease = timeout + margin, always < SQS visibility (MAX_TIMEOUT + 300)

_cfg = Config(retries={"max_attempts": 10, "mode": "adaptive"}, max_pool_connections=64)
sqs = boto3.client("sqs", config=_cfg)
s3 = boto3.client("s3", config=_cfg)
ddb = boto3.client("dynamodb", config=_cfg)
lam = boto3.client("lambda", config=_cfg)
cw = boto3.client("cloudwatch", config=_cfg)
autoscaling = boto3.client("autoscaling", config=_cfg)

SAFE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SAFE_PATH = re.compile(r"^[A-Za-z0-9._/-]{1,256}$")

free = queue.Queue()
inflight = {}                     # SQS message id -> {"rh": receipt handle, "job_id": str|None}
lock = threading.Lock()
draining = threading.Event()      # stop pulling new jobs
spot_notice = threading.Event()   # host is being reclaimed
handed_back = threading.Event()   # in-flight jobs were returned to SQS; workers must not report
prot = {"on": False}
INSTANCE_ID = None
HOST_ID = socket.gethostname()

NFT = """
table inet ci {{
  chain input {{ type filter hook input priority 0; policy drop;
    ct state established,related accept }}
  chain forward {{ type filter hook forward priority 0; policy drop;
    ct state established,related accept
    iifname "tap0" ip daddr {{ 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 100.64.0.0/10, 224.0.0.0/4 }} drop
    iifname "tap0" accept }}
}}
table ip ci_nat {{ chain post {{ type nat hook postrouting priority 100; oifname "vn{idx}" masquerade }} }}
"""


def sh(*a, input=None, check=True):
    return subprocess.run(a, input=input, check=check, capture_output=True, text=True)


# ---------------- metrics ----------------
class Metrics:
    """Buffers values and ships them to CloudWatch every 30 s (Values arrays -> percentiles work)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._vals = {}

    def put(self, name, value, unit="Count"):
        with self._lock:
            self._vals.setdefault((name, unit), []).append(float(value))

    def flush(self):
        with self._lock:
            vals, self._vals = self._vals, {}
        dims = [{"Name": "Fleet", "Value": ASG or "default"}]
        data = [{"MetricName": "FreeSlots", "Dimensions": dims, "Unit": "Count", "Value": float(free.qsize())},
                {"MetricName": "InflightJobs", "Dimensions": dims, "Unit": "Count", "Value": float(len(inflight))}]
        for (name, unit), vs in vals.items():
            for i in range(0, len(vs), 150):
                data.append({"MetricName": name, "Dimensions": dims, "Unit": unit, "Values": vs[i:i + 150]})
        for i in range(0, len(data), 20):
            try:
                cw.put_metric_data(Namespace=METRIC_NS, MetricData=data[i:i + 20])
            except Exception as e:
                log.warning("metrics flush failed: %s", e)

    def loop(self):
        while True:
            time.sleep(30)
            self.flush()


metrics = Metrics()


# ---------------- validation (defence in depth; the API already validated and signed) ----------------
def seg(v, name):
    if not isinstance(v, str) or not SAFE.match(v) or v in (".", ".."):
        raise ValueError(f"bad {name}")
    return v


def validate(j):
    out = {"job_id": seg(j["job_id"], "job_id"), "tenant": seg(j["tenant"], "tenant"),
           "repo": seg(j["repo"], "repo"), "scope": seg(j["scope"], "scope")}
    if j["tier"] not in ("trusted", "untrusted"):
        raise ValueError("bad tier")
    out["tier"] = j["tier"]
    if not isinstance(j["script"], str) or not j["script"] or len(j["script"]) > 256_000:
        raise ValueError("bad script")
    out["script"] = j["script"]
    if not isinstance(j.get("env", {}), dict):
        raise ValueError("bad env")
    out["env"] = {str(k): str(v) for k, v in list(j.get("env", {}).items())[:64]}
    out["timeout"] = max(1, min(int(j.get("timeout", 900)), MAX_TIMEOUT))
    out["exp"] = int(j["exp"])
    c = j.get("cache")
    if c:
        paths = c.get("paths", [])
        if not isinstance(paths, list):
            raise ValueError("bad cache paths")
        for p in paths:
            if not isinstance(p, str) or not SAFE_PATH.match(p) or p.startswith("/") or ".." in p.split("/"):
                raise ValueError("bad cache path")
        out["cache"] = {"key": seg(c["key"], "cache key"), "paths": paths[:16]}
    return out


# ---------------- exactly-once execution (DynamoDB lease) ----------------
def _key(job_id):
    return {"pk": {"S": f"job#{job_id}"}}


def claim(job_id, timeout):
    """Returns 'claimed', 'done' (already finished: drop the message) or 'busy' (another host has it)."""
    now = int(time.time())
    try:
        ddb.update_item(
            TableName=JOBS_TABLE, Key=_key(job_id),
            UpdateExpression="SET #st = :run, #own = :me, #lease = :lease, #started = :now, #ttl = :ttl",
            ConditionExpression="attribute_not_exists(#pk) OR (#st = :run AND #lease < :now)",
            ExpressionAttributeNames={"#pk": "pk", "#st": "status", "#own": "owner_host", "#lease": "lease_until",
                                      "#started": "started_at", "#ttl": "ttl"},
            ExpressionAttributeValues={":run": {"S": "running"}, ":me": {"S": HOST_ID},
                                       ":lease": {"N": str(now + timeout + LEASE_MARGIN)},
                                       ":now": {"N": str(now)}, ":ttl": {"N": str(now + 7 * 86400)}})
        return "claimed"
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
    item = ddb.get_item(TableName=JOBS_TABLE, Key=_key(job_id), ConsistentRead=True).get("Item", {})
    return "done" if item.get("status", {}).get("S") == "done" else "busy"


def finish(job_id, res):
    ddb.update_item(
        TableName=JOBS_TABLE, Key=_key(job_id),
        UpdateExpression="SET #st = :done, #exit = :exit, #fin = :now REMOVE #lease",
        ExpressionAttributeNames={"#st": "status", "#exit": "exit_code", "#fin": "finished_at", "#lease": "lease_until"},
        ExpressionAttributeValues={":done": {"S": "done"}, ":exit": {"N": str(int(res["exit"]))},
                                   ":now": {"N": str(int(time.time()))}})


def release(job_id):
    try:
        ddb.delete_item(TableName=JOBS_TABLE, Key=_key(job_id), ConditionExpression="#own = :me AND #st = :run",
                        ExpressionAttributeNames={"#own": "owner_host", "#st": "status"},
                        ExpressionAttributeValues={":me": {"S": HOST_ID}, ":run": {"S": "running"}})
    except ClientError:
        pass


def requeue(mid):
    with lock:
        entry = dict(inflight.get(mid) or {})
    if not entry:
        return
    if entry.get("job_id"):
        release(entry["job_id"])
    try:
        sqs.change_message_visibility(QueueUrl=SQS_URL, ReceiptHandle=entry["rh"], VisibilityTimeout=0)
    except Exception:
        pass


def requeue_inflight():
    with lock:
        mids = list(inflight)
    for mid in mids:
        requeue(mid)


# ---------------- cache via broker (host never holds cache credentials) ----------------
def broker(envelope, op, **kw):
    r = lam.invoke(FunctionName=BROKER_FUNCTION, Payload=json.dumps({"envelope": envelope, "op": op, **kw}).encode())
    out = json.loads(r["Payload"].read() or b"{}")
    if r.get("FunctionError") or (isinstance(out, dict) and out.get("error")):
        raise RuntimeError(f"broker refused: {out}")
    return out


def get_cache(envelope, job):
    if "cache" not in job:
        return b""
    try:
        r = broker(envelope, "get")
        if not r.get("url"):
            metrics.put("CacheMiss", 1)
            return b""
        with urllib.request.urlopen(r["url"], timeout=120) as resp:
            data = resp.read(MAX_CACHE + 1)
    except Exception as e:
        log.warning("cache get failed for %s: %s", job["job_id"], e)
        return b""
    if len(data) > MAX_CACHE or hashlib.sha256(data).hexdigest() != r["sha256"]:
        log.error("CACHE INTEGRITY FAILURE %s", r.get("key"))
        metrics.put("CacheIntegrityFailures", 1)
        return b""
    metrics.put("CacheHit", 1)
    return data


def put_cache(envelope, job, data):
    if "cache" not in job or not data or len(data) > MAX_CACHE:
        return
    try:
        r = broker(envelope, "put", sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        req = urllib.request.Request(r["url"], data=data, method="PUT", headers=r["headers"])
        urllib.request.urlopen(req, timeout=300).close()
    except urllib.error.HTTPError as e:
        if e.code not in (409, 412):      # 412 = key already written (write-once): expected
            log.warning("cache put failed for %s: HTTP %s", job["job_id"], e.code)
    except Exception as e:
        log.warning("cache put failed for %s: %s", job["job_id"], e)


# ---------------- network / VM ----------------
def setup_net(idx, vm, uid):
    n = idx * 4
    hip, nip = f"10.200.{n // 256}.{n % 256 + 1}", f"10.200.{n // 256}.{n % 256 + 2}"
    sh("ip", "netns", "add", vm)
    ns = ["ip", "netns", "exec", vm]
    sh(*ns, "ip", "link", "set", "lo", "up")
    sh(*ns, "ip", "tuntap", "add", "dev", "tap0", "mode", "tap", "user", str(uid), "group", str(uid))
    sh(*ns, "ip", "addr", "add", "172.16.0.1/24", "dev", "tap0")
    sh(*ns, "ip", "link", "set", "tap0", "up")
    sh("ip", "link", "add", f"vh{idx}", "type", "veth", "peer", "name", f"vn{idx}")
    sh("ip", "link", "set", f"vn{idx}", "netns", vm)
    sh("ip", "addr", "add", f"{hip}/30", "dev", f"vh{idx}")
    sh("ip", "link", "set", f"vh{idx}", "up")
    sh(*ns, "ip", "addr", "add", f"{nip}/30", "dev", f"vn{idx}")
    sh(*ns, "ip", "link", "set", f"vn{idx}", "up")
    sh(*ns, "ip", "route", "add", "default", "via", hip)
    sh(*ns, "sysctl", "-qw", "net.ipv4.ip_forward=1")
    sh(*ns, "nft", "-f", "-", input=NFT.format(idx=idx))


def cleanup(idx):
    vm = f"vm{idx}"
    shutil.rmtree(f"{JAIL}/firecracker/{vm}", ignore_errors=True)
    sh("ip", "netns", "del", vm, check=False)
    sh("ip", "link", "del", f"vh{idx}", check=False)
    try:
        os.rmdir(f"/sys/fs/cgroup/firecracker/{vm}")
    except OSError:
        pass


def run_job(idx, envelope, job):
    vm, uid = f"vm{idx}", 30000 + idx
    root = f"{JAIL}/firecracker/{vm}/root"
    cache_in = get_cache(envelope, job)             # fetched before boot: not part of cold start
    t0 = time.time()
    setup_net(idx, vm, uid)
    jp = subprocess.Popen([f"{ROOT}/bin/jailer", "--id", vm, "--exec-file", f"{ROOT}/bin/firecracker",
                           "--uid", str(uid), "--gid", str(uid), "--chroot-base-dir", JAIL,
                           "--netns", f"/var/run/netns/{vm}", "--cgroup-version", "2"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        sock = f"{root}/run/firecracker.socket"
        for _ in range(250):
            if os.path.exists(sock):
                break
            time.sleep(0.02)
        else:
            raise RuntimeError("firecracker API socket never appeared")
        os.chown(root, uid, uid)                             # non-root Firecracker creates v.sock here
        os.link(f"{ROOT}/snap/vmstate", f"{root}/vmstate")   # read-only, shared via hardlink
        os.link(f"{ROOT}/snap/mem", f"{root}/mem")           # MAP_PRIVATE: pages shared until written
        subprocess.run(["cp", "--reflink=auto", f"{ROOT}/snap/rootfs.ext4", f"{root}/rootfs.ext4"], check=True)
        os.chown(f"{root}/rootfs.ext4", uid, uid)
        fc.api(sock, "PUT", "/snapshot/load", {"snapshot_path": "vmstate",
               "mem_backend": {"backend_path": "mem", "backend_type": "File"}, "resume_vm": True})
        s = fc.vsock(f"{root}/v.sock", 5000, timeout=job["timeout"] + 120)
        cold_ms = int((time.time() - t0) * 1000)

        hdr = {"op": "run", "now": time.time(), "seed": os.urandom(64).hex(), "script": job["script"],
               "env": job["env"], "timeout": job["timeout"], "restore_bytes": len(cache_in),
               "save_paths": job.get("cache", {}).get("paths", [])}
        s.sendall(json.dumps(hdr).encode() + b"\n" + cache_in)
        f = s.makefile("rb")
        # The guest is untrusted (a job may have root inside it): bound everything it sends us.
        try:
            resp = json.loads(f.readline(65536))
            lb, cb, code = int(resp["log_bytes"]), int(resp["cache_bytes"]), int(resp["exit"])
            if not (0 <= lb <= MAX_LOG and 0 <= cb <= MAX_CACHE):
                raise ValueError("oversized response")
        except (ValueError, KeyError, TypeError) as e:
            metrics.put("GuestProtocolViolations", 1)
            return {"exit": -1, "error": f"guest protocol violation: {e}", "cold_start_ms": cold_ms,
                    "duration_s": round(time.time() - t0, 2)}, b""
        out = f.read(lb)
        cache_out = f.read(cb)
        if len(out) != lb or len(cache_out) != cb:
            raise RuntimeError("truncated guest response")
        if code == 0:
            put_cache(envelope, job, cache_out)      # opaque bytes: the host never extracts it
        return {"exit": code, "cold_start_ms": cold_ms, "duration_s": round(time.time() - t0, 2)}, out
    finally:
        jp.kill()
        jp.wait()


def update_protection():
    want = len(inflight) > 0
    if ASG and INSTANCE_ID and want != prot["on"]:
        try:
            autoscaling.set_instance_protection(InstanceIds=[INSTANCE_ID], AutoScalingGroupName=ASG,
                                                ProtectedFromScaleIn=want)
            prot["on"] = want
        except Exception as e:
            log.warning("protection update failed: %s", e)


def worker(idx, msg):
    mid, rh = msg["MessageId"], msg["ReceiptHandle"]
    with lock:
        inflight[mid] = {"rh": rh, "job_id": None}
        update_protection()
    try:
        try:
            envelope = json.loads(msg["Body"])
            if not isinstance(envelope.get("sig"), str):
                raise ValueError("unsigned job")
            job = validate(json.loads(envelope["job"]))
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            log.error("rejecting malformed message %s: %s", mid, e)
            metrics.put("JobsRejected", 1)
            sqs.delete_message(QueueUrl=SQS_URL, ReceiptHandle=rh)
            return
        if job["exp"] < time.time():
            log.warning("job %s expired before it could run", job["job_id"])
            metrics.put("JobsExpired", 1)
            sqs.delete_message(QueueUrl=SQS_URL, ReceiptHandle=rh)
            return

        state = claim(job["job_id"], job["timeout"])
        if state == "done":
            sqs.delete_message(QueueUrl=SQS_URL, ReceiptHandle=rh)
            return
        if state == "busy":
            sqs.change_message_visibility(QueueUrl=SQS_URL, ReceiptHandle=rh, VisibilityTimeout=300)
            return
        with lock:
            inflight[mid]["job_id"] = job["job_id"]

        res, out = run_job(idx, envelope, job)
        if handed_back.is_set():
            return
        res.update(job_id=job["job_id"], tier=job["tier"], host=HOST_ID)
        s3.put_object(Bucket=RESULTS_BUCKET, Key=f"results/{job['job_id']}.json", Body=json.dumps(res).encode())
        s3.put_object(Bucket=RESULTS_BUCKET, Key=f"results/{job['job_id']}.log", Body=out[-MAX_LOG:])
        finish(job["job_id"], res)
        sqs.delete_message(QueueUrl=SQS_URL, ReceiptHandle=rh)
        metrics.put("ColdStartMs", res["cold_start_ms"], "Milliseconds")
        metrics.put("JobDuration", res["duration_s"], "Seconds")
        metrics.put("JobsSucceeded" if res["exit"] == 0 else "JobsFailed", 1)
        log.info("job %s tier=%s exit=%s cold_start=%sms", job["job_id"], job["tier"], res["exit"], res["cold_start_ms"])
    except Exception:
        log.exception("infra failure on message %s; requeueing", mid)
        metrics.put("InfraFailures", 1)
        if not handed_back.is_set():
            requeue(mid)
    finally:
        cleanup(idx)
        with lock:
            inflight.pop(mid, None)
            update_protection()
        free.put(idx)


# ---------------- spot handling ----------------
def imds(path):
    t = urllib.request.urlopen(urllib.request.Request("http://169.254.169.254/latest/api/token", method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"}), timeout=2).read().decode()
    return urllib.request.urlopen(urllib.request.Request("http://169.254.169.254" + path,
            headers={"X-aws-ec2-metadata-token": t}), timeout=2).read().decode()


def spot_watch():
    while True:
        try:
            imds("/latest/meta-data/spot/instance-action")   # 404 until an interruption is scheduled
            log.warning("SPOT INTERRUPTION NOTICE: draining")
            spot_notice.set()
            draining.set()
            return
        except Exception:
            pass
        time.sleep(5)


def janitor():
    sh("pkill", "-9", "-x", "firecracker", check=False)
    shutil.rmtree(f"{JAIL}/firecracker", ignore_errors=True)
    for line in sh("ip", "netns", "list", check=False).stdout.splitlines():
        if line.startswith("vm"):
            sh("ip", "netns", "del", line.split()[0], check=False)


def main():
    global INSTANCE_ID, HOST_ID
    try:
        INSTANCE_ID = imds("/latest/meta-data/instance-id")
        HOST_ID = INSTANCE_ID
    except Exception:
        log.warning("no IMDS; scale-in protection and spot watch disabled")
    janitor()
    for i in range(SLOTS):
        free.put(i)
    log.info("agent up: host=%s slots=%d", HOST_ID, SLOTS)
    signal.signal(signal.SIGTERM, lambda *_: draining.set())
    threading.Thread(target=metrics.loop, daemon=True).start()
    if INSTANCE_ID:
        threading.Thread(target=spot_watch, daemon=True).start()

    while not draining.is_set():
        if free.empty():
            time.sleep(0.2)
            continue
        try:
            r = sqs.receive_message(QueueUrl=SQS_URL, MaxNumberOfMessages=min(10, free.qsize()),
                                    WaitTimeSeconds=5, VisibilityTimeout=MAX_TIMEOUT + 300)
        except Exception as e:
            log.warning("receive failed: %s", e)
            time.sleep(2)
            continue
        for m in r.get("Messages", []):
            threading.Thread(target=worker, args=(free.get(), m), daemon=True).start()

    # Let short jobs finish, then hand the rest back to SQS right away.
    deadline = time.time() + (80 if spot_notice.is_set() else 60)   # spot notice gives 120 s
    while inflight and time.time() < deadline:
        time.sleep(1)
    handed_back.set()
    requeue_inflight()
    metrics.flush()
    if spot_notice.is_set():
        # Do NOT exit: systemd would restart us and we would pull new jobs on a dying host.
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    main()
