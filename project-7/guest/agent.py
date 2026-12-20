#!/usr/bin/env python3
"""Guest agent (PID 1's child inside the microVM). One job per VM, then the VM is destroyed.

Protocol over vsock port 5000: one JSON header line + raw bytes.
Request : {"op":"run","now":ts,"seed":hex,"script":str,"env":{},"timeout":int,
           "restore_bytes":N,"save_paths":[...]}\n + N bytes (tar of cache)
Response: {"exit":int,"log_bytes":L,"cache_bytes":C}\n + L bytes log + C bytes tar
"""
import fcntl, json, os, pwd, re, signal, socket, struct, subprocess, sys

PORT = 5000
RUNNER = pwd.getpwnam("runner")
HOME = RUNNER.pw_dir
MAX_OUT = 8 << 20
MAX_CACHE = 512 << 20
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def demote():
    os.setgroups([])
    os.setgid(RUNNER.pw_gid)
    os.setuid(RUNNER.pw_uid)
    os.umask(0o022)
    import ctypes
    ctypes.CDLL(None).prctl(38, 1, 0, 0, 0)  # PR_SET_NO_NEW_PRIVS


def handle(conn):
    f = conn.makefile("rwb")
    line = f.readline(1 << 22)
    if not line:
        return
    req = json.loads(line)
    if req["op"] == "ping":
        f.write(b'{"ok":true}\n'); f.flush(); return

    # A restored snapshot has a stale clock and duplicated RNG state: fix both.
    subprocess.run(["date", "-u", "-s", "@%d" % int(req["now"])], stdout=subprocess.DEVNULL, check=False)
    # Writing to /dev/urandom alone does NOT reseed the CRNG immediately (clones would share
    # random output for minutes). Credit the entropy and force a reseed.
    seed = bytes.fromhex(req["seed"])
    with open("/dev/random", "wb") as r:
        try:
            fcntl.ioctl(r, 0x40085203, struct.pack("ii", len(seed) * 8, len(seed)) + seed)  # RNDADDENTROPY
            fcntl.ioctl(r, 0x5207)                                                          # RNDRESEEDCRNG
        except OSError:
            r.write(seed)

    n = int(req["restore_bytes"])
    if n:
        data = f.read(n)
        subprocess.run(["tar", "-x", "--no-same-owner", "-C", HOME, "-f", "-"], input=data,
                       preexec_fn=demote, check=False, timeout=300)

    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": HOME, "USER": "runner", "LANG": "C.UTF-8"}
    env.update({k: str(v) for k, v in req.get("env", {}).items() if ENV_KEY.match(k) and k != "PATH"})
    p = subprocess.Popen(["bash", "-c", req["script"]], cwd=HOME + "/work", env=env, preexec_fn=demote,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=int(req["timeout"]))
        code = p.returncode
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        out, _ = p.communicate()
        code = 124
    out = out[-MAX_OUT:]

    cache = b""
    if code == 0 and req.get("save_paths"):
        t = subprocess.run(["tar", "-c", "-C", HOME, "-f", "-", "--"] + req["save_paths"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, preexec_fn=demote, timeout=300)
        if t.returncode == 0 and len(t.stdout) <= MAX_CACHE:
            cache = t.stdout

    f.write(json.dumps({"exit": code, "log_bytes": len(out), "cache_bytes": len(cache)}).encode() + b"\n")
    f.write(out); f.write(cache); f.flush()


def main():
    s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    s.bind((socket.VMADDR_CID_ANY, PORT))
    s.listen(1)
    while True:
        conn, _ = s.accept()
        try:
            handle(conn)
        except Exception as e:  # keep serving; host will treat a broken stream as infra failure
            print("handler error:", e, file=sys.stderr)
        finally:
            conn.close()


if __name__ == "__main__":
    main()
