from datetime import datetime

import pytest

from thsr_bot.core import BookingConfig, TAIPEI, calendar_label, choose_train, parse_train, query_time

NOW = datetime(2026, 9, 21, 10, tzinfo=TAIPEI)


def config(**kwargs):
    return BookingConfig.from_dict({'date': '2026-09-22', **kwargs}, now=NOW)


@pytest.mark.parametrize('change', [
    {'origin': '台南', 'destination': '台南'}, {'origin': '臺北'},
    {'date': '2026-09-20'}, {'date': '2026-02-30'},
    {'adults': 0}, {'adults': 10, 'children': 1}, {'adults': True},
    {'max_minutes': 1.5}, {'interval_seconds': 0}, {'max_attempts': 101},
    {'latest': '07:00'}, {'earliest': '25:00'}, {'cabin': 'free'},
    {'seat': 'front'}, {'train_numbers': 'foo'}, {'train_numbers': '12345'},
    {'start_at': '2026-09-21T09:00'}, {'start_at': '2026-09-23T00:00'},
    {'identity_number': 'must never persist'}, {'date': None},
])
def test_rejects_invalid_or_unknown_settings(change):
    with pytest.raises(ValueError):
        config(**change)


def test_train_priority_and_timezone():
    c = config(train_numbers='123，0621 123', start_at='2026-09-21T23:59')
    assert c.train_numbers == '0123,0621'
    assert c.scheduled_at.utcoffset().total_seconds() == 8 * 3600
    assert BookingConfig.from_dict(c.as_dict(), now=NOW) == c


@pytest.mark.parametrize(('raw', 'expected'), [('08:29', '08:00'), ('13:59', '13:30'), ('02:00', '00:30'), ('00:00', '00:00')])
def test_query_time_uses_official_half_hour_options(raw, expected):
    assert query_time(raw) == expected


def test_calendar_year_boundary():
    assert calendar_label('2027-01-01') == '一月 1, 2027'


def test_parse_and_choose_only_matching_available_trains():
    trains = [parse_train(0, '車次 0621 08:05 09:45'), parse_train(1, '車次 0615 08:30 10:10'),
              parse_train(2, '車次 0623 08:40 10:20 已售完'),
              parse_train(3, '車次 0617 08:15 09:55', disabled=True)]
    assert choose_train(trains, config(earliest='08:10')).number == '0615'
    assert choose_train(trains, config(train_numbers='621,615')).number == '0621'
    assert choose_train(trains, config(train_numbers='623')) is None
    assert choose_train(trains, config(earliest='08:31')) is None


def test_ambiguous_rows_and_numbers_are_not_train_evidence():
    assert parse_train(0, '0621 08:05 09:45 1490') is None
    assert parse_train(0, '06:21 08:05 09:45') is None
    assert parse_train(0, '無車次資訊 08:05 09:45') is None
    assert parse_train(0, '0621 08:05 09:45').number == '0621'
