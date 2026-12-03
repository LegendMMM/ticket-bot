'use strict';
const $ = id => document.getElementById(id);
let requesting = false;
let current = {};
function buttons() {
  const busy = requesting || current.running || current.busy;
  for (const id of ['browser', 'inspect', 'start', 'discord-test']) $(id).disabled = Boolean(busy);
  $('stop').disabled = !current.running;
}
function render(state) {
  current = state;
  $('status').textContent = state.message || state.status || '等待操作';
  $('events').textContent = (state.events || []).map(e => `${e.time}  ${e.message}`).join('\n');
  const d = state.discord;
  const delivery = {not_sent:'尚未發送', sending:'發送中', sent:'已送達 Discord', failed:'發送失敗，請查看控制台並接手', disabled:'秀泰共用通知已關閉', not_configured:'秀泰尚未設定有效 Discord Webhook'};
  $('discord-status').textContent = d ? `${d.configured ? '已連接秀泰通知頻道' : '未設定通知頻道'} · ${d.enabled ? '已啟用' : '已關閉'}${d.mention_enabled ? ' · 沿用 @ 提醒' : ''} · ${delivery[d.delivery] || d.delivery}` : '目前服務尚未載入 Discord 更新，請重新啟動 in89。';
  buttons();
}
async function post(path, body = {}) {
  requesting = true; buttons(); $('notice').textContent = '';
  try {
    const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content}, body: JSON.stringify(body)});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || '操作未完成');
    return result;
  } catch (error) { $('notice').textContent = error.message; return null; }
  finally { requesting = false; buttons(); }
}
$('browser').onclick = async () => { const result = await post('/api/browser'); if (result) $('notice').textContent = result.message; };
$('inspect').onclick = async () => {
  const result = await post('/api/inspect');
  if (result) {
    $('inspection').hidden = false;
    const movies = (result.movie_options?.[1] || []).filter(o => o.value).map(o => o.text);
    $('inspection').textContent = result.summary
      ? `${result.summary}\n可點選一般座位：${result.available} 席\n已勾選：${(result.selected || []).join('、') || '無'}`
      : `${result.title}\n目前在影城首頁；設定下方片名與場次後開始。\n\n可選電影：\n${movies.join('\n')}`;
  }
};
$('config').onsubmit = async event => {
  event.preventDefault();
  const data = new FormData(event.target);
  const config = Object.fromEntries(data);
  for (const key of ['count', 'interval', 'timeout']) config[key] = Number(config[key]);
  config.auto_next = data.has('auto_next');
  const result = await post('/api/start', config); if (result) render(result);
};
$('stop').onclick = async () => { const result = await post('/api/stop'); if (result) render(result); };
$('discord-test').onclick = async () => {
  const result = await post('/api/discord/test');
  if (result) $('notice').textContent = result.delivery === 'sent' ? 'Discord 測試通知已發送。' : '測試未送達：' + result.delivery;
};
async function poll() {
  try { const response = await fetch('/api/status'); if (!response.ok) throw new Error(); render(await response.json()); }
  catch { $('status').textContent = '本機助手連線中斷，請重新執行啟動檔。'; }
  setTimeout(poll, 1200);
}
poll();
