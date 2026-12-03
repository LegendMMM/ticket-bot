'use strict';
// Upgrade the cached single-column shell without interrupting running workers.
(async function initializeConsole() {
if (location.hostname === '127.0.0.1' && location.port === '5083') {
  location.replace('http://127.0.0.1:5080/' + location.search);
  return;
}
if (!document.getElementById('target_mode')) {
  const response = await fetch('/static/workspace.html', {cache:'no-store'});
  if (!response.ok) throw new Error('無法載入新版控制台，請重新整理。');
  const shell = await response.text();
  const template = document.createElement('template');
  template.innerHTML = shell;
  document.body.replaceChildren(template.content.cloneNode(true));
}
const $ = (id) => document.getElementById(id);
const fields = ['target_mode', 'movie_name', 'show_date', 'show_time', 'target_url', 'ticket_type', 'ticket_count', 'seat_mode', 'anchor', 'allow_split', 'wait_seconds', 'sale_time'];
const labels = {waiting_tickets:'等待活動票開放',checking_confirmation:'等待確認頁總價載入',idle:'尚未啟動', starting:'準備中', running:'執行中', waiting:'等待中', waiting_sale:'等待開賣', waiting_target:'等待目標場次', target_locked:'已找到目標場次', waiting_seats:'等待符合的座位', selecting_tickets:'選票中', selecting_seats:'選位中', waiting_manual_seats:'等待手動選位', awaiting_manual_seats:'等待手動選位', login_required:'請手動登入', awaiting_login:'請手動登入', awaiting_confirmation:'正在自動核對訂單與條款', submitting_confirmation:'正在送出訂票確認並等待轉址', awaiting_payment:'付款畫面已核對，尚未付款', stopped:'已停止', stopping:'正在停止', error:'已停止：發生錯誤', timed_out:'等待逾時', timeout:'等待逾時', needs_attention:'需人工處理', blocked:'需人工處理'};
const jobId = new URLSearchParams(location.search).get('job') || 'default';
const jobUrl = path => `${path}?job=${encodeURIComponent(jobId)}`;
let initialized = false;
let busy = false;
let supportsDiscovery = false;
let previousStatus = '';
let localRequest = false;
let discordInitialized = false;
const deliveryLabels = {not_sent:'尚未發送',not_tested:'尚未測試',sending:'發送中',sent:'Discord 已接收',failed:'發送失敗',disabled:'通知已停用',not_configured:'尚未設定頻道'};

function notice(message) { $('notice').textContent = message; $('notice').hidden = !message; }
async function api(path, payload = {}) {
  const response = await fetch(jobUrl(path), {method:'POST', headers:{'Content-Type':'application/json', 'X-CSRF-Token':document.querySelector('meta[name="csrf-token"]').content}, body:JSON.stringify(payload)});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '操作未完成');
  return data;
}
function render(data) {
  busy = data.running || data.inspecting;
  supportsDiscovery = (data.features || []).includes('discover_showtime');
  if ($('job-title')) $('job-title').textContent = data.job_name || '預設任務';
  if ($('status-dot')) $('status-dot').className = 'dot' + (data.running ? ' running' : data.status === 'awaiting_payment' ? ' success' : ['needs_attention','error'].includes(data.status) ? ' error' : '');
  $('job-current').textContent = `目前任務：${data.job_name || '預設任務'} · Chrome ${data.cdp_port}`;
  $('job-release').disabled = busy;
  const discord = data.discord || {};
  if ($('discord-status')) {
  $('discord-status').textContent = `${discord.configured ? '已設定頻道' : '尚未設定頻道'} · ${discord.enabled ? '通知啟用' : '通知停用'} · ${discord.source || ''}｜任務通知：${deliveryLabels[discord.delivery] || '尚未發送'}｜測試：${deliveryLabels[discord.test_delivery] || '尚未測試'}`;
  if (!discordInitialized) {
    $('discord-enabled').checked = Boolean(discord.enabled);
    $('discord-mention').checked = Boolean(discord.mention_enabled);
    discordInitialized = true;
  }
  for (const id of ['discord-save','discord-test','discord-reset','discord-enabled','discord-mention','discord-webhook']) $(id).disabled = !data.discord || busy || localRequest || discord.delivery === 'sending';
  if (!data.discord) $('discord-status').textContent = '通知設定介面會在下次重啟控制台後啟用。執行中的任務請勿重啟。';
  }
  $('status').textContent = labels[data.status] || data.status;
  document.title = data.status === 'idle' ? '美麗華訂票助手' : `${labels[data.status] || '訂票助手'} · 美麗華訂票助手`;
  $('message').textContent = data.message || '';
  const summary = data.details?.summary;
  $('details').textContent = Array.isArray(summary) ? summary.join('\n') : (typeof summary === 'string' ? summary : '');
  for (const id of ['start', 'browser', 'inspect']) $(id).disabled = busy || localRequest;
  $('stop').disabled = !data.running || data.status === 'stopping';
  for (const id of fields) $(id).disabled = busy;
  $('anchor').disabled = busy || $('seat_mode').value !== 'center';
  if (!initialized) {
    for (const id of fields) {
      const value = data.config?.[id];
      if (id === 'allow_split') $(id).checked = Boolean(value);
      else if (id === 'sale_time') $(id).value = ''; // Never silently reuse an old sale date.
      else if (value !== undefined && value !== null) $(id).value = value;
    }
    if ($('target_mode').value === 'discover') $('timing-settings').open = true;
    initialized = true;
  }
  updateTargetMode();
  $('events').replaceChildren(...(data.events?.length ? [...data.events].reverse() : [{time:'', message:'尚無紀錄'}]).map(event => {
    const item = document.createElement('li'); item.textContent = `${event.time} ${event.message}`.trim(); return item;
  }));
  if (data.status === 'awaiting_confirmation' && previousStatus !== data.status) {
    notice('正在自動核對場次、座位、金額及必要聯絡欄位；資訊相符後會勾選「我已同意」並單次前往付款。抵達已核對的綠界付款頁後停止並通知，目前尚未付款。');
  } else if (data.status === 'submitting_confirmation' && previousStatus !== data.status) {
    notice('正在送出訂票確認並等待轉址，請留意專用 Chrome 的訊息。請勿重複按送出；目前尚未付款。');
  } else if (data.status === 'awaiting_payment' && previousStatus !== data.status) {
    notice('綠界付款畫面的商店、商品與金額已核對，尚未付款。請回原專用 Chrome 檢查資料並自行完成付款。');
  } else if (data.status === 'needs_attention' && previousStatus !== data.status) {
    notice(data.message || '請回原專用 Chrome 核對目前頁面，尚未付款。');
  }
  previousStatus = data.status;
}
async function status() {
  try { const response = await fetch(jobUrl('/api/status')); if (!response.ok) throw new Error(); render(await response.json()); }
  catch { notice('控制台目前無法連線。請確認啟動視窗仍在執行。'); }
}
async function action(callback) {
  if (localRequest) return;
  localRequest = true;
  for (const id of ['start', 'browser', 'inspect']) $(id).disabled = true;
  notice('');
  try { await callback(); } catch (error) { notice(error.message); }
  finally { localRequest = false; await status(); }
}
$('browser').addEventListener('click', () => action(async () => notice((await api('/api/browser')).message)));
$('inspect').addEventListener('click', () => action(async () => {
  const page = await api('/api/inspect');
  const pageLabels = {timetable:'場次列表：點選場次可帶入網址', tickets:'已讀取票種頁', seats:'目前在選位頁', confirmation:'目前在確認頁，尚未付款', payment_redirect:'付款轉址中，尚未核對付款畫面', payment:'目前在綠界付款頁，尚未付款', login_required:'請先在專用 Chrome 手動登入', loading:'頁面載入中', unavailable:'票種尚未開放或頁面不完整', needs_attention:'請查看 Chrome 畫面', unknown:'請開啟場次列表或票種頁', wrong_site:'請開啟美麗華官網'};
  $('page-summary').textContent = [page.movie, page.date, page.time, page.message || pageLabels[page.state] || '無法辨識頁面'].filter(Boolean).join(' · ');
  if (page.url && page.identity?.movie_id && page.identity?.session) $('target_url').value = page.url;
  const tickets = page.tickets || [];
  $('ticket-options').replaceChildren(...tickets.map(ticket => {const item = document.createElement('option'); item.value = ticket.name; return item;}));
  if (!$('ticket_type').value.trim()) $('ticket_type').value = '活動票';
  $('showtimes').replaceChildren(...(page.showtimes || []).map(show => {
    const link = document.createElement('a');
    let url;
    try { url = new URL(show.url); } catch { return document.createTextNode(''); }
    if (url.origin !== 'https://www.miramarcinemas.tw' || url.pathname !== '/Booking/TicketType') return document.createTextNode('');
    link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer';
    link.textContent = [show.movie, show.date, show.time].filter(Boolean).join(' · ') || '場次票種頁';
    link.addEventListener('click', (event) => {event.preventDefault(); $('target_url').value = url.href; $('ticket_type').value = '活動票'; notice('已帶入場次網址。請在專用 Chrome 開啟該網址，再讀取票種。');});
    return link;
  }));
  if (page.message) notice(page.message);
}));
function updateTargetMode() {
  const discover = $('target_mode').value === 'discover';
  $('discovery-fields').hidden = !discover;
  $('target-url-field').hidden = discover;
  $('target_url').required = !discover;
  for (const id of ['movie_name','show_date','show_time']) {
    $(id).required = discover; $(id).disabled = busy || !discover;
  }
  $('sale_time').required = discover;
  $('start').disabled = busy || localRequest || (discover && !supportsDiscovery);
}
$('target_mode').addEventListener('change', () => {
  notice('');
  updateTargetMode();
  if ($('target_mode').value === 'discover') {
    $('ticket_type').value = '活動票';
    $('timing-settings').open = true;
    if (!supportsDiscovery) notice('開賣找場次功能需要重啟控制台載入新版，現有連結模式仍可使用。');
  }
});
$('task-form').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    const data = Object.fromEntries(fields.map(id => [id, id === 'allow_split' ? $(id).checked : $(id).value.trim()]));
    for (const key of ['ticket_count', 'wait_seconds']) data[key] = Number(data[key]);
    if (data.sale_time) data.sale_time += ':00+08:00';
    if (data.target_mode === 'discover') data.target_url = '';
    else { data.movie_name = ''; data.show_date = ''; data.show_time = ''; }
    if (data.seat_mode !== 'center') data.anchor = '';
    if (!supportsDiscovery) {
      if (data.target_mode === 'discover') throw new Error('請先重啟控制台載入開賣找場次功能。');
      for (const key of ['target_mode','movie_name','show_date','show_time']) delete data[key];
    }
    render(await api('/api/start', data));
  });
});
$('seat_mode').addEventListener('change', () => {
  $('anchor').disabled = busy || $('seat_mode').value !== 'center';
  if ($('seat_mode').value !== 'center') $('anchor').value = '';
});
$('stop').addEventListener('click', async () => {
  $('stop').disabled = true;
  try { render(await api('/api/stop')); } catch (error) { notice(error.message); }
});
if ($('discord-form')) {
$('discord-form').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    await api('/api/discord/settings', {enabled:$('discord-enabled').checked, mention_enabled:$('discord-mention').checked, webhook_url:$('discord-webhook').value.trim()});
    $('discord-webhook').value = '';
    discordInitialized = false;
    notice('通知設定已儲存。');
  });
});
$('discord-test').addEventListener('click', () => action(async () => {
  const result = await api('/api/discord/test');
  notice(`測試通知：${deliveryLabels[result.delivery] || '發送失敗'}。使用已儲存的設定，沒有執行購票。`);
}));
$('discord-reset').addEventListener('click', () => action(async () => {
  await api('/api/discord/settings', {clear_webhook:true});
  $('discord-webhook').value = '';
  discordInitialized = false;
  notice('已改用秀泰通知頻道，美麗華的通知開關保持不變。');
}));
}
status();
setInterval(status, 1500);

