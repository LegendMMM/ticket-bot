"use strict";
const $ = id => document.getElementById(id);
let requesting = false, current = {}, target = null, connected = false;
function buttons() {
  const busy = requesting || current.running || current.busy || !connected;
  for (const id of ['browser', 'inspect', 'discord-test']) $(id).disabled = Boolean(busy);
  $('start').disabled = Boolean(busy || !target);
  $('stop').disabled = !current.running || requesting || !connected;
}
function showTarget() {
  $('target').textContent = target ? [target.movie, [target.cinema, target.screen, target.format].filter(Boolean).join(' · '), [target.date, target.time].filter(Boolean).join(' ')].join('\n') : '尚未讀取場次';
}
function render(state) {
  current = state;
  target = state.target || null;
  showTarget();
  $('status').textContent = state.status === 'awaiting_payment' ? `${state.message || '已到訂單資訊。'} 尚未付款，請在官網核對並接手。` : (state.message || state.status || '等待操作');
  const dc = state.discord || {};
  const delivery = {sent:'已送出',sending:'傳送中',failed:'傳送失敗',disabled:'通知已關閉',not_configured:'尚未設定',not_sent:'尚未傳送'};
  $('discord-status').textContent = `${dc.configured ? '已設定秀泰共用 Discord' : '尚未設定 Discord，請先至秀泰控制台設定'} · ${dc.enabled ? '通知開啟' : '通知關閉'} · ${dc.mention_enabled ? '@ 提醒開啟' : '@ 提醒關閉'} · ${delivery[dc.delivery] || '尚未傳送'}`;
  $('events').textContent = (state.events || []).map(e => `${e.time}  ${e.message}`).join('\n');
  buttons();
}
async function post(path, body = {}) {
  requesting = true; buttons(); $('notice').textContent = '';
  try {
    const response = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name="csrf-token"]').content},body:JSON.stringify(body)});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || '操作未完成，請重新整理控制台後重試。');
    return result;
  } catch(error) { $('notice').textContent = error.message; return null; }
  finally { requesting = false; buttons(); }
}
$('browser').onclick = async () => { const result = await post('/api/browser'); if(result) $('notice').textContent = result.message; };
$('inspect').onclick = async () => {
  target = null; showTarget();
  const result = await post('/api/inspect');
  if(result) {
    target = result.target || null; showTarget(); buttons();
    $('inspection').hidden = false;
    $('inspection').textContent = target ? `目前可選：${result.available ?? (result.seats || []).filter(s => s.available).length} 席。啟動前請核對上方場次。` : (result.message || '目前尚未進入可辨識的座位圖，請在官網選好場次後重新讀取。');
  }
};
const preferenceKey = 'skcinemas-preferences-v1';
const preferenceNames = ['count', 'interval', 'timeout', 'mode', 'preferred_row', 'auto_next', 'ticket_name'];
function savePreferences() {
  const values = {};
  for (const name of preferenceNames) {
    const input = $('config').elements.namedItem(name);
    values[name] = input.type === 'checkbox' ? input.checked : input.value;
  }
  try { localStorage.setItem(preferenceKey, JSON.stringify(values)); } catch { /* Storage may be disabled. */ }
}
function restorePreferences() {
  try {
    const values = JSON.parse(localStorage.getItem(preferenceKey) || '{}');
    if (!values || typeof values !== 'object' || Array.isArray(values)) return;
    for (const name of preferenceNames) {
      const input = $('config').elements.namedItem(name);
      if (input.type === 'checkbox') { if (typeof values[name] === 'boolean') input.checked = values[name]; }
      else if (typeof values[name] === 'string' && values[name].length <= 100) {
        const previous = input.value;
        input.value = values[name];
        if (!input.checkValidity() || (input.tagName === 'SELECT' && !input.value)) input.value = previous;
      }
    }
  } catch { /* Malformed preferences never prevent using the console. */ }
}
restorePreferences();
$('config').addEventListener('change', savePreferences);
$('config').onsubmit = async event => {
  event.preventDefault();
  savePreferences();
  if(!target) { $('notice').textContent = '請先讀取目前座位圖。'; return; }
  const data = new FormData(event.target), config = Object.fromEntries(data);
  for(const key of ['count','interval','timeout']) config[key] = Number(config[key]);
  config.auto_next = data.has('auto_next'); config.target = target;
  const result = await post('/api/start',config); if(result) render(result);
};
$('stop').onclick = async () => { const result = await post('/api/stop'); if(result) render(result); };
$('discord-test').onclick = async () => {
  const result = await post('/api/discord/test');
  if(result) $('notice').textContent = ({sent:'Discord 測試通知已送出。',failed:'Discord 傳送失敗，請檢查秀泰通知設定。',disabled:'秀泰共用通知目前關閉。',not_configured:'請先在秀泰控制台設定 Discord。'})[result.delivery] || '通知測試未完成。';
};
async function poll() {
  try {
    const response = await fetch('/api/status'); if(!response.ok) throw new Error();
    const state = await response.json();
    if(state.service !== 'skcinemas-assistant-v1') throw new Error();
    connected = true; render(state);
  } catch { connected = false; $('status').textContent = '本機助手連線中斷，請重新執行啟動檔。'; buttons(); }
  setTimeout(poll,1200);
}
poll();
