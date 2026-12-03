from copy import deepcopy
from urllib.parse import urlencode
import threading

import pytest

from in89_bot.flow import (DEFAULT_MOVIE, HOME_URL, choose_seats, official_url,
                           target_matches, validate_config, wait_option)


def snapshot():
    return {'url': 'https://www.in89cinemax.com/order_field.aspx?' + urlencode({
        'TheaterId': '17', 'select_movie': DEFAULT_MOVIE}),
        'summary': '嘉義影食匯\n放映版本： 2D IMAX(英語)\n選擇日期： 2026-09-27 (日)\n選擇場次： 13:40 - IMAX廳(5樓)'}


def seat(number, position=None, segment=0, available=True, row='H', checked=False):
    return dict(id=f'{row}-{number}', row=row, number=number, position=number if position is None else position,
                segment=segment, available=available, row_index=5, checked=checked)


@pytest.mark.parametrize('url', [HOME_URL.replace('https:', 'http:'),
    HOME_URL.replace('www.in89cinemax.com', 'www.in89cinemax.com.evil.test'),
    HOME_URL.replace('17', '18'), HOME_URL + '&TheaterId=18',
    HOME_URL.replace('www.', 'user@www.'), HOME_URL.replace('.com/', '.com:444/')])
def test_reject_wrong_origin_or_theater(url):
    assert not official_url(url)


def test_target_identity_requires_movie_date_time_and_format():
    config = validate_config({})
    assert target_matches(snapshot(), config)
    for key, value in [('movie', '復仇者聯盟 INFINITY VISION'), ('date', '2026-09-28'), ('time', '13:41')]:
        assert not target_matches(snapshot(), dict(config, **{key: value}))
    wrong = deepcopy(snapshot())
    wrong['summary'] = wrong['summary'].replace('IMAX廳', '一般廳')
    assert not target_matches(wrong, config)


def test_aisle_and_sold_seat_break_contiguous_group():
    seats = [seat(10, 0), seat(11, 1, segment=1), seat(12, 2, segment=1, available=False)]
    assert choose_seats(seats, 2) == []
    assert len(choose_seats(seats, 1)) == 1


def test_checked_seat_never_reused():
    assert choose_seats([seat(1, checked=True)], 1) == []


def test_reverse_numbering_and_preferred_row():
    seats = [seat(12, 0), seat(11, 1), seat(10, 2), seat(12, 0, row='J'), seat(11, 1, row='J')]
    group = choose_seats(seats, 2, 'J')
    assert [s['id'] for s in group] == ['J-12', 'J-11']


def test_physical_gap_and_number_gap_rejected():
    assert not choose_seats([seat(10, 0), seat(11, 2)], 2)
    assert not choose_seats([seat(10, 0), seat(12, 1)], 2)


@pytest.mark.parametrize('config', [{'count': 0}, {'count': True}, {'count': 1.5},
    {'interval': 0}, {'interval': float('nan')}, {'timeout': 7201},
    {'time': '25:00'}, {'date': '2026-02-30'}, {'auto_next': 'false'},
    {'preferred_row': 'H-11'}, {'movie': 'INFINITY VISION'}])
def test_invalid_config(config):
    with pytest.raises((ValueError, TypeError)):
        validate_config(config)


class OptionsPage:
    url = HOME_URL

    def evaluate(self, _):
        return {'movie_options': [[], [{'value': '1', 'text': 'movie', 'disabled': False},
                                      {'value': '2', 'text': 'movie', 'disabled': False}]]}


def test_ambiguous_option_stops_instead_of_first_match():
    with pytest.raises(ValueError, match='多個'):
        wait_option(OptionsPage(), 1, lambda text: text == 'movie', threading.Event())


def test_stop_interrupts_option_wait():
    stop = threading.Event()
    stop.set()
    assert wait_option(OptionsPage(), 1, lambda text: True, stop) is None
