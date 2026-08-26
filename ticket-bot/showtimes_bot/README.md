# 秀泰獨立搶票機器人

`showtimes_bot` 是獨立的秀泰 takeover 應用，不會共用威秀的 Chrome 偵錯埠、瀏覽器資料夾、設定、環境變數或 log。機器人只會跑到秀泰 `confirmOrder` 訂單確認頁；一抵達就停止並通知，不會點擊發票、付款方式、送出訂單或任何付款控制項。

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
4. 停在目標特別場的場次頁，按「重新讀取場次」，確認時間後再按「開始接手」。

主動快速選位預設開啟：到座位頁後會從第 4 排中央開始，先選同排最靠中央且不跨走道的可用連座，再往中央兩側與相鄰排擴張；沒有連座時立即改選最接近此順位的可用散座，選滿後直接送出座位保留。若勾選「手動選位」，才會等你選滿票數再下一步。流程抵達 `confirmOrder` 就立刻停止並傳送一次 Discord 成功通知，後續送出訂單與付款全部由你手動完成。若流程在抵達 `confirmOrder` 前失敗或發生例外，也會傳送一次 Discord 失敗通知；通知傳送本身失敗不會改變搶票流程的成功或失敗狀態。

按「開始接手」時會再讀一次目前頁面的場次，避免沿用上一個活動的舊時間。未開賣時會關閉秀泰警告並持續重點同一場次，越接近官方開賣時間重試越快。場次顯示售完時會重新整理活動頁；座位全被暫時鎖定時，不會按「返回選擇場次」，而是留在同一個選位流程直接重整座位頁，直到有座位釋出。若座位頁沒有彈窗但資料長時間不變，也會用相同方式重新載入座位圖等待釋出。

「開賣時間」使用台灣時間，可留空。留空時會以秀泰彈窗顯示的官方時間調整重試速度；即使有填時間也不再只做單次點擊。

## 獨立埠與資料

- Web UI: `http://127.0.0.1:5050`
- ShowTimes Chrome CDP: `127.0.0.1:9333`
- Config: `showtimes_bot\config.yaml`
- Retry timing: use the `重試秒數設定` panel at the bottom of the Web UI; values are applied on the next start and remembered by that browser.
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
