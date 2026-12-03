import pytest

from miramar_bot.notify_active_run import watch_current


def snapshot(status='waiting_seats', running=True, time='12:00:00'):
    return dict(status=status, running=running, config={'ticket_count':1},
                events=[{'status':'starting','time':time,'message':'start'}])


class Notifier:
    def __init__(self):
        self.calls = []

    def deliver(self, config, result):
        self.calls.append((config, result))
        return 'sent'


def test_current_run_terminal_delivered_once_with_durable_claim(tmp_path):
    frames = iter([snapshot(),snapshot(),snapshot('needs_attention',False)])
    notifier = Notifier()
    assert watch_current(lambda:next(frames),notifier,tmp_path,pause=lambda _:None) == 'sent'
    assert len(notifier.calls) == 1
    assert watch_current(snapshot,notifier,tmp_path,pause=lambda _:None) == 'already_claimed'
    assert len(notifier.calls) == 1


def test_new_run_never_inherits_bridge(tmp_path):
    frames = iter([snapshot(),snapshot(time='12:10:00')])
    notifier = Notifier()
    assert watch_current(lambda:next(frames),notifier,tmp_path) == 'run_changed'
    assert notifier.calls == []


def test_manual_stop_silent(tmp_path):
    frames = iter([snapshot(),snapshot('stopped',False)])
    notifier = Notifier()
    assert watch_current(lambda:next(frames),notifier,tmp_path) == 'not_sent'
    assert notifier.calls == []


def test_new_notification_capable_server_not_bridged(tmp_path):
    notifier = Notifier()
    assert watch_current(lambda:{**snapshot(),'discord':{}},notifier,tmp_path) == 'not_legacy_active'
    assert notifier.calls == []


def test_transient_read_failure_recovers_same_run(tmp_path):
    frames = iter([snapshot(), TimeoutError(), snapshot('needs_attention', False)])
    def read():
        value = next(frames)
        if isinstance(value, Exception):
            raise value
        return value
    notifier = Notifier()
    delays = []
    assert watch_current(read, notifier, tmp_path, pause=delays.append) == 'sent'
    assert delays == [2]
    assert len(notifier.calls) == 1


def test_read_failure_then_new_run_does_not_send(tmp_path):
    frames = iter([snapshot(), TimeoutError(), snapshot(time='12:10:00')])
    def read():
        value = next(frames)
        if isinstance(value, Exception):
            raise value
        return value
    notifier = Notifier()
    assert watch_current(read, notifier, tmp_path, pause=lambda _:None) == 'run_changed'
    assert notifier.calls == []


@pytest.mark.parametrize('status', ['awaiting_confirmation', 'submitting_confirmation', 'payment_redirect'])
def test_legacy_confirmation_or_unverified_state_is_not_completion(tmp_path, status):
    frames = iter([snapshot(), snapshot(status, False)])
    notifier = Notifier()
    assert watch_current(lambda: next(frames), notifier, tmp_path, pause=lambda _: None) == 'not_sent'
    assert notifier.calls == []
