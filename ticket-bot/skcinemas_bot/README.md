# 新光搶票助手

雙擊專案最外層的 `啟動新光搶票助手.bat`，或在 repository 根目錄執行 `.venv\Scripts\python.exe -m skcinemas_bot.web_app`。

控制台：http://127.0.0.1:5092 。專用 Chrome CDP：9556。使用 `%LOCALAPPDATA%\ticket-bot\skcinemas-chrome-debug-profile` 獨立個人資料。

## 使用

1. 按「開啟專用 Chrome」。在新光官網手動選影城、電影及場次，完成必要登入，進入座位圖。
2. 回控制台按「讀取目前座位圖」。確認電影、影城、日期、時間與廳別；目標直接取自官網，不能自行填寫猜測。
3. 選 1 至 4 張、中央／右上優先／手動選位（不重整）、偏好排數與檢查間隔（3 至 300 秒）。最長等待設 0 為持續等候，最多可設 7200 秒。
4. 按「開始等待釋票」。可按停止，等候目前操作結束後在官網接手。

「自動選票種並前往訂單資訊（停在立即付款前）」預設關閉。啟用時會選擇你填寫的一般票種完整名稱（預設「全票」），精確匹配票種並設定張數，不猜優惠、不加購餐點，前往訂單資訊後以 `awaiting_payment` 狀態停止。**此時尚未付款，不代表已完成購票或保證訂單成立。** 請在官網核對電影、場次、座位、金額並自行付款。

## 驗證範圍與限制

登入後的官方研究已實測 `Booking/Step1` 選全票 → `Step3` 無餐點 → `Last` 訂單資訊，停在「立即付款」前。研究樣本已取消，沒有付款。此研究確認官網步驟；不代表所有票種或開賣高負載皆已驗證。

此版本不自動登入、不處理 CAPTCHA、不點「立即付款」。未知頁面或送出結果不明時停止，保留頁面供核對，不盲目重新送出。

控制台一次只執行一個任務。執行中不要在專用 Chrome 更換場次。若重啟控制台，請重新讀取目標場次。已選到座位時需自行在官網取消或完成後續操作。

## 驗證

```powershell
.venv\Scripts\python.exe -m pytest tests/test_skcinemas_console.py tests/test_skcinemas_flow.py tests/test_skcinemas_dom.py tests/test_skcinemas_checkout.py -q
.venv\Scripts\python.exe -m ruff check skcinemas_bot tests/test_skcinemas_console.py tests/test_skcinemas_flow.py tests/test_skcinemas_dom.py tests/test_skcinemas_checkout.py
node --check skcinemas_bot/static/console.js
```

表單偏好會儲存在瀏覽器本機，下次開啟自動帶入；不儲存目標場次，也不會因重新整理控制台而自動啟動新任務。手動模式只等你選滿指定張數，不會重整座位圖。

售完場次已實測可進入座位圖，刷新後場次資訊保持一致。每次刷新出現的 `cinemaNameModal` 由流程辨識處理；此刷新驗證本身不代表完成購票。

中央模式預設第 4 個可辨識排的中央附近，偏好排是優先排序而非限定排。多張票只選同區、同排、連續座位索引且實體間距相鄰的一組；不自動改搶散座。僅處理一般座位，不選輪椅席。網站變更場次、已選位、登入或未知提示會停止重整。

每次重整的最終 DOM 核對與 reload 在同一個瀏覽器工作中完成，避免核對後被人工選位插入。點座位使用完整座位位置屬性，並再次確認已選數量；不使用易變動的畫面索引。停止按鈕為合作式停止：已送出的單次瀏覽器操作仍可能先完成，不會因此自動取消官網選位。

## Discord 通知

沿用 `showtimes_bot/.env` 的 Discord 目的地、開關與 @ 使用者設定；不複製或在控制台公開 webhook。抵達訂單資訊 (`awaiting_payment`)、選位交接、需登入、異常或逾時，各任務只通知一次。持續等待與手動停止不通知。訊息包含新光影城、電影、日期時間、廳別、票種、張數、座位及「尚未付款」。

控制台顯示通知設定及傳送結果，並提供「傳送測試通知」。送出失敗不改變訂票結果，也不自動重送，避免重複訊息。設定每次傳送重新讀取，修改秀泰通知設定即適用。
