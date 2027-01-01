"""WireDock MCP server（stdio，供 Claude Desktop 等 MCP 客户端使用）。

设计约束
- 只通过本机回环访问 WireDock 引擎：serve-web 的 HTTP 接口（127.0.0.1）与现成的
  pymobiledevice3 screen-capture / monitor-spatial-orientation。不监听端口，不对外暴露。
- 默认只读。操作类工具必须先由使用者同意，再调用 set_control(enabled=true) 按会话
  开启；emergency_stop 立即关闭操作权并释放所有按住的键。观察类工具不受影响。
- 每次操作前后写审计记录：%TEMP%/WireDock/mcp-audit.log（不通过 MCP 回传给 AI）。
- 坐标：AI 一律使用最近一次 screenshot 的像素坐标（x 向右、y 向下），换算成 serve-web
  /touch 的 0..65535 坐标，并处理屏幕旋转。
- 姿态感测默认关闭：先 set_sensor(enabled=true) 才可 read_motion。
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Optional

from PIL import Image

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent

# ---------------------------------------------------------------------------
# 路径与工具函数
# ---------------------------------------------------------------------------

TEMP_DIR = os.path.join(os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp", "WireDock")
AUDIT_LOG = os.path.join(TEMP_DIR, "mcp-audit.log")
CONTROL_MARKER = os.path.join(TEMP_DIR, "mcp-control.enabled")
SENSOR_MARKER = os.path.join(TEMP_DIR, "mcp-sensor.enabled")
BLUETOOTH_MARKER = os.path.join(TEMP_DIR, "mcp-bluetooth.enabled")
PORT_HINTS_FILE = os.path.join(TEMP_DIR, "serve-web.json")
FLOW_LOG = os.path.join(TEMP_DIR, "ui-flow.log")

# pymobiledevice3 serve-web 根页面的固定标题（用于识别端口）
SERVE_WEB_TITLE = "pymobiledevice3 screen"
TOKEN = "wiredock-local"


def ensure_temp() -> None:
    with contextlib.suppress(Exception):
        os.makedirs(TEMP_DIR, exist_ok=True)


def log(msg: str) -> None:
    # stderr 才是 MCP stdio 的日志通道，绝不能写 stdout
    with contextlib.suppress(Exception):
        print(f"[wiredock-mcp] {msg}", file=sys.stderr, flush=True)


def audit(event: str, data: dict[str, Any]) -> None:
    ensure_temp()
    rec = {"ts": datetime.now().isoformat(timespec="milliseconds"), "event": event, **data}
    with contextlib.suppress(Exception):
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def err(message: str) -> CallToolResult:
    return CallToolResult(is_error=True, content=[TextContent(type="text", text=message)])


def now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


# ---------------------------------------------------------------------------
# 低层 HTTP（只访问 127.0.0.1）
# ---------------------------------------------------------------------------

def _opener() -> urllib.request.OpenerDirector:
    # 不走系统代理：127.0.0.1 绝不能经代理转发
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


_HTTP = _opener()


def http_json(method: str, url: str, payload: Any = None, timeout: float = 8.0) -> tuple[int, Any]:
    body = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _HTTP.open(req, timeout=timeout) as resp:
            raw = resp.read()
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b""
        return exc.code, raw.decode("utf-8", "replace")
    except Exception as exc:  # 连接被拒 / 超时
        return 0, f"{type(exc).__name__}: {exc}"
    txt = raw.decode("utf-8", "replace")
    if not txt:
        return status, None
    try:
        return status, json.loads(txt)
    except Exception:
        return status, txt


def http_probe(url: str, timeout: float = 0.3) -> tuple[int, str]:
    try:
        with _HTTP.open(urllib.request.Request(url), timeout=timeout) as resp:
            return getattr(resp, "status", 200), resp.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except Exception:
        return 0, ""


# ---------------------------------------------------------------------------
# 全局状态
# ---------------------------------------------------------------------------

class State:
    def __init__(self) -> None:
        self.serve_web_port: Optional[int] = None
        self._port_source: Optional[str] = None
        self._last_probe_fail = 0.0
        self._last_shot: Optional[dict[str, Any]] = None
        self._rotation: Optional[int] = None
        self._rotation_manual = False

    # --- 端口发现 ---------------------------------------------------------
    def port(self) -> int:
        if self.serve_web_port is not None and self._is_serve_web(self.serve_web_port):
            return self.serve_web_port
        self.serve_web_port = None
        found = self._discover_port()
        if found is None:
            raise RuntimeError(
                "找不到本機 WireDock 引擎（serve-web）。請先開啟 WireDock 並連上 iPhone；"
                "或以 --serve-web-port / 環境變數 WIREDOCK_SERVE_WEB_PORT 指定端口。"
            )
        self.serve_web_port = found
        self._last_probe_fail = 0.0
        log(f"serve-web port {found} (source={self._port_source})")
        return found

    def base(self) -> str:
        return f"http://127.0.0.1:{self.port()}"

    def _is_serve_web(self, port: int) -> bool:
        st, body = http_probe(f"http://127.0.0.1:{port}/", timeout=0.25)
        return st == 200 and (SERVE_WEB_TITLE in body or 'id="clipboard-toggle"' in body)

    def _discover_port(self) -> Optional[int]:
        envp = os.environ.get("WIREDOCK_SERVE_WEB_PORT", "").strip()
        if envp.isdigit():
            self._port_source = "env"
            return int(envp)
        # 刚探测失败过：3 秒内直接返回，避免每次调用都重读日志/反复启动 CLI
        if time.time() - self._last_probe_fail < 30.0 and self._last_probe_fail > 0:
            return None
        port = self._scan_for_port()
        if port is None:
            self._last_probe_fail = time.time()
        return port

    def _scan_for_port(self) -> Optional[int]:
        tried: set[int] = set()
        # 1) UI 日志里的最近一次「backend started: http://127.0.0.1:PORT/」
        with contextlib.suppress(Exception):
            if os.path.exists(FLOW_LOG):
                txt = open(FLOW_LOG, "r", encoding="utf-8", errors="replace").read()
                m = re.findall(r"backend started: http://127\.0\.0\.1:(\d+)", txt)
                for p in reversed(m):
                    tried.add(int(p))
                    if self._is_serve_web(int(p)):
                        self._port_source = "ui-flow.log"
                        return int(p)
        # 2) hints 文件
        with contextlib.suppress(Exception):
            if os.path.exists(PORT_HINTS_FILE):
                data = json.loads(open(PORT_HINTS_FILE, "r", encoding="utf-8").read())
                p = int(data.get("serveWebPort") or 0)
                if p:
                    tried.add(p)
                    if self._is_serve_web(p):
                        self._port_source = "serve-web.json"
                        return p
        # 3) 只在 hints 文件里的候选端口试探；不做全端口扫描，避免误碰其他本机服务。
        for p in _candidate_ports():
            if p not in tried and self._is_serve_web(p):
                self._port_source = "candidate"
                return p
        return None

    # --- 控制开关（会话级，落到临时文件） ---------------------------------
    def control_enabled(self) -> bool:
        if os.environ.get("WIREDOCK_MCP_CONTROL", "").lower() in ("1", "true", "yes", "on"):
            return True
        return os.path.exists(CONTROL_MARKER)

    def set_control(self, enabled: bool) -> None:
        ensure_temp()
        if enabled:
            with open(CONTROL_MARKER, "w", encoding="utf-8") as f:
                f.write(now())
        else:
            with contextlib.suppress(FileNotFoundError):
                os.remove(CONTROL_MARKER)

    def sensor_enabled(self) -> bool:
        return os.path.exists(SENSOR_MARKER)

    def set_sensor(self, enabled: bool) -> None:
        ensure_temp()
        if enabled:
            with open(SENSOR_MARKER, "w", encoding="utf-8") as f:
                f.write(now())
        else:
            with contextlib.suppress(FileNotFoundError):
                os.remove(SENSOR_MARKER)

    def bluetooth_enabled(self) -> bool:
        return os.path.exists(BLUETOOTH_MARKER)

    def set_bluetooth(self, enabled: bool) -> None:
        ensure_temp()
        if enabled:
            with open(BLUETOOTH_MARKER, "w", encoding="utf-8") as f:
                f.write(now())
        else:
            with contextlib.suppress(FileNotFoundError):
                os.remove(BLUETOOTH_MARKER)

    # --- 显示信息（方向） -------------------------------------------------
    # 方向信息来源（优先级）：rotate() / set_orientation() 手动设定 > 截图宽高推断。
    # 不在此处调用 get-display-info（CLI 冷启动 ~4 秒，会让每次操作变慢）。
    def rotation(self) -> int:
        return int(self._rotation or 0)

    def set_rotation(self, rotation: int, manual: bool = True) -> None:
        self._rotation = rotation % 360
        self._rotation_manual = manual

    def display_summary(self) -> dict[str, Any]:
        rot = self.rotation()
        if self._rotation is None:
            src = "default"      # 尚未截圖也未手動設定：rotation 0 只是預設值
        elif self._rotation_manual:
            src = "manual"       # rotate / set_orientation 設定
        else:
            src = "screenshot"   # 由截圖寬高推斷（0 或 90）
        return {
            "rotation": rot,
            "orientation": "landscape" if rot in (90, 270) else "portrait",
            "source": src,
        }


def _candidate_ports() -> list[int]:
    """候选 serve-web 端口：只取 WireDock 自己写下的线索，不全端口扫描。"""
    out: list[int] = []
    with contextlib.suppress(Exception):
        if os.path.exists(PORT_HINTS_FILE):
            data = json.loads(open(PORT_HINTS_FILE, "r", encoding="utf-8").read())
            for p in data.get("ports") or []:
                if str(p).isdigit():
                    out.append(int(p))
    return out


STATE = State()


def post(path: str, payload: dict[str, Any], timeout: float = 8.0) -> tuple[int, Any]:
    return http_json("POST", STATE.base() + path, payload, timeout=timeout)


def get(path: str, timeout: float = 8.0) -> tuple[int, Any]:
    return http_json("GET", STATE.base() + path, timeout=timeout)


def touch(op: str, x: int, y: int, timeout: float = 5.0) -> tuple[int, Any]:
    return post("/touch", {"type": op, "x": int(x), "y": int(y)}, timeout=timeout)


def send_keys(usages: list[int], timeout: float = 5.0) -> tuple[int, Any]:
    return post("/key", {"usages": [int(u) for u in usages]}, timeout=timeout)


# ---------------------------------------------------------------------------
# 坐标换算：截图像素 -> /touch 0..65535
# ---------------------------------------------------------------------------

def screen_to_hid(nx: float, ny: float, rotation: int) -> tuple[int, int]:
    """(nx, ny) 为屏幕显示坐标（0..1，x 右、y 下）；serve-web 触摸按面板原生方向。"""
    nx = max(0.0, min(1.0, nx))
    ny = max(0.0, min(1.0, ny))
    rot = rotation % 360
    if rot == 90:
        nx, ny = ny, 1.0 - nx
    elif rot == 180:
        nx, ny = 1.0 - nx, 1.0 - ny
    elif rot == 270:
        nx, ny = 1.0 - ny, nx
    return int(round(nx * 65535)), int(round(ny * 65535))


def last_shot() -> Optional[dict[str, Any]]:
    return STATE._last_shot


def px_to_hid(x: float, y: float) -> tuple[int, int, list[int], int]:
    shot = last_shot()
    if not shot:
        raise ValueError("還沒有畫面：請先呼叫 screenshot()，再用圖上的像素座標操作。")
    w, h = shot["size"]
    sx = max(0.0, min(1.0, x / float(w)))
    sy = max(0.0, min(1.0, y / float(h)))
    hx, hy = screen_to_hid(sx, sy, int(shot.get("rotation") or 0))
    return hx, hy, [w, h], int(shot.get("rotation") or 0)


# ---------------------------------------------------------------------------
# HID 键盘映射（Keyboard/Keypad page 0x07）
# ---------------------------------------------------------------------------

HID_KEYS: dict[str, int] = {
    "a": 4, "b": 5, "c": 6, "d": 7, "e": 8, "f": 9, "g": 10, "h": 11, "i": 12,
    "j": 13, "k": 14, "l": 15, "m": 16, "n": 17, "o": 18, "p": 19, "q": 20,
    "r": 21, "s": 22, "t": 23, "u": 24, "v": 25, "w": 26, "x": 27, "y": 28, "z": 29,
    "1": 30, "2": 31, "3": 32, "4": 33, "5": 34, "6": 35, "7": 36, "8": 37, "9": 38, "0": 39,
    "enter": 40, "return": 40, "esc": 41, "escape": 41, "backspace": 42, "tab": 43, "space": 44,
    "-": 45, "=": 46, "[": 47, "]": 48, "\\": 49, ";": 51, "'": 52, "`": 53, ",": 54, ".": 55, "/": 56,
    "caps": 57, "capslock": 57,
    "f1": 58, "f2": 59, "f3": 60, "f4": 61, "f5": 62, "f6": 63, "f7": 64, "f8": 65,
    "f9": 66, "f10": 67, "f11": 68, "f12": 69,
    "insert": 73, "home": 74, "pageup": 75, "delete": 76, "del": 76, "end": 77, "pagedown": 78,
    "right": 79, "left": 80, "down": 81, "up": 82,
    "ctrl": 224, "control": 224, "lctrl": 224, "leftctrl": 224,
    "shift": 225, "lshift": 225,
    "alt": 226, "option": 226, "lalt": 226, "leftalt": 226,
    "gui": 227, "cmd": 227, "command": 227, "meta": 227, "win": 227, "lgui": 227, "leftgui": 227,
    "rctrl": 228, "rightctrl": 228, "rshift": 229, "rightshift": 229,
    "ralt": 230, "rightalt": 230, "rgui": 231, "rightgui": 231,
}

# 字符 -> (usage, 是否需 Shift)。以美式 US 键盘布局为准。
CHAR_HID: dict[str, tuple[int, bool]] = {}
for _c in "abcdefghijklmnopqrstuvwxyz":
    CHAR_HID[_c] = (HID_KEYS[_c], False)
    CHAR_HID[_c.upper()] = (HID_KEYS[_c], True)
for _c in "1234567890":
    CHAR_HID[_c] = (HID_KEYS[_c], False)
for _c, _u in {"-": 45, "=": 46, "[": 47, "]": 48, "\\": 49, ";": 51, "'": 52, "`": 53, ",": 54, ".": 55, "/": 56}.items():
    CHAR_HID[_c] = (_u, False)
for _c, _u in {"!": 30, "@": 31, "#": 32, "$": 33, "%": 34, "^": 35, "&": 36, "*": 37, "(": 38, ")": 39,
               "_": 45, "+": 46, "{": 47, "}": 48, "|": 49, ":": 51, '"': 52, "~": 53,
               "<": 54, ">": 55, "?": 56}.items():
    CHAR_HID[_c] = (_u, True)
CHAR_HID["\n"] = (40, False)
CHAR_HID["\t"] = (43, False)
CHAR_HID[" "] = (44, False)

LEFT_SHIFT = 225
LEFT_GUI = 227
KEY_V = 25


# ---------------------------------------------------------------------------
# 截图（设备端截屏，静止画面）
# ---------------------------------------------------------------------------

def _frame_hub_port() -> Optional[int]:
    """从 UI 日志最近一行「backend started: http://127.0.0.1:PORT/ framePort=N」取帧中心端口。"""
    with contextlib.suppress(Exception):
        size = os.path.getsize(FLOW_LOG)
        # 先看最近 64KB；找不到再读整份日志（上限 8MB）。日志里每次「重新載入」都会多一行。
        with open(FLOW_LOG, "rb") as f:
            for span in (65536, 8 * 1024 * 1024):
                f.seek(max(0, size - span))
                txt = f.read().decode("utf-8", "replace")
                m = re.findall(r"backend started: http://127\.0\.0\.1:(\d+)/ framePort=(\d+)", txt)
                if m:
                    return int(m[-1][1])
                if span >= size:
                    break
    return None


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("hub closed")
        buf.extend(chunk)
    return bytes(buf)


