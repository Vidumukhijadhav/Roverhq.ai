#!/bin/bash
# Run on every boot (ExecStartPre). Host-level hardening + forwarding.
set -e
# Side-channel defence: never co-schedule two tenants on SMT siblings. (Halves vCPU count; see README.)
if [ "${SMT_OFF:-1}" = "1" ] && [ -w /sys/devices/system/cpu/smt/control ]; then
  echo off > /sys/devices/system/cpu/smt/control || true
fi
sysctl -qw net.ipv4.ip_forward=1
sysctl -qw net.ipv4.conf.all.rp_filter=1
sysctl -qw fs.protected_hardlinks=1
nft delete table inet ci_host 2>/dev/null || true
nft delete table ip ci_hostnat 2>/dev/null || true
nft -f - <<'EOF'
table inet ci_host {
  chain input { type filter hook input priority -10; policy accept; iifname "vh*" drop }
  chain forward { type filter hook forward priority -10; policy accept;
    iifname "vh*" ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 100.64.0.0/10 } drop }
}
table ip ci_hostnat { chain post { type nat hook postrouting priority 100; ip saddr 10.200.0.0/16 masquerade } }
EOF
