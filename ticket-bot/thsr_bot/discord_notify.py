"""Discord seat alerts and explicitly uncertain review notices; secrets stay local."""
from collections.abc import Mapping
from datetime import date
import math
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit

from dotenv import dotenv_values
import httpx

from .core import now_taipei

ROOT = Path(__file__).resolve().parent.parent
WEBHOOK = re.compile(r'https://(?:discord\.com|discordapp\.com)/api/webhooks/[0-9]+/[A-Za-z0-9._-]+')
USER_ID = re.compile(r'[0-9]{1,25}')


def local_environment():
    values = {}
    for path in (ROOT / 'showtimes_bot' / '.env', ROOT / '.env'):
        if path.is_file():
            try:
                values.update({key: value for key, value in dotenv_values(path, interpolate=False).items()
                               if key in ('DISCORD_WEBHOOK_URL', 'DISCORD_MENTION_USER_ID') and value})
            except (OSError, UnicodeError):
                pass
    for key in ('DISCORD_WEBHOOK_URL', 'DISCORD_MENTION_USER_ID'):
        if key in os.environ:
            values[key] = os.environ[key]
    return values


class DiscordNotifier:
    def __init__(self, *, env=None, transport=None, monotonic=time.monotonic):
        settings = local_environment() if env is None else env
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._clock = monotonic
        self._next_allowed = 0.0
        self._last_sent = None
        self._error = None
        raw_url = settings.get('DISCORD_WEBHOOK_URL', '')
        raw_user = settings.get('DISCORD_MENTION_USER_ID', '')
        self._url = raw_url.strip() if isinstance(raw_url, str) else ''
        self._user = raw_user.strip() if isinstance(raw_user, str) else ''
        if self._url and not WEBHOOK.fullmatch(self._url):
            self._url = ''
            self._error = 'Discord Webhook 設定格式不正確'
        if self._user and not USER_ID.fullmatch(self._user):
            self._url = ''
            self._error = 'Discord 通知對象 ID 格式不正確'
        self._http = httpx.Client(timeout=httpx.Timeout(10, connect=5),
                                  follow_redirects=False, transport=transport)

    @property
    def configured(self):
        return bool(self._url)

    def snapshot(self):
        with self._lock:
            return {'configured': self.configured, 'last_sent': self._last_sent,
                    'error': self._error,
                    'retry_after_seconds': max(0, math.ceil(self._next_allowed - self._clock()))}

    def close(self):
        self._http.close()

    def _payload(self, row, config, source_url, day, test):
        if not isinstance(row, Mapping):
            raise ValueError
        route = config if isinstance(config, Mapping) else config.as_dict()
        origin, destination = route.get('origin'), route.get('destination')
        if not isinstance(origin, str) or not isinstance(destination, str):
            raise ValueError
        if not isinstance(day, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
            raise ValueError
        date.fromisoformat(day)
        if not isinstance(source_url, str):
            raise ValueError
        parsed = urlsplit(source_url)
        if (parsed.scheme != 'https' or parsed.hostname not in ('www.kkday.com', 'kkday.com')
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or len(source_url) > 1024):
            raise ValueError
        if test:
            details = 'TEST — NOT AVAILABLE\n這是 Discord 連線測試，不代表有票；未建立任何訂位或訂單。'
            title = 'KKday 高鐵餘位通知 · TEST'
        else:
            number, departure = row.get('train_no'), row.get('departure')
            if (not isinstance(number, str) or not re.fullmatch(r'\d{3,4}', number)
                    or not isinstance(departure, str)
                    or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', departure)):
                raise ValueError
            if row.get('verification') == 'review':
                title = 'KKday 庫存查核需要確認'
                details = (f'車次 {number} · {departure} 出發\n頁面出現需要人工確認的步驟，尚未確認有位。'
                           '\n1 位成人；未保留座位、未建立訂位或訂單，請至 KKday 查看。')
            else:
                title = 'KKday 高鐵餘位通知'
                details = (f'車次 {number} · {departure} 出發\nKKday 已確認可選班次。'
                           '\n1 位成人；未保留座位、未建立訂位或訂單，請至 KKday 核對。')
        content = f'<@{self._user}>' if self._user else ''
        return {'username': '高鐵監控', 'content': content,
                'allowed_mentions': {'parse': [], 'users': [self._user] if self._user else []},
                'embeds': [{'title': title,
                            'description': details, 'url': source_url,
                            'fields': [{'name': '乘車日期', 'value': day},
                                       {'name': '路線', 'value': f'{origin[:100]} → {destination[:100]}'},
                                       {'name': '查詢來源', 'value': source_url}]}]}

    def _retry_delay(self, response):
        candidate = response.headers.get('Retry-After')
        try:
            body = response.json()
            if isinstance(body, dict) and 'retry_after' in body:
                candidate = body['retry_after']
        except ValueError:
            pass
        try:
            if isinstance(candidate, bool):
                raise ValueError
            seconds = float(candidate)
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            seconds = 60
        return min(3600, max(1, seconds))

    def send(self, row, config, source_url, day, test=False):
        # Serialize sends without holding the status lock while waiting for HTTP.
        with self._send_lock:
            with self._lock:
                if not self.configured:
                    self._error = self._error or '尚未設定 Discord Webhook'
                    return False
                if not test and (not isinstance(row, Mapping) or row.get('verification') not in ('available', 'review')
                                 or row.get('stale', False)):
                    return False
                if self._clock() < self._next_allowed:
                    return False
                try:
                    payload = self._payload(row, config, source_url, day, test)
                except (TypeError, ValueError, AttributeError):
                    self._error = 'Discord 通知資料不完整，未送出'
                    return False
            try:
                response = self._http.post(self._url, json=payload)
            except (httpx.HTTPError, RuntimeError, ValueError):
                with self._lock:
                    self._error = 'Discord 連線失敗或逾時，稍後重試'
                return False
            with self._lock:
                if response.status_code == 429:
                    self._next_allowed = self._clock() + self._retry_delay(response)
                    self._error = 'Discord 限制發送頻率，等待後再試'
                    return False
                if response.status_code not in (200, 204):
                    self._error = 'Discord 未接受通知，請確認本機通知設定'
                    return False
                self._last_sent = now_taipei().isoformat()
                self._error = None
                self._next_allowed = 0.0
                return True
