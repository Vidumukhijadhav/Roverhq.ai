#!/usr/bin/env python3
"""Capacity + cost model for the 50x spike. This is a MODEL, not a measurement: every number is an
assumption exposed as a flag. Use it to size the warm pool and to compare cost, then verify with
real load (see TESTING.md).

    python3 demo/spike_sim.py                       # defaults: 2k baseline -> 100k peak
    python3 demo/spike_sim.py --baseline 500 --spike 50 --boot 25

Key insight it demonstrates: a runner can start in <2 s ONLY if a warm slot already exists. Fresh
hosts take `--boot` seconds, so to absorb a step of 50x with <2 s starts you need warm headroom of
about  (spike arrival rate) x (host boot time). The pool size is therefore the cost/latency dial.
"""
import argparse, math, random

# Approximate us-east-1 list prices in USD (verify before quoting; they change).
EC2_VCPU_HR_OD, EC2_SPOT_DISCOUNT = 0.0504, 0.65     # m7i-class, per vCPU-hour


def simulate(a, pool_frac, rng):
    mean_job = a.job_min * 60
    base_rate = a.baseline / mean_job                    # jobs/s at baseline (Little's law)
    # timeline in 1 s ticks: ramp-less step to spike_x for spike_min minutes
    t_spike0, t_spike1 = 300, 300 + a.spike_min * 60
    total_t = t_spike1 + 600
    slots_per_host = a.slots_per_host
    hosts_ready, boots = math.ceil(a.baseline * (1 + pool_frac) / slots_per_host), []
    busy, running, waits = 0, [], []
    queue = []                                           # arrival timestamps waiting for a slot
    peak = 0
    host_seconds = 0.0
    for t in range(total_t):
        rate = base_rate * (a.spike if t_spike0 <= t < t_spike1 else 1)
        arrivals = _poisson(rng, rate)
        queue.extend([t] * arrivals)
        running = [e for e in running if e > t]          # finished jobs free their slot
        busy = len(running)
        # autoscaler: target = demand (running+queued) * (1+pool_frac), host boot delay applies
        want = math.ceil((busy + len(queue)) * (1 + pool_frac) / slots_per_host)
        have = hosts_ready + len(boots)
        if want > have:
            boots += [t + a.boot] * (want - have)
        elif want < hosts_ready - 1 and t % 30 == 0:
            hosts_ready = max(want, math.ceil(a.baseline / slots_per_host))   # scale-in is lazy
        ready_now = [b for b in boots if b <= t]
        hosts_ready += len(ready_now)
        boots = [b for b in boots if b > t]
        free = hosts_ready * slots_per_host - busy
        start = min(free, len(queue))
        for arr in queue[:start]:
            wait = (t - arr) + a.restore                 # snapshot restore once a slot exists
            waits.append(wait)
            running.append(t + max(5, rng.lognormvariate(math.log(mean_job) - 0.18, 0.6)))
        queue = queue[start:]
        peak = max(peak, len(running))
        host_seconds += hosts_ready
    waits.sort()
    pct = lambda p: waits[min(len(waits) - 1, int(p * len(waits)))]
    return {"peak": peak, "p50": pct(.5), "p99": pct(.99),
            "lt2": sum(1 for w in waits if w < 2) / len(waits),
            "host_hr": host_seconds / 3600, "jobs": len(waits)}


def _poisson(rng, lam):
    if lam > 50:
        return max(0, round(rng.gauss(lam, math.sqrt(lam))))
    l, k, p = math.exp(-lam), 0, 1.0
    while p > l:
        k += 1
        p *= rng.random()
    return k - 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", type=int, default=2000, help="steady concurrent jobs")
    ap.add_argument("--spike", type=int, default=50, help="spike multiplier")
    ap.add_argument("--spike-min", type=int, default=10, help="spike duration (minutes)")
    ap.add_argument("--job-min", type=float, default=4, help="mean job length (minutes)")
    ap.add_argument("--boot", type=int, default=40, help="seconds to add a fresh host (pre-baked AMI)")
    ap.add_argument("--restore", type=float, default=0.4, help="seconds to restore a microVM snapshot")
    ap.add_argument("--slots-per-host", type=int, default=32, help="microVMs per host (16 vCPU, 2:1 overcommit)")
    ap.add_argument("--vcpu", type=int, default=1, help="vCPU per runner")
    ap.add_argument("--interrupt-hr", type=float, default=0.05, help="spot interruption rate per host-hour")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    rng = random.Random(a.seed)

    print(f"Baseline {a.baseline} concurrent -> spike x{a.spike} = {a.baseline*a.spike:,} concurrent "
          f"for {a.spike_min} min; host boot {a.boot}s, snapshot restore {a.restore}s\n")
    print(f"{'warm headroom':>14} {'peak runners':>13} {'p50 start':>10} {'p99 start':>10} "
          f"{'<2s starts':>11} {'host-hours':>11} {'EC2-spot $':>11}")
    rows = []
    for frac in (0.1, 0.5, 1.0, 3.0, 10.0, 25.0):
        r = simulate(a, frac, rng)
        cost = r["host_hr"] * 16 * EC2_VCPU_HR_OD * (1 - EC2_SPOT_DISCOUNT)   # 16-vCPU hosts
        rows.append((frac, r, cost))
        print(f"{frac:>13.0%} {r['peak']:>13,} {r['p50']:>9.1f}s {r['p99']:>9.1f}s "
              f"{r['lt2']:>10.1%} {r['host_hr']:>11,.0f} {cost:>11,.0f}")

    # Cost of the same work (runner-hours), no idle headroom.
    runner_hr = sum(r["jobs"] for _, r, _ in rows[:1]) * a.job_min / 60
    ec2_od = runner_hr * a.vcpu * EC2_VCPU_HR_OD * 0.5            # 2:1 overcommit
    print(f"\nSame {runner_hr:,.0f} runner-hours of work, no idle headroom:")
    print(f"  EC2 On-Demand hosts          ${ec2_od:>10,.0f}   (1.00x)")
    print(f"  EC2 Spot hosts              ${ec2_od*(1-EC2_SPOT_DISCOUNT):>10,.0f}   ({1-EC2_SPOT_DISCOUNT:.2f}x)")

    p_int = 1 - math.exp(-a.interrupt_hr * a.job_min / 60)
    print(f"\nSpot interruption: ~{p_int:.2%} of jobs hit a reclaim (rate {a.interrupt_hr}/host-hr, "
          f"{a.job_min:g}-min jobs); SQS redelivers them to another host, rework overhead ~{p_int/2:.2%} of compute.")
    print("\nRead it as: pick the smallest headroom whose '<2s starts' meets your SLO; the price of "
          "instant starts is idle warm slots.\nCheaper levers: shorten --boot (stopped-instance warm "
          "pool, smaller AMI), ramp-aware predictive scaling, queue the long tail (SLO on p99 not max).")


if __name__ == "__main__":
    main()