def capture_from_hub(timeout: float = 1.5) -> Image.Image:
    """从 native_decoder 的帧中心取「最新一帧」（镜像串流同一画面；不走设备截屏服务，快很多）。"""
    port = _frame_hub_port()
    if not port:
        raise RuntimeError("找不到 frame hub 端口")
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.sendall(TOKEN.encode("ascii").ljust(32, bytes(1)))
        last: Optional[tuple[bytes, int, int]] = None
        # hub 一连接就先送最新一帧，之后持续广播；首帧立即用，最多再花 ~30ms 看有没有更新的一帧
        # （同时用 magic 校验，容忍 hub 并发写造成的偶发错位）
        first_at: Optional[float] = None
        frames = 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            head = _recv_exact(sock, 28)
            if head[:4] != b"WD01":
                continue
            import struct as _struct

            _magic, w, h, ln, _seq, _pts = _struct.unpack(">4sIIIIq", head)
            if ln <= 0 or ln > 16_000_000 or w <= 0 or h <= 0:
                continue
            data = _recv_exact(sock, ln)
            last = (data, w, h)
            frames += 1
            if first_at is None:
                first_at = time.time()
            if frames >= 2 or time.time() - first_at >= 0.03:
                break
        if last is None:
            raise RuntimeError("frame hub 沒有送出畫面")
        data, w, h = last
        return Image.frombuffer("RGBA", (w, h), data, "raw", "BGRA", 0, 1).convert("RGB")
    finally:
        with contextlib.suppress(Exception):
            sock.close()


