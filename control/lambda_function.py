"""Narrow runner control plane: task claims, result URLs, and completion state."""
import hashlib, hmac, json, os, time
import boto3
from botocore.exceptions import ClientError

TABLE = os.environ["JOBS_TABLE"]
BUCKET = os.environ["BUCKET"]
SECRET_ARN = os.environ["SECRET_ARN"]
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", "120"))
s3 = boto3.client("s3")
ddb = boto3.client("dynamodb")
sm = boto3.client("secretsmanager")
_secrets = None


def secrets():
    global _secrets
    if _secrets is None:
        _secrets = json.loads(sm.get_secret_value(SecretId=SECRET_ARN)["SecretString"])
    return _secrets


def verify(envelope):
    if not isinstance(envelope, dict):
        raise ValueError("malformed envelope")
    job_str, sig = envelope.get("job"), envelope.get("sig")
    if not isinstance(job_str, str) or not isinstance(sig, str):
        raise ValueError("malformed envelope")
    expected = hmac.new(secrets()["job_key"].encode(), job_str.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise PermissionError("bad job signature")
    job = json.loads(job_str)
    if not isinstance(job, dict) or not isinstance(job.get("job_id"), str):
        raise ValueError("malformed job")
    return job


def key(job_id):
    return {"pk": {"S": f"job#{job_id}"}}


def _state(job_id):
    return ddb.get_item(TableName=TABLE, Key=key(job_id), ConsistentRead=True).get("Item", {})


def _assert_owner(item, attempt, task_arn):
    if int(item.get("attempt", {}).get("N", "-1")) != attempt:
        raise PermissionError("stale task attempt")
    if item.get("status", {}).get("S") == "done":
        return "done"
    if item.get("task_arn", {}).get("S") not in (None, task_arn):
        raise PermissionError("task does not own job")
    if item.get("owner_task_arn", {}).get("S") not in (None, task_arn):
        raise PermissionError("task does not own job")
    return "active"


# ---- leases for EC2 host agents ------------------------------------------------------------------
# There is no dispatcher: the agent that receives the SQS message claims the job itself.
# A claim is a short lease that the agent renews while it runs. If the host dies (Spot reclaim), the
# lease expires and another agent can take over; the old owner is then fenced out because finish() and
# result_urls() require owner_task_arn to match.

def _ccf(error):
    return error.response["Error"]["Code"] == "ConditionalCheckFailedException"


def claim_pull(job, attempt, owner):
    if int(job.get("exp", 0)) < time.time():
        raise ValueError("job expired")
    now = int(time.time())
    try:
        ddb.put_item(
            TableName=TABLE, ConditionExpression="attribute_not_exists(pk)",
            Item={**key(job["job_id"]), "status": {"S": "running"}, "attempt": {"N": str(attempt)},
                  "owner_task_arn": {"S": owner}, "task_arn": {"S": owner}, "mode": {"S": "pull"},
                  "lease_until": {"N": str(now + LEASE_SECONDS)}, "updated_at": {"N": str(now)},
                  "ttl": {"N": str(now + 7 * 86400)}})
        return {"state": "claimed"}
    except ClientError as error:
        if not _ccf(error):
            raise
    item = _state(job["job_id"])
    if item.get("status", {}).get("S") == "done":
        return {"state": "done"}
    try:
        ddb.update_item(
            TableName=TABLE, Key=key(job["job_id"]),
            UpdateExpression="SET #st = :running, owner_task_arn = :owner, task_arn = :owner, #attempt = :attempt, lease_until = :lease, #updated = :now",
            ConditionExpression="#st <> :done AND (owner_task_arn = :owner OR attribute_not_exists(lease_until) OR lease_until < :now)",
            ExpressionAttributeNames={"#st": "status", "#attempt": "attempt", "#updated": "updated_at"},
            ExpressionAttributeValues={":running": {"S": "running"}, ":done": {"S": "done"}, ":owner": {"S": owner},
                                       ":attempt": {"N": str(attempt)}, ":lease": {"N": str(now + LEASE_SECONDS)},
                                       ":now": {"N": str(now)}})
        return {"state": "claimed"}
    except ClientError as error:
        if _ccf(error):
            return {"state": "busy"}      # another live agent holds the lease
        raise


def heartbeat(job, attempt, owner):
    now = int(time.time())
    try:
        ddb.update_item(
            TableName=TABLE, Key=key(job["job_id"]),
            UpdateExpression="SET lease_until = :lease, #updated = :now",
            ConditionExpression="owner_task_arn = :owner AND #st = :running AND #attempt = :attempt",
            ExpressionAttributeNames={"#st": "status", "#attempt": "attempt", "#updated": "updated_at"},
            ExpressionAttributeValues={":lease": {"N": str(now + LEASE_SECONDS)}, ":now": {"N": str(now)},
                                       ":owner": {"S": owner}, ":running": {"S": "running"},
                                       ":attempt": {"N": str(attempt)}})
        return {"state": "ok"}
    except ClientError as error:
        if _ccf(error):
            return {"state": "lost"}      # taken over or finished elsewhere: the agent must stop
        raise


def release(job, attempt, owner):
    """Give the job back immediately (graceful drain) instead of waiting for the lease to expire."""
    try:
        ddb.update_item(
            TableName=TABLE, Key=key(job["job_id"]), UpdateExpression="SET lease_until = :zero",
            ConditionExpression="owner_task_arn = :owner AND #st = :running",
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":zero": {"N": "0"}, ":owner": {"S": owner}, ":running": {"S": "running"}})
    except ClientError as error:
        if not _ccf(error):
            raise
    return {"state": "released"}


