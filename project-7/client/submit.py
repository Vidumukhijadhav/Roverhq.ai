#!/usr/bin/env python3
"""Submit jobs through the signed API (the only way into the queue).

Env: CI_API_URL, CI_WEBHOOK_SECRET   (or --api-url / --secret)
--wait polls the result in S3 (needs boto3 and read access to the bucket: --bucket or CI_BUCKET).

The tier is decided by the API: trusted only for --ref of a protected branch AND not --fork.
"""
import argparse, hashlib, hmac, json, os, sys, time, uuid, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor


def submit(url, secret, payload):
    body = json.dumps(payload).encode()
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"content-type": "application/json", "x-signature": sig})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}: {e.read().decode(errors='replace')}"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api-url", default=os.environ.get("CI_API_URL"))
    ap.add_argument("--secret", default=os.environ.get("CI_WEBHOOK_SECRET"))
    ap.add_argument("--bucket", default=os.environ.get("CI_BUCKET"))
    ap.add_argument("--tenant", default="acme")
    ap.add_argument("--repo", default="demo")
    ap.add_argument("--ref", default="refs/heads/main", help="ref of the code being built")
    ap.add_argument("--fork", action="store_true", help="build comes from a fork")
    ap.add_argument("--pr", help="pull request number (untrusted builds get a per-PR cache namespace)")
    ap.add_argument("--script", default="echo hello from $(uname -r); whoami; id; "
                                        "curl -s -m3 http://169.254.169.254/ || echo IMDS-blocked")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--cache-key")
    ap.add_argument("--cache-path", action="append", default=[])
    ap.add_argument("-n", type=int, default=1, help="number of jobs (load test)")
    ap.add_argument("--wait", action="store_true")
    a = ap.parse_args()
    if not a.api_url or not a.secret:
        sys.exit("set CI_API_URL and CI_WEBHOOK_SECRET (or --api-url/--secret)")
    if a.wait:
        if not a.bucket:
            sys.exit("--wait needs --bucket or CI_BUCKET")
        try:
            import boto3
        except ModuleNotFoundError as e:
            if e.name != "boto3":
                raise
            sys.exit("boto3 is missing from this Python; install client/requirements.txt in a virtual environment and run with .venv/bin/python")

    def one(_):
        p = {"tenant": a.tenant, "repo": a.repo, "ref": a.ref, "is_fork": a.fork, "script": a.script,
             "timeout": a.timeout, "ts": int(time.time()), "delivery_id": uuid.uuid4().hex}
        if a.pr:
            p["pr"] = a.pr
        if a.cache_key:
            p["cache"] = {"key": a.cache_key, "paths": a.cache_path}
        return submit(a.api_url, a.secret, p)

    with ThreadPoolExecutor(max_workers=min(32, a.n)) as ex:
        results = list(ex.map(one, range(a.n)))
    errors = [r for r in results if "error" in r]
    ok = [r for r in results if "job_id" in r]
    print(f"submitted {len(ok)}/{a.n}" + (f", first: {ok[0]}" if ok else ""))
    for e in errors[:5]:
        print("  error:", e["error"], file=sys.stderr)
    if errors:
        sys.exit(1)

    if a.wait:
        s3 = boto3.client("s3")
        jid = ok[0]["job_id"]
        for _ in range(900):
            try:
                print(s3.get_object(Bucket=a.bucket, Key=f"results/{jid}.json")["Body"].read().decode())
                print(s3.get_object(Bucket=a.bucket, Key=f"results/{jid}.log")["Body"].read().decode())
                return
            except s3.exceptions.NoSuchKey:
                time.sleep(2)
        sys.exit("timed out waiting for result")


if __name__ == "__main__":
    main()
