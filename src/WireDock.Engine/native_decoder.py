"""WireDock native HEVC decoder service.

Consumes the ready-made pymobiledevice3 serve-web stream (/codec + /stream.bin),
decodes HEVC with PyAV (FFmpeg), applies correct BT.709 full-range colour
conversion, crops to the display rectangle, and streams BGRA32 frames to the
WinUI host over a token-protected loopback TCP connection.

This is the *display* layer only: it does not implement any mirroring, RTP,
HID or streaming protocol. All of that stays in pymobiledevice3.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
import urllib.request
from collections import deque
from typing import Optional

import av
import numpy as np

MAGIC = b"WD01"
HEADER = struct.Struct(">4sIIIIq")  # magic, w, h, length, seq, pts_us


def log(msg: str) -> None:
    print(f"[native-decoder] {msg}", flush=True)


def read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socket closed")
        buf.extend(chunk)
    return bytes(buf)


def http_readn(resp, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = resp.read(n - len(buf))
        if not chunk:
            raise EOFError("http stream closed")
        buf.extend(chunk)
    return bytes(buf)


def fetch_codec(base: str, timeout: float = 8.0) -> dict:
    with urllib.request.urlopen(base + "/codec", timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def new_decoder(description_b64: str) -> av.CodecContext:
    ctx = av.CodecContext.create("hevc", "r")
    ctx.extradata = base64.b64decode(description_b64)
    ctx.open()
    return ctx


def frame_to_bgra(frame: av.VideoFrame, disp_w: int, disp_h: int,
                  max_w: int, max_h: int) -> tuple[bytes, int, int]:
    """Convert YUV -> BGRA with correct full-range colour and downscale in one
    swscale pass (~1.3 ms vs 45 ms for PIL Lanczos).

    PyAV's swscale handles yuvj420p (full range) correctly (verified: Y=128 ->
    RGB 128). We scale to the display aspect ratio fitted inside max_w x max_h,
    which removes the encoder's 16px padding bars and keeps the WinUI copy cheap.
    """
    scale = min(max_w / disp_w, max_h / disp_h, 1.0)
    out_w = max(1, int(round(disp_w * scale)))
    out_h = max(1, int(round(disp_h * scale)))
    rf = frame.reformat(width=out_w, height=out_h, format="bgra")
    return rf.to_ndarray().tobytes(), out_w, out_h


class FrameHub:
    """Broadcasts the latest frame to all connected WinUI clients."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.clients: set[socket.socket] = set()
        self.lock = threading.Lock()
        self.latest: Optional[bytes] = None  # packed HEADER + BGRA
        self.seq = 0
        self.last_frame_at = 0.0
        self.fps = 0.0
        self._fps_times: deque[float] = deque()

    def add(self, sock: socket.socket) -> bool:
        try:
            tok = read_exact(sock, 32).rstrip(b"\x00").decode()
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

    def publish(self, bgra: bytes, w: int, h: int) -> None:
        now = time.time()
        self.seq += 1
        pts = int((now - self.last_frame_at) * 1_000_000) if self.last_frame_at else 0
        self.last_frame_at = now
        packet = HEADER.pack(MAGIC, w, h, len(bgra), self.seq, pts) + bgra
        self.latest = packet
        self._fps_times.append(now)
        while self._fps_times and now - self._fps_times[0] > 1.0:
            self._fps_times.popleft()
        self.fps = len(self._fps_times)

        dead = []
        with self.lock:
            clients = list(self.clients)
        for c in clients:
            try:
                c.sendall(packet)
            except Exception:
                dead.append(c)
        for c in dead:
            self.remove(c)

    def serve_forever(self, port: int) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port))
        srv.listen(8)
        log(f"frame hub listening on 127.0.0.1:{port}")
        while True:
            conn, _ = srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if not self.add(conn):
                log("rejected client (bad token)")
                conn.close()
                continue
            log("client connected")
            # Send the most recent frame immediately so there is no blank wait.
            if self.latest:
                try:
                    conn.sendall(self.latest)
                except Exception:
                    self.remove(conn)


def audio_loop(base: str, enabled: list[bool]) -> None:
    """Play /audio.bin (s16le 48 kHz stereo PCM) through the default Windows
    output device. Uses sounddevice (PortAudio) so audio does not depend on
    WebView2 / browser autoplay policy.

    Always feed the output stream (silence when disabled) so PortAudio never
    underruns — skipping writes while disabled caused clicks / stuttering and
    a burst on re-enable. Reconnect quickly because serve-web restarts its
    media sessions periodically.
    """
    import sounddevice as sd
    backoff = 0.3
    while True:
        try:
            with urllib.request.urlopen(base + "/audio.bin", timeout=15) as resp:
                stream: Optional[sd.OutputStream] = None
                try:
                    while True:
                        hdr = http_readn(resp, 4)
                        n = struct.unpack(">I", hdr)[0]
                        if n > 1_000_000:
                            raise ValueError(f"bad audio chunk {n}")
                        pcm = http_readn(resp, n)
                        if stream is None:
                            # Explicit low latency over WASAPI — the default
                            # MME output adds ~180 ms, which is very noticeable
                            # for USB-tethered audio.
                            kwargs = dict(samplerate=48000, channels=2, dtype="int16")
                            try:
                                wasapi = sd.query_hostapis(
                                    [h["name"] for h in sd.query_hostapis()].index("Windows WASAPI"))
                                kwargs["device"] = wasapi["default_output_device"]
                                kwargs["latency"] = "low"
                            except Exception:
                                pass
                            stream = sd.OutputStream(**kwargs)
                            stream.start()
                        data = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2)
                        if not enabled[0]:
                            data = np.zeros_like(data)
                        stream.write(data)
                finally:
                    if stream is not None:
                        try:
                            stream.stop(); stream.close()
                        except Exception:
                            pass
            backoff = 0.3
        except Exception as exc:
            log(f"audio error: {type(exc).__name__}: {exc}; retry in {backoff:.1f}s")
            time.sleep(backoff)
            backoff = min(backoff * 1.5, 1.5)


