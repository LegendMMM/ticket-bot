# Miramar 驗證紀錄

單任務控制台 5080，獨立 Chrome 9444；時間皆為 Asia/Taipei。

## 2026-09-28 自動確認流程調整（本輪驗證中）

- 使用者明確要求完整自動流程：「下一步 → 勾選我已同意 → 前往付款」。目前軟體行為改為自動核對場次、座位、金額與必要聯絡欄位，資訊相符時勾選同意並單次送出，到已核對的綠界付款頁才停止與通知；不輸入卡號、不按「立即付款」。
- 確認階段維持執行狀態，控制台不再要求使用者手動勾選。資訊不符、必要聯絡欄位不完整或未知提示仍交由人工處理，不重複提交。
- 依使用者要求移除整體等待上限與控制台「最長等待時間」欄位；等待場次／座位會持續到符合條件或使用者停止。舊檔案及舊控制台提交的 `max_wait_seconds` 會忽略，新設定不再保存；單次送出及付款轉址的異常檢查仍保留。
- 本輪實際試跑曾回報「確認頁品項或金額已變動」，目前正在修正總價解析與自動勾選。尚未取得本輪修正的最終驗證結果；下方測試數字保留為前次快照，待驗證完成再更新。

## 2026-09-28 前次現場流程與付款邊界修正

- 官網現場操作樣本：`(IMAX)惡靈古堡：爆發夜`，9/28 13:40、G19。網路 IMAX 全票 NT$560 加 Booking Fee NT$20，合計 NT$580。
- 在 `/Booking/Confirm` 核對後，使用者批准當下官網條款與送出既有個人資料。送出後出現原生提示「即將進入信用卡交易，請稍作等侯...」，由使用者手動按「確定」。
- 原分頁先到 `/Booking/Complete`。當時 DOM 與截圖讀取逾時，因此沒有將該網址視為付款頁成功證據。
- 隨後讀到同一原分頁實際抵達 `payment.ecpay.com.tw/Cashier/AioCheckOut/V5`，標題為「選擇支付方式｜綠界科技」。畫面可見商店「美麗華娛樂股份有限公司」、相符的 IMAX 商品與手續費、`#TradeTotalAMT` NT$580、`#CreditPayType` 與 `#CreditPaySubmit`「立即付款」。卡號欄位空白且未操作，未付款。
- 完成邊界：`awaiting_confirmation` 保持執行、不發完成通知；本輪已將該階段改為自動核對與勾選同意，再單次送出確認，進入 `submitting_confirmation`。`/Booking/Complete` 是 `payment_redirect`，等待真正付款畫面，不能當作完成。
- `awaiting_payment` 僅在本輪原分頁的綠界路徑、商店、商品、金額與支付控件均核對後回報，仍是「尚未付款」。轉址不符、無法核對或逾時則回報需人工處理，不重複提交。
- 通知附已核對場次、座位與金額，不傳送付款網址、訂單編號或卡片資料。確認頁與轉址中的狀態不通知；付款頁核對成功或需登入／人工處理／錯誤／逾時只通知一次。
- 美麗華 8 組 Python 測試共 **273 項通過**，涵蓋條款等待可停止、只送出一次、未知提示保留、白名單 alert、跨域 context 遺失只讀等待、付款錯單與金額不符、通知時機與資料排除。Ruff 與控制台 JavaScript 語法檢查通過。
- Chrome 執行正式 DOM 腳本的離線合成案例 **36/36 通過**，結果保存 `.test-artifacts/miramar/dom-harness-result.json`。不連影城、不建立訂單。
- 正式 `READ_STATE_JS` 已在使用者原本的真實綠界付款分頁唯讀執行，回傳 `payment`、正確商店、兩項商品與金額 580；`payment_matches` 對實際快照核對通過。快照不包含訂單號、卡片、手機或交易 token。
- 已對這次真實 UI 流程發出 **一則**待付款 Discord 通知，回報 `sent`；本機 exclusive claim 防止重送。這不是第二次建立訂單，沒有輸入卡號或付款。
- 本輪端到端官網操作含使用者關閉 alert，新版完整自動流程沒有另建第二張訂單重跑。不得用這些結果宣稱已付款或高負載實戰成功。
- 部署狀態：9/28 14:35 已重啟 5080 並確認服務建立時間晚於核心修改；控制台重新整理後顯示自動勾同意的新流程，Discord 設定保留。

