"""Job ingestion: API Gateway HTTP API (POST /jobs) -> this Lambda -> SQS.

Security properties:
- The caller is authenticated by HMAC-SHA256 over the raw body (header `x-signature`).
- Replay protection: the body must carry `ts` (unix seconds, +-5 min) and a unique `delivery_id`.
- The trust tier is decided HERE; the caller cannot choose it. A job is trusted only when
  `is_fork` is explicitly false AND `ref` (the ref of the code being BUILT, not the PR base)
  is a protected branch.
- The job is signed with a key held only by the control plane (this API + the cache broker),
  so a compromised runner host cannot forge jobs or upgrade a job's tier.
"""
import base64, hashlib, hmac, json, os, re, time, uuid
import boto3
from botocore.exceptions import ClientError

QUEUE_URL = os.environ["QUEUE_URL"]
TABLE = os.environ["JOBS_TABLE"]
SECRET_ARN = os.environ["SECRET_ARN"]
PROTECTED = {f"refs/heads/{b.strip()}" for b in os.environ.get("PROTECTED_BRANCHES", "main").split(",") if b.strip()}
JOB_TTL = int(os.environ.get("JOB_TTL_SECONDS", "21600"))
MAX_TIMEOUT = int(os.environ.get("MAX_TIMEOUT", "3600"))
MAX_BODY = 300_000
MAX_QUEUE_BODY = 256_000
CLOCK_SKEW = 300
SAFE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SAFE_PATH = re.compile(r"^[A-Za-z0-9._/-]{1,256}$")

sqs = boto3.client("sqs")
ddb = boto3.client("dynamodb")
sm = boto3.client("secretsmanager")
_secrets = None


class BadRequest(Exception):
    pass


def secrets():
    global _secrets
    if _secrets is None:
        _secrets = json.loads(sm.get_secret_value(SecretId=SECRET_ARN)["SecretString"])
    return _secrets


def canonical(job):
    return json.dumps(job, sort_keys=True, separators=(",", ":"))


def sign(job_str):
    return hmac.new(secrets()["job_key"].encode(), job_str.encode(), hashlib.sha256).hexdigest()


def resp(code, obj):
    return {"statusCode": code, "headers": {"content-type": "application/json"}, "body": json.dumps(obj)}


def seg(v, name):
    if not isinstance(v, str) or not SAFE.match(v) or v in (".", ".."):
        raise BadRequest(f"invalid {name}")
    return v


def build_job(p, now):
    ref = p.get("ref")
    if not isinstance(ref, str) or not ref or len(ref) > 512:
        raise BadRequest("invalid ref")
    trusted = p.get("is_fork", True) is False and ref in PROTECTED
    if trusted:
        scope = "trusted"
    elif p.get("pr") is not None:
        scope = "pr-" + seg(str(p["pr"]), "pr")
    else:
        scope = "ref-" + hashlib.sha256(ref.encode()).hexdigest()[:24]

    script = p.get("script")
    if not isinstance(script, str) or not script or len(script) > 256_000:
        raise BadRequest("invalid script")
    env = p.get("env", {})
    if not isinstance(env, dict) or len(env) > 64:
        raise BadRequest("invalid env")
    try:
        timeout = int(p.get("timeout", 900))
    except (TypeError, ValueError):
        raise BadRequest("invalid timeout")

    job = {
        "job_id": uuid.uuid4().hex,
        "tenant": seg(p.get("tenant"), "tenant"),
        "repo": seg(p.get("repo"), "repo"),
        "tier": "trusted" if trusted else "untrusted",
        "scope": scope,
        "script": script,
        "env": {str(k)[:128]: str(v)[:4096] for k, v in env.items()},
        "timeout": max(1, min(timeout, MAX_TIMEOUT)),
        "exp": now + JOB_TTL,
    }
    c = p.get("cache")
    if c is not None:
        if not isinstance(c, dict):
            raise BadRequest("invalid cache")
        paths = c.get("paths", [])
        if not isinstance(paths, list) or len(paths) > 16:
            raise BadRequest("invalid cache paths")
        for x in paths:
            if not isinstance(x, str) or not SAFE_PATH.match(x) or x.startswith("/") or ".." in x.split("/"):
                raise BadRequest("invalid cache path")
        job["cache"] = {"key": seg(c.get("key"), "cache key"), "paths": paths}
    return job


def handler(event, context):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8", "replace")
    if len(body) > MAX_BODY:
        return resp(413, {"error": "body too large"})
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    expected = hmac.new(secrets()["webhook_secret"].encode(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(headers.get("x-signature", ""), expected):
        return resp(401, {"error": "bad signature"})

    try:
        p = json.loads(body)
        if not isinstance(p, dict):
            raise BadRequest("body must be a JSON object")
        now = int(time.time())
        if abs(now - int(p.get("ts", 0))) > CLOCK_SKEW:
            return resp(401, {"error": "stale or future timestamp"})
        delivery = seg(str(p.get("delivery_id", "")), "delivery_id")
        job = build_job(p, now)
    except (BadRequest, ValueError, TypeError) as e:
        return resp(400, {"error": str(e)})

    job_str = canonical(job)
    envelope = json.dumps({"job": job_str, "sig": sign(job_str)})
    if len(envelope.encode()) > MAX_QUEUE_BODY:
        return resp(413, {"error": "job exceeds queue message size limit"})

    try:
        ddb.put_item(TableName=TABLE, ConditionExpression="attribute_not_exists(pk)",
                     Item={"pk": {"S": f"delivery#{delivery}"}, "job_id": {"S": job["job_id"]},
                           "ttl": {"N": str(now + 3600)}})
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return resp(409, {"error": "duplicate delivery_id"})
        raise

    sqs.send_message(QueueUrl=QUEUE_URL, MessageBody=envelope)
    return resp(202, {"job_id": job["job_id"], "tier": job["tier"]})
