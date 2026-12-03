"""Small fixtures based on the inspected public page; all HTTP is mocked."""
from datetime import datetime

import httpx
import pytest

from .core import TAIPEI
from .monitor import MonitorCancelled, MonitorConfig, MonitorError
from .third_party import SOURCE_URL, ThirdPartyClient, parse

NOW = datetime(2026, 9, 26, 7, 0, tzinfo=TAIPEI)
DAY = '2026-09-26'
CONFIG = MonitorConfig()


def train(number='1607', departure='07:21', standard='已滿車', business='尚有餘位', destination='左營'):
    return f'''<div class="accordion-item">
      <h2 class="accordion-header"><button class="accordion-button fw-medium collapsed">
      [南下] {number} 台北 Taipei - 左營 Zuoying {departure}</button></h2>
      <div class="accordion-collapse collapse"><div class="accordion-body">
      <table class="table table-striped"><thead><tr>
      <th>停靠站</th><th>普通對號座</th><th>商務對號座</th></tr></thead><tbody>
      <tr><td>ZUY{destination}Zuoying</td><td><span class="label label-danger">{standard}</span></td>
      <td><span class="label label-success">{business}</span></td></tr>
      </tbody></table></div></div></div>'''


def page(*items, marker='09-26'):
    return f'''<!DOCTYPE html><html><head><title>高鐵剩餘對號座位查詢</title>
      <script type="application/ld+json">{{"dateModified":"2026-09-26 07:00:00"}}</script>
      </head><body><ul><li class="active"><a href="{SOURCE_URL}?station=1000">台北</a></li></ul>
      <!-- <h3>出發日：{marker}</h3> -->
      <div class="accordion">{''.join(items) or train()}</div></body></html>'''


def test_real_structure_is_stop_reference_not_confirmed_od():
    observation = parse(page(), CONFIG, DAY, NOW)
    assert observation.source_date_hint == '09-26'
    assert observation.source_updated is None
    assert observation.source_url == SOURCE_URL + '?station=1000'
    row = observation.rows[0]
    assert (row['train_no'], row['departure'], row['arrival']) == ('1607', '07:21', '—')
    assert (row['standard'], row['business']) == ('X', 'O')
    assert not row['available'] and not row['reported_available']
    assert '全程餘位未確認' in row['status']
    assert row['source_updated'] is None


@pytest.mark.parametrize('label,code,reported', [('尚有餘位', 'O', True), ('即將滿車', 'L', True), ('已滿車', 'X', False), ('新增未知標籤', 'unknown', False), ('', 'unknown', False)])
def test_status_labels_and_unknown_are_not_soldout(label, code, reported):
    row = parse(page(train(standard=label)), CONFIG, DAY, NOW).rows[0]
    assert row['standard'] == code
    assert row['reported_available'] is reported
    assert row['available'] is False


def test_business_selection_and_train_time_filters():
    config = MonitorConfig(cabin='business', train_numbers='0609', earliest='08:00', latest='09:00')
    observation = parse(page(train(), train('609', '08:21'), train('0613', '09:21')), config, DAY, NOW)
    assert len(observation.rows) == 1
    assert observation.rows[0]['train_no'] == '0609'
    assert observation.rows[0]['reported_available']


def test_departed_and_no_destination_are_not_soldout():
    assert parse(page(train(departure='06:59')), CONFIG, DAY, NOW).rows == []
    assert parse(page(train(destination='台南')), CONFIG, DAY, NOW).rows == []


@pytest.mark.parametrize('marker', ['09-25', '09-27', '2025-09-26', 'unknown'])
def test_missing_or_contradictory_date_is_rejected(marker):
    with pytest.raises(MonitorError, match='日期'):
        parse(page(marker=marker), CONFIG, DAY, NOW)


def test_page_modified_time_never_substitutes_for_departure_date():
    with pytest.raises(MonitorError, match='乘車日期'):
        parse(page().replace('出發日：09-26', 'lastModified：2026-09-26'), CONFIG, DAY, NOW)


@pytest.mark.parametrize('html,match', [
    ('captcha or blocked', '未回傳'),
    (page().replace('station=1000', 'station=1010'), '查詢站'),
    (page().replace('accordion-item', 'new-design-item'), '缺少班次表'),
    (page().replace('普通對號座', '全新表頭'), '格式已變更'),
    (page().replace('<table ', '<div ').replace('</table>', '</div>'), '缺少停靠站'),
    (page().replace('07:21', '27:21'), '格式不符'),
    (page(train(), train()), '重複車次'),
])
def test_structure_changes_fail_closed(html, match):
    with pytest.raises(MonitorError, match=match):
        parse(html, CONFIG, DAY, NOW)


def test_missing_cell_is_unknown_not_available():
    html = page().replace('<td><span class="label label-success">尚有餘位</span></td>', '')
    row = parse(html, MonitorConfig(cabin='business'), DAY, NOW).rows[0]
    assert row['business'] == 'unknown'
    assert not row['reported_available']


def test_cross_day_is_rejected_before_request():
    requests = []
    with_client = ThirdPartyClient(transport=httpx.MockTransport(lambda r: requests.append(r)), clock=lambda: NOW)
    with pytest.raises(MonitorError, match='跨日'):
        with_client.fetch(CONFIG, '2026-09-25')
    assert requests == []
    with_client.close()


def test_client_only_public_get_and_cancel():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=page())

    client = ThirdPartyClient('unused-id', 'unused-secret', transport=httpx.MockTransport(handler), clock=lambda: NOW)
    assert len(client.fetch(CONFIG, DAY).rows) == 1
    assert len(requests) == 1
    request = requests[0]
    assert request.method == 'GET'
    assert str(request.url) == SOURCE_URL + '?station=1000'
    assert 'authorization' not in request.headers
    client.cancelled = lambda: True
    with pytest.raises(MonitorCancelled):
        client.fetch(CONFIG, DAY)
    assert len(requests) == 1
    client.close()


@pytest.mark.parametrize('status', [302, 403, 429, 500])
def test_http_errors_and_redirects_are_safe(status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, text='private diagnostic', headers={'Location': 'https://example.com'})

    client = ThirdPartyClient(transport=httpx.MockTransport(handler), clock=lambda: NOW)
    with pytest.raises(MonitorError) as raised:
        client.fetch(CONFIG, DAY)
    assert 'private diagnostic' not in str(raised.value)
    assert len(requests) == 1
    client.close()


def test_response_after_stop_is_discarded():
    def handler(request):
        client.cancelled = lambda: True
        return httpx.Response(200, text=page())

    client = ThirdPartyClient(transport=httpx.MockTransport(handler), clock=lambda: NOW)
    with pytest.raises(MonitorCancelled):
        client.fetch(CONFIG, DAY)
    client.close()