def capture_image(full: bool = False) -> Image.Image:
    """取一张静止画面。默认从本机镜像帧中心取最新一帧（快，約 10–50ms）；
    full=True 才用设备端截屏（core-device screen-capture，約 5 秒，全解析度）。"""
    if not full:
        try:
            return capture_from_hub()
        except Exception as exc:
            log(f"hub capture failed, falling back to device screenshot: {exc}")
    return capture_from_device()


def capture_from_device() -> Image.Image:
    """设备端截屏：pymobiledevice3 现成的 screen-capture screenshot（静止画面、全解析度）。"""
    import subprocess
    import tempfile

    fd, out = tempfile.mkstemp(prefix="wd-shot-", suffix=".png", dir=TEMP_DIR if os.path.isdir(TEMP_DIR) else None)
    os.close(fd)
    si = None
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    try:
        p = subprocess.run(
            [sys.executable, "-m", "pymobiledevice3", "developer", "core-device",
             "screen-capture", "screenshot", out],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, startupinfo=si,
        )
        if p.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
            msg = ((p.stderr or "") + (p.stdout or "")).strip()
            raise RuntimeError(msg[-400:] or "screenshot failed")
        img = Image.open(out)
        img.load()
        return img.convert("RGB")
    finally:
        with contextlib.suppress(Exception):
            os.remove(out)


