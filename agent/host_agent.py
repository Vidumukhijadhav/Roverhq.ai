#!/usr/bin/env python3
"""CI host agent: runs on every EC2 Spot host and turns queue messages into sandboxed containers.

Why pull instead of "launch a task per job": the host and the runner image are already there, so a
job starts as a container (~0.1-0.5 s) instead of provisioning compute (10-30 s). Capacity is simply
"number of hosts"; SQS is the only work distributor, so there is no global lock.

Per job:  receive -> claim lease (control Lambda verifies the HMAC) -> restore cache (broker URL)
          -> one hardened container (gVisor) -> upload result -> finish -> delete message.
Safety:   the job container has no AWS credentials and no route to the metadata service; only this
          agent (root on the host) talks to AWS. Leases are fenced: a host that lost its lease cannot
          write results. Spot notice / scale-in => stop pulling, drain, requeue what cannot finish.
"""
import collections, hashlib, json, logging, math, os, re, shutil, signal, subprocess, sys, threading, time, urllib.error, urllib.request, uuid

log = logging.getLogger("agent")
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
PATHS = re.compile(r"^[A-Za-z0-9._/-]{1,256}$")
PERMANENT = {"ValueError", "PermissionError", "KeyError", "TypeError", "JSONDecodeError"}


class Config:
    def __init__(self, env=os.environ):
        g = env.get
        self.queue_url = g("QUEUE_URL", "")
        self.control_fn, self.broker_fn = g("CONTROL_FUNCTION", ""), g("BROKER_FUNCTION", "")
        self.image = g("RUNNER_IMAGE", "")
        self.runtime = g("JOB_RUNTIME", "runsc")           # "runc" only for local tests
        self.job_cpus = float(g("JOB_CPUS", "1"))
        self.job_memory_mb = int(g("JOB_MEMORY_MB", "1024"))
        self.overcommit = float(g("CPU_OVERCOMMIT", "2"))
        self.slots_override = int(g("SLOTS", "0"))
        self.job_uid = int(g("JOB_UID", "20000"))
        self.workdir_root = g("WORKDIR_ROOT", "/var/lib/ci/jobs")
        self.max_workdir = int(g("MAX_WORKDIR_BYTES", str(10 << 30)))
        self.max_out, self.max_cache = 8 << 20, 512 << 20
        self.visibility, self.heartbeat_s, self.poll_wait = 120, 30, 5
        self.namespace = g("METRIC_NAMESPACE", "CIRunners")
        self.asg, self.hook = g("ASG_NAME", ""), g("LIFECYCLE_HOOK", "")
        self.spot_grace = int(g("SPOT_GRACE_SECONDS", "90"))


def compute_slots(cfg, ncpu, mem_mb):
    if cfg.slots_override:
        return cfg.slots_override
    return max(1, min(int(ncpu * cfg.overcommit / cfg.job_cpus), int(mem_mb * 0.9 / cfg.job_memory_mb)))


# ------------------------------------------------------------------ job validation / environment
def validate(job):
    for field in ("job_id", "tenant", "repo", "scope"):
        v = job.get(field)
        if not isinstance(v, str) or not ID.fullmatch(v) or v in (".", ".."):
            raise ValueError(f"invalid {field}")
    if job.get("tier") not in ("trusted", "untrusted"):
        raise ValueError("invalid tier")
    if not isinstance(job.get("script"), str) or not job["script"] or len(job["script"]) > 256_000:
        raise ValueError("invalid script")
    if not isinstance(job.get("env", {}), dict) or len(job.get("env", {})) > 64:
        raise ValueError("invalid environment")
    job["timeout"] = max(1, min(int(job.get("timeout", 900)), 3600))
    cache = job.get("cache")
    if cache is not None:
        paths = cache.get("paths", []) if isinstance(cache, dict) else None
        if paths is None or not isinstance(paths, list) or len(paths) > 16 or not ID.fullmatch(str(cache.get("key", ""))):
            raise ValueError("invalid cache")
        for p in paths:
            if not isinstance(p, str) or not PATHS.fullmatch(p) or p.startswith("/") or ".." in p.split("/"):
                raise ValueError("invalid cache path")
    return job


