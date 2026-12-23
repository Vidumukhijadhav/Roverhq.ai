#!/usr/bin/env python3
"""Cache-poisoning attack demo. Runs the REAL api/ and broker/ Lambda code against an in-memory S3.

No AWS account, network or Docker needed:   python3 demo/poison_demo.py
Exit code is non-zero if any attack succeeds, so it also works as a CI gate.
"""
import hashlib, hmac, json, sys, time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "demo"))
from helpers import ClientError, load  # noqa: E402  (installs fake boto3)
from fakes import FakeS3  # noqa: E402

ENV = {"QUEUE_URL": "q", "JOBS_TABLE": "t", "SECRET_ARN": "s", "BUCKET": "b"}
WEBHOOK, JOB_KEY = "w" * 40, "k" * 40


s3 = FakeS3()
api = load("demo_api", "api/lambda_function.py", ENV)
broker = load("demo_broker", "broker/lambda_function.py", ENV)
api._secrets = broker._secrets = {"webhook_secret": WEBHOOK, "job_key": JOB_KEY}
api.sqs, api.ddb, broker.s3 = mock.MagicMock(), mock.MagicMock(), s3

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  -> {detail}" if detail else ""))


def submit(**kw):
    """POST a webhook through the real API handler; returns (status, response, signed envelope)."""
    body = {"tenant": "acme", "repo": "demo", "ref": "refs/heads/main", "is_fork": False,
            "script": "make", "ts": int(time.time()), "delivery_id": hashlib.sha256(
                str(time.time_ns()).encode()).hexdigest()[:16], **kw}
    raw = json.dumps(body)
    sig = hmac.new(WEBHOOK.encode(), raw.encode(), hashlib.sha256).hexdigest()
    api.sqs.reset_mock()
    r = api.handler({"body": raw, "headers": {"x-signature": sig}}, None)
    envelope = None
    if r["statusCode"] == 202:
        envelope = json.loads(api.sqs.send_message.call_args.kwargs["MessageBody"])
    return r["statusCode"], json.loads(r["body"]), envelope


def save_cache(envelope, data):
    sha = hashlib.sha256(data).hexdigest()
    r = broker.handler({"envelope": envelope, "op": "put", "sha256": sha, "size": len(data)}, None)
    if "url" not in r:
        return r, None
    return r, s3.put(r["url"], data, r["headers"])


def load_cache(envelope):
    r = broker.handler({"envelope": envelope, "op": "get"}, None)
    if not r.get("url"):
        return None
    data = s3.get(r["url"])
    return data if hashlib.sha256(data).hexdigest() == r["sha256"] else None


CACHE = {"cache": {"key": "deps-v1", "paths": [".cache"]}}

print("\n== 1. Trust tier is decided server-side, never by the caller ==")
_, resp, trusted_env = submit(**CACHE)
check("push to protected branch, not a fork  -> trusted", resp["tier"] == "trusted")
_, resp, fork_main = submit(is_fork=True, pr=7, **CACHE)
check("fork PR claiming refs/heads/main      -> untrusted", resp["tier"] == "untrusted")
_, resp, evil_env = submit(ref="refs/heads/evil", pr=7, is_fork=True, **CACHE)
check("fork PR from another branch           -> untrusted", resp["tier"] == "untrusted")
code, resp, _env = submit(tier="trusted", ref="refs/heads/evil", is_fork=True, **CACHE)
check("caller-supplied 'tier' field is ignored", code == 202 and resp["tier"] == "untrusted")

print("\n== 2. Poisoning attempt: attacker's PR job writes a malicious cache ==")
save_cache(trusted_env, b"GOOD-ARTIFACT")
_, status = save_cache(evil_env, b"EVIL-ARTIFACT")
good_key = [k for k in s3.objects if "/trusted/" in k][0]
evil_key = [k for k in s3.objects if "/untrusted/" in k][0]
check("attacker's write lands in its own untrusted namespace", status == 200, evil_key)
check("trusted object is untouched", s3.objects[good_key][0] == b"GOOD-ARTIFACT", good_key)
got = load_cache(trusted_env)
check("trusted build restores the GOOD cache, not the evil one", got == b"GOOD-ARTIFACT", repr(got))

print("\n== 3. Untrusted jobs still benefit from trusted cache (read-only) ==")
s3.objects.pop(evil_key)
check("fork PR with no cache of its own falls back to trusted cache", load_cache(evil_env) == b"GOOD-ARTIFACT")
_, status = save_cache(evil_env, b"EVIL-2")
check("...but can never write to trusted path", [k for k in s3.objects if "/trusted/" in k] == [good_key])

print("\n== 4. Write-once: nobody can overwrite an existing cache entry ==")
_, status = save_cache(trusted_env, b"REPLACED")
check("second write to same trusted key is rejected (HTTP 412)", status == 412)
check("content unchanged", s3.objects[good_key][0] == b"GOOD-ARTIFACT")

print("\n== 5. Forgery: attacker with code execution on a runner tampers with its job ==")
forged = json.loads(evil_env["job"])
forged["tier"], forged["scope"] = "trusted", "trusted"
forged_env = {"job": json.dumps(forged, sort_keys=True, separators=(",", ":")), "sig": evil_env["sig"]}
r = broker.handler({"envelope": forged_env, "op": "put", "sha256": "0" * 64, "size": 5}, None)
check("edited job (tier=trusted) rejected: signature mismatch", "denied" in r.get("error", ""), r.get("error"))
forged["tenant"] = "victim-corp"
forged_env = {"job": json.dumps(forged, sort_keys=True, separators=(",", ":")), "sig": evil_env["sig"]}
r = broker.handler({"envelope": forged_env, "op": "get"}, None)
check("edited job (other tenant) rejected", "denied" in r.get("error", ""), r.get("error"))
expired = json.loads(evil_env["job"]); expired["exp"] = int(time.time()) - 1
s = json.dumps(expired, sort_keys=True, separators=(",", ":"))
r = broker.handler({"envelope": {"job": s, "sig": hmac.new(JOB_KEY.encode(), s.encode(), hashlib.sha256).hexdigest()},
                    "op": "get"}, None)
check("expired job token rejected", "expired" in r.get("error", ""), r.get("error"))

print("\n== 6. Tenant isolation ==")
_, _, other = submit(tenant="globex", **CACHE)
check("another tenant, same repo+key, cannot see acme's cache", load_cache(other) is None)

print("\n== 7. Input attacks at the API ==")
code, _, _ = submit(cache={"key": "k", "paths": ["../../etc"]})
check("cache path traversal rejected", code == 400)
code, _, _ = submit(cache={"key": "../trusted/deps", "paths": ["a"]})
check("cache key injection (../) rejected", code == 400)
code, _, _ = submit(repo="x/../../trusted")
check("repo name injection rejected", code == 400)
raw = json.dumps({"ts": int(time.time())})
code = api.handler({"body": raw, "headers": {"x-signature": "bad"}}, None)["statusCode"]
check("unsigned webhook rejected (401)", code == 401)
body = {"tenant": "a", "repo": "r", "ref": "refs/heads/main", "is_fork": False, "script": "x",
        "ts": int(time.time()) - 3600, "delivery_id": "old"}
raw = json.dumps(body)
code = api.handler({"body": raw, "headers": {"x-signature": hmac.new(
    WEBHOOK.encode(), raw.encode(), hashlib.sha256).hexdigest()}}, None)["statusCode"]
check("replayed/stale webhook rejected (401)", code == 401)

print(f"\n{sum(results)}/{len(results)} checks passed")
sys.exit(0 if all(results) else 1)