def _shot(quality: int = 70, max_dim: int = 0, full: bool = False) -> CallToolResult:
    t0 = time.perf_counter()
    try:
        img = capture_image(full=full)
    except Exception as exc:
        audit("screenshot_error", {"error": str(exc)[:300]})
        return err(f"截圖失敗：{exc}")
    t_cap = time.perf_counter()
    q = max(1, min(95, int(quality)))
    out = img
    if max_dim and max_dim > 0 and max(img.size) > max_dim:
        scale = max_dim / float(max(img.size))
        out = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=q, optimize=True)
    jpeg = buf.getvalue()
    t_enc = time.perf_counter()

    disp = STATE.display_summary()
    scale = out.width / float(img.width) if img.width else 1.0
    # 方向以截图实际宽高兜底，避免 get-display-info 失败时点歪
    if img.width > img.height:
        orientation = "landscape"
    else:
        orientation = "portrait"
    if not STATE._rotation_manual:
        # 沒手動指定過：按截圖寬高推斷（0 或 90 度）；使用者若轉過手機可 set_orientation 校正
        STATE.set_rotation(90 if orientation == "landscape" else 0, manual=False)
        disp = STATE.display_summary()
    else:
        # 手動方向與截圖寬高矛盾：橫向設為 90/270 時截圖應為橫的，反之為直的
        manual_landscape = STATE.rotation() in (90, 270)
        actual_landscape = img.width > img.height
        if manual_landscape != actual_landscape:
            STATE.set_rotation(0 if orientation == "portrait" else 90, manual=False)
            disp = STATE.display_summary()
    meta = {
        "format": "jpeg",
        "size": [out.width, out.height],
        "original_size": [img.width, img.height],
        "scale": round(scale, 4),
        "orientation": orientation,
        "rotation": int(disp.get("rotation") or 0),
        "capture_ms": int((t_cap - t0) * 1000),
        "encode_ms": int((t_enc - t_cap) * 1000),
        "jpeg_bytes": len(jpeg),
        "ts": now(),
        "source": "device" if full else "mirror",
        "hint": "座標用這張圖的像素座標（x 0..width-1, y 0..height-1）。",
    }
    STATE._last_shot = {**meta, "ts_epoch": time.time()}
    audit("screenshot", {"size": meta["size"], "capture_ms": meta["capture_ms"], "encode_ms": meta["encode_ms"]})
    return CallToolResult(
        content=[
            ImageContent(type="image", data=base64.b64encode(jpeg).decode("ascii"), mime_type="image/jpeg"),
            TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)),
        ]
    )


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

server = MCPServer(
    name="wiredock",
    title="WireDock iPhone",
    description="透過 USB 連接的 iPhone：看畫面、點擊滑動打字，以及讀取姿態感測（經 WireDock 引擎）。",
    instructions=(
        "WireDock 讓 AI 經本機 WireDock 引擎操作一台以 USB 線連接的 iPhone。\n"
        "1) 預設只讀：screenshot / get_display_info / get_clipboard / list_accessibility / get_temperature / status 隨時可用。\n"
        "2) 操作工具（tap / swipe / press_button / press_key / type_text / rotate）必須先得到使用者明確同意，"
        "再呼叫 set_control(enabled=true)；使用者叫停就立刻 emergency_stop。\n"
        "3) 高風險動作（付款、發送訊息、刪除、改密碼、登入授權）先停下來問使用者；"
        "銀行、密碼、驗證碼畫面不要自己處理；看不清就當作敏感並詢問。\n"
        "4) 座標一律用最近一次 screenshot 的像素座標；畫面尺寸變了要重新 screenshot 再操作。\n"
        "5) 閉環：screenshot → 動作 → 等畫面變化 → 再 screenshot；不要盲目連續點。\n"
        "6) 文字輸入：ASCII 走 HID 鍵盤；中文/非 ASCII 走剪貼簿 + Cmd+V。\n"
        "7) 感測器預設關閉：讀姿態前先 set_sensor(enabled=true)，不用就關。原始陀螺儀/麥克風目前沒有現成接口。\n"
        "8) 畫面與輸入內容會送到你所在的 AI 服務商；操作會寫入本機審計。\n"
        "9) 藍牙（非螢幕資料，例如你自己 App 經 BLE 送出的陀螺儀）預設關閉：先 set_bluetooth(enabled=true)，"
        "再 bt_scan / bt_connect / bt_configure(選擇性感測開關) / bt_read。藍牙不需 USB 線，但屏幕操作仍必須用線。"
    ),
)


def _require_control(tool: str) -> Optional[CallToolResult]:
    if STATE.control_enabled():
        return None
    return err(
        f"「{tool}」是操作工具，本會話尚未開啟操作權。請先取得使用者同意，再呼叫 set_control(enabled=true)。"
    )


@server.tool()
def set_control(enabled: bool, reason: str = "") -> str:
    """開啟或關閉本會話的手機操作權（點擊、滑動、按鍵、輸入、旋轉）。預設關閉（只讀）。
    開啟前必須先得到使用者同意；關閉後所有操作工具都會被拒絕，觀察工具不受影響。"""
    STATE.set_control(enabled)
    audit("set_control", {"enabled": enabled, "reason": reason})
    return "已開啟本會話的操作權。使用者叫停時請呼叫 emergency_stop。" if enabled else "已關閉操作權，回到只讀模式。"


@server.tool()
def emergency_stop() -> str:
    """緊急停止：立即關閉本會話操作權，並釋放所有可能按住的鍵。"""
    STATE.set_control(False)
    with contextlib.suppress(Exception):
        send_keys([])
    audit("emergency_stop", {})
    return "已緊急停止：操作權關閉，按鍵已釋放。只讀觀察仍可用。"


@server.tool()
def status() -> dict[str, Any]:
    """連線狀態：引擎端口、操作權與感測器開關、螢幕方向、最近一次截圖耗時。"""
    out: dict[str, Any] = {
        "control_enabled": STATE.control_enabled(),
        "sensor_enabled": STATE.sensor_enabled(),
        "bluetooth_enabled": STATE.bluetooth_enabled(),
    }
    try:
        # 先探測引擎端口（必要時在這次呼叫內發現），再把端口寫進回應
        base = STATE.base()
        st, _ = http_probe(base + "/", timeout=1.5)
        out["serve_web_port"] = STATE.serve_web_port
        out["engine_reachable"] = st == 200
    except Exception as exc:
        out["serve_web_port"] = STATE.serve_web_port
        out["engine_reachable"] = False
        out["error"] = str(exc)
    out["display"] = STATE.display_summary()
    shot = last_shot()
    if shot:
        out["last_screenshot"] = {
            "size": shot["size"], "rotation": shot["rotation"],
            "capture_ms": shot["capture_ms"], "encode_ms": shot["encode_ms"],
            "age_ms": int((time.time() - shot["ts_epoch"]) * 1000),
        }
    return out


