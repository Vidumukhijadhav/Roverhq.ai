"""The cache-poisoning guarantee, as executable checks."""
import hashlib, hmac, json, time, unittest
from unittest import mock

from helpers import client_error, load

SHA = "a" * 64
BASE = "cache/acme/demo"


class BrokerTest(unittest.TestCase):
    def setUp(self):
        self.b = load("broker_lambda", "broker/lambda_function.py", {"BUCKET": "bkt", "SECRET_ARN": "s"})
        self.b._secrets = {"job_key": "jobkey"}
        self.existing = set()
        self.b.s3 = mock.MagicMock()
        self.b.s3.head_object.side_effect = self._head
        self.b.s3.generate_presigned_url.side_effect = lambda op, Params, ExpiresIn: f"https://s3/{op}/{Params['Key']}"

    def _head(self, Bucket, Key):
        if Key in self.existing:
            return {"ContentLength": 10, "Metadata": {"sha256": SHA}}
        raise client_error("404")

    def envelope(self, tier="untrusted", scope="pr-7", key="k1", **over):
        job = {"job_id": "j1", "tenant": "acme", "repo": "demo", "tier": tier, "scope": scope,
               "script": "x", "env": {}, "timeout": 60, "exp": int(time.time()) + 600,
               "cache": {"key": key, "paths": [".cache"]}}
        job.update(over)
        s = json.dumps(job, sort_keys=True, separators=(",", ":"))
        return {"job": s, "sig": hmac.new(b"jobkey", s.encode(), hashlib.sha256).hexdigest()}

    def call(self, env, op, **kw):
        return self.b.handler({"envelope": env, "op": op, **kw}, None)

    # ---- authenticity ----
    def test_forged_signature_denied(self):
        env = self.envelope()
        env["sig"] = "0" * 64
        self.assertIn("error", self.call(env, "get"))
        self.b.s3.generate_presigned_url.assert_not_called()

    def test_tier_upgrade_by_tampering_denied(self):
        env = self.envelope(tier="untrusted")
        env["job"] = env["job"].replace('"tier":"untrusted"', '"tier":"trusted"')
        self.assertIn("error", self.call(env, "put", sha256=SHA, size=10))
        self.b.s3.generate_presigned_url.assert_not_called()

    def test_expired_job_denied(self):
        self.assertIn("error", self.call(self.envelope(exp=int(time.time()) - 1), "get"))

    # ---- namespace isolation ----
    def test_trusted_job_never_reads_untrusted_entries(self):
        self.existing = {f"{BASE}/untrusted/pr-7/k1.tar", f"{BASE}/untrusted/ref-abc/k1.tar"}
        self.assertEqual(self.call(self.envelope(tier="trusted", scope="trusted"), "get"), {})

    def test_trusted_job_reads_trusted(self):
        self.existing = {f"{BASE}/trusted/k1.tar", f"{BASE}/untrusted/pr-7/k1.tar"}
        r = self.call(self.envelope(tier="trusted", scope="trusted"), "get")
        self.assertEqual(r["key"], f"{BASE}/trusted/k1.tar")

    def test_untrusted_reads_own_namespace_first_then_trusted(self):
        self.existing = {f"{BASE}/trusted/k1.tar", f"{BASE}/untrusted/pr-7/k1.tar"}
        self.assertEqual(self.call(self.envelope(), "get")["key"], f"{BASE}/untrusted/pr-7/k1.tar")
        self.existing = {f"{BASE}/trusted/k1.tar"}
        self.assertEqual(self.call(self.envelope(), "get")["key"], f"{BASE}/trusted/k1.tar")

    def test_untrusted_never_reads_another_untrusted_scope(self):
        self.existing = {f"{BASE}/untrusted/pr-8/k1.tar"}
        self.assertEqual(self.call(self.envelope(scope="pr-7"), "get"), {})

    def test_untrusted_writes_only_its_own_namespace(self):
        r = self.call(self.envelope(scope="pr-7"), "put", sha256=SHA, size=10)
        self.assertEqual(r["key"], f"{BASE}/untrusted/pr-7/k1.tar")
        params = self.b.s3.generate_presigned_url.call_args.kwargs["Params"]
        self.assertEqual(params["IfNoneMatch"], "*")          # write-once
        self.assertEqual(params["Metadata"]["sha256"], SHA)

    def test_trusted_writes_trusted_namespace(self):
        r = self.call(self.envelope(tier="trusted", scope="trusted"), "put", sha256=SHA, size=10)
        self.assertEqual(r["key"], f"{BASE}/trusted/k1.tar")

    def test_no_untrusted_write_target_is_ever_a_trusted_read_source(self):
        for scope in ["pr-1", "pr-2", "ref-deadbeef", "trusted"]:
            for key in ["k1", "node-modules", "x.y"]:
                untrusted_write = self.b.keys_for(json.loads(self.envelope(scope=scope, key=key)["job"]))[1]
                trusted_reads = self.b.keys_for(json.loads(self.envelope(tier="trusted", scope="trusted", key=key)["job"]))[0]
                self.assertNotIn(untrusted_write, trusted_reads, (scope, key))

    def test_bad_put_request_rejected(self):
        self.assertIn("error", self.call(self.envelope(), "put", sha256="nothex", size=10))
        self.assertIn("error", self.call(self.envelope(), "put", sha256=SHA, size=10 ** 12))


if __name__ == "__main__":
    unittest.main()
