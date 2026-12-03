from types import SimpleNamespace
import pytest
from playwright.sync_api import TimeoutError
from in89_bot import flow


class Stop:
    def __init__(self):
        self.delays = []
        self.stopped = False
    def is_set(self):
        return self.stopped
    def wait(self, delay):
        self.delays.append(delay)


def test_navigation_timeout_recovers_without_selecting(monkeypatch):
    attempts=[]
    def enter(*args):
        attempts.append(1)
        if len(attempts) < 3:
            raise TimeoutError('private details')
        return True
    monkeypatch.setattr(flow, 'enter_target_once', enter)
    page=SimpleNamespace(evaluate=lambda _: {'url':flow.HOME_URL,'selected':[], 'modal':'', 'movie_options':[[],[],[],[]]})
    stop=Stop()
    updates=[]
    assert flow.enter_target(page, flow.validate_config({}), stop, updates.append)
    assert len(attempts)==3 and stop.delays==[5,10]
    assert all('private' not in str(u) for u in updates)


@pytest.mark.parametrize('extra', [{'selected':['H-11']}, {'modal':'登入'}, {'url':'https://evil.test'}, {'movie_options':[]}])
def test_uncertain_page_never_retries(monkeypatch, extra):
    attempts=[]
    def enter(*args):
        attempts.append(1)
        raise TimeoutError('timeout')
    monkeypatch.setattr(flow, 'enter_target_once', enter)
    snapshot={'url':flow.HOME_URL,'selected':[], 'modal':'', 'movie_options':[[],[],[],[]], **extra}
    page=SimpleNamespace(evaluate=lambda _:snapshot)
    with pytest.raises(ValueError):
        flow.enter_target(page, flow.validate_config({}), Stop())
    assert len(attempts)==1


def test_continuous_failure_retries_until_stopped(monkeypatch):
    stop=Stop()
    def fail(*args):
        if len(stop.delays) == 7:
            stop.stopped = True
        raise TimeoutError('timeout')
    monkeypatch.setattr(flow, 'enter_target_once', fail)
    page=SimpleNamespace(evaluate=lambda _: {'url':flow.HOME_URL,'selected':[], 'modal':'', 'movie_options':[[],[],[],[]]})
    with pytest.raises(flow.FlowStopped):
        flow.enter_target(page, flow.validate_config({}), stop)
    assert stop.delays==[5,10,15,20,25,30,30]


def test_refresh_uses_reload_and_preserves_target(monkeypatch):
    from urllib.parse import urlencode
    calls=[]
    snap={'url':'https://www.in89cinemax.com/order_field.aspx?'+urlencode({'TheaterId':'17','select_movie':flow.DEFAULT_MOVIE}),
          'summary':'嘉義影食匯 選擇日期： 2026-09-27 選擇場次： 13:40 - IMAX廳 放映版本： 2D IMAX ', 'selected':[], 'modal':''}
    page=SimpleNamespace(evaluate=lambda _:snap, reload=lambda **kw:calls.append('reload'), wait_for_function=lambda *a,**kw:None)
    monkeypatch.setattr(flow,'dismiss_known_notice',lambda p:None)
    assert flow.refresh_target_once(page,flow.validate_config({}),Stop())
    assert calls==['reload']
    snap['selected']=['H-11']
    with pytest.raises(ValueError):
        flow.refresh_target_once(page,flow.validate_config({}),Stop())
    assert calls==['reload']


def test_default_has_no_deadline():
    assert flow.validate_config({})['timeout']==0


def test_read_failure_waits_until_context_recovers():
    calls=[]
    def evaluate(_):
        calls.append(1)
        if len(calls) < 4:
            raise TimeoutError('execution context was destroyed')
        return {'selected':[], 'url':flow.HOME_URL}
    stop=Stop()
    updates=[]
    snapshot=flow.read_snapshot(SimpleNamespace(evaluate=evaluate, is_closed=lambda:False), stop, updates.append)
    assert snapshot['url']==flow.HOME_URL
    assert stop.delays==[3,4,5]
    assert updates[0]['status']=='recovering'


def test_read_recovery_stop_interrupts():
    stop=Stop()
    def evaluate(_):
        stop.stopped=True
        raise TimeoutError('temporary')
    with pytest.raises(flow.FlowStopped):
        flow.read_snapshot(SimpleNamespace(evaluate=evaluate,is_closed=lambda:False), stop)


def test_read_recovery_does_not_loop_on_closed_tab():
    def evaluate(_):
        raise TimeoutError('closed')
    with pytest.raises(ValueError,match='分頁已關閉'):
        flow.read_snapshot(SimpleNamespace(evaluate=evaluate,is_closed=lambda:True),Stop())


def test_navigation_and_read_failure_both_recover(monkeypatch):
    attempts=[]
    reads=[]
    def enter(*args):
        attempts.append(1)
        if len(attempts)==1:
            raise TimeoutError('navigation')
        return True
    def evaluate(_):
        reads.append(1)
        if len(reads)==1:
            raise TimeoutError('destroyed context')
        return {'url':flow.HOME_URL,'selected':[], 'modal':'', 'movie_options':[[],[],[],[]]}
    monkeypatch.setattr(flow,'enter_target_once',enter)
    assert flow.enter_target(SimpleNamespace(evaluate=evaluate,is_closed=lambda:False),flow.validate_config({}),Stop())
    assert len(attempts)==2 and len(reads)==2
