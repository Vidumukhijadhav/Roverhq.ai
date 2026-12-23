import io, json, os, tempfile, threading, time, unittest
from unittest import mock

from helpers import load

host = load("host_agent_mod", "agent/host_agent.py", {})


class FakeWaiter:
    def __init__(self, code):
        self.code, self.stdout = code, io.StringIO(f"{code}\n")

    def poll(self):
        return None if self.code is None else 0


class FakeDocker:
    def __init__(self, code=0):
        self.code, self.argvs, self.killed, self.removed = code, [], [], []

    def run(self, argv):
        self.argvs.append(argv)
        return "cid1"

    def waiter(self, cid):
        return FakeWaiter(self.code)

    def logs(self, cid):
        return mock.Mock(stdout=io.BytesIO(b"hello\n"))

    def kill(self, cid):
        self.killed.append(cid)

    def rm(self, cid):
        self.removed.append(cid)


class FakeBackend:
    def __init__(self, claim="claimed", heartbeat="ok", claim_error=None):
        self.claim, self.hb, self.claim_error = claim, heartbeat, claim_error
        self.ops, self.deleted, self.visibility, self.metrics = [], [], [], []

    def invoke(self, fn, payload):
        op = payload.get("op")
        self.ops.append((fn, op, payload))
        if op == "claim_pull":
            if self.claim_error:
                raise self.claim_error
            return {"state": self.claim}
        if op == "heartbeat":
            return {"state": self.hb}
        if op == "result_urls":
            return {"result_url": "https://s3/r", "log_url": "https://s3/l"}
        return {"state": "done"}

    def delete(self, m):
        self.deleted.append(m["id"])

    def set_visibility(self, m, s):
        self.visibility.append((m["id"], s))

    def put_metrics(self, data):
        self.metrics.extend(data)

    def op_names(self):
        return [o[1] for o in self.ops]


def job(**kw):
    j = {"job_id": "job1", "tenant": "acme", "repo": "demo", "tier": "untrusted", "scope": "pr-1",
         "script": "echo hi", "env": {}, "timeout": 30, "exp": int(time.time()) + 600}
    j.update(kw)
    return j


def message(**kw):
    return {"id": "m1", "handle": "h", "receive_count": 1, "sent_ms": int(time.time() * 1000) - 50,
            "body": json.dumps({"job": json.dumps(job(**kw)), "sig": "x" * 64})}


class AgentFlowTest(unittest.TestCase):
    def make(self, backend=None, docker=None, **cfgkw):
        self.tmp = tempfile.mkdtemp()
        env = {"CONTROL_FUNCTION": "control", "BROKER_FUNCTION": "broker", "RUNNER_IMAGE": "img:1",
               "WORKDIR_ROOT": self.tmp, "JOB_RUNTIME": "runsc"}
        cfg = host.Config(env)
        cfg.heartbeat_s = cfgkw.get("heartbeat_s", 30)
        self.be, self.dk = backend or FakeBackend(), docker or FakeDocker()
        return host.Agent(cfg, self.be, self.dk, "i-1", slots=2)

    def run_handle(self, agent, msg=None):
        with mock.patch.object(host.urllib.request, "urlopen") as up:
            agent.handle(msg or message(), time.time())
        return up

    def test_happy_path_runs_container_reports_and_deletes(self):
        agent = self.make()
        up = self.run_handle(agent)
        self.assertEqual(self.be.op_names(), ["claim_pull", "result_urls", "finish"])
        finish = [o for o in self.be.ops if o[1] == "finish"][0][2]
        self.assertEqual(finish["result"]["exit"], 0)
        self.assertIn("submit_to_running_ms", finish["result"]["timings"])
        self.assertEqual(self.be.deleted, ["m1"])
        self.assertEqual(len(self.dk.argvs), 1)
        self.assertEqual(up.call_count, 2)                      # result + log uploads
        self.assertEqual(self.dk.removed, ["cid1"])
        self.assertIn("JobStartLatency", agent.samples)

    def test_lease_held_elsewhere_leaves_message_and_runs_nothing(self):
        agent = self.make(FakeBackend(claim="busy"))
        self.run_handle(agent)
        self.assertEqual(self.be.deleted, [])
        self.assertEqual(self.be.visibility, [("m1", 30)])
        self.assertEqual(self.dk.argvs, [])

    def test_already_done_job_is_deleted_not_rerun(self):
        agent = self.make(FakeBackend(claim="done"))
        self.run_handle(agent)
        self.assertEqual(self.be.deleted, ["m1"])
        self.assertEqual(self.dk.argvs, [])

    def test_job_rejected_by_control_plane_is_discarded(self):
        agent = self.make(FakeBackend(claim_error=host.LambdaError("PermissionError", "bad job signature")))
        self.run_handle(agent)
        self.assertEqual(self.be.deleted, ["m1"])
        self.assertEqual(self.dk.argvs, [])

    def test_transient_control_error_keeps_message_for_redelivery(self):
        agent = self.make(FakeBackend(claim_error=host.LambdaError("ThrottlingException", "slow down")))
        with self.assertRaises(host.LambdaError):
            self.run_handle(agent)
        self.assertEqual(self.be.deleted, [])

    def test_malformed_message_is_discarded(self):
        agent = self.make()
        self.run_handle(agent, {"id": "m9", "handle": "h", "receive_count": 1, "sent_ms": 0, "body": "not json"})
        self.assertEqual(self.be.deleted, ["m9"])

    def test_invalid_job_reports_failure_without_starting_a_container(self):
        agent = self.make()
        self.run_handle(agent, message(cache={"key": "k", "paths": ["../etc"]}))
        self.assertEqual(self.dk.argvs, [])
        finish = [o for o in self.be.ops if o[1] == "finish"][0][2]
        self.assertEqual(finish["result"]["exit"], 125)

    def test_timeout_kills_the_container(self):
        agent = self.make(docker=FakeDocker(code=None))
        self.run_handle(agent, message(timeout=1))
        self.assertEqual(self.dk.killed, ["cid1"])
        finish = [o for o in self.be.ops if o[1] == "finish"][0][2]
        self.assertEqual(finish["result"]["exit"], 124)

    def test_preemption_releases_lease_and_requeues_immediately(self):
        agent = self.make(docker=FakeDocker(code=None))
        t = threading.Thread(target=self.run_handle, args=(agent,))
        t.start()
        for _ in range(100):
            if agent.jobs and self.dk.argvs:
                break
            time.sleep(0.02)
        agent.jobs["job1"].preempt.set()
        t.join(5)
        self.assertIn("release", self.be.op_names())
        self.assertIn(("m1", 0), self.be.visibility)
        self.assertEqual(self.be.deleted, [])
        self.assertEqual(self.dk.killed, ["cid1"])

    def test_lost_lease_stops_job_and_writes_no_result(self):
        agent = self.make(FakeBackend(heartbeat="lost"), FakeDocker(code=None), heartbeat_s=0.05)
        with mock.patch.object(host.urllib.request, "urlopen") as up:
            agent.handle(message(), time.time())
        self.assertEqual(self.dk.killed, ["cid1"])
        self.assertNotIn("finish", self.be.op_names())
        self.assertEqual(self.be.deleted, [])
        up.assert_not_called()

    def test_workspace_removed_after_job(self):
        agent = self.make()
        self.run_handle(agent)
        self.assertEqual(os.listdir(self.tmp), [])


