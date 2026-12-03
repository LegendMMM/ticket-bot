from contextlib import contextmanager
from datetime import timedelta
import time

import pytest

from thsr_bot.core import BookingConfig, Train, now_taipei
from thsr_bot.runner import BookingRunner, Cancelled, NeedsAttention, TimeLimit, official_url


class FakePage:
    def __init__(self):
        self.stage = 'search'
        self.prepared = 0
        self.submits = 0
        self.selected = []
        self.trains = [Train(0, '0621', '08:05', '09:45')]
        self.closed = False

    def kind(self):
        return self.stage

    def prepare(self, config, attempt=0):
        self.prepared += 1

    def submit_search(self):
        self.submits += 1
        self.stage = 'results'
        return True

    def candidates(self):
        return self.trains

    def select_train(self, train):
        self.selected.append(train)
        self.stage = 'handoff'

    def no_seats(self):
        return False

    def restart(self):
        self.stage = 'search'


def make_runner(page):
    @contextmanager
    def factory():
        yield page
    return BookingRunner(factory)


def wait_phase(runner, phases, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        state = runner.snapshot()
        if state['phase'] in phases:
            return state
        time.sleep(.01)
    raise AssertionError(runner.snapshot())


def finish(runner):
    runner.stop()
    runner._thread.join(2)
    assert not runner.snapshot()['running']


def test_no_query_without_human_resume_then_single_handoff():
    page = FakePage()
    runner = make_runner(page)
    runner.start(BookingConfig.defaults())
    try:
        wait_phase(runner, {'captcha'})
        assert page.submits == 0
        runner.resume()
        wait_phase(runner, {'handoff'})
        runner._thread.join(2)
        assert page.submits == 1
        assert len(page.selected) == 1
        assert runner.snapshot()['attempts'] == 1
        assert not runner.snapshot()['running']
        with pytest.raises(RuntimeError):
            runner.resume()
    finally:
        finish(runner)


def test_stop_during_captcha_preserves_page_and_does_not_submit():
    page = FakePage()
    runner = make_runner(page)
    runner.start(BookingConfig.defaults())
    wait_phase(runner, {'captcha'})
    finish(runner)
    assert runner.snapshot()['phase'] == 'stopped'
    assert page.submits == 0 and not page.closed


def test_duplicate_start_rejected():
    runner = make_runner(FakePage())
    runner.start(BookingConfig.defaults())
    try:
        with pytest.raises(RuntimeError):
            runner.start(BookingConfig.defaults())
    finally:
        finish(runner)


def test_scheduled_task_stops_before_opening_browser():
    page = FakePage()
    runner = make_runner(page)
    c = BookingConfig.defaults().as_dict()
    c['start_at'] = (now_taipei() + timedelta(minutes=5)).isoformat()
    runner.start(BookingConfig.from_dict(c))
    wait_phase(runner, {'scheduled'})
    finish(runner)
    assert page.prepared == 0


def test_stop_check_and_time_limit_apply_even_during_human_wait():
    runner = make_runner(FakePage())
    runner._stop.set()
    with pytest.raises(Cancelled):
        runner._wait(0)
    runner._stop.clear()
    runner._deadline = time.monotonic() - 1
    with pytest.raises(TimeLimit):
        runner._human('captcha', 'test')


def test_no_matching_train_has_finite_attempt_limit():
    page = FakePage()
    page.trains = [Train(0, '0621', '07:05', '08:45')]
    runner = make_runner(page)
    c = BookingConfig.defaults().as_dict()
    c['max_attempts'] = 1
    runner.start(BookingConfig.from_dict(c))
    try:
        wait_phase(runner, {'captcha'})
        runner.resume()
        wait_phase(runner, {'limit'})
        assert not page.selected
        assert page.submits == 1
    finally:
        finish(runner)


def test_unknown_result_requires_human_not_blind_retry():
    page = FakePage()
    page.trains = []
    page.stage = 'results'
    runner = make_runner(page)
    runner.start(BookingConfig.defaults())
    try:
        wait_phase(runner, {'needs_attention'})
        assert page.submits == 0
        assert not page.selected
    finally:
        finish(runner)


def test_manual_search_still_counts_and_handoff_is_not_order_success():
    page = FakePage()
    runner = make_runner(page)
    runner.start(BookingConfig.defaults())
    try:
        wait_phase(runner, {'captcha'})
        page.stage = 'results'
        runner.resume()
        state = wait_phase(runner, {'handoff'})
        assert state['attempts'] == 1
        assert '尚未取得訂位代號' in state['message']
        assert page.submits == 0
    finally:
        finish(runner)


@pytest.mark.parametrize('url', ['http://irs.thsrc.com.tw/IMINT/', 'https://irs.thsrc.com.tw.evil.test/IMINT/', 'https://evil.test/?irs.thsrc.com.tw/IMINT/', 'https://irs.thsrc.com.tw/pay'])
def test_reject_nonofficial_or_nonbooking_url(url):
    assert not official_url(url)


def test_official_wicket_session_url():
    assert official_url('https://irs.thsrc.com.tw/IMINT/;jsessionid=local-fixture?1')


def test_missing_code_recovery_needs_only_one_more_resume():
    class MissingCode(FakePage):
        missing = True

        def submit_search(self):
            if self.missing:
                raise NeedsAttention('請填驗證碼')
            return super().submit_search()
    page = MissingCode()
    runner = make_runner(page)
    runner.start(BookingConfig.defaults())
    try:
        wait_phase(runner, {'captcha'})
        runner.resume()
        wait_phase(runner, {'needs_attention'})
        page.missing = False
        runner.resume()
        wait_phase(runner, {'handoff'})
        assert page.submits == 1
    finally:
        finish(runner)


def test_stop_while_selecting_is_not_overwritten_as_handoff():
    page = FakePage()
    page.stage = 'results'
    runner = make_runner(page)
    page.select_train = lambda train: runner.stop()
    runner.start(BookingConfig.defaults())
    wait_phase(runner, {'stopped'})
    finish(runner)
    assert runner.snapshot()['phase'] == 'stopped'
