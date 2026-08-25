# 秀泰獨立搶票機器人

`showtimes_bot` 是獨立的秀泰 takeover 應用，不會共用威秀的 Chrome 偵錯埠、瀏覽器資料夾、設定、環境變數或 log。機器人只會跑到秀泰 `confirmOrder` 訂單確認頁，不會付款。

## 檔案

- `run.py`: CLI entrypoint.
- `web_app.py`: Flask web UI entrypoint.
- `runtime.py`: shared config/runtime parser.
- `templates/index.html`: web page.
- `config.example.yaml`: config template.
- `.env.example`: Discord secret template.
- `.env`: local-only Discord webhook (created by the Web UI and ignored by Git).
- `logs/showtimes_web.log`: ShowTimes-only runtime log.
- `start_showtimes_takeover.bat`: start CLI bot.
- `start_showtimes_web.bat`: start web UI.

## 準備設定

```powershell
Copy-Item showtimes_bot\config.example.yaml showtimes_bot\config.yaml
```

## Web 模式

```powershell
showtimes_bot\start_showtimes_web.bat
```

開啟 [http://127.0.0.1:5050](http://127.0.0.1:5050) 後：

1. 按「開啟秀泰 Chrome」，或自行開啟 CDP port `9333` 的 Chrome。
2. 在秀泰頁面手動完成登入或驗證。專用 profile 位於 `%LOCALAPPDATA%\ticket-bot\showtimes-chrome-debug-profile`。
3. 在「Discord 通知」貼上 webhook，按「儲存並測試」。測試成功後只會寫入 `showtimes_bot\.env`，UI、API 與 log 不會回傳完整 URL。
4. 按「重新讀取場次」，再按「開始接手」。

手動選位預設開啟：到座位頁後會等你選滿票數再下一步。流程到 `confirmOrder` 就停止，並傳送一次 Discord 通知。Discord 失敗只會反映在狀態與 log，不會改變搶位成功狀態。

## 獨立埠與資料

- Web UI: `http://127.0.0.1:5050`
- ShowTimes Chrome CDP: `127.0.0.1:9333`
- Config: `showtimes_bot\config.yaml`
- Secret: `showtimes_bot\.env`
- Browser profile: `%LOCALAPPDATA%\ticket-bot\showtimes-chrome-debug-profile`
- Log: `showtimes_bot\logs\showtimes_web.log`

## CLI 模式

```powershell
showtimes_bot\start_showtimes_takeover.bat
```

或：

```powershell
.\.venv\Scripts\python showtimes_bot\run.py --config showtimes_bot\config.yaml --showtime 19:00 --count 2 --debug-port 9333
```
