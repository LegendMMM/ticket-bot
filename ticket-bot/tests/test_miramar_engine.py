from __future__ import annotations

import asyncio
import json

import pytest

from ticket_bot.browser.cdp_takeover import CDPError
from ticket_bot.miramar_takeover.engine import (
    CONFIRMATION_ALERT,
    CONFIRMATION_URL,
    REDIRECT_ALERT,
    REDIRECT_URL,
    MiramarCDPEngine,
    MiramarNavigationPending,
)


class FakeWebSocket:
    def __init__(self, responses=()):
        self.responses = list(responses)
        self.sent = []
        self.connected = False
        self.closed = False

    async def connect(self):
        self.connected = True

    async def close(self):
        self.closed = True

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def recv_text(self):
        if not self.responses:
            await asyncio.Event().wait()
        value = self.responses.pop(0)
        if isinstance(value, BaseException):
            raise value
        return json.dumps(value)


def alert(**changes):
    return {
        "method": "Page.javascriptDialogOpening",
        "params": {
            "type": "alert", "url": CONFIRMATION_URL, "message": CONFIRMATION_ALERT,
            **changes,
        },
    }


def engine_with(*responses):
    engine = MiramarCDPEngine()
    engine._ws = FakeWebSocket(responses)
    return engine, engine._ws


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["Cannot find context with specified id", "Execution context was destroyed."])
async def test_navigation_context_error_is_typed_for_read_only_transition_retry(message):
    engine, socket = engine_with({"id":1, "error":{"code":-32000, "message":message}})
    with pytest.raises(MiramarNavigationPending):
        await engine.evaluate("readOnlySnapshot()")
    assert len(socket.sent) == 1


@pytest.mark.asyncio
async def test_unknown_protocol_error_is_not_navigation_retry():
    engine, _ = engine_with({"id":1, "error":{"code":-32000, "message":"Unknown failure"}})
    with pytest.raises(CDPError) as raised:
        await engine.evaluate("readOnlySnapshot()")
    assert not isinstance(raised.value, MiramarNavigationPending)


@pytest.mark.asyncio
async def test_connect_enables_page_events_and_resets_preconnection_arming(monkeypatch):
    socket = FakeWebSocket([{"id": 1, "result": {}}])
    monkeypatch.setattr("ticket_bot.browser.cdp_takeover._WebSocketClient", lambda _: socket)
    engine = MiramarCDPEngine()
    engine.arm_confirmation_dialog(True)
    target = await engine.connect("ws://127.0.0.1:9444/devtools/page/test")
    assert target.web_socket_debugger_url.endswith("/test")
    assert socket.connected
    assert socket.sent == [{"id": 1, "method": "Page.enable", "params": {}}]
    assert not engine._confirmation_dialog_armed
    assert not engine._auto_accept_dialogs
    await engine.close()
    assert socket.closed


@pytest.mark.asyncio
async def test_page_enable_failure_closes_connection_and_clears_arming(monkeypatch):
    socket = FakeWebSocket([{"id": 1, "error": {"message": "unavailable"}}])
    monkeypatch.setattr("ticket_bot.browser.cdp_takeover._WebSocketClient", lambda _: socket)
    engine = MiramarCDPEngine()
    with pytest.raises(CDPError, match="Page.enable"):
        await engine.connect("ws://127.0.0.1:9444/devtools/page/test")
    assert socket.closed
    assert engine._ws is None
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_order", [(2, 1), (1, 2)])
async def test_armed_exact_alert_accepts_once_and_handles_out_of_order_replies(reply_order):
    results = {
        1: {"id": 1, "result": {"result": {"value": True}}},
        2: {"id": 2, "result": {}},
    }
    engine, socket = engine_with(alert(), *(results[number] for number in reply_order))
    engine.arm_confirmation_dialog(True)
    assert await engine.evaluate("submitAlreadyAuthorizedConfirmation()") is True
    assert [item["method"] for item in socket.sent] == [
        "Runtime.evaluate", "Page.handleJavaScriptDialog",
    ]
    assert socket.sent[1]["params"] == {"accept": True}
    assert engine._remaining_dialogs == {(REDIRECT_URL, REDIRECT_ALERT)}


@pytest.mark.asyncio
async def test_alert_can_release_a_pending_input_command():
    engine, socket = engine_with(alert(), {"id": 2, "result": {}}, {"id": 1, "result": {}})
    engine.arm_confirmation_dialog(True)
    await engine.dispatch_mouse_event("mouseReleased", 10, 20)
    assert socket.sent[0]["method"] == "Input.dispatchMouseEvent"
    assert socket.sent[1]["method"] == "Page.handleJavaScriptDialog"


