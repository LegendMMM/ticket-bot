import threading

import pytest

from miramar_bot.web_app import Controller, create_app


class Notifier:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def public_status(self):
        return dict(configured=True, enabled=True, mention_enabled=False, source='test')

    def deliver(self, config, result, test=False):
        self.calls.append((config, result, test))
        self.started.set()
        assert self.release.wait(2)
        if self.fail:
            raise RuntimeError('SECRET_WEBHOOK')
        return 'sent'

    def configure(self, payload):
        self.saved = payload


def finish(controller, state):
    class Flow:
        async def run(self):
            result = {'status':state, 'message':'terminal', 'details':{'seats':['G12']}}
            controller.on_status(result)
            controller.on_status(result)
            return result
    controller.flow = Flow()
    controller.running = True
    controller._worker()


@pytest.mark.parametrize('state', ['awaiting_payment','awaiting_confirmation','submitting_confirmation','login_required','needs_attention','error','timed_out','stopped','waiting_seats'])
def test_once_per_run_and_only_terminal(tmp_path, state):
    notifier = Notifier()
    controller = Controller(tmp_path / 'config.json', notifier)
    finish(controller, state)
    if controller.notification_thread:
        controller.notification_thread.join(2)
    assert len(notifier.calls) == int(state not in {'awaiting_confirmation','submitting_confirmation','stopped','waiting_seats'})
    assert controller.result['status'] == state
    assert not controller.running


def test_delivery_is_nonblocking_and_exception_does_not_rewrite_booking(tmp_path):
    notifier = Notifier()
    notifier.fail = True
    notifier.release.clear()
    controller = Controller(tmp_path / 'config.json', notifier)
    finish(controller, 'needs_attention')
    try:
        assert notifier.started.wait(1)
        snapshot = controller.snapshot()
        assert snapshot['status'] == 'needs_attention'
        assert not snapshot['running']
        assert snapshot['discord']['delivery'] == 'sending'
        controller.stop()
        assert controller.result['status'] == 'needs_attention'
    finally:
        notifier.release.set()
        controller.notification_thread.join(2)
    assert controller.discord_delivery == 'failed'
    assert 'SECRET' not in str(controller.snapshot())


def test_previous_delivery_cannot_overwrite_next_run(tmp_path):
    notifier = Notifier()
    notifier.release.clear()
    controller = Controller(tmp_path / 'config.json', notifier)
    finish(controller, 'needs_attention')
    try:
        assert notifier.started.wait(1)
        with controller.lock:
            controller.run_id += 1
            controller.discord_delivery = 'not_sent'
    finally:
        notifier.release.set()
        controller.notification_thread.join(2)
    assert controller.discord_delivery == 'not_sent'


def test_test_route_no_booking_and_no_previous_seats(tmp_path):
    notifier = Notifier()
    app = create_app(tmp_path / 'config.json', notifier=notifier)
    app.controller.result = {'status':'needs_attention','details':{'seats':['G12']}}
    response = app.test_client().post('/api/discord/test', base_url='http://127.0.0.1:5080',
        json={}, headers={'X-CSRF-Token':app.csrf_token})
    assert response.status_code == 200
    assert response.get_json() == {'delivery':'sent'}
    assert notifier.calls == [({}, {}, True)]
    assert not app.controller.running
    assert app.controller.result['status'] == 'needs_attention'
    assert app.controller.discord_delivery == 'not_sent'


def test_notification_failure_for_worker_exception_still_notifies(tmp_path):
    notifier = Notifier()
    controller = Controller(tmp_path / 'config.json', notifier)
    class BrokenFlow:
        async def run(self):
            raise RuntimeError('SECRET_PAGE')
    controller.flow = BrokenFlow()
    controller._worker()
    controller.notification_thread.join(2)
    assert notifier.calls[0][1]['status'] == 'error'
    assert 'SECRET_PAGE' not in str(notifier.calls)


@pytest.mark.parametrize('final_state', ['awaiting_payment', 'needs_attention'])
def test_confirmation_and_submission_callbacks_do_not_send_before_terminal_handoff(tmp_path, final_state):
    notifier = Notifier()
    controller = Controller(tmp_path / 'config.json', notifier)

    class Flow:
        async def run(self):
            for state in ('awaiting_confirmation', 'submitting_confirmation'):
                controller.on_status({'status': state, 'message': '進行中'})
                assert controller.running
                assert notifier.calls == []
                assert controller.discord_delivery == 'not_sent'
            return {'status': final_state, 'message': '尚未付款', 'details': {'seats': ['G19']}}

    controller.flow = Flow()
    controller.running = True
    controller._worker()
    controller.notification_thread.join(2)
    assert len(notifier.calls) == 1
    assert notifier.calls[0][1]['status'] == final_state
    assert controller.result['status'] == final_state


@pytest.mark.parametrize('state', ['awaiting_confirmation', 'submitting_confirmation'])
def test_stop_is_available_during_confirmation_and_submission(tmp_path, state):
    controller = Controller(tmp_path / 'config.json', Notifier())
    stops = []

    class Flow:
        def request_stop(self):
            stops.append(True)

    controller.flow = Flow()
    controller.running = True
    controller.on_status({'status': state, 'message': '進行中'})
    controller.stop()
    assert stops == [True]
    assert controller.result['status'] == 'stopping'
    assert controller.running
    assert controller.notifier.calls == []