def build_job_env(job):
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/runner", "USER": "runner", "LANG": "C.UTF-8", "CI": "true"}
    for k, v in job.get("env", {}).items():
        v = str(v)[:4096]
        if (isinstance(k, str) and ENV_KEY.fullmatch(k) and k not in env and "\n" not in v and "\0" not in v
                and not k.startswith(("AWS_", "CONTAINER_"))):
            env[k] = v
    return env


def docker_run_argv(cfg, name, job, work, script_path, env_path, memory_mb=None):
    """The sandbox profile. Everything here is deliberate; tests pin it so it cannot silently weaken."""
    mem = f"{memory_mb or cfg.job_memory_mb}m"
    return ["docker", "run", "-d", "--name", name, "--runtime", cfg.runtime,
            "--user", f"{cfg.job_uid}:{cfg.job_uid}", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only",
            "--tmpfs", "/tmp:rw,exec,nosuid,size=1g",
            "--tmpfs", f"/home/runner:rw,nosuid,uid={cfg.job_uid},gid={cfg.job_uid},mode=0755,size=256m",
            "-v", f"{work}:/home/runner/work:rw", "-v", f"{script_path}:/ci/job.sh:ro",
            "-w", "/home/runner/work", "--pids-limit", "1024", "--memory", mem, "--memory-swap", mem,
            "--cpus", str(cfg.job_cpus), "--env-file", env_path, "--label", f"ci.job={job['job_id']}",
            "--stop-timeout", "1", cfg.image, "bash", "/ci/job.sh"]


# ------------------------------------------------------------------ AWS and Docker adapters
class LambdaError(Exception):
    def __init__(self, error_type, message):
        super().__init__(f"{error_type}: {message}")
        self.permanent = error_type in PERMANENT


class AwsBackend:
    def __init__(self, cfg, instance_id):
        import boto3
        self.cfg, self.instance_id = cfg, instance_id
        self.sqs, self.lam = boto3.client("sqs"), boto3.client("lambda")
        self.cw, self.asg = boto3.client("cloudwatch"), boto3.client("autoscaling")

    def receive(self, n, wait):
        r = self.sqs.receive_message(
            QueueUrl=self.cfg.queue_url, MaxNumberOfMessages=n, WaitTimeSeconds=wait,
            VisibilityTimeout=self.cfg.visibility, AttributeNames=["ApproximateReceiveCount", "SentTimestamp"])
        return [{"handle": m["ReceiptHandle"], "body": m["Body"], "id": m["MessageId"],
                 "receive_count": int(m["Attributes"].get("ApproximateReceiveCount", "1")),
                 "sent_ms": int(m["Attributes"].get("SentTimestamp", "0"))} for m in r.get("Messages", [])]

    def delete(self, m):
        self.sqs.delete_message(QueueUrl=self.cfg.queue_url, ReceiptHandle=m["handle"])

    def set_visibility(self, m, seconds):
        self.sqs.change_message_visibility(QueueUrl=self.cfg.queue_url, ReceiptHandle=m["handle"], VisibilityTimeout=seconds)

    def invoke(self, fn, payload):
        r = self.lam.invoke(FunctionName=fn, Payload=json.dumps(payload).encode())
        body = json.loads(r["Payload"].read() or b"{}")
        if r.get("FunctionError"):
            raise LambdaError(body.get("errorType", "Error"), body.get("errorMessage", ""))
        return body

    def put_metrics(self, data):
        for i in range(0, len(data), 1000):
            self.cw.put_metric_data(Namespace=self.cfg.namespace, MetricData=data[i:i + 1000])

    def lifecycle(self, action):
        kw = dict(AutoScalingGroupName=self.cfg.asg, LifecycleHookName=self.cfg.hook, InstanceId=self.instance_id)
        if action == "heartbeat":
            self.asg.record_lifecycle_action_heartbeat(**kw)
        else:
            self.asg.complete_lifecycle_action(LifecycleActionResult="CONTINUE", **kw)


