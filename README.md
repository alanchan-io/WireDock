# WireDock

WireDock mirrors and controls an iPhone from Windows over a USB cable, and
exposes a local MCP server so an AI agent you choose can view and operate the
phone through it. It is an early, still-learning open-source project, built on
[pymobiledevice3](https://github.com/doronz88/pymobiledevice3) for the device
connection — WireDock does not implement its own mirroring protocol.

What is in the box:

| Path | What it is |
| --- | --- |
| `src/WireDock.Ui/` | WinUI 3 mirror window (C#): mouse/trackpad, keyboard input, toolbar (power / volume / mute / home / reload) |
| `src/WireDock.Engine/` | Local engine: `native_decoder.py` (PyAV decode of the serve-web HEVC stream into a local TCP frame hub), `sensor_service.py` (orientation) |
| `src/WireDock.Mcp/` | Local MCP server over stdio: screenshot, tap, swipe, typing, buttons, clipboard, sensors, Bluetooth tools |
| `ios/WireDockSensorBridge/` | Swift bridge file for an iPhone app to send CoreMotion data to the PC over BLE |

## Requirements

Tested setup so far (other setups are unverified):

- Windows 11 (x64)
- iPhone on iOS 27.x, connected by USB cable; follow any trust/developer
  prompts on the phone on first connection
- Python 3.12
- The Apple Devices app installed (present on the test machine; provides the
  Apple USB driver)

## Install and run

From a release zip (when available): unzip, run `Setup-WireDock.bat` once
(it creates `.venv` and installs `requirements.txt`), then run
`Start-WireDock.bat`.

From source:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
dotnet build src/WireDock.Ui/WireDock.Ui.csproj -c Debug -p:Platform=x64
```

Then launch the built `WireDock.Ui.exe` with the iPhone plugged in. The UI
starts the pymobiledevice3 `serve-web` backend and the native decoder itself;
it finds them via the `.venv` in the repository/package root (or the
`WIREDOCK_ROOT` environment variable).

## MCP server

Run `src/WireDock.Mcp/server.py` with the `.venv` Python over stdio, for
example in Claude Desktop's config
(`%APPDATA%\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "wiredock": {
      "command": "C:/path/to/WireDock/.venv/Scripts/python.exe",
      "args": ["-u", "C:/path/to/WireDock/src/WireDock.Mcp/server.py"]
    }
  }
}
```

The WireDock UI must already be open and connected to the phone; the MCP
server finds the local backend port from hints in `%TEMP%\WireDock\` and only
ever talks to `127.0.0.1`.

Safety defaults:

- **Read-only by default**: `screenshot`, `get_display_info`, `get_clipboard`,
  `list_accessibility`, `get_temperature`, `status`.
- Control tools (`tap`, `long_press`, `double_tap`, `swipe`, `press_button`,
  `rotate`, `press_key`, `type_text`) require `set_control(enabled=true)`
  first; `emergency_stop` revokes control immediately.
- Sensors and Bluetooth are likewise opt-in (`set_sensor`, `set_bluetooth`).
  Bluetooth recordings are written locally to
  `%LOCALAPPDATA%\WireDock\bt-recordings\`.
- Actions are audit-logged locally to `%TEMP%\WireDock\mcp-audit.log`.
- Screenshots only leave the machine if you connect an AI client that sends
  them to its cloud; WireDock itself has no account, telemetry, or cloud.

## Packaging

`scripts/package-release.ps1` builds a `WireDock-<version>-win-x64.zip`
(UI publish output + engine/MCP sources + setup/start launchers). It has not
yet been verified end-to-end on Windows; test the zip on a clean folder with
a real iPhone before publishing a release.

## License

GPL-3.0 (see `LICENSE`), matching the pymobiledevice3 foundation.

---

# WireDock

Windows 上的 iPhone 有線鏡像與操作（類 Continuity 體驗），以及供 AI Agent 使用的本機 MCP server。

## 目錄

| 路徑 | 說明 |
| --- | --- |
| `src/WireDock.Ui/` | WinUI 3 鏡像視窗（C#）：滑鼠/觸控板操作、鍵盤輸入、工具列（電源/音量/靜音/返回主頁/重新載入） |
| `src/WireDock.Engine/` | 本機引擎：`native_decoder.py`（PyAV 解碼 serve-web 的 HEVC 串流 → 本機 TCP 幀中心）、`sensor_service.py`（姿態感測） |
| `src/WireDock.Mcp/` | 本機 MCP server（stdio）：`server.py`（截圖、點擊、滑動、輸入、按鈕、剪貼簿、感測、藍牙工具）、`bt_sensor.py`（BLE 非螢幕資料接收與錄製） |
| `ios/WireDockSensorBridge/` | iPhone 端 Swift 橋接檔：把 App 的 CoreMotion 資料經 BLE 傳給電腦 |
| `MEMORY.md` | 專案規劃與架構備忘 |

## MCP server

以 `.venv/Scripts/python.exe`（需安裝套件見下）運行 `src/WireDock.Mcp/server.py`（stdio）。

- 預設**只讀**：`screenshot`、`get_display_info`、`get_clipboard`、`list_accessibility`、`get_temperature`、`status`。
- 操作工具（`tap`、`long_press`、`double_tap`、`swipe`、`press_button`、`rotate`、`press_key`、`type_text`）需先呼叫 `set_control(enabled=true)`；`emergency_stop` 立即停權並釋鍵。
- 感測：先 `set_sensor(enabled=true)`，再 `read_motion`（姿態 pitch/roll/yaw/四元數）。
- 藍牙（非螢幕資料，需 iPhone App 內嵌 `ios/WireDockSensorBridge/SensorBridge.swift`）：先 `set_bluetooth(enabled=true)`，再 `bt_scan` → `bt_connect` → `bt_configure(sensors, rate_hz)` → `bt_read`；`bt_record` 可把資料持續錄到本機 JSONL（`%LOCALAPPDATA%\WireDock\bt-recordings\`）。

Claude Desktop 設定範例（`%APPDATA%\Claude\claude_desktop_config.json`）：

```json
{
  "mcpServers": {
    "wiredock": {
      "command": "C:/path/to/WireDock/.venv/Scripts/python.exe",
      "args": ["-u", "C:/path/to/WireDock/src/WireDock.Mcp/server.py"]
    }
  }
}
```

執行時 WireDock UI 需已開啟並連上手機（serve-web 與本機幀中心）；MCP 會自動從 `%TEMP%\WireDock\` 的提示檔/日誌找到連接埠。

## 開發環境（Python 3.12）

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

建置 UI（運行目錄為 `src/WireDock.Ui/bin/x64/Debug/net10.0-windows10.0.26100.0/win-x64/`）：

```powershell
dotnet build src/WireDock.Ui/WireDock.Ui.csproj -c Debug -p:Platform=x64
```
