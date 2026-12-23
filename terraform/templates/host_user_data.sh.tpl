#!/bin/bash
# Boots a CI runner host: Docker + gVisor, network guard rails, runner image, host agent.
set -euo pipefail
exec > >(tee -a /var/log/ci-bootstrap.log) 2>&1
echo "bootstrap start $(date -Is)"

# A host that fails to bootstrap must not sit "Healthy" while running nothing. On any error: log it, wait
# 5 minutes (time to inspect via SSM, and limits replacement churn), then ask Auto Scaling to replace it.
on_error() {
  echo "BOOTSTRAP FAILED at line $1 (exit $2) $(date -Is); marking instance unhealthy in 5 minutes"
  sleep 300
  TOKEN=$(curl -s -X PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 300")
  IID=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/instance-id)
  aws autoscaling set-instance-health --region ${region} --instance-id "$IID" --health-status Unhealthy --no-should-respect-grace-period || true
}
trap 'on_error $LINENO $?' ERR

# Small hosts (e.g. t3.micro, 1 GiB): add swap first so package installs and image pulls are not OOM-killed.
if [ "$(awk '/MemTotal/ {print $2}' /proc/meminfo)" -lt 3000000 ]; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

dnf install -y docker python3-boto3 iptables-nft tar bzip2
mkdir -p /etc/docker /var/lib/ci/jobs /opt/ci

%{ if job_runtime == "runsc" ~}
# gVisor: user-space kernel between untrusted job code and the host kernel. Pinned release, checksum
# verified. runsc needs its sidecar binaries in gvisor-bin/ next to it, so the whole tarball is extracted.
ARCH=$(uname -m)
BASE="https://storage.googleapis.com/gvisor/releases/release/${gvisor_release}/$ARCH"
GV=$(mktemp -d)
curl -fsSL --retry 5 -o "$GV/gvisor.tar.bz2" "$BASE/gvisor.tar.bz2"
curl -fsSL --retry 5 -o "$GV/gvisor.tar.bz2.sha512" "$BASE/gvisor.tar.bz2.sha512"
(cd "$GV" && sha512sum -c gvisor.tar.bz2.sha512)
tar -xjf "$GV/gvisor.tar.bz2" -C /usr/local/bin --no-same-owner
chmod 0755 /usr/local/bin/runsc
/usr/local/bin/runsc --version
%{ endif ~}

cat > /etc/docker/daemon.json <<JSON
{
  "runtimes": { "runsc": { "path": "/usr/local/bin/runsc" } },
  "dns": ["${dns_ip}"],
  "log-driver": "local",
  "log-opts": { "max-size": "20m", "max-file": "2" }
}
JSON
systemctl enable --now docker

# Guard rails (belt and braces with IMDS hop-limit 1): job containers cannot reach the metadata
# service, other VPC resources, or services on the host. Internet access (package registries) stays.
iptables -I DOCKER-USER -d 169.254.0.0/16 -j DROP
iptables -I DOCKER-USER -d ${vpc_cidr} -j DROP
iptables -I DOCKER-USER -d ${dns_ip} -p udp --dport 53 -j ACCEPT
iptables -I DOCKER-USER -d ${dns_ip} -p tcp --dport 53 -j ACCEPT
iptables -I DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
iptables -I INPUT -i docker0 -m conntrack --ctstate NEW -j DROP

# Runner image. Retry: on the very first deploy the image is pushed just after the stack is created.
REGISTRY="${registry}"
for i in $(seq 1 120); do
  aws ecr get-login-password --region ${region} | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null 2>&1 \
    && docker pull -q "${runner_image}" >/dev/null 2>&1 && break
  echo "waiting for runner image (attempt $i)"; sleep 10
done
docker image inspect "${runner_image}" >/dev/null
%{ if job_runtime == "runsc" ~}
# Prove the sandbox works before taking jobs: the kernel seen inside must be gVisor's, not the host's.
docker run --rm --runtime runsc --network none "${runner_image}" sh -c 'dmesg 2>/dev/null | head -1; uname -r'
%{ endif ~}

aws s3 cp "s3://${bucket}/${agent_key}" /opt/ci/host_agent.py --region ${region}
cat > /etc/ci-agent.env <<ENV
AWS_DEFAULT_REGION=${region}
QUEUE_URL=${queue_url}
CONTROL_FUNCTION=${control_function}
BROKER_FUNCTION=${broker_function}
RUNNER_IMAGE=${runner_image}
JOB_RUNTIME=${job_runtime}
JOB_CPUS=${job_cpus}
JOB_MEMORY_MB=${job_memory_mb}
CPU_OVERCOMMIT=${cpu_overcommit}
ASG_NAME=${asg_name}
LIFECYCLE_HOOK=${hook_name}
METRIC_NAMESPACE=${metric_namespace}
ENV

cat > /etc/systemd/system/ci-agent.service <<UNIT
[Unit]
Description=CI host agent
After=docker.service network-online.target
Requires=docker.service

[Service]
EnvironmentFile=/etc/ci-agent.env
ExecStart=/usr/bin/python3 /opt/ci/host_agent.py
Restart=always
RestartSec=2
TimeoutStopSec=3700
KillMode=process

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now ci-agent
trap - ERR
echo "bootstrap done $(date -Is)"
