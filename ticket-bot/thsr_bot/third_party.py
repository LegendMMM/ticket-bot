"""Read the public Open Data THSR page without authentication or booking actions.

The source exposes stop-level labels, not a documented OD contract. Its page
modification date is deliberately never treated as the seat-update timestamp.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser
import re

import httpx

from .core import TAIPEI, now_taipei
from .monitor import MonitorCancelled, MonitorError

SOURCE_URL = 'https://www.opendata.vip/tdx/thsrSeatStatus'
STATION_IDS = dict(zip(
    ('南港', '台北', '板橋', '桃園', '新竹', '苗栗', '台中', '彰化', '雲林', '嘉義', '台南', '左營'),
    ('0990', '1000', '1010', '1020', '1030', '1035', '1040', '1043', '1047', '1050', '1060', '1070'),
))
STATUS_TEXT = {'尚有餘位': 'O', '即將滿車': 'L', '已滿車': 'X'}
DISPLAY = {'O': '尚有餘位', 'L': '即將滿車', 'X': '已滿車', 'unknown': '狀態未知'}


@dataclass
class _Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    def find(self, tag=None, cls=None):
        found = []
        for child in self.children:
            if not isinstance(child, _Node):
                continue
            if (tag is None or child.tag == tag) and (cls is None or cls in child.attrs.get('class', '').split()):
                found.append(child)
            found.extend(child.find(tag, cls))
        return found

    def text(self):
        return ' '.join(' '.join(x.text() if isinstance(x, _Node) else x for x in self.children).split())


class _Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node('document')
        self.stack = [self.root]
        self.comments = []

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(_Node(tag, dict(attrs)))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                self.stack = self.stack[:index]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)

    def handle_comment(self, data):
        self.comments.append(data)


@dataclass
class ThirdPartyObservation:
    rows: list
    source_url: str
    source_date_hint: str | None = None
    # No provider timestamp or documented OD guarantee is available.
    source_updated: None = None
    semantics: str = '網站停靠站餘位參考；未確認為全程起訖站餘位'


def parse(html, config, day, now):
    """Parse labels conservatively; never infer a sold-out or current-day state."""
    try:
        target_day = date.fromisoformat(day)
    except (TypeError, ValueError):
        raise MonitorError('監控日期格式錯誤') from None
    if target_day != now.astimezone(TAIPEI).date():
        raise MonitorError('已跨日，請重新啟動當天監控')
    doc = _Document()
    doc.feed(html)
    content = doc.root.text()
    if '高鐵剩餘對號座位查詢' not in content:
        raise MonitorError('第三方網站未回傳高鐵餘位頁面')
    # This site currently comments out its departure-date heading. A contradictory
    # marker must still be rejected, even when the browser does not render it.
    date_text = content + ' ' + ' '.join(doc.comments)
    markers = re.findall(r'出發日[：:]\s*(?:(\d{4})-)?(\d{2})-(\d{2})', date_text)
    if not markers:
        raise MonitorError('第三方網站未提供乘車日期，無法確認為當天車次')
    if any((int(year or target_day.year), int(month), int(number)) != (target_day.year, target_day.month, target_day.day)
           for year, month, number in markers):
        raise MonitorError('第三方網站的乘車日期不是今天，暫不判定餘位')
    active = [li for li in doc.root.find('li', 'active')
              if any(a.attrs.get('href') == f'{SOURCE_URL}?station={STATION_IDS[config.origin]}' for a in li.find('a'))]
    if len(active) != 1:
        raise MonitorError('第三方網站的查詢站與設定不符')
    items = doc.root.find(cls='accordion-item')
    if not items:
        raise MonitorError('第三方網站缺少班次表，無法確認餘位')
    selected = set(config.train_numbers.split(',')) if config.train_numbers else set()
    rows, seen = [], set()
    for item in items:
        buttons = item.find('button', 'accordion-button')
        if len(buttons) != 1:
            raise MonitorError('第三方班次標題格式已變更')
        heading = re.fullmatch(r'\[(南下|北上)\]\s+(\d{3,4})\s+(\S+)\s+.*?\s+-\s+.*?\s+((?:[01]\d|2[0-3]):[0-5]\d)', buttons[0].text())
        if not heading or heading[3].replace('臺', '台') != config.origin:
            raise MonitorError('第三方班次的起站或時間格式不符')
        number, departure = heading[2].zfill(4), heading[4]
        if number in seen:
            raise MonitorError('第三方網站回傳重複車次，暫不判定餘位')
        seen.add(number)
        depart_at = datetime.fromisoformat(f'{day}T{departure}').replace(tzinfo=TAIPEI)
        if depart_at <= now or not config.earliest <= departure <= config.latest or (selected and number not in selected):
            continue
        tables = item.find('table')
        if len(tables) != 1:
            raise MonitorError('第三方網站缺少停靠站餘位表')
        if [x.text() for x in tables[0].find('th')] != ['停靠站', '普通對號座', '商務對號座']:
            raise MonitorError('第三方網站餘位表格式已變更')
        matches = []
        for tr in tables[0].find('tr'):
            cells = tr.find('td')
            if not cells:
                continue
            station = cells[0].text().replace('臺', '台')
            if re.fullmatch(r'[A-Z]{3}' + re.escape(config.destination) + r'[A-Za-z ]+', station):
                matches.append(cells)
        if not matches:
            continue
        if len(matches) != 1:
            raise MonitorError('第三方網站回傳重複停靠站，暫不判定餘位')
        cells = matches[0]
        # A missing middle cell cannot be distinguished from a missing last cell.
        # Do not shift the business label into the standard-seat column.
        standard = STATUS_TEXT.get(cells[1].text(), 'unknown') if len(cells) == 3 else 'unknown'
        business = STATUS_TEXT.get(cells[2].text(), 'unknown') if len(cells) == 3 else 'unknown'
        code = standard if config.cabin == 'standard' else business
        rows.append({'train_no': number, 'departure': departure, 'arrival': '—',
                     'standard': standard, 'business': business, 'source_updated': None,
                     'stale': False, 'available': False, 'reported_available': code in ('O', 'L'),
                     'status': f'網站停靠站顯示：{DISPLAY[code]}（全程餘位未確認）'})
    year, month, number = markers[0]
    date_hint = f'{year}-' if year else ''
    date_hint += f'{month}-{number}'
    return ThirdPartyObservation(sorted(rows, key=lambda row: (row['departure'], row['train_no'])),
                                 f'{SOURCE_URL}?station={STATION_IDS[config.origin]}', date_hint)


class ThirdPartyClient:
    def __init__(self, *unused, transport=None, clock=now_taipei):
        self.cancelled = lambda: False
        self._clock = clock
        self._http = httpx.Client(timeout=httpx.Timeout(20, connect=8), follow_redirects=False, transport=transport)

    def close(self):
        self._http.close()

    def fetch(self, config, day):
        if self.cancelled():
            raise MonitorCancelled
        if day != self._clock().date().isoformat():
            raise MonitorError('已跨日，請重新啟動當天監控')
        try:
            response = self._http.get(SOURCE_URL, params={'station': STATION_IDS[config.origin]})
        except httpx.HTTPError:
            raise MonitorError('第三方網站連線失敗，暫時無法確認餘位') from None
        if self.cancelled():
            raise MonitorCancelled
        if response.status_code == 429:
            raise MonitorError('第三方網站限制查詢頻率，將延後重試')
        if response.status_code != 200:
            raise MonitorError(f'第三方網站暫時無法提供資料（HTTP {response.status_code}）')
        if len(response.content) > 4_000_000:
            raise MonitorError('第三方網站回應過大，暫時無法解析')
        return parse(response.text, config, day, self._clock())
