import hashlib, hmac, io, json, time, unittest
from unittest import mock

from helpers import client_error, load

DISPATCH_ENV = {
    "QUEUE_URL": "queue", "JOBS_TABLE": "table", "BUCKET": "bucket", "SECRET_ARN": "secret",
    "ECS_CLUSTER": "cluster", "TASK_DEFINITION": "task-def", "SUBNETS": '["subnet-a"]',
    "SECURITY_GROUP": "sg-worker", "MAX_PARALLEL_JOBS": "8",
}
WORKER_ENV = {
    "CONTROL_FUNCTION": "control", "BROKER_FUNCTION": "broker", "JOB_URL": "https://example.invalid/job",
    "JOB_ID": "job-1", "JOB_ATTEMPT": "0",
}
CONTROL_ENV = {"JOBS_TABLE": "table", "BUCKET": "bucket", "SECRET_ARN": "secret"}
REAPER_ENV = {"ECS_CLUSTER": "cluster", "JOBS_TABLE": "table", "QUEUE_URL": "queue",
              "DLQ_URL": "dlq", "BUCKET": "bucket"}


def signed_job(job_key="secret"):
    job = {"job_id": "job-1", "tenant": "acme", "repo": "demo", "tier": "untrusted",
           "scope": "pr-1", "script": "echo ok", "env": {}, "timeout": 60,
           "exp": int(time.time()) + 600}
    encoded = json.dumps(job, sort_keys=True, separators=(",", ":"))
    signature = hmac.new(job_key.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    return {"job": encoded, "sig": signature}


class FargateDispatchTest(unittest.TestCase):
    def setUp(self):
        self.dispatch = load("fargate_dispatch", "dispatch/lambda_function.py", DISPATCH_ENV)
        self.dispatch._secrets = {"job_key": "secret"}
        self.dispatch.sqs = mock.MagicMock()
        self.dispatch.s3 = mock.MagicMock()
        self.dispatch.ddb = mock.MagicMock()
        self.dispatch.ecs = mock.MagicMock()

    def test_rejects_bad_job_signature(self):
        envelope = signed_job()
        envelope["sig"] = "0" * 64
        with self.assertRaises(ValueError):
            self.dispatch.parse_envelope(envelope)

    def test_capacity_limit_leaves_message_queued(self):
        occupied = {"job_id": {"S": "another-job"}, "attempt": {"N": "0"}}
        self.dispatch.ddb.get_item.side_effect = [{"Item": {}}] + [{"Item": occupied}] * 8

        def update_item(**kwargs):
            if kwargs["Key"]["pk"]["S"] == "dispatch-lock":
                return {}
            raise client_error("ConditionalCheckFailedException")

        self.dispatch.ddb.update_item.side_effect = update_item
        record = {"body": json.dumps(signed_job()), "receiptHandle": "receipt"}
        self.assertFalse(self.dispatch._dispatch(record))
        self.dispatch.sqs.change_message_visibility.assert_called_once_with(
            QueueUrl="queue", ReceiptHandle="receipt", VisibilityTimeout=60)
        self.dispatch.ecs.run_task.assert_not_called()

    def test_duplicate_running_job_does_not_launch_twice(self):
        self.dispatch.ddb.get_item.return_value = {"Item": {
            "status": {"S": "running"}, "attempt": {"N": "0"}, "task_arn": {"S": "task-1"}}}
        self.dispatch._dispatch({"body": json.dumps(signed_job()), "receiptHandle": "receipt"})
        self.dispatch.ecs.list_tasks.assert_not_called()
        self.dispatch.ecs.run_task.assert_not_called()


class FargateWorkerTest(unittest.TestCase):
    def setUp(self):
        self.worker = load("fargate_worker", "worker/agent.py", WORKER_ENV)

    def valid_job(self, **overrides):
        job = {"job_id": "job-1", "tenant": "acme", "repo": "demo", "tier": "untrusted",
               "scope": "pr-1", "script": "make", "env": {}, "timeout": 60, "exp": int(time.time()) + 600}
        job.update(overrides)
        return job

    def test_rejects_cache_traversal(self):
        with self.assertRaisesRegex(ValueError, "cache path"):
            self.worker.validate(self.valid_job(cache={"key": "k", "paths": ["../outside"]}))

    def test_job_environment_does_not_inherit_task_credentials(self):
        env = self.worker.build_job_env(self.valid_job(env={
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/credentials",
            "ECS_CONTAINER_METADATA_URI_V4": "http://metadata",
            "HOME": "/tmp/overridden", "BUILD_FLAG": "1"}))
        self.assertNotIn("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", env)
        self.assertNotIn("ECS_CONTAINER_METADATA_URI_V4", env)
        self.assertEqual(env["HOME"], "/home/runner")
        self.assertEqual(env["BUILD_FLAG"], "1")

    def test_cache_restore_and_archive_use_job_working_directory(self):
        workdir = "/tmp/runner/work"
        with mock.patch.object(self.worker, "WORK", workdir):
            with mock.patch.object(self.worker.subprocess, "run") as run:
                self.worker.restore_cache(b"archive")
            restore_command = run.call_args.args[0]
            self.assertEqual(restore_command[restore_command.index("-C") + 1], workdir)

            proc = mock.MagicMock()
            proc.stdout = io.BytesIO(b"archive")
            proc.returncode = 0
            with mock.patch.object(self.worker.subprocess, "Popen", return_value=proc) as popen:
                self.assertEqual(self.worker.make_cache(
                    self.valid_job(cache={"key": "k", "paths": [".cache"]})), b"archive")
            archive_command = popen.call_args.args[0]
            self.assertEqual(archive_command[archive_command.index("-C") + 1], workdir)


class FargateControlTest(unittest.TestCase):
    def setUp(self):
        self.control = load("fargate_control", "control/lambda_function.py", CONTROL_ENV)
        self.control._secrets = {"job_key": "secret"}

    def test_rejects_a_signature_not_issued_by_api(self):
        envelope = signed_job()
        envelope["sig"] = "x" * 64
        with self.assertRaises(PermissionError):
            self.control.verify(envelope)

    def test_rejects_stale_task_attempt(self):
        with self.assertRaisesRegex(PermissionError, "stale"):
            self.control._assert_owner({"attempt": {"N": "2"}, "status": {"S": "running"}}, 1, "task")


class FargateReaperTest(unittest.TestCase):
    def setUp(self):
        self.reaper = load("fargate_reaper", "reaper/lambda_function.py", REAPER_ENV)
        self.reaper.ecs = mock.MagicMock()
        self.reaper.ddb = mock.MagicMock()
        self.reaper.s3 = mock.MagicMock()
        self.reaper.sqs = mock.MagicMock()
        self.reaper.ecs.describe_tasks.return_value = {"tasks": [{"tags": [
            {"key": "job_id", "value": "job-1"}, {"key": "attempt", "value": "0"},
            {"key": "slot_id", "value": "0"}]}]}
        self.reaper.ddb.get_item.return_value = {"Item": {
            "attempt": {"N": "0"}, "status": {"S": "running"}, "task_arn": {"S": "task-1"},
            "owner_task_arn": {"S": "task-1"}, "job_key": {"S": "dispatch/job-1.json"},
            "slot_id": {"S": "0"}}}
        self.reaper._retry = mock.MagicMock()
        self.reaper.s3.get_object.return_value = {"Body": io.BytesIO(json.dumps(signed_job()).encode())}

    def event(self):
        return {"detail": {"lastStatus": "STOPPED", "clusterArn": "cluster", "taskArn": "task-1"}}

    def test_requeues_unfinished_job_with_next_attempt(self):
        self.reaper.handler(self.event(), None)
        self.reaper.sqs.send_message.assert_called_once()
        body = json.loads(self.reaper.sqs.send_message.call_args.kwargs["MessageBody"])
        self.assertEqual(body["attempt"], 1)

    def test_does_not_requeue_completed_job(self):
        self.reaper.ddb.get_item.return_value["Item"]["status"] = {"S": "done"}
        result = self.reaper.handler(self.event(), None)
        self.reaper.sqs.send_message.assert_not_called()
        self.assertEqual(result, {"released": "job-1"})
        self.reaper.ddb.update_item.assert_called_once()
        self.reaper.s3.get_object.assert_not_called()

    def test_sends_final_failed_attempt_to_dlq(self):
        self.reaper.ecs.describe_tasks.return_value["tasks"][0]["tags"][1]["value"] = "4"
        item = self.reaper.ddb.get_item.return_value["Item"]
        item["attempt"] = {"N": "4"}
        self.reaper.handler(self.event(), None)
        self.reaper.sqs.send_message.assert_called_once()
        self.assertEqual(self.reaper.sqs.send_message.call_args.kwargs["QueueUrl"], "dlq")
        self.reaper.s3.put_object.assert_called()


if __name__ == "__main__":
    unittest.main()
