"""Local control panel for the in89 dedicated-browser assistant."""
from __future__ import annotations

from collections import deque
from datetime import datetime
import hmac
import secrets
import threading

from flask import Flask, jsonify, render_template, request
from . import browser
from .notifications import DiscordNotifier, TERMINAL

WEB_PORT = 5091
SERVICE = 'in89-assistant-v1'
DEFAULT_CONFIG = {
    'movie': '《復仇者聯盟:終局之戰》加碼重映 IMAX 特別場-2D IMAX(英語)',
    'date': '2026-09-27', 'time': '13:40', 'count': 1,
    'interval': 5, 'timeout': 0, 'preferred_row': '', 'auto_next': False,
}


def validate_config(payload):
    if not isinstance(payload, dict) or set(payload) - set(DEFAULT_CONFIG):
        raise ValueError('設定格式不正確。')
    config = dict(DEFAULT_CONFIG, **payload)
    for key in ('movie', 'date', 'time', 'preferred_row'):
        if not isinstance(config[key], str) or len(config[key]) > 250:
            raise ValueError('文字設定格式不正確。')
        config[key] = config[key].strip()
    if not config['movie']:
        raise ValueError('請輸入官網完整電影名稱。')
    try:
        datetime.strptime(config['date'], '%Y-%m-%d')
        datetime.strptime(config['time'], '%H:%M')
    except ValueError:
        raise ValueError('日期或時間格式不正確。') from None
    for key, minimum, maximum in (('count', 1, 4), ('interval', 3, 300), ('timeout', 0, 7200)):
        if type(config[key]) is not int or not minimum <= config[key] <= maximum:
            raise ValueError(f'{key} 必須介於 {minimum} 至 {maximum}。')
    if type(config['auto_next']) is not bool:
        raise ValueError('自動下一步設定格式不正確。')
    from .flow import validate_config as validate_flow_config
    return validate_flow_config(config)


class Controller:
    def __init__(self, notifier=None):
        self.lock = threading.RLock()
        self.busy = False
        self.running = False
        self.stop_event = threading.Event()
        self.config = dict(DEFAULT_CONFIG)
        self.result = {'status': 'idle', 'message': '先開啟專用 Chrome，再讀取官網場次。'}
        self.events = deque(maxlen=80)
        self.notifier = notifier or DiscordNotifier()
        self.discord_delivery = 'not_sent'

    def snapshot(self):
        with self.lock:
            return {**self.result, 'service': SERVICE, 'running': self.running,
                    'busy': self.busy, 'config': dict(self.config), 'events': list(self.events),
                    'discord': {**self.notifier.public_status(), 'delivery': self.discord_delivery}}

    def test_discord(self):
        def action():
            delivery = self.notifier.deliver(dict(self.config), {}, test=True)
            with self.lock:
                self.discord_delivery = delivery
            return {'delivery': delivery}
        return self.exclusive(action)

    def publish(self, result):
        with self.lock:
            self.result = dict(result)
            self.events.append({'time': datetime.now().strftime('%H:%M:%S'),
                                'message': str(result.get('message', result.get('status', '')))})

    def exclusive(self, action):
        with self.lock:
            if self.busy or self.running:
                raise RuntimeError('已有操作執行中，請先停止或等候完成。')
            self.busy = True
        try:
            return action()
        finally:
            with self.lock:
                self.busy = False

    def inspect(self):
        def action():
            browser.verify_browser()
            from .flow import inspect_page
            return inspect_page()
        return self.exclusive(action)

    def start(self, payload):
        config = validate_config(payload)
        with self.lock:
            if self.running or self.busy:
                raise RuntimeError('已有操作執行中，請先停止或等候完成。')
            browser.verify_browser()
            self.config = config
            self.running = True
            self.stop_event.clear()
            self.events.clear()
            self.discord_delivery = 'not_sent'
            self.publish({'status': 'starting', 'message': '正在連線至 in89 專用 Chrome。'})
            threading.Thread(target=self.worker, daemon=True, name='in89-worker').start()

    def worker(self):
        try:
            from .flow import run
            run(dict(self.config), self.stop_event, self.publish)
        except Exception:
            self.publish({'status': 'error', 'message': '操作未完成，已停止。請檢查官方瀏覽器頁面後重試。'})
        finally:
            # One terminal delivery per worker, outside the controller lock.
            # No polling/waiting/stopping notifications and no ambiguous retries.
            with self.lock:
                result, config = dict(self.result), dict(self.config)
                notify = result.get('status') in TERMINAL
                if notify:
                    self.discord_delivery = 'sending'
            if notify:
                delivery = self.notifier.deliver(config, result)
                with self.lock:
                    self.discord_delivery = delivery
            with self.lock:
                self.running = False

    def stop(self):
        with self.lock:
            if self.running:
                self.stop_event.set()
                if self.result.get('status') not in TERMINAL:
                    self.publish({'status': 'stopping', 'message': '正在停止；官方瀏覽器將保留供你接手。'})


def create_app(controller=None):
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024
    service = controller or Controller()
    token = secrets.token_urlsafe(32)
    app.controller = service
    app.csrf_token = token
    hosts = {'127.0.0.1:5091', 'localhost:5091'}
    origins = {f'http://{host}' for host in hosts}

    @app.before_request
    def protect():
        if request.host not in hosts:
            return jsonify(error='僅接受本機 5091 控制台。'), 403
        origin = request.headers.get('Origin')
        if origin and origin not in origins:
            return jsonify(error='拒絕其他網站的請求。'), 403
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            if origin not in origins or request.headers.get('Sec-Fetch-Site') not in {None, 'same-origin', 'none'}:
                return jsonify(error='請從本機控制台操作。'), 403
            if not hmac.compare_digest(request.headers.get('X-CSRF-Token', ''), token):
                return jsonify(error='控制台驗證失敗，請重新整理頁面。'), 403
            if not request.is_json:
                return jsonify(error='請使用 JSON 提交設定。'), 415

    @app.after_request
    def headers(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.errorhandler(ValueError)
    def invalid(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(RuntimeError)
    def busy(error):
        return jsonify(error=str(error)), 409

    @app.errorhandler(500)
    def unexpected(error):
        return jsonify(error='操作未完成，請檢查專用瀏覽器。'), 500

    @app.get('/')
    def index():
        return render_template('index.html', csrf_token=token, config=DEFAULT_CONFIG)

    @app.get('/api/status')
    def status():
        return jsonify(service.snapshot())

    @app.post('/api/browser')
    def launch():
        return jsonify(message=service.exclusive(browser.launch_browser))

    @app.post('/api/inspect')
    def inspect():
        return jsonify(service.inspect())

    @app.post('/api/start')
    def start():
        service.start(request.get_json())
        return jsonify(service.snapshot())

    @app.post('/api/stop')
    def stop():
        service.stop()
        return jsonify(service.snapshot())

    @app.post('/api/discord/test')
    def discord_test():
        return jsonify(service.test_discord())

    return app


if __name__ == '__main__':
    create_app().run(host='127.0.0.1', port=WEB_PORT, debug=False, use_reloader=False, threaded=True)
