"""Fleet scaler: sizes the host Auto Scaling group from the job backlog, every ~10 s.

Why not plain ASG target tracking: it reacts on 1-minute CloudWatch data after several datapoints
(minutes), far too slow for a 50x step. This reads the queue directly and scales OUT immediately and
fully (to max_hosts), and scales IN gradually. Scale-in is safe: the lifecycle hook makes each host
drain its running jobs before it terminates.

  demand      = visible (waiting) + in-flight (running) messages
  hosts wanted = ceil((demand * (1 + headroom) + warm_slots) / slots_per_host), clamped to [min, max]

`headroom` and `warm_slots` are the cost/latency dial: free slots that already exist when a burst
arrives are what make job starts fast, because a brand-new host takes about a minute to boot.
"""
import math, os, time
import boto3

QUEUE_URL = os.environ["QUEUE_URL"]
ASG_NAME = os.environ["ASG_NAME"]
SLOTS = max(1, int(os.environ.get("SLOTS_PER_HOST", "8")))
HEADROOM = float(os.environ.get("HEADROOM_PERCENT", "25")) / 100
WARM_SLOTS = int(os.environ.get("WARM_SLOTS", "4"))
SCALE_IN_PERCENT = float(os.environ.get("SCALE_IN_PERCENT", "10")) / 100
LOOPS, INTERVAL = int(os.environ.get("LOOPS", "5")), int(os.environ.get("INTERVAL_SECONDS", "10"))
NAMESPACE = os.environ.get("METRIC_NAMESPACE", "CIRunners")

sqs, asg, cw = boto3.client("sqs"), boto3.client("autoscaling"), boto3.client("cloudwatch")


def wanted_hosts(visible, in_flight, slots, headroom, warm_slots, min_hosts, max_hosts):
    demand = visible + in_flight
    want = math.ceil((demand * (1 + headroom) + warm_slots) / slots)
    return max(min_hosts, min(max_hosts, want))


def next_capacity(current, want, scale_in_fraction, allow_scale_in):
    """Scale out all the way at once; scale in by at most a fraction per minute."""
    if want > current:
        return want
    if want < current and allow_scale_in:
        return max(want, current - max(1, int(current * scale_in_fraction)))
    return current


def step(allow_scale_in):
    a = sqs.get_queue_attributes(QueueUrl=QUEUE_URL, AttributeNames=[
        "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
    visible, in_flight = int(a["ApproximateNumberOfMessages"]), int(a["ApproximateNumberOfMessagesNotVisible"])
    g = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[ASG_NAME])["AutoScalingGroups"][0]
    current, lo, hi = g["DesiredCapacity"], g["MinSize"], g["MaxSize"]
    want = wanted_hosts(visible, in_flight, SLOTS, HEADROOM, WARM_SLOTS, lo, hi)
    target = next_capacity(current, want, SCALE_IN_PERCENT, allow_scale_in)
    if target != current:
        asg.set_desired_capacity(AutoScalingGroupName=ASG_NAME, DesiredCapacity=target, HonorCooldown=False)
        print({"scale": f"{current}->{target}", "want": want, "visible": visible, "in_flight": in_flight})
    return {"visible": visible, "in_flight": in_flight, "want": want, "desired": target,
            "in_service": sum(1 for i in g["Instances"] if i["LifecycleState"] == "InService")}


def publish(m):
    cw.put_metric_data(Namespace=NAMESPACE + "/Fleet", MetricData=[
        {"MetricName": "QueueVisible", "Value": m["visible"]}, {"MetricName": "JobsInFlight", "Value": m["in_flight"]},
        {"MetricName": "HostsWanted", "Value": m["want"]}, {"MetricName": "HostsDesired", "Value": m["desired"]},
        {"MetricName": "HostsInService", "Value": m["in_service"]}])


def handler(event, context):
    last = {}
    for i in range(LOOPS):
        last = step(allow_scale_in=(i == LOOPS - 1))
        if i < LOOPS - 1:
            time.sleep(INTERVAL)
    publish(last)
    return last
