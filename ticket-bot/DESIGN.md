---
name: "ShowTimes console"
description: "秀泰雙模式高密度搶票控制台；僅適用於 showtimes_bot。"
colors:
  accent: "#075ec8"
  accent-hover: "#064ea6"
  ink: "#202936"
  muted: "#566273"
  line: "#ccd3dd"
  surface: "#ffffff"
  canvas: "#eef1f5"
  ok: "#146737"
  err: "#b12727"
  secondary-bg: "#eaf1fb"
  secondary-text: "#164f94"
  danger-bg: "#fff0ef"
  danger-text: "#a12323"
  logs-bg: "#162334"
  logs-text: "#e4edf7"
typography:
  headline:
    fontSize: "19px"
    fontWeight: 700
    lineHeight: 1.25
    letterSpacing: "-.02em"
  title:
    fontSize: "14px"
    fontWeight: 700
    lineHeight: 1.4
  body:
    fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft JhengHei", sans-serif'
    fontSize: "14px"
    lineHeight: 1.45
  label:
    fontSize: "12px"
    fontWeight: 600
  log:
    fontFamily: '"Cascadia Code", Consolas, monospace'
    fontSize: "12px"
    lineHeight: 1.65
rounded:
  control: "5px"
  job: "6px"
  segmented: "7px"
  panel: "8px"
spacing:
  compact: "6px"
  small: "8px"
  field: "10px"
  section: "12px"
  panel: "14px"
  column: "16px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.surface}"
    rounded: "{rounded.control}"
    padding: "6px 12px"
  button-primary-hover:
    backgroundColor: "{colors.accent-hover}"
  button-secondary:
    backgroundColor: "{colors.secondary-bg}"
    textColor: "{colors.secondary-text}"
    rounded: "{rounded.control}"
    padding: "6px 12px"
  button-danger:
    backgroundColor: "{colors.danger-bg}"
    textColor: "{colors.danger-text}"
    rounded: "{rounded.control}"
    padding: "6px 12px"
  input:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "6px 9px"
  mode-switch:
    rounded: "{rounded.segmented}"
    padding: "3px"
  job-item:
    rounded: "{rounded.job}"
    padding: "6px 10px"
  panel:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.panel}"
    padding: "{spacing.panel}"
  log:
    backgroundColor: "{colors.logs-bg}"
    textColor: "{colors.logs-text}"
    typography: "{typography.log}"
    padding: "12px 14px"
---

# Design System: ShowTimes console

## Overview

**Creative North Star: "高密度搶票工作台"**

本文件只適用於 ShowTimes 控制台，不延伸至同 repository 的其他影城機器人。依已確認的 Apple Design 方向，以系統字體、清楚層級、原生表單與直接回饋支援高密度搶票操作。

白色設定面板置於藍灰工作底色，藍色標示目前選取與主要行動，墨色紀錄區承載持續更新內容。版面保持緊湊，深度由底色、邊界與內容分組建立。

來源為 `showtimes_bot/static/workspace.css`、`showtimes_bot/templates/index.html` 與已確認的 `showtimes_bot/UI_WORKSPACE_BRIEF.md`。這是既有實作紀錄，不宣告額外品牌定位。

**Key Characteristics:**

- 緊湊的操作密度與清楚的任務識別。
- 原生欄位、可見鍵盤焦點與明確狀態文字。
- 平面分層，將深色留給執行紀錄。

## Colors

主色為操作藍；中性色承載大部分畫面，綠、紅只輔助說明任務結果與停止操作。

### Primary

- **操作藍**（`accent`）：開始接手、目前任務、執行中狀態與焦點；主要按鈕滑入使用 `accent-hover`。
- 次要操作以 `secondary-bg` 淡藍底與 `secondary-text` 深藍文字呈現。

### Neutral

- `canvas` 為工作底色，`surface` 為設定／監看表面，`line` 為分隔。
- `ink` 與 `muted` 區分主要資訊與提示；`logs-bg`、`logs-text` 專供紀錄區。
- `ok`、`err` 分別標示抵達確認頁與未完成；停止／移除使用 `danger-bg`、`danger-text`。成功色仍需搭配尚未付款文案。

