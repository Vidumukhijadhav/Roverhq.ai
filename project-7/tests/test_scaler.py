import unittest
from unittest import mock

from helpers import load

ENV = {"QUEUE_URL": "q", "ASG_NAME": "ci-hosts", "UNITS_PER_JOB": "4", "HEADROOM": "1.25",
       "MIN_UNITS": "0", "MAX_UNITS": "19200", "SCALE_IN_STEP": "0.2"}


class ScalerTest(unittest.TestCase):
    def setUp(self):
        self.s = load("scaler_lambda", "scaler/lambda_function.py", ENV)
        self.s.sqs, self.s.asg = mock.MagicMock(), mock.MagicMock()

    def run_tick(self, visible, inflight, current):
        self.s.sqs.get_queue_attributes.return_value = {"Attributes": {
            "ApproximateNumberOfMessages": str(visible), "ApproximateNumberOfMessagesNotVisible": str(inflight)}}
        self.s.asg.describe_auto_scaling_groups.return_value = {"AutoScalingGroups": [{"DesiredCapacity": current}]}
        self.s.tick()
        c = self.s.asg.set_desired_capacity.call_args
        return c.kwargs["DesiredCapacity"] if c else current

    def test_scale_out_with_headroom(self):
        self.assertEqual(self.run_tick(80, 20, 0), 500)            # 100 jobs * 4 units * 1.25

    def test_spike_capped_at_max(self):
        self.assertEqual(self.run_tick(1_000_000, 0, 0), 19200)

    def test_scale_in_is_gradual(self):
        self.assertEqual(self.run_tick(0, 0, 1000), 800)

    def test_no_change_no_call(self):
        self.run_tick(80, 20, 500)
        self.s.asg.set_desired_capacity.assert_not_called()


if __name__ == "__main__":
    unittest.main()
