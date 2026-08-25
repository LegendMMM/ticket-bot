"""ShowTimes takeover flow (manual seat selection)."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import Any, Callable

from ticket_bot.browser.cdp_takeover import CDPError, CDPTakeoverEngine
from ticket_bot.config import AppConfig, EventConfig, SessionConfig

logger = logging.getLogger(__name__)

SHOWTIME_RETRY_DELAY_SECONDS = 1.0
CDP_RECOVERY_DELAY_SECONDS = 1.0
CDP_MAX_RECOVERY_ATTEMPTS = 3
RECOVERABLE_CDP_ERRORS = (CDPError, EOFError, ConnectionError, asyncio.IncompleteReadError)


SHOWTIMES_TICKETING_URL = "https://www.showtimes.com.tw/ticketing"


READ_PAGE_STATE_JS = """
(() => {
  const text = String((document.body && (document.body.innerText || document.body.textContent)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const url = String(location.href || "");
  let state = "unknown";

  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(url)) state = "confirm_order";
  else if (/\\/ticketing\\/cart\\/selectConcessions/i.test(url)) state = "select_concessions";
  else if (/\\/ticketing\\/cart\\/selectSeats/i.test(url)) state = "select_seats";
  else if (/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(url)) state = "select_ticket_types";
  else if (/\\/ticketing\\/selectEvents\\//i.test(url)) state = "select_events";
  else if (/showtimes\\.com\\.tw\\/ticketing/i.test(url) && /\\b\\d{1,2}:\\d{2}\\b/.test(text)) state = "select_events";

  return {
    state,
    url,
    readyState: String(document.readyState || ""),
  };
})()
"""


READ_SHOWTIME_BUTTONS_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };

  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const timeRe = /^\\d{1,2}:\\d{2}$/;

  const candidates = [];
  const seen = new Set();
  const pool = document.querySelectorAll("button,a,div,span,p,strong,h3,h4");
  for (const node of pool) {
    if (!isVisible(node)) continue;
    const text = textOf(node);
    if (!timeRe.test(text)) continue;

    const clickable = node.closest("button,a,[role='button'],[onclick],.cursor-pointer,[class*='cursor']");
    const target = clickable || node;
    if (!isVisible(target)) continue;
    if (target.disabled || target.getAttribute("aria-disabled") === "true") continue;

    const rect = target.getBoundingClientRect();
    const key = `${text}|${Math.round(rect.top)}|${Math.round(rect.left)}`;
    if (seen.has(key)) continue;
    seen.add(key);

    candidates.push({
      optionId: String(candidates.length),
      text,
      value: text,
      label: textOf(target),
      x: rect.left + rect.width / 2,
      y: rect.top + rect.height / 2,
      top: rect.top,
      left: rect.left,
    });
  }

  candidates.sort((a, b) => (a.top - b.top) || (a.left - b.left));
  return candidates;
})()
"""


READ_TICKET_ROWS_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };

  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const isPlus = (text) => /^\\+$/.test(text) || /\\badd\\b|\\u52a0|\\u589e/.test(text);
  const isMinus = (text) => /^-$/.test(text) || /minus|remove|\\u6e1b/.test(text);

  const rows = [];
  const seen = new Set();
  const buttons = Array.from(document.querySelectorAll("button")).filter(isVisible);
  for (const plusBtn of buttons) {
    const plusText = textOf(plusBtn).toLowerCase();
    if (!isPlus(plusText)) continue;

    const container = plusBtn.closest("article,li,tr,.card,.ticket,.ticket-item,div");
    if (!container || !isVisible(container)) continue;

    const rowButtons = Array.from(container.querySelectorAll("button")).filter(isVisible);
    const minusBtn = rowButtons.find((btn) => isMinus(textOf(btn).toLowerCase())) || null;
    const qtyNode = Array.from(container.querySelectorAll("div,span,p,strong,b")).find((node) => /^\\d+$/.test(textOf(node))) || null;

    const plusRect = plusBtn.getBoundingClientRect();
    const key = `${Math.round(plusRect.top)}:${Math.round(plusRect.left)}`;
    if (seen.has(key)) continue;
    seen.add(key);

    const minusRect = minusBtn ? minusBtn.getBoundingClientRect() : null;
    const qty = qtyNode ? Number(textOf(qtyNode)) : -1;
    rows.push({
      rowId: String(rows.length),
      label: textOf(container),
      quantity: Number.isFinite(qty) ? qty : -1,
      plus: {
        x: plusRect.left + plusRect.width / 2,
        y: plusRect.top + plusRect.height / 2,
      },
      minus: minusRect ? {
        x: minusRect.left + minusRect.width / 2,
        y: minusRect.top + minusRect.height / 2,
      } : null,
      top: plusRect.top,
      left: plusRect.left,
    });
  }

  rows.sort((a, b) => (a.top - b.top) || (a.left - b.left));
  return rows;
})()
"""


READ_AUTH_GATE_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style) && style.display !== "none" && style.visibility !== "hidden";
  };
  const password = Array.from(document.querySelectorAll("input[type='password']")).find(isVisible);
  if (!password) return { active: false };
  const scope = password.closest("form,[role='dialog'],.modal,[class*='dialog'],[class*='modal']")
    || password.parentElement
    || document.body;
  const text = String(scope.innerText || scope.textContent || "").replace(/\\s+/g, " ").trim();
  return {
    active: /(登入|登錄|login|sign in)/i.test(text),
    message: text.slice(0, 160),
  };
})()
"""


