import hashlib, hmac, json, time, unittest
from unittest import mock

from helpers import client_error, load

CONTROL_ENV = {"JOBS_TABLE": "table", "BUCKET": "bucket", "SECRET_ARN": "secret"}


def signed_job(job_key="secret"):
    job = {"job_id": "job-1", "tenant": "acme", "repo": "demo", "tier": "untrusted",
           "scope": "pr-1", "script": "echo ok", "env": {}, "timeout": 60,
           "exp": int(time.time()) + 600}
    encoded = json.dumps(job, sort_keys=True, separators=(",", ":"))
    signature = hmac.new(job_key.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    return {"job": encoded, "sig": signature}


class ControlSignatureTest(unittest.TestCase):
    def setUp(self):
        self.control = load("control_sig", "control/lambda_function.py", CONTROL_ENV)
        self.control._secrets = {"job_key": "secret"}

    def test_accepts_a_signature_issued_by_api(self):
        self.assertEqual(self.control.verify(signed_job())["job_id"], "job-1")

    def test_rejects_a_signature_not_issued_by_api(self):
        envelope = signed_job()
        envelope["sig"] = "x" * 64
        with self.assertRaises(PermissionError):
            self.control.verify(envelope)

    def test_rejects_stale_attempt(self):
        with self.assertRaisesRegex(PermissionError, "stale"):
            self.control._assert_owner({"attempt": {"N": "2"}, "status": {"S": "running"}}, 1, "task")


class PullLeaseTest(unittest.TestCase):
    """Host-agent mode: leases, takeover and fencing."""
    def setUp(self):
        self.c = load("pull_control", "control/lambda_function.py", CONTROL_ENV)
        self.c.ddb = mock.MagicMock()
        self.job = {"job_id": "job-1", "exp": int(time.time()) + 600, "timeout": 60}

    def test_first_claim_creates_the_job_record(self):
        self.assertEqual(self.c.claim_pull(self.job, 0, "i-1:a"), {"state": "claimed"})
        kwargs = self.c.ddb.put_item.call_args.kwargs
        self.assertEqual(kwargs["ConditionExpression"], "attribute_not_exists(pk)")

    def test_live_lease_held_by_another_agent_is_busy(self):
        self.c.ddb.put_item.side_effect = client_error("ConditionalCheckFailedException")
        self.c.ddb.get_item.return_value = {"Item": {"status": {"S": "running"}}}
        self.c.ddb.update_item.side_effect = client_error("ConditionalCheckFailedException")
        self.assertEqual(self.c.claim_pull(self.job, 0, "i-2:b"), {"state": "busy"})

    def test_expired_lease_can_be_taken_over(self):
        self.c.ddb.put_item.side_effect = client_error("ConditionalCheckFailedException")
        self.c.ddb.get_item.return_value = {"Item": {"status": {"S": "running"}}}
        self.assertEqual(self.c.claim_pull(self.job, 1, "i-2:b"), {"state": "claimed"})
        cond = self.c.ddb.update_item.call_args.kwargs["ConditionExpression"]
        self.assertIn("lease_until < :now", cond)
        self.assertIn("#st <> :done", cond)

    def test_finished_job_is_reported_done_not_rerun(self):
        self.c.ddb.put_item.side_effect = client_error("ConditionalCheckFailedException")
        self.c.ddb.get_item.return_value = {"Item": {"status": {"S": "done"}}}
        self.assertEqual(self.c.claim_pull(self.job, 0, "i-2:b"), {"state": "done"})
        self.c.ddb.update_item.assert_not_called()

    def test_heartbeat_reports_lost_when_taken_over(self):
        self.c.ddb.update_item.side_effect = client_error("ConditionalCheckFailedException")
        self.assertEqual(self.c.heartbeat(self.job, 0, "i-1:a"), {"state": "lost"})

    def test_expired_job_cannot_be_claimed(self):
        with self.assertRaisesRegex(ValueError, "expired"):
            self.c.claim_pull({**self.job, "exp": 1}, 0, "i-1:a")

    def test_zombie_owner_cannot_finish_after_takeover(self):
        item = {"attempt": {"N": "1"}, "status": {"S": "running"}, "task_arn": {"S": "i-2:b"},
                "owner_task_arn": {"S": "i-2:b"}}
        with self.assertRaisesRegex(PermissionError, "own"):
            self.c._assert_owner(item, 1, "i-1:a")
