#!/usr/bin/env python3
"""Run exactly one job in its own Fargate task."""
import ctypes, hashlib, json, logging, os, pwd, re, signal, subprocess, sys, threading, time
from collections import deque
import urllib.error, urllib.request
import boto3

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("worker")

CONTROL_FUNCTION = os.environ["CONTROL_FUNCTION"]
BROKER_FUNCTION = os.environ["BROKER_FUNCTION"]
JOB_URL = os.environ["JOB_URL"]
JOB_ID = os.environ["JOB_ID"]
ATTEMPT = int(os.environ["JOB_ATTEMPT"])
TASK_METADATA = os.environ.get("ECS_CONTAINER_METADATA_URI_V4")
HOME = "/home/runner"
WORK = os.path.join(HOME, "work")
MAX_OUT = 8 << 20
MAX_CACHE = 512 << 20
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

lam = boto3.client("lambda")


def demote():
    account = pwd.getpwnam("runner")
    os.setgroups([])
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)
    os.umask(0o022)
    ctypes.CDLL(None).prctl(38, 1, 0, 0, 0)


def build_job_env(job):
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": HOME,
           "USER": "runner", "LANG": "C.UTF-8"}
    for key, value in job.get("env", {}).items():
        if (isinstance(key, str) and ENV_KEY.fullmatch(key)
                and key not in {"PATH", "HOME", "USER", "LANG"}
                and not key.startswith(("AWS_", "ECS_", "CONTAINER_"))):
            env[key] = str(value)[:4096]
    return env


def task_arn():
    if not TASK_METADATA:
        raise RuntimeError("ECS task metadata endpoint is unavailable")
    with urllib.request.urlopen(TASK_METADATA + "/task", timeout=5) as response:
        return json.loads(response.read())["TaskARN"]


def invoke(function_name, payload):
    response = lam.invoke(FunctionName=function_name, Payload=json.dumps(payload).encode())
    body = json.loads(response["Payload"].read() or b"{}")
    if response.get("FunctionError"):
        raise RuntimeError(f"{function_name} failed: {body}")
    return body


def download_job():
    with urllib.request.urlopen(JOB_URL, timeout=30) as response:
        data = response.read(300_001)
    if len(data) > 300_000:
        raise ValueError("job envelope too large")
    envelope = json.loads(data)
    job = json.loads(envelope["job"])
    if job.get("job_id") != JOB_ID:
        raise ValueError("job id does not match task")
    return envelope, job