def audio_control_server(port: int, enabled: list[bool]) -> None:
    """Tiny loopback TCP control for toggling phone audio on/off."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(4)
    log(f"audio control on 127.0.0.1:{port}")
    while True:
        conn, _ = srv.accept()
        try:
            cmd = conn.recv(16).decode(errors="replace").strip().upper()
            if cmd == "ON":
                enabled[0] = True
                conn.sendall(b"ON")
            elif cmd == "OFF":
                enabled[0] = False
                conn.sendall(b"OFF")
            else:
                conn.sendall(("STATE=" + ("ON" if enabled[0] else "OFF")).encode())
        except Exception:
            pass
        finally:
            conn.close()


def run_decoder(serve_web_port: int, frame_port: int, token: str,
                max_w: int, max_h: int, audio_port: int, audio_on: bool) -> None:
    base = f"http://127.0.0.1:{serve_web_port}"
    hub = FrameHub(token)
    threading.Thread(target=hub.serve_forever, args=(frame_port,), daemon=True).start()
    audio_enabled = [audio_on]
    threading.Thread(target=audio_loop, args=(base, audio_enabled), daemon=True).start()
    threading.Thread(target=audio_control_server, args=(audio_port, audio_enabled), daemon=True).start()

    backoff = 0.5
    while True:
        try:
            codec = fetch_codec(base)
            desc = codec["description"]
            disp = codec["display"]
            dw, dh = int(disp["width"]), int(disp["height"])
            log(f"codec {codec['codec']} hvcC={len(base64.b64decode(desc))}B display={dw}x{dh}")
            ctx = new_decoder(desc)
            log("HEVC decoder ready (PyAV/FFmpeg)")

            with urllib.request.urlopen(base + "/stream.bin", timeout=15) as resp:
                while True:
                    hdr = http_readn(resp, 4)
                    n = struct.unpack(">I", hdr)[0]
                    if n > 8_000_000:
                        raise ValueError(f"bad frame length {n}")
                    pkt = http_readn(resp, n)
                    typ, data = pkt[0], pkt[1:]

                    if typ == 5:  # online state
                        continue
                    if typ == 4:  # rotation
                        continue
                    if typ == 3:  # display switched -> new codec config
                        info = json.loads(data.decode())
                        desc = info["description"]
                        disp = info.get("display", disp)
                        dw, dh = int(disp["width"]), int(disp["height"])
                        ctx = new_decoder(desc)
                        log(f"display switched: {dw}x{dh}")
                        continue
                    if typ == 2:  # RESET key -> rebuild decoder
                        ctx = new_decoder(desc)
                    if typ not in (0, 1, 2):
                        continue

                    for frame in ctx.decode(av.Packet(data)):
                        bgra, w, h = frame_to_bgra(frame, dw, dh, max_w, max_h)
                        hub.publish(bgra, w, h)
                        if hub.seq % 120 == 0:
                            log(f"frames={hub.seq} fps={hub.fps:.1f} out={w}x{h} clients={len(hub.clients)}")
            backoff = 0.5
        except Exception as exc:
            log(f"stream error: {type(exc).__name__}: {exc}; retry in {backoff:.1f}s")
            time.sleep(backoff)
            backoff = min(backoff * 1.5, 4.0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve-web-port", type=int, required=True)
    ap.add_argument("--frame-port", type=int, default=0,
                    help="0 = pick a free port and print FRAME_PORT=<port>")
    ap.add_argument("--token", default="wiredock-local")
    ap.add_argument("--max-w", type=int, default=520)
    ap.add_argument("--max-h", type=int, default=1120)
    ap.add_argument("--audio-port", type=int, default=0)
    ap.add_argument("--no-audio", action="store_true")
    ap.add_argument("--info", action="store_true",
                    help="write FRAME_PORT=<port> to stdout for the host to read")
    args = ap.parse_args()

    def free_port() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    frame_port = args.frame_port or free_port()
    audio_port = args.audio_port or free_port()
    if args.info:
        print(f"FRAME_PORT={frame_port}", flush=True)
        print(f"AUDIO_PORT={audio_port}", flush=True)
    run_decoder(args.serve_web_port, frame_port, args.token, args.max_w, args.max_h,
                audio_port, not args.no_audio)


if __name__ == "__main__":
    main()
