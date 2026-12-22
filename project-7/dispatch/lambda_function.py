"""Launch one isolated Fargate task for each signed queue message."""
import hashlib, hmac, json, logging, os, time, uuid
import boto3
from botocore.exceptions import ClientError

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

QUEUE_URL = os.environ["QUEUE_URL"]
TABLE = os.environ["JOBS_TABLE"]
BUCKET = os.environ["BUCKET"]
SECRET_ARN = os.environ["SECRET_ARN"]
CLUSTER = os.environ["ECS_CLUSTER"]
TASK_DEFINITION = os.environ["TASK_DEFINITION"]
SUBNETS = json.loads(os.environ["SUBNETS"])
SECURITY_GROUP = os.environ["SECURITY_GROUP"]
MAX_PARALLEL_JOBS = int(os.environ.get("MAX_PARALLEL_JOBS", "8"))
JOB_URL_TTL = int(os.environ.get("JOB_URL_TTL_SECONDS", "21600"))

sqs = boto3.client("sqs")
s3 = boto3.client("s3")
ddb = boto3.client("dynamodb")
ecs = boto3.client("ecs")
sm = boto3.client("secretsmanager")
_secrets = None


def secrets():
    global _secrets
    if _secrets is None:
        _secrets = json.loads(sm.get_secret_value(SecretId=SECRET_ARN)["SecretString"])
    return _secrets


