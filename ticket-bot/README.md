# Ticket Bot

這個專案是 Python 票務自動化工具，支援：

- `tixcraft`
- `kktix`
- `vieshow`
- `showtimes`
- `thsr` 高鐵單程訂票助手（人工驗證碼／最終訂位接手）
- `Ticketmaster` 關鍵字監控

目前專案同時提供：

- CLI 指令
- VieShow 專用 Web UI
- ShowTimes 秀泰獨立 Web UI
- Telegram / Discord Bot

VieShow 的圖形介面說明請看 [README_VIESHOW.md](./README_VIESHOW.md)。
秀泰獨立系統請看 [showtimes_bot/README.md](./showtimes_bot/README.md)。
高鐵獨立控制台請看 [thsr_bot/README.md](./thsr_bot/README.md)，雙擊 `thsr_bot/launch.bat` 啟動。

## 影城搶票（派遣板：威秀＋秀泰＋美麗華）

雙擊 `cinema_app\start_cinema_app.bat`，開啟 http://127.0.0.1:5100 。
macOS：在 Finder 雙擊 `start_cinema_app.command`，派遣板會在背景執行，終端視窗可以直接關掉（已經開著就會重啟；有任務在跑時不會動它）。
要停止就雙擊 `stop_cinema_app.command`；紀錄寫在 `logs/cinema_app.log`。

桌面 App：執行一次 `.venv\Scripts\python.exe -m cinema_app.app --install-shortcut`，桌面會多一個「影城搶票」捷徑
（沒有黑色視窗；關掉視窗且沒有 bot 在跑時程式自動結束，紀錄寫在 `logs\cinema_app.log`）。

同時開很多隻 bot：每隻 bot 的 Chrome 以精簡參數啟動（約省 30% 記憶體，`TICKET_BOT_CHROME_LEAN=0` 可關閉）；
控制台會自動暫停秀泰頁面的無限循環 loading 動畫，否則每個 Chrome 會空燒約 1 顆 CPU 核心（`CINEMA_APP_CALM=0` 可關閉）。
兩者都在下次啟動控制台／下次開啟 Chrome 時生效。

- **派遣板（主畫面）**：所有 bot 依影城分組，每隻一張卡片，顯示狀態、場次與張數、最新一行紀錄，
  可直接開啟 Chrome／開始／停止／跳到 Chrome。上方顯示幾隻執行中、幾隻已搶到。
- **派出 bot**：按「＋ 派出 bot」選影城，會建立一隻使用獨立 Chrome 的 bot 並進入它的設定頁；
  登入、抓場次、選張數後開始。之後在派遣板按「開始」會沿用它存好的設定。
- **bot 設定頁**：點卡片進入，完整設定與執行紀錄都在這裡；左側可切換其他 bot，「←」回派遣板。
  各影城特有的設定（威秀的已存案件與重置、秀泰的選位模式與座位避讓）只在該影城的 bot 顯示。
  美麗華的設定頁是照它提供的欄位自動畫出來的。自己派出的 bot 可以改名（威秀、美麗華）與收回（三家都可以），各家的主要任務不能。
