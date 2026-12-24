"""Cache broker. Invoked by runner hosts (IAM-authenticated Lambda invoke).

Runner hosts have NO S3 access to the cache. For each job they pass the control-plane-signed
job envelope; the broker verifies the signature and expiry, derives the namespaces from the
SIGNED fields, and returns short-lived presigned URLs for exactly those keys.

Namespace rules (the cache-poisoning guarantee):
  trusted job   : read  cache/<tenant>/<repo>/trusted/<key>.tar
                  write cache/<tenant>/<repo>/trusted/<key>.tar
  untrusted job : read  .../untrusted/<scope>/<key>.tar, then .../trusted/<key>.tar (read-only)
                  write .../untrusted/<scope>/<key>.tar
Trusted jobs never read anything an untrusted job can write. Writes are write-once
(If-None-Match: *), and the S3 bucket policy denies cache writes from anyone but this function.
"""
import hashlib, hmac, json, os, re, time
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

BUCKET = os.environ["BUCKET"]
SECRET_ARN = os.environ["SECRET_ARN"]
MAX_CACHE = int(os.environ.get("MAX_CACHE_BYTES", str(512 << 20)))
URL_TTL = int(os.environ.get("URL_TTL_SECONDS", "900"))
SHA = re.compile(r"^[0-9a-f]{64}$")

s3 = boto3.client("s3", config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
sm = boto3.client("secretsmanager")
_secrets = None


def secrets():
    global _secrets
    if _secrets is None:
        _secrets = json.loads(sm.get_secret_value(SecretId=SECRET_ARN)["SecretString"])
    return _secrets


def verify(envelope):
    job_str, sig = envelope["job"], envelope["sig"]
    if not isinstance(job_str, str) or not isinstance(sig, str):
        raise PermissionError("malformed envelope")
    expected = hmac.new(secrets()["job_key"].encode(), job_str.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise PermissionError("bad job signature")
    job = json.loads(job_str)
    if int(job["exp"]) < time.time():
        raise PermissionError("job token expired")
    return job


def keys_for(job):
    base = f"cache/{job['tenant']}/{job['repo']}"
    k = job["cache"]["key"]
    trusted = f"{base}/trusted/{k}.tar"
    if job["tier"] == "trusted":
        return [trusted], trusted
    own = f"{base}/untrusted/{job['scope']}/{k}.tar"
    return [own, trusted], own


def handler(event, context):
    try:
        job = verify(event["envelope"])
    except (PermissionError, KeyError, TypeError, ValueError) as e:
        print(json.dumps({"denied": str(e)}))
        return {"error": f"denied: {e}"}
    if "cache" not in job:
        return {}
    reads, write = keys_for(job)
    op = event.get("op")

    if op == "get":
        for key in reads:
            try:
                h = s3.head_object(Bucket=BUCKET, Key=key)
            except ClientError as e:
                if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                    continue
                raise
            sha = h.get("Metadata", {}).get("sha256", "")
            if h["ContentLength"] > MAX_CACHE or not SHA.match(sha):
                continue
            url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=URL_TTL)
            return {"url": url, "sha256": sha, "size": h["ContentLength"], "key": key}
        return {}

    if op == "put":
        sha, size = event.get("sha256", ""), event.get("size")
        if not isinstance(sha, str) or not SHA.match(sha) or not isinstance(size, int) or not 0 < size <= MAX_CACHE:
            return {"error": "bad put request"}
        meta = {"sha256": sha, "job": job["job_id"]}
        url = s3.generate_presigned_url("put_object", ExpiresIn=URL_TTL, Params={
            "Bucket": BUCKET, "Key": write, "IfNoneMatch": "*", "Metadata": meta, "ContentType": "application/x-tar"})
        headers = {"If-None-Match": "*", "Content-Type": "application/x-tar",
                   "x-amz-meta-sha256": sha, "x-amz-meta-job": job["job_id"]}
        return {"url": url, "headers": headers, "key": write}

    return {"error": "unknown op"}
