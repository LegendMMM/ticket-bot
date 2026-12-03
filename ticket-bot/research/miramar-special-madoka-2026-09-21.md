# 美麗華小圓特別場機器人研究

查核日期：2026-09-21（Asia/Taipei）。原目標為 2026-09-21 開賣的小圓特別場；使用者後續指示「隨便用一個」，已改以目前可進入的 BTS 直播研究共通購票流程。小圓正式場次與規則仍待另行核對，但不阻擋通用流程研究。

## 結論與目前進度

適合採秀泰的「人工登入後，機器人接管指定分頁」架構。控制台與瀏覽器連線機制可參考現有實作；票種、座位、錯誤處理與完成狀態必須另建美麗華 adapter。

已完成公開頁面研究、現有程式唯讀稽核，以及使用者已登入 Chrome 中的一次選票／選位／確認頁操作。樣本為 BTS WORLD TOUR ARIRANG IN BUENOS AIRES 現場直播，2026-10-25 14:45，第 1 廳。選 1 張活動票、A4 座位到確認頁後，已透過取消返回並驗證座位選擇清空、A4 恢復可選，最後票數歸零。未勾選條款、未按線上付款、未填寫付款資料。

研究後已依使用者指示完成第一版程式，入口為 `miramar_bot/start_miramar_web.bat`，控制台 `http://127.0.0.1:5080`，專用 Chrome 9444。實作與驗證狀態見 [使用說明](../miramar_bot/README.md) 與 [驗證紀錄](../miramar_bot/VALIDATION.md)。人工操作研究、離線程式測試與真實自動流程的驗證範圍分開記錄；尚未驗證付款後訂單成立或高負載行為。進入確認頁期間伺服器是否暫時鎖位未單獨量測。

## 已查證的網站行為

| 項目 | 證據與意義 |
| --- | --- |
| 特別場入口 | `https://www.miramarcinemas.tw/Timetable/Index?cinema=group`，頁面明列「特別場 & LIVE直播」。 |
| 精確場次識別 | 公開場次連結為 `/Booking/TicketType?id=<movie UUID>&session=<session ID>`，應保存電影 ID、session ID，並核對片名、日期與影廳，不能只靠時間字串。 |
| 未登入行為 | 由頁面點擊《復仇者聯盟：終局之戰加碼重映_特別場》9/28 16:30，只導向 `/Member/Login?redirect=...`。該場僅作公開入口範例，不是購票目標。 |
| 登入關卡 | 可見 Email、Password、Safety Verification／reCAPTCHA 及 `btnLogin`。後續研究使用使用者已登入的 Chrome 分頁，未接觸密碼或操作驗證。 |
| 小圓目標狀態 | 本次即時瀏覽特別場列表可見復仇者聯盟及 BTS 場次，未見小圓。搜尋索引仍出現 9/20 的「特別場2」，屬較舊資料，不能當9/21 開賣目標。 |
| 公告時間 | 官方開放場次公告列 9/22 18:00 後開放 9/24–9/30 一般場次，同時明確說特殊映演可有獨立開賣時間。不能將 18:00 填成小圓開賣時刻。 |
| 張數上限 | 官方 FAQ 的一般全票／學生／軍警票每筆上限 6 張；特殊映演可另訂上限，須以這一波活動公告為準。 |
| 訂票與付款 | 官方 FAQ 區分線上支付與部分票種現場付款；不能假設小圓特別場可到現場付款，也不能以抵達任意確認頁推定訂單成立。 |

公開連結的實際範例（不得用來替代小圓目標）：

`https://www.miramarcinemas.tw/Booking/TicketType?id=9bbbfa63-a078-453b-9227-a5a7546bcc1d&session=435931`

## 對照現有秀泰程式

下列位置相對於此 repository 根目錄；行號為本次查核時位置。

