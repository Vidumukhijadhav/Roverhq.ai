#!/usr/bin/env bash
# Run ONCE as root on an Amazon Linux 2023 *.metal instance (XFS root => reflink clones).
# Afterwards: create an AMI from this instance and pass its id to terraform (var.ami_id).
set -euxo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
A=/opt/ci
FC_VER=v1.10.1
ARCH=$(uname -m)

dnf install -y docker iproute nftables python3-pip tar e2fsprogs wget git xfsprogs procps-ng \
  amazon-cloudwatch-agent logrotate
systemctl enable --now docker
pip3 install -U "boto3>=1.35.20"     # S3 conditional writes (IfNoneMatch) need a recent botocore

mkdir -p $A/bin $A/snap $A/build $A/jail
cd /tmp
curl -fsSL "https://github.com/firecracker-microvm/firecracker/releases/download/${FC_VER}/firecracker-${FC_VER}-${ARCH}.tgz" | tar xz
cp release-${FC_VER}-${ARCH}/firecracker-${FC_VER}-${ARCH} $A/bin/firecracker
cp release-${FC_VER}-${ARCH}/jailer-${FC_VER}-${ARCH} $A/bin/jailer
chmod 755 $A/bin/*

# Guest kernel (Firecracker CI build; includes virtio-vsock)
latest=$(wget "http://spec.ccfc.min.s3.amazonaws.com/?prefix=firecracker-ci/v1.10/${ARCH}/vmlinux-5.10&list-type=2" -O - 2>/dev/null \
  | grep -oP "(?<=<Key>)(firecracker-ci/v1.10/${ARCH}/vmlinux-5\.10\.[0-9]{1,3})(?=</Key>)" | sort -V | tail -1)
wget -q "https://s3.amazonaws.com/spec.ccfc.min/${latest}" -O $A/build/vmlinux

# Guest rootfs from Dockerfile
docker build -t ci-guest "$REPO/guest"
cid=$(docker create ci-guest)
rm -rf /tmp/rootfs && mkdir /tmp/rootfs
docker export "$cid" | tar -x -C /tmp/rootfs
docker rm "$cid"
truncate -s 4G $A/build/rootfs.pristine.ext4
mkfs.ext4 -F -q -d /tmp/rootfs $A/build/rootfs.pristine.ext4

# Per-job rootfs clones must be reflinks (instant). A full 4 GB copy per job would break the 2 s target.
if ! xfs_info / 2>/dev/null | grep -q "reflink=1"; then
  echo "WARNING: root filesystem has no XFS reflink support; per-job rootfs copies will be slow" >&2
fi

# Host-side code
cp "$REPO"/host/{agent.py,fc.py,make_snapshot.py,host_init.sh,cwagent.json} $A/
chmod 755 $A/host_init.sh
cp "$REPO/host/ci-agent.service" /etc/systemd/system/
cat > /etc/logrotate.d/ci-agent <<'EOF'
/var/log/ci-agent.log {
  daily
  rotate 3
  maxsize 200M
  compress
  missingok
  copytruncate
}
EOF
systemctl daemon-reload

python3 $A/make_snapshot.py
echo "DONE. Test with: sudo systemctl start ci-agent (after writing /etc/ci-agent.env), or bake an AMI."
