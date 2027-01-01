"""WireDock 藍牙（BLE）非螢幕資料通道 —— PC 端接收器。

用途：調試用戶自己的手機 App（例如運動 App）時，由 App 內嵌的 WireDockSensorBridge
（見 ios/SensorBridge.swift）用 CoreBluetooth 通知 CoreMotion 數據；PC 用 bleak（WinRT BLE）
直接接收，不需 USB 線。屏幕影像、點擊、打字仍然走 USB（serve-web）。

協議 v1（JSON lines over BLE GATT）
- Service : 7d7e0001-5764-6f63-6b00-000000000000
- CONTROL : 7d7e0002-5764-6f63-6b00-000000000000  write  UTF-8 JSON
            {"type":"config","sensors":["gyro","accel","attitude","mag"],"rate_hz":50}
            {"type":"ping"}
- DATA    : 7d7e0003-5764-6f63-6b00-000000000000  notify UTF-8 JSON（每則一個 JSON）
            {"t":12345,"gyro":[x,y,z],"accel":[x,y,z],"attitude":[p,r,y],"quat":[x,y,z,w],"mag":[x,y,z]}
            單位：gyro rad/s；accel g（含重力）；attitude 度；mag µT（若 App 提供）
- INFO    : 7d7e0004-5764-6f63-6b00-000000000000  read   UTF-8 JSON
            {"name":...,"fw":"wd-bridge-1","sensors":[...],"max_hz":100}

注意：i5/iPhone 沒有系統級的「BLE 感測器伺服器」；一定要由 iPhone 上某個 App
（例如你正在調試的 App）用 CoreBluetooth 主動對外通知，PC 才收得到。
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any, Optional

SERVICE_UUID = "7d7e0001-5764-6f63-6b00-000000000000"
CONTROL_UUID = "7d7e0002-5764-6f63-6b00-000000000000"
DATA_UUID = "7d7e0003-5764-6f63-6b00-000000000000"
INFO_UUID = "7d7e0004-5764-6f63-6b00-000000000000"

KNOWN_SENSORS = ("gyro", "accel", "attitude", "mag")
MAX_BUFFER = 6000

# 錄製檔目錄：本機使用者資料夾，不經網絡；只有 Agent 呼叫 bt_read 才會把樣本送 AI。
RECORD_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or os.path.expanduser("~"),
    "WireDock", "bt-recordings",
)


def _bleak():
    try:
        import bleak  # noqa: F401
        from bleak import BleakClient, BleakScanner  # noqa: F401
        return BleakClient, BleakScanner
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"缺少 bleak 套件（請在 .venv 安裝 bleak）：{exc}")


def _friendly_bt_error(exc: Exception) -> str:
    msg = str(exc)
    name = type(exc).__name__
    if "not powered on" in msg or "POWERED_OFF" in msg or "BluetoothNotAvailable" in name:
        return "Windows 藍牙未開啟：請在 [設定 → 藍牙與裝置] 打開藍牙後再試。"
    if "Access is denied" in msg or "AccessDenied" in name or "Unauthorized" in msg:
        return "Windows 拒絕藍牙存取（Access denied）；請確認藍牙已開啟，或改用系統管理員身分重試。"
    return f"{name}: {msg}"


def parse_data_payload(raw: bytes) -> Optional[dict[str, Any]]:
    """把 DATA 通知的字節解析成感測樣本；不是樣本就回 None。"""
    if not raw:
        return None
    try:
        obj = json.loads(raw.decode("utf-8", "strict"))
    except Exception:
        return None
    if not isinstance(obj, dict) or "t" not in obj:
        return None
    out: dict[str, Any] = {"t": obj.get("t")}
    for key in KNOWN_SENSORS:
        if key in obj and isinstance(obj[key], list):
            out[key] = obj[key]
    if "quat" in obj and isinstance(obj["quat"], list):
        out["quat"] = obj["quat"]
    return out if len(out) > 1 else None


class SensorBridge:
    """BLE 中央裝置：掃描、連線、選擇性感測開關、讀取樣本。同一個實例只接一台手機。"""

    def __init__(self) -> None:
        self._client: Any = None
        self._device_info: dict[str, Any] = {}
        self._address: Optional[str] = None
        self._name: Optional[str] = None
        self._selected: list[str] = []
        self._rate_hz: Optional[float] = None
        self._samples: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_BUFFER)
        self._dropped = 0
        self._last_notify_at = 0.0
        self._notify_count = 0
        # 錄製狀態：{"fh": file, "path": str, "started_at": iso, "started_epoch": float, "samples": int, "bytes": int}
        self._rec: Optional[dict[str, Any]] = None
        self._rec_lock = threading.Lock()

    # ---- 狀態 ----
    def connected(self) -> bool:
        try:
            return bool(self._client is not None and self._client.is_connected)
        except Exception:
            return False

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected(),
            "device": self._name,
            "address": self._address,
            "info": self._device_info,
            "sensors_selected": list(self._selected),
            "rate_hz": self._rate_hz,
            "samples_buffered": len(self._samples),
            "notifications": self._notify_count,
            "dropped": self._dropped,
            "last_notify_age_ms": (int((time.time() - self._last_notify_at) * 1000) if self._last_notify_at else None),
            "recording": self.record_status(),
        }

    # ---- 持續錄製（存本機檔案） ----
    def record_status(self) -> dict[str, Any]:
        with self._rec_lock:
            rec = self._rec
            if rec is None:
                return {"active": False, "record_dir": RECORD_DIR}
            return {
                "active": True,
                "path": rec["path"],
                "started_at": rec["started_at"],
                "samples": rec["samples"],
                "bytes": rec["bytes"],
                "elapsed_s": round(time.time() - rec["started_epoch"], 1),
            }

    def start_record(self, name: str = "") -> dict[str, Any]:
        if not self.connected():
            raise RuntimeError("尚未連接藍牙裝置：請先 bt_connect。")
        with self._rec_lock:
            if self._rec is not None:
                raise RuntimeError(f"已經在錄製中：{self._rec['path']}（先 bt_record stop 再開新的）。")
            os.makedirs(RECORD_DIR, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            safe = re.sub(r"[^0-9A-Za-z._-]+", "_", (name or "").strip())[:40].strip("._-")
            fname = f"{stamp}_{safe}.jsonl" if safe else f"{stamp}.jsonl"
            path = os.path.join(RECORD_DIR, fname)
            fh = open(path, "a", encoding="utf-8", buffering=1)
            meta = {
                "type": "meta",
                "started_at": datetime.now().isoformat(timespec="milliseconds"),
                "device": self._name,
                "address": self._address,
                "info": self._device_info,
                "sensors": list(self._selected),
                "rate_hz": self._rate_hz,
                "note": "每行一筆樣本：t=device ms；gyro rad/s；accel g；attitude 度；quat 四元數；mag uT；host=PC epoch ms",
            }
            line = json.dumps(meta, ensure_ascii=False) + "\n"
            fh.write(line)
            now = time.time()
            self._rec = {
                "fh": fh, "path": path, "started_at": meta["started_at"],
                "started_epoch": now, "samples": 0, "bytes": len(line.encode("utf-8")),
            }
            return {"ok": True, "recording": True, "path": path, "record_dir": RECORD_DIR,
                    "note": "之後 bt_configure 開的感測器資料會自動逐筆寫入這個檔（本機）。"}

    def stop_record(self) -> dict[str, Any]:
        with self._rec_lock:
            rec = self._rec
            self._rec = None
        if rec is None:
            return {"ok": True, "recording": False, "note": "目前沒有在錄製。"}
        try:
            rec["fh"].flush()
            rec["fh"].close()
        except Exception:
            pass
        return {
            "ok": True, "recording": False, "path": rec["path"],
            "samples": rec["samples"], "bytes": rec["bytes"],
            "duration_s": round(time.time() - rec["started_epoch"], 1),
        }

    def list_recordings(self, limit: int = 20) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            if not os.path.isdir(RECORD_DIR):
                return out
            files = [os.path.join(RECORD_DIR, f) for f in os.listdir(RECORD_DIR) if f.lower().endswith(".jsonl")]
            files.sort(key=lambda x: os.path.getmtime(x), reverse=True)
            for f in files[: max(1, min(100, int(limit)))]:
                st = os.stat(f)
                out.append({
                    "path": f, "file": os.path.basename(f), "bytes": st.st_size,
                    "modified": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                })
        except Exception:
            pass
        return out

    # ---- 掃描 ----
    async def scan(self, timeout_s: float = 5.0) -> list[dict[str, Any]]:
        _, BleakScanner = _bleak()
        timeout = max(1.0, min(15.0, float(timeout_s)))
        try:
            found = await BleakScanner.discover(timeout=timeout)
        except Exception as exc:
            raise RuntimeError(_friendly_bt_error(exc))
        out: list[dict[str, Any]] = []
        for d in found:
            name = (getattr(d, "name", None) or "").strip()
            out.append({
                "name": name,
                "address": getattr(d, "address", ""),
                "rssi": getattr(d, "rssi", None),
            })
        # 名字像 WireDock 的排前面（方便取用），其餘按 RSSI
        out.sort(key=lambda x: (0 if "wiredock" in x["name"].lower() else 1, -(x["rssi"] or -999)))
        return out

    # ---- 連線 ----
    async def connect(self, identifier: str) -> dict[str, Any]:
        BleakClient, BleakScanner = _bleak()
        ident = (identifier or "").strip()
        if not ident:
            raise RuntimeError("identifier 不可為空：請用 bt_scan 找到裝置的 address 或名稱。")
        if self.connected():
            await self.disconnect()
        target = None
        try:
            if len(ident) >= 17 and ident.count(":") >= 5:
                # Windows 位址（AA:BB:CC:DD:EE:FF）：直接連
                target = ident
            else:
                devs = await BleakScanner.discover(timeout=5.0)
                low = ident.lower()
                for d in devs:
                    nm = (d.name or "").lower()
                    if low in nm or (getattr(d, "address", "") or "").lower() == low:
                        target = d
                        break
                if target is None:
                    raise RuntimeError(f"找不到名稱含 {ident!r} 的藍牙裝置（請先用 bt_scan 查看）。")
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(_friendly_bt_error(exc))
        try:
            client = BleakClient(target, timeout=15.0)
            await client.connect()
            await client.start_notify(DATA_UUID, self._on_notify)
        except Exception as exc:
            try:
                if self._client is not None:
                    await self._client.disconnect()
            except Exception:
                pass
            self._client = None
            raise RuntimeError(_friendly_bt_error(exc))
        self._client = client
        self._name = ident
        self._address = getattr(client, "address", None)
        self._samples.clear()
        self._selected = []
        self._rate_hz = None
        self._notify_count = 0
        self._dropped = 0
        self._last_notify_at = 0.0
        info: dict[str, Any] = {}
        try:
            raw = bytes(await client.read_gatt_char(INFO_UUID))
            obj = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(obj, dict):
                info = obj
                if obj.get("name"):
                    self._name = str(obj["name"])
        except Exception:
            pass
        self._device_info = info
        return {"connected": True, "address": self._address, "name": self._name, "info": info}

    # ---- 通知 ----
    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        self._notify_count += 1
        self._last_notify_at = time.time()
        obj = parse_data_payload(bytes(data))
        if obj is None:
            self._dropped += 1
            return
        self._samples.append(obj)
        self._write_record(obj)

    def _write_record(self, sample: dict[str, Any]) -> None:
        rec = self._rec
        if rec is None:
            return
        with self._rec_lock:
            if self._rec is not rec:
                return
            try:
                line = json.dumps({**sample, "host": int(time.time() * 1000)}, separators=(",", ":")) + "\n"
                rec["fh"].write(line)
                rec["samples"] += 1
                rec["bytes"] += len(line.encode("utf-8"))
            except Exception:
                # 寫檔失敗（磁碟滿等）：停止錄製，不影響 BLE 接收
                try:
                    rec["fh"].close()
                except Exception:
                    pass
                self._rec = None

    # ---- 選擇性開啟 ----
    async def configure(self, sensors: list[str], rate_hz: float = 50.0) -> dict[str, Any]:
        if not self.connected():
            raise RuntimeError("尚未連接藍牙裝置：請先 bt_connect。")
        want = []
        for s in sensors or []:
            s = str(s).strip().lower()
            if s and s not in want:
                want.append(s)
        unknown = [s for s in want if s not in KNOWN_SENSORS]
        if unknown:
            raise RuntimeError(f"不支援的感測器名稱：{unknown}（可用：{list(KNOWN_SENSORS)}）")
        rate = max(1.0, min(200.0, float(rate_hz)))
        payload = json.dumps({"type": "config", "sensors": want, "rate_hz": rate}, separators=(",", ":"))
        try:
            await self._client.write_gatt_char(CONTROL_UUID, payload.encode("utf-8"), response=False)
        except Exception as exc:
            raise RuntimeError(_friendly_bt_error(exc))
        self._selected = want
        self._rate_hz = rate if want else None
        return {"sent": True, "sensors": want, "rate_hz": (rate if want else None)}

    # ---- 讀取 ----
    async def read(self, samples: int = 10, timeout_s: float = 3.0) -> dict[str, Any]:
        if not self.connected():
            raise RuntimeError("尚未連接藍牙裝置：請先 bt_connect。")
        n = max(1, min(500, int(samples)))
        timeout = max(0.2, min(30.0, float(timeout_s)))
        start_len = len(self._samples)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if len(self._samples) >= min(MAX_BUFFER, start_len + n):
                break
            await asyncio.sleep(0.03)
        rows = list(self._samples)[-n:]
        return {
            "samples": rows,
            "returned": len(rows),
            "buffered": len(self._samples),
            "sensors_active": list(self._selected),
            "rate_hz": self._rate_hz,
            "dropped": self._dropped,
        }

    async def disconnect(self) -> dict[str, Any]:
        rec = self.stop_record() if self._rec is not None else None
        client = self._client
        self._client = None
        if client is not None:
            try:
                if client.is_connected:
                    try:
                        await client.stop_notify(DATA_UUID)
                    except Exception:
                        pass
                    await client.disconnect()
            except Exception:
                pass
        self._selected = []
        self._rate_hz = None
        out: dict[str, Any] = {"connected": False}
        if rec is not None:
            out["last_recording"] = rec
        return out


BRIDGE = SensorBridge()
