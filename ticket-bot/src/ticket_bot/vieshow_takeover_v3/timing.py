"""Per-step timing knobs for the VieShow takeover flow.

Every value is in seconds and can be tuned from the console. Each knob has a
floor so a typo (for example 0) cannot turn a refresh loop into a request
flood, and a ceiling so the bot cannot silently stall.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
import math


@dataclass(frozen=True)
class TimingKnob:
    key: str
    label: str
    hint: str
    default: float
    minimum: float
    maximum: float


KNOBS: tuple[TimingKnob, ...] = (
    TimingKnob("presale_refresh", "等開賣：重整場次頁間隔",
               "開賣前多久重整一次場次頁。開賣前不需要太頻繁。", 5.0, 1.0, 60.0),
    TimingKnob("showtime_retry", "開賣後：場次售完／未開放時重整間隔",
               "場次還不能點時，多久重整一次。等釋票主要靠這個。", 1.0, 0.5, 30.0),
    TimingKnob("after_showtime_click", "點場次後：最多等多久開始換頁",
               "點了場次、頁面一開始換頁就立刻往下走；超過這個秒數還沒換頁才重試。", 1.0, 0.2, 5.0),
    TimingKnob("rules_retry", "訂票規定：沒勾到時重勾間隔",
               "同意規定的勾選框沒勾到時，多久再勾一次（不會先按繼續）。", 0.1, 0.05, 2.0),
    TimingKnob("continue_no_nav", "按「繼續」後：沒反應多久重按",
               "按了繼續但頁面沒有開始換頁、也沒有在載入，多久後重按。", 1.0, 0.2, 5.0),
    TimingKnob("continue_max_wait", "按「繼續」後：換頁中最多等多久",
               "頁面已經在換頁或載入時，最多等多久才允許再按一次。", 2.0, 0.5, 10.0),
    TimingKnob("soldout_retry", "票種頁售完：重按「繼續」間隔",
               "按了繼續跳出「座位不足」時，從上一次按繼續算起，多久再按一次。"
               "越短越快搶到釋出的票，但送給威秀的請求也越多。", 1.0, 0.5, 30.0),
    TimingKnob("seat_refresh", "座位頁：沒空位時重整間隔",
               "座位頁沒有可選的位子時，重整後等多久再看。", 1.0, 0.5, 30.0),
    TimingKnob("site_error_backoff", "威秀錯誤頁：第一次等待",
               "遇到威秀的錯誤頁先等這麼久再回場次頁，之後每次加倍，最多 30 秒。", 5.0, 2.0, 60.0),
)
KNOB_BY_KEY = {knob.key: knob for knob in KNOBS}
SETTING_PREFIX = "timing_"


@dataclass(frozen=True)
class VieShowTiming:
    presale_refresh: float = 5.0
    showtime_retry: float = 1.0
    after_showtime_click: float = 1.0
    rules_retry: float = 0.1
    continue_no_nav: float = 1.0
    continue_max_wait: float = 2.0
    soldout_retry: float = 1.0
    seat_refresh: float = 1.0
    site_error_backoff: float = 5.0

    def site_error_delay(self, attempt: int) -> float:
        """Wait before the Nth retry (0-based): doubles, capped at 30 s (or the base if larger)."""
        cap = max(30.0, self.site_error_backoff)
        return min(cap, self.site_error_backoff * (2 ** max(0, attempt)))

    def changed(self) -> dict[str, float]:
        """Knobs that differ from the defaults, for logging a run's setup."""
        return {f.name: getattr(self, f.name) for f in fields(self)
                if getattr(self, f.name) != KNOB_BY_KEY[f.name].default}


def clamp(key: str, value: object) -> float:
    knob = KNOB_BY_KEY[key]
    try:
        number = float(value)
    except (TypeError, ValueError):
        return knob.default
    if not math.isfinite(number):
        return knob.default
    return min(knob.maximum, max(knob.minimum, number))


def timing_from_settings(values: dict | None) -> VieShowTiming:
    """Read ``timing_<key>`` entries (blank or missing means default)."""
    values = values or {}
    parsed = {}
    for knob in KNOBS:
        raw = values.get(SETTING_PREFIX + knob.key)
        if raw in (None, ""):
            continue
        parsed[knob.key] = clamp(knob.key, raw)
    return VieShowTiming(**parsed)


def setting_keys() -> frozenset[str]:
    return frozenset(SETTING_PREFIX + knob.key for knob in KNOBS)
