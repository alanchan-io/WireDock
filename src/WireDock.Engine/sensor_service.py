"""WireDock sensor bridge.

Reads the device's live spatial orientation via the ready-made
``pymobiledevice3 developer core-device monitor-spatial-orientation`` command
(no custom CoreDevice protocol) and rebroadcasts compact JSON lines to the
WinUI host over a token-protected loopback TCP socket.

Only capabilities actually exposed by the device are forwarded. On this iPhone
those are pitch / roll / yaw / quaternion (spatialOrientation=true); raw
gyroscope, magnetometer and live compass streams are NOT available from the
current pymobiledevice3 CoreDevice CLI and are deliberately not fabricated.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import threading
import time
from typing import Optional

TOKEN_SIZE = 32


def log(msg: str) -> None:
    print(f"[sensor-service] {msg}", flush=True)


def read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socket closed")
        buf.extend(chunk)
    return bytes(buf)


class SensorHub:
    def __init__(self, token: str) -> None:
        self.token = token
        self.clients: set[socket.socket] = set()
        self.lock = threading.Lock()
        self.latest: Optional[bytes] = None

    def add(self, sock: socket.socket) -> bool:
        try:
            tok = read_exact(sock, TOKEN_SIZE).rstrip(b"\x00").decode()
        except Exception:
            return False
        if tok != self.token:
            return False
        with self.lock:
            self.clients.add(sock)
        return True

    def remove(self, sock: socket.socket) -> None:
        with self.lock:
            self.clients.discard(sock)
        try:
            sock.close()
        except Exception:
            pass

    def publish(self, line: bytes) -> None:
        self.latest = line
        dead = []
        with self.lock:
            clients = list(self.clients)
        for c in clients:
            try:
                c.sendall(line)
            except Exception:
                dead.append(c)
        for c in dead:
            self.remove(c)

    def serve_forever(self, port: int) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port))
        srv.listen(8)
        log(f"sensor hub listening on 127.0.0.1:{port}")
        while True:
            conn, _ = srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if not self.add(conn):
                conn.close()
                continue
            log("client connected")
            if self.latest:
                try:
                    conn.sendall(self.latest)
                except Exception:
                    self.remove(conn)


def _angle_deg(entry: dict) -> float:
    """Convert CoreDevice Measurement {value, unit.converter.coefficient} to degrees."""
    val = float(entry.get("value", 0.0))
    unit = entry.get("unit") or {}
    conv = unit.get("converter") or {}
    return val * float(conv.get("coefficient", 57.29577951308232)) + float(conv.get("constant", 0.0))


def flatten_update(raw: dict) -> dict:
    q = raw.get("quaternion") or {}
    return {
        "ts": float(raw.get("timestamp", 0.0)),
        "pitch": round(_angle_deg(raw.get("pitch") or {}), 2),
        "roll": round(_angle_deg(raw.get("roll") or {}), 2),
        "yaw": round(_angle_deg(raw.get("yaw") or {}), 2),
        "qx": float(q.get("x", 0.0)),
        "qy": float(q.get("y", 0.0)),
        "qz": float(q.get("z", 0.0)),
        "qw": float(q.get("w", 1.0)),
    }


def monitor_loop(hub: SensorHub, interval: float) -> None:
    backoff = 0.5
    while True:
        cmd = [
            sys.executable, "-u", "-m", "pymobiledevice3",
            "developer", "core-device", "monitor-spatial-orientation",
            "--threshold", "1", "--interval", str(interval),
        ]
        log("starting monitor-spatial-orientation")
        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line.startswith("{"):
                    if line:
                        log("cli: " + line[:200])
                    continue
                try:
                    raw = json.loads(line)
                    compact = flatten_update(raw)
                    hub.publish((json.dumps(compact, separators=(",", ":")) + "\n").encode())
                except Exception as exc:
                    log(f"parse error: {exc}")
            backoff = 0.5
        except Exception as exc:
            log(f"monitor error: {type(exc).__name__}: {exc}")
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        # Kill the whole tree: .venv launcher spawns a real
                        # Python312 child that otherwise stays bound to the
                        # device's CoreDevice motion service.
                        subprocess.run(
                            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=3,
                        )
                        proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        log(f"monitor exited; retry in {backoff:.1f}s")
        time.sleep(backoff)
        backoff = min(backoff * 1.5, 3.0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--token", default="wiredock-local")
    ap.add_argument("--interval", type=float, default=0.1)
    args = ap.parse_args()

    hub = SensorHub(args.token)
    threading.Thread(target=hub.serve_forever, args=(args.port,), daemon=True).start()
    monitor_loop(hub, args.interval)


if __name__ == "__main__":
    main()