let jobsSignature = '';
async function refreshJobs() {
  try {
    const response = await fetch('/api/jobs');
    if (!response.ok) return;
    const data = await response.json();
    const signature = JSON.stringify(data);
    if (signature === jobsSignature) return;
    jobsSignature = signature;
    $('job-list').replaceChildren(...data.jobs.map(job => {
      const link = document.createElement('a');
      link.href = `/?job=${encodeURIComponent(job.id)}`;
      link.className = 'job-link'; link.textContent = job.name;
      if (job.id === jobId) link.setAttribute('aria-current', 'page');
      const meta = document.createElement('span'); meta.className = 'job-meta';
      meta.textContent = `${labels[job.status] || job.status} · 避讓座位 ${job.claims}`;
      const row = document.createElement('div'); row.className = 'job-item' + (job.id === jobId ? ' current' : ''); row.append(link, meta); return row;
    }));
    if (data.error) notice(data.error);
  } catch { /* status polling reports connection failures */ }
}
async function createJob(copy) {
  $('job-add').disabled = $('job-copy').disabled = true;
  try {
    const name = $('job-name').value.trim() || '新任務';
    const payload = copy ? {name, copy_from: jobId} : {name};
    const job = await api('/api/jobs', payload);
    location.assign(`/?job=${encodeURIComponent(job.id)}`);
  } catch (error) { notice(error.message); }
  finally { $('job-add').disabled = $('job-copy').disabled = false; }
}
$('job-add').addEventListener('click', () => createJob(false));
$('job-copy').addEventListener('click', () => createJob(true));
$('job-release').addEventListener('click', async () => {
  if (!confirm('請先在官網取消或確認訂單已失效。清除紀錄不會替你取消訂單。確定座位已釋放？')) return;
  try { await api('/api/jobs/release', {confirmed:true}); await refreshJobs(); }
  catch (error) { notice(error.message); }
});
refreshJobs();
setInterval(refreshJobs, 2500);

})().catch(error => { const note = document.getElementById('notice'); if (note) {note.textContent = error.message; note.hidden = false;} });