def parse_envelope(envelope):
    if not isinstance(envelope, dict):
        raise ValueError("malformed envelope")
    job_str, sig = envelope.get("job"), envelope.get("sig")
    if not isinstance(job_str, str) or not isinstance(sig, str):
        raise ValueError("malformed envelope")
    expected = hmac.new(secrets()["job_key"].encode(), job_str.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError("bad job signature")
    job = json.loads(job_str)
    if not isinstance(job, dict) or not isinstance(job.get("job_id"), str):
        raise ValueError("malformed job")
    if int(job.get("exp", 0)) < time.time():
        raise ValueError("job expired")
    return job


def state_key(job_id):
    return {"pk": {"S": f"job#{job_id}"}}


def get_state(job_id):
    return ddb.get_item(TableName=TABLE, Key=state_key(job_id), ConsistentRead=True).get("Item", {})


def _lock_key():
    return {"pk": {"S": "dispatch-lock"}}


def _acquire_lock(owner):
    now = int(time.time())
    try:
        ddb.update_item(
            TableName=TABLE, Key=_lock_key(),
            UpdateExpression="SET lock_owner = :owner, lock_until = :until",
            ConditionExpression="attribute_not_exists(lock_until) OR lock_until < :now",
            ExpressionAttributeValues={":owner": {"S": owner}, ":until": {"N": str(now + 45)},
                                       ":now": {"N": str(now)}})
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def _release_lock(owner):
    try:
        ddb.update_item(
            TableName=TABLE, Key=_lock_key(),
            UpdateExpression="REMOVE lock_owner, lock_until",
            ConditionExpression="lock_owner = :owner",
            ExpressionAttributeValues={":owner": {"S": owner}})
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def _reserve_slot(job_id, attempt):
    now = int(time.time())
    for slot in range(MAX_PARALLEL_JOBS):
        response = ddb.get_item(
            TableName=TABLE, Key={"pk": {"S": f"capacity#{slot}"}}, ConsistentRead=True)
        item = response.get("Item", {})
        if (item.get("job_id", {}).get("S") == job_id
                and int(item.get("attempt", {}).get("N", "-1")) == attempt):
            return str(slot)
    for slot in range(MAX_PARALLEL_JOBS):
        try:
            ddb.update_item(
                TableName=TABLE, Key={"pk": {"S": f"capacity#{slot}"}},
                UpdateExpression="SET job_id = :job, #attempt = :attempt, #ttl = :ttl",
                ConditionExpression="attribute_not_exists(job_id) OR #ttl < :now",
                ExpressionAttributeNames={"#attempt": "attempt", "#ttl": "ttl"},
                ExpressionAttributeValues={
                    ":job": {"S": job_id}, ":attempt": {"N": str(attempt)},
                    ":ttl": {"N": str(now + 3 * 3600)}, ":now": {"N": str(now)}})
            return str(slot)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
    return None


def _release_slot(job_id, attempt, slot):
    try:
        ddb.update_item(
            TableName=TABLE, Key={"pk": {"S": f"capacity#{slot}"}},
            UpdateExpression="REMOVE job_id, #attempt, task_arn, #ttl",
            ConditionExpression="job_id = :job AND #attempt = :attempt",
            ExpressionAttributeNames={"#attempt": "attempt", "#ttl": "ttl"},
            ExpressionAttributeValues={":job": {"S": job_id}, ":attempt": {"N": str(attempt)}})
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def _defer(record):
    sqs.change_message_visibility(QueueUrl=QUEUE_URL, ReceiptHandle=record["receiptHandle"],
                                  VisibilityTimeout=60)


def _new_dispatch(envelope, job, attempt):
    job_id = job["job_id"]
    key = f"dispatch/{job_id}.json"
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(envelope).encode(),
                  ContentType="application/json", ServerSideEncryption="AES256")
    job_url = s3.generate_presigned_url(
        "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=JOB_URL_TTL)
    item = {
        **state_key(job_id),
        "status": {"S": "dispatching"},
        "attempt": {"N": str(attempt)},
        "job_key": {"S": key},
        "job_url": {"S": job_url},
        "updated_at": {"N": str(int(time.time()))},
        "ttl": {"N": str(int(time.time()) + 7 * 86400)},
    }
    return item


def _prepare_dispatch(envelope, job, attempt):
    job_id = job["job_id"]
    item = get_state(job_id)
    if not item:
        if attempt != 0:
            raise RuntimeError("retry has no prior job state")
        new_item = _new_dispatch(envelope, job, attempt)
        ddb.put_item(TableName=TABLE, Item=new_item, ConditionExpression="attribute_not_exists(pk)")
        return new_item

    current_attempt = int(item.get("attempt", {}).get("N", "0"))
    status = item.get("status", {}).get("S", "")
    if status == "done" or attempt < current_attempt:
        return None
    if attempt == current_attempt:
        if status in ("running", "dispatching") and item.get("task_arn", {}).get("S"):
            return None
        if status == "dispatching":
            return item
        raise RuntimeError(f"unexpected job state {status!r} for attempt {attempt}")
    if attempt != current_attempt + 1 or status != "retrying":
        raise RuntimeError("invalid retry attempt")

    new_item = _new_dispatch(envelope, job, attempt)
    ddb.update_item(
        TableName=TABLE, Key=state_key(job_id),
        UpdateExpression="SET #st = :dispatching, #attempt = :attempt, #key = :key, #url = :url, #updated = :now, #ttl = :ttl REMOVE task_arn, owner_task_arn",
        ConditionExpression="#st = :retrying AND #attempt = :previous",
        ExpressionAttributeNames={"#st": "status", "#attempt": "attempt", "#key": "job_key",
                                  "#url": "job_url", "#updated": "updated_at", "#ttl": "ttl"},
        ExpressionAttributeValues={
            ":dispatching": {"S": "dispatching"}, ":retrying": {"S": "retrying"},
            ":attempt": {"N": str(attempt)}, ":previous": {"N": str(current_attempt)},
            ":key": new_item["job_key"], ":url": new_item["job_url"],
            ":now": new_item["updated_at"], ":ttl": new_item["ttl"],
        })
    return new_item


def _launch(job, attempt, item, slot):
    job_id = job["job_id"]
    token = hashlib.sha256(f"{job_id}:{attempt}".encode()).hexdigest()[:64]
    env = [{"name": "JOB_URL", "value": item["job_url"]["S"]},
           {"name": "JOB_ID", "value": job_id}, {"name": "JOB_ATTEMPT", "value": str(attempt)}]
    response = ecs.run_task(
        cluster=CLUSTER, taskDefinition=TASK_DEFINITION, count=1, launchType="FARGATE",
        platformVersion="LATEST", clientToken=token, enableECSManagedTags=True,
        tags=[{"key": "job_id", "value": job_id}, {"key": "attempt", "value": str(attempt)},
              {"key": "slot_id", "value": slot}],
        networkConfiguration={"awsvpcConfiguration": {
            "subnets": SUBNETS, "securityGroups": [SECURITY_GROUP], "assignPublicIp": "ENABLED"}},
        overrides={"containerOverrides": [{"name": "worker", "environment": env}]})
    if response.get("failures") or not response.get("tasks"):
        if response.get("failures") and not response.get("tasks"):
            _release_slot(job_id, attempt, slot)
        raise RuntimeError(f"Fargate task launch failed: {response.get('failures', response)}")
    task_arn = response["tasks"][0]["taskArn"]
    ddb.update_item(
        TableName=TABLE, Key=state_key(job_id), UpdateExpression="SET task_arn = :arn, #updated = :now",
        ConditionExpression="#attempt = :attempt AND (attribute_not_exists(task_arn) OR task_arn = :arn)",
        ExpressionAttributeNames={"#attempt": "attempt", "#updated": "updated_at"},
        ExpressionAttributeValues={":arn": {"S": task_arn}, ":attempt": {"N": str(attempt)},
                                   ":now": {"N": str(int(time.time()))}})
    ddb.update_item(
        TableName=TABLE, Key={"pk": {"S": f"capacity#{slot}"}},
        UpdateExpression="SET task_arn = :arn",
        ConditionExpression="job_id = :job AND #attempt = :attempt",
        ExpressionAttributeNames={"#attempt": "attempt"},
        ExpressionAttributeValues={":arn": {"S": task_arn}, ":job": {"S": job_id},
                                   ":attempt": {"N": str(attempt)}})


def _dispatch(record):
    body = json.loads(record["body"])
    envelope = {"job": body.get("job"), "sig": body.get("sig")}
    job = parse_envelope(envelope)
    attempt = int(body.get("attempt", 0))
    if attempt < 0:
        raise ValueError("invalid attempt")
    item = get_state(job["job_id"])
    status = item.get("status", {}).get("S", "")
    current_attempt = int(item.get("attempt", {}).get("N", "0")) if item else -1
    if status == "done" or (item and attempt < current_attempt):
        return True
    if item and attempt == current_attempt and status in ("running", "dispatching") and item.get("task_arn", {}).get("S"):
        return True

    owner = uuid.uuid4().hex
    if not _acquire_lock(owner):
        _defer(record)
        return False
    try:
        slot = _reserve_slot(job["job_id"], attempt)
        if slot is None:
            _defer(record)
            return False
        item = _prepare_dispatch(envelope, job, attempt)
        if item is not None:
            item["slot_id"] = {"S": slot}
            ddb.update_item(
                TableName=TABLE, Key=state_key(job["job_id"]),
                UpdateExpression="SET slot_id = :slot",
                ConditionExpression="#attempt = :attempt",
                ExpressionAttributeNames={"#attempt": "attempt"},
                ExpressionAttributeValues={":slot": {"S": slot}, ":attempt": {"N": str(attempt)}})
            _launch(job, attempt, item, slot)
        else:
            _release_slot(job["job_id"], attempt, slot)
        return True
    finally:
        _release_lock(owner)


def handler(event, context):
    failures = []
    for record in event.get("Records", []):
        try:
            if not _dispatch(record):
                failures.append({"itemIdentifier": record["messageId"]})
        except ValueError as e:
            log.error("discarding invalid queue message: %s", e)
        except Exception:
            log.exception("dispatch failed for message %s", record.get("messageId"))
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
