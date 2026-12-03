"""Real browser tests with completely local, intercepted official-page fixtures.

Fixtures mirror observed first-page DOM; result pages are representative fixtures,
not evidence of a successfully completed live reservation.
"""
from contextlib import contextmanager

import pytest
from playwright.sync_api import sync_playwright

from thsr_bot.core import HOME, STATIONS, BookingConfig, choose_train
from thsr_bot.runner import Cancelled, NeedsAttention, OfficialPage, chrome_executable


def select(name, choices, id=''):
    options = ''.join(f'<option value="{value}">{label}</option>' for value, label in choices)
    return f'<select name="{name}" id="{id}">{options}</select>'


def search_fixture():
    stations = [(str(i + 1), name) for i, name in enumerate(STATIONS)]
    controls = [
        select('tripCon:typesoftrip', [('0', '單程'), ('1', '去回程')], 'BookingS1Form_tripCon_typesoftrip'),
        select('trainCon:trainRadioGroup', [('0', '標準'), ('1', '商務')], 'BookingS1Form_trainCon_trainRadioGroup'),
        select('seatCon:seatRadioGroup', [('0', '無'), ('1', '窗'), ('2', '道')], 'BookingS1Form_seatCon_seatRadioGroup'),
        select('selectStartStation', stations, 'BookingS1Form_selectStartStation'),
        select('selectDestinationStation', stations, 'BookingS1Form_selectDestinationStation'),
        select('toTimeTable', [('800A', '08:00'), ('830A', '08:30')]),
        select('trainTypeContainer:typesoftrain', [('0', '所有車次'), ('1', '早鳥')]),
    ]
    for i, suffix in enumerate('FH WEP'.replace(' ', '')):
        controls.append(select(f'ticketPanel:rows:{i}:ticketAmount', [(f'{n}{suffix}', str(n)) for n in range(11)]))
    return '''<!doctype html><meta charset="utf-8"><button id="cookieAccpetBtn" onclick="this.remove()">我同意</button>
    <form id="BookingS1Form" onsubmit="event.preventDefault();document.body.dataset.submitted='yes'">
    ''' + ''.join(controls) + '''
    <input type="hidden" id="toTimeInputField"><input readonly onclick="document.querySelector('.flatpickr-calendar').classList.add('open')">
    <input type="radio" name="bookingMethod" value="radio31" checked>
    <input type="radio" name="bookingMethod" value="radio33">
    <input name="toTrainIDInputField"><input id="securityCode">
    <input type="submit" id="SubmitButton" value="開始查詢"></form>
    <div class="flatpickr-calendar" style="display:none">
    <div class="flatpickr-month"><span class="cur-month">九月</span><input class="cur-year" value="2026"></div>
    <span class="flatpickr-next-month" onclick="document.querySelector('.cur-month').innerText='十月';document.querySelector('.flatpickr-day').setAttribute('aria-label','十月 1, 2026')">下一月</span>
    <span class="flatpickr-day" aria-label="九月 22, 2026" onclick="this.classList.add('selected');document.querySelector('#toTimeInputField + input').value=this.getAttribute('aria-label').startsWith('十月')?'10/01 (四)':'09/22 (二)';this.parentElement.classList.remove('open')">22</span>
    </div><style>.flatpickr-calendar.open{display:block!important}</style>'''


RESULTS = '''<!doctype html><meta charset="utf-8">
<form id="BookingS2Form">
<div class="row"><input type="radio" name="train"><span>車次 0621 08:05 09:45 $1490</span></div>
<div class="row"><input type="radio" name="train" disabled><span>車次 0623 08:15 09:55 已售完</span></div>
<div class="row"><input type="radio" name="train"><span>車次 0625 08:35 10:15 $1490</span></div>
<button type="button" onclick="document.getElementById('BookingS2Form').id='BookingS3Form'">確認車次</button>
</form><div class="feedbackPanelERROR" hidden>無可售車次</div>'''


@pytest.fixture(scope='module')
def browser():
    with sync_playwright() as pw:
        instance = pw.chromium.launch(executable_path=chrome_executable(), headless=True)
        yield instance
        instance.close()


