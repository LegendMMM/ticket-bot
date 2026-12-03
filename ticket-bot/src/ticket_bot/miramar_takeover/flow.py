"""Single-target Miramar workflow with a reviewed confirmation transition."""
from __future__ import annotations

import asyncio
from datetime import datetime
import re
import threading
from typing import Callable
from urllib.parse import urlsplit

from ticket_bot.browser.cdp_takeover import CDPError, CDPTakeoverEngine, _http_get_json
from . import dom
from .coordination import SeatCoordinator
from .engine import MiramarCDPEngine, MiramarNavigationPending
from .models import (CDP_URL, TAIPEI, MiramarConfig, canonical_ticket_url, official_url,
                     parse_sale_time, showtime_matches, ticket_identity)
from .seats import plan_seats


def _validated_cdp_url(cdp_url: str) -> tuple[str, int]:
    try:
        if not isinstance(cdp_url, str):
            raise ValueError
        endpoint = urlsplit(cdp_url)
        port = endpoint.port
        if (endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost"}
                or endpoint.username is not None or endpoint.password is not None
                or endpoint.path not in {"", "/"} or endpoint.query or endpoint.fragment
                or port is None or not (port == 9444 or 19444 <= port <= 19543)):
            raise ValueError
    except ValueError as exc:
        raise ValueError("只接受本機美麗華專用 Chrome 9444 或 19444–19543 連線。") from exc
    return f"http://127.0.0.1:{port}", port


def select_target(tabs: list[dict], cdp_url: str = CDP_URL) -> str:
    _, port = _validated_cdp_url(cdp_url)
    if not isinstance(tabs, list):
        raise ValueError("Chrome 分頁清單格式不完整。")
    matches = [t for t in tabs if isinstance(t, dict) and t.get("type") == "page"
               and official_url(str(t.get("url", "")))]
    if len(matches) != 1:
        raise ValueError("請在美麗華專用 Chrome 保留恰好一個美麗華分頁。")
    target = matches[0]
    ws = str(target.get("webSocketDebuggerUrl", ""))
    try:
        p = urlsplit(ws)
        valid = (p.scheme == "ws" and p.hostname in {"127.0.0.1", "localhost"}
                 and p.port == port and p.username is None and p.password is None
                 and not p.query and not p.fragment
                 and p.path == "/devtools/page/" + str(target.get("id", "")))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Chrome 偵錯連線不屬於美麗華專用連線。")
    return ws


async def connect_browser(engine: CDPTakeoverEngine, cdp_url: str = CDP_URL):
    endpoint, _ = _validated_cdp_url(cdp_url)
    tabs = await asyncio.to_thread(_http_get_json, endpoint + "/json")
    ws = select_target(tabs) if endpoint == CDP_URL else select_target(tabs, endpoint)
    await engine.connect(ws)


async def inspect_browser(cdp_url: str = CDP_URL) -> dict:
    endpoint, _ = _validated_cdp_url(cdp_url)
    engine = MiramarCDPEngine(command_timeout=5, auto_accept_dialogs=False)
    try:
        if endpoint == CDP_URL:
            await connect_browser(engine)
        else:
            await connect_browser(engine, endpoint)
        snapshot = await engine.evaluate(dom.READ_STATE_JS)
        if not isinstance(snapshot, dict):
            raise ValueError("無法讀取頁面，請確認 Chrome 沒有警告視窗。")
        return snapshot
    finally:
        await engine.close()


def fingerprint(snapshot: dict) -> dict:
    return {k: str(snapshot.get(k, "")).strip() for k in ("movie", "date", "time")}


def discover_target(showtimes: list[dict], config: MiramarConfig) -> str:
    """Resolve exactly one official canonical movie/session from the visible list."""
    today = datetime.now(TAIPEI).date()
    candidates = set()
    for showtime in showtimes:
        if not isinstance(showtime, dict) or not showtime_matches(showtime, config, today):
            continue
        try:
            candidates.add(canonical_ticket_url(showtime.get("url", "")))
        except ValueError:
            continue
    if len(candidates) > 1:
        raise ValueError("片名、日期與時間符合多個不同場次，無法唯一鎖定；請改用指定場次連結。")
    return next(iter(candidates), "")