| 能沿用的設計 | 現有位置 | 必要調整 |
| --- | --- | --- |
| CDP 連線與 evaluate | `src/ticket_bot/browser/cdp_takeover.py:172`，`CDPTakeoverEngine` | 獨立美麗華 profile／port；只接管官方網域及唯一指定分頁。 |
| worker、callback、停止與清理 | `showtimes_bot/web_app.py:979` | 改用 Miramar flow；不要直接繼承整個 ShowtimesTakeoverFlow。 |
| 設定與資料隔離 | `showtimes_bot/runtime.py:72`、`showtimes_bot/web_app.py:209` | 新的 config、log、資料目錄、通知設定；不可碰既有秀泰 5050／9333 或威秀 5000／9222。新埠須實作時查驗。 |
| 座位排序 | `src/ticket_bot/showtimes_takeover/flow.py:1196`、`:1341`、`:1450` | 先建立美麗華座位資料，再抽出純排序。現有第 4 排中央預設不能照搬；需處理實際排號、走道、座位型態。 |
| 本機避讓 | `src/ticket_bot/showtimes_takeover/coordination.py:13` | 後續多開才導入；場次 identity 改用美麗華電影／session ID。本機保留不等於影城鎖位。 |
| 通知 transport | `src/ticket_bot/notifications/discord.py:12` | 改站名、場次與真實狀態；本次沒有發送任何通知。 |

不可只改網域：秀泰 flow 的路由、場次／票種 selector、數字排號解析、座位按鈕及所有下一步／彈窗處理都與秀泰綁定。美麗華本次已觀察到字母排與 HTML table 座位元素，具體差異見下方實測紀錄；未查證的 API 或其他影廳規格仍不能猜測。

現有秀泰的完成界線經程式查核為：抵達 `confirmOrder`，每 0.2 秒只讀 URL，穩定 3 秒後回報流程成功；不送出訂單、不操作付款。證據：`flow.py:1746`、`:2490` 與 `tests/test_showtimes_confirm_boundary_regression_2.py:29`、`:85`。這是現有程式行為，不是美麗華訂單成立的證據。

## 研究階段的第一版設計

1. 獨立 `miramar_bot` 控制台與 `src/ticket_bot/miramar_takeover`，先支援一個任務、一個精確場次。
2. 人工登入後接管；登入失效或遇驗證時停止操作並顯示需要人工處理。
3. 從官方特別場列表取得目標；若目標尚未上架，顯示「等待上架」，禁止替換成一般場或上一波活動。
4. 設定精確票種、張數與座位偏好，讀回張數與已選座位後才進下一步。依本次觀察的座位 DOM 實作 adapter，並補其他影廳驗證。
5. 等待網頁回應期間不得重複提交；遇逾時、售完、登入失效分開處理。任何恢復都核對原電影／session，未知狀態交由人工。
6. UI 區分「已到確認頁」「待付款」「訂單已成立」，以網站可驗證證據定義，不能全部顯示搶票成功。付款由使用者處理。

以上保留研究階段設計。實作已完成單場次核心；未取得精確場次網址時不會猜測目標。多開與跨站抽象尚未實作。

## 尚缺的實測與驗收

- 小圓正式任務開始前仍需核對其場次、開賣時間、票種與限購；本次通用流程研究已按使用者指示改用其他活動。
- 票種、座位、下一步與確認頁已以 BTS 樣本實測；倒數／逾時、其他影廳與付款後頁面尚未驗證。
- 確認何時影城真正保留座位、保留多久、何種畫面可證明訂單成立，並保留正確的未付款提示。
- 測試錯場防護（同名不同日期／版本、列表重排、舊活動殘留）；目標消失不能自動換場。
- 測試登入失效、loading 假空位、已售／不支援座位、跨走道、無連座、張數不符、鎖位失敗、提交逾時及 CDP 斷線。
- 既有秀泰／威秀不受影響；到人工交接終點後不再點擊；通知失敗不能改寫購票結果。

