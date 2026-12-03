"""Single-worker visible-browser workflow. CAPTCHA and final booking are human steps.

Only first-page selectors have been checked against the live 2026-09-21 website.
Result-page support is deliberately conservative and covered with local fixtures.
No hidden booking API, CAPTCHA solver, payment action, or passenger-data persistence.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit

from .core import HOME, BookingConfig, calendar_label, choose_train, now_taipei, parse_train, query_time

ROOT = Path(__file__).resolve().parent


class NeedsAttention(Exception):
    pass


class Cancelled(Exception):
    pass


class TimeLimit(Exception):
    pass


def chrome_executable():
    paths = [
        Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Google/Chrome/Application/chrome.exe',
        Path(os.environ.get('PROGRAMFILES(X86)', 'C:/Program Files (x86)')) / 'Google/Chrome/Application/chrome.exe',
        Path(os.environ.get('LOCALAPPDATA', 'C:/')) / 'Google/Chrome/Application/chrome.exe',
        Path(os.environ.get('PROGRAMFILES(X86)', 'C:/Program Files (x86)')) / 'Microsoft/Edge/Application/msedge.exe',
        Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Microsoft/Edge/Application/msedge.exe',
    ]
    for path in paths:
        if path.is_file():
            return str(path)
    found = shutil.which('google-chrome') or shutil.which('chromium')
    if found:
        return found
    raise NeedsAttention('找不到 Chrome 或 Edge，請安裝瀏覽器後再開始')


def official_url(url):
    parsed = urlsplit(url)
    return parsed.scheme == 'https' and parsed.hostname == 'irs.thsrc.com.tw' and parsed.path.startswith('/IMINT/')


class OfficialPage:
    def __init__(self, page, check=lambda: None):
        self.page = page
        self.check = check
        self.expected = None
        self.date_calendar = None

    def act(self, locator, method, *args, **kwargs):
        self.guard()
        return getattr(locator, method)(*args, **kwargs)

    def guard(self):
        self.check()
        if not official_url(self.page.url):
            raise NeedsAttention('瀏覽器已離開高鐵訂票網站，請回到官方訂票頁後繼續')

    def visible(self, selector):
        return self.page.locator(selector).first.is_visible()

    def kind(self):
        self.guard()
        # Passenger / confirmation pages always win over generic radio selectors.
        if self.visible('#BookingS3Form') or self.visible('input[name*="idNumber"], input[name*="customerId"]'):
            return 'handoff'
        if self.visible('#BookingS2Form'):
            return 'results'
        if self.visible('#BookingS1Form'):
            return 'search'
        return 'unknown'

    def prepare(self, config: BookingConfig, attempt=0):
        self.guard()
        if self.visible('#cookieAccpetBtn'):
            self.act(self.page.locator('#cookieAccpetBtn'), 'click')
        if self.kind() != 'search':
            raise NeedsAttention('目前不是訂票查詢首頁，請檢查官方瀏覽器')
        p = self.page
        self.act(p.locator('#BookingS1Form_tripCon_typesoftrip'), 'select_option', '0')
        self.act(p.locator('#BookingS1Form_trainCon_trainRadioGroup'), 'select_option', '0' if config.cabin == 'standard' else '1')
        self.act(p.locator('#BookingS1Form_selectStartStation'), 'select_option', label=config.origin)
        self.act(p.locator('#BookingS1Form_selectDestinationStation'), 'select_option', label=config.destination)
        for row, amount in enumerate((config.adults, config.children, 0, 0, 0)):
            self.act(p.locator(f'select[name="ticketPanel:rows:{row}:ticketAmount"]'), 'select_option', label=str(amount))
        seat = p.locator('#BookingS1Form_seatCon_seatRadioGroup')
        if seat.is_enabled():
            self.act(seat, 'select_option', {'none': '0', 'window': '1', 'aisle': '2'}[config.seat])
        elif config.seat != 'none':
            raise NeedsAttention('官網目前不提供此座位偏好；請選擇無座位偏好後重試')
        # Use the public date picker, never mutate hidden fields or bypass disabled dates.
        self.act(p.locator('#toTimeInputField + input[readonly]'), 'click')
        day = p.locator(f'.flatpickr-calendar.open .flatpickr-day[aria-label="{calendar_label(config.date)}"]:not(.hidden):not(.flatpickr-disabled)')
        # Two months are currently shown. Handle other viewport/month layouts too.
        from .core import MONTHS
        year, month, _ = map(int, config.date.split('-'))
        target_month = year * 12 + month
        for _ in range(12):
            if day.count() == 1 and day.is_visible():
                break
            months = p.locator('.flatpickr-calendar.open .flatpickr-month')
            shown = []
            for i in range(months.count()):
                block = months.nth(i)
                title = block.locator('.cur-month').inner_text().strip()
                if title in MONTHS:
                    shown.append(int(block.locator('.cur-year').input_value()) * 12 + MONTHS.index(title) + 1)
            if not shown or min(shown) <= target_month <= max(shown):
                break  # Displayed but disabled means not on sale; never bypass it.
            direction = 'next' if target_month > max(shown) else 'prev'
            arrow = p.locator(f'.flatpickr-calendar.open .flatpickr-{direction}-month:not(.flatpickr-disabled)')
            if arrow.count() != 1 or not arrow.is_visible():
                break
            self.act(arrow, 'click')
        if day.count() != 1 or not day.is_visible():
            raise NeedsAttention('乘車日期尚未開放或月曆不支援此日期；請在官網確認開放訂票公告')
        calendars = p.locator('.flatpickr-calendar')
        for i in range(calendars.count()):
            if calendars.nth(i).is_visible():
                self.date_calendar = calendars.nth(i)
                break
        self.act(day, 'click')
        # The live site leaves the hidden input empty until form serialization.
        # Verify public selected-day markup and the displayed date instead.
        selected = self.selected_date()
        if selected != calendar_label(config.date):
            raise NeedsAttention('官網日期與設定不一致，已停止查詢，請檢查')
        numbers = config.train_numbers.split(',') if config.train_numbers else []
        if numbers:
            self.act(p.locator('input[name="bookingMethod"][value="radio33"]'), 'check')
            self.act(p.locator('input[name="toTrainIDInputField"]'), 'fill', numbers[attempt % len(numbers)])
        else:
            self.act(p.locator('input[name="bookingMethod"][value="radio31"]'), 'check')
            self.act(p.locator('select[name="toTimeTable"]'), 'select_option', label=query_time(config.earliest))
        discount = p.locator('select[name="trainTypeContainer:typesoftrain"]')
        if discount.count() and discount.is_enabled():
            self.act(discount, 'select_option', '0')
        self.act(p.locator('#securityCode'), 'fill', '')
        self.expected = self.form_values()

    def selected_date(self):
        if self.date_calendar is None:
            return None
        days = self.date_calendar.locator('.flatpickr-day.selected:not(.hidden)')
        return days.get_attribute('aria-label') if days.count() == 1 else None

    def form_values(self):
        selectors = ['#BookingS1Form_tripCon_typesoftrip', '#BookingS1Form_trainCon_trainRadioGroup',
                     '#BookingS1Form_selectStartStation', '#BookingS1Form_selectDestinationStation',
                     '#BookingS1Form_seatCon_seatRadioGroup', '#toTimeInputField + input[readonly]',
                     'input[name="bookingMethod"]:checked', 'input[name="toTrainIDInputField"]',
                     'select[name="toTimeTable"]', 'select[name="trainTypeContainer:typesoftrain"]']
        selectors += [f'select[name="ticketPanel:rows:{i}:ticketAmount"]' for i in range(5)]
        return [self.page.locator(selector).input_value() for selector in selectors] + [self.selected_date()]

    def submit_search(self):
        self.guard()
        if self.kind() != 'search':
            return False
        if self.expected is None or self.form_values() != self.expected:
            raise NeedsAttention('官網行程已被修改，與任務設定不一致。請還原原設定或停止後重新建立任務')
        if not self.page.locator('#securityCode').input_value().strip():
            raise NeedsAttention('請先在官方瀏覽器輸入圖片驗證碼，再按「繼續」')
        self.act(self.page.locator('#SubmitButton'), 'click')
        self.page.wait_for_load_state('domcontentloaded')
        return True

    def candidates(self):
        self.guard()
        rows = self.page.locator('#BookingS2Form input[type="radio"]')
        trains = []
        for i in range(rows.count()):
            radio = rows.nth(i)
            # The official layout can change; only select an unambiguous ancestor row.
            row_text = radio.evaluate("""e => {
                let p=e.parentElement;
                for(let n=0; p && n<6; n++,p=p.parentElement) {
                    if(p.tagName==='FORM') break;
                    if(p.querySelectorAll('input[type=radio]').length===1 &&
                       (p.innerText.match(/\\b\\d{2}:\\d{2}\\b/g)||[]).length===2)
                        return p.innerText;
                }
                return '';
            }""")
            if row_text:
                trains.append(parse_train(i, row_text, not radio.is_enabled()))
        return trains

    def select_train(self, train):
        self.guard()
        if self.kind() != 'results':
            raise NeedsAttention('車次頁面已改變，請在官網確認')
        # Re-read to avoid clicking a recycled / changed radio index.
        current = [t for t in self.candidates() if t]
        if train not in current:
            raise NeedsAttention('車次資料已更新，已停止自動選擇')
        radio = self.page.locator('#BookingS2Form input[type="radio"]').nth(train.index)
        self.act(radio, 'check')
        if not radio.is_checked():
            raise NeedsAttention('未能選取車次，請在官網手動確認')
        # Only advance past train selection when an explicitly named button exists.
        # Never use generic Next / Submit selectors on a passenger or checkout page.
        button = self.page.get_by_role('button', name='確認車次', exact=True)
        if button.count() == 1 and button.is_enabled():
            self.act(button, 'click')
            self.page.wait_for_load_state('domcontentloaded')

    def no_seats(self):
        self.guard()
        # Only feedback text, never page-wide "sold out" appearing in help/legends.
        feedback = self.page.locator('.feedbackPanelERROR, .feedbackPanelWARNING, [role="alert"]')
        for i in range(feedback.count()):
            item = feedback.nth(i)
            if item.is_visible() and any(token in item.inner_text() for token in ('無符合', '無可售', '無剩餘', '已售完', '無座位', '查無')):
                return True
        return False

    def restart(self):
        self.guard()
        if self.kind() not in ('search', 'results'):
            raise NeedsAttention('已離開查詢流程，不會自動重開訂位')
        self.page.goto(HOME, wait_until='domcontentloaded')


class BookingRunner:
    def __init__(self, session_factory=None):
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._thread = None
        self._process = None
        self._phase = 'idle'
        self._message = '設定行程後即可開始'
        self._attempts = 0
        self._events = deque(maxlen=100)
        self._config = BookingConfig.defaults()
        self._session_factory = session_factory or self._browser_session
        self._deadline = None

    def _update(self, phase, message):
        with self._lock:
            changed = (phase, message) != (self._phase, self._message)
            self._phase, self._message = phase, message
            if changed:
                self._events.append({'time': now_taipei().strftime('%H:%M:%S'), 'message': message})

    def snapshot(self):
        with self._lock:
            return {'phase': self._phase, 'message': self._message,
                    'running': bool(self._thread and self._thread.is_alive()),
                    'browser_open': bool(self._process and self._process.poll() is None),
                    'attempts': self._attempts, 'events': list(self._events), 'config': self._config.as_dict()}

    def start(self, config):
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RuntimeError('已有執行中的高鐵任務，請先停止')
            if self._process and self._process.poll() is None:
                raise RuntimeError('上次的高鐵專用瀏覽器仍開著，請先完成或關閉該視窗後再建立新任務')
            self._config = config
            self._attempts = 0
            self._events.clear()
            self._stop.clear()
            self._resume.clear()
            self._deadline = None
            self._update('starting', '正在準備高鐵訂票任務')
            self._thread = threading.Thread(target=self._run, name='thsr-booking', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        self._resume.set()
        with self._lock:
            if self._thread and self._thread.is_alive():
                self._update('stopping', '正在停止；官方瀏覽器將保留供你接手')

    def resume(self):
        with self._lock:
            if not self._thread or not self._thread.is_alive() or self._phase not in ('captcha', 'needs_attention'):
                raise RuntimeError('目前沒有等待接手的步驟')
            self._resume.set()

    def _check(self):
        if self._stop.is_set():
            raise Cancelled
        if self._deadline and time.monotonic() >= self._deadline:
            raise TimeLimit

    def _wait(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._check()
            self._stop.wait(min(.2, max(0, end - time.monotonic())))
        self._check()

    def _human(self, phase, message):
        # Clear before publishing the phase so a fast UI click cannot be lost.
        self._resume.clear()
        self._update(phase, message)
        while not self._resume.wait(.2):
            self._check()
        self._check()

    @contextmanager
    def _browser_session(self):
        from playwright.sync_api import sync_playwright
        executable = chrome_executable()
        profile = ROOT / 'state' / 'chrome-profile'
        profile.mkdir(parents=True, exist_ok=True)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        # Browser stays alive after Playwright disconnects, including on Stop / timeout.
        self._process = subprocess.Popen([
            executable, f'--remote-debugging-port={port}', '--remote-debugging-address=127.0.0.1',
            f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check',
            '--new-window', 'about:blank',
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with sync_playwright() as pw:
            browser = None
            for _ in range(75):
                self._check()
                try:
                    browser = pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', timeout=1000)
                    break
                except Exception:
                    if self._process.poll() is not None:
                        raise NeedsAttention('專用瀏覽器無法啟動；請關閉舊的高鐵視窗後重試') from None
                    self._wait(.2)
            if browser is None:
                raise NeedsAttention('無法連線到專用瀏覽器，請關閉該視窗後重試')
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(8000)
            page.set_default_navigation_timeout(20000)
            page.goto(HOME, wait_until='domcontentloaded')
            yield OfficialPage(page, self._check)
            # Do not browser.close(): this could destroy a pending human booking.

    def _workflow(self, page):
        config = self._config
        prepared = False
        while True:
            self._check()
            kind = page.kind()
            if kind == 'handoff':
                self._update('handoff', '已到旅客資料／訂位步驟，請在官方瀏覽器完成資料、確認訂位與付款；目前未確認訂位成功')
                return
            if kind == 'results':
                trains = page.candidates()
                winner = choose_train(trains, config)
                if winner:
                    self._check()
                    page.select_train(winner)
                    self._check()
                    self._update('handoff', f'已選擇 {winner.number} 次 {winner.departure} → {winner.arrival}；請在官網完成訂位及付款，目前尚未取得訂位代號')
                    return
                if not trains and not page.no_seats():
                    self._human('needs_attention', '無法可靠辨識車次頁面；請在官網手動選擇車次，再按繼續。尚未訂位')
                    continue
                if self._attempts >= config.max_attempts:
                    self._update('limit', '已達查詢次數上限，尚未完成訂位')
                    return
                self._update('retrying', f'目前沒有符合條件的可選車次，{config.interval_seconds} 秒後重試；新驗證碼仍需手動輸入')
                self._wait(config.interval_seconds)
                page.restart()
                prepared = False
                continue
            if kind == 'search':
                if self._attempts >= config.max_attempts:
                    self._update('limit', '已達查詢次數上限，尚未完成訂位')
                    return
                if prepared and page.no_seats():
                    self._update('retrying', f'官方回報查無可售車次，{config.interval_seconds} 秒後重試')
                    self._wait(config.interval_seconds)
                    page.restart()
                    prepared = False
                if not prepared:
                    try:
                        page.prepare(config, self._attempts)
                        prepared = True
                    except NeedsAttention as exc:
                        self._human('needs_attention', str(exc))
                        continue
                self._human('captcha', '行程已填好。請在官方瀏覽器輸入驗證碼，再回來按「繼續」；也可自行按官網開始查詢')
                self._check()
                while True:
                    self._check()
                    if page.kind() != 'search':
                        # Count a human-submitted search too, preserving finite retry limits.
                        with self._lock:
                            self._attempts += 1
                        break
                    self._update('searching', '正在查詢官方可售車次')
                    try:
                        # Includes any retry after an invalid CAPTCHA; enforce the interval.
                        last = getattr(self, '_last_search', 0)
                        self._wait(max(0, config.interval_seconds - (time.monotonic() - last)))
                        if page.submit_search():
                            self._last_search = time.monotonic()
                            with self._lock:
                                self._attempts += 1
                        self._wait(.6)
                        break
                    except NeedsAttention as exc:
                        self._human('needs_attention', str(exc))
                continue
            self._human('needs_attention', '官網顯示公告、驗證或未知頁面，請查看專用瀏覽器並手動處理，再按繼續；不會自動重送訂位')

    def _run(self):
        try:
            config = self._config
            if config.scheduled_at:
                self._update('scheduled', f'等待台灣時間 {config.scheduled_at.strftime("%Y-%m-%d %H:%M:%S")} 開始；請保持電腦喚醒')
                while now_taipei() < config.scheduled_at:
                    self._wait(min(.5, (config.scheduled_at - now_taipei()).total_seconds()))
            self._check()
            self._deadline = time.monotonic() + config.max_minutes * 60
            self._last_search = 0
            self._update('starting', '正在開啟高鐵專用瀏覽器')
            with self._session_factory() as page:
                self._workflow(page)
        except Cancelled:
            self._update('stopped', '已停止自動操作，官方瀏覽器保留；請確認是否有手動建立的訂位')
        except TimeLimit:
            self._update('limit', '已達執行時間上限，官方瀏覽器保留；尚未確認訂位成功')
        except NeedsAttention as exc:
            self._update('error', str(exc))
        except Exception as exc:
            # Exception messages can include session URLs / DOM / personal fields.
            self._update('error', f'操作中斷（{type(exc).__name__}）。請檢查官方瀏覽器；不會自動重送訂位，關閉該視窗後可重新開始')