READ_SEAT_STATUS_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();

  const selected = [];
  const selectedSet = new Set();
  const byAria = Array.from(document.querySelectorAll("[aria-pressed='true']")).filter(isVisible);
  const byClass = Array.from(document.querySelectorAll(
    "[class*='seat-selected'],[class*='selected'][class*='seat'],button.selected-seat,.seat.selected"
  )).filter(isVisible);

  for (const node of [...byAria, ...byClass]) {
    const label = textOf(node) || node.getAttribute("aria-label") || node.id || "";
    const cls = String(node.className || "");
    const aria = String(node.getAttribute("aria-label") || "");
    if (!/(seat|\\u5ea7|row|\\u6392|\\u9078\\u4f4d)/i.test(`${label} ${cls} ${aria}`)) continue;
    const key = `${label}|${node.id || ""}`;
    if (selectedSet.has(key)) continue;
    selectedSet.add(key);
    selected.push(label || key);
  }

  let requiredFromPage = 0;
  const content = textOf(document.body);
  const matches = content.match(/\\b(\\d{1,2})\\s*\\/\\s*(\\d{1,2})\\b/g) || [];
  for (const raw of matches) {
    const m = raw.match(/(\\d{1,2})\\s*\\/\\s*(\\d{1,2})/);
    if (!m) continue;
    const lhs = Number(m[1] || "0");
    const rhs = Number(m[2] || "0");
    if (!Number.isFinite(lhs) || !Number.isFinite(rhs) || rhs <= 0 || lhs > rhs) continue;
    if (rhs > 10) continue;
    if (!requiredFromPage || rhs < requiredFromPage) requiredFromPage = rhs;
  }

  return {
    selectedCount: selected.length,
    requiredFromPage,
  };
})()
"""


READ_POPUP_CONFIRM_BUTTON_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const include = /(\\u78ba\\u8a8d|\\u78ba\\u5b9a|^ok$|\\u6211\\u5df2\\u4e86\\u89e3\\uff0c\\u7e7c\\u7e8c\\u9078\\u4f4d|\\u7e7c\\u7e8c\\u9078\\u4f4d|continue)/i;
  const exclude = /(\\u53d6\\u6d88|\\u8fd4\\u56de|\\u95dc\\u9589|cancel|close|back)/i;
  const dialogSelectors = ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  const scopes = Array.from(document.querySelectorAll(dialogSelectors)).filter(isVisible);
  let best = null;
  for (const scope of scopes) {
    for (const node of scope.querySelectorAll("button,a,input[type='button'],input[type='submit']")) {
      if (!isVisible(node)) continue;
      if (node.disabled || node.getAttribute("aria-disabled") === "true") continue;
      const label = textOf(node);
      if (!include.test(label) || exclude.test(label)) continue;

      const rect = node.getBoundingClientRect();
      const style = window.getComputedStyle(node);
      const z = Number(style && style.zIndex ? style.zIndex : "0");
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      const dist = Math.abs(cx - window.innerWidth / 2) + Math.abs(cy - window.innerHeight / 2);
      const item = { x: cx, y: cy, z, dist, label };
      if (!best || item.z > best.z || (item.z === best.z && item.dist < best.dist)) best = item;
    }
  }
  return best;
})()
"""


