# 威秀接手控制台

## 啟動

在此專案根目錄執行 `start_web.bat`，或：

```powershell
.\.venv\Scripts\python.exe -m ticket_bot web --host 127.0.0.1 --port 5000
```

控制台：http://127.0.0.1:5000 。威秀沿用 CDP 9222 與既有
`%LOCALAPPDATA%\ticket-bot\chrome-debug-profile`；秀泰維持獨立的 5050 / 9333。

### macOS

需要 Python 3.11 以上（`brew install python@3.12`）與 Google Chrome（放在「應用程式」）。

```bash
git clone https://github.com/LegendMMM/ticket-bot.git
cd ticket-bot/ticket-bot
./start_web.sh        # 第一次會建立 .venv 並安裝，之後直接啟動
```

- Chrome 會從 `/Applications/Google Chrome.app` 自動找到；裝在別處時設
  `BROWSER_EXECUTABLE_PATH` 指到 `…/Contents/MacOS/Google Chrome`。
- 每個任務的 Chrome 設定檔放在 `~/Library/Application Support/ticket-bot/`，
  登入狀態不會跟著 git 搬，Mac 上要各自重新登入威秀。
- 設定、案件、Discord（`vieshow.settings.local.json`、`vieshow.cases.local.json`、
  `vieshow-discord.local.json`）不在 git 裡，要的話自己複製到同一個資料夾；
  Discord 檔裡有 webhook，等同密碼，別放到公開的地方。
- 5000 埠被占用時，多半是 macOS 的「AirPlay 接收器」，可在
  系統設定 › 一般 › AirDrop 與接力 關掉。

## 操作

### 多開任務

控制台上方按「新增任務」，即可建立獨立任務（最多 12 個，含主要任務）。
在各任務按「開啟 Chrome」，分別登入及選好場次後開始接手。
切換任務不會停止其他任務；開始／停止只影響目前任務。
新增任務固定使用獨立的 9400 起連接埠、瀏覽器資料夾及設定，僅支援接手模式。
Discord 共用，新增任務的成功通知會帶任務名稱。
任務清單及一般設定保存在 `vieshow-jobs.local/`，服務重啟後保留，但不會自動開始搶票。
不同瀏覽器需各自登入；網站若限制同帳號多重登入，仍以網站規則為準。

### 單一任務操作

1. 開啟接手 Chrome，在威秀網站完成登入／驗證、選好影城與電影。
2. 回控制台按「重新抓場次」，選定要訂的場次、票數與座位偏好。
3. 選擇立即接手，或設定開賣日期與時間後開始接手。
4. 右側顯示任務狀態、目前步驟、通知結果與日誌。按「停止」後等清理完成再啟動。
5. Discord「儲存並測試」會送出測試訊息；訂票流程成功到達確認頁後通知一次。

場次頁開賣前每 5 秒重整，時間到再立即重整；找不到場次時繼續刷新。
滿座時保留原有 SelectSeats 庫存檢查與 POST 頁重整；選足座位才繼續。
實際開放時刻取決於威秀伺服器，本機排程使用 Windows 本機時間。
現有 takeover 流程使用全票；其他票種與自訂座位字串屬於舊版 fallback 能力，
不應把選單設定視為已驗證支援。確認頁是目前流程完成界線，並不代表付款完成。

## 架構

參考秀泰的「runtime 設定組裝 → worker 執行 → 狀態控制台」分工，
保留威秀自己的網站操作流程，不直接依賴秀泰的 runtime、多開或座位協調器。

```text
CLI / start_web.bat
  └─ web/app.py                Flask factory、HTTP API、相容入口
       ├─ runtime.py          每次執行獨立的 RuntimeSpec、輸入驗證
       ├─ controller.py       任務狀態、鎖、worker、event loop、停止與清理
       │    └─ vieshow_takeover_v3/flow.py  既有威秀訂票流程
       ├─ browser.py          Chrome 啟動、CDP 探測與讀取場次
       ├─ notifications.py    Discord 測試、儲存、發送、日誌遮罩
       ├─ storage.py          一般設定白名單與原子寫入
       ├─ templates/index.html
       └─ static/console.css + console.js
```

- 同一個 controller 只允許一個任務；連按或並行 start 不會產生第二個 worker。
- 停止請求在 worker 初始化前也有效；執行中的等待可取消。
- bot 建立、執行及 close 都在同一個 event loop；清理完成前維持 running。
- 成功後通知失敗只改通知狀態，不會把訂票成功改為失敗。
- 設定保存於 config 檔同目錄的 `vieshow.settings.local.json`，不含登入帳密或 Webhook。
- Webhook 沿用同目錄的 `.env`；成功落盤後才更換目前通知設定。
- 控制台重整可恢復一般設定與當前狀態；伺服器重啟不會自動重新下單。
- 原有 run / watch 保留，透過 controller 呼叫 legacy VieShowBot。

## API

既有路徑與主要 request 欄位保持相容：

| API | 用途 |
| --- | --- |
| GET /api/status | 執行狀態、phase、run_id、日誌與通知狀態 |
| POST /api/start | 啟動一個獨立任務 |
| POST /api/stop | 停止當前任務 |
| POST /api/launch-handoff-browser | 開啟接手 Chrome |
| POST /api/takeover/showtimes | 讀取目前場次 |
| POST /api/notifications/discord | 儲存並測試通知 |
| GET /api/theaters | 舊模式影城選項 |
| GET /api/health | 服務與架構版本 |
| GET /api/settings | 讀取一般設定 |
| PUT /api/settings | 更新白名單設定，body 為 {"settings": {...}} |

`/api/start` 仍接受 `takeover_config` 與舊版 attach 欄位。
新增 `sale_time_enabled: false` 可明確表示立即接手。
設定 API 不會啟動瀏覽器或執行訂票。

## 驗證

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_web_app.py tests/test_vieshow_controller.py tests/test_vieshow_console_architecture.py tests/test_vieshow_takeover_v3.py
.\.venv\Scripts\python.exe -m ruff check src/ticket_bot/web tests/test_vieshow_controller.py tests/test_vieshow_console_architecture.py
```

上述測試涵蓋 HTTP 相容、並行 start、立即停止、同迴圈清理、通知更新與失敗隔離、
設定保存與敏感欄位排除，以及既有開賣刷新、滿座不繼續等流程回歸。
測試通過不等於在真實威秀網站成功取得座位或完成付款。