以下為初版與通知版的歷史驗證快照；目前完成邊界以前節為準。

## 2026-09-28 最初 Discord 補齊（歷史快照）

- 新增獨立通知模組與設定面板；預設沿用秀泰頻道，設定僅在本機保存，未修改秀泰或其他影城程式。
- 已實際送出一則明確標示「Discord 測試通知（沒有執行訂票）」的通知，結果 `sent`（Discord 接收）；沒有以測試宣稱購票成功。
- 現有 5080 程序正處於 `waiting_seats`，未重啟或取消。另掛單輪通知相容程序，後續重新確認仍在監看同一輪。程式只讀控制台，終止狀態才發送，等待與手動停止不發送；暫時讀取錯誤會重試且重核本輪識別。
- 新版 controller 通知非同步且只在 worker 結束發送一次；前一輪延遲的結果不會覆蓋下一輪狀態，傳送錯誤不改寫確認頁／購票結果。
- 本輪舊程式未提供獨立的座位欄位，通知會寫「未確認」而不猜測；下次重啟後新版會附上流程已核對的座位。
- 完整新版控制台仍待目前任務結束後重啟載入。未重新執行登入後訂票測試，也未付款。

## 2026-09-21 初版已完成（歷史快照）

- 人工官網研究：BTS WORLD TOUR ARIRANG IN BUENOS AIRES 現場直播，2026-10-25 14:45，第 1 廳；1 張活動票、A4 到確認頁。取消後確認選位清空、A4 可選，票數歸零。未勾選條款或付款。
- Python 全套：760 passed，44.02 秒；最後小幅修正後美麗華 123 項再次通過。
- Ruff：全部新增 Miramar 模組、控制台與測試通過；`node --check miramar_bot/static/console.js` 通過。
- Chrome 離線 DOM：16/16，執行正式 adapter 腳本；案例涵蓋票種數量、換票種、錯場、餐點、座位走道、重複座位 key、已選狀態、確認頁 loading、個資排除、付款邊界與跨日期場次列表。測試僅使用合成 HTML，不連影城。
- 真實控制台：無專用 Chrome 時可讀懂的錯誤提示；按鈕成功啟動獨立 profile；透過實際 CDP 讀出官網 6 個特別場網址、片名、日期與時間。
- 真實啟動測試：從列表選 BTS 樣本、1 張活動票，啟動後前往該場登入頁，回報 `login_required` 並停止；沒有選票、占位或付款。專用 Chrome 留在登入交接位置。
- 自動流程最終狀態為 `awaiting_confirmation`，只表示已到確認頁、尚未付款；程式沒有條款或付款動作。

## 重跑

在 repository 根目錄執行：

```powershell
.venv\Scripts\python.exe -m pytest tests\test_miramar_models.py tests\test_miramar_seats.py tests\test_miramar_flow.py tests\test_miramar_engine.py tests\test_miramar_console.py tests\test_miramar_notifications.py tests\test_miramar_discord_integration.py tests\test_miramar_notification_bridge.py -q
.venv\Scripts\python.exe -m ruff check src\ticket_bot\miramar_takeover miramar_bot tests\test_miramar_models.py tests\test_miramar_seats.py tests\test_miramar_flow.py tests\test_miramar_console.py tests\miramar_dom_harness.py
node --check miramar_bot\static\console.js
.venv\Scripts\python.exe tests\miramar_dom_harness.py .test-artifacts\miramar\index.html
.venv\Scripts\python.exe -m http.server 5081 --bind 127.0.0.1 --directory .test-artifacts\miramar
```

Chrome 開啟 `http://127.0.0.1:5081`，應顯示 `PASS · Miramar DOM` 與 36/36。全套回歸使用 `.venv\Scripts\python.exe -m pytest -q`。

## 初版尚未驗證／範圍（歷史快照）