@server.tool()
def set_orientation(rotation: int) -> dict[str, Any]:
    """手動指定螢幕方向（度：0 / 90 / 180 / 270，順時針），用於使用者在手機上轉動了螢幕時校正座標。
    0/180 = 直向，90/270 = 橫向。"""
    if rotation not in (0, 90, 180, 270):
        return err("rotation 只能是 0 / 90 / 180 / 270")  # type: ignore[return-value]
    STATE.set_rotation(rotation, manual=True)
    audit("set_orientation", {"rotation": rotation})
    return {"ok": True, "rotation": rotation}


@server.tool()
def get_display_info() -> dict[str, Any]:
    """手機顯示資訊：當前方向、旋轉角度、原生像素尺寸。"""
    return STATE.display_summary()


@server.tool()
def screenshot(max_dim: int = 0, quality: int = 70, full: bool = False) -> CallToolResult:
    """拍一張靜止截圖（JPEG 圖像 + 尺寸/方向/耗時元資料）。
    預設由本機鏡像串流取「最新一幀」，約數十毫秒；full=true 才用裝置端截屏（全解析度，約 5 秒）。
    max_dim>0 時把長邊縮到 max_dim 像素省流量；之後所有座標都用回傳圖的像素座標。"""
    return _shot(quality=quality, max_dim=max_dim, full=full)


def _do_tap(x: float, y: float, hold_ms: int) -> dict[str, Any]:
    hx, hy, wh, rot = px_to_hid(x, y)
    t0 = time.perf_counter()
    st, r = touch("contact", hx, hy)
    if st != 200:
        raise RuntimeError(f"contact 失敗 (HTTP {st})：{r}")
    time.sleep(max(0.015, hold_ms / 1000.0))
    st, r = touch("release", hx, hy)
    if st != 200:
        with contextlib.suppress(Exception):
            touch("release", hx, hy)
        raise RuntimeError(f"release 失敗 (HTTP {st})：{r}")
    ms = int((time.perf_counter() - t0) * 1000)
    audit("tap", {"px": [x, y], "hid": [hx, hy], "hold_ms": hold_ms, "ms": ms})
    return {"ok": True, "px": [x, y], "hold_ms": hold_ms, "ms": ms, "image_size": wh, "rotation": rot}


