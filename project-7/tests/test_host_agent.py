import time, unittest
from unittest import mock

from helpers import client_error, load

ENV = {"SQS_URL": "q", "RESULTS_BUCKET": "b", "JOBS_TABLE": "t", "BROKER_FUNCTION": "f", "SLOTS": "1"}


def job(**kw):
    j = {"job_id": "j1", "tenant": "acme", "repo": "demo", "tier": "untrusted", "scope": "pr-7",
         "script": "make", "env": {"A": "1"}, "timeout": 60, "exp": int(time.time()) + 600,
         "cache": {"key": "k1", "paths": [".cache", "node_modules"]}}
    j.update(kw)
    return j


class HostValidateTest(unittest.TestCase):
    def setUp(self):
        self.a = load("host_agent", "host/agent.py", ENV)

    def test_accepts_valid_job(self):
        self.assertEqual(self.a.validate(job())["cache"]["paths"], [".cache", "node_modules"])

    def test_rejects_path_traversal_and_absolute_paths(self):
        for bad in ["../x", "/etc", "a/../../b", "a b"]:
            with self.assertRaises(ValueError, msg=bad):
                self.a.validate(job(cache={"key": "k", "paths": [bad]}))

    def test_rejects_bad_identifiers_and_tier(self):
        for over in [{"tenant": "../x"}, {"repo": ""}, {"tier": "admin"}, {"scope": "a/b"}]:
            with self.assertRaises(ValueError, msg=over):
                self.a.validate(job(**over))

    def test_timeout_clamped(self):
        self.assertEqual(self.a.validate(job(timeout=10 ** 9))["timeout"], 3600)


class HostClaimTest(unittest.TestCase):
    def setUp(self):
        self.a = load("host_agent_claim", "host/agent.py", ENV)
        self.a.ddb = mock.MagicMock()

    def test_claim_succeeds(self):
        self.assertEqual(self.a.claim("j1", 60), "claimed")

    def test_duplicate_of_finished_job_is_dropped(self):
        self.a.ddb.update_item.side_effect = client_error("ConditionalCheckFailedException")
        self.a.ddb.get_item.return_value = {"Item": {"status": {"S": "done"}}}
        self.assertEqual(self.a.claim("j1", 60), "done")

    def test_job_running_elsewhere_is_busy(self):
        self.a.ddb.update_item.side_effect = client_error("ConditionalCheckFailedException")
        self.a.ddb.get_item.return_value = {"Item": {"status": {"S": "running"}}}
        self.assertEqual(self.a.claim("j1", 60), "busy")

    def test_lease_shorter_than_sqs_visibility(self):
        self.a.claim("j1", self.a.MAX_TIMEOUT)
        vals = self.a.ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
        lease_len = int(vals[":lease"]["N"]) - int(vals[":now"]["N"])
        self.assertLess(lease_len, self.a.MAX_TIMEOUT + 300)


if __name__ == "__main__":
    unittest.main()