- 程式尚未在登入後的真實官網自動跑完選票到確認；人工研究與離線測試不能當作自動實戰成功。
- 專用 Chrome 必須由使用者登入、完成 CAPTCHA，並核對實際活動票種與限購。
- 真正保留座位的時機、保留秒數、付款後訂單成立與開賣高負載未量測。
- 不支援多任務、套票、多席票種或自動重新登入；流程返回列表、斷線或不明回應時停止供人工檢查。
- 精確目標以票種 URL 的電影 UUID 與 session 起始，後續頁面以電影、日期、時間及本次送出座位核對；執行中請勿手動換場。現場取消／釋放座位由使用者確認。
- 未改動既有秀泰／威秀程式；repository 原有未提交變更保留。

## 2026-09-28 下午修正：自動同意與總價等待

- 使用者新測試在確認頁回報品項或金額不符；事後透過既有控制台唯讀檢查，總價為580、姓名手機已齊、條款未勾。不能據此斷言品項真的改變。
- 總價讀取改依完整可見標籤匹配，不限定div，支援NTD$/NT$；初到確認頁總價尚未完整時有限等待，不再立即當成金額變動。
- 確認內容符合後，自動click同意checkbox，重核場次、座位、摘要、金額，再單次前往付款；不操作綠界付款送出。
- 本輪280項Python測試、47/47 Chrome DOM案例、Ruff通過。9/28 14:35 已重啟載入本輪修改並更新使用者控制台頁面；尚未宣稱新版完整官網自動流程已通過。
## 2026-09-28 第二次轉址提示修正

- 使用者官網截圖確認 Booking/Complete 還會顯示「您將前往至金流訂票中心」，先前僅處理 Confirm 的提示，因此停住。
- 本次將兩組已觀察到的精確網址與提示各限接受一次；跳頁造成執行環境失效時保留尚未使用的轉址許可，並等待提示確認回覆。不重新送出訂單，未知提示維持停止。
- 291 項 Miramar Python 測試與修改檔案 Ruff 通過，含兩提示跨命令、回覆亂序、跳頁錯誤及重複提示拒絕。
- 載入此輪修改所需的控制台重啟遭工具政策拒絕；目前服務仍為前一版本。本輪尚未完成官網端到端實測。

## 2026-09-28 付款頁誤判與無限等待修正

- 使用者截圖確認已到綠界 Cashier/AioCheckOut/V5，商店美麗華、挖掘者_特別場活動票560加手續費20，總額580；該商品資料已加入核對回歸測試。
- 尚無失敗當下的DOM快照，不能斷言根因。已修補確認送出後遇到unknown/wrong_site中間文件立即停止的缺口：在原45秒轉址期限內僅唯讀等待，最終仍核對付款頁商店、商品、金額，不重複送出。
- 移除核心及控制台的總等待時間上限，等待場次或座位直到符合條件或使用者停止；舊max_wait_seconds設定忽略。單次提交後的不確定結果仍保留防重複送出保護。
- 301項Miramar測試、Ruff與JavaScript語法檢查通過。現有控制台啟動時間早於本輪修正，尚未載入本輪版本；待重啟及官網實測。

## 2026-09-29 多任務版驗證

- 379項Miramar測試通過，含獨立port/profile、任務並行啟停與通知歸屬、持久化恢復、原子座位競爭、不同場次隔離、付款/不確定提交保留claims。Ruff及JS syntax通過。
- 02:24:45啟動多任務版5080服務，晚於core/browser最後修改02:23:56。測試修改不需重啟；後續JS清單更新修正已重新載入。
- 使用者Chrome實際新增「任務 2」，確認19444分配、活動票預設、Discord保留，切回預設任務確認原設定。未啟動官網訂票或送出通知。
- UI證據：.test-artifacts/miramar/multi-console.png。尚未以多個真實Chrome同時執行官網訂票，不能將單元測試視為開賣負載驗證。

## 2026-09-29 開賣找場次模式

- 新增 discover 模式：開賣前等待，到點強制刷新官方列表，按完整片名、日期與時間鎖定唯一 canonical session；無符合持續刷新，多個符合停止提示。票種頁再次核對後沿用付款交接流程。
- 455 項 Miramar 測試通過，含 75 項 discovery 回歸；Ruff 與 JavaScript 語法檢查通過。Chrome 已驗證模式切換、活動票預設與舊後端禁用提示。
- 5080 即時狀態 idle，features 未包含 discover_showtime，故尚未載入本輪後端。需要重啟，未做官網開賣端到端實測。
