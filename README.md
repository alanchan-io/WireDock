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
.venv\Scripts\python.exe -m pip install pymobiledevice3 mcp pillow bleak numpy av sounddevice
```

建置 UI（運行目錄為 `src/WireDock.Ui/bin/x64/Debug/net10.0-windows10.0.26100.0/win-x64/`）：

```powershell
dotnet build src/WireDock.Ui/WireDock.Ui.csproj -c Debug -p:Platform=x64
```