@pytest.mark.asyncio
async def test_unarmed_exact_alert_is_left_open_for_manual_handling():
    engine, socket = engine_with(alert())
    with pytest.raises(CDPError, match="manual"):
        await engine.evaluate("readOnlySnapshot()")
    assert len(socket.sent) == 1
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"type": "confirm"},
    {"type": "prompt"},
    {"type": "beforeunload"},
    {"url": "https://www.miramarcinemas.tw/Booking/SeatPlan"},
    {"url": "https://www.miramarcinemas.tw.evil.test/Booking/Confirm"},
    {"url": "http://www.miramarcinemas.tw/Booking/Confirm"},
    {"url": CONFIRMATION_URL + "?other=1"},
    {"url": ""},
    {"message": "即將進入信用卡交易，請稍作等候..."},
    {"message": CONFIRMATION_ALERT + " "},
    {"message": "座位已被選走"},
    {"message": ""},
])
async def test_armed_nonmatching_dialog_is_never_accepted(changes):
    engine, socket = engine_with(alert(**changes))
    engine.arm_confirmation_dialog(True)
    with pytest.raises(CDPError, match="manual"):
        await engine.evaluate("submitAlreadyAuthorizedConfirmation()")
    assert len(socket.sent) == 1
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
async def test_second_identical_alert_cannot_reuse_arming():
    engine, socket = engine_with(alert(), {"id": 2, "result": {}}, alert())
    engine.arm_confirmation_dialog(True)
    with pytest.raises(CDPError, match="manual"):
        await engine.evaluate("submitAlreadyAuthorizedConfirmation()")
    assert len([item for item in socket.sent if item["method"] == "Page.handleJavaScriptDialog"]) == 1


@pytest.mark.asyncio
async def test_failed_dialog_acceptance_is_not_hidden_by_original_command_success():
    engine, socket = engine_with(
        alert(), {"id": 1, "result": {"result": {"value": True}}},
        {"id": 2, "error": {"message": "Could not handle dialog"}},
    )
    engine.arm_confirmation_dialog(True)
    with pytest.raises(CDPError, match="confirmation dialog"):
        await engine.evaluate("submitAlreadyAuthorizedConfirmation()")
    assert len(socket.sent) == 2
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
async def test_missing_dialog_acknowledgement_times_out_without_repeating_accept():
    engine, socket = engine_with(alert(), {"id": 1, "result": {"result": {"value": True}}})
    engine._command_timeout = 0.01
    engine.arm_confirmation_dialog(True)
    with pytest.raises(CDPError, match="timed out"):
        await engine.evaluate("submitAlreadyAuthorizedConfirmation()")
    assert len(socket.sent) == 2
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [EOFError("closed"), OSError("disconnected")])
async def test_disconnected_socket_clears_dialog_arming(failure):
    engine, _ = engine_with(failure)
    engine.arm_confirmation_dialog(True)
    with pytest.raises(type(failure)):
        await engine.evaluate("readOnlySnapshot()")
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
async def test_target_detached_event_clears_dialog_arming():
    engine, _ = engine_with({"method": "Inspector.detached", "params": {"reason": "target_closed"}})
    engine.arm_confirmation_dialog(True)
    with pytest.raises(CDPError, match="disconnected"):
        await engine.evaluate("readOnlySnapshot()")
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
async def test_close_clears_dialog_arming_and_pending_state():
    engine, socket = engine_with()
    engine.arm_confirmation_dialog(True)
    engine._pending[10] = {}
    await engine.close()
    assert socket.closed
    assert engine._ws is None
    assert engine._pending == {}
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
async def test_explicit_disarm_prevents_late_alert_acceptance():
    engine, socket = engine_with(alert())
    engine.arm_confirmation_dialog(True)
    engine.arm_confirmation_dialog(False)
    with pytest.raises(CDPError, match="manual"):
        await engine.evaluate("readOnlySnapshot()")
    assert len(socket.sent) == 1


@pytest.mark.asyncio
async def test_unrelated_events_and_reply_do_not_disrupt_normal_evaluation():
    engine, socket = engine_with(
        {"method": "Page.loadEventFired", "params": {"timestamp": 1}},
        {"id": 999, "result": {}},
        {"id": 1, "result": {"result": {"value": "snapshot"}}},
    )
    assert await engine.evaluate("readOnlySnapshot()") == "snapshot"
    assert len(socket.sent) == 1