def payment_matches(page: dict, expected: dict, config: MiramarConfig, amount: int) -> bool:
    """Match visible ECPay order data against this run, without reading card fields."""
    if (page.get("merchant") != "美麗華娛樂股份有限公司"
            or page.get("payment_order_present") is not True
            or type(page.get("payment_amount")) is not int
            or page["payment_amount"] != amount):
        return False
    lines = page.get("payment_items", [])
    if not isinstance(lines, list) or len(lines) != 2 or not all(isinstance(s, str) for s in lines):
        return False
    item = re.fullmatch(r"(.+?)\s+([0-9,]+)\s+新台幣\s*x\s*([0-9]+)", lines[0])
    fee = re.fullmatch(r"BookingFee\s+([0-9,]+)\s+新台幣\s*x\s*([0-9]+)", lines[1])
    if not item or not fee or int(item[3]) != config.ticket_count:
        return False
    title = re.sub(r"^\([^()]+\)", "", item[1]).strip()
    suffix = " " + config.ticket_type
    if not title.endswith(suffix):
        return False
    movie = title[:-len(suffix)].strip()
    full_movie = expected.get("movie", "")
    # Miramar appends an English title; ECPay shows the local title only.
    # Do not accept arbitrary shortened titles (especially sequels or English titles).
    bilingual_match = False
    if full_movie.startswith(movie + " ") and re.search(r"[\u3400-\u9fff]", movie):
        english_title = full_movie[len(movie):].strip()
        bilingual_match = bool(re.match(r"[A-Za-z]", english_title)) and not re.search(r"[\u3400-\u9fff]", english_title)
    if len(movie) < 2 or not (full_movie == movie or bilingual_match):
        return False
    return int(item[2].replace(",", "")) * int(item[3]) + int(fee[1].replace(",", "")) * int(fee[2]) == amount