@contextmanager
def local_page(browser, html):
    context = browser.new_context()
    context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
    page = context.new_page()
    page.goto(HOME)
    page.set_default_timeout(1500)
    try:
        yield page, OfficialPage(page)
    finally:
        context.close()


def test_prepares_observed_form_and_only_submits_after_manual_code(browser):
    with local_page(browser, search_fixture()) as (page, adapter):
        c = BookingConfig(date='2026-09-22', children=1, earliest='08:19')
        adapter.prepare(c)
        assert page.locator('#toTimeInputField').input_value() == ''
        assert adapter.selected_date() == '九月 22, 2026'
        assert page.locator('#BookingS1Form_selectDestinationStation').input_value() == '12'
        assert page.locator('select[name="ticketPanel:rows:1:ticketAmount"]').input_value() == '1H'
        with pytest.raises(NeedsAttention, match='驗證碼'):
            adapter.submit_search()
        page.locator('#securityCode').fill('LOCAL-FIXTURE')
        assert adapter.submit_search()
        assert page.locator('body').get_attribute('data-submitted') == 'yes'


def test_changed_journey_is_not_submitted(browser):
    with local_page(browser, search_fixture()) as (page, adapter):
        adapter.prepare(BookingConfig(date='2026-09-22'))
        page.locator('#BookingS1Form_selectDestinationStation').select_option('7')
        page.locator('#securityCode').fill('LOCAL-FIXTURE')
        with pytest.raises(NeedsAttention, match='行程已被修改'):
            adapter.submit_search()
        assert page.locator('body').get_attribute('data-submitted') is None


def test_next_month_uses_visible_calendar_arrow(browser):
    with local_page(browser, search_fixture()) as (page, adapter):
        adapter.prepare(BookingConfig(date='2026-10-01'))
        assert adapter.selected_date() == '十月 1, 2026'


def test_disabled_date_is_not_forced(browser):
    html = search_fixture().replace('class="flatpickr-day"', 'class="flatpickr-day flatpickr-disabled"')
    with local_page(browser, html) as (page, adapter):
        with pytest.raises(NeedsAttention, match='尚未開放'):
            adapter.prepare(BookingConfig(date='2026-09-22'))
        assert page.locator('#toTimeInputField').input_value() == ''


def test_requested_train_rotates_in_priority_order(browser):
    with local_page(browser, search_fixture()) as (page, adapter):
        c = BookingConfig(date='2026-09-22', train_numbers='0621,0625')
        adapter.prepare(c, 1)
        assert page.locator('input[name="toTrainIDInputField"]').input_value() == '0625'
        assert page.locator('input[value="radio33"]').is_checked()


def test_results_filter_sold_out_and_only_confirm_train(browser):
    with local_page(browser, RESULTS) as (page, adapter):
        assert not adapter.no_seats()  # Hidden stale error must not erase current results.
        trains = adapter.candidates()
        assert len(trains) == 3 and trains[1] is None
        selected = choose_train(trains, BookingConfig(date='2026-09-22', earliest='08:10'))
        assert selected.number == '0625'
        adapter.select_train(selected)
        assert adapter.kind() == 'handoff'
        assert page.locator('input[type=radio]').nth(2).is_checked()


def test_changed_result_is_not_selected(browser):
    with local_page(browser, RESULTS) as (page, adapter):
        selected = adapter.candidates()[0]
        page.locator('.row').first.locator('span').evaluate("e=>e.textContent='車次 0999 08:05 09:45'")
        with pytest.raises(NeedsAttention, match='資料已更新'):
            adapter.select_train(selected)
        assert not page.locator('input[type=radio]').first.is_checked()


def test_cancellation_before_confirm_does_not_advance(browser):
    with local_page(browser, RESULTS) as (page, adapter):
        selected = adapter.candidates()[0]
        def stop_after_radio_check():
            if page.locator('input[type=radio]').first.is_checked():
                raise Cancelled
        adapter.check = stop_after_radio_check
        with pytest.raises(Cancelled):
            adapter.select_train(selected)
        assert page.locator('#BookingS2Form').is_visible()
