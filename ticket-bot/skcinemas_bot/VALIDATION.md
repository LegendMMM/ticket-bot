# 2026-09-27 新光助手驗證

## 官方 UI 研究

- 來源：https://www.skcinemas.com/Booking/Booking 。直接開啟而沒有場次狀態會回首頁。
- 首頁「線上訂票」進入電影頁，session card 使用官方 data-action-url，其中含 cinemaId、filmId、sessionId。座位頁網址不再保留這些 query，因此必須核對畫面電影、影城、日期、時間、影廳、規格六欄。
- 一般場樣本：台中中港、復仇者聯盟：終局之戰 加碼重映、2026-09-27 15:35、DVA 5廳。點座位顯示會員登入，未真正選位、未送出訂位。
- 售完樣本：同電影 2026-10-03 21:30、DVA 5廳、特別場DolbyVisionAtmos｜IV。列表與座位圖均為 0；一般可選席 DOM 亦為 0。手動刷新一次仍為同場，顯示影城提醒，關閉提醒後仍無選位。庫存是研究當時狀態，不表示現在庫存。
- 座位 DOM：#seat_map_windows .seat-item；data-position 是 JSON，包含 areaNumber、rowIndex、columnIndex、status、seatStyle；普通可選席 status=0、seatStyle=0、bg-white。已售/不可用席實際見 status=1/2；輪椅 status=3 且 wheelchair class。
- 空白走道節點有 seat-empty 與空 data-position。座位以直行 DOM 排列，不能依 DOM 相邻或座號數字推斷連座。
- 一般影城提醒是 #cinemaNameModal。#ticketModal 雖有 .show 但 display:none，不能當作目前提示。真正登入提示為 #login-modal。

## 本機驗證

- 控制台 http://127.0.0.1:5092 的 HTML、操作 UI、API service identity 已驗證。
- 控制台「開啟專用 Chrome」成功，9556 專用 profile ownership 驗證通過。官網未挑場次時「讀取目前座位圖」正確拒絕，開始保持停用。
- 設定、六欄身分、連座／走道、停止、手動選位、未知提示、登入、模糊操作不重送、控制台 CSRF／Origin／Host、單任務鎖以離線測試驗證。DOM 測試使用本地 Chromium 合成頁面，不建立真實訂單。
- 最終測試：74 passed in 2.70s；Ruff、JavaScript syntax、Python compileall 通過。本地 Playwright 整合實際執行正式 drive，精確屬性 selector 選兩張連座、驗證 selected-count，再按一次開始訂位；所有 request 均攔截為本地 HTML。已選位／六欄任一變更時原子重整 guard 拒絕刷新。
- 更新後重新啟動僅本次新光控制台，service=skcinemas-assistant-v1、running=false、busy=false，控制台分頁已保留。秀泰及其他助手未更動。

## 登入後續作（同日）

- 使用者完成專用 Chrome 登入後，正式程式 `drive` 已從座位圖連續自動走至 `Booking/Last`。研究樣本：台中中港、2026-09-27 15:35、DVA 5廳、1 張全票、4-1；Last 顯示票價430、手續費20、總計450、餐點0。未點立即付款，未改發票或接受條款。
- 正式順序：`Booking/Booking` 選位 → `Booking/Step1` 精確一般票種及張數 → `Booking/Step3` 餐點全為0 → `Booking/Last` 訂單資訊。完成狀態為 `awaiting_payment`，不是已付款或購票成功。
- 所有研究樣本均經官方取消視窗及 `/Booking/ClearOrder` 控制項取消，最後驗證回首頁；沒有留下本次測試的待付款流程。
- 真實換頁發現舊頁過場提示和 execution context destroyed。修正後只在等待目的頁時重讀狀態，不關舊頁提示、不重送下一步；目的頁提示或操作前提示仍停止。
- 後續頁面未顯示開演時間，因此必須從同一受驗證座位頁的單次流程繼續，不支援任意 Step1/Step3/Last 重新接管；每步仍核對電影、影城、日期、廳別、規格與精確座位。
- 最終新光測試108項通過，Ruff通過。本地 Chromium 三頁整合驗證2張全票、不加餐、停在Last；未觸發付款控制項。

## 範圍限制

- 不自動登入、填會員資料、接受條款或付款。
- 僅精確比對目前可見的一般票種。銀行優惠、團券、套票與特殊場票種未完整實測，不會找不到時改選其他票。
- 沒有驗證開賣高負載下的成功率，抵達訂單資訊頁不等於購票成功。

## Discord 補齊

新增結果通知、控制台狀態與測試按鈕，沿用秀泰Discord設定。新增後全部新光測試129項通過、Ruff通過，測試中的網路均mock。另實際唯讀核對目前新光Last頁電影、影城、日期、規格、廳別與4-1座位仍符合已完成任務，補送一次真實待付款通知，Discord回傳成功。未操作或取消使用者該筆待付款流程。

## 特別場延遲影城提醒修正

- 實讀停滯現場為台中中港、2026-10-03 21:30、DVA 5廳、特別場DolbyVisionAtmos｜IV；未選位、可選座位0。等待結束後才出現同影城 cinemaNameModal，被舊版重整前檢查當作異常而停止。
- 修正等待結束與原子重整拒絕兩個時點：僅同場六欄一致、載入完成、零選位且精確同影城提醒可返回主迴圈關閉提醒；未知提示、錯影城、場次變更或選位仍停止。
- 新增12項回歸案例，全部新光測試141項通過，測試檔Ruff通過。
- 自動審核拒絕停止舊服務及重新啟動的操作，未套用至執行中服務，也未恢復實際刷票。需重啟新光控制台後重新讀取原特別場並開始等待；官網頁面保留。