READ_NO_SEAT_OK_BUTTON_JS = """
(() => {
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };
  const noSeatPattern = /(\\u5ea7\\u4f4d\\u5df2\\u6eff|\\u5df2\\u6eff\\u5ea7|\\u5ea7\\u4f4d\\u6578\\u4e0d\\u8db3|\\u53ef\\u9078\\u64c7\\u7684\\u5ea7\\u4f4d\\u6578\\u4e0d\\u8db3|\\u7121\\u53ef\\u7528\\u5ea7\\u4f4d|\\u6c92\\u6709\\u53ef\\u7528\\u5ea7\\u4f4d|\\u8acb\\u9078\\u64c7\\u5176\\u4ed6\\u5834\\u6b21|sold out|fully booked|not enough seats?|insufficient seats?|no seats? available)/i;
  const dialogSelectors = ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  const scope = Array.from(document.querySelectorAll(dialogSelectors))
    .find((node) => isVisible(node) && noSeatPattern.test(textOf(node)));
  if (!scope) return null;

  let best = null;
  for (const node of scope.querySelectorAll("button,a,input[type='button'],input[type='submit']")) {
    if (!isVisible(node) || node.disabled || node.getAttribute("aria-disabled") === "true") continue;
    const label = textOf(node);
    if (!/(^(?:ok|back|close|confirm|try again)$|\\u78ba\\u5b9a|\\u78ba\\u8a8d|\\u77e5\\u9053\\u4e86|\\u8fd4\\u56de|\\u95dc\\u9589|\\u91cd\\u65b0\\u9078\\u64c7|\\u91cd\\u8a66)/i.test(label)) continue;
    const rect = node.getBoundingClientRect();
    const style = window.getComputedStyle(node);
    const z = Number(style && style.zIndex ? style.zIndex : "0");
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const dist = Math.abs(x - window.innerWidth / 2) + Math.abs(y - window.innerHeight / 2);
    const item = { x, y, z, dist, label };
    if (!best || item.z > best.z || (item.z === best.z && item.dist < best.dist)) best = item;
  }
  return best;
})()
"""


