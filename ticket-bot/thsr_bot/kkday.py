"""Continuously read KKday's public package-train search, never reserve tickets."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit

from .core import now_taipei
from .monitor import MonitorCancelled, MonitorConfig, MonitorError, SeatMonitor, timestamp

BASE = 'https://www.kkday.com/zh-tw/transportation/list_page/taiwan/taipei-to-yunlin'
NOTICE = '僅呈現『尚有車位』的高鐵聯票班次'


def seed_url(day):
    return (BASE + '?ticket_type=one_way&dep_code=TPE&arr_code=YUL&dep_date='
            + day.replace('-', '') + '&adult=1&child=0&senior=0&disabled=0')


@dataclass
class KkdayObservation:
    rows: list
    source_url: str


def parse_results(text, config):
    count = re.search(r'共有\s*(\d+)\s*個搜尋結果', text)
    if not count:
        raise MonitorError('KKday 結果尚未完成或頁面格式改變；不會當作無票')
    total = int(count[1])
    if total > 300 or (total and NOTICE not in text):
        raise MonitorError('KKday 缺少可售班次說明或結果異常')
    pattern = (r'(\d{2}:\d{2})\s+(?:\d+時\s*)?\d+分\s+'
               + re.escape(config.origin) + r'\s+(\d{2}:\d{2})\s+'
               + re.escape(config.destination) + r'\s+THSR\s+(\d{3,4})')
    rows = []
    for departure, arrival, number in re.findall(pattern, text):
        try:
            datetime.strptime(departure, '%H:%M')
            datetime.strptime(arrival, '%H:%M')
        except ValueError:
            raise MonitorError('KKday 班次時間格式異常') from None
        rows.append(dict(train_no=number.zfill(4), departure=departure, arrival=arrival,
                         source_updated=None, stale=False, available=False,
                         verification='unverified', checked_at=None,
                         status='列表候選／尚未點擊查核'))
    if len(rows) != len(re.findall(r'THSR\s+\d{3,4}\b', text)) or (total and not rows):
        raise MonitorError('KKday 班次解析不完整；不會使用部分資料')
    return total, rows


class KkdayClient:
    def __init__(self, *_):
        self.cancelled = lambda: False
        self._pw = self._context = self._page = None
        self._url = None
        self._checks = {}
        self._cursor = 0
        self.progress = lambda *_: None
        self._deadline = None
        self._day = None

    def _verify_row(self, row):
        """Only the first public inventory check; never continue checkout."""
        p = self._page
        self.check()
        self.progress('checking', f"正在點擊查核 {row['train_no']} 次；列表出現不代表有位")
        card = p.locator('.card-wrap:visible').filter(
            has=p.get_by_text('THSR ' + row['train_no'], exact=True))
        result = dict(available=False, checked_at=now_taipei().isoformat())
        if card.count() != 1:
            return {**result, 'verification': 'unverified', 'status': '班次已從列表移除／目前無法確認'}
        if '已售罄' in card.inner_text():
            return {**result, 'verification': 'sold_out', 'status': 'KKday 點擊查核：已售罄'}
        before = p.locator('body').inner_text()
        card.get_by_role('button', name='預訂', exact=True).click()
        until = time.monotonic() + 20
        after = before
        while time.monotonic() < until:
            self.check()
            after = p.locator('body').inner_text(timeout=2000)
            if '登入註冊 KKday' in after:
                self.progress('login_required', '請在機器人專用 Chrome 登入 KKday 一次；登入後會自動繼續逐班查核，目前未確認任何餘位')
                p.bring_to_front()
                while not p.locator('#header-user-photo').is_visible():
                    self.check()
                    time.sleep(.5)
                self._ready()
                return self._verify_row(row)
            if '已售罄，請重新選擇' in after:
                p.get_by_role('button', name='我知道了', exact=True).click()
                return {**result, 'verification': 'sold_out', 'status': 'KKday 點擊查核：已售罄'}
            # Navigation/hash changes can precede the asynchronous stock response.
            # Keep waiting for an explicit outcome instead of notifying immediately.
            time.sleep(.25)
        target_changed = urlsplit(p.url)._replace(fragment='') != urlsplit(self._url)._replace(fragment='')
        if after != before or target_changed:
            return {**result, 'verification': 'review', 'status': '查核出現新畫面／需人工確認，不代表有位'}
        return {**result, 'verification': 'unverified', 'status': '點擊查核未取得明確回應'}

    def check(self):
        if (self.cancelled() or (self._deadline is not None and time.monotonic() >= self._deadline)
                or (self._day is not None and now_taipei().date().isoformat() != self._day)):
            raise MonitorCancelled

    def close(self):
        try:
            if self._context:
                self._context.close()
        finally:
            if self._pw:
                self._pw.stop()
            self._pw = self._context = self._page = None

    def _ready(self, previous_trains=None):
        until = time.monotonic() + 35
        while time.monotonic() < until:
            self.check()
            text = self._page.locator('body').inner_text(timeout=2000)
            trains = set(re.findall(r'THSR\s+(\d+)', text))
            if re.search(r'共有\s*\d+\s*個搜尋結果', text) and (previous_trains is None or trains != previous_trains):
                return text
            if any(x in text.lower() for x in ('verify you are human', 'access denied', '驗證您是人類', '存取遭拒')):
                raise MonitorError('KKday 要求驗證或限制存取，已延長間隔；請查看監控瀏覽器')
            time.sleep(.25)
        raise MonitorError('KKday 查詢逾時或要求驗證，將延長間隔重試')

    def fetch(self, config, day):
        from playwright.sync_api import Error, sync_playwright
        if self._deadline is None:
            self._deadline = time.monotonic() + config.max_minutes * 60
            self._day = day
        self.check()
        try:
            if self._page is None:
                self._pw = sync_playwright().start()
                self._context = self._pw.chromium.launch_persistent_context(
                    str(Path(__file__).parent / 'state' / 'kkday-browser'),
                    channel='chrome', headless=False,
                    locale='zh-TW', timezone_id='Asia/Taipei',
                )
                self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
                self._page.set_default_timeout(10000)
            p = self._page
            # A fresh navigation clears pagination and filters before every poll.
            p.goto(self._url or seed_url(day), wait_until='domcontentloaded', timeout=30000)
            text = self._ready()
            if self._url is None:
                changed = False
                for placeholder, station in [('出發地', config.origin), ('目的地', config.destination)]:
                    field = p.get_by_placeholder(placeholder, exact=True)
                    if field.input_value() != station:
                        self.check()
                        field.click()
                        p.locator('.location-list-item').filter(has_text=re.compile('^\\s*' + re.escape(station) + '\\s*$')).click()
                        changed = True
                if changed:
                    before = p.url
                    p.get_by_role('button', name='搜尋', exact=True).click()
                    p.wait_for_url(lambda url: str(url) != before, timeout=15000)
                    p.reload(wait_until='domcontentloaded', timeout=30000)
                    text = self._ready()
                self._url = p.url
            query = parse_qs(urlsplit(p.url).query)
            if (query.get('dep_date') != [day.replace('-', '')] or query.get('adult') != ['1']
                    or any(query.get(k) != ['0'] for k in ('child', 'senior', 'disabled'))
                    or p.get_by_placeholder('出發地', exact=True).input_value() != config.origin
                    or p.get_by_placeholder('目的地', exact=True).input_value() != config.destination):
                raise MonitorError('KKday 查詢日期、人數或區間不符，停止採用本次結果')
            total, rows = parse_results(text, config)
            for row in rows:
                row['_page_number'] = 1
            current_page = 1
            for page_number in range(2, (total + 19) // 20 + 1):
                self.check()
                previous_trains = set(re.findall(r'THSR\s+(\d+)', text))
                p.get_by_role('link', name=str(page_number), exact=True).click()
                next_text = self._ready(previous_trains)
                next_total, chunk = parse_results(next_text, config)
                if next_total != total:
                    raise MonitorError('KKday 分頁結果在查詢中變動，下次重新取得')
                rows.extend(chunk)
                for row in chunk:
                    row['_page_number'] = page_number
                current_page = page_number
                text = next_text
            if len(rows) != total or len({r['train_no'] for r in rows}) != total:
                raise MonitorError('KKday 分頁班次不完整或重複，下次重新取得')
            self.check()
            selected = set(config.train_numbers.split(',')) if config.train_numbers else set()
            candidates = [r for r in rows if config.earliest <= r['departure'] <= config.latest
                          and r['departure'] > now_taipei().strftime('%H:%M')
                          and (not selected or r['train_no'] in selected)]
            if candidates:
                start = self._cursor % len(candidates)
                batch = (candidates[start:] + candidates[:start])[:3]
                for index, row in enumerate(batch):
                    self.check()
                    if row['_page_number'] != current_page:
                        previous = set(re.findall(r'THSR\s+(\d+)', p.locator('body').inner_text()))
                        p.get_by_role('link', name=str(row['_page_number']), exact=True).click()
                        self._ready(previous)
                        current_page = row['_page_number']
                    outcome = self._verify_row(row)
                    self._checks[row['train_no']] = outcome
                    if outcome['verification'] != 'sold_out':
                        # Leave unknown forms untouched; return to the search document.
                        p.goto(self._url, wait_until='domcontentloaded', timeout=30000)
                        self._ready()
                        current_page = 1
                    if index + 1 < len(batch):
                        until = time.monotonic() + 2
                        while time.monotonic() < until:
                            self.check()
                            time.sleep(.1)
                self._cursor = (start + len(batch)) % len(candidates)
            for row in rows:
                row.pop('_page_number', None)
                cached = self._checks.get(row['train_no'])
                if cached and now_taipei() - timestamp(cached['checked_at']) < timedelta(minutes=5):
                    row.update(cached)
            return KkdayObservation(rows, self._url)
        except Error:
            if self._page is None:
                self.close()
            raise MonitorError('KKday 瀏覽器查詢失敗或頁面已關閉；請停止後重新開始') from None


class KkdayMonitor(SeatMonitor):
    requires_credentials = False
    wait_before_five = False
    poll_seconds = 30

    def __init__(self, *, client_factory=KkdayClient, clock=now_taipei, notifier=None):
        super().__init__(client_factory=client_factory, clock=clock)
        self._credentials = ('', '')
        self._config = MonitorConfig(destination='雲林', max_minutes=720)
        self._source_url = seed_url(clock().date().isoformat())
        self._cycle_count = 0
        self._notifier = notifier
        self._sent_notifications = set()
        self._message = '按開始後由本機機器人每 30 秒重查 KKday；1 位成人'

    def start(self, config):
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RuntimeError('監控已在執行中')
            self._cycle_count = 0
            self._source_url = seed_url(self._clock().date().isoformat())
            super().start(config)

    def snapshot(self):
        with self._lock:
            result = super().snapshot()
            now = self._clock()
            checked = timestamp(self._last_checked)
            expired = not checked or now - checked > timedelta(seconds=90) or self._day != now.date().isoformat()
            rows = []
            for saved in self._rows:
                if saved['departure'] <= now.strftime('%H:%M'):
                    continue
                row = dict(saved)
                if expired:
                    row.update(stale=True, available=False, status='先前結果已過期')
                rows.append(row)
            result.update(rows=rows, provider='KKday', source_url=self._source_url,
                          source_updated=None, source_date_verified=bool(checked), cycle_count=self._cycle_count,
                          discord=self._notifier.snapshot() if self._notifier else {'configured': False})
            return result

    def _apply(self, observation):
        with self._lock:
            now = self._clock()
            if self._stop.is_set() or self._day != now.date().isoformat():
                return
            selected = set(self._config.train_numbers.split(',')) if self._config.train_numbers else set()
            rows = [r for r in observation.rows if self._config.earliest <= r['departure'] <= self._config.latest
                    and r['departure'] > now.strftime('%H:%M') and (not selected or r['train_no'] in selected)]
            current = {r['train_no'] for r in rows if r.get('verification') in ('review', 'available')}
            for row in rows:
                if row['train_no'] in current and row['train_no'] not in self._last_states:
                    self._alert_id += 1
                    self._alerts.append(dict(id=self._alert_id, time=now.strftime('%H:%M:%S'),
                                             message=f"{row['train_no']} 次 {row['departure']}：查核畫面變更，請人工確認；尚未確認有位"))
            self._last_states = {number: True for number in current}
            self._rows = rows
            self._source_url = observation.source_url
            self._last_checked = now.isoformat()
            self._error_count = 0
            self._cycle_count += 1
            sold = sum(r.get('verification') == 'sold_out' for r in rows)
            self._update('monitoring', f'第 {self._cycle_count} 輪：{len(rows)} 班列表候選，{sold} 班點擊後售罄；每輪輪查最多 3 班，30 秒後繼續')
            notices = {(self._day, self._config.origin, self._config.destination, r['train_no'], r.get('verification')): dict(r)
                       for r in rows if r['train_no'] in current}
            self._sent_notifications.intersection_update(notices)
            config, day, source_url = self._config, self._day, self._source_url
        # HTTP runs outside the state lock so the stop button remains responsive.
        if self._notifier:
            for key, row in notices.items():
                if self._stop.is_set():
                    break
                if key not in self._sent_notifications:
                    if self._notifier.send(row, config, source_url, day):
                        with self._lock:
                            self._sent_notifications.add(key)
                            self._events.append({'time': self._clock().strftime('%H:%M:%S'),
                                                 'message': f"Discord 已送達：{row['train_no']} 次庫存查核通知"})
