from copy import deepcopy
import json

import pytest

from skcinemas_bot.flow import RELOAD_JS, choose_seats, drive, official_url, target_matches, validate_config


TARGET = dict(movie='測試電影', cinema='台北', date='2026-09-27', time='18:30', screen='1廳', format='2D')


def seat(column=0, *, area=1, row_index=1, available=True, checked=False):
    return dict(key=f'{area}:{row_index}:{column}', index=column, area=area,
                row_index=row_index, row=str(row_index), column=column,
                number=str(20-column), x=column*30, y=row_index*30, width=25,
                raw_position=json.dumps(dict(position=dict(areaNumber=area, rowIndex=row_index, columnIndex=column), status=0, seatStyle=0)),
                ordinary=True, available=available, checked=checked)


def snapshot(seats=None):
    seats = [] if seats is None else seats
    selected = [s['key'] for s in seats if s['checked']]
    return dict(url='https://www.skcinemas.com/Booking/Booking', target=deepcopy(TARGET),
                ready_state='complete', seats=seats, selected=selected,
                selected_count=len(selected), modals=[], seat_map=True, next_visible=True,
                available=sum(s['available'] for s in seats))


class Stop:
    def __init__(self, stopped=False, on_wait=None):
        self.stopped = stopped
        self.on_wait = on_wait
        self.waits = []

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        self.waits.append(seconds)
        if self.on_wait:
            self.on_wait(self)
        return self.stopped


class Page:
    def __init__(self, *states, click_error=False):
        self.states = list(states)
        self.clicks = []
        self.reloads = []
        self.click_error = click_error
        self.selector = None
        self.index = None

    def evaluate(self, script, arg=None):
        value = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if isinstance(value, Exception):
            raise value
        if script == RELOAD_JS:
            allowed = (target_matches(value, arg) and value['ready_state'] == 'complete'
                       and not value['selected'] and not value['selected_count'] and not value['modals'])
            if allowed:
                self.reloads.append(arg)
            return allowed
        return deepcopy(value)

    def locator(self, selector):
        self.selector = selector
        return self

    def nth(self, index):
        self.index = index
        return self

    def click(self, **kwargs):
        self.clicks.append((self.selector, self.index))
        if self.click_error:
            raise TimeoutError('ambiguous click')

    def reload(self, **kwargs):
        self.reloads.append(kwargs)

    def is_closed(self):
        return False


def run(page, stop=None, **overrides):
    events = []
    config = validate_config(dict(target=TARGET, **overrides))
    result = drive(page, config, stop or Stop(), events.append)
    assert events[-1] == result
    return result


@pytest.mark.parametrize('update', [dict(count=True), dict(count=0), dict(count=5),
    dict(count=1.0), dict(interval=2), dict(interval=301), dict(interval=False),
    dict(timeout=-1), dict(timeout=7201), dict(timeout=float('nan')),
    dict(mode='random'), dict(auto_next='false'), dict(preferred_row='1;click'),
    dict(unexpected=True)])
def test_strict_config(update):
    with pytest.raises(ValueError):
        validate_config(dict(target=TARGET, **update))


@pytest.mark.parametrize('field', TARGET)
def test_every_target_field_required_and_matched(field):
    bad = dict(TARGET)
    bad.pop(field)
    with pytest.raises(ValueError):
        validate_config(dict(target=bad))
    current = snapshot()
    assert target_matches(current, TARGET)
    current['target'][field] += ' changed'
    assert not target_matches(current, TARGET)


@pytest.mark.parametrize('field,value', [('date', '2026-02-30'), ('time', '24:00'), ('time', '8:30')])
def test_invalid_target_date_time(field, value):
    with pytest.raises(ValueError):
        validate_config(dict(target=dict(TARGET, **{field: value})))


@pytest.mark.parametrize('url', ['http://www.skcinemas.com/Booking/Booking',
    'https://www.skcinemas.com.evil.test/Booking/Booking',
    'https://user@www.skcinemas.com/Booking/Booking', 'https://www.skcinemas.com:444/Booking/Booking'])
def test_wrong_origin(url):
    assert not official_url(url)
    assert not target_matches(dict(snapshot(), url=url), TARGET)


@pytest.mark.parametrize('seats', [[seat(0), seat(2)], [seat(0), seat(1, area=2)],
    [seat(0), seat(1, row_index=2)], [seat(0), seat(1, available=False)],
    [seat(0), seat(1, checked=True)]])
def test_contiguous_group_cannot_cross_gap_area_row_or_unavailable(seats):
    assert choose_seats(seats, 2) == []


def test_reverse_physical_numbers_are_adjacent_by_vista_column():
    seats = [seat(0), seat(1)]
    assert choose_seats(seats, 2) == seats


def test_manual_does_not_select_or_reload_and_stops():
    page = Page(snapshot([seat()]))
    stop = Stop(on_wait=lambda event: setattr(event, 'stopped', True))
    assert run(page, stop, mode='manual')['status'] == 'stopped'
    assert not page.clicks and not page.reloads


def test_manual_complete_hands_off():
    page = Page(snapshot([seat(checked=True)]))
    assert run(page, mode='manual')['status'] == 'handoff'
    assert not page.clicks and not page.reloads


def test_existing_selection_never_reloaded_or_overwritten():
    page = Page(snapshot([seat(checked=True)]))
    assert run(page)['status'] == 'needs_attention'
    assert not page.clicks and not page.reloads


def test_user_selection_during_wait_prevents_reload():
    page = Page(snapshot(), snapshot([seat(checked=True)]))
    assert run(page)['status'] == 'needs_attention'
    assert not page.clicks and not page.reloads


