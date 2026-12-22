"""Narrow runner control plane: task claims, result URLs, and completion state."""
import hashlib, hmac, json, os, time
import boto3

TABLE = os.environ["JOBS_TABLE"]
BUCKET = os.environ["BUCKET"]
SECRET_ARN = os.environ["SECRET_ARN"]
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


def claim(job, attempt, task_arn):
    if int(job.get("exp", 0)) < time.time():
        raise ValueError("job expired")
    item = _state(job["job_id"])
    if not item:
        raise PermissionError("job was not dispatched")
    ownership = _assert_owner(item, attempt, task_arn)
    if ownership == "done":
        return {"state": "done"}
    if item.get("status", {}).get("S") not in ("dispatching", "running"):
        raise PermissionError("job is not claimable")
    now = int(time.time())
    ddb.update_item(
        TableName=TABLE, Key=key(job["job_id"]),
        UpdateExpression="SET #st = :running, owner_task_arn = :task, task_arn = :task, lease_until = :lease, #updated = :now",
        ConditionExpression="#attempt = :attempt AND (#st = :dispatching OR (#st = :running AND owner_task_arn = :task)) AND (attribute_not_exists(task_arn) OR task_arn = :task)",
        ExpressionAttributeNames={"#st": "status", "#attempt": "attempt", "#updated": "updated_at"},
        ExpressionAttributeValues={":running": {"S": "running"}, ":dispatching": {"S": "dispatching"},
                                   ":task": {"S": task_arn}, ":lease": {"N": str(now + int(job["timeout"]) + 300)},
                                   ":now": {"N": str(now)}, ":attempt": {"N": str(attempt)}})
    return {"state": "claimed"}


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
    if op == "claim":
        return claim(job, attempt, task_arn)
    if op == "result_urls":
        return result_urls(job, attempt, task_arn)
    if op == "finish":
        result = event.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("exit"), int):
            raise ValueError("invalid result")
        return finish(job, attempt, task_arn, result)
    raise ValueError("unknown operation")
