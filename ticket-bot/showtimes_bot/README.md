# 秀泰獨立搶票機器人

`showtimes_bot` 是獨立的秀泰 takeover 應用，不會共用威秀的 Chrome 偵錯埠、瀏覽器資料夾、設定、環境變數或 log。機器人只會跑到秀泰 `confirmOrder` 訂單確認頁；一抵達就停止點擊，每 0.2 秒唯讀檢查網址，穩定 3 秒後才通知完成，期間退回加購頁則恢復原流程。不會點擊發票、付款方式、送出訂單或任何付款控制項。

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

macOS / Linux：

```bash
./showtimes_bot/start_showtimes_web.sh   # 或在 Finder 雙擊 start_showtimes.command
```

開啟 [http://127.0.0.1:5050](http://127.0.0.1:5050) 後：

1. 按「開啟秀泰 Chrome」，或自行開啟 CDP port `9333` 的 Chrome。
2. 在秀泰頁面手動完成登入或驗證。專用 profile 位於 `%LOCALAPPDATA%\ticket-bot\showtimes-chrome-debug-profile`（macOS：`~/Library/Application Support/ticket-bot/showtimes-chrome-debug-profile`）。
3. 在「Discord 通知」貼上 webhook，按「儲存並測試」。測試成功後只會寫入 `showtimes_bot\.env`，UI、API 與 log 不會回傳完整 URL。
4. 停在目標特別場的場次頁，按「重新讀取場次」，確認時間後再按「開始接手」。

選位模式預設為「自動中央」：到座位頁後會以第 4 排中央為起點，依排距與水平座位距離的綜合距離向附近擴張；附近排的中央優先於第 4 排遠側座位，距離相同時優先靠中央線。多張票仍先找同排、不跨走道的可用連座，沒有連座才立即改選靠近起點的可用散座；避免留下單一空位僅作為同等距離的次要排序。「指定中央座位」可輸入 `4排8號` 或 `4-8`，系統會從該座位依畫面距離逐圈向外搜尋；指定座位不存在時會發 Discord 警告並退回自動中央。「搶票模式」從畫面最右上角開始，只求有票而不等待連號。「手動選位」則會等你選滿票數再下一步。流程抵達 `confirmOrder` 立刻停止點擊，網址穩定 3 秒後傳送一次 Discord 成功通知，後續送出訂單與付款全部由你手動完成。若流程未能穩定抵達 `confirmOrder` 或發生例外，也會傳送一次 Discord 失敗通知；通知傳送本身失敗不會改變搶票流程的成功或失敗狀態。

按「開始接手」時會再讀一次目前頁面的場次，避免沿用上一個活動的舊時間。未開賣時只點一次場次，從秀泰的提示讀出開賣時間，關閉提示後等到那一刻才點，不會提前連續點擊。場次顯示售完時會重新整理活動頁；座位全被暫時鎖定時，不會按「返回選擇場次」，而是留在同一個選位流程直接重整座位頁，直到有座位釋出。若座位頁沒有彈窗但資料長時間不變，也會用相同方式重新載入座位圖等待釋出。

「開賣時間」使用台灣時間，留空即可。程式以秀泰提示的開賣時間為準，自己填的時間只在提示沒有寫時間時使用。網頁用這台電腦的時鐘判斷是否開賣，電腦時間慢幾秒就會晚幾秒進場。

秀泰顯示「建立訂單中」、「保留座位中」或「確認價格中」時，程式只等待，不重送也不重新載入；超過 60 秒會發一次 Discord 通知並繼續等。只有下列情況才會再動作：

- 秀泰自己回報連線失敗或逾時：關閉訊息，隔 1、2、4、5 秒再試；座位不會因此被排除。
- 送出後沒有轉圈、沒有訊息，也沒有換頁，連續達到「送出後沒反應才重按」的秒數（預設 30 秒）。
- 票種張數被網頁清成 0：在票種頁直接補回；已到選位頁則回票種頁重選。
- 座位圖讀取失敗、頁面變空白：重新打開選位頁，不重送訂單。

任務視窗可以互相蓋住，但請不要關閉。

票種頁全時使用普通模式，不再依 12 分鐘週期切換低頻，也沒有衝刺模式。
仍依控制台設定掃描與處理無座位警告。
舊版 `ticket_release_schedule` 設定已停用，即使設成 `true` 也不會啟用排程。

## 多開模式

控制台上方可以新增、切換與移除任務。預設任務保留 `9333`；新增任務使用
`9334` 起的獨立 Chrome 偵錯埠與 profile，不會使用威秀的 `9222`。

1. 新增任務後，切換到該任務並按「開啟秀泰 Chrome」。
2. 每個新 profile 都需要手動登入；可以登入同一會員，不會複製密碼或 cookies。
3. 各自開啟目標場次／選票種頁，重新讀取場次，再設定票數、選位與重試秒數。
4. 個別開始、個別停止；一個任務抵達 `confirmOrder` 後，其他任務仍繼續。

同場自動選位會依網站實際場次 ID 共用本機座位保留表，先保留整組座位再點擊，
其他任務會避開已保留的座位。不同場次互不排斥。若直接從座位頁啟動而無法確認
場次 ID，會停止並提示從場次／選票種頁重新開始，不會猜測。
手動選位無法阻止使用者自行點到重複座位，但送出選位前仍會檢查本機衝突。

任務定義保存於本機 `data/multi_jobs.json`（不含密碼、cookies、webhook），
重啟後只恢復待命清單，不會自動搶票。各任務的表單與秒數由控制台瀏覽器分別保存。
每個任務的 Chrome 只保留一個秀泰訂票分頁；多個符合分頁會要求先關閉多餘分頁，
避免接管錯誤頁面。Discord 結果包含任務名稱與各自的場次、座位資訊。

本機保留表不等於網站鎖位。重新開始同一任務時會清除前次紀錄；已確認清空選位，
或流程返回場次／選票種／主頁時，也會自動釋放該次避讓。控制台更新任務清單時，
會唯讀檢查已結束任務的原 Chrome 分頁；確認返回上述頁面或原分頁已關閉後，
自動清除舊紀錄。若仍在選位、加購或確認頁，或 Chrome 暫時斷線，則保留紀錄。
「清除避讓」按鈕執行中也可按：清除舊／已結束的紀錄，但原子性保留目前處理中的
座位組，避免其他任務同時搶入。畫面會回報清除與保留席數。移除任務或重啟服務仍
會清除本機紀錄；以上操作都不會取消網站訂票，也不會關閉 Chrome。
**同會員多筆訂票是否可共存仍須實測**；獨立 profile 不能保證秀泰伺服器不共用購物車。
真實帳號測試由使用者進行，首次建議只開兩個任務，確認其中一個完成後另一個的場次
與座位沒有被覆蓋；若有衝突，先停止任務再依檢查點回退。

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