最初研究階段僅更新此文件；後續實作與測試範圍記錄於 `miramar_bot/VALIDATION.md`。

## 登入後單次實測紀錄

樣本連結：`https://www.miramarcinemas.tw/Booking/TicketType?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203`。

已觀察路徑：`/Booking/TicketType` → `/Booking/SeatPlan` → `/Booking/Confirm`。

### 票種與餐點

- 票種和餐點在同一頁；本場活動票下拉為 `#ticket_type_select_0138`，畫面選項為 0–6。0138 只代表此樣本，不應寫死為所有活動票。
- 1 張活動票小計 NTD$1450，餐點維持 0；確認頁另列手續費 NTD$20，合計 NTD$1470。不是小圓的票價。
- 返回票種頁時曾看到下拉值 1、小計卻為 0；實作不能只靠小計判定張數，需要核對控制項與下一頁讀回結果。

### 座位資料

- 座位圖為 `#seatTable` 的 `td`，此樣本使用 A–N 字母排，走道／空白格以透明儲存格呈現。
- 可選格的觀察屬性包括 `seatid`、`physicalname`、`areacategorycode`、`areanumber`、`columnindex`、`rowindex`、`isoccupy="0"`，並有 `onclick="selectSeat(this);"`。
- A4 可選時是白色；點選後變黃色，`select="1"` 且 `isoccupy="1"`。因此 `isoccupy=1` 同時可能代表已選，應先判斷 `select=1` 再判斷已占用。
- 已占用的灰色格只見 `isoccupy="1"` 與座位文字，未必有完整座位屬性；不能把缺少 ID 的格子當空位。
- A4 與 B4 的 `seatid` 都是 4，故 seatid 並非全廳唯一。穩定座位識別應包含區域／排與號碼。
- A4 的 rowindex 為 14，B4 為 13，與視覺由前往後的排次方向相反；選位排序應按實際畫面座標與走道，不能直接把 rowindex 當前後偏好。
- 「下一步 NEXT」是帶 `onclick="submitSelectedSeat();"` 的 label，不是 button。以上只記錄 DOM，沒有直接呼叫網站 JS 函式或隱藏 API。

### 確認頁與停止界線

- `/Booking/Confirm` 顯示電影、日期、時間、票種、A4、手續費與總金額，另有姓名／手機、發票類型、載具欄位。
- 存在未勾選的 `#AgreeRule`，文案為同意訂票須知與條款，以及 `#btnEcpayConfirm`「線上付款 PURCHASE NOW」。這些本次未操作。
- 尚無付款成功／訂單成立證據；此時只能標為「已到確認頁，待人工完成」，不可標為已搶到票。
- 本次停在此頁是研究範圍已足夠，不需要為流程研究接受條款或建立真實購買。
- 頁面訂票規定明載禁止以自動化程式、大量重複預約等方式惡意佔位，並可能取消訂單、永久限制帳號。這是實際站方限制，正式工具設計需納入；本次僅進行一次研究操作並清空。

### 清理證據

按 `#btnCancel` 後返回 `/Booking/SeatPlan`；讀回 `td[select="1"]` 為空，A4 為白色、`isoccupy="0"` 且無 select 屬性。再按「上一步 BACK」回到原票種網址，將 `#ticket_type_select_0138` 設回 0，讀回票數與小計皆為 0。未操作帳號其他訂單、未登出。

## 官方資料來源

- [特別場與 LIVE 列表](https://www.miramarcinemas.tw/Timetable/Index?cinema=group)
- [會員登入](https://www.miramarcinemas.tw/Member/Login)
- [開放場次訂票時間](https://www.miramarcinemas.tw/Home/startordertime)
- [常見問題：限購、付款與取票](https://www.miramarcinemas.tw/Home/qa)
- [官網影城活動](https://www.miramarcinemas.tw/News?Category=2)

活動資料會變動；本文件不把搜尋快取、其他活動或一般場次時程當作9/21 小圓的售票規則。

