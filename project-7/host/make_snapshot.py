#!/usr/bin/env python3
"""Boot the guest once, wait until its agent listens, then take a full snapshot.
Paths are RELATIVE (rootfs.ext4, v.sock) so they resolve inside every jailer chroot later."""
import json, os, shutil, subprocess, sys, time
import fc

ROOT = os.environ.get("CI_ROOT", "/opt/ci")
BUILD = f"{ROOT}/build"
SNAP = f"{ROOT}/snap"
VCPUS, MEM = int(os.environ.get("VM_VCPUS", "2")), int(os.environ.get("VM_MEM_MIB", "4096"))
SOCK = "/tmp/fc-build.sock"


def sh(*a, check=True):
    return subprocess.run(a, check=check, capture_output=True, text=True)


MARKER = "/run/ci-snapshot.ok"   # /run is tmpfs: cleared every boot, so each new host regenerates


def main():
    if os.path.exists(MARKER) and os.path.exists(f"{SNAP}/mem"):
        print("snapshot already generated this boot"); return
    os.makedirs(SNAP, exist_ok=True)
    # Always boot from the pristine image so every snapshot starts from identical, clean disk state.
    subprocess.run(["cp", "--reflink=auto", f"{BUILD}/rootfs.pristine.ext4", f"{BUILD}/rootfs.ext4"], check=True)
    for f in ("vmstate", "mem", "v.sock"):
        try: os.remove(f"{BUILD}/{f}")
        except FileNotFoundError: pass
    sh("ip", "link", "del", "tap0", check=False)
    sh("ip", "tuntap", "add", "tap0", "mode", "tap")
    sh("ip", "addr", "add", "172.16.0.1/24", "dev", "tap0")
    sh("ip", "link", "set", "tap0", "up")
    try: os.remove(SOCK)
    except FileNotFoundError: pass

    p = subprocess.Popen([f"{ROOT}/bin/firecracker", "--api-sock", SOCK], cwd=BUILD)
    try:
        while not os.path.exists(SOCK): time.sleep(0.05)
        fc.api(SOCK, "PUT", "/boot-source", {"kernel_image_path": "vmlinux",
               "boot_args": "console=ttyS0 reboot=k panic=1 pci=off random.trust_cpu=on init=/init.sh"})
        fc.api(SOCK, "PUT", "/drives/rootfs", {"drive_id": "rootfs", "path_on_host": "rootfs.ext4",
               "is_root_device": True, "is_read_only": False})
        fc.api(SOCK, "PUT", "/network-interfaces/eth0", {"iface_id": "eth0", "host_dev_name": "tap0",
               "guest_mac": "AA:FC:00:00:00:01"})
        fc.api(SOCK, "PUT", "/vsock", {"guest_cid": 3, "uds_path": "v.sock"})
        fc.api(SOCK, "PUT", "/machine-config", {"vcpu_count": VCPUS, "mem_size_mib": MEM})
        fc.api(SOCK, "PUT", "/actions", {"action_type": "InstanceStart"})

        for _ in range(200):  # wait for guest agent
            try:
                s = fc.vsock(f"{BUILD}/v.sock", 5000, timeout=2)
                s.sendall(b'{"op":"ping"}\n')
                if b"ok" in s.recv(64):
                    s.close(); break
            except Exception:
                time.sleep(0.1)
        else:
            sys.exit("guest agent never became ready")
        time.sleep(1)  # let boot settle

        fc.api(SOCK, "PATCH", "/vm", {"state": "Paused"})
        fc.api(SOCK, "PUT", "/snapshot/create", {"snapshot_type": "Full",
               "snapshot_path": "vmstate", "mem_file_path": "mem"})
    finally:
        p.kill(); p.wait()
        sh("ip", "link", "del", "tap0", check=False)

    # The golden rootfs MUST be the disk state at snapshot time (not the pristine image).
    for f in ("vmstate", "mem"):
        shutil.move(f"{BUILD}/{f}", f"{SNAP}/{f}")
        os.chmod(f"{SNAP}/{f}", 0o444)
    shutil.move(f"{BUILD}/rootfs.ext4", f"{SNAP}/rootfs.ext4")
    shutil.copy(f"{BUILD}/vmlinux", f"{SNAP}/vmlinux")
    open(MARKER, "w").close()
    print("snapshot ready in", SNAP)


if __name__ == "__main__":
    main()
