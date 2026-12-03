"""Validated, non-secret settings for the isolated Miramar takeover."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
import math
import re
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

CDP_URL = "http://127.0.0.1:9444"
ORIGIN = "https://www.miramarcinemas.tw"
TAIPEI = timezone(timedelta(hours=8))


def official_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and p.hostname == "www.miramarcinemas.tw"
                and p.port in (None, 443) and p.username is None and p.password is None)
    except ValueError:
        return False


def ticket_identity(url: str) -> dict[str, str]:
    if not official_url(url):
        raise ValueError("請使用 https://www.miramarcinemas.tw 的官方場次連結。")
    p = urlsplit(url)
    if p.path.lower().rstrip("/") != "/booking/tickettype" or p.fragment:
        raise ValueError("需要票種頁連結（含 id 與 session），請先讀取目標場次。")
    q = parse_qs(p.query, keep_blank_values=True)
    if set(q) != {"id", "session"} or any(len(v) != 1 for v in q.values()):
        raise ValueError("場次連結必須只包含一組 id 與 session。")
    try:
        movie_id = str(UUID(q["id"][0]))
    except (ValueError, AttributeError) as exc:
        raise ValueError("電影 id 格式錯誤。") from exc
    session = q["session"][0]
    if not re.fullmatch(r"[1-9][0-9]{0,11}", session):
        raise ValueError("場次 session 格式錯誤。")
    return {"movie_id": movie_id, "session": session}


def canonical_ticket_url(url: str) -> str:
    identity = ticket_identity(url)
    return ORIGIN + "/Booking/TicketType?" + urlencode(
        {"id": identity["movie_id"], "session": identity["session"]}
    )


def parse_sale_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("開賣時間請填完整日期與時間。") from exc
    if result.tzinfo is None:
        result = result.replace(tzinfo=TAIPEI)
    return result.astimezone(TAIPEI)


def normalized_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def movie_matches(observed: str, requested: str) -> bool:
    """Allow only an exact title, or the local title followed by English."""
    actual, wanted = normalized_text(observed), normalized_text(requested)
    if not actual or not wanted:
        return False
    if actual == wanted:
        return True
    if not re.search(r"[\u3400-\u9fff]", wanted) or not actual.startswith(wanted + " "):
        return False
    suffix = actual[len(wanted):].strip()
    return bool(re.match(r"[a-z]", suffix)) and all(not char.isalpha() or char.isascii() for char in suffix)


def showtime_matches(snapshot: dict, config: "MiramarConfig", today: date) -> bool:
    """Match visible schedule fields; infer a missing year only near this sale."""
    target = date.fromisoformat(config.show_date)
    sale = parse_sale_time(config.sale_time)
    if not sale or not 0 <= (target - sale.date()).days <= 90 or not 0 <= (target - today).days <= 90:
        return False
    if not movie_matches(str(snapshot.get("movie", "")), config.movie_name):
        return False
    value = normalized_text(str(snapshot.get("date", "")))
    # Official lists may show 10/25日 or 10月25日(日), whereas tickets
    # show 2026/10/25. A displayed weekday must also agree with the date.
    match = re.fullmatch(
        r"(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})(?:日)?\s*"
        r"(?:\(?\s*(?:(?:星期|週|周)\s*)?([一二三四五六日天])\s*\)?)?", value
    )
    if not match:
        return False
    year, month, day, weekday = match.groups()
    try:
        actual_date = date(int(year) if year else target.year, int(month), int(day))
    except ValueError:
        return False
    if actual_date != target or (weekday and "一二三四五六日"[target.weekday()] != weekday.replace("天", "日")):
        return False
    time_match = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})", normalized_text(str(snapshot.get("time", ""))))
    return bool(time_match and f"{int(time_match[1]):02d}:{time_match[2]}" == config.show_time)


@dataclass(frozen=True, slots=True)
class MiramarConfig:
    target_url: str = ""
    ticket_type: str = "活動票"
    ticket_count: int = 1
    seat_mode: str = "center"
    anchor: str = ""
    allow_split: bool = False
    wait_seconds: float = 5.0
    sale_time: str = ""
    target_mode: str = "url"
    movie_name: str = ""
    show_date: str = ""
    show_time: str = ""

    def __post_init__(self):
        if self.target_mode not in {"url", "discover"}:
            raise ValueError("無效的目標場次模式。")
        if not all(isinstance(getattr(self, key), str) for key in ("movie_name", "show_date", "show_time")):
            raise ValueError("片名、日期與場次時間必須為文字。")
        if self.target_mode == "url":
            object.__setattr__(self, "target_url", canonical_ticket_url(self.target_url))
        else:
            # Switching modes must never inherit a previously saved session.
            object.__setattr__(self, "target_url", "")
        if type(self.ticket_count) is not int or not 1 <= self.ticket_count <= 6:
            raise ValueError("票數必須為 1–6 張，且不得超過活動實際上限。")
        if not isinstance(self.ticket_type, str) or not self.ticket_type.strip() or len(self.ticket_type) > 120:
            raise ValueError("請選擇完整票種名稱。")
        object.__setattr__(self, "ticket_type", self.ticket_type.strip())
        if self.seat_mode not in {"center", "first", "manual"}:
            raise ValueError("無效的選位模式。")
        if not isinstance(self.anchor, str) or (self.anchor and not re.fullmatch(r"[A-Za-z]{1,3}[1-9][0-9]{0,2}", self.anchor.strip())):
            raise ValueError("指定座位格式例如 G12。")
        object.__setattr__(self, "anchor", self.anchor.strip().upper())
        if self.anchor and self.seat_mode != "center":
            raise ValueError("指定座位附近請使用中央模式，或清空指定座位。")
        if type(self.allow_split) is not bool:
            raise ValueError("散座設定必須為布林值。")
        for key, low, high in (("wait_seconds", 2, 60),):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{key} 必須介於 {low}–{high} 秒。")
        if not isinstance(self.sale_time, str):
            raise ValueError("開賣時間格式錯誤。")
        sale = parse_sale_time(self.sale_time)
        if self.target_mode == "discover":
            if not self.movie_name.strip() or len(self.movie_name) > 300:
                raise ValueError("開賣找場次需要完整片名。")
            object.__setattr__(self, "movie_name", " ".join(unicodedata.normalize("NFKC", self.movie_name).split()))
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", self.show_date):
                raise ValueError("場次日期請填 YYYY-MM-DD，包含年份。")
            try:
                show_date = date.fromisoformat(self.show_date)
            except ValueError as exc:
                raise ValueError("場次日期不存在。") from exc
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", self.show_time):
                raise ValueError("場次時間請填 HH:MM。")
            if not sale or not re.search(r"[T ][0-9]{2}:[0-9]{2}", self.sale_time):
                raise ValueError("開賣找場次需要完整開賣日期與時間。")
            show_at = datetime.fromisoformat(self.show_date + "T" + self.show_time).replace(tzinfo=TAIPEI)
            if show_at < sale or not 0 <= (show_date - sale.date()).days <= 90:
                raise ValueError("場次時間必須在開賣後，且場次日期須在開賣日起 90 天內。")

    @classmethod
    def from_dict(cls, raw: dict) -> "MiramarConfig":
        if not isinstance(raw, dict):
            raise ValueError("設定必須是 JSON 物件。")
        raw = {key: value for key, value in raw.items() if key != "max_wait_seconds"}
        allowed = set(cls.__dataclass_fields__)
        if set(raw) - allowed:
            raise ValueError("設定包含不支援的欄位。")
        try:
            return cls(**raw)
        except TypeError as exc:
            raise ValueError("請先指定官方場次連結。") from exc

    def to_dict(self) -> dict:
        return asdict(self)