@server.tool()
def tap(x: float, y: float, hold_ms: int = 50) -> dict[str, Any]:
    """點一下截圖像素座標 (x, y)。hold_ms 為按住毫秒（預設 50）；要長按請用 long_press。需先開啟操作權。"""
    denied = _require_control("tap")
    if denied:
        return denied  # type: ignore[return-value]
    try:
        return _do_tap(x, y, max(15, min(200, int(hold_ms))))
    except Exception as exc:
        return err(f"點擊失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def long_press(x: float, y: float, hold_ms: int = 600) -> dict[str, Any]:
    """長按截圖像素座標 (x, y) 約 hold_ms 毫秒（預設 600）。需先開啟操作權。"""
    denied = _require_control("long_press")
    if denied:
        return denied  # type: ignore[return-value]
    try:
        return _do_tap(x, y, max(200, min(5000, int(hold_ms))))
    except Exception as exc:
        return err(f"長按失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def double_tap(x: float, y: float, interval_ms: int = 90) -> dict[str, Any]:
    """雙擊截圖像素座標 (x, y)，兩下間隔 interval_ms。需先開啟操作權。"""
    denied = _require_control("double_tap")
    if denied:
        return denied  # type: ignore[return-value]
    try:
        t0 = time.perf_counter()
        _do_tap(x, y, 40)
        time.sleep(max(0.02, min(0.3, interval_ms / 1000.0)))
        _do_tap(x, y, 40)
        ms = int((time.perf_counter() - t0) * 1000)
        audit("double_tap", {"px": [x, y], "ms": ms})
        return {"ok": True, "px": [x, y], "interval_ms": interval_ms, "ms": ms}
    except Exception as exc:
        return err(f"雙擊失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def swipe(x1: float, y1: float, x2: float, y2: float, duration_ms: int = 300, steps: int = 20) -> dict[str, Any]:
    """由 (x1,y1) 滑/拖到 (x2,y2)（截圖像素座標）。用於捲動內容、拖動、由底緣上滑回主畫面。需先開啟操作權。"""
    denied = _require_control("swipe")
    if denied:
        return denied  # type: ignore[return-value]
    try:
        ax, ay, wh, rot = px_to_hid(x1, y1)
        bx, by, _, _ = px_to_hid(x2, y2)
        n = max(2, min(80, int(steps)))
        dur = max(0.05, min(5.0, int(duration_ms) / 1000.0))
        t0 = time.perf_counter()
        st, r = touch("contact", ax, ay)
        if st != 200:
            raise RuntimeError(f"contact 失敗 (HTTP {st})：{r}")
        try:
            for i in range(1, n + 1):
                t = i / n
                st, r = touch("contact", int(round(ax + (bx - ax) * t)), int(round(ay + (by - ay) * t)))
                if st != 200:
                    raise RuntimeError(f"move 失敗 (HTTP {st})：{r}")
                time.sleep(dur / n)
        finally:
            st, r = touch("release", bx, by)
        if st != 200:
            raise RuntimeError(f"release 失敗 (HTTP {st})：{r}")
        ms = int((time.perf_counter() - t0) * 1000)
        audit("swipe", {"from": [x1, y1], "to": [x2, y2], "duration_ms": duration_ms, "ms": ms})
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "duration_ms": duration_ms, "steps": n, "ms": ms,
                "image_size": wh, "rotation": rot}
    except Exception as exc:
        return err(f"滑動失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def press_button(name: str) -> dict[str, Any]:
    """按系統按鍵：home / lock / volume-up / volume-down / mute / siri。需先開啟操作權。"""
    denied = _require_control("press_button")
    if denied:
        return denied  # type: ignore[return-value]
    allowed = {"home", "lock", "volume-up", "volume-down", "mute", "siri"}
    if name not in allowed:
        return err(f"未知按鍵 {name!r}，可用：{sorted(allowed)}")  # type: ignore[return-value]
    try:
        t0 = time.perf_counter()
        st, r = post("/button", {"name": name, "state": "press"}, timeout=10.0)
        ms = int((time.perf_counter() - t0) * 1000)
        audit("press_button", {"name": name, "ms": ms, "status": st})
        if st != 200:
            return err(f"按鍵失敗 (HTTP {st})：{r}")  # type: ignore[return-value]
        return {"ok": True, "name": name, "ms": ms}
    except Exception as exc:
        return err(f"按鍵失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def rotate(direction: str) -> dict[str, Any]:
    """把螢幕轉 90°：direction 為 "left" 或 "right"。轉完請重新 screenshot。需先開啟操作權。"""
    denied = _require_control("rotate")
    if denied:
        return denied  # type: ignore[return-value]
    if direction not in ("left", "right"):
        return err("direction 只能是 left 或 right")  # type: ignore[return-value]
    try:
        st, r = post("/rotate", {"direction": direction}, timeout=10.0)
        audit("rotate", {"direction": direction, "status": st})
        if st != 200:
            return err(f"旋轉失敗 (HTTP {st})：{r}")  # type: ignore[return-value]
        STATE._last_shot = None
        cur = STATE.rotation()
        nxt = (cur + 90) % 360 if direction == "right" else (cur - 90) % 360
        STATE.set_rotation(nxt, manual=True)
        return {"ok": True, "direction": direction, "result": r, "rotation": nxt}
    except Exception as exc:
        return err(f"旋轉失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def press_key(keys: str = "", modifiers: str = "", repeat: int = 1) -> dict[str, Any]:
    """用虛擬 HID 鍵盤按鍵。keys 例如 "enter" "esc" "backspace" "tab" "delete" "up" "down" "left" "right"
    "space" 或單字母 "a"；modifiers 以逗號分隔："cmd,shift"。例：press_key("v","cmd") = Cmd+V。需先開啟操作權。"""
    denied = _require_control("press_key")
    if denied:
        return denied  # type: ignore[return-value]
    try:
        usages: list[int] = []
        for m in [t.strip().lower() for t in modifiers.split(",") if t.strip()]:
            if m not in HID_KEYS:
                return err(f"未知修飾鍵 {m!r}")  # type: ignore[return-value]
            usages.append(HID_KEYS[m])
        name = keys.strip()
        if name:
            low = name.lower()
            if len(name) == 1 and name in CHAR_HID:
                # 單一字元優先按字面（"A" 要 Shift，不可當成 "a"）
                u, shift = CHAR_HID[name]
                if shift and LEFT_SHIFT not in usages:
                    usages.append(LEFT_SHIFT)
                usages.append(u)
            elif low in HID_KEYS:
                usages.append(HID_KEYS[low])
            else:
                return err(f"未知按鍵 {keys!r}")  # type: ignore[return-value]
        if not usages:
            return err("沒有指定按鍵")  # type: ignore[return-value]
        n = max(1, min(20, int(repeat)))
        t0 = time.perf_counter()
        for _ in range(n):
            st, r = send_keys(usages)
            if st != 200:
                raise RuntimeError(f"按鍵失敗 (HTTP {st})：{r}")
            time.sleep(0.012)
            st, r = send_keys([])
            if st != 200:
                raise RuntimeError(f"釋放失敗 (HTTP {st})：{r}")
            time.sleep(0.012)
        ms = int((time.perf_counter() - t0) * 1000)
        audit("press_key", {"keys": keys, "modifiers": modifiers, "repeat": n, "ms": ms})
        return {"ok": True, "keys": keys, "modifiers": modifiers, "repeat": n, "ms": ms}
    except Exception as exc:
        return err(f"按鍵失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def type_text(text: str, delay_ms: int = 8) -> dict[str, Any]:
    """像手機接住這部電腦的鍵盤一樣輸入文字：ASCII 逐字走 HID 鍵盤；中文等非 ASCII 走剪貼簿 + Cmd+V。
    換行 "\\n" 為 Enter，"\\t" 為 Tab；非 BMP 字元（如表情符號）會略過並在結果中回報。需先開啟操作權。"""
    denied = _require_control("type_text")
    if denied:
        return denied  # type: ignore[return-value]
    if not text:
        return {"ok": True, "chars": 0, "ms": 0}
    t0 = time.perf_counter()
    gap = max(0.0, min(0.1, int(delay_ms) / 1000.0))
    skipped: list[str] = []
    typed = 0

    def paste(chunk: str) -> None:
        st, r = post("/clipboard", {"text": chunk}, timeout=8.0)
        if st != 200:
            raise RuntimeError(f"寫入剪貼簿失敗 (HTTP {st})：{r}")
        st, r = send_keys([LEFT_GUI, KEY_V])
        if st != 200:
            raise RuntimeError(f"Cmd+V 失敗 (HTTP {st})：{r}")
        time.sleep(0.03)
        st, r = send_keys([])
        if st != 200:
            raise RuntimeError(f"放開 Cmd 失敗 (HTTP {st})：{r}")
        time.sleep(gap)

    try:
        buf: list[str] = []

        def flush() -> None:
            nonlocal typed
            if buf:
                chunk = "".join(buf)
                buf.clear()
                paste(chunk)
                typed += len(chunk)

        for ch in text:
            if ch in CHAR_HID:
                flush()
                u, shift = CHAR_HID[ch]
                usages = ([LEFT_SHIFT] if shift else []) + [u]
                st, r = send_keys(usages, timeout=4.0)
                if st != 200:
                    raise RuntimeError(f"輸入失敗 (HTTP {st})：{r}")
                time.sleep(gap)
                st, r = send_keys([], timeout=4.0)
                if st != 200:
                    raise RuntimeError(f"放開失敗 (HTTP {st})：{r}")
                time.sleep(gap)
                typed += 1
            elif ord(ch) < 0x20 or ord(ch) == 0x7F:
                skipped.append(ch)
            elif ord(ch) > 0xFFFF:
                skipped.append(ch)
            else:
                buf.append(ch)
        flush()
        ms = int((time.perf_counter() - t0) * 1000)
        audit("type_text", {"chars": len(text), "ms": ms, "skipped": len(skipped)})
        return {"ok": True, "chars": len(text), "typed": typed, "skipped": len(skipped), "ms": ms}
    except Exception as exc:
        return err(f"輸入失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def get_clipboard() -> dict[str, Any]:
    """讀取手機剪貼簿目前內容（文字；若有圖片只回報類型與大小）。只讀。"""
    try:
        st, r = get("/clipboard", timeout=8.0)
        if st != 200:
            return err(f"讀取剪貼簿失敗 (HTTP {st})：{r}")  # type: ignore[return-value]
        r = r if isinstance(r, dict) else {"text": r}
        return {"ok": True, "text": r.get("text"), "image": r.get("image")}
    except Exception as exc:
        return err(f"讀取剪貼簿失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def set_clipboard(text: str) -> dict[str, Any]:
    """把手機剪貼簿設為指定文字（只改剪貼簿，不會在手機上按鍵）。"""
    try:
        st, r = post("/clipboard", {"text": text}, timeout=8.0)
        audit("set_clipboard", {"chars": len(text), "status": st})
        if st != 200:
            return err(f"設定剪貼簿失敗 (HTTP {st})：{r}")  # type: ignore[return-value]
        return {"ok": True, "chars": len(text)}
    except Exception as exc:
        return err(f"設定剪貼簿失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def list_accessibility() -> dict[str, Any]:
    """讀取手機顯示/輔助設定：介面深淺色、字體大小、減少動態等。只讀。"""
    try:
        st, r = get("/accessibility", timeout=10.0)
        if st != 200:
            return err(f"讀取設定失敗 (HTTP {st})：{r}")  # type: ignore[return-value]
        return {"ok": True, "settings": r.get("settings") if isinstance(r, dict) else r}
    except Exception as exc:
        return err(f"讀取設定失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def get_temperature() -> dict[str, Any]:
    """讀取手機電池溫度與等級。只讀。"""
    try:
        st, r = get("/temperature", timeout=8.0)
        if st != 200:
            return err(f"讀取溫度失敗 (HTTP {st})：{r}")  # type: ignore[return-value]
        return {"ok": True, **(r if isinstance(r, dict) else {"value": r})}
    except Exception as exc:
        return err(f"讀取溫度失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def set_sensor(enabled: bool) -> dict[str, Any]:
    """開啟/關閉姿態感測（pitch / roll / yaw / 四元數）讀取。預設關閉，不用時請關掉。
    目前只支援空間姿態；原始陀螺儀、加速度計、麥克風沒有現成接口。"""
    STATE.set_sensor(enabled)
    audit("set_sensor", {"enabled": enabled})
    return {"ok": True, "sensor_enabled": enabled}


def _flatten_orientation(raw: dict[str, Any]) -> dict[str, Any]:
    def deg(entry: Any) -> float:
        if not isinstance(entry, dict):
            return 0.0
        val = float(entry.get("value", 0.0))
        unit = entry.get("unit") or {}
        conv = unit.get("converter") or {}
        return val * float(conv.get("coefficient", 57.29577951308232)) + float(conv.get("constant", 0.0))

    q = raw.get("quaternion") or {}
    return {
        "ts": float(raw.get("timestamp", 0.0)),
        "pitch": round(deg(raw.get("pitch")), 2),
        "roll": round(deg(raw.get("roll")), 2),
        "yaw": round(deg(raw.get("yaw")), 2),
        "qx": float(q.get("x", 0.0)),
        "qy": float(q.get("y", 0.0)),
        "qz": float(q.get("z", 0.0)),
        "qw": float(q.get("w", 1.0)),
    }


def _read_motion(samples: int, timeout_s: float) -> list[dict[str, Any]]:
    import subprocess

    si = None
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "pymobiledevice3", "developer", "core-device",
         "monitor-spatial-orientation", "--threshold", "0.5", "--interval", "0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", bufsize=1, startupinfo=si,
    )
    rows: list[dict[str, Any]] = []
    diagnostics: list[str] = []
    timer = threading.Timer(timeout_s, lambda: _kill_tree(proc))
    timer.daemon = True
    timer.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("{"):
                with contextlib.suppress(Exception):
                    rows.append(_flatten_orientation(json.loads(line)))
                if len(rows) >= samples:
                    break
            elif line and len(diagnostics) < 5:
                diagnostics.append(line[:200])
    finally:
        timer.cancel()
        _kill_tree(proc)
    if not rows and diagnostics:
        raise RuntimeError("; ".join(diagnostics))
    return rows


def _kill_tree(proc: Any) -> None:
    import subprocess

    if proc is None or proc.poll() is not None:
        return
    with contextlib.suppress(Exception):
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)


@server.tool()
def read_motion(samples: int = 3, timeout_s: float = 10.0) -> dict[str, Any]:
    """讀取手機姿態（空間方向）：最近 samples 筆 pitch / roll / yaw（度）與四元數。
    需先 set_sensor(enabled=true)。沒有原始陀螺儀或麥克風資料，不要假裝有。"""
    if not STATE.sensor_enabled():
        return err("姿態感測未開啟：請先呼叫 set_sensor(enabled=true)。")  # type: ignore[return-value]
    n = max(1, min(20, int(samples)))
    t = max(2.0, min(30.0, float(timeout_s)))
    try:
        t0 = time.perf_counter()
        rows = _read_motion(n, t)
        ms = int((time.perf_counter() - t0) * 1000)
        audit("read_motion", {"samples": len(rows), "ms": ms})
        if not rows:
            return err("沒有收到姿態資料（手機可能未連線或正在鎖屏）。")  # type: ignore[return-value]
        return {"ok": True, "ms": ms, "samples": rows,
                "note": "pitch/roll/yaw 單位為度；四元數為 qx, qy, qz, qw。"}
    except Exception as exc:
        return err(f"讀取姿態失敗：{exc}")  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# 藍牙（BLE）非螢幕資料（由手機 App 的 WireDockSensorBridge 送出）
# ---------------------------------------------------------------------------

def _bt():
    import importlib

    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    return importlib.import_module("bt_sensor").BRIDGE


def _bt_gate(tool: str) -> Optional[CallToolResult]:
    if STATE.bluetooth_enabled():
        return None
    return err(
        f"「{tool}」是藍牙工具，目前未開啟（預設關閉）。請先取得使用者同意，再呼叫 set_bluetooth(enabled=true)。"
    )


@server.tool()
def set_bluetooth(enabled: bool) -> dict[str, Any]:
    """開啟/關閉本會話的藍牙非螢幕資料通道（BLE 掃描、連線、選擇性感測器接收）。預設關閉。
    藍牙不用 USB 線；但屏幕畫面與操作仍必須用 USB。關閉時會同時斷開現有藍牙連線。"""
    STATE.set_bluetooth(enabled)
    if not enabled:
        with contextlib.suppress(Exception):
            bridge = _bt()
            if bridge.connected():
                # 同步工具裡不能直接 await；斷線交給下次 bt_disconnect 或行程結束。
                pass
    audit("set_bluetooth", {"enabled": enabled})
    return {"ok": True, "bluetooth_enabled": enabled}


@server.tool()
def bt_status() -> dict[str, Any]:
    """查看藍牙通道狀態：是否已連線、已選感測器、緩衝樣本數。"""
    gate = _bt_gate("bt_status")
    if gate is not None:
        return gate  # type: ignore[return-value]
    return {"bluetooth_enabled": STATE.bluetooth_enabled(), **_bt().status()}


@server.tool()
async def bt_scan(timeout_s: float = 5.0) -> dict[str, Any]:
    """掃描附近的 BLE 裝置（最多 15 秒；名字含 wiredock 的排前面）。需要先 set_bluetooth(enabled=true)。
    Windows 的藍牙必須已開啟，否則會回報「藍牙未開啟」。"""
    gate = _bt_gate("bt_scan")
    if gate is not None:
        return gate  # type: ignore[return-value]
    try:
        t0 = time.perf_counter()
        devices = await _bt().scan(timeout_s)
        ms = int((time.perf_counter() - t0) * 1000)
        audit("bt_scan", {"found": len(devices), "ms": ms})
        return {"ok": True, "ms": ms, "count": len(devices), "devices": devices,
                "hint": "bt_connect(identifier= address 或名字片段)"}
    except Exception as exc:
        return err(f"藍牙掃描失敗：{exc}")  # type: ignore[return-value]


@server.tool()
async def bt_connect(identifier: str) -> dict[str, Any]:
    """用 bt_scan 的 address 或裝置名稱片段連上手機的 WireDock 藍牙橋（GATT）。
    需要先 set_bluetooth(enabled=true)。連上後用 bt_configure 選擇要開啟的感測器。"""
    gate = _bt_gate("bt_connect")
    if gate is not None:
        return gate  # type: ignore[return-value]
    try:
        t0 = time.perf_counter()
        info = await _bt().connect(identifier)
        ms = int((time.perf_counter() - t0) * 1000)
        audit("bt_connect", {"identifier": identifier, "ms": ms, "ok": True})
        return {"ok": True, "ms": ms, **info}
    except Exception as exc:
        audit("bt_connect", {"identifier": identifier, "ok": False})
        return err(f"藍牙連線失敗：{exc}")  # type: ignore[return-value]


@server.tool()
async def bt_configure(sensors: list[str], rate_hz: float = 50.0) -> dict[str, Any]:
    """選擇性開啟要接收的感測器（sensors 用 [] 即全部停止）。
    可用名稱：gyro（角速度 rad/s）、accel（加速度 g）、attitude（姿態 pitch/roll/yaw 度 + quat）、mag（磁力 µT，若 App 有提供）。
    rate_hz 1–200（視 App 支援）。只會收到你列出嘅感測器（選擇性開啟＝更省電、更快）。"""
    gate = _bt_gate("bt_configure")
    if gate is not None:
        return gate  # type: ignore[return-value]
    try:
        res = await _bt().configure(sensors, rate_hz)
        audit("bt_configure", {"sensors": res.get("sensors"), "rate_hz": res.get("rate_hz")})
        return {"ok": True, **res}
    except Exception as exc:
        return err(f"設定感測器失敗：{exc}")  # type: ignore[return-value]


@server.tool()
async def bt_read(samples: int = 10, timeout_s: float = 3.0) -> dict[str, Any]:
    """讀取最近的藍牙感測樣本（預設 10 筆，最多等 timeout_s 秒）。
    這一步的內容會經 MCP 送到你所在的 AI 服務商；其餘時間資料只留在本機記憶體。"""
    gate = _bt_gate("bt_read")
    if gate is not None:
        return gate  # type: ignore[return-value]
    try:
        t0 = time.perf_counter()
        res = await _bt().read(samples, timeout_s)
        ms = int((time.perf_counter() - t0) * 1000)
        audit("bt_read", {"returned": res.get("returned"), "ms": ms})
        if not res.get("samples"):
            return err("沒有收到藍牙樣本：請確認已 bt_connect、bt_configure 開了感測器，且手機上的 App 正在送出資料。")
        return {"ok": True, "ms": ms, **res}
    except Exception as exc:
        return err(f"讀取藍牙樣本失敗：{exc}")  # type: ignore[return-value]


@server.tool()
async def bt_disconnect() -> dict[str, Any]:
    """中斷藍牙連線（不影響 USB 鏡像與其他工具）。"""
    gate = _bt_gate("bt_disconnect")
    if gate is not None:
        return gate  # type: ignore[return-value]
    try:
        res = await _bt().disconnect()
        audit("bt_disconnect", {})
        return {"ok": True, **res}
    except Exception as exc:
        return err(f"中斷藍牙連線失敗：{exc}")  # type: ignore[return-value]


@server.tool()
def bt_record(action: str, name: str = "") -> dict[str, Any]:
    """藍牙感測資料「持續錄製到本機檔案」（JSONL，每行一筆樣本；不會上網）。
    action = "start" 開始錄（name 可選，用於檔名，例如 "run1"）；"stop" 停止並回傳路徑/筆數；
    "status" 查看是否正在錄；"list" 列出最近的錄製檔。
    檔案在 %LOCALAPPDATA%\\WireDock\\bt-recordings\\。要先 set_bluetooth(true) 並已 bt_connect；
    開始錄製後，bt_configure 開啟的感測器資料會自動逐筆寫入（與 bt_read 無關，不怕 Agent 沒讀）。
    注意：只有 bt_read 回傳的樣本才會經 MCP 送 AI；錄製檔留在本機。"""
    gate = _bt_gate("bt_record")
    if gate is not None:
        return gate  # type: ignore[return-value]
    act = (action or "").strip().lower()
    try:
        bridge = _bt()
        if act == "start":
            res = bridge.start_record(name)
        elif act == "stop":
            res = bridge.stop_record()
        elif act == "status":
            res = {"ok": True, **bridge.record_status()}
        elif act == "list":
            res = {"ok": True, "record_dir": _bt_record_dir(bridge), "recordings": bridge.list_recordings(20)}
        else:
            return err("action 只能是 start / stop / status / list")  # type: ignore[return-value]
        audit("bt_record", {"action": act, "name": name})
        return res
    except Exception as exc:
        return err(f"藍牙錄製失敗：{exc}")  # type: ignore[return-value]


def _bt_record_dir(bridge: Any) -> str:
    import importlib

    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    return str(getattr(importlib.import_module("bt_sensor"), "RECORD_DIR", ""))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve-web-port", type=int, default=None)
    args = ap.parse_args()
    ensure_temp()
    if args.serve_web_port:
        STATE.serve_web_port = args.serve_web_port
        STATE._port_source = "arg"
    log(f"starting (temp={TEMP_DIR})")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
