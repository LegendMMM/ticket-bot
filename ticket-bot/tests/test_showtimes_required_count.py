"""The number of ordered tickets comes from the seat counter, never from a date on the page."""

import json
import shutil
import subprocess

import pytest

from ticket_bot.showtimes_takeover import flow as flow_module


def _read(expression: str, date: str, counter: str | None, counter_visible: bool = True) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the isolated DOM fixture")
    fixture = """
const DATE = __DATE__, COUNTER = __COUNTER__, SHOWN = __SHOWN__;
const make = (text) => ({
    innerText: text, textContent: text, className: '', id: '', disabled: false, style: {},
    getAttribute() {return null;},
    getBoundingClientRect() {return {width: 10, height: 10};},
});
const line = make('大巨蛋秀泰影城 · 10廳 ' + DATE + ' (週五) 14:00 ~ 16:31');
const day = make(DATE);
const spans = [line, day].concat(COUNTER === null ? [] : [make(COUNTER)]);
const body = make(line.innerText + ' ' + DATE + ' 選擇座位 '
    + (COUNTER !== null && SHOWN ? COUNTER : '') + ' 下一步 可選 已選 已售出 銀幕');
const location = {pathname: '/ticketing/cart/selectSeats'};
const window = {getComputedStyle() {return {display: 'block', visibility: 'visible'};}};
const getComputedStyle = window.getComputedStyle;
const document = {
    body,
    querySelector() {return null;},
    querySelectorAll(selector) {return selector.split(',').includes('span') ? spans : [];},
};
process.stdout.write(JSON.stringify(eval(__EXPRESSION__)));
"""
    for name, value in (("__DATE__", date), ("__COUNTER__", counter),
                        ("__SHOWN__", counter_visible), ("__EXPRESSION__", expression)):
        fixture = fixture.replace(name, json.dumps(value))
    done = subprocess.run([node, "-"], input=fixture, text=True, encoding="utf-8",
                          capture_output=True, check=True, timeout=10)
    return json.loads(done.stdout)


@pytest.mark.parametrize("name", ["READ_SEAT_MAP_JS", "READ_SEAT_STATUS_JS"])
@pytest.mark.parametrize(("date", "counter", "visible", "expected"), [
    ("01/01", "0 / 2", True, 2),     # New Year's Day used to read as one ticket
    ("1/1", "1 / 2", True, 2),
    ("01/07", "0 / 2", True, 2),
    ("01/07", "0 / 2", False, 2),    # a narrow window hides the counter: used to read as 7
    ("01/01", None, True, 0),        # no counter: the caller falls back to the job's count
    ("12/30", "0 / 1", True, 1),
])
def test_required_count_ignores_dates(name, date, counter, visible, expected):
    result = _read(getattr(flow_module, name), date, counter, visible)
    assert result["requiredFromPage"] == expected


def test_lost_ticket_count_is_still_noticed():
    result = _read(flow_module.READ_SEAT_MAP_JS, "01/01", "1 / 0")
    assert result["ticketCountLost"] is True
    assert result["requiredFromPage"] == 0
