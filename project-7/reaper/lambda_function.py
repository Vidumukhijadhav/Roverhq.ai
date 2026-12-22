"""Redrive a job when its Fargate task stops before reporting completion."""
import json, logging, os, time
import boto3
from botocore.exceptions import ClientError

CLUSTER = os.environ["ECS_CLUSTER"]
TABLE = os.environ["JOBS_TABLE"]
QUEUE_URL = os.environ["QUEUE_URL"]
DLQ_URL = os.environ["DLQ_URL"]
BUCKET = os.environ["BUCKET"]
MAX_TASK_ATTEMPTS = 5
ecs = boto3.client("ecs")
ddb = boto3.client("dynamodb")
s3 = boto3.client("s3")
sqs = boto3.client("sqs")
log = logging.getLogger(__name__)


def key(job_id):
    return {"pk": {"S": f"job#{job_id}"}}


def _retry(item, job_id, attempt, task_arn):
    try:
        ddb.update_item(
            TableName=TABLE, Key=key(job_id),
            UpdateExpression="SET #st = :retrying, retry_task_arn = :task, #updated = :now",
            ConditionExpression="#attempt = :attempt AND #st <> :done AND (attribute_not_exists(task_arn) OR task_arn = :task) AND (attribute_not_exists(owner_task_arn) OR owner_task_arn = :task)",
            ExpressionAttributeNames={"#st": "status", "#attempt": "attempt", "#updated": "updated_at"},
            ExpressionAttributeValues={":retrying": {"S": "retrying"}, ":done": {"S": "done"},
                                       ":attempt": {"N": str(attempt)}, ":task": {"S": task_arn},
                                       ":now": {"N": str(int(time.time()))}})
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def _release_slot(job_id, attempt, slot, task_arn):
    try:
        ddb.update_item(
            TableName=TABLE, Key={"pk": {"S": f"capacity#{slot}"}},
            UpdateExpression="REMOVE job_id, #attempt, task_arn, #ttl",
            ConditionExpression="job_id = :job AND #attempt = :attempt AND (attribute_not_exists(task_arn) OR task_arn = :task)",
            ExpressionAttributeNames={"#attempt": "attempt", "#ttl": "ttl"},
            ExpressionAttributeValues={":job": {"S": job_id}, ":attempt": {"N": str(attempt)},
                                       ":task": {"S": task_arn}})
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def handler(event, context):
    detail = event.get("detail", {})
    if detail.get("lastStatus") != "STOPPED" or detail.get("clusterArn") != CLUSTER:
        return {"ignored": True}
    task_arn = detail.get("taskArn")
    described = ecs.describe_tasks(cluster=CLUSTER, tasks=[task_arn], include=["TAGS"]).get("tasks", [])
    if not described:
        log.warning("stopped task %s is no longer describable", task_arn)
        return {"ignored": True}
    tags = {tag["key"]: tag["value"] for tag in described[0].get("tags", [])}
    job_id = tags.get("job_id")
    try:
        attempt = int(tags["attempt"])
        slot = tags["slot_id"]
    except (KeyError, ValueError):
        log.warning("stopped task %s lacks runner tags", task_arn)
        return {"ignored": True}
    item = ddb.get_item(TableName=TABLE, Key=key(job_id), ConsistentRead=True).get("Item", {})
    if not item or int(item.get("attempt", {}).get("N", "-1")) != attempt:
        return {"ignored": True}
    status = item.get("status", {}).get("S")
    if status not in ("dispatching", "running", "retrying", "done"):
        return {"ignored": True}
    known_task = item.get("task_arn", {}).get("S")
    owner_task = item.get("owner_task_arn", {}).get("S")
    if known_task not in (None, task_arn) or owner_task not in (None, task_arn):
        return {"ignored": True}

    if item.get("slot_id", {}).get("S") != slot:
        return {"ignored": True}
    _release_slot(job_id, attempt, slot, task_arn)
    if status == "done":
        return {"released": job_id}
    if status != "retrying" and not _retry(item, job_id, attempt, task_arn):
        return {"ignored": True}
    envelope = json.loads(s3.get_object(Bucket=BUCKET, Key=item["job_key"]["S"])["Body"].read())
    job = json.loads(envelope["job"])
    if int(job.get("exp", 0)) < time.time():
        ddb.update_item(
            TableName=TABLE, Key=key(job_id), UpdateExpression="SET #st = :expired",
            ConditionExpression="#attempt = :attempt AND #st = :retrying",
            ExpressionAttributeNames={"#st": "status", "#attempt": "attempt"},
            ExpressionAttributeValues={":expired": {"S": "expired"}, ":retrying": {"S": "retrying"},
                                       ":attempt": {"N": str(attempt)}})
        _write_final(job_id, "expired", described[0].get("stoppedReason", "job expired before retry"))
        return {"expired": True}
    if attempt + 1 >= MAX_TASK_ATTEMPTS:
        sqs.send_message(QueueUrl=DLQ_URL, MessageBody=json.dumps({
            "job": envelope["job"], "sig": envelope["sig"], "attempt": attempt,
            "failure": "Fargate task stopped before reporting completion"}))
        ddb.update_item(
            TableName=TABLE, Key=key(job_id), UpdateExpression="SET #st = :failed",
            ConditionExpression="#attempt = :attempt AND #st = :retrying",
            ExpressionAttributeNames={"#st": "status", "#attempt": "attempt"},
            ExpressionAttributeValues={":failed": {"S": "failed"}, ":retrying": {"S": "retrying"},
                                       ":attempt": {"N": str(attempt)}})
        _write_final(job_id, "failed", described[0].get("stoppedReason", "Fargate task failed repeatedly"))
        return {"failed": job_id, "attempts": MAX_TASK_ATTEMPTS}
    sqs.send_message(QueueUrl=QUEUE_URL, MessageBody=json.dumps({
        "job": envelope["job"], "sig": envelope["sig"], "attempt": attempt + 1}))
    return {"requeued": job_id, "attempt": attempt + 1}


def _write_final(job_id, status, reason):
    result = {"job_id": job_id, "exit": 125, "status": status, "error": reason}
    s3.put_object(Bucket=BUCKET, Key=f"results/{job_id}.json", Body=json.dumps(result).encode(),
                  ContentType="application/json")
    s3.put_object(Bucket=BUCKET, Key=f"results/{job_id}.log", Body=reason.encode(),
                  ContentType="text/plain")