class Docker:
    def run(self, argv):
        return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=120).stdout.strip()

    def waiter(self, cid):
        return subprocess.Popen(["docker", "wait", cid], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

    def logs(self, cid):
        return subprocess.Popen(["docker", "logs", "-f", cid], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def kill(self, cid):
        subprocess.run(["docker", "kill", cid], capture_output=True, timeout=30)

    def rm(self, cid):
        subprocess.run(["docker", "rm", "-f", cid], capture_output=True, timeout=60)

    def ensure_ready(self, cfg):
        info = subprocess.run(["docker", "info", "--format", "{{json .Runtimes}}"], capture_output=True, text=True, timeout=30)
        if info.returncode or cfg.runtime not in json.loads(info.stdout or "{}"):
            raise SystemExit(f"docker runtime {cfg.runtime!r} is not available; refusing to run untrusted jobs without it")
        if subprocess.run(["docker", "image", "inspect", cfg.image], capture_output=True).returncode:
            subprocess.run(["docker", "pull", "-q", cfg.image], check=True, timeout=900)


class Imds:
    """EC2 metadata (IMDSv2) for the interruption signals. Reachable by the agent only (hop limit 1)."""
    base = "http://169.254.169.254/latest"

    def __init__(self):
        self._token, self._exp = None, 0

    def get(self, path):
        try:
            if time.time() > self._exp:
                req = urllib.request.Request(self.base + "/api/token", method="PUT",
                                             headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"})
                self._token, self._exp = urllib.request.urlopen(req, timeout=2).read().decode(), time.time() + 20000
            req = urllib.request.Request(self.base + "/meta-data/" + path, headers={"X-aws-ec2-metadata-token": self._token})
            return urllib.request.urlopen(req, timeout=2).read().decode()
        except urllib.error.HTTPError:
            return None
        except Exception:
            return None


# ------------------------------------------------------------------ the agent
class Preempted(Exception):
    pass


class Lost(Exception):
    pass


class Job:
    def __init__(self, msg, job_id, owner, attempt):
        self.msg, self.job_id, self.owner, self.attempt = msg, job_id, owner, attempt
        self.preempt, self.lost, self.stop_hb = threading.Event(), threading.Event(), threading.Event()


class Agent:
    def __init__(self, cfg, backend, docker, instance_id="i-local", imds=None, slots=1, demote=True):
        self.cfg, self.be, self.docker, self.iid, self.imds = cfg, backend, docker, instance_id, imds
        self.total, self.busy, self.jobs = slots, 0, {}
        self.lock, self.stop, self.draining = threading.Lock(), threading.Event(), threading.Event()
        self.drain_reason, self.deadline = None, None
        self.samples = collections.defaultdict(list)
        self.demote = demote and os.getuid() == 0

    # -------- control plane helpers
    def control(self, op, envelope, job, **kw):
        return self.be.invoke(self.cfg.control_fn, {"op": op, "envelope": envelope, "attempt": job.attempt,
                                                    "task_arn": job.owner, **kw})

    def broker(self, envelope, op, **kw):
        r = self.be.invoke(self.cfg.broker_fn, {"envelope": envelope, "op": op, **kw})
        if isinstance(r, dict) and r.get("error"):
            raise RuntimeError(f"cache broker refused: {r['error']}")
        return r

    def record(self, name, value):
        with self.lock:
            self.samples[name].append(value)

    # -------- main loop
    def run(self):
        threads = [threading.Thread(target=self._monitor, daemon=True), threading.Thread(target=self._metrics_loop, daemon=True)]
        [t.start() for t in threads]
        log.info("agent up: instance=%s slots=%s runtime=%s image=%s", self.iid, self.total, self.cfg.runtime, self.cfg.image)
        while not self.draining.is_set() and not self.stop.is_set():
            with self.lock:
                free = self.total - self.busy
            if free <= 0:
                self.stop.wait(0.1)
                continue
            try:
                msgs = self.be.receive(min(free, 10), self.cfg.poll_wait)
            except Exception:
                log.exception("receive failed")
                self.stop.wait(2)
                continue
            for m in msgs:
                with self.lock:
                    self.busy += 1
                threading.Thread(target=self._job_thread, args=(m, time.time()), daemon=True).start()
        self._drain()

    def _job_thread(self, msg, received):
        try:
            self.handle(msg, received)
        except Exception:
            log.exception("job handling failed; message will be redelivered")
        finally:
            with self.lock:
                self.busy -= 1

    def _drain(self):
        log.info("draining (%s)", self.drain_reason)
        last_beat = time.time()
        while True:
            with self.lock:
                busy, jobs = self.busy, list(self.jobs.values())
            if not busy:
                break
            if self.deadline and time.time() >= self.deadline:
                log.warning("drain deadline reached: preempting %d job(s)", len(jobs))
                [j.preempt.set() for j in jobs]
            if self.drain_reason == "scale-in" and time.time() - last_beat > 120:
                last_beat = time.time()
                try:
                    self.be.lifecycle("heartbeat")
                except Exception:
                    log.exception("lifecycle heartbeat failed")
            time.sleep(0.5)
        self.flush_metrics()
        if self.drain_reason == "scale-in":
            try:
                self.be.lifecycle("complete")
            except Exception:
                log.exception("completing lifecycle action failed")

    def begin_drain(self, reason, deadline=None):
        if reason == "spot" or not self.draining.is_set():
            self.drain_reason = reason
        if deadline and (self.deadline is None or deadline < self.deadline):
            self.deadline = deadline
        self.draining.set()

    def _monitor(self):
        while not self.stop.is_set():
            if self.imds:
                if self.imds.get("spot/instance-action"):
                    self.begin_drain("spot", time.time() + self.cfg.spot_grace)
                elif self.imds.get("autoscaling/target-lifecycle-state") == "Terminated":
                    self.begin_drain("scale-in")
            self.stop.wait(5)

    # -------- metrics (raw values keep CloudWatch percentiles, e.g. p99 start latency)
    def flush_metrics(self):
        with self.lock:
            samples, self.samples = self.samples, collections.defaultdict(list)
        data = []
        for name, values in samples.items():
            step = 10
            while True:
                counts = collections.Counter(round(v / step) * step for v in values)
                if len(counts) <= 150:
                    break
                step *= 4
            unit = "Count" if name.startswith("Jobs") else "Milliseconds"
            data.append({"MetricName": name, "Values": [float(k) for k in counts], "Counts": [float(c) for c in counts.values()], "Unit": unit})
        if data:
            try:
                self.be.put_metrics(data)
            except Exception:
                log.exception("metric publish failed")

    def _metrics_loop(self):
        while not self.stop.wait(30):
            self.flush_metrics()

    # -------- one job
    def handle(self, msg, received):
        try:
            body = json.loads(msg["body"])
            envelope = {"job": body["job"], "sig": body["sig"]}
            pre = json.loads(envelope["job"])
            job_id = pre["job_id"]
            if not isinstance(job_id, str) or not ID.fullmatch(job_id):
                raise ValueError("bad job id")
        except (ValueError, KeyError, TypeError):
            log.error("discarding malformed message %s", msg.get("id"))
            self.be.delete(msg)
            return
        job = Job(msg, job_id, f"{self.iid}:{uuid.uuid4().hex[:8]}", max(0, msg["receive_count"] - 1))
        t0 = time.time()
        try:
            claim = self.control("claim_pull", envelope, job)
        except LambdaError as e:
            if e.permanent:
                log.error("job %s rejected by control plane (%s); discarding", job_id, e)
                self.be.delete(msg)
                return
            raise
        if claim.get("state") == "done":
            self.be.delete(msg)
            return
        if claim.get("state") != "claimed":
            self.be.set_visibility(msg, 30)          # another agent owns a live lease
            return
        claim_ms = (time.time() - t0) * 1000
        with self.lock:
            self.jobs[job_id] = job
        hb = threading.Thread(target=self._heartbeat, args=(job, envelope), daemon=True)
        hb.start()

        def stop_heartbeat():
            # Must finish before handing a job back: a late heartbeat would re-extend the lease and the
            # message visibility and silently undo the release.
            job.stop_hb.set()
            hb.join(timeout=15)

        try:
            self._execute(job, envelope, pre, msg, received, claim_ms)
        except Preempted:
            log.warning("job %s preempted; handing it back", job_id)
            stop_heartbeat()
            for call in (lambda: self.control("release", envelope, job), lambda: self.be.set_visibility(msg, 0)):
                try:
                    call()
                except Exception:
                    log.exception("hand-back step failed")
        except Lost:
            log.warning("job %s lost its lease; another agent owns it", job_id)
        finally:
            stop_heartbeat()
            with self.lock:
                self.jobs.pop(job_id, None)

    def _heartbeat(self, job, envelope):
        while not job.stop_hb.wait(self.cfg.heartbeat_s) and not job.lost.is_set():
            try:
                self.be.set_visibility(job.msg, self.cfg.visibility)
                if self.control("heartbeat", envelope, job).get("state") == "lost":
                    job.lost.set()
            except Exception:
                log.exception("heartbeat failed")

    def _execute(self, job, envelope, pre, msg, received, claim_ms):
        started_at = time.time()
        try:
            spec = validate(pre)
        except ValueError as e:
            self._finish(job, envelope, msg, {"job_id": job.job_id, "tier": pre.get("tier"), "exit": 125,
                                              "error": f"invalid job: {e}"}, f"invalid job: {e}".encode())
            return
        root = os.path.join(self.cfg.workdir_root, job.job_id + "-" + job.owner.split(":")[1])
        work, ctl = os.path.join(root, "work"), os.path.join(root, "ctl")
        os.makedirs(work), os.makedirs(ctl)
        if os.getuid() == 0:
            os.chown(work, self.cfg.job_uid, self.cfg.job_uid)
        else:
            os.chmod(work, 0o777)             # developer machines only; hosts always run the agent as root
        cid = None
        try:
            script, envfile = os.path.join(ctl, "job.sh"), os.path.join(ctl, "env")
            with open(script, "w") as f:
                f.write(spec["script"])
            fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write("".join(f"{k}={v}\n" for k, v in build_job_env(spec).items()))
            t_cache = time.time()
            self._restore_cache(envelope, spec, work)
            cache_ms = (time.time() - t_cache) * 1000
            self._check(job)
            t_run = time.time()
            name = f"ci-{job.job_id[:24]}-{job.owner.split(':')[1]}"
            cid = self.docker.run(docker_run_argv(self.cfg, name, spec, work, script, envfile))
            running_at = time.time()
            timings = {"queue_wait_ms": round(received * 1000 - msg["sent_ms"]), "claim_ms": round(claim_ms),
                       "cache_restore_ms": round(cache_ms), "container_start_ms": round((running_at - t_run) * 1000),
                       "submit_to_running_ms": round(running_at * 1000 - msg["sent_ms"])}
            for k, name_ in (("submit_to_running_ms", "JobStartLatency"), ("queue_wait_ms", "QueueWait"),
                             ("container_start_ms", "ContainerStart")):
                self.record(name_, timings[k])
            code, output = self._supervise(job, spec, cid, work)
            if code == 0:
                self._save_cache(envelope, spec, work)
            self.record("JobsFinished", 1)
            result = {"job_id": job.job_id, "tier": spec["tier"], "exit": int(code), "attempt": job.attempt,
                      "duration_s": round(time.time() - running_at, 2), "host": self.iid, "timings": timings}
            self._finish(job, envelope, msg, result, output)
        finally:
            if cid:
                self.docker.rm(cid)
            shutil.rmtree(root, ignore_errors=True)

    def _check(self, job):
        if job.lost.is_set():
            raise Lost()
        if job.preempt.is_set():
            raise Preempted()

    def _supervise(self, job, spec, cid, work):
        logs = self.docker.logs(cid)
        chunks, size = collections.deque(), [0]

        def drain():
            while True:
                c = logs.stdout.read(65536)
                if not c:
                    return
                chunks.append(c)
                size[0] += len(c)
                while size[0] > self.cfg.max_out and chunks:
                    size[0] -= len(chunks.popleft())

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        waiter, deadline, next_du, note = self.docker.waiter(cid), time.time() + spec["timeout"], time.time() + 10, b""
        code = None
        while code is None:
            if waiter.poll() is not None:
                code = int((waiter.stdout.read() or "125").strip() or 125)
                break
            if job.lost.is_set() or job.preempt.is_set():
                self.docker.kill(cid)
                raise Lost() if job.lost.is_set() else Preempted()
            if time.time() > deadline:
                self.docker.kill(cid)
                code, note = 124, b"\n[ci] job timed out\n"
            elif time.time() > next_du:
                next_du = time.time() + 10
                if self._du(work) > self.cfg.max_workdir:
                    self.docker.kill(cid)
                    code, note = 125, b"\n[ci] workspace exceeded its size limit\n"
            time.sleep(0.2)
        reader.join(timeout=10)
        return code, b"".join(chunks) + note

    @staticmethod
    def _du(path):
        try:
            return int(subprocess.run(["du", "-sb", path], capture_output=True, text=True, timeout=8).stdout.split()[0])
        except Exception:
            return 0

    # -------- cache (host side; the job container never sees a URL)
    def _demote(self):
        if self.demote:
            os.setgroups([])
            os.setgid(self.cfg.job_uid)
            os.setuid(self.cfg.job_uid)

    def _restore_cache(self, envelope, spec, work):
        if "cache" not in spec:
            return
        try:
            r = self.broker(envelope, "get")
            if not r.get("url"):
                return
            with urllib.request.urlopen(r["url"], timeout=120) as s:
                data = s.read(self.cfg.max_cache + 1)
            if len(data) > self.cfg.max_cache or hashlib.sha256(data).hexdigest() != r["sha256"]:
                log.error("cache integrity check failed for %s", r.get("key"))
                return
            subprocess.run(["tar", "-x", "--no-same-owner", "--no-same-permissions", "-C", work, "-f", "-"], input=data,
                           preexec_fn=self._demote, check=True, timeout=300)
        except Exception:
            log.exception("cache restore failed; continuing without cache")

    def _save_cache(self, envelope, spec, work):
        paths = spec.get("cache", {}).get("paths", [])
        if not paths:
            return
        try:
            data = subprocess.run(["tar", "-c", "-C", work, "-f", "-", "--"] + paths, capture_output=True,
                                  preexec_fn=self._demote, timeout=300).stdout
            if not data or len(data) > self.cfg.max_cache:
                return
            r = self.broker(envelope, "put", sha256=hashlib.sha256(data).hexdigest(), size=len(data))
            req = urllib.request.Request(r["url"], data=data, method="PUT", headers=r["headers"])
            urllib.request.urlopen(req, timeout=300).close()
        except urllib.error.HTTPError as e:
            if e.code not in (409, 412):          # 412 = entry already exists (write-once): fine
                log.warning("cache write failed: HTTP %s", e.code)
        except Exception:
            log.exception("cache write failed")

    # -------- results
    def _finish(self, job, envelope, msg, result, output):
        urls = self.control("result_urls", envelope, job)
        for url, body, ctype in ((urls["result_url"], json.dumps(result).encode(), "application/json"),
                                 (urls["log_url"], output, "text/plain")):
            urllib.request.urlopen(urllib.request.Request(url, data=body, method="PUT", headers={"Content-Type": ctype}), timeout=120).close()
        self.control("finish", envelope, job, result=result)
        self.be.delete(msg)
        log.info("job %s tier=%s exit=%s", job.job_id, result.get("tier"), result["exit"])


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config()
    imds = Imds()
    iid = imds.get("instance-id") or os.uname().nodename
    docker = Docker()
    docker.ensure_ready(cfg)
    ncpu, mem_mb = os.cpu_count() or 1, int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1048576)
    os.makedirs(cfg.workdir_root, exist_ok=True)
    agent = Agent(cfg, AwsBackend(cfg, iid), docker, iid, imds, compute_slots(cfg, ncpu, mem_mb))
    signal.signal(signal.SIGTERM, lambda *_: agent.begin_drain("signal"))
    signal.signal(signal.SIGINT, lambda *_: agent.begin_drain("signal"))
    agent.run()
    agent.stop.set()


if __name__ == "__main__":
    main()
