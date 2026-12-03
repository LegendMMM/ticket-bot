"""Local dashboard. Uses only its own Chrome profiles and loopback ports."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import threading
import time
import webbrowser

from flask import Flask, jsonify, render_template, request
from playwright.async_api import async_playwright

if __package__:
    from .core import HOME, LOGIN, RELEASE, SNAPSHOT_JS, Job, is_schedule, page_kind
    from .order_runner import OrderRunner
else:
    from core import HOME, LOGIN, RELEASE, SNAPSHOT_JS, Job, is_schedule, page_kind
    from order_runner import OrderRunner

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'state'
TOKEN = secrets.token_urlsafe(32)


def chrome_executable():
    candidates = [
        Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Google/Chrome/Application/chrome.exe',
        Path(os.environ.get('PROGRAMFILES(X86)', 'C:/Program Files (x86)')) / 'Google/Chrome/Application/chrome.exe',
        Path(os.environ.get('LOCALAPPDATA', '')) / 'Google/Chrome/Application/chrome.exe',
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    found = shutil.which('google-chrome') or shutil.which('chromium')
    if found:
        return found
    raise ValueError('找不到 Chrome，請先安裝 Google Chrome')


def port_open(port):
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(('127.0.0.1', port)) == 0


class Service:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.runner = None
        self.pw = None
        self.browsers = []
        self.events = []
        self.processes = []
        self.preparing = False
        self.call(self.initialize())

    def call(self, coro, timeout=90):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def initialize(self):
        self.runner = OrderRunner(self.notify)
        if (STATE / 'claim.json').exists():
            # Preserve uncertainty across dashboard restarts, never silently re-buy.
            try:
                self.runner.winner = int(json.loads((STATE / 'claim.json').read_text())['window'])
            except (ValueError, KeyError, OSError):
                self.runner.winner = -1

    def notify(self, number, message):
        if message == 'claim':
            STATE.mkdir(exist_ok=True)
            (STATE / 'claim.json').write_text(json.dumps({'window': number, 'time': time.time()}), encoding='utf-8')
        if message in ('claim', 'submit') or message.startswith('order:'):
            STATE.mkdir(exist_ok=True)
            job = next((j for j in self.runner.jobs if j.number == number), None)
            if job is not None:
                record = {'window': number, 'seat': job.seat, 'submit_started': job.submit_started,
                          'order_id': job.order_id, 'time': time.time(), 'target': '2026-09-18T00:00:00+09:00'}
                path = STATE / f'order-state-{number}.json'
                temporary = path.with_suffix('.tmp')
                temporary.write_text(json.dumps(record), encoding='utf-8')
                temporary.replace(path)
        self.events.append({'time': time.strftime('%H:%M:%S'), 'window': number, 'message': message})
        self.events = self.events[-80:]

    async def prepare(self, count):
        if self.runner.running:
            raise ValueError('請先停止，再變更多開視窗數')
        if not 1 <= count <= 6:
            raise ValueError('視窗數限 1～6')
        if any(j.number > count and not j.page.is_closed() for j in self.runner.jobs):
            raise ValueError('已開啟的視窗會保留；請直接關閉不需要的 Chrome 視窗')
        if self.pw is None:
            self.pw = await async_playwright().start()
        executable = chrome_executable()
        STATE.mkdir(exist_ok=True)
        for number in range(1, count + 1):
            existing = next((j for j in self.runner.jobs if j.number == number), None)
            if existing is not None and not existing.page.is_closed():
                await existing.page.bring_to_front()
                continue
            if self.runner.winner is not None:
                raise ValueError('已有選位紀錄，請先確認訂單結果並解除選位保護，再重開視窗')
            if existing is not None and existing.claimed:
                raise ValueError('此視窗已有選位／訂單紀錄，請先確認結果，不重新訂票')
            port = 9430 + number
            profile = STATE / f'chrome-{number}'
            # An occupied port is only reusable if our exact profile owns it.
            if port_open(port):
                if os.name != 'nt':
                    raise ValueError(f'連接埠 {port} 已被占用')
                check = subprocess.run([
                    'powershell', '-NoProfile', '-Command',
                    "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | Select-Object -ExpandProperty CommandLine",
                ], capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
                if not any(f'--remote-debugging-port={port}' in line and str(profile) in line for line in check.stdout.splitlines()):
                    raise ValueError(f'連接埠 {port} 被其他程式占用，未接管')
            else:
                self.processes.append(subprocess.Popen([
                    executable, f'--remote-debugging-port={port}', '--remote-debugging-address=127.0.0.1',
                    f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check',
                    '--new-window', '--window-size=1120,900', f'--window-position={40 * number},{35 * number}', HOME,
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                for _ in range(100):
                    if port_open(port):
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise ValueError(f'視窗 {number} 啟動失敗')
            browser = await self.pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}')
            self.browsers.append(browser)
            # Chrome may expose its first about:blank tab before loading the startup URL.
            # Wait for that navigation instead of opening a second purchase tab.
            for _ in range(50):
                pages = browser.contexts[0].pages
                if any('tjoy.jp' in p.url or 'queue-it' in p.url for p in pages):
                    break
                await asyncio.sleep(0.1)
            pages = browser.contexts[0].pages
            # Do not create another ticketing tab in an existing browser session.
            relevant = [p for p in pages if 'tjoy.jp' in p.url or 'queue-it' in p.url]
            if len(relevant) > 1 and all(is_schedule(p.url) for p in relevant):
                # Only redundant public schedule tabs can be consolidated; never a queue or cart.
                for duplicate in relevant[1:]:
                    await duplicate.close()
                relevant = relevant[:1]
            if len(relevant) > 1:
                raise ValueError(f'視窗 {number} 有多個購票分頁，請保留一個後再按開啟')
            page = relevant[0] if relevant else await browser.contexts[0].new_page()
            if not relevant:
                await page.goto(HOME, wait_until='domcontentloaded', timeout=20000)
            page.set_default_timeout(4000)
            self.runner.jobs = [j for j in self.runner.jobs if j.number != number]
            self.runner.jobs.append(Job(number, page))
            self.runner.jobs.sort(key=lambda j: j.number)
            await page.bring_to_front()
            self.notify(number, '已開啟專用 Chrome，請先登入後回上映スケジュール')
        self.runner.jobs = [j for j in self.runner.jobs if j.number <= count or not j.page.is_closed()]
        return self.snapshot()

    def snapshot(self):
        return {'running': self.runner.running, 'preparing': self.preparing, 'winner': self.runner.winner,
                'jobs': [{'number': j.number, 'status': j.status, 'closed': j.page.is_closed(),
                          'claimed': j.claimed, 'seat': j.seat, 'order_id': j.order_id} for j in self.runner.jobs],
                'events': self.events, 'release': RELEASE, 'now': time.time()}

    async def action(self, action, payload):
        if self.preparing and action not in ('status', 'stop'):
            raise ValueError('專用視窗正在啟動，請稍候')
        if action == 'prepare':
            self.preparing = True
            try:
                return await self.prepare(int(payload.get('count', 3)))
            finally:
                self.preparing = False
        if action == 'start':
            await self.runner.start(RELEASE, float(payload.get('interval', 1)))
        elif action == 'stop':
            await self.runner.stop()
        elif action == 'focus':
            number = int(payload['number'])
            job = next(j for j in self.runner.jobs if j.number == number)
            await job.page.bring_to_front()
        elif action == 'login':
            if self.runner.running or self.runner.winner is not None:
                raise ValueError('執行中或已有選位時不可跳轉登入，以免遺失目前頁面')
            number = int(payload['number'])
            job = next(j for j in self.runner.jobs if j.number == number)
            kind = page_kind(await job.page.evaluate(SNAPSHOT_JS))
            if kind not in ('schedule', 'login'):
                raise ValueError('此視窗正在候位或訂票，請直接在 Chrome 操作')
            await job.page.goto(LOGIN, wait_until='domcontentloaded')
            await job.page.bring_to_front()
        elif action == 'clear':
            if (self.runner.running or any(not j.page.is_closed() for j in self.runner.jobs)
                    or any(port_open(port) for port in range(9431, 9437))):
                raise ValueError('請先停止，確認未購票且沒有保留中的座位，並關閉所有專用 Chrome 視窗')
            if payload.get('confirmed') is not True:
                raise ValueError('需要確認沒有已購票或保留中的座位')
            (STATE / 'claim.json').unlink(missing_ok=True)
            self.runner.winner = None
            self.runner.jobs.clear()
            self.notify(0, '已由使用者解除選位保護，可重新開啟視窗')
        elif action == 'status':
            pass
        else:
            raise ValueError('未知指令')
        return self.snapshot()


def create_app(service):
    app = Flask(__name__)

    @app.before_request
    def guard():
        if request.host.split(':')[0] not in ('127.0.0.1', 'localhost'):
            return jsonify(error='只限本機使用'), 403
        if request.method == 'POST' and not secrets.compare_digest(request.headers.get('X-Tjoy-Token', ''), TOKEN):
            return jsonify(error='請重新開啟控制台'), 403

    @app.get('/')
    def index():
        return render_template('index.html', token=TOKEN)

    @app.get('/api/status')
    def status():
        return jsonify(service.call(service.action('status', {}), timeout=5))

    @app.post('/api/<action>')
    def action(action):
        try:
            return jsonify(service.call(service.action(action, request.get_json() or {})))
        except Exception as exc:
            return jsonify(error=str(exc) or type(exc).__name__), 400

    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=5070)
    parser.add_argument('--open', action='store_true')
    args = parser.parse_args()
    if port_open(args.port):
        print(f'Port {args.port} already in use; no process was stopped.')
        raise SystemExit(1)
    service = Service()
    app = create_app(service)
    if args.open:
        threading.Timer(1, lambda: webbrowser.open(f'http://127.0.0.1:{args.port}')).start()
    app.run(host='127.0.0.1', port=args.port, debug=False, use_reloader=False)
