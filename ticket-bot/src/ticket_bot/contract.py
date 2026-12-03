"""每隻 BOT 對派遣板講的共同合約。

一家影城一隻 BOT：流程、設定、測試都在它自己的資料夾，內部怎麼跑由它決定。
派遣板（cinema_app）只透過這裡列的方法跟 BOT 講話，不碰任何影城的內部；
所以改某一家只需要動那一家的資料夾。

接一家新影城：
1. 在它的資料夾寫一個轉接檔（contract.py），提供符合 `Bot` 的物件。
2. 到 cinema_app.app.default_bots 加一行。
3. 到 tests/test_bot_contract.py 的清單加一行，同一組測試會檢查它。

設定畫面有兩種（describe() 的 panel）：
- "schema"：BOT 只列出欄位（fields），派遣板照著畫，不必寫任何前端。
- "custom"：BOT 自己寫設定畫面，檔案放在它自己的資料夾，用 panel_script 指出網址（由它的 mounts 提供）。
  派遣板載入那支 script；script 呼叫 window.CinemaPanels.define(document.currentScript, (host) => panel)。
  panel 與 host 各有哪些方法，寫在 cinema_app/static/console.js 的「設定面板」那一段。

合約故意很小。會讓每隻 BOT 都跟著改的東西（新增必要方法、改欄位意義）盡量不要動。
"""
from __future__ import annotations

from typing import Protocol

from werkzeug.test import Client

# 所有 BOT 共用的狀態；各家自己的狀態字彙由各家的轉接檔翻譯成這幾個。
#   success ＝流程已經到「交給你」的那一頁（付款／確認訂單），不代表已付款。
#   error 且 blocked_reason 有字 ＝需要你處理（被網站擋下、要登入…）。
STATUSES = ("idle", "starting", "running", "stopping", "success", "error", "stopped")

# 通用設定面板（panel="schema"）認得的欄位型別。
FIELD_TYPES = ("text", "url", "number", "select", "checkbox", "date", "time", "datetime-local")


class BotError(Exception):
    """BOT 拒絕了這個動作。`status` 是派遣板回給畫面的 HTTP 狀態碼。"""

    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.message, self.status, self.extra = message, status, extra


class Bot(Protocol):
    """派遣板對一隻 BOT 的全部認識。

    `id` 是 BOT 自己的任務編號（每隻至少有一個 "default"）；派遣板只是原樣帶回來。
    做不到的動作丟 BotError，不要回傳半套結果。
    """

    key: str            # 很短的代號，用在任務 uid（"v:default"）與網址
    label: str          # 顯示名稱，例如「威秀」
    legacy_port: int    # 這隻 BOT 單獨啟動時的控制台埠；同時開會提醒
    mounts: dict        # {"/v": WSGI app}：BOT 自己的 HTTP API，只給它自己的設定面板用，可為空

    def describe(self) -> dict: ...                                   # 見 check_describe
    def jobs(self) -> list[dict]: ...                                 # 每個任務一份 job_snapshot
    def status(self, job_id: str) -> dict: ...                        # status_snapshot（含完整紀錄）
    def create_job(self, name: str = "") -> dict: ...                 # {id, name, debug_port}
    def rename_job(self, job_id: str, name: str) -> dict: ...         # {id, name, debug_port}
    def delete_job(self, job_id: str) -> None: ...
    def launch_browser(self, job_id: str, options: dict) -> dict: ... # {message}
    def focus_browser(self, job_id: str) -> dict: ...                 # {message, title}
    def start(self, job_id: str, payload: dict) -> dict: ...          # payload 由這隻 BOT 的面板決定
    def stop(self, job_id: str) -> dict: ...
    def reset(self, job_id: str, options: dict) -> dict: ...          # {message, navigated}
    def running(self) -> bool: ...                                    # 有任務在跑就不能關程式
    def discord(self) -> dict: ...                                    # {configured, enabled, mention_user_id}
    def apply_discord(self, preferences: dict) -> None: ...           # 已驗證的 {enabled, mention_user_id}
    def apply_webhook(self, webhook: str, *, test: bool) -> bool: ... # test=True 先送一則測試再存
    # 只有 panel="schema"（設定畫面交給派遣板照 describe()["fields"] 畫）的 BOT 需要：
    #   settings(job_id) -> dict            目前存的設定值；start 收到的是 {"settings": 表單值}
    #   inspect(job_id) -> dict             capabilities 有 "inspect" 才需要：
    #                                       {summary, values, choices:[{label, values}], choices_hint, options:{欄位:[建議值]}}
    #   action(job_id, key) -> {message}    describe()["actions"]=[{key, label, confirm}] 列出的額外按鈕
    # 選用：
    #   warning() -> str                    要一直顯示在派遣板上方的問題（例如任務紀錄讀不到）
    #   calm_ports() -> list[int]           需要暫停無限動畫的 Chrome（見 cinema_app.calm）


def job_snapshot(*, id: str, name: str, debug_port: int, status: str, running: bool, browser_open: bool,
                 phase: str = "", phase_label: str = "", step: int = -1, last_log: str = "",
                 blocked_reason: str = "", summary: str = "", sale_at: str = "",
                 renamable: bool = False, removable: bool = False, extras: dict | None = None) -> dict:
    """派遣板卡片需要的一份任務摘要。

    phase_label：執行中這一刻在做什麼（給人看的字）；step：進度條走到第幾格，-1 是不顯示。
    summary：要搶什麼（場次、張數）；sale_at：開賣時間 "YYYY-MM-DD HH:MM"，沒有就空字串。
    """
    return dict(id=str(id), name=str(name), debug_port=int(debug_port), status=str(status), running=bool(running),
                browser_open=bool(browser_open), phase=str(phase), phase_label=str(phase_label), step=int(step),
                last_log=str(last_log), blocked_reason=str(blocked_reason), summary=str(summary),
                sale_at=str(sale_at), renamable=bool(renamable), removable=bool(removable), extras=dict(extras or {}))