## Typography

系統無襯線字體優先，繁中回退至 Microsoft JhengHei；紀錄使用 Cascadia Code／Consolas 等寬字體。沒有展示型字級。

主標題使用 `headline`，區塊標題使用 `title`，一般控制項使用 `body`，欄位標籤使用 `label`。任務狀態以稍大的粗體（18px／700）凸顯，Chrome 連線埠、避讓數量及更新時間採等寬數字。紀錄保留換行並容許長字串折行。

## Layout

具體操作流程及兩模式契約以 `UI_WORKSPACE_BRIEF.md` 為準。兩種檢視共用頁首與水平任務列；頁寬上限（1920px），桌面左右留白（18px）。

「專注搶票」將設定欄（340–420px）與彈性操作／紀錄欄並排，欄間距（16px）；狀態與開始／停止動作保持相鄰。常用重試秒數直接呈現，其他設定收進原生展開區。「多任務監看」使用雙欄紀錄網格，寬螢幕（1700px 起）改三欄。

中等寬度（1100px 以下）縮小設定欄並將執行按鈕排至狀態下方。手機（760px 以下）改單欄，順序為任務列、任務標題、設定、操作狀態、紀錄、進階設定；操作狀態置頂黏附。任務列在自身範圍水平捲動。監看網格改單欄，不刪去任務狀態或紀錄。

## Elevation & Depth

實作沒有陰影、漸層或模糊玻璃。以白色面板、較深的任務列底色、單像素邊界與墨色紀錄區分層。黏附區靠不透明表面保持可讀性，焦點則以外框表達。

## Shapes

控制項、任務項、分段切換與面板各使用 frontmatter 的圓角尺度。面板採單像素邊界；狀態點為小圓點。大部分控制項最小高度（36px），開始／停止按鈕最小高度（44px）。粗略指標裝置提升表單與一般按鈕至（44px），任務列小型動作至少（36px）。

## Components

- **按鈕：**實心藍用於開始，淡藍用於輔助動作，淡紅用於停止／移除；滑入改底色，按下下移（1px）。停用時降低不透明度（0.48），保持文字。沒有額外轉場動畫。
- **欄位：**原生 input／select 搭配可見標籤，白底與明確描邊；唯讀／停用顯示灰底。鍵盤焦點使用外移（2px）的藍色外框（3px），連結、展開項與可捲動紀錄也適用。
- **模式切換：**分段按鈕以白底表示選取並使用 `aria-pressed`；名稱固定為「專注搶票」與「多任務監看」。切換只改呈現，不開始或停止任務。
- **任務列：**目前任務以藍框、白底、文字「目前」與 `aria-current` 一起識別。名稱、狀態、連線埠及本機避讓量保持在同一項。
- **面板與展開區：**白底細框面板承載設定／狀態；進階內容使用原生 details／summary，箭頭隨展開狀態翻轉。
- **紀錄：**深色等寬文字區可鍵盤聚焦與捲動；「跟隨最新」控制自動捲動，多任務紀錄可垂直調整高度。
- **狀態與連線提示：**色點／色字必須搭配文字。讀取失敗顯示淺暖色提示並保留最後資訊，不能推斷任務停止。
- **使用者偏好：**減少動態效果時移除按下位移；提高對比設定加深次要文字與邊界。介面不依賴透明效果。

## Do's and Don'ts

### Do:

- Do 保留目前任務名稱、Chrome 連線埠及狀態文字的可掃讀性。
- Do 讓藍色主要行動、紅色停止與綠色抵達確認頁各有固定語意。
- Do 保留鍵盤焦點、觸控尺寸及減少動態效果設定。
- Do 以明確文字表示最後已知狀態、讀取失敗與尚未付款。

### Don't:

- Don't 將其他影城控制台套用成本文件的既定範圍。
- Don't 加入展示型大標題、裝飾卡片或無功能的動畫。
- Don't 只靠顏色傳達任務狀態，或把確認訂單頁顯示成已付款。
- Don't 讓切換檢視模式改變任務執行狀態。

