"""Queue-driven scaler (EventBridge, every minute). Scales the spot ASG in *vCPU units*
(ASG instance weighting), so mixed instance sizes work. Loops inside the minute for faster reaction."""
import math, os, time
import boto3

Q = os.environ["QUEUE_URL"]
GROUP = os.environ["ASG_NAME"]
UNITS_PER_JOB = float(os.environ.get("UNITS_PER_JOB", "4"))   # 2 vCPU VM with SMT off = 4 hw threads
HEADROOM = float(os.environ.get("HEADROOM", "1.25"))          # spare capacity = poor-man's warm pool
MIN_UNITS = int(os.environ.get("MIN_UNITS", "0"))
MAX_UNITS = int(os.environ.get("MAX_UNITS", "19200"))
SCALE_IN_STEP = float(os.environ.get("SCALE_IN_STEP", "0.2"))  # shrink at most 20% per tick

sqs, asg = boto3.client("sqs"), boto3.client("autoscaling")


def tick():
    a = sqs.get_queue_attributes(QueueUrl=Q, AttributeNames=[
        "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
    demand = int(a["ApproximateNumberOfMessages"]) + int(a["ApproximateNumberOfMessagesNotVisible"])
    want = max(MIN_UNITS, min(MAX_UNITS, math.ceil(demand * UNITS_PER_JOB * HEADROOM)))
    cur = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[GROUP])["AutoScalingGroups"][0]["DesiredCapacity"]
    if want < cur:
        want = max(want, int(cur * (1 - SCALE_IN_STEP)))
    if want != cur:
        asg.set_desired_capacity(AutoScalingGroupName=GROUP, DesiredCapacity=want, HonorCooldown=False)
    print(f"demand={demand} desired {cur}->{want}")


def handler(event, context):
    while context.get_remaining_time_in_millis() > 20000:
        tick()
        time.sleep(15)
