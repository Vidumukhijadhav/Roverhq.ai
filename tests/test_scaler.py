import unittest

from helpers import load

scaler = load("scaler_mod", "scaler/lambda_function.py", {"QUEUE_URL": "q", "ASG_NAME": "asg"})


class ScalerMathTest(unittest.TestCase):
    def want(self, visible, in_flight, slots=8, headroom=0.25, warm=4, lo=1, hi=100):
        return scaler.wanted_hosts(visible, in_flight, slots, headroom, warm, lo, hi)

    def test_idle_fleet_keeps_warm_slots_and_minimum(self):
        self.assertEqual(self.want(0, 0), 1)
        self.assertEqual(self.want(0, 0, warm=40), 5)

    def test_headroom_leaves_free_slots_during_load(self):
        self.assertEqual(self.want(0, 80), 13)         # (80 * 1.25 + 4 warm) / 8 slots = 13 hosts
        self.assertEqual(self.want(40, 40), 13)        # waiting and running jobs both count

    def test_burst_is_capped_at_max_hosts(self):
        self.assertEqual(self.want(100000, 0), 100)

    def test_scales_out_fully_in_one_step(self):
        self.assertEqual(scaler.next_capacity(2, 90, 0.1, allow_scale_in=False), 90)

    def test_scale_in_is_gradual_and_only_when_allowed(self):
        self.assertEqual(scaler.next_capacity(100, 2, 0.1, allow_scale_in=False), 100)
        self.assertEqual(scaler.next_capacity(100, 2, 0.1, allow_scale_in=True), 90)
        self.assertEqual(scaler.next_capacity(3, 2, 0.1, allow_scale_in=True), 2)     # never overshoots, at least 1 step
        self.assertEqual(scaler.next_capacity(5, 5, 0.1, allow_scale_in=True), 5)


if __name__ == "__main__":
    unittest.main()
