"""Tiny Firecracker helpers: HTTP over unix socket, and host->guest vsock."""
import http.client, json, socket


class _Conn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(self._path)


def api(sock_path, method, path, body=None):
    c = _Conn(sock_path)
    c.request(method, path, json.dumps(body) if body is not None else None,
              {"Content-Type": "application/json", "Accept": "application/json"})
    r = c.getresponse()
    data = r.read().decode()
    c.close()
    if r.status >= 300:
        raise RuntimeError(f"{method} {path} -> {r.status} {data}")
    return data


def vsock(uds_path, port=5000, timeout=60):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    s.connect(uds_path)
    s.sendall(f"CONNECT {port}\n".encode())
    line = b""
    while not line.endswith(b"\n"):
        ch = s.recv(1)
        if not ch:
            raise RuntimeError("vsock closed during CONNECT")
        line += ch
    if not line.startswith(b"OK"):
        raise RuntimeError(f"vsock CONNECT failed: {line!r}")
    return s
