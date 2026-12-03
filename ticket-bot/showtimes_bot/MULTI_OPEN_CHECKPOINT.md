# 多開前檢查點

- 日期：2026-09-15。
- Git ref：`refs/checkpoints/showtimes-before-multiopen-20260915`。
- 物件：`a8eac588850be0ea149cd9a10b8ed4f029e42c69`。
- 保存當時所有已追蹤檔案的工作目錄狀態，未移走或重設既有修改。
- `.env`、本機 `config.yaml`、Chrome profile 與登入資料不在檢查點內，本次不修改這些機密。

## 回退原則

先停止所有秀泰 worker 與 Web 服務，保留 Chrome 視窗供人工處理未完成訂票。
比對檢查點後，只還原本次修改的 ShowTimes 程式／UI／測試／文件；
新增的多開管理、座位協調與對應測試檔案單獨移除。
不要使用整個 repository 的 `reset --hard`，不要還原威秀檔案或清掉 `.env`／profile。
若檢查點後又有使用者其他修改，先保存，再局部回退多開差異。

Web 重啟後原本單任務的結束點仍是 `confirmOrder`；不會自動送出最終訂單或付款。
此檢查點不會回復或取消任何已在秀泰網站發生的訂票動作。

## 本次交付驗證

- 完整 pytest：481 passed。
- 本次修改檔案 Ruff、compileall、`git diff --check` 通過。
- 本機 Web 5050 回應 HTTP 200；UI 驗證新增、切換與各任務選位／票數設定隔離。
- 座位協調測試使用 fake CDP／隔離 DOM，包含群組原子保留、同場避讓、衝突重選、
  手動座位快照不一致、送出時座號變動及 `confirmOrder` 零點擊邊界。
- 按使用者要求，不執行真實帳號搶票測試；同會員並行購物車是否共存仍待使用者確認。
- 未修改威秀相對於檢查點的任何內容，未新增付款動作。