READ_NEXT_BUTTON_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const include = /(\\u4e0b\\u4e00\\u6b65|\\u78ba\\u8a8d\\u8a02\\u55ae|\\u524d\\u5f80\\u7d50\\u5e33|\\u7e7c\\u7e8c|next|continue)/i;
  const exclude = /(\\u53d6\\u6d88|\\u8fd4\\u56de|\\u95dc\\u9589|\\u4e0a\\u4e00\\u6b65|cancel|back|close)/i;

  let best = null;
  for (const node of document.querySelectorAll("button,a,input[type='button'],input[type='submit'],[role='button']")) {
    if (!isVisible(node)) continue;
    if (node.disabled || node.getAttribute("aria-disabled") === "true") continue;
    const cls = String(node.className || "");
    if (/disabled/.test(cls)) continue;
    const label = textOf(node);
    if (!include.test(label) || exclude.test(label)) continue;

    node.scrollIntoView({ block: "center", inline: "center", behavior: "auto" });
    const rect = node.getBoundingClientRect();
    const score = (rect.top < 320 ? 20000 : 10000) + rect.left - rect.top;
    const item = {
      label,
      x: rect.left + rect.width / 2,
      y: rect.top + rect.height / 2,
      score,
    };
    if (!best || item.score > best.score) best = item;
  }
  return best;
})()
"""


_SALE_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
)


def _parse_sale_time(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in _SALE_TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _contains_any(text: str, keywords: list[str]) -> bool:
    lowered = text.lower()
    return any(word.lower() in lowered for word in keywords)


def _ticket_keywords(ticket_type: str) -> list[str]:
    mapping = {
        "full": ["全票", "一般票", "full", "adult", "standard"],
        "student": ["學生", "student", "優待", "discount"],
        "child": ["兒童", "孩童", "child", "kid"],
        "senior": ["敬老", "senior", "elder"],
        "love": ["愛心", "身障", "disabled", "love"],
    }
    return mapping.get(ticket_type.lower(), [ticket_type])


def _ticket_exclude_keywords(ticket_type: str) -> list[str]:
    mapping = {
        "full": ["學生", "優待", "兒童", "敬老", "愛心", "discount", "student", "child", "senior", "disabled"],
        "student": ["全票", "敬老", "愛心", "full", "senior", "disabled"],
        "child": ["全票", "敬老", "愛心", "full", "senior", "disabled"],
        "senior": ["全票", "學生", "兒童", "full", "student", "child"],
        "love": ["全票", "學生", "兒童", "full", "student", "child"],
    }
    return mapping.get(ticket_type.lower(), [])


async def read_showtime_options(*, cdp_url: str, page_url_substring: str) -> list[dict[str, Any]]:
    cdp = CDPTakeoverEngine()
    try:
        await cdp.connect(cdp_url=cdp_url, page_url_substring=page_url_substring)
        payload = await cdp.evaluate(READ_SHOWTIME_BUTTONS_JS)
        return list(payload or [])
    finally:
        await cdp.close()


class ShowtimesTakeoverFlow:
    """Take over an existing ShowTimes tab and drive it to confirmOrder."""

    def __init__(self, config: AppConfig, event: EventConfig, session: SessionConfig | None = None):
        self.config = config
        self.event = event
        self.session = session
        self.cdp = CDPTakeoverEngine(auto_accept_dialogs=True)
        self._status_callback: Callable[[str], None] | None = None
        self._stop_requested = False
        self._last_mouse = (140.0, 120.0)
        self._last_state = ""
        self._last_wait_second: int | None = None
        self._last_seat_progress = ""
        self._auth_gate_reported = False
        self._ticket_rows_missing_reported = False
        self._ticket_quantity_done = False
        self._sale_time = _parse_sale_time(event.sale_time)
        self.last_success_info = ""

    def set_status_callback(self, callback: Callable[[str], None]) -> None:
        self._status_callback = callback

    def request_stop(self) -> None:
        self._stop_requested = True

    async def close(self) -> None:
        await self.cdp.close()

    def _report(self, message: str) -> None:
        logger.info("[showtimes] %s", message)
        if self._status_callback:
            self._status_callback(message)

    @staticmethod
    def _state_from_url(url: str, js_state: str) -> str:
        lower = str(url or "").lower()
        if "/ticketing/cart/confirmorder" in lower:
            return "confirm_order"
        if "/ticketing/cart/selectconcessions" in lower:
            return "select_concessions"
        if "/ticketing/cart/selectseats" in lower:
            return "select_seats"
        if "/ticketing/cart/selecttickettypes/" in lower:
            return "select_ticket_types"
        if "/ticketing/selectevents/" in lower:
            return "select_events"
        return js_state or "unknown"

    async def _read_state(self) -> dict[str, Any]:
        payload = await self.cdp.evaluate(READ_PAGE_STATE_JS)
        if isinstance(payload, dict):
            return payload
        return {"state": "unknown", "url": "", "readyState": ""}

    async def _wait_page_ready(self, timeout: float = 1.5) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not self._stop_requested and asyncio.get_running_loop().time() < deadline:
            info = await self._read_state()
            if str(info.get("readyState") or "") in {"interactive", "complete"}:
                return
            await asyncio.sleep(0.03)

    async def _move_and_click(self, x: float, y: float) -> None:
        try:
            await self.cdp.human_mouse_move(self._last_mouse, (x, y), duration_ms=65, steps=6)
        except Exception:
            await self.cdp.dispatch_mouse_event("mouseMoved", x, y, button="none", click_count=0)
        await self.cdp.dispatch_click(x, y)
        self._last_mouse = (x, y)

    async def _wait_for_sale_window(self) -> bool:
        if self._sale_time is None:
            return True
        seconds_left = (self._sale_time - datetime.now()).total_seconds()
        if seconds_left <= 0:
            self._last_wait_second = None
            return True
        second = int(seconds_left)
        if second != self._last_wait_second:
            self._last_wait_second = second
            self._report(f"Waiting for sale time: {second}s")
        await asyncio.sleep(min(0.4, max(0.05, seconds_left - 0.1)))
        return False

    @staticmethod
    def _pick_showtime_option(
        options: list[dict[str, Any]],
        *,
        preferred_text: str = "",
        preferred_option_id: str = "",
    ) -> dict[str, Any] | None:
        if not options:
            return None

        if preferred_option_id:
            hit = next(
                (
                    item
                    for item in options
                    if str(item.get("optionId") or "").strip() == preferred_option_id
                ),
                None,
            )
            if hit:
                return hit

        normalized_pref = preferred_text.strip().lower()
        if normalized_pref:
            hit = next(
                (
                    item
                    for item in options
                    if normalized_pref in str(item.get("text") or "").strip().lower()
                ),
                None,
            )
            if hit:
                return hit

        return options[0]

    async def _click_showtime(self) -> bool:
        options = list(await self.cdp.evaluate(READ_SHOWTIME_BUTTONS_JS) or [])
        preferred_text = str(
            self.config.showtimes.showtime_keyword
            or self.event.date_keyword
            or ""
        ).strip()
        preferred_option_id = str(self.event.presale_code or "").strip()
        target = self._pick_showtime_option(
            options,
            preferred_text=preferred_text,
            preferred_option_id=preferred_option_id,
        )
        if not target:
            self._report("No selectable showtime found.")
            return False

        await self._move_and_click(float(target["x"]), float(target["y"]))
        self._report(f"Clicked showtime: {target.get('text') or '(unknown)'}")
        return True

    @staticmethod
    def _pick_ticket_row(rows: list[dict[str, Any]], ticket_type: str) -> dict[str, Any] | None:
        if not rows:
            return None
        include = _ticket_keywords(ticket_type)
        exclude = _ticket_exclude_keywords(ticket_type)

        best: dict[str, Any] | None = None
        best_score = -10_000
        for row in rows:
            label = str(row.get("label") or "").lower()
            score = 0
            if _contains_any(label, include):
                score += 20
            if exclude and _contains_any(label, exclude):
                score -= 18
            if int(row.get("quantity") or -1) >= 0:
                score += 1
            score -= int(row.get("top") or 0) // 100
            if score > best_score:
                best_score = score
                best = row
        return best if best is not None else rows[0]

    async def _set_ticket_quantity(self) -> bool:
        rows = list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])
        if not rows:
            return False

        ticket_type = str(self.config.showtimes.ticket_type or "full").strip() or "full"
        row = self._pick_ticket_row(rows, ticket_type=ticket_type)
        if not row:
            self._report("Unable to locate a target ticket row.")
            return False

        target_count = max(1, int(self.event.ticket_count or 2))
        quantity = int(row.get("quantity") or -1)
        plus = row.get("plus") if isinstance(row.get("plus"), dict) else None
        minus = row.get("minus") if isinstance(row.get("minus"), dict) else None
        if not plus:
            self._report("Ticket row does not expose plus button.")
            return False

        if quantity < 0:
            clicks = target_count
        else:
            clicks = target_count - quantity

        if clicks > 0:
            for _ in range(clicks):
                await self._move_and_click(float(plus["x"]), float(plus["y"]))
                await asyncio.sleep(0.04)
        elif clicks < 0 and minus:
            for _ in range(-clicks):
                await self._move_and_click(float(minus["x"]), float(minus["y"]))
                await asyncio.sleep(0.04)

        verify_rows = list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])
        verify_row = self._pick_ticket_row(verify_rows, ticket_type=ticket_type) if verify_rows else None
        verify_qty = int((verify_row or {}).get("quantity") or -1)
        if verify_qty >= 0 and verify_qty != target_count:
            self._report(f"Ticket quantity not ready yet ({verify_qty}/{target_count}).")
            return False

        self._report(f"Ticket quantity set: {ticket_type} x {target_count}")
        return True

    async def _click_popup_confirm(self) -> bool:
        payload = await self.cdp.evaluate(READ_POPUP_CONFIRM_BUTTON_JS)
        if not isinstance(payload, dict) or "x" not in payload or "y" not in payload:
            return False
        await self._move_and_click(float(payload["x"]), float(payload["y"]))
        self._report(f"Popup confirmed: {payload.get('label') or 'confirm'}")
        return True

    async def _click_no_seat_ok_if_present(self) -> bool:
        payload = await self.cdp.evaluate(READ_NO_SEAT_OK_BUTTON_JS)
        if not isinstance(payload, dict) or "x" not in payload or "y" not in payload:
            return False
        await self._move_and_click(float(payload["x"]), float(payload["y"]))
        self._report(
            f"No seats for this showtime; dismissed popup ({payload.get('label') or 'confirm'})."
        )
        return True

    async def _click_next_button(self, step_name: str) -> bool:
        payload = await self.cdp.evaluate(READ_NEXT_BUTTON_JS)
        if not isinstance(payload, dict) or "x" not in payload or "y" not in payload:
            return False
        await self._move_and_click(float(payload["x"]), float(payload["y"]))
        self._report(f"Clicked next at {step_name}: {payload.get('label') or '(unknown)'}")
        return True

    @staticmethod
    def _seat_target_count(seat_payload: dict[str, Any], fallback_count: int) -> int:
        required_from_page = int(seat_payload.get("requiredFromPage") or 0)
        if required_from_page > 0:
            return max(fallback_count, required_from_page)
        return fallback_count

    async def _wait_manual_seat_selection(self) -> bool:
        fallback_target = max(1, int(self.event.ticket_count or 2))
        while not self._stop_requested:
            if await self._click_no_seat_ok_if_present():
                await asyncio.sleep(SHOWTIME_RETRY_DELAY_SECONDS)
                continue
            await self._click_popup_confirm()

            state_info = await self._read_state()
            state = self._state_from_url(str(state_info.get("url") or ""), str(state_info.get("state") or "unknown"))
            if state != "select_seats":
                return True

            seat_payload = await self.cdp.evaluate(READ_SEAT_STATUS_JS)
            if not isinstance(seat_payload, dict):
                seat_payload = {}
            selected_count = int(seat_payload.get("selectedCount") or 0)
            target_count = self._seat_target_count(seat_payload, fallback_target)
            progress = f"{selected_count}/{target_count}"
            if progress != self._last_seat_progress:
                self._last_seat_progress = progress
                self._report(f"Manual seat selection progress: {progress}")

            if selected_count >= target_count:
                if await self._click_next_button("seat selection"):
                    await asyncio.sleep(0.08)
                    return True

            await asyncio.sleep(0.25)

        return False

    async def _run_state_machine(self) -> bool:
        while not self._stop_requested:
            await self._wait_page_ready(timeout=1.0)
            info = await self._read_state()
            state = self._state_from_url(str(info.get("url") or ""), str(info.get("state") or "unknown"))

            if state != self._last_state:
                self._last_state = state
                self._report(f"State: {state}")
            if state != "select_ticket_types":
                self._ticket_quantity_done = False

            if state == "confirm_order":
                self.last_success_info = "Reached ShowTimes confirm order page"
                self._report("Reached confirm order page.")
                return True

            if await self._click_no_seat_ok_if_present():
                self._report("Retrying the same showtime after no-seat response.")
                await asyncio.sleep(SHOWTIME_RETRY_DELAY_SECONDS)
                continue
            await self._click_popup_confirm()

            if state == "select_events":
                if not await self._wait_for_sale_window():
                    continue
                await self._click_showtime()
                await asyncio.sleep(0.08)
                continue

            if state == "select_ticket_types":
                if not self._ticket_quantity_done:
                    self._ticket_quantity_done = await self._set_ticket_quantity()
                    if not self._ticket_quantity_done:
                        auth_gate = await self.cdp.evaluate(READ_AUTH_GATE_JS)
                        if isinstance(auth_gate, dict) and auth_gate.get("active"):
                            if not self._auth_gate_reported:
                                self._auth_gate_reported = True
                                self._report(
                                    "ShowTimes login required. Complete login in the dedicated Chrome; "
                                    "the flow will continue automatically."
                                )
                            await asyncio.sleep(1.0)
                            continue
                        self._auth_gate_reported = False
                        if not self._ticket_rows_missing_reported:
                            self._ticket_rows_missing_reported = True
                            self._report("No ticket rows found; waiting for the page to finish loading.")
                if self._ticket_quantity_done:
                    self._ticket_rows_missing_reported = False
                    await self._click_next_button("ticket type")
                await asyncio.sleep(0.08)
                continue

            if state == "select_seats":
                if self.config.showtimes.manual_seat_selection:
                    await self._wait_manual_seat_selection()
                else:
                    await self._click_next_button("seat selection")
                await asyncio.sleep(0.08)
                continue

            if state == "select_concessions":
                if self.config.showtimes.skip_concessions:
                    await self._click_next_button("concessions")
                await asyncio.sleep(0.08)
                continue

            await asyncio.sleep(0.12)

        return False

    async def run(self) -> bool:
        takeover = self.config.showtimes.takeover
        cdp_url = takeover.resolved_cdp_url()
        page_filter = takeover.page_url_substring or "showtimes.com.tw/ticketing"
        self._report(f"Attach CDP: {cdp_url}")
        try:
            target = await self.cdp.connect(cdp_url=cdp_url, page_url_substring=page_filter)
        except RECOVERABLE_CDP_ERRORS as exc:
            self._report(f"Failed to attach CDP: {exc}")
            return False
        self._report(f"Attached tab: {target.url or target.title}")

        try:
            await self.cdp._send("Page.enable", {})  # noqa: SLF001
        except RECOVERABLE_CDP_ERRORS:
            pass

        recovery_attempts = 0
        while not self._stop_requested:
            try:
                return await self._run_state_machine()
            except RECOVERABLE_CDP_ERRORS as exc:
                if self._stop_requested:
                    return False
                recovery_attempts += 1
                if recovery_attempts > CDP_MAX_RECOVERY_ATTEMPTS:
                    self._report(
                        f"CDP recovery limit reached after {CDP_MAX_RECOVERY_ATTEMPTS} attempts: {exc}"
                    )
                    return False
                self._report(
                    f"CDP stalled ({exc}); recovery {recovery_attempts}/{CDP_MAX_RECOVERY_ATTEMPTS}."
                )
                try:
                    await self.cdp._send(  # noqa: SLF001
                        "Page.handleJavaScriptDialog",
                        {"accept": True},
                    )
                    self._report("Accepted a blocking ShowTimes dialog.")
                except RECOVERABLE_CDP_ERRORS:
                    pass

                try:
                    await self.cdp._send("Page.reload", {"ignoreCache": True})  # noqa: SLF001
                    self._report("Reloaded the ShowTimes page after a CDP stall.")
                except RECOVERABLE_CDP_ERRORS as reload_exc:
                    self._report(f"Page reload failed ({reload_exc}); reconnecting to Chrome.")
                    try:
                        await self.cdp.close()
                        target = await self.cdp.connect(
                            cdp_url=cdp_url,
                            page_url_substring=page_filter,
                        )
                        self._report(f"Reattached tab: {target.url or target.title}")
                        try:
                            await self.cdp._send("Page.enable", {})  # noqa: SLF001
                        except RECOVERABLE_CDP_ERRORS:
                            pass
                    except RECOVERABLE_CDP_ERRORS as reconnect_exc:
                        self._report(f"CDP reconnect failed: {reconnect_exc}")

                self._last_state = ""
                self._ticket_quantity_done = False
                self._last_seat_progress = ""
                self._auth_gate_reported = False
                self._ticket_rows_missing_reported = False
                await asyncio.sleep(CDP_RECOVERY_DELAY_SECONDS)
        return False


__all__ = ["ShowtimesTakeoverFlow", "SHOWTIMES_TICKETING_URL", "read_showtime_options"]