def test_login_modal_hands_off():
    page = Page(dict(snapshot(), modals=[dict(id='login-modal', text='會員登入')]))
    assert run(page)['status'] == 'login_required'
    assert not page.clicks and not page.reloads


def test_ambiguous_seat_click_never_retried():
    page = Page(snapshot([seat()]), click_error=True)
    assert run(page)['status'] == 'needs_attention'
    assert len(page.clicks) == 1 and not page.reloads


def test_verified_selection_hands_off_without_submit_by_default():
    page = Page(snapshot([seat()]), snapshot([seat()]), snapshot([seat(checked=True)]))
    assert run(page)['status'] == 'handoff'
    position = json.dumps(seat()['raw_position'], ensure_ascii=False)
    assert page.clicks == [(f'#seat_map_windows .seat-item.bg-white[data-position={position}]', None)]
    assert not page.reloads


def test_ambiguous_submit_never_retried():
    page = Page(snapshot([seat(checked=True)]), click_error=True)
    assert run(page, mode='manual', auto_next=True)['status'] == 'needs_attention'
    assert page.clicks == [('#sumbit', None)]
    assert not page.reloads


def test_stop_before_start_does_nothing():
    page = Page()
    assert run(page, Stop(stopped=True))['status'] == 'stopped'
    assert not page.clicks and not page.reloads


def test_stop_during_refresh_wait_prevents_reload():
    page = Page(snapshot())
    stop = Stop(on_wait=lambda event: setattr(event, 'stopped', True))
    assert run(page, stop)['status'] == 'stopped'
    assert not page.clicks and not page.reloads


def test_exact_cinema_notice_dismissed_once():
    notice = dict(id='cinemaNameModal', text='提醒 你現在所訂購為 ⌈新光影城台北⌋ 電影票 確定')
    page = Page(dict(snapshot(), modals=[notice]), snapshot([seat(checked=True)]))
    assert run(page)['status'] == 'needs_attention'
    assert page.clicks == [('#cinemaNameModal button[data-bs-dismiss="modal"]', None)]


@pytest.mark.parametrize('modal', [
    dict(id='cinemaNameModal', text='提醒 你現在所訂購為 ⌈新光影城台南⌋ 電影票 確定'),
    dict(id='cinemaNameModal', text='提醒 發生錯誤 確定'),
    dict(id='otherModal', text='提醒 你現在所訂購為 ⌈新光影城台北⌋ 電影票 確定'),
])
def test_other_notices_are_not_dismissed(modal):
    page = Page(dict(snapshot(), modals=[modal]))
    assert run(page)['status'] == 'needs_attention'
    assert not page.clicks and not page.reloads


@pytest.mark.parametrize('change', [dict(x=400), dict(y=100)])
def test_physical_aisle_or_vertical_gap_breaks_group(change):
    assert choose_seats([seat(0), dict(seat(1), **change)], 2) == []


def test_selection_arriving_at_atomic_reload_guard_blocks_refresh():
    page = Page(snapshot(), snapshot(), snapshot([seat(checked=True)]))
    assert run(page)['status'] == 'needs_attention'
    assert not page.reloads


def test_verified_empty_page_can_refresh_once_then_stop():
    page = Page(snapshot(), snapshot(), snapshot())
    stop = Stop(on_wait=lambda event: setattr(event, 'stopped', len(event.waits) == 2))
    assert run(page, stop)['status'] == 'stopped'
    assert len(page.reloads) == 1


def test_seat_identity_does_not_depend_on_snapshot_index():
    fresh = dict(seat(), index=55)
    page = Page(snapshot([seat()]), snapshot([fresh]), snapshot([seat(checked=True)]))
    assert run(page)['status'] == 'handoff'
    position = json.dumps(fresh['raw_position'], ensure_ascii=False)
    assert page.clicks == [(f'#seat_map_windows .seat-item.bg-white[data-position={position}]', None)]


def late_cinema_notice():
    return dict(snapshot(), modals=[dict(id='cinemaNameModal',
        text='提醒 你現在所訂購為 ⌈新光影城台北⌋ 電影票 確定')])


@pytest.mark.parametrize('arrival', ['after_wait', 'atomic_guard'])
def test_late_known_notice_resumes_waiting_after_single_dismiss(arrival):
    notice = late_cinema_notice()
    states = ([snapshot(), notice, notice, snapshot()] if arrival == 'after_wait'
              else [snapshot(), snapshot(), notice, notice, notice, snapshot()])
    page = Page(*states)
    stop = Stop(on_wait=lambda event: setattr(event, 'stopped', len(event.waits) == 3))
    assert run(page, stop)['status'] == 'stopped'
    assert page.clicks == [('#cinemaNameModal button[data-bs-dismiss="modal"]', None)]
    assert not page.reloads
    assert stop.waits == [5, 0.3, 5]


@pytest.mark.parametrize('arrival', ['after_wait', 'atomic_guard'])
@pytest.mark.parametrize('condition', ['wrong_cinema', 'selected', 'unknown', 'target_changed', 'loading'])
def test_late_notice_requires_exact_safe_identity(arrival, condition):
    notice = late_cinema_notice()
    if condition == 'wrong_cinema':
        notice['modals'][0]['text'] = notice['modals'][0]['text'].replace('台北', '台南')
    elif condition == 'selected':
        notice.update(selected=['1:1:0'], selected_count=1)
    elif condition == 'unknown':
        notice['modals'][0]['id'] = 'unknownModal'
    elif condition == 'target_changed':
        notice['target']['time'] = '19:30'
    else:
        notice['ready_state'] = 'loading'
    states = ([snapshot(), notice] if arrival == 'after_wait'
              else [snapshot(), snapshot(), notice, notice])
    page = Page(*states)
    assert run(page)['status'] == 'needs_attention'
    assert not page.clicks and not page.reloads
