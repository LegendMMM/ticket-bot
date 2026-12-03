from copy import deepcopy
import threading

import pytest

from skcinemas_bot.checkout import continue_checkout

TARGET = dict(movie='測試電影', cinema='台北', date='2026-09-27', time='18:30', screen='1廳', format='2D')
CONFIG = dict(target=TARGET, count=2, ticket_name='全票')
SEATS = ['1-20', '1-19']


def state(stage='Step1', count=0):
    return dict(url=f'https://www.skcinemas.com/Booking/{stage}', ready_state='complete',
        target=TARGET, seat_count=2, seats=SEATS, ticket_count=count,
        tickets=[dict(name='全票', code='A', category='B', count=count, visible=True)],
        foods=[0], modals=[], pay_visible=stage == 'Last', ticket_next=True, food_next=True)


class Page:
    def __init__(self, states, fail=False):
        self.states = states
        self.clicks = []
        self.fail = fail

    def evaluate(self, script):
        value = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if isinstance(value, Exception):
            raise value
        return deepcopy(value)

    def is_closed(self):
        return False

    def locator(self, selector):
        self.selector = selector
        return self

    def filter(self, **kwargs):
        return self

    def click(self, **kwargs):
        self.clicks.append(self.selector)
        if self.fail:
            raise TimeoutError('ambiguous')


class Stop:
    def __init__(self, stopped=False):
        self.stopped = stopped

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        return self.stopped


def run(page, stop=None):
    return continue_checkout(page, CONFIG, SEATS, stop or Stop(),
        lambda status, message, **extra: dict(status=status, message=message, **extra))


def pipeline():
    return [state(), state(), state(count=1), state(count=2),
            state('Step3', 2), state('Step3', 2), state('Last', 2), state('Last', 2)]


def test_complete_pipeline_stops_at_payment():
    page = Page(pipeline())
    assert run(page)['status'] == 'awaiting_payment'
    assert len(page.clicks) == 4
    assert not any('pay' in value for value in page.clicks)


@pytest.mark.parametrize('change', [dict(seat_count=1), dict(seats=['1-20']),
    dict(target=dict(TARGET, cinema='台南')), dict(ticket_count=1),
    dict(tickets=[dict(name='愛心全票', code='A', category='B', count=0, visible=True)]),
    dict(tickets=state()['tickets']*2), dict(url='https://www.skcinemas.com/Booking/Unsupported')])
def test_bad_initial_identity_ticket_or_stage_never_clicked(change):
    page = Page([dict(state(), **change)])
    assert run(page)['status'] == 'needs_attention'
    assert not page.clicks


def test_preexisting_food_stops_before_food_submit():
    states = pipeline()
    states[5]['foods'] = [1]
    page = Page(states)
    assert run(page)['status'] == 'needs_attention'
    assert len(page.clicks) == 3


def test_count_changed_by_user_stops_before_second_increment():
    states = pipeline()
    states[2]['ticket_count'] = 2
    page = Page(states)
    assert run(page)['status'] == 'needs_attention'
    assert len(page.clicks) == 1


def test_wrong_stage_before_increment_stops():
    page = Page([state(), state('Step3')])
    assert run(page)['status'] == 'needs_attention'
    assert not page.clicks


def test_stop_does_not_click():
    page = Page([state()])
    assert run(page, Stop(True))['status'] == 'stopped'
    assert not page.clicks


def test_ambiguous_click_is_not_retried():
    page = Page([state()], fail=True)
    assert run(page)['status'] == 'needs_attention'
    assert len(page.clicks) == 1


def test_final_ticket_category_change_prevents_submit():
    states = pipeline()
    states[3]['tickets'][0]['category'] = 'OTHER'
    page = Page(states)
    assert run(page)['status'] == 'needs_attention'
    assert page.clicks == ['.increase-button', '.increase-button']


def test_missing_food_controls_prevents_skip():
    states = pipeline()
    states[5]['foods'] = []
    page = Page(states)
    assert run(page)['status'] == 'needs_attention'
    assert len(page.clicks) == 3


@pytest.mark.parametrize('transition_index', [0, 4, 6])
def test_navigation_context_destroyed_retries_read_only(transition_index):
    states = pipeline()
    states.insert(transition_index, RuntimeError('Execution context was destroyed'))
    page = Page(states)
    assert run(page)['status'] == 'awaiting_payment'
    assert page.clicks == ['.increase-button', '.increase-button',
        'button.submit[data-api-url="/Booking/SetTicket"]',
        '#submit[data-api-url="/Booking/SetConcessions"][data-action="/Booking/Last"]']


def test_old_seat_page_transient_modal_waits_without_dismiss_or_resubmit():
    old = state('Booking')
    old['modals'] = [dict(id='transition-modal', text='處理中')]
    page = Page([old, *pipeline()])
    assert run(page)['status'] == 'awaiting_payment'
    assert page.clicks == ['.increase-button', '.increase-button',
        'button.submit[data-api-url="/Booking/SetTicket"]',
        '#submit[data-api-url="/Booking/SetConcessions"][data-action="/Booking/Last"]']


@pytest.mark.parametrize('index,click_count', [(0, 0), (1, 0), (4, 3), (5, 3), (6, 4), (7, 4)])
def test_destination_or_preaction_modal_stops_without_dismiss(index, click_count):
    states = pipeline()
    states[index]['modals'] = [dict(id='warning', text='請確認')]
    page = Page(states)
    assert run(page)['status'] == 'needs_attention'
    assert len(page.clicks) == click_count
    assert not any('dismiss' in selector for selector in page.clicks)


def test_local_dom_three_page_pipeline():
    playwright = pytest.importorskip('playwright.sync_api')
    summary = '''<div><h5>測試電影</h5><p class="lh-1">影城：台北</p>
      <p class="lh-1">規格：2D</p><p class="lh-1">影廳：1廳</p>
      <p class="lh-1">場次：2026/09/27</p></div>
      <p>座位 <span class="seat-count">2</span></p><p>1-20 1-19</p>'''
    pages = {
      'Step1': summary + '''<span class="ticket-count">0</span><div class="ticket_type ticket">
        <span class="number-title" data-ticket-name="全票" data-ticket-type-code="A" data-ticket-category-code="B">0</span>
        <button class="increase-button" onclick="document.querySelector('.number-title').textContent=++window.n;document.querySelector('.ticket-count').textContent=n">+</button></div>
        <button class="submit" data-api-url="/Booking/SetTicket" onclick="location.href='/Booking/Step3'">next</button><script>window.n=0</script>''',
      'Step3': summary + '''<span class="ticket-count">2</span><span class="number-title">0</span>
        <button id="submit" data-api-url="/Booking/SetConcessions" data-action="/Booking/Last" onclick="location.href='/Booking/Last'">next</button>''',
      'Last': summary + '''<span class="ticket-count">2</span><button id="pay-now-button" data-api-url="/Booking/Pay"
        onclick="window.paymentClicked=true">立即付款</button>''',
    }
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True)
        except playwright.Error as exc:
            pytest.skip(str(exc))
        try:
            page = browser.new_page()
            seen = []
            def fulfill(route):
                stage = route.request.url.rsplit('/', 1)[-1]
                seen.append(stage)
                route.fulfill(content_type='text/html; charset=utf-8', body=pages[stage])
            page.route('**/*', fulfill)
            page.goto('https://www.skcinemas.com/Booking/Step1')
            result = run(page, threading.Event())
            assert result['status'] == 'awaiting_payment'
            assert seen == ['Step1', 'Step3', 'Last']
            assert page.evaluate('window.paymentClicked === true') is False
        finally:
            browser.close()