def result_urls(job, attempt, task_arn):
    item = _state(job["job_id"])
    if not item or _assert_owner(item, attempt, task_arn) != "active":
        raise PermissionError("task does not own job")
    if item.get("status", {}).get("S") != "running":
        raise PermissionError("job is not running")
    result = s3.generate_presigned_url("put_object", ExpiresIn=900, Params={
        "Bucket": BUCKET, "Key": f"results/{job['job_id']}.json", "ContentType": "application/json"})
    log_url = s3.generate_presigned_url("put_object", ExpiresIn=900, Params={
        "Bucket": BUCKET, "Key": f"results/{job['job_id']}.log", "ContentType": "text/plain"})
    return {"result_url": result, "log_url": log_url}


def finish(job, attempt, task_arn, result):
    item = _state(job["job_id"])
    if not item:
        raise PermissionError("job was not dispatched")
    ownership = _assert_owner(item, attempt, task_arn)
    if ownership == "done":
        return {"state": "done"}
    if item.get("status", {}).get("S") != "running":
        raise PermissionError("job is not running")
    now = int(time.time())
    ddb.update_item(
        TableName=TABLE, Key=key(job["job_id"]),
        UpdateExpression="SET #st = :done, exit_code = :exit, finished_at = :now REMOVE lease_until",
        ConditionExpression="#attempt = :attempt AND #st = :running AND owner_task_arn = :task",
        ExpressionAttributeNames={"#st": "status", "#attempt": "attempt"},
        ExpressionAttributeValues={":done": {"S": "done"}, ":running": {"S": "running"},
                                   ":attempt": {"N": str(attempt)}, ":task": {"S": task_arn},
                                   ":exit": {"N": str(int(result["exit"]))}, ":now": {"N": str(now)}})
    return {"state": "done"}


def handler(event, context):
    envelope = event.get("envelope")
    job = verify(envelope)
    attempt = int(event.get("attempt", -1))
    task_arn = event.get("task_arn")
    if not isinstance(task_arn, str) or not task_arn:
        raise ValueError("missing task ARN")
    op = event.get("op")
    if op == "claim_pull":
        return claim_pull(job, attempt, task_arn)
    if op == "heartbeat":
        return heartbeat(job, attempt, task_arn)
    if op == "release":
        return release(job, attempt, task_arn)
    if op == "result_urls":
        return result_urls(job, attempt, task_arn)
    if op == "finish":
        result = event.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("exit"), int):
            raise ValueError("invalid result")
        return finish(job, attempt, task_arn, result)
    raise ValueError("unknown operation")