class MiramarFlow:
    def __init__(self, config: MiramarConfig, on_status: Callable[[dict], None] | None = None,
                 *, engine: CDPTakeoverEngine | None = None, cdp_url: str = CDP_URL,
                 coordinator: SeatCoordinator | None = None, job_id: str = "default"):
        self.config = config
        self.cdp_url, _ = _validated_cdp_url(cdp_url)
        if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 200:
            raise ValueError("請指定有效的美麗華任務 ID。")
        self.coordinator = coordinator
        self.job_id = job_id
        self._claimed_this_run = False
        self._seat_action_started = False
        self.engine = engine or MiramarCDPEngine(command_timeout=5, auto_accept_dialogs=False)
        self.on_status = on_status
        self._stop = threading.Event()
        self.expected: dict = {}
        self.resolved_target_url = config.target_url if config.target_mode == "url" else ""
        self.identity = ticket_identity(self.resolved_target_url) if self.resolved_target_url else {}
        self._last_status: tuple = ()

    def request_stop(self):
        self._stop.set()

    def _report(self, status: str, message: str, details: dict | None = None) -> dict:
        details = dict(details or {})
        if self.resolved_target_url:
            details["target_url"] = self.resolved_target_url
        payload = {"status":status,"message":message,"details":details}
        signature = (status, message)
        if self.on_status and signature != self._last_status:
            self.on_status(payload)
        self._last_status = signature
        return payload

    async def _pause(self, seconds: float):
        deadline = asyncio.get_running_loop().time() + seconds
        while not self._stop.is_set():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(remaining, 0.2))

    async def _action(self, expression: str) -> bool:
        if self._stop.is_set():
            return False
        return await self.engine.evaluate(expression) is True

    async def _read(self) -> dict:
        value = await self.engine.evaluate(dom.READ_STATE_JS)
        if not isinstance(value, dict) or value.get("state") not in {
            "unknown", "wrong_site", "login_required", "confirmation", "loading",
            "needs_attention", "tickets", "unavailable", "seats", "timetable", "payment_redirect", "payment",
        }:
            raise ValueError("頁面資料不完整；請檢查瀏覽器或警告視窗。")
        return value

    def _matches(self, snapshot: dict) -> bool:
        return bool(self.expected) and fingerprint(snapshot) == self.expected

    async def run(self) -> dict:
        try:
            return await self._run()
        except (CDPError, OSError, EOFError, TimeoutError):
            return self._report("needs_attention", "Chrome 連線中斷或回應逾時；已停止，請檢查原分頁。")
        except ValueError as exc:
            return self._report("needs_attention", str(exc))
        finally:
            try:
                await self.engine.close()
            finally:
                # A failed/timed-out click may still have selected or submitted
                # seats. Never free such claims merely because the worker ended.
                if self.coordinator and self._claimed_this_run and not self._seat_action_started:
                    self.coordinator.release(self.job_id)

    async def _run(self) -> dict:
        if self.coordinator and self.coordinator.count_for_job(self.job_id):
            raise ValueError("此任務仍保留上輪座位；請先人工確認原分頁並釋放保留紀錄，再重新開始。")
        sale_time = parse_sale_time(self.config.sale_time)
        if sale_time:
            while datetime.now(TAIPEI) < sale_time and not self._stop.is_set():
                self._report("waiting_sale", "等待設定的台灣開賣時間；尚未操作網頁。")
                await self._pause(min(1.0, (sale_time - datetime.now(TAIPEI)).total_seconds()))
        if self._stop.is_set():
            return self._report("stopped", "已停止。")
        if self.cdp_url == CDP_URL:
            await connect_browser(self.engine)
        else:
            await connect_browser(self.engine, self.cdp_url)
        pending = ""
        pending_deadline = 0.0
        submitted_labels: list[str] = []
        confirmation_summary: list[str] = []
        confirmation_total: int | None = None
        auditorium = ""
        discovery_refreshed = False
        while not self._stop.is_set():
            now = asyncio.get_running_loop().time()
            try:
                page = await self._read()
            except (ValueError, MiramarNavigationPending):
                # Navigation can destroy Runtime.evaluate's execution context.
                # After submit, retry only the read, within the same deadline.
                if pending == "confirmation" and now < pending_deadline:
                    await self._pause(0.5)
                    continue
                raise
            state = page.get("state")
            if self.config.target_mode == "discover" and not self.resolved_target_url:
                # Discovery is deliberately limited to a fresh official list;
                # an existing booking must never become this run's target.
                if state == "loading":
                    await self._pause(0.5)
                    continue
                if state == "login_required":
                    return self._report("login_required", "請先在專用 Chrome 完成登入，再開啟官方場次列表。")
                if state != "timetable":
                    raise ValueError("開賣找場次請從官方場次列表開始；不會接手既有票種、座位或訂單頁。")
                today = datetime.now(TAIPEI).date()
                target_day = datetime.fromisoformat(self.config.show_date).date()
                if not 0 <= (target_day - today).days <= 90:
                    raise ValueError("場次日期已過期或超出未來 90 天，請重新確認設定。")
                if not discovery_refreshed:
                    self._report("waiting_target", "已到開賣時間，正在重新整理官方場次列表。")
                    if not await self._action(dom.reload_script({}, "timetable", {})):
                        raise ValueError("官方場次列表狀態已變動，已停止。")
                    discovery_refreshed = True
                    await self._pause(1)
                    continue
                resolved = discover_target(page.get("showtimes", []), self.config)
                if not resolved:
                    self._report("waiting_target", "等待符合片名、日期與時間的場次開放。")
                    await self._pause(self.config.wait_seconds)
                    if self._stop.is_set():
                        break
                    if not await self._action(dom.reload_script({}, "timetable", {})):
                        raise ValueError("官方場次列表狀態已變動，已停止。")
                    await self._pause(1)
                    continue
                self.resolved_target_url = resolved
                self.identity = ticket_identity(resolved)
                self._report("target_locked", "已唯一鎖定符合設定的場次，正在開啟票種頁。")
                if not await self._action(dom.navigate_script(resolved)):
                    raise ValueError("目標場次連結狀態已變動，已停止。")
                await self._pause(1)
                continue
            if state in {"payment_redirect", "payment"}:
                if pending != "confirmation" or not confirmation_summary:
                    return self._report("needs_attention", "目前在交易結果頁；未驗證為本次訂單，請人工檢查。")
                details = {**self.expected, "summary":confirmation_summary, "seats":list(submitted_labels),
                           "amount":confirmation_total, "cinema":"美麗華影城", "auditorium":auditorium,
                           "format":"IMAX" if "IMAX" in self.config.ticket_type.upper() else "依官網場次"}
                if state == "payment":
                    self.engine.arm_confirmation_dialog(False)
                    if not payment_matches(page, self.expected, self.config, confirmation_total):
                        return self._report("needs_attention", "綠界商品、商店或金額與本次訂票不符；已停止，請人工核對。", details)
                    return self._report("awaiting_payment", "已到綠界付款頁並核對商品與金額；請回原分頁付款，尚未扣款。", details)
                if now >= pending_deadline:
                    return self._report("needs_attention", "已送出確認，但尚未進入綠界付款頁；不會重複送出，請檢查原分頁。", details)
                await self._pause(0.5)
                continue
            if state == "confirmation":
                if (not self._matches(page) or pending not in {"seats", "review", "confirmation"} or not submitted_labels
                        or sorted(page.get("confirmed_seats", [])) != sorted(submitted_labels)):
                    return self._report("needs_attention", "目前已在確認頁；未驗證為本次目標，請人工檢查。")
                if not confirmation_summary:
                    initial_total = page.get("total")
                    if type(initial_total) is not int or initial_total <= 0 or not page.get("summary"):
                        if now < pending_deadline:
                            self._report("checking_confirmation", "確認頁總價尚未完整，正在等待資料；尚未送出。")
                            await self._pause(0.5)
                            continue
                        return self._report("needs_attention", "確認頁總價未能讀取；尚未送出，請檢查總價顯示。",
                                            {**self.expected, "seats":list(submitted_labels)})
                    confirmation_summary = list(page.get("summary", []))
                    confirmation_total = initial_total
                if type(confirmation_total) is not int or confirmation_total <= 0:
                    return self._report("needs_attention", "確認頁總價未能讀取；尚未送出，請檢查總價顯示。",
                                        {**self.expected, "summary":confirmation_summary, "seats":list(submitted_labels)})
                if (not confirmation_summary or page.get("summary") != confirmation_summary
                        or page.get("total") != confirmation_total):
                    raise ValueError("確認頁品項或金額已變動，已停止。")
                if pending == "confirmation":
                    if now >= pending_deadline:
                        raise ValueError("確認已送出但尚未轉址；不會重複送出，請檢查原分頁。")
                    await self._pause(0.5)
                    continue
                pending = "review"
                details = {**self.expected, "summary":confirmation_summary, "seats":list(submitted_labels), "amount":confirmation_total}
                if not page.get("contact_ready"):
                    self._report("awaiting_confirmation", "請補齊官網姓名與手機；程式會核對訂單、自動勾選條款並前往付款。", details)
                    await self._pause(0.5)
                    continue
                self._report("submitting_confirmation", "正在核對並勾選訂票條款、送出一次確認及等候付款轉址；尚未付款。", details)
                if self._stop.is_set():
                    return self._report("stopped", "已停止；尚未送出訂票確認。", details)
                self.engine.arm_confirmation_dialog(True)
                try:
                    submitted = await self.engine.evaluate(dom.submit_confirmation_script(self.expected, submitted_labels, confirmation_summary, confirmation_total))
                except MiramarNavigationPending:
                    submitted = None
                except (CDPError, OSError, EOFError, TimeoutError):
                    return self._report("needs_attention", "送出確認時連線中斷或提示未處理；結果不確定，不會重複送出，請檢查原分頁。", details)
                if submitted is False:
                    self.engine.arm_confirmation_dialog(False)
                    raise ValueError("確認頁條款、聯絡欄位或訂票內容已變動，未送出。")
                if submitted is not True:
                    self._report("submitting_confirmation", "確認送出結果尚待核對，正在等待付款轉址；不會重複提交。", details)
                pending, pending_deadline = "confirmation", now + 45
                await self._pause(0.5)
                continue
            if state == "login_required":
                return self._report("login_required", "請先在專用 Chrome 完成會員登入與驗證，再開始接手。")
            if state in {"wrong_site", "needs_attention", "unknown"}:
                if pending == "confirmation" and state in {"wrong_site", "unknown"}:
                    # Redirects can expose an intermediate document before the
                    # payment form. Only read while waiting; never resubmit or
                    # accept that intermediate page as a successful handoff.
                    if now < pending_deadline:
                        await self._pause(0.5)
                        continue
                    return self._report("needs_attention", "付款轉址後仍未辨識到可核對的付款頁；不會重複送出，請檢查原分頁。")
                return self._report("needs_attention", "頁面不符或需要人工處理；已停止，請查看 Chrome。")
            if state == "loading":
                if pending and now >= pending_deadline:
                    return self._report("needs_attention", "送出後頁面仍在載入；已停止以避免重複提交。")
                await self._pause(0.5)
                continue
            if state in {"tickets", "seats"} and self.expected and not self._matches(page):
                return self._report("needs_attention", "片名、日期或場次已改變；已停止，未接手其他場次。")
            if pending:
                if pending == "tickets" and state == "seats":
                    pending = ""
                elif now >= pending_deadline:
                    return self._report("needs_attention", "下一步未確認完成；已停止，請檢查原分頁，避免重複提交。")
                else:
                    await self._pause(0.5)
                    continue
            if state == "timetable":
                if self.expected:
                    return self._report("needs_attention", "訂票流程已返回場次列表，可能逾時；請人工重新確認。")
                urls = set()
                for item in page.get("showtimes", []):
                    try:
                        urls.add(canonical_ticket_url(item.get("url", "")))
                    except (ValueError, AttributeError):
                        continue
                if self.resolved_target_url in urls:
                    if not await self._action(dom.navigate_script(self.resolved_target_url)):
                        return self._report("needs_attention", "目標連結狀態已變動，請重新讀取場次。")
                    await self._pause(1)
                else:
                    self._report("waiting_target", "等待指定場次出現在列表；不會改選其他場次。")
                    await self._pause(self.config.wait_seconds)
                    await self._action(dom.reload_script({}, "timetable", self.identity))
                continue
            if state == "unavailable":
                if ticket_identity(page.get("url", "")) != self.identity:
                    raise ValueError("目前票種頁不是設定的目標場次。")
                await self._wait_for_tickets(page)
                continue
            if state == "tickets":
                if ticket_identity(page.get("url", "")) != self.identity:
                    return self._report("needs_attention", "目前票種頁不是設定的目標場次；請開啟正確場次。")
                if self.config.target_mode == "discover" and not showtime_matches(page, self.config, datetime.now(TAIPEI).date()):
                    raise ValueError("票種頁片名、日期或時間不符合預先設定，已停止。")
                self.expected = fingerprint(page)
                if not all(self.expected.values()):
                    raise ValueError("場次資訊不完整。")
                rows = [t for t in page.get("tickets", []) if t.get("name") == self.config.ticket_type]
                if not rows:
                    await self._wait_for_tickets(page)
                    continue
                if len(rows) != 1:
                    raise ValueError("找不到唯一相符票種，請重新讀取並選擇完整票種名稱。")
                row = rows[0]
                if row.get("seats_per_ticket", 1) != 1:
                    raise ValueError("此票種停用或為特殊套票，需要人工處理。")
                if row.get("disabled") or self.config.ticket_count not in row.get("options", []):
                    await self._wait_for_tickets(page)
                    continue
                if page.get("concessions_selected") or any(t.get("value", 0) > 0 and t is not row for t in page.get("tickets", [])):
                    raise ValueError("頁面已有其他票種或餐點，請先手動清空再開始。")
                self._report("selecting_tickets", "核對目標並設定票數。", self.expected)
                if not await self._action(dom.set_ticket_script(self.expected, row["select_id"], self.config.ticket_count, self.identity)):
                    raise ValueError("票數設定未成功，請檢查頁面。")
                verified = await self._read()
                chosen = [t for t in verified.get("tickets", []) if t.get("select_id") == row["select_id"]]
                if not self._matches(verified) or len(chosen) != 1 or chosen[0].get("value") != self.config.ticket_count:
                    raise ValueError("票數讀回不符，已停止。")
                if not await self._action(dom.next_script(self.expected, "tickets", self.config.ticket_count, [], self.identity, row["select_id"])):
                    raise ValueError("無法確認票種下一步，已停止。")
                pending, pending_deadline = "tickets", now + 20
                await self._pause(0.5)
                continue
            if state == "seats":
                if not self.expected:
                    raise ValueError("請從原場次票種頁開始，以便驗證場次 ID。")
                if page.get("ticket_count") != self.config.ticket_count:
                    raise ValueError("選位頁票數與設定不同，已停止。")
                auditorium = str(page.get("auditorium", ""))
                seats = page.get("seats", [])
                selected = [s["key"] for s in seats if s.get("selected")]
                if selected and self.coordinator:
                    # Manual selections have already changed the page. Keep any
                    # resulting claim, even when this run has never clicked.
                    self._seat_action_started = True
                    if not self._claim_seats(selected):
                        self._report("waiting_seats", "目前手選座位已由其他任務保留；請調整手選座位，尚未送出。")
                        await self._pause(self.config.wait_seconds)
                        continue
                if self.config.seat_mode == "manual":
                    if len(selected) != self.config.ticket_count:
                        if len(selected) > self.config.ticket_count:
                            raise ValueError("手動選位張數過多，已停止。")
                        self._report("waiting_manual_seats", "請在 Chrome 選滿指定座位，之後會接續到確認頁。")
                        await self._pause(0.5)
                        continue
                    plan = selected
                else:
                    if selected:
                        raise ValueError("已有手動選取座位，請清空或使用手動選位模式。")
                    blocked = self.coordinator.claimed_by_others(self.identity, self.job_id) if self.coordinator else set()
                    planning_seats = [dict(seat, available=False) if seat["key"] in blocked else seat for seat in seats]
                    plan = plan_seats(planning_seats, self.config.ticket_count, mode="anchor" if self.config.anchor else self.config.seat_mode,
                                      anchor=self.config.anchor, allow_split=self.config.allow_split)
                    if not plan:
                        self._report("waiting_seats", "目前沒有符合條件的座位；等待更新座位圖。")
                        await self._pause(self.config.wait_seconds)
                        if not await self._action(dom.reload_script(self.expected, "seats", self.identity)):
                            raise ValueError("座位頁狀態改變，已停止。")
                        await self._pause(1)
                        continue
                    if not self._claim_seats(plan):
                        self._report("waiting_seats", "規劃的座位已由其他任務保留；等待下一輪重新選位，尚未點選。")
                        await self._pause(self.config.wait_seconds)
                        continue
                    self._report("selecting_seats", "正在選擇座位；送出前會核對完整座位組。")
                    for key in plan:
                        if self._stop.is_set():
                            return self._report("stopped", "已停止選位；請檢查原分頁中已選取的座位。")
                        self._seat_action_started = True
                        if not await self._action(dom.click_seat_script(self.expected, key)):
                            raise ValueError("座位選取失敗或已被選走；已停止，請檢查已選座位。")
                checked = await self._read()
                actual = sorted(s["key"] for s in checked.get("seats", []) if s.get("selected"))
                if checked.get("state") != "seats" or not self._matches(checked) or actual != sorted(plan):
                    raise ValueError("選位結果讀回不符，未送出下一步。")
                if not await self._action(dom.next_script(self.expected, "seats", self.config.ticket_count, plan, self.identity)):
                    raise ValueError("選位下一步未執行，已停止。")
                submitted_labels = [s["label"].upper() for s in checked.get("seats", []) if s.get("selected")]
                pending, pending_deadline = "seats", now + 20
                await self._pause(0.5)
                continue
        return self._report("stopped", "已停止接手；保留原分頁供你檢查，尚未付款。")

    def _claim_seats(self, keys: list[str]) -> bool:
        if self.coordinator is None:
            return True
        if not self.coordinator.claim(self.job_id, self.identity, keys):
            return False
        self._claimed_this_run = True
        return True

    async def _wait_for_tickets(self, page: dict):
        if page.get("concessions_selected") or any(t.get("value", 0) > 0 for t in page.get("tickets", [])):
            raise ValueError("頁面已有票種或餐點，不能重新整理；請先人工確認。")
        self._report("waiting_tickets", f"等待「{self.config.ticket_type}」開放指定張數；定時更新原場次，不改選其他票種。")
        await self._pause(self.config.wait_seconds)
        if self._stop.is_set():
            return
        if not await self._action(dom.reload_script({}, "tickets", self.identity)):
            raise ValueError("票種頁狀態改變，已停止更新。")
        await self._pause(1)