def status_snapshot(native: dict | None = None, *, status: str, running: bool, logs: list, phase: str = "",
                    phase_label: str = "", step: int = -1, blocked_reason: str = "", detail: str = "",
                    note: str = "") -> dict:
    """單一任務的完整狀態。`native` 是 BOT 原本的欄位，原樣留給它自己的面板用。

    detail：這一刻的說明（可多行，例如已核對的訂單內容）；note：設定面板下方的小提醒。通用面板才會顯示這兩個。
    """
    return {**(native or {}), "status": str(status), "running": bool(running), "logs": [str(line) for line in logs],
            "phase": str(phase), "phase_label": str(phase_label), "step": int(step),
            "blocked_reason": str(blocked_reason), "detail": str(detail), "note": str(note)}


def discord_preferences(payload: dict) -> dict:
    """驗證共用的 Discord 偏好；每隻 BOT 收到的都是驗證過的值。"""
    enabled = payload.get("enabled")
    mention = str(payload.get("mention_user_id", "")).strip()
    if not isinstance(enabled, bool) or (mention and (not mention.isdigit() or not 15 <= len(mention) <= 22)):
        raise ValueError("請指定通知開關及有效的 Discord 使用者 ID")
    return {"enabled": enabled, "mention_user_id": mention}


# ---------- 工具箱：BOT 呼叫它，不是它來跑 BOT ----------

def call(app, method: str, path: str, body: dict | None = None) -> dict:
    """在同一個程序裡呼叫 BOT 自己的 HTTP API（走的是它原本控制台的同一段程式）。"""
    response = Client(app).open(path, method=method, json=body)
    data = response.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    if response.status_code >= 400:
        extra = {key: value for key, value in data.items() if key != "error"}
        raise BotError(str(data.get("error") or f"BOT 回應 {response.status_code}"), response.status_code, **extra)
    return data


def focus_chrome(port: int, page_filter: str, port_open) -> dict:
    """把這個埠的 Chrome 視窗與符合 page_filter 的分頁叫到最前面。"""
    from ticket_bot.web.browser import _focus_handoff_browser  # 通用的 CDP 聚焦，目前放在這個模組裡

    ok, message, info = _focus_handoff_browser(port, page_filter, port_open=port_open)
    if not ok:
        raise BotError(message, 409, debug_port=port)
    return {"status": "focused", "message": message, "debug_port": port, "title": str(info.get("title", ""))}


# ---------- 合約檢查：tests/test_bot_contract.py 對每隻 BOT 跑同一組 ----------

def check_describe(meta: dict) -> None:
    for key in ("key", "label", "panel"):
        assert isinstance(meta.get(key), str) and meta[key], f"describe() 缺少 {key}"
    assert isinstance(meta.get("legacy_port"), int)
    assert isinstance(meta.get("steps"), list) and all(isinstance(step, str) for step in meta["steps"])
    assert isinstance(meta.get("capabilities"), list)
    texts = meta.get("texts")
    assert isinstance(texts, dict), "describe() 缺少 texts"
    for key in ("done", "done_action", "success_hint", "alert_title", "alert_text", "blocked", "restart_warning",
                "reset_label", "reset_title", "reset_confirm", "delete_note", "chrome_open_hint", "chrome_closed_hint"):
        assert isinstance(texts.get(key), str), f"texts 缺少 {key}"
    assert meta["panel"] in ("schema", "custom"), f"不認得的面板種類：{meta['panel']}"
    if meta["panel"] == "custom":
        script = meta.get("panel_script")
        assert isinstance(script, str) and script.startswith("/") and script.endswith(".js"), "自訂面板需要 panel_script"
    if meta["panel"] == "schema":
        fields = meta.get("fields")
        assert isinstance(fields, list) and fields, "通用面板需要 fields"
        for field in fields:
            assert isinstance(field.get("key"), str) and isinstance(field.get("label"), str)
            assert field.get("type") in FIELD_TYPES, f"不認得的欄位型別：{field.get('type')}"
            if field["type"] == "select":
                assert field.get("options"), f"{field['key']} 需要 options"
                assert all(isinstance(option.get("value"), str) and isinstance(option.get("label"), str)
                           for option in field["options"]), f"{field['key']} 的 options 要是 {{value, label}} 字串"
    for action in meta.get("actions", []):
        assert all(isinstance(action.get(key), str) for key in ("key", "label", "confirm")), "actions 要有 key/label/confirm"


def check_job(job: dict) -> None:
    expected = set(job_snapshot(id="", name="", debug_port=0, status="idle", running=False, browser_open=False))
    assert set(job) == expected, f"任務摘要的欄位不符：{sorted(set(job) ^ expected)}"
    assert job["status"] in STATUSES, f"不認得的狀態：{job['status']}"
    assert job["id"] and isinstance(job["debug_port"], int) and isinstance(job["step"], int)


def check_status(snapshot: dict) -> None:
    assert snapshot.get("status") in STATUSES, f"不認得的狀態：{snapshot.get('status')}"
    assert isinstance(snapshot.get("running"), bool) and isinstance(snapshot.get("logs"), list)
    for key in ("phase", "phase_label", "blocked_reason", "detail", "note"):
        assert isinstance(snapshot.get(key), str), f"狀態缺少 {key}"
    assert isinstance(snapshot.get("step"), int)
