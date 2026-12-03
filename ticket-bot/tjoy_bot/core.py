"""Small, bounded KINEZO browser helper. All purchases remain in the real UI."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import math
import unicodedata
from urllib.parse import urlparse

HOME = "https://tjoy.jp/shinjuku_wald9"
LOGIN = HOME + "/login"
RELEASE = "2026-09-16T00:00:00+09:00"
DATE = "2026-09-18"
TITLE = "【最速上映】【DolbyAtmos】超かぐや姫！"
STALL_SECONDS = 10


def normalized(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or ""))


def release_time(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("開賣時間必須包含時區，例如 +09:00")
    return result.astimezone(timezone.utc).timestamp()


def valid_title(value):
    return normalized(value) == normalized(TITLE)


def valid_summary(title, info):
    text = normalized(info)
    return (valid_title(title) and bool(re.search(r"09/18\([^)]*\)00:00[～~]", text))
            and bool(re.search(r"新宿バルト9\s*シアター6(?!\d)", unicodedata.normalize("NFKC", info or ""))))


def is_schedule(url):
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.netloc == "tjoy.jp" and parsed.path.rstrip("/") == "/shinjuku_wald9"


def page_kind(data):
    parsed = urlparse(data["url"])
    text = data.get("text", "")
    # A normal homepage contains a waiting-room NEWS link; that is not a queue.
    if "queue-it" in parsed.netloc or (not data.get("has_schedule") and any(
        token in text for token in ("順番が来る", "順番がくる", "待ち時間", "仮想待合室", "You are now in line")
    )):
        return "queue"
    if parsed.netloc != "tjoy.jp" or parsed.scheme != "https":
        return "manual"
    if data.get("challenge"):
        return "manual"
    if "KINEZOアカウントでログインするとご利用いただけます" in text:
        return "login"
    if parsed.path == "/shinjuku_wald9/reservation/choice_seat":
        return "seats"
    if is_schedule(data["url"]) and data.get("has_schedule"):
        return "schedule"
    if "/login" in parsed.path or data.get("password"):
        return "login"
    return "manual"


def choose_seat(seats):
    """Pick one ordinary available seat; exclude sold, grouped and surcharge seats."""
    eligible = []
    for seat in seats:
        classes = set(seat.get("classes", "").split())
        if ("seat-select" not in classes or classes & {"sold-out", "active", "actived"}
                or seat.get("type") != "1" or seat.get("group") != "null"
                or seat.get("charge") != "0" or not re.fullmatch(r"[A-Z]+-\d+", seat.get("id", ""))):
            continue
        try:
            coords = [float(x) for x in seat["coords"].split(",")]
            if len(coords) != 4 or not all(math.isfinite(c) for c in coords):
                continue
            eligible.append((seat, (coords[0] + coords[2]) / 2, (coords[1] + coords[3]) / 2))
        except (ValueError, KeyError, AttributeError, TypeError):
            continue
    if not eligible:
        return None
    cx = (min(s[1] for s in eligible) + max(s[1] for s in eligible)) / 2
    cy = (min(s[2] for s in eligible) + max(s[2] for s in eligible)) / 2
    return min(eligible, key=lambda s: (s[1] - cx) ** 2 + (s[2] - cy) ** 2)[0]["id"]


SNAPSHOT_JS = """() => ({
 url: location.href, text: document.body.innerText.slice(0,7000),
 has_schedule: !!document.querySelector('#film .calendar-item'),
 password: !!document.querySelector('input[type=password]'),
 challenge: [...document.querySelectorAll('iframe')].some(e => /captcha|challenge/i.test(e.src) && e.getBoundingClientRect().height > 0),
 title: document.querySelector('.movie-ttl')?.innerText || '',
 info: document.querySelector('.movie-info')?.innerText || '',
 selected: [...document.querySelectorAll('.js-ticket-choose-list .js-ticket')].map(e=>e.getAttribute('seat-id')),
 seats: [...document.querySelectorAll('map area')].map(e=>({id:e.id, classes:e.className,
 type:e.getAttribute('type-seat'), group:e.getAttribute('seat-group'), charge:e.getAttribute('add-change'),
 coords:e.getAttribute('data-coords') || e.getAttribute('coords')}))
})"""


@dataclass
class Job:
    number: int
    page: object
    status: str = "已開啟，請先登入"
    stopped: bool = False
    next_refresh: float = 0
    needs_refresh: bool = False
    failures: int = 0
    refresh_url: str | None = None
    seat: str | None = None
    claimed: bool = False
    submit_started: bool = False
    order_id: str | None = None


class Runner:
    def matches_summary(self, title, info):
        return valid_summary(title, info)

    def __init__(self, notify=lambda *args: None):
        self.jobs = []
        self.running = False
        self.winner = None
        self.lock = asyncio.Lock()
        self.task = None
        self.notify = notify
        self.release = release_time(RELEASE)
        self.interval = 1.0

    def status(self, job, message):
        if job.status != message:
            job.status = message
            self.notify(job.number, message)

    async def stop(self):
        self.running = False
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        for job in self.jobs:
            if not job.stopped:
                self.status(job, "已停止自動操作；瀏覽器保留")

    async def start(self, release=RELEASE, interval=1):
        if self.running:
            raise ValueError("已在執行中")
        if self.winner is not None:
            raise ValueError("已有視窗進入選位／人工接手，請先完成該視窗，避免重複訂票")
        if not self.jobs or all(job.page.is_closed() for job in self.jobs):
            raise ValueError("請先開啟視窗")
        timestamp = release_time(release)
        if not 1 <= float(interval) <= 60:
            raise ValueError("重試間隔限 1～60 秒")
        self.release = timestamp
        self.interval = float(interval)
        for job in self.jobs:
            job.stopped = False
            job.needs_refresh = True
            job.next_refresh = 0
            job.failures = 0
        self.running = True
        self.task = asyncio.create_task(self.run())

    async def run(self):
        try:
            while self.running:
                await asyncio.gather(*(self.tick(job) for job in self.jobs if not job.stopped))
                if all(job.stopped for job in self.jobs):
                    break
                await asyncio.sleep(0.4)
        finally:
            self.running = False

    async def handoff(self, job, message):
        job.stopped = True
        self.status(job, message)
        self.notify(job.number, "alert")

    async def tick(self, job):
        try:
            await asyncio.wait_for(self.tick_once(job), timeout=STALL_SECONDS)
        except TimeoutError:
            await self.recover_stall(job)

    async def recover_stall(self, job):
        # Only a previously verified read-only page may be reloaded. Never
        # reload a queue, selected seat, checkout or ambiguous submission.
        if (self.winner is not None or not job.refresh_url
                or job.page.url != job.refresh_url or job.page.is_closed()):
            await self.handoff(job, "超過 10 秒未恢復；目前頁面需確認，保留供手動檢查")
            return
        self.status(job, "載入超過 10 秒，重新載入查票頁")
        try:
            await asyncio.wait_for(
                job.page.reload(wait_until="domcontentloaded", timeout=10000),
                timeout=STALL_SECONDS,
            )
            job.needs_refresh = False
            job.next_refresh = datetime.now(timezone.utc).timestamp() + self.interval
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.handoff(job, "重新載入後仍超過 10 秒或連線失敗，請檢查網路／Chrome")

    async def tick_once(self, job):
        try:
            if self.winner is not None and self.winner != job.number:
                job.stopped = True
                self.status(job, f"視窗 {self.winner} 已接手；此視窗停止")
                return
            if job.failures and datetime.now(timezone.utc).timestamp() < job.next_refresh:
                return
            if job.page.is_closed():
                job.stopped = True
                self.status(job, "視窗已關閉")
                return
            data = await job.page.evaluate(SNAPSHOT_JS)
            kind = page_kind(data)
            job.refresh_url = data['url'] if (
                kind == 'schedule' or (kind == 'seats' and not data['selected']
                                       and self.matches_summary(data['title'], data['info']))
            ) else None
            if kind == "queue":
                self.status(job, "官方候位中，保留 Cookie、不重新整理；到號後繼續")
                return
            if kind == "login":
                self.status(job, "請在此視窗手動登入；完成後按官網上映スケジュール")
                return
            if kind == "manual":
                await self.handoff(job, "請檢查此視窗：驗證、券種、付款或未知頁面，已停止操作")
                return
            now = datetime.now(timezone.utc).timestamp()
            if kind == "seats":
                if not self.matches_summary(data["title"], data["info"]):
                    await self.handoff(job, "場次不符：未操作座位，請確認 9/18 00:00／シアター6")
                    return
                await self.take_seat(job, data)
                return
            if now < job.next_refresh:
                return
            if job.needs_refresh:
                self.status(job, "更新場次")
                await job.page.reload(wait_until="domcontentloaded", timeout=20000)
                job.needs_refresh = False
                job.next_refresh = 0
                return
            await self.find_show(job)
            job.failures = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Never repeat a possibly submitted seat operation.
            if self.winner == job.number:
                await self.handoff(job, f"選位結果待確認，已保留頁面，請手動檢查（{type(exc).__name__}）")
            else:
                job.failures += 1
                if job.failures >= 3:
                    await self.handoff(job, "連續讀取失敗，已保留頁面，請檢查後重新開始")
                else:
                    job.next_refresh = datetime.now(timezone.utc).timestamp() + min(60, 5 * 2 ** job.failures)
                    self.status(job, f"連線稍慢，等候後再讀取（{type(exc).__name__}）")
                    await asyncio.sleep(1)

    async def find_show(self, job):
        date = job.page.locator(f'#film a.calendar-item[data-date="{DATE}"]')
        if await date.count() != 1:
            self.retry(job, "9/18 日期尚未出現，繼續更新場次")
            return
        if "calendar-active" not in (await date.get_attribute("class") or ""):
            await date.click(timeout=3000)
            # Calendar updates its highlight before replacing the AJAX film list.
            await asyncio.sleep(1.2)
        candidates = job.page.locator('#film .js-card-click')
        headers = []
        for index in range(await candidates.count()):
            candidate = candidates.nth(index)
            if valid_title(await candidate.locator('.js-title-film').inner_text()):
                headers.append(candidate)
        if len(headers) != 1:
            self.retry(job, "尚未找到唯一的最速 Dolby Atmos 場次")
            return
        header = headers[0]
        actual = await header.locator('.js-title-film').inner_text()
        if not valid_title(actual):
            await self.handoff(job, "片名不符，已停止")
            return
        target = await header.get_attribute('data-target')
        if not target or not re.fullmatch(r"#tab-film-\d+", target):
            await self.handoff(job, "場次版型變更，已停止")
            return
        body = job.page.locator(target)
        if not await body.is_visible():
            await header.click(timeout=3000)
        boxes = body.locator('.schedule-box')
        matches = []
        for index in range(await boxes.count()):
            box = boxes.nth(index)
            time = normalized(await box.locator('.schedule-time').inner_text())
            theater = normalized(await box.locator('.theater-name').first.inner_text())
            if time.startswith('00:00') and theater == 'シアター6':
                matches.append(box)
        if len(matches) != 1:
            self.retry(job, "未找到唯一 00:00／シアター6 場次")
            return
        box = matches[0]
        control = box.locator('.schedule-status')
        if 'disable' in (await box.get_attribute('class') or '').split() or normalized(await control.inner_text()) != '予約/購入':
            self.retry(job, "尚未開賣或目前無可購買入口")
            return
        # Validate the real rendered link including date/cinema/screen; never invent IDs.
        onclick = await control.get_attribute('onclick') or ''
        match = re.fullmatch(r"\s*location\.href\s*=\s*['\"](/shinjuku_wald9/reservation/index/\d+/C\d+/6/2026-09-18\?type=film)['\"]\s*;?\s*", onclick)
        if not match:
            await self.handoff(job, "購票連結格式或場次代碼變更，請手動確認")
            return
        if self.winner is not None or not self.running:
            return
        self.status(job, "進入指定場次")
        surface = box.locator('.schedule-box-body')
        async with job.page.expect_navigation(wait_until='domcontentloaded', timeout=20000):
            if await surface.count() == 1 and (await surface.get_attribute('onclick') or '') == onclick:
                await surface.dispatch_event('click')
            else:
                await control.dispatch_event('click')

    def retry(self, job, message):
        self.status(job, message)
        job.needs_refresh = True
        job.next_refresh = datetime.now(timezone.utc).timestamp() + self.interval

    async def take_seat(self, job, data):
        if data['selected']:
            async with self.lock:
                if self.winner is None:
                    self.winner = job.number
                    self.notify(job.number, "claim")
            await self.handoff(job, "已有已選座位，保留供你完成，其他視窗停止")
            return
        seat = choose_seat(data['seats'])
        if not seat:
            self.status(job, "目前沒有可選一般單人座位，定期重新確認")
            now = datetime.now(timezone.utc).timestamp()
            if now >= job.next_refresh:
                job.next_refresh = now + self.interval
                await job.page.reload(wait_until='domcontentloaded', timeout=20000)
            return
        async with self.lock:
            if self.winner is not None or not self.running:
                return
            self.winner = job.number  # Sticky BEFORE click: ambiguous failures never duplicate.
            self.notify(job.number, "claim")
            area = job.page.locator(f'map area[id="{seat}"].seat-select:not(.sold-out):not(.active)')
            if await area.count() != 1:
                await self.handoff(job, "座位狀態變更，請手動確認")
                return
            self.status(job, f"選取 {seat}（1 張）")
            # Normal DOM click event invokes the site's own handler, without calling booking APIs.
            await area.dispatch_event('click')
            await job.page.wait_for_function("seat => document.body.innerText.includes('KINEZOアカウントでログインするとご利用いただけます') || [...document.querySelectorAll('.js-ticket-choose-list .js-ticket')].map(e=>e.getAttribute('seat-id')).join(',') === seat", arg=seat, timeout=3000)
            fresh = await job.page.evaluate(SNAPSHOT_JS)
            if page_kind(fresh) == 'login':
                await self.handoff(job, "官網要求先登入：尚未選位成功。請在此視窗登入後再接手")
                return
            if fresh['selected'] != [seat] or not self.matches_summary(fresh['title'], fresh['info']):
                await self.handoff(job, "選位／場次驗證未通過，請手動確認")
                return
            button = job.page.locator('#seatChoice')
            if 'btn-disabled' in (await button.get_attribute('class') or '') or not await button.is_enabled():
                await self.handoff(job, "下一步未開放，請手動確認座位")
                return
            await button.click(timeout=5000)
            await job.page.wait_for_url(lambda u: urlparse(str(u)).path != '/shinjuku_wald9/reservation/choice_seat', timeout=15000)
            await job.page.bring_to_front()
            await self.handoff(job, f"已選 {seat} 並進入下一頁，請完成券種、登入及付款；尚未購票完成")
