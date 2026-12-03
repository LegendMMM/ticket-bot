from urllib.parse import urlencode

import pytest

from ticket_bot.miramar_takeover.models import MiramarConfig, official_url, parse_sale_time, ticket_identity
from ticket_bot.miramar_takeover.flow import select_target

URL = "https://www.miramarcinemas.tw/Booking/TicketType?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203"


def test_valid_config_roundtrip():
    cfg = MiramarConfig.from_dict({"target_url": URL, "anchor": "g12"})
    assert cfg.anchor == "G12"
    assert MiramarConfig.from_dict(cfg.to_dict()) == cfg
    assert ticket_identity(URL)["session"] == "437203"


@pytest.mark.parametrize("url", [
    URL.replace("https:", "http:"), URL.replace("www.miramarcinemas.tw", "www.miramarcinemas.tw.evil.test"),
    URL.replace("www.miramarcinemas.tw", "x@www.miramarcinemas.tw"),
    URL.replace("www.miramarcinemas.tw", "www.miramarcinemas.tw:9444"),
    URL + "&session=437204", URL + "&redirect=https://evil.test", URL + "#anything",
    URL.replace("437203", "-1"), URL.replace("ee9dbefb-9630-43cb-9dd3-545306006663", "script"),
    URL.replace("TicketType", "Confirm"), "file:///C:/private", "https://[bad",
])
def test_only_unambiguous_official_ticket_urls(url):
    with pytest.raises(ValueError):
        MiramarConfig(target_url=url)


@pytest.mark.parametrize("changes", [
    {"ticket_count": True}, {"ticket_count": 0}, {"ticket_count": 7}, {"ticket_count": "1"},
    {"ticket_type": " "}, {"wait_seconds": 0}, {"wait_seconds": float("nan")},
    {"wait_seconds": True}, {"allow_split": "false"},
    {"seat_mode": "payment"}, {"anchor": "G12", "seat_mode": "first"},
    {"anchor": "G12", "seat_mode": "manual"}, {"anchor": "<script>"},
    {"sale_time": "tomorrow"}, {"cdp_url": "http://127.0.0.1:9222"},
])
def test_invalid_config_rejected(changes):
    with pytest.raises(ValueError):
        MiramarConfig.from_dict({"target_url": URL, **changes})


def test_sale_time_without_offset_means_taiwan():
    assert parse_sale_time("2026-09-21T12:00").isoformat() == "2026-09-21T12:00:00+08:00"
    assert parse_sale_time("2026-09-21T04:00:00+00:00").hour == 12


def test_url_query_order_normalized():
    query = urlencode({"session": "437203", "id": "ee9dbefb-9630-43cb-9dd3-545306006663"})
    assert MiramarConfig(target_url=URL.split("?")[0] + "?" + query).target_url == URL


def target(url=URL, ws="ws://127.0.0.1:9444/devtools/page/abc"):
    return {"id": "abc", "type": "page", "url": url, "webSocketDebuggerUrl": ws}


def test_target_selection_never_falls_back_to_unrelated_tab():
    with pytest.raises(ValueError):
        select_target([target("https://example.com/?site=www.miramarcinemas.tw")])
    with pytest.raises(ValueError):
        select_target([target(), target()])
    assert select_target([target("https://example.com"), target()]).endswith("/abc")


@pytest.mark.parametrize("ws", [
    "ws://127.0.0.1:9333/devtools/page/abc", "ws://evil.test:9444/devtools/page/abc",
    "ws://127.0.0.1:9444/devtools/page/other", "ws://127.0.0.1:9444/devtools/browser/abc",
    "ws://user@127.0.0.1:9444/devtools/page/abc", "ws://127.0.0.1:9444/devtools/page/abc?x=1",
])
def test_cdp_endpoint_restricted(ws):
    with pytest.raises(ValueError):
        select_target([target(ws=ws)])


def test_official_domain_requires_exact_host():
    assert official_url("https://www.miramarcinemas.tw/Member/Login")
    assert not official_url("https://miramarcinemas.tw.evil.test/")


def test_legacy_wait_limit_is_ignored_and_not_saved():
    cfg = MiramarConfig.from_dict({'target_url': URL, 'max_wait_seconds': 7200})
    assert 'max_wait_seconds' not in cfg.to_dict()
