"""Pure fake-browser execution tests: never starts Chrome or contacts CDP."""
from copy import deepcopy
import re
import threading
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import playwright.sync_api

from in89_bot import browser, flow


class FakeLocator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector

    def count(self):
        return 0  # No advisory modal in these scenarios.

    def click(self):
        self.page.clicks.append(self.selector)
        if self.page.fail_selector == self.selector:
            raise RuntimeError('AMBIGUOUS_SUBMISSION_PRIVATE_DATA')
        match = re.search(r'label\[for="([A-Z]+-\d+)"\]', self.selector)
        if match:
            self.page.selected.append(match[1])
        if self.page.after_click:
            self.page.after_click(self.selector)

    def is_checked(self):
        match = re.search(r'id="([A-Z]+-\d+)"', self.selector)
        return bool(match and match[1] in self.page.selected)


class FakePage:
    def __init__(self):
        self.url = 'https://www.in89cinemax.com/order_field.aspx?' + urlencode({
            'TheaterId': '17', 'select_movie': flow.DEFAULT_MOVIE})
        self.summary = '嘉義影食匯 選擇日期： 2026-09-27 選擇場次： 13:40 - IMAX廳 放映版本： 2D IMAX '
        self.selected = []
        self.clicks = []
        self.navigations = []
        self.fail_selector = None
        self.after_click = None
        self.seats = [dict(id=f'H-{n}', row='H', number=n, row_index=7, segment=0,
                           position=n, available=True, checked=False) for n in (10, 11)]

    def set_default_timeout(self, value):
        pass

    def evaluate(self, script):
        seats = deepcopy(self.seats)
        for seat in seats:
            seat['checked'] = seat['id'] in self.selected
        return {'url': self.url, 'summary': self.summary, 'seats': seats,
                'selected': list(self.selected), 'movie_options': [], 'modal': ''}

    def locator(self, selector):
        return FakeLocator(self, selector)

    def get_by_role(self, role, **kwargs):
        return FakeLocator(self, kwargs.get('name', role))

    def goto(self, url, **kwargs):
        self.navigations.append(url)
        raise AssertionError('Unexpected navigation in seat-page tests')


@pytest.fixture
def harness(monkeypatch):
    page = FakePage()
    connected = []
    fake_browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[page])])

    class FakePlaywright:
        def __enter__(self):
            def connect(url):
                connected.append(url)
                return fake_browser
            return SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(playwright.sync_api, 'sync_playwright', FakePlaywright)
    monkeypatch.setattr(browser, 'verify_browser', lambda: None)
    stop = threading.Event()
    updates = []

    def run(**config):
        flow.run({'count': 2, **config}, stop, updates.append)
        assert connected == [browser.CDP_URL]
        return updates[-1]

    return SimpleNamespace(page=page, stop=stop, updates=updates, run=run)


def test_existing_selection_is_preserved(harness):
    harness.page.selected = ['H-10']
    result = harness.run(auto_next=True)
    assert result['status'] == 'error'
    assert harness.page.selected == ['H-10']
    assert harness.page.clicks == []
    assert harness.page.navigations == []


@pytest.mark.parametrize('summary', [
    '嘉義影食匯 選擇日期： 2026-09-28 選擇場次： 13:40 - IMAX廳 放映版本： 2D IMAX ',
    '嘉義影食匯 選擇日期： 2026-09-27 選擇場次： 18:40 - IMAX廳 放映版本： 2D IMAX ',
    '其他影城 選擇日期： 2026-09-27 選擇場次： 13:40 - IMAX廳 放映版本： 2D IMAX ',
])
def test_wrong_target_never_clicks(harness, summary):
    harness.page.summary = summary
    assert harness.run(auto_next=True)['status'] == 'error'
    assert harness.page.clicks == []
    assert harness.page.navigations == []


@pytest.mark.parametrize('auto_next', [False, True])
def test_each_seat_and_optional_next_clicked_once(harness, auto_next):
    result = harness.run(auto_next=auto_next)
    assert result['status'] == 'handoff'
    assert sorted(result['seats']) == ['H-10', 'H-11']
    expected = ['.seat-list label[for="H-10"]', '.seat-list label[for="H-11"]']
    if auto_next:
        expected.append('a[href="#next"]')
    assert harness.page.clicks == expected
    assert harness.page.navigations == []


@pytest.mark.parametrize('failed', ['.seat-list label[for="H-10"]', '.seat-list label[for="H-11"]', 'a[href="#next"]'])
def test_ambiguous_click_is_not_retried(harness, failed):
    harness.page.fail_selector = failed
    result = harness.run(auto_next=True)
    assert result['status'] == 'needs_attention'
    assert harness.page.clicks.count(failed) == 1
    assert harness.page.clicks[-1] == failed
    assert 'PRIVATE_DATA' not in str(result)
    assert harness.page.navigations == []


def test_stop_before_start_never_clicks(harness):
    harness.stop.set()
    assert harness.run(auto_next=True)['status'] == 'stopped'
    assert harness.page.clicks == []


def test_stop_after_first_seat_prevents_second_and_next(harness):
    harness.page.after_click = lambda selector: harness.stop.set()
    assert harness.run(auto_next=True)['status'] == 'stopped'
    assert harness.page.clicks == ['.seat-list label[for="H-10"]']


def test_deadline_before_seat_prevents_selection(harness, monkeypatch):
    ticks = iter([0, 0, 11])
    monkeypatch.setattr(flow.time, 'monotonic', lambda: next(ticks, 11))
    assert harness.run(timeout=10, auto_next=True)['status'] == 'timeout'
    assert harness.page.clicks == []


def test_deadline_after_first_seat_prevents_more_actions(harness, monkeypatch):
    clock = [0]
    monkeypatch.setattr(flow.time, 'monotonic', lambda: clock[0])
    harness.page.after_click = lambda selector: clock.__setitem__(0, 11)
    assert harness.run(timeout=10, auto_next=True)['status'] == 'timeout'
    assert harness.page.clicks == ['.seat-list label[for="H-10"]']
