"""Validated journey settings and conservative train matching; no network access."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
import re

TAIPEI = timezone(timedelta(hours=8))
HOME = 'https://irs.thsrc.com.tw/IMINT/'
STATIONS = ['南港', '台北', '板橋', '桃園', '新竹', '苗栗', '台中', '彰化', '雲林', '嘉義', '台南', '左營']
MONTHS = ['一月', '二月', '三月', '四月', '五月', '六月', '七月', '八月', '九月', '十月', '十一月', '十二月']


def now_taipei():
    return datetime.now(TAIPEI)


def minutes(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
        raise ValueError('時間請使用 HH:MM 格式')
    hour, minute = map(int, value.split(':'))
    return hour * 60 + minute


@dataclass(frozen=True)
class BookingConfig:
    origin: str = '台北'
    destination: str = '左營'
    date: str = ''
    earliest: str = '08:00'
    latest: str = '23:59'
    adults: int = 1
    children: int = 0
    cabin: str = 'standard'
    seat: str = 'none'
    train_numbers: str = ''
    start_at: str = ''
    interval_seconds: int = 30
    max_attempts: int = 20
    max_minutes: int = 30

    @classmethod
    def defaults(cls):
        return cls(date=(now_taipei().date() + timedelta(days=1)).isoformat())

    @classmethod
    def from_dict(cls, data, *, now=None):
        if not isinstance(data, dict):
            raise ValueError('設定必須是 JSON 物件')
        values = cls.defaults().as_dict()
        if set(data) - set(values):
            raise ValueError('含有不支援的設定欄位')
        values.update(data)
        for key in ('origin', 'destination', 'date', 'earliest', 'latest', 'cabin', 'seat', 'train_numbers', 'start_at'):
            if not isinstance(values[key], str):
                raise ValueError(f'{key} 必須是文字')
            values[key] = values[key].strip()
        if values['origin'] not in STATIONS or values['destination'] not in STATIONS:
            raise ValueError('請選擇有效的高鐵車站')
        if values['origin'] == values['destination']:
            raise ValueError('出發站與到達站不可相同')
        current = now or now_taipei()
        try:
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', values['date']):
                raise ValueError
            journey = date.fromisoformat(values['date'])
        except ValueError:
            raise ValueError('乘車日期請使用 YYYY-MM-DD 格式') from None
        if not current.date() <= journey <= current.date() + timedelta(days=366):
            raise ValueError('乘車日期須為今天起一年內；可訂日期以官網為準')
        if minutes(values['earliest']) > minutes(values['latest']):
            raise ValueError('最晚出發時間不可早於最早出發時間')
        for key, low, high in [('adults', 0, 10), ('children', 0, 10), ('interval_seconds', 15, 600), ('max_attempts', 1, 100), ('max_minutes', 1, 180)]:
            raw = values[key]
            if isinstance(raw, bool) or not isinstance(raw, (str, int)) or not re.fullmatch(r'\d+', str(raw)):
                raise ValueError(f'{key} 必須是整數')
            values[key] = int(raw)
            if not low <= values[key] <= high:
                raise ValueError(f'{key} 必須介於 {low} 與 {high}')
        if not 1 <= values['adults'] + values['children'] <= 10:
            raise ValueError('單程總票數須介於 1 與 10 張')
        if values['cabin'] not in ('standard', 'business') or values['seat'] not in ('none', 'window', 'aisle'):
            raise ValueError('車廂或座位偏好無效')
        numbers = re.split(r'[,，\s]+', values['train_numbers']) if values['train_numbers'] else []
        if len(numbers) > 10 or any(not re.fullmatch(r'\d{3,4}', n) for n in numbers):
            raise ValueError('車次請輸入 3–4 位數字，以逗號分隔，最多 10 組')
        values['train_numbers'] = ','.join(dict.fromkeys(n.zfill(4) for n in numbers))
        if values['start_at']:
            try:
                scheduled = datetime.fromisoformat(values['start_at'])
                scheduled = scheduled.replace(tzinfo=TAIPEI) if scheduled.tzinfo is None else scheduled.astimezone(TAIPEI)
            except ValueError:
                raise ValueError('開搶時間格式無效') from None
            if scheduled <= current or scheduled.date() > journey:
                raise ValueError('開搶時間須在未來，且不可晚於乘車日期')
            values['start_at'] = scheduled.isoformat()
        return cls(**values)

    def as_dict(self):
        return asdict(self)

    @property
    def scheduled_at(self):
        return datetime.fromisoformat(self.start_at) if self.start_at else None


def calendar_label(day: str):
    d = date.fromisoformat(day)
    return f'{MONTHS[d.month - 1]} {d.day}, {d.year}'


def query_time(earliest: str):
    """Round down to an official half-hour option, then filter exact time in results."""
    n = minutes(earliest)
    if 60 <= n < 300:
        return '00:30'
    return f'{n // 60:02}:{(n % 60) // 30 * 30:02}'


@dataclass(frozen=True)
class Train:
    index: int
    number: str
    departure: str
    arrival: str


def parse_train(index: int, text: str, disabled=False):
    """Only unambiguous numeric train + two times; unknown rows are never selected."""
    if disabled or re.search(r'售完|已滿|無座位|無剩餘|額滿|sold\s*out', text, re.I):
        return None
    times = re.findall(r'(?<!\d)(?:[01]\d|2[0-3]):[0-5]\d(?!\d)', text)
    without_times = re.sub(r'\d{2}:\d{2}', '', text)
    explicit = re.search(r'(?:車次|Train)\s*[:：#]?\s*(\d{3,4})(?!\d)', without_times, re.I)
    candidates = re.findall(r'(?<![\d,])\d{3,4}(?![\d,])', without_times)
    number = explicit.group(1) if explicit else (candidates[0] if len(candidates) == 1 else None)
    if len(times) != 2 or not number:
        return None
    return Train(index, number.zfill(4), times[0], times[1])


def choose_train(trains, config: BookingConfig):
    preferred = config.train_numbers.split(',') if config.train_numbers else []
    candidates = [t for t in trains if t and config.earliest <= t.departure <= config.latest and (not preferred or t.number in preferred)]
    return min(candidates, key=lambda t: (preferred.index(t.number) if preferred else 0, t.departure), default=None)
