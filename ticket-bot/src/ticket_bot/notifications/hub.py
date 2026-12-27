"""通知事件中樞：Discord 遙控 Bot 在線時，各影城 BOT 的提醒交給它送。

各 BOT 仍然自己決定「什麼時候該通知」（成功、被擋、需要人處理…），這裡只換掉「怎麼送」：
- 遙控 Bot 在線（cinema_app.discord_remote 掛上 sink）→ 提醒變成 Alert 交給它，
  它會把提醒接在該任務的狀態卡底下，並附上控制按鈕。
- 遙控 Bot 不在線，或交付失敗 → 照舊走 Webhook。
- 遙控 Bot 收下後才發現送不出去 → 呼叫 Alert.fallback 改走 Webhook，提醒不會消失。

測試訊息（設定 Webhook 時送的那一則）永遠走 Webhook，不經過這裡。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# handoff：到了交給人的那一頁（付款／確認訂單）；blocked：被網站擋下並停止；
# error：任務異常結束；attention：還在跑但需要人看一下（要登入、選位被拒…）。
KINDS = ("handoff", "blocked", "error", "attention")

# 平台名稱（send_discord 的 platform）→ 派遣板上的 BOT key。
PLATFORM_KEYS = {"vieshow": "v", "showtimes": "s", "miramar": "m"}

# 目前這段流程屬於哪個任務（"v:default"）。
# 由跑流程的那一方設定，往下呼叫的通知函式不用一路傳參數。
current_job: ContextVar[str] = ContextVar("ticket_bot_current_job", default="")


@dataclass(frozen=True)
class Alert:
    platform: str           # BOT key：v / s / m
    job_id: str = ""        # 那隻 BOT 自己的任務 id；不知道就空字串
    kind: str = "attention"
    title: str = ""         # 片名或活動名稱
    status: str = ""        # 一行給人看的狀態
    details: str = ""       # 多行補充（場次、座位、張數…）
    url: str = ""
    cinema: str = ""        # 分館名稱（例如「台中文心秀泰」）；不知道就空字串
    # 遙控 Bot 收下後卻送不出去時改走 Webhook；會等網路，要在別的執行緒呼叫。回傳有沒有送出。
    fallback: Callable[[], bool] | None = field(default=None, repr=False, compare=False)

    @property
    def uid(self) -> str:
        return f"{self.platform}:{self.job_id}" if self.job_id else ""


Sink = Callable[[Alert], bool]

_lock = threading.Lock()
_sink: Sink | None = None


def attach(sink: Sink) -> None:
    global _sink
    with _lock:
        _sink = sink


def detach(sink: Sink | None = None) -> None:
    """拿掉 sink；給了 sink 就只在它還是目前那一個時才拿掉。"""
    global _sink
    with _lock:
        if sink is None or _sink is sink:
            _sink = None


def active() -> bool:
    with _lock:
        return _sink is not None


def publish(alert: Alert) -> bool:
    """交給遙控 Bot。回傳 True 代表它收下了；False 代表呼叫方要自己走 Webhook。"""
    with _lock:
        sink = _sink
    if sink is None:
        return False
    try:
        return bool(sink(alert))
    except Exception:
        logger.exception("遙控 Bot 收提醒時出錯，改走 Webhook")
        return False


def split_job(ref: str) -> tuple[str, str]:
    platform, _, job_id = str(ref or "").partition(":")
    return platform, job_id


def classify(status: str) -> str:
    """把各 BOT 原本的中文狀態字歸到 KINDS。"""
    text = str(status or "")
    if text.startswith("搶票成功"):
        return "handoff"
    if "阻擋" in text or "擋下" in text:
        return "blocked"
    if any(word in text for word in ("失敗", "錯誤", "異常", "逾時")):
        return "error"
    return "attention"