@pytest.mark.asyncio
async def test_malformed_dialog_event_fails_closed():
    engine, socket = engine_with({"method": "Page.javascriptDialogOpening", "params": None})
    engine.arm_confirmation_dialog(True)
    with pytest.raises(CDPError, match="manual"):
        await engine.evaluate("readOnlySnapshot()")
    assert len(socket.sent) == 1


def test_no_blanket_autoaccept_or_nonboolean_arming_option():
    with pytest.raises(ValueError, match="blanket"):
        MiramarCDPEngine(auto_accept_dialogs=True)
    engine = MiramarCDPEngine()
    for value in ("true", 1, None):
        with pytest.raises(ValueError, match="boolean"):
            engine.arm_confirmation_dialog(value)

@pytest.mark.asyncio
@pytest.mark.parametrize('navigation', [False, True])
async def test_second_redirect_alert_survives_confirmation_navigation(navigation):
    first = ({'id': 1, 'error': {'code': -32000, 'message': 'Execution context was destroyed.'}}
             if navigation else {'id': 1, 'result': {'result': {'value': True}}})
    engine, socket = engine_with(
        alert(), first, {'id': 2, 'result': {}},
        alert(url=REDIRECT_URL, message=REDIRECT_ALERT),
        {'id': 3, 'result': {'result': {'value': 'payment'}}}, {'id': 4, 'result': {}},
    )
    engine.arm_confirmation_dialog(True)
    if navigation:
        with pytest.raises(MiramarNavigationPending):
            await engine.evaluate('submitAlreadyAuthorizedConfirmation()')
    else:
        assert await engine.evaluate('submitAlreadyAuthorizedConfirmation()') is True
    assert await engine.evaluate('readOnlySnapshot()') == 'payment'
    assert len([item for item in socket.sent if item['method'] == 'Page.handleJavaScriptDialog']) == 2
    assert not engine._remaining_dialogs
    assert not engine._confirmation_dialog_armed


@pytest.mark.asyncio
@pytest.mark.parametrize('reply_order', [(1, 3, 2), (2, 3, 1), (3, 1, 2)])
async def test_both_alerts_in_one_command_wait_for_both_acknowledgements(reply_order):
    replies = {1: {'id': 1, 'result': {'result': {'value': True}}},
               2: {'id': 2, 'result': {}}, 3: {'id': 3, 'result': {}}}
    engine, socket = engine_with(alert(), alert(url=REDIRECT_URL, message=REDIRECT_ALERT),
                                 *(replies[number] for number in reply_order))
    engine.arm_confirmation_dialog(True)
    assert await engine.evaluate('submitAlreadyAuthorizedConfirmation()') is True
    assert len(socket.sent) == 3
    assert not engine._remaining_dialogs


@pytest.mark.asyncio
@pytest.mark.parametrize('armed,changes', [
    (False, {'url': REDIRECT_URL, 'message': REDIRECT_ALERT}),
    (True, {'message': REDIRECT_ALERT}),
    (True, {'url': REDIRECT_URL}),
    (True, {'url': [], 'message': REDIRECT_ALERT}),
])
async def test_redirect_alert_requires_exact_path_message_and_arming(armed, changes):
    engine, socket = engine_with(alert(**changes))
    engine.arm_confirmation_dialog(armed)
    with pytest.raises(CDPError, match='manual'):
        await engine.evaluate('readOnlySnapshot()')
    assert len(socket.sent) == 1
    assert not engine._remaining_dialogs


@pytest.mark.asyncio
async def test_navigation_error_does_not_hide_failed_dialog_acknowledgement():
    engine, _ = engine_with(alert(),
        {'id': 1, 'error': {'code': -32000, 'message': 'Execution context was destroyed.'}},
        {'id': 2, 'error': {'message': 'failed'}})
    engine.arm_confirmation_dialog(True)
    with pytest.raises(CDPError, match='confirmation dialog'):
        await engine.evaluate('submitAlreadyAuthorizedConfirmation()')
    assert not engine._remaining_dialogs


@pytest.mark.asyncio
async def test_redirect_alert_is_only_accepted_once():
    redirect = alert(url=REDIRECT_URL, message=REDIRECT_ALERT)
    engine, socket = engine_with(redirect, {'id': 2, 'result': {}}, redirect)
    engine.arm_confirmation_dialog(True)
    with pytest.raises(CDPError, match='manual'):
        await engine.evaluate('readOnlySnapshot()')
    assert len(socket.sent) == 2
