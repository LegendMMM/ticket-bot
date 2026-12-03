"""Browser-independent checks for job-scoped ShowTimes console behavior."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

from flask import Flask, render_template
import pytest


TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "showtimes_bot" / "templates"


def _render(job_id="job-b", debug_port=9334):
    app = Flask(__name__, template_folder=str(TEMPLATE_DIR))
    with app.app_context():
        return render_template(
            "index.html",
            job_id=job_id,
            job_name="測試任務",
            debug_port=debug_port,
            api_prefix="" if job_id == "default" else f"/jobs/{job_id}",
        )


DOM_STUB = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
class Element {
  constructor(tag = 'INPUT') {
    this.tagName = tag.toUpperCase(); this.type = 'text'; this.dataset = {};
    this.children = []; this.options = []; this.selectedIndex = 0;
    this._value = ''; this.textContent = ''; this.checked = true; this.disabled = false;
    this.listeners = {}; this.hidden = false; this.scrollTop = 0; this.scrollHeight = 100;
    const classes = new Set();
    this.classList = {
      add: (...values) => values.forEach(value => classes.add(value)),
      remove: (...values) => values.forEach(value => classes.delete(value)),
      contains: value => classes.has(value),
      toggle: (value, force) => {
        const enabled = force === undefined ? !classes.has(value) : force;
        if (enabled) classes.add(value); else classes.delete(value);
        return enabled;
      },
    };
  }
  get value() { return this.tagName === 'SELECT' ? (this.options[this.selectedIndex]?.value || '') : this._value; }
  set value(value) {
    if (this.tagName === 'SELECT') this.selectedIndex = this.options.findIndex(o => o.value === String(value));
    else this._value = String(value);
  }
  set textContent(value) { this._text = String(value); this.children = []; this.options = []; this._html = ''; }
  get textContent() { return this._text || this.children.map(child => child.textContent).join(''); }
  set innerHTML(value) { this._html = value; if (!value) { this.children = []; this.options = []; this.selectedIndex = 0; } }
  get innerHTML() { return this._html || this.textContent; }
  appendChild(child) { this.children.push(child); if (this.tagName === 'SELECT') this.options.push(child); return child; }
  append(...children) { children.forEach(child => this.appendChild(child)); }
  replaceChildren() { this.children = []; this._text = ''; }
  setAttribute(key, value) { this[key] = String(value); }
  getAttribute(key) { return this[key] ?? null; }
  addEventListener(key, fn) { this.listeners[key] = fn; }
  focus() {}
}
const fields = {};
const selectValues = {
  ticket_count: ['1', '2', '3', '4', '5', '6'],
  ticket_type: ['full', 'student', 'child', 'senior', 'love'],
  seat_selection_mode: ['manual', 'center_auto', 'center_anchor', 'top_right'],
  showtime_selector: [''],
};
for (const [key, values] of Object.entries(selectValues)) {
  const el = fields[key] = new Element('SELECT');
  for (const value of values) { const option = new Element('OPTION'); option.value = value; option.textContent = value; el.appendChild(option); }
}
const storage = new Map();
const listeners = {};
const requests = [];
const alerts = [];
const context = {
  document: {
    getElementById: id => fields[id] || (fields[id] = new Element()),
    createElement: tag => new Element(tag),
    querySelectorAll: () => [],
  },
  localStorage: {
    getItem: key => storage.get(key) || null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  },
  window: { addEventListener: (key, fn) => listeners[key] = fn, location: { assign: url => context.destination = url } },
  fetch: async (url, init) => { requests.push({url, init}); return {ok: true, json: async () => url === '/api/jobs' ? {jobs: []} : {}}; },
  alert: message => alerts.push(message), confirm: () => true,
  setInterval: () => 1, clearInterval: () => {},
  setTimeout, clearTimeout, AbortController,
};
fields.skip_concessions = new Element(); fields.skip_concessions.type = 'checkbox';
vm.createContext(context);
vm.runInContext(SOURCE.replace(/\binit\(\);\s*$/, ''), context);
const run = code => vm.runInContext(code, context);
"""


