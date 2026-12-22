import hashlib, hmac, json, time, unittest, uuid
from unittest import mock

from helpers import client_error, load

ENV = {"QUEUE_URL": "q", "JOBS_TABLE": "t", "SECRET_ARN": "s", "PROTECTED_BRANCHES": "main,release"}


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.api = load("api_lambda", "api/lambda_function.py", ENV)
        self.api._secrets = {"webhook_secret": "whsec", "job_key": "jobkey"}
        self.api.sqs = mock.MagicMock()
        self.api.ddb = mock.MagicMock()

    def payload(self, **kw):
        p = {"tenant": "acme", "repo": "demo", "ref": "refs/heads/main", "is_fork": False, "script": "make",
             "ts": int(time.time()), "delivery_id": uuid.uuid4().hex}
        p.update(kw)
        return p

    def call(self, payload, secret="whsec"):
        body = json.dumps(payload)
        sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        return self.api.handler({"body": body, "headers": {"X-Signature": sig}}, None)

    def sent(self):
        env = json.loads(self.api.sqs.send_message.call_args.kwargs["MessageBody"])
        return env, json.loads(env["job"])

    def test_bad_signature_rejected(self):
        r = self.call(self.payload(), secret="wrong")
        self.assertEqual(r["statusCode"], 401)
        self.api.sqs.send_message.assert_not_called()

    def test_protected_branch_non_fork_is_trusted(self):
        self.assertEqual(self.call(self.payload())["statusCode"], 202)
        self.assertEqual(self.sent()[1]["tier"], "trusted")

    def test_fork_on_protected_ref_is_untrusted(self):
        self.call(self.payload(is_fork=True))
        self.assertEqual(self.sent()[1]["tier"], "untrusted")

    def test_missing_is_fork_defaults_to_untrusted(self):
        p = self.payload()
        del p["is_fork"]
        self.call(p)
        self.assertEqual(self.sent()[1]["tier"], "untrusted")

    def test_caller_cannot_choose_tier(self):
        self.call(self.payload(ref="refs/heads/feature", tier="trusted", scope="trusted"))
        job = self.sent()[1]
        self.assertEqual(job["tier"], "untrusted")
        self.assertNotEqual(job["scope"], "trusted")

    def test_untrusted_scopes_are_isolated(self):
        self.call(self.payload(ref="refs/heads/a"))
        s1 = self.sent()[1]["scope"]
        self.call(self.payload(ref="refs/heads/b"))
        s2 = self.sent()[1]["scope"]
        self.call(self.payload(ref="refs/heads/x", pr="7"))
        s3 = self.sent()[1]["scope"]
        self.assertEqual(len({s1, s2, s3}), 3)
        self.assertEqual(s3, "pr-7")

    def test_stale_timestamp_rejected(self):
        self.assertEqual(self.call(self.payload(ts=int(time.time()) - 3600))["statusCode"], 401)

    def test_duplicate_delivery_rejected(self):
        self.api.ddb.put_item.side_effect = client_error("ConditionalCheckFailedException")
        self.assertEqual(self.call(self.payload())["statusCode"], 409)
        self.api.sqs.send_message.assert_not_called()

    def test_job_is_signed_with_control_plane_key(self):
        self.call(self.payload())
        env, _ = self.sent()
        expected = hmac.new(b"jobkey", env["job"].encode(), hashlib.sha256).hexdigest()
        self.assertEqual(env["sig"], expected)

    def test_bad_cache_path_rejected(self):
        for bad in ["../etc", "/abs", "a/../../b"]:
            r = self.call(self.payload(cache={"key": "k", "paths": [bad]}))
            self.assertEqual(r["statusCode"], 400, bad)

    def test_bad_tenant_rejected(self):
        self.assertEqual(self.call(self.payload(tenant="../x"))["statusCode"], 400)

    def test_timeout_clamped(self):
        self.call(self.payload(timeout=999999))
        self.assertEqual(self.sent()[1]["timeout"], 3600)

    def test_oversized_sqs_envelope_is_rejected_before_delivery_record(self):
        response = self.call(self.payload(script='"' * 140_000))
        self.assertEqual(response["statusCode"], 413)
        self.api.ddb.put_item.assert_not_called()
        self.api.sqs.send_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