def validate(job):
    for field in ("job_id", "tenant", "repo", "scope"):
        value = job.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) or value in (".", ".."):
            raise ValueError(f"invalid {field}")
    if job.get("tier") not in ("trusted", "untrusted"):
        raise ValueError("invalid tier")
    if not isinstance(job.get("script"), str) or not job["script"] or len(job["script"]) > 256_000:
        raise ValueError("invalid script")
    if not isinstance(job.get("env", {}), dict) or len(job.get("env", {})) > 64:
        raise ValueError("invalid environment")
    timeout = int(job.get("timeout", 900))
    if timeout < 1:
        raise ValueError("invalid timeout")
    job["timeout"] = min(timeout, 3600)
    cache = job.get("cache")
    if cache is not None:
        if not isinstance(cache, dict):
            raise ValueError("invalid cache")
        paths = cache.get("paths", [])
        if not isinstance(paths, list) or len(paths) > 16:
            raise ValueError("invalid cache paths")
        for path in paths:
            if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,256}", path) \
                    or path.startswith("/") or ".." in path.split("/"):
                raise ValueError("invalid cache path")
        if not isinstance(cache.get("key"), str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", cache["key"]):
            raise ValueError("invalid cache key")
    return job


def call_control(op, envelope, task, **kwargs):
    return invoke(CONTROL_FUNCTION, {"op": op, "envelope": envelope, "attempt": ATTEMPT,
                                     "task_arn": task, **kwargs})


def broker(envelope, op, **kwargs):
    response = invoke(BROKER_FUNCTION, {"envelope": envelope, "op": op, **kwargs})
    if isinstance(response, dict) and response.get("error"):
        raise RuntimeError(f"cache broker refused: {response['error']}")
    return response


def get_cache(envelope, job):
    if "cache" not in job:
        return b""
    try:
        response = broker(envelope, "get")
        if not response.get("url"):
            return b""
        with urllib.request.urlopen(response["url"], timeout=120) as stream:
            data = stream.read(MAX_CACHE + 1)
        if len(data) > MAX_CACHE or hashlib.sha256(data).hexdigest() != response["sha256"]:
            log.error("cache integrity check failed for %s", response.get("key"))
            return b""
        return data
    except Exception:
        log.exception("cache read failed")
        return b""


def put_cache(envelope, data):
    if not data or len(data) > MAX_CACHE:
        return
    try:
        response = broker(envelope, "put", sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        request = urllib.request.Request(response["url"], data=data, method="PUT", headers=response["headers"])
        urllib.request.urlopen(request, timeout=300).close()
    except urllib.error.HTTPError as error:
        if error.code not in (409, 412):
            log.warning("cache write failed: HTTP %s", error.code)
    except Exception:
        log.exception("cache write failed")


def restore_cache(data):
    if data:
        subprocess.run(["tar", "-x", "--no-same-owner", "-C", WORK, "-f", "-"], input=data,
                       preexec_fn=demote, check=True, timeout=300)


def run_script(job):
    proc = subprocess.Popen(["bash", "-c", job["script"]], cwd=WORK, env=build_job_env(job),
                            preexec_fn=demote, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    chunks = deque()
    captured = [0]

    def drain():
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                return
            chunks.append(chunk)
            captured[0] += len(chunk)
            while captured[0] > MAX_OUT and chunks:
                excess = captured[0] - MAX_OUT
                first = chunks[0]
                if len(first) <= excess:
                    captured[0] -= len(chunks.popleft())
                else:
                    chunks[0] = first[excess:]
                    captured[0] -= excess

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        try:
            code = proc.wait(timeout=job["timeout"])
        except subprocess.TimeoutExpired:
            code = 124
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        reader.join(timeout=10)
        proc.stdout.close()
    return code, b"".join(chunks)


def make_cache(job):
    paths = job.get("cache", {}).get("paths", [])
    if not paths:
        return b""
    proc = subprocess.Popen(["tar", "-c", "-C", WORK, "-f", "-", "--"] + paths,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            preexec_fn=demote, start_new_session=True)
    data = bytearray()
    overflow = threading.Event()

    def drain():
        while chunk := proc.stdout.read(65536):
            if len(data) + len(chunk) > MAX_CACHE:
                overflow.set()
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return
            data.extend(chunk)

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=300)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
    reader.join(timeout=10)
    proc.stdout.close()
    if reader.is_alive() or overflow.is_set() or proc.returncode != 0:
        return b""
    return bytes(data)


def upload(url, body, content_type):
    request = urllib.request.Request(url, data=body, method="PUT", headers={"Content-Type": content_type})
    urllib.request.urlopen(request, timeout=300).close()


def main():
    task = task_arn()
    envelope, job = download_job()
    job = validate(job)
    claim = call_control("claim", envelope, task)
    if claim.get("state") == "done":
        return 0
    if claim.get("state") != "claimed":
        raise RuntimeError(f"job claim failed: {claim}")

    os.makedirs(WORK, exist_ok=True)
    started = time.monotonic()
    restore_cache(get_cache(envelope, job))
    code, output = run_script(job)
    if code == 0:
        put_cache(envelope, make_cache(job))
    sys.stdout.buffer.write(output)
    result = {"job_id": job["job_id"], "tier": job["tier"], "exit": int(code),
              "duration_s": round(time.monotonic() - started, 2)}
    urls = call_control("result_urls", envelope, task)
    upload(urls["result_url"], json.dumps(result).encode(), "application/json")
    upload(urls["log_url"], output, "text/plain")
    call_control("finish", envelope, task, result=result)
    log.info("job %s tier=%s exit=%s", job["job_id"], job["tier"], code)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("Fargate job task failed")
        sys.exit(1)
