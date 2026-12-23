#!/usr/bin/env bash
# Measures start latency of a hardened, unprivileged, network-less runner container on THIS machine
# and verifies the sandbox restrictions. Needs a running Docker daemon.
#   demo/coldstart_bench.sh [runs=30] [image=public.ecr.aws/docker/library/alpine:3.20]
#
# What this proves: with the image already on the host (the "warm host" case), an isolated runner
# starts well under 2 s. What it does NOT prove: the start time of a freshly booted host (the warm slots hide that)
# or microVM snapshot restore - see ARCHITECTURE.md.
set -euo pipefail
RUNS="${1:-30}"
IMAGE="${2:-public.ecr.aws/docker/library/alpine:3.20}"

docker info >/dev/null 2>&1 || { echo "Docker daemon is not running - start Docker Desktop first." >&2; exit 2; }
docker image inspect "$IMAGE" >/dev/null 2>&1 || docker pull -q "$IMAGE" >/dev/null

# Same restrictions the runner should have: non-root, no caps, no privilege escalation, read-only
# rootfs, tiny writable tmpfs, no network (IMDS/credentials unreachable), CPU/mem/pid limits.
HARDEN=(--rm --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges
        --read-only --tmpfs /work:rw,size=64m,mode=1777 --network none
        --pids-limit 256 --memory 512m --cpus 1)

echo "== Sandbox checks (image: $IMAGE) =="
docker run "${HARDEN[@]}" "$IMAGE" sh -c '
  ok(){ printf "  [PASS] %s\n" "$1"; }; bad(){ printf "  [FAIL] %s\n" "$1"; FAIL=1; }
  [ "$(id -u)" != 0 ]                          && ok "runs as non-root (uid $(id -u))"      || bad "running as root"
  grep -q "^CapEff:.*0000000000000000" /proc/self/status && ok "zero Linux capabilities"    || bad "has capabilities"
  grep -q "^NoNewPrivs:.*1" /proc/self/status  && ok "no_new_privs set"                      || bad "no_new_privs missing"
  ( touch /etc/pwned ) 2>/dev/null             && bad "rootfs writable"                      || ok "root filesystem is read-only"
  ( echo x > /work/ok ) 2>/dev/null            && ok "scratch tmpfs writable"                || bad "no scratch space"
  ( wget -q -T2 -O- http://169.254.169.254/ ) >/dev/null 2>&1 && bad "metadata service reachable" || ok "cloud metadata/credentials endpoint unreachable"
  ( wget -q -T2 -O- http://1.1.1.1/ ) >/dev/null 2>&1          && bad "internet reachable"        || ok "no network egress by default"
  exit ${FAIL:-0}'

echo
echo "== Cold start: $RUNS x 'docker run' of a hardened container (image already on host) =="
python3 - "$RUNS" "$IMAGE" "${HARDEN[@]}" <<'PY'
import statistics, subprocess, sys, time
runs, image, flags = int(sys.argv[1]), sys.argv[2], sys.argv[3:]
cmd = ["docker", "run", *flags, image, "true"]
subprocess.run(cmd, check=True)                      # discard first run (cache effects)
t = []
for _ in range(runs):
    s = time.perf_counter(); subprocess.run(cmd, check=True); t.append(time.perf_counter() - s)
t.sort(); q = lambda p: t[min(len(t) - 1, int(p * len(t)))]
print(f"  runs={runs}  min={t[0]:.2f}s  p50={q(.5):.2f}s  p95={q(.95):.2f}s  max={t[-1]:.2f}s")
print(f"  <2s target: {'MET' if q(.95) < 2 else 'MISSED'} at p95 (includes docker CLI + VM-hop overhead on macOS)")
PY