- Discord 設定所有 bot 共用（存一次、只送一則測試）。
- **Discord 遙控（選用）**：在 Discord 頻道看到每個任務的即時狀態卡，按按鈕停止任務或把 Chrome 叫到前面。
  1. 到 [Discord Developer Portal](https://discord.com/developers/applications) 建立應用程式 → Bot → 複製 Token。
  2. OAuth2 → URL Generator 勾 `bot`，權限勾「檢視頻道、傳送訊息、嵌入連結、讀取訊息歷史」，用產生的網址把 Bot 邀進你的伺服器。
  3. 在專案根目錄 `.env` 填 `DISCORD_BOT_TOKEN`、`DISCORD_REMOTE_CHANNEL_ID`（頻道右鍵 → 複製頻道 ID，要先開開發者模式），
     `DISCORD_OWNER_ID` 可留空（沿用派遣板的「通知對象 ID」）。重開派遣板即可。
  - 每個任務一張卡片，原地更新、不會 ping；接手、被擋、需要處理的提醒會回覆在該任務的卡片底下並 ping 你。
  - 「靜音警告」：這個任務只有接手、被擋、結束才 ping。只有擁有者能按按鈕；停止會先問一次。Discord 上不能開始任務、送出訂單或付款。
  - Bot 在線時提醒改由它送；離線或沒設定時照舊走 Webhook。派遣板關掉後 Bot 也會下線。

其他說明：

- **一家影城一隻 BOT**：流程、設定、測試都在它自己的資料夾，派遣板只透過共同合約（`src/ticket_bot/contract.py`）
  跟它講話，所以改某一家只需要動那一家。每家的轉接檔：威秀 `src/ticket_bot/web/contract.py`、
  秀泰 `showtimes_bot/contract.py`、美麗華 `miramar_bot/contract.py`。
- **設定畫面也在各家自己的資料夾**：威秀是 `src/ticket_bot/web/static/dispatch_panel.html`／`.js`，
  秀泰是 `showtimes_bot/static/dispatch_panel.html`／`.js`；派遣板只負責載入。美麗華沒有自己的畫面，
  改 `miramar_bot/contract.py` 的 `FIELDS` 就會改到它的設定頁。改完畫面重新整理派遣板即可，改 `contract.py` 要重開。
  接新的影城：在它的資料夾寫一個 `contract.py`，到 `cinema_app/app.py` 的 `default_bots` 與
  `tests/test_bot_contract.py` 的 `BUILDERS` 各加一行。某一家載入失敗只會少那一家，其他照常。
- 各家的訂票流程與原本的 API 沒有改動；威秀、秀泰的 API 在同一個程序內掛在 `/v` 與 `/s`（給它們自己的設定頁用），只占用 5100 一個埠。
- 威秀設定存在伺服器；秀泰設定沿用原本做法存在瀏覽器，換到 5100 後需重新填一次。
- 舊的 `start_web.bat`（5000）、`showtimes_bot\start_showtimes_web.bat`（5050）與美麗華自己的控制台（5080）仍可單獨使用，
  但不要和派遣板同時開：兩邊會各自操作同一個 Chrome。派遣板偵測到時會顯示提醒。
- 測試：`.venv\Scripts\python.exe -m pytest -q tests/test_cinema_app.py tests/test_bot_contract.py`

## 快速開始

### 1. 建立虛擬環境

Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
```

macOS / Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### 2. 準備設定檔

```powershell
Copy-Item config.yaml.example config.yaml
Copy-Item .env.example .env
```

或 macOS / Linux:

```bash
cp config.yaml.example config.yaml
cp .env.example .env
```

### 3. 瀏覽器說明

專案支援兩種引擎：

- `nodriver`
- `playwright`

目前程式已經加入 fallback 機制：

- 如果 `nodriver` 在你的 Python 環境無法匯入，會自動改用 `Playwright`
- 如果 `Playwright` 沒指定瀏覽器執行檔，會優先嘗試使用本機已安裝的 `Chrome` 或 `Edge`

如果你的電腦沒有可用的 Chrome / Chromium，再執行：

```powershell
.\.venv\Scripts\playwright.exe install chromium
```

或：

```bash
playwright install chromium
```

## 你現在可以怎麼用

### 1. 最簡單的方式

直接雙擊：

```text
start_web.bat
```

或在 PowerShell 執行：

```powershell
.\start_web.bat
```

### 2. 直接用 Python 啟動 VieShow Web UI

```powershell
.\.venv\Scripts\python.exe -m ticket_bot web
```

開啟：

```text
http://127.0.0.1:5000
```

這是目前最直覺的使用方式，適合威秀影城。

### 3. 手動登入平台

```powershell
.\.venv\Scripts\python.exe -m ticket_bot login --platform vieshow
```

也可以改成：

```powershell
.\.venv\Scripts\python.exe -m ticket_bot login --platform tixcraft
.\.venv\Scripts\python.exe -m ticket_bot login --platform kktix
```

登入完成後回到終端按 Enter，程式會關閉瀏覽器並保留登入資料在 `browser.user_data_dir`。

### 4. 直接用 CLI 執行

```powershell
.\.venv\Scripts\python.exe -m ticket_bot run
```

常見變體：

```powershell
.\.venv\Scripts\python.exe -m ticket_bot run --event 關鍵字
.\.venv\Scripts\python.exe -m ticket_bot run --date 2026/06/13 --area A區 --count 2
.\.venv\Scripts\python.exe -m ticket_bot run --parallel
.\.venv\Scripts\python.exe -m ticket_bot run --api
```

### 5. 監看釋票

```powershell
.\.venv\Scripts\python.exe -m ticket_bot watch --interval 5
```

### 6. 列出場次

```powershell
.\.venv\Scripts\python.exe -m ticket_bot list
```

### 7. 查看所有指令

```powershell
.\.venv\Scripts\python.exe -m ticket_bot --help
```

## CLI 指令總覽

```text
bot        啟動 Bot
countdown  倒數計時模式
label      標註驗證碼資料
list       列出場次
login      開啟登入頁
monitor    Ticketmaster 關鍵字監控
prepare    整理訓練資料
run        啟動搶票
showtimes-takeover  秀泰 CDP 接手流程
watch      釋票監測
web        啟動 VieShow Web UI
```

## 最小設定範例

`config.yaml`:

```yaml
events:
  - name: "示例活動"
    platform: tixcraft
    url: "https://tixcraft.com/activity/game/your_event"
    ticket_count: 2
    date_keyword: ""
    area_keyword: ""
    sale_time: ""
    presale_code: ""

browser:
  engine: nodriver
  headless: false
  user_data_dir: "./chrome_profile"
  pre_warm: true
  lang: "zh-TW"
  executable_path: ""
  api_mode: "off"

vieshow:
  theater_code: ""
  theater_keyword: ""
  movie_keyword: ""
  showtime_keyword: ""
  ticket_type: "full"
  seat_preference: "center"
  ishow_email: ""
  ishow_password: ""
  auto_login: true
```

`.env`:

```env
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
DISCORD_BOT_TOKEN=
DISCORD_WEBHOOK_URL=
TICKETMASTER_API_KEY=
VIESHOW_ISHOW_EMAIL=
VIESHOW_ISHOW_PASSWORD=
```

## 環境需求

- Python `>= 3.11`
- Windows / macOS / Linux
- Chrome / Chromium / Edge 其一

## 目前已知行為

- 在某些 `Python 3.14` 環境下，`nodriver` 可能因第三方套件編碼問題無法匯入
- 專案目前已對這個情況做 fallback，會自動切到 `Playwright`
- 如果 `Playwright` 也找不到瀏覽器執行檔，請安裝 Chromium 或在 `browser.executable_path` 指定路徑

## 常見問題

### Web UI 打得開，但按開始後沒反應

先看右側 log。

如果看到瀏覽器相關錯誤，優先檢查：

- 本機是否有 `Chrome` / `Edge`
- `config.yaml` 的 `browser.executable_path` 是否正確
- 是否需要執行 `playwright install chromium`

### 我在 Windows 上要用哪條指令

最穩定的是：

```powershell
.\.venv\Scripts\python.exe -m ticket_bot web
```

### VieShow 要用哪份說明

請直接看 [README_VIESHOW.md](./README_VIESHOW.md)。

### 秀泰要怎麼啟動

執行 `showtimes_bot\start_showtimes_web.bat`，再開啟 `http://127.0.0.1:5050`。完整說明請看 [showtimes_bot/README.md](./showtimes_bot/README.md)。

## 專案結構

```text
src/ticket_bot/
  browser/
    base.py
    factory.py
    nodriver_engine.py
    playwright_engine.py
  platforms/
    kktix.py
    ticketmaster.py
    tixcraft.py
    tixcraft_api.py
    vieshow.py
    vieshow_parser.py
  web/
    app.py
    templates/index.html
  cli.py
  config.py

tests/
README.md
README_VIESHOW.md
```

## License

MIT。詳見 `LICENSE`。