def _run_ui(code, *, job_id="job-b"):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for template JavaScript behavior tests")
    source = re.search(r"<script>(.*?)</script>", _render(job_id), re.S).group(1)
    script = (
        f"const SOURCE = {json.dumps(source)};\n"
        + DOM_STUB
        + "\n(async () => {\n"
        + code
        + "\n})().catch(error => { console.error(error); process.exitCode = 1; });"
    )
    result = subprocess.run(
        [node, "-"], input=script, text=True, encoding="utf-8", capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_multi_console_renders_fixed_port_and_safe_boundary():
    body = _render()
    assert 'value="9334" readonly' in body
    assert 'const apiPrefix = "/jobs/job-b";' in body
    assert "同會員同時訂票是否互相影響仍待實測" in body
    assert "手動選位無法避免你自行點到相同座位" in body
    assert "送出訂單與付款全部由你手動完成" in body


def test_job_form_and_timing_storage_are_isolated_and_exclude_secrets():
    _run_ui(r"""
storage.set('showtimes_job_job-a_form_v1', JSON.stringify({event_name: 'Wrong event', seat_anchor: '1-1'}));
storage.set('showtimes_job_job-b_form_v1', JSON.stringify({event_name: 'Correct event', seat_anchor: '4-8', seat_selection_mode: 'center_anchor', showtime: {option_id: '2', value: '19:00', text: '19:00'}}));
storage.set('showtimes_takeover_timing_seconds_v2', JSON.stringify({ticket_next_retry_seconds: 99}));
storage.set('showtimes_job_job-b_timing_seconds_v1', JSON.stringify({ticket_next_retry_seconds: 31}));
run('loadFormSettings(); loadTimingSettings();');
assert.equal(fields.event_name.value, 'Correct event');
assert.equal(fields.seat_anchor.value, '4-8');
assert.equal(fields.showtime_selector.value, '2');
assert.equal(fields.showtime_selector.options[1].dataset.value, '19:00');
assert.equal(fields.ticket_next_retry_seconds.value, '31');
fields.discord_webhook_url = new Element(); fields.discord_webhook_url.value = 'private-webhook';
run('saveFormSettings();');
const saved = JSON.parse(storage.get('showtimes_job_job-b_form_v1'));
assert.equal(saved.showtime.value, '19:00');
assert.equal(saved.seat_selection_mode, 'center_anchor');
assert.ok(!JSON.stringify(saved).includes('private-webhook'));
assert.ok(!Object.hasOwn(saved, 'debug_port'));
assert.equal(JSON.parse(storage.get('showtimes_job_job-a_form_v1')).event_name, 'Wrong event');
assert.equal(run('payloadFromForm().debug_port'), 9334);
assert.equal(requests.length, 0); // Restoring or switching tasks never starts one.
""")


def test_default_only_migrates_legacy_timing_settings():
    code = r"""
storage.set('showtimes_takeover_timing_seconds_v2', JSON.stringify({ticket_next_retry_seconds: 77, ticket_status_scan_seconds: 0.4}));
run('loadTimingSettings();');
assert.equal(fields.ticket_next_retry_seconds.value, EXPECTED);
"""
    _run_ui(code.replace("EXPECTED", "'77'"), job_id="default")
    _run_ui(code.replace("EXPECTED", "'30'"))


def test_saved_showtime_mismatch_cannot_start_even_when_single_option():
    _run_ui(r"""
storage.set('showtimes_job_job-b_form_v1', JSON.stringify({showtime: {option_id: '0', value: '19:00', text: '19:00'}}));
run('loadFormSettings(); loadTimingSettings();');
context.fetch = async (url, init) => { requests.push({url, init}); return {ok: true, json: async () => ({showtimes: [{option_id: '0', value: '20:00'}]})}; };
await run('startBot()');
assert.equal(requests.length, 1);
assert.equal(requests[0].url, '/jobs/job-b/api/takeover/showtimes');
assert.equal(fields.showtime_selector.value, '');
assert.ok(alerts.some(message => message.includes('場次已變更')));
""")


def test_api_routes_target_current_job_but_collection_stays_global():
    _run_ui(r"""
await run('launchBrowser()');
await run('stopBot()');
await run('pollStatus()');
assert.deepEqual(requests.map(r => r.url), [
  '/jobs/job-b/api/launch-handoff-browser', '/jobs/job-b/api/stop',
  '/jobs/job-b/api/status', '/api/jobs',
]);
assert.equal(JSON.parse(requests[0].init.body).debug_port, 9334);
""")


def test_create_and_remove_tasks_never_start_or_stop_bot():
    _run_ui(r"""
run('loadFormSettings(); loadTimingSettings();');
fields.new_job_name = new Element(); fields.new_job_name.value = 'Other event';
context.fetch = async (url, init) => { requests.push({url, init}); return {ok: true, json: async () => ({job: {id: 'job-c', name: 'Other event'}})}; };
await run('createJob()');
assert.equal(context.destination, '/jobs/job-c/');
assert.equal(requests[0].url, '/api/jobs');
assert.equal(requests[0].init.method, 'POST');
context.removeButton = new Element('BUTTON');
await run("deleteJob({id: 'job-b', name: 'This event'}, removeButton)");
assert.equal(context.destination, '/');
assert.equal(requests[1].url, '/api/jobs/job-b');
assert.equal(requests[1].init.method, 'DELETE');
listeners.pagehide();
assert.ok(!storage.has('showtimes_job_job-b_form_v1'));
assert.ok(!storage.has('showtimes_job_job-b_timing_seconds_v1'));
assert.equal(requests.length, 2);
""")


def test_clear_reservations_buttons_allow_running_and_default_jobs():
    _run_ui(r"""
const jobs = [
  {id: 'default', name: '預設任務', running: true, status: 'running', debug_port: 9333, reservation_count: 5},
  {id: 'job-b', name: '任務二', running: true, status: 'running', debug_port: 9334, reservation_count: 3},
  {id: 'job-c', name: '任務三', running: false, status: 'idle', debug_port: 9335, reservation_count: 0},
];
context.jobs = jobs;
run('renderJobs(jobs)');
function descendants(el) { return el.children.flatMap(child => [child, ...descendants(child)]); }
const cards = fields['jobs-list'].children;
for (const card of cards) {
  const clear = descendants(card).find(el => el.tagName === 'BUTTON' && el.textContent === '清除避讓');
  assert.ok(clear, 'Every job including default needs a clear button');
  assert.equal(clear.disabled, false, 'Running jobs must still allow clearing stale claims');
  assert.equal(typeof clear.listeners.click, 'function');
}
assert.ok(!descendants(cards[0]).some(el => el.textContent === '移除'));
assert.equal(descendants(cards[1]).find(el => el.textContent === '移除').disabled, true);
""")


def test_clear_reservations_posts_global_route_and_keeps_active_claim_message():
    _run_ui(r"""
context.job = {id: 'job/b', name: '執行中任務', running: true};
context.clearButton = new Element('BUTTON');
context.confirm = () => { throw new Error('Clearing must not ask for confirmation'); };
context.fetch = async (url, init) => {
  requests.push({url, init});
  if (init?.method === 'POST') {
    assert.equal(context.clearButton.disabled, true);
    return {ok: true, json: async () => ({status: 'cleared', cleared_count: 3, retained_count: 2, reservation_count: 2, message: '已清除 3 席舊紀錄；保留 2 席執行中座位。', job: context.job})};
  }
  return {ok: true, json: async () => ({jobs: []})};
};
await run('clearJobReservations(job, clearButton)');
assert.deepEqual(requests.map(r => [r.url, r.init?.method || 'GET']), [
  ['/api/jobs/job%2Fb/clear-reservations', 'POST'], ['/api/jobs', 'GET'],
]);
assert.equal(fields['jobs-message'].textContent, '已清除 3 席舊紀錄；保留 2 席執行中座位。');
assert.equal(context.clearButton.disabled, false);
assert.equal(context.destination, undefined);
assert.equal(alerts.length, 0);
""")


def test_clear_reservations_prevents_duplicate_post_during_poll_rerender():
    _run_ui(r"""
context.job = {id: 'default', name: '預設任務', running: true, debug_port: 9333};
context.clearButton = new Element('BUTTON');
let completePost;
context.fetch = async (url, init) => {
  requests.push({url, init});
  if (init?.method === 'POST') return new Promise(resolve => completePost = resolve);
  return {ok: true, json: async () => ({jobs: [context.job]})};
};
const pending = run('clearJobReservations(job, clearButton)');
run('renderJobs([job])');
function findClear(el) {
  if (el.tagName === 'BUTTON' && el.textContent === '清除避讓') return el;
  return el.children.map(findClear).find(Boolean);
}
const rerendered = findClear(fields['jobs-list']);
assert.equal(rerendered.disabled, true);
await rerendered.listeners.click();
assert.equal(requests.length, 1);
completePost({ok: true, json: async () => ({status: 'cleared', cleared_count: 0, retained_count: 2, reservation_count: 2, message: '執行中座位已保留。'})});
await pending;
assert.equal(findClear(fields['jobs-list']).disabled, false);
""")


def test_clear_reservations_errors_are_displayed_without_stopping_jobs():
    _run_ui(r"""
context.job = {id: 'job-b', name: '任務二', running: true};
context.clearButton = new Element('BUTTON');
context.fetch = async (url, init) => {
  requests.push({url, init});
  if (init?.method === 'POST') return {ok: false, json: async () => ({error: '無法清除本機紀錄'})};
  return {ok: true, json: async () => ({jobs: []})};
};
await run('clearJobReservations(job, clearButton)');
assert.equal(fields['jobs-message'].textContent, '無法清除本機紀錄');
assert.equal(context.clearButton.disabled, false);
assert.ok(requests.every(r => r.url === '/api/jobs/job-b/clear-reservations' || r.url === '/api/jobs'));
""")


def test_console_design_keeps_advanced_options_collapsed_and_accessible():
    html = _render()
    assert '<main' in html
    assert 'aria-label="任務操作與狀態"' in html
    assert 'id="connection_notice" role="status" hidden' in html
    assert 'id="log_follow"' in html
    advanced = re.findall(r'<details[^>]*class="[^"]*advanced-card[^"]*"[^>]*>', html)
    assert len(advanced) == 3
    assert all(' open' not in tag for tag in advanced)
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    stylesheet = re.search(r'<link\b[^>]*rel="stylesheet"[^>]*href="([^"]+)"', html)
    assert stylesheet
    css_path = stylesheet.group(1).split('?', 1)[0].lstrip('/')
    assert css_path == 'static/workspace.css'
    css = (TEMPLATE_DIR.parent / css_path).read_text(encoding='utf-8')
    for feature in ('prefers-reduced-motion', 'prefers-reduced-transparency',
                    'prefers-contrast', ':focus-visible', ':active'):
        assert feature in css


def test_log_follow_can_be_disabled_without_losing_updates():
    _run_ui(r"""
fields.logs = new Element(); fields.logs.scrollTop = 17; fields.logs.scrollHeight = 100;
fields.log_follow = new Element(); fields.log_follow.checked = false;
run("renderLogs(['new entry'])");
assert.equal(fields.logs.scrollTop, 17);
assert.ok(fields.logs.innerHTML.includes('new entry'));
fields.log_follow.checked = true;
run("renderLogs(['new entry', 'second entry'])");
assert.equal(fields.logs.scrollTop, 100);
""")


def test_status_network_failure_keeps_last_state_and_displays_warning():
    _run_ui(r"""
run("renderStatus({running:true,status:'running',logs:[]})");
context.fetch = async () => { throw new Error('offline'); };
await run('pollStatus()');
assert.equal(fields.connection_notice.hidden, false);
assert.ok(fields.connection_notice.textContent.length > 0);
assert.equal(fields['btn-start'].disabled, true);
assert.equal(fields['btn-stop'].disabled, false);
""")


def test_dual_console_renders_accessible_mode_controls():
    html = _render()
    for element_id in ('console-workspace', 'overview-panel', 'overview-grid',
                       'mode-focus', 'mode-overview'):
        assert f'id="{element_id}"' in html
    for element_id in ('mode-focus', 'mode-overview'):
        button = re.search(rf'<button\b[^>]*id="{element_id}"[^>]*>', html)
        assert button and 'aria-pressed=' in button.group(0)


def test_mode_switch_remembers_view_without_starting_or_stopping_jobs():
    _run_ui(r"""
await run("setConsoleMode('overview')");
assert.equal(fields['console-workspace'].dataset.view, 'overview');
assert.equal(fields['overview-panel'].hidden, false);
assert.equal(fields['mode-focus'].getAttribute('aria-pressed'), 'false');
assert.equal(fields['mode-overview'].getAttribute('aria-pressed'), 'true');
assert.equal(storage.get('showtimes_console_mode_v1'), 'overview');
await run("setConsoleMode('focus')");
assert.equal(fields['console-workspace'].dataset.view, 'focus');
assert.equal(fields['overview-panel'].hidden, true);
assert.equal(fields['mode-focus'].getAttribute('aria-pressed'), 'true');
assert.equal(fields['mode-overview'].getAttribute('aria-pressed'), 'false');
assert.equal(storage.get('showtimes_console_mode_v1'), 'focus');
assert.ok(requests.every(request => !request.init?.method || request.init.method === 'GET'));
assert.ok(requests.every(request => !/\/(start|stop)$/.test(request.url)));
assert.equal(context.destination, undefined);
""")


def test_focus_mode_does_not_request_other_jobs_status():
    _run_ui(r"""
context.jobs = [
  {id: 'default', name: '預設任務', status: 'running', running: true},
  {id: 'job-c', name: '另一任務', status: 'idle', running: false},
];
await run("setConsoleMode('focus')");
requests.length = 0;
await run('refreshOverview(jobs)');
assert.equal(requests.length, 0);
context.fetch = async (url, init) => {
  requests.push({url, init});
  return {ok: true, json: async () => url === '/api/jobs' ? {jobs: context.jobs} : {logs: []}};
};
await run('pollStatus()');
assert.deepEqual(requests.map(request => request.url), ['/jobs/job-b/api/status', '/api/jobs']);
""")


@pytest.mark.parametrize('saved_mode, expected_mode', [('overview', 'overview'), ('invalid', 'focus')])
def test_console_restores_valid_saved_mode_on_page_load(saved_mode, expected_mode):
    _run_ui(f"""
storage.set('showtimes_console_mode_v1', {json.dumps(saved_mode)});
await run('init()');
assert.equal(fields['console-workspace'].dataset.view, {json.dumps(expected_mode)});
assert.equal(fields['overview-panel'].hidden, {str(expected_mode == 'focus').lower()});
assert.ok(requests.every(request => !request.init?.method || request.init.method === 'GET'));
""")


def test_overview_reads_each_job_through_encoded_get_routes():
    _run_ui(r"""
context.jobs = [
  {id: 'default', name: '預設任務', status: 'running', running: true, debug_port: 9333},
  {id: 'job/b', name: '分開任務', status: 'idle', running: false, debug_port: 9334},
];
run("currentConsoleMode = 'overview'");
await run('refreshOverview(jobs)');
assert.deepEqual(requests.map(request => request.url).sort(), ['/api/status', '/jobs/job%2Fb/api/status']);
assert.ok(requests.every(request => !request.init?.method || request.init.method === 'GET'));
assert.equal(fields['overview-grid'].children.length, 2);
""")


def test_overview_prevents_overlapping_refresh_and_recovers_after_timeout():
    _run_ui(r"""
context.jobs = [{id: 'job-b', name: '逾時任務', status: 'running', running: true, debug_port: 9334}];
run("currentConsoleMode = 'overview'");
const timers = new Map();
let nextTimer = 1;
context.setTimeout = (callback, delay) => {
  assert.ok(delay > 0 && delay <= 15000, 'Every status request needs a bounded timeout');
  const id = nextTimer++; timers.set(id, callback); return id;
};
context.clearTimeout = id => timers.delete(id);
context.fetch = (url, init) => {
  requests.push({url, init});
  assert.ok(init.signal, 'The request must be abortable');
  return new Promise((resolve, reject) => {
    init.signal.addEventListener('abort', () => reject(new Error('timed out')), {once: true});
  });
};
const pending = run('refreshOverview(jobs)');
await run('refreshOverview(jobs)');
assert.equal(requests.length, 1, 'A second refresh must not duplicate pending requests');
assert.equal(timers.size, 1);
for (const callback of [...timers.values()]) callback();
await pending;
assert.equal(timers.size, 0, 'Timeout cleanup must also run after failure');
context.fetch = async (url, init) => {
  requests.push({url, init});
  return {ok: true, json: async () => ({status: 'running', running: true, logs: ['重新連線成功']})};
};
run('nextOverviewAt = 0');
await run('refreshOverview(jobs)');
assert.equal(requests.length, 2, 'A timed out request must release the refresh guard');
assert.equal(timers.size, 0);
assert.ok(requests.every(request => !request.init?.method || request.init.method === 'GET'));
""")


@pytest.mark.parametrize('failure', ['network', 'http', 'invalid'])
def test_overview_isolates_failure_and_retains_last_state_until_recovery(failure):
    _run_ui(r"""
context.jobs = [
  {id: 'default', name: '正常任務', status: 'running', running: true, debug_port: 9333},
  {id: 'job-b', name: '連線失敗任務', status: 'running', running: true, debug_port: 9334},
];
run("currentConsoleMode = 'overview'");
context.fetch = async () => ({ok: true, json: async () => ({status: 'running', running: true, logs: ['最後成功讀取的紀錄']})});
await run('refreshOverview(jobs)');
const failed = run("overviewCards.get('job-b')");
const healthy = run("overviewCards.get('default')");
const previousStatus = failed.status.textContent;
const previousLog = failed.logs.textContent;
context.fetch = async url => {
  if (url === '/api/status') return {ok: true, json: async () => ({status: 'success', logs: ['另一任務仍然更新']})};
  if (FAILURE === 'network') throw new Error('offline');
  if (FAILURE === 'http') return {ok: false};
  return {ok: true, json: async () => ({error: 'missing status and logs'})};
};
run('nextOverviewAt = 0');
await run('refreshOverview(jobs)');
assert.equal(failed.status.textContent, previousStatus);
assert.equal(failed.logs.textContent, previousLog);
assert.equal(failed.warning.hidden, false);
assert.ok(failed.warning.textContent.includes('不代表任務已停止'));
assert.equal(healthy.logs.textContent, '另一任務仍然更新');
assert.equal(healthy.status.dataset.state, 'success');
assert.ok(healthy.status.textContent.includes('尚未付款'));
assert.equal(healthy.warning.hidden, true);
context.fetch = async () => ({ok: true, json: async () => ({status: 'running', logs: ['已恢復讀取']})});
run('nextOverviewAt = 0');
await run('refreshOverview(jobs)');
assert.equal(failed.warning.hidden, true);
assert.equal(failed.logs.textContent, '已恢復讀取');
""".replace('FAILURE', json.dumps(failure)))


def test_overview_bounds_logs_and_preserves_scroll_when_follow_is_disabled():
    _run_ui(r"""
context.jobs = [{id: 'job-b', name: '任務二', debug_port: 9334}];
context.lines = Array.from({length: 100}, (_, index) => `紀錄 ${index}`);
run("currentConsoleMode = 'overview'");
context.fetch = async () => ({ok: true, json: async () => ({status: 'running', logs: context.lines})});
await run('refreshOverview(jobs)');
const parts = run("overviewCards.get('job-b')");
assert.deepEqual(parts.logs.textContent.split('\n'), context.lines.slice(-80));
fields['overview-follow'].checked = false;
parts.logs.scrollTop = 17;
context.lines.push('紀錄 100');
run('nextOverviewAt = 0');
await run('refreshOverview(jobs)');
assert.equal(parts.logs.scrollTop, 17);
assert.equal(parts.logs.textContent.split('\n').length, 80);
assert.ok(parts.logs.textContent.endsWith('紀錄 100'));
run('followOverviewLogs()');
assert.equal(parts.logs.scrollTop, 17);
fields['overview-follow'].checked = true;
run('followOverviewLogs()');
assert.equal(parts.logs.scrollTop, parts.logs.scrollHeight);
""")


def test_overview_open_job_link_selects_focus_without_mutating_job():
    _run_ui(r"""
context.jobs = [{id: 'job/b', name: '任務二', debug_port: 9334}];
run("currentConsoleMode = 'overview'");
await run('refreshOverview(jobs)');
const parts = run("overviewCards.get('job/b')");
assert.equal(parts.link.href, '/jobs/job%2Fb/');
requests.length = 0;
parts.link.listeners.click();
assert.equal(storage.get('showtimes_console_mode_v1'), 'focus');
assert.equal(requests.length, 0);
""")


def test_overview_timeout_remains_active_while_reading_response_body():
    _run_ui(r"""
context.jobs = [{id: 'job-b', name: '回應未完成任務', debug_port: 9334}];
run("currentConsoleMode = 'overview'");
let timeoutCallback, cleared = false, bodyStarted = false;
context.setTimeout = callback => { timeoutCallback = callback; return 1; };
context.clearTimeout = () => { cleared = true; };
context.fetch = async (url, init) => ({
  ok: true,
  json: () => {
    bodyStarted = true;
    return new Promise((resolve, reject) => init.signal.addEventListener('abort', () => reject(new Error('body timed out'))));
  },
});
const pending = run('refreshOverview(jobs)');
await new Promise(resolve => setImmediate(resolve));
assert.equal(bodyStarted, true);
assert.equal(cleared, false, 'Reading response headers must not cancel the body timeout');
timeoutCallback();
await pending;
assert.equal(cleared, true);
assert.equal(run('overviewPollInFlight'), false);
const parts = run("overviewCards.get('job-b')");
assert.equal(parts.status.textContent, '狀態未知');
assert.equal(parts.warning.hidden, false);
""")


def test_overview_empty_job_list_removes_stale_cards_and_allows_repopulation():
    _run_ui(r"""
context.jobs = [{id: 'job-b', name: '任務二', debug_port: 9334}];
run("currentConsoleMode = 'overview'");
await run('refreshOverview(jobs)');
const oldCard = run("overviewCards.get('job-b').card");
assert.equal(fields['overview-grid'].children.length, 1);
requests.length = 0;
run('nextOverviewAt = 0');
await run('refreshOverview([])');
assert.equal(fields['overview-grid'].children.length, 0);
assert.ok(fields['overview-grid'].textContent.includes('尚無'));
assert.equal(run('overviewCards.size'), 0);
assert.equal(requests.length, 0);
await run('refreshOverview(jobs)');
assert.equal(fields['overview-grid'].children.length, 1);
assert.notEqual(fields['overview-grid'].children[0], oldCard);
assert.equal(run('overviewCards.size'), 1);
assert.equal(requests.length, 1);
""")