class SandboxProfileTest(unittest.TestCase):
    def argv(self, **env):
        cfg = host.Config({"RUNNER_IMAGE": "img:1", **env})
        return cfg, host.docker_run_argv(cfg, "n", job(), "/w", "/c/job.sh", "/c/env")

    def test_hardening_flags_are_present(self):
        _, a = self.argv()
        joined = " ".join(a)
        for flag in ("--runtime runsc", "--cap-drop ALL", "--security-opt no-new-privileges", "--read-only",
                     "--pids-limit", "--memory-swap", "--user 20000:20000"):
            self.assertIn(flag, joined)

    def test_nothing_dangerous_is_exposed(self):
        _, a = self.argv()
        joined = " ".join(a)
        for bad in ("--privileged", "docker.sock", "--network host", "--pid host", "--cap-add", "AWS_"):
            self.assertNotIn(bad, joined)
        self.assertEqual(a[-3:], ["img:1", "bash", "/ci/job.sh"])

    def test_script_is_mounted_read_only(self):
        _, a = self.argv()
        self.assertIn("/c/job.sh:/ci/job.sh:ro", a)

    def test_agent_refuses_to_run_without_gvisor(self):
        cfg = host.Config({"RUNNER_IMAGE": "img:1"})
        out = mock.Mock(returncode=0, stdout='{"runc": {}}')
        with mock.patch.object(host.subprocess, "run", return_value=out):
            with self.assertRaises(SystemExit):
                host.Docker().ensure_ready(cfg)


class HelpersTest(unittest.TestCase):
    def test_rejects_cache_traversal_and_bad_ids(self):
        with self.assertRaises(ValueError):
            host.validate(job(cache={"key": "k", "paths": ["../x"]}))
        with self.assertRaises(ValueError):
            host.validate(job(tenant="../victim"))
        with self.assertRaises(ValueError):
            host.validate(job(tier="admin"))

    def test_job_env_drops_credentials_and_multiline_values(self):
        env = host.build_job_env(job(env={"AWS_SECRET_ACCESS_KEY": "s", "CONTAINER_X": "1", "HOME": "/evil",
                                          "OK": "1", "BAD": "a\nb"}))
        self.assertEqual(env["HOME"], "/home/runner")
        self.assertEqual(env["OK"], "1")
        for k in ("AWS_SECRET_ACCESS_KEY", "CONTAINER_X", "BAD"):
            self.assertNotIn(k, env)

    def test_slots_follow_cpu_overcommit_and_memory(self):
        cfg = host.Config({"JOB_CPUS": "1", "JOB_MEMORY_MB": "1024", "CPU_OVERCOMMIT": "2"})
        self.assertEqual(host.compute_slots(cfg, 8, 64000), 16)       # cpu bound
        self.assertEqual(host.compute_slots(cfg, 8, 8192), 7)         # memory bound
        self.assertEqual(host.compute_slots(host.Config({"SLOTS": "3"}), 64, 999999), 3)

    def test_metrics_keep_distribution_and_stay_under_cloudwatch_limit(self):
        agent = host.Agent(host.Config({}), FakeBackend(), FakeDocker())
        for i in range(5000):
            agent.record("JobStartLatency", 100 + i * 7)
        agent.flush_metrics()
        d = agent.be.metrics[0]
        self.assertLessEqual(len(d["Values"]), 150)
        self.assertEqual(sum(d["Counts"]), 5000)

    def test_spot_notice_starts_drain_with_deadline(self):
        agent = host.Agent(host.Config({}), FakeBackend(), FakeDocker())
        agent.begin_drain("scale-in")
        agent.begin_drain("spot", time.time() + 90)
        self.assertEqual(agent.drain_reason, "spot")
        self.assertIsNotNone(agent.deadline)


if __name__ == "__main__":
    unittest.main()
