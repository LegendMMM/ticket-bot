"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const multiJobUI = Boolean($("jobs-list") && $("btn-new-job") && $("current-job") && $("jobs-feedback"));
  const jobId = new URLSearchParams(location.search).get("job") || "default";
  let assignedPort = null, jobsAvailable = false, creatingJob = false, lastJobs = "";
  const settingKeys = ["attach_debug_port", "attach_page_url_substring", "ticket_count", "ticket_type", "seat_preference", "watch_interval", "sale_time_date", "sale_time_time", "sale_time_enabled", "movie_keyword", "theater_code", "theater_keyword", "showtime_keyword", "selected_showtime_value"];
  const labels = {idle:"待命",running:"執行中",stopping:"停止中，正在清理",success:"已到達訂單確認頁",error:"執行失敗",stopped:"已停止"};
  let running = false, connected = false, pendingAction = false, settingsReady = false, saveTimer, savePromise = null, lastLogs = "", rememberedShowtime = "", settingsDirty = false;
  const phases = {idle:"等待開始",starting:"正在連接瀏覽器",ticket_showtime:"等待開賣／選擇場次",booking_option:"選擇付款選項",booking_rules:"確認訂票規定",ticket_type:"選擇票種與數量",seat_selection:"檢查座位／等待釋票",login_required:"等待登入",order_confirm:"已到達訂單確認頁",site_error:"威秀網站錯誤，稍後重試",blocked:"被威秀阻擋，已停止",unknown:"判斷頁面中",cleanup:"正在清理連線",success:"流程完成",error:"請查看下方錯誤紀錄",stopped:"已停止，可重新開始"};
  async function api(path, method = "GET", payload, job = jobId) {
    const url = new URL(path, location.origin);
    if (url.pathname !== "/api/jobs" && !url.pathname.startsWith("/api/notifications/discord")) url.searchParams.set("job", job);
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(url, {method, signal:controller.signal, headers:{"Content-Type":"application/json"}, ...(payload === undefined ? {} : {body:JSON.stringify(payload)})});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `伺服器回應 ${response.status}`);
      return data;
    } finally { clearTimeout(timeout); }
  }
  function message(text, error = false) { $("feedback").hidden = false; $("feedback").className = `banner ${error ? "error" : "success"}`; $("feedback").textContent = text; }
  function buttons() {
    const locked = running || pendingAction || creatingJob || !connected || !settingsReady;
    $("run-settings").disabled = locked;
    $("btn-takeover").disabled = locked;
    $("btn-stop").disabled = !running || pendingAction || !connected;
    $("btn-stop-quick").disabled = $("btn-stop").disabled;
    $("btn-focus-browser").disabled = !connected;
    $("btn-focus-browser-2").disabled = !connected;
    $("sale_time_date").disabled = locked || !$("sale_time_enabled").checked;
    $("sale_time_time").disabled = locked || !$("sale_time_enabled").checked;
    $("attach_debug_port").disabled = locked || jobId !== "default";
    if (multiJobUI) $("btn-new-job").disabled = creatingJob || !jobsAvailable;
    $("btn-run").disabled = locked || jobId !== "default";
    $("btn-watch").disabled = locked || jobId !== "default";
  }
  async function focusBrowser(targetJob = jobId, name = "") {
    try {
      const result = await api("/api/focus-browser", "POST", {}, targetJob);
      const where = result.title ? `（${result.title}）` : "";
      message(`${name ? `「${name}」` : ""}${result.message || "已切換到 Chrome"}${where}`);
    } catch(error) { message(error.message, true); }
  }
  async function pollJobs() {
    if (!multiJobUI) return;
    try {
      const data = await api("/api/jobs");
      if (!Array.isArray(data.jobs)) throw new Error("任務清單格式錯誤");
      const current = data.jobs.find(job => job.id === jobId);
      jobsAvailable = true;
      $("jobs-feedback").textContent = "";
      const serializedJobs = JSON.stringify(data.jobs.map(job => ({id:job.id,name:job.name,debug_port:job.debug_port,status:job.status,running:job.running,phase:job.phase,browser_open:job.browser_open})));
      if (serializedJobs !== lastJobs) {
        const fragment = document.createDocumentFragment();
        for (const job of data.jobs) {
          const card = document.createElement("div");
          card.className = `job-card${job.id === jobId ? " active" : ""}`;
          const link = document.createElement("a");
          link.href = `/?job=${encodeURIComponent(job.id)}`;
          link.className = "job-link";
          if (job.id === jobId) link.setAttribute("aria-current", "page");
          const name = document.createElement("strong"); name.textContent = job.name || job.id;
          const status = document.createElement("span");
          status.textContent = job.running ? (phases[job.phase] || "執行中") : (labels[job.status] || "待命");
          link.append(name, status);
          link.addEventListener("click", async event => { if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return; event.preventDefault(); if (creatingJob) return; await action(async () => { await saveSettings(); location.assign(link.href); }); });
          const meta = document.createElement("div"); meta.className = "job-meta";
          const dot = document.createElement("span"); dot.className = `chrome-dot${job.browser_open ? " on" : ""}`;
          const port = document.createElement("span"); port.textContent = `Chrome ${job.debug_port} ${job.browser_open ? "已開啟" : "未開啟"}`;
          meta.append(dot, port);
          const focus = document.createElement("button");
          focus.type = "button"; focus.className = "secondary job-focus"; focus.textContent = "跳到 Chrome";
          focus.disabled = !job.browser_open;
          focus.title = job.browser_open ? `把「${job.name || job.id}」的 Chrome 叫到最前面` : "這個任務的 Chrome 還沒開啟";
          focus.addEventListener("click", () => focusBrowser(job.id, job.name || job.id));
          card.append(link, meta, focus);
          fragment.append(card);
        }
        $("jobs-list").replaceChildren(fragment);
        lastJobs = serializedJobs;
      }
      if (current) {
        assignedPort = current.debug_port;
        if (jobId !== "default") $("attach_debug_port").value = String(assignedPort);
        $("current-job").textContent = `目前操作：${current.name || current.id}。開始、停止與設定只影響這個任務。`;
        document.title = `${current.name || current.id} · 威秀搶票控制台`;
        $("qb-title").textContent = `${current.name || current.id} · Chrome ${current.debug_port}`;
      } else $("jobs-feedback").textContent = "目前任務不存在，請切換清單中的任務。";
    } catch(error) { jobsAvailable = false; $("jobs-feedback").textContent = `無法更新任務清單：${error.message}`; }
    buttons();
  }
  async function jobsLoop() { if (!multiJobUI) return; await pollJobs(); setTimeout(jobsLoop, 5000); }
  function settings() { return Object.fromEntries(settingKeys.map(key => [key, key === "sale_time_enabled" ? $(key).checked : key === "selected_showtime_value" ? rememberedShowtime : $(key).value])); }
  async function saveSettings() {
    clearTimeout(saveTimer);
    if (savePromise) return savePromise;
    if (!settingsReady || !settingsDirty) return;
    savePromise = (async () => {
      try {
        while (settingsDirty) {
          const snapshot = settings();
          await api("/api/settings", "PUT", {settings:snapshot});
          settingsDirty = JSON.stringify(snapshot) !== JSON.stringify(settings());
        }
        $("settings-status").textContent = "設定已儲存；登入資訊與 Webhook 不包含在內。";
      } catch(error) {
        settingsDirty = true;
        $("settings-status").textContent = `設定尚未儲存：${error.message}`;
        throw error;
      } finally { savePromise = null; }
    })();
    return savePromise;
  }
  function scheduleSave() { settingsDirty = true; clearTimeout(saveTimer); saveTimer = setTimeout(() => { saveSettings().catch(() => {}); }, 450); }
  function syncSelection() { const option = $("selected_showtime_option_id").selectedOptions[0]; $("selected_showtime_value").value = option?.dataset.value || ""; rememberedShowtime = $("selected_showtime_value").value; }
  function renderShowtimes(items) {
    const previous = rememberedShowtime || $("selected_showtime_value").value;
    const select = $("selected_showtime_option_id");
    select.replaceChildren(new Option(items.length ? "請選擇場次" : "目前沒有可讀取的場次", ""));
    items.forEach((item, index) => { const option = new Option(String(item.text || item.value || `場次 ${index + 1}`), String(item.option_id ?? item.optionId ?? item.id ?? index)); option.dataset.value = String(item.value || item.text || ""); select.append(option); });
    const matches = Array.from(select.options).filter(option => option.dataset.value === previous && previous);
    if (matches.length === 1) select.value = matches[0].value;
    else if (!previous && items.length === 1) select.selectedIndex = 1;
    syncSelection();
    $("showtime-hint").textContent = previous && matches.length !== 1 ? "上次的場次已不在目前清單，請重新選擇。" : `已讀取 ${items.length} 個場次。`;
    scheduleSave();
  }
  let savedCases = [];
  const caseSettingKeys = settingKeys.filter(key => key !== "attach_debug_port");
  function renderCases(selectId = "") {
    const select = $("saved_case");
    select.replaceChildren(new Option(savedCases.length ? "選擇已存案件" : "尚無已存案件", ""));
    for (const item of savedCases) select.append(new Option(String(item.name || item.id), String(item.id)));
    if (selectId) select.value = selectId;
  }
  async function loadCases() {
    try { const data = await api("/api/cases"); savedCases = Array.isArray(data.cases) ? data.cases : []; renderCases(); }
    catch(error) { $("case-hint").textContent = `無法讀取已存案件：${error.message}`; }
  }
  function caseName() {
    const option = $("selected_showtime_option_id").selectedOptions[0];
    const showtime = option && option.value !== "" ? option.textContent : "目前頁面";
    const ticket = $("ticket_type").selectedOptions[0]?.textContent || $("ticket_type").value;
    const sale = $("sale_time_enabled").checked ? `${$("sale_time_date").value} ${$("sale_time_time").value} 開賣` : "立即接手";
    return `${showtime} · ${$("ticket_count").value} 張${ticket} · ${sale}`;
  }
  async function saveCase() {
    const option = $("selected_showtime_option_id").selectedOptions[0];
    const values = settings();
    const data = await api("/api/cases", "POST", {
      name: caseName(),
      settings: Object.fromEntries(caseSettingKeys.map(key => [key, values[key]])),
      selected_showtime_option_id: $("selected_showtime_option_id").value,
      selected_showtime_value: $("selected_showtime_value").value || rememberedShowtime,
      showtime_text: option && option.value !== "" ? option.textContent : "",
    });
    savedCases = [data.case, ...savedCases.filter(item => item.id !== data.case.id)];
    renderCases(data.case.id);
    $("case-hint").textContent = `已儲存案件：${data.case.name}`;
  }
  function applyCase() {
    const item = savedCases.find(entry => entry.id === $("saved_case").value);
    if (!item) throw new Error("請先選擇要套用的案件。");
    const values = item.settings || {};
    for (const key of caseSettingKeys) {
      if (key === "selected_showtime_value" || !Object.hasOwn(values, key)) continue;
      if (key === "sale_time_enabled") $(key).checked = values[key] === true; else $(key).value = String(values[key] ?? "");
    }
    const select = $("selected_showtime_option_id");
    if (item.selected_showtime_option_id !== "" || item.selected_showtime_value) {
      const option = new Option(item.showtime_text || item.selected_showtime_value || "已存場次", String(item.selected_showtime_option_id ?? ""));
      option.dataset.value = String(item.selected_showtime_value || "");
      select.replaceChildren(new Option("請選擇場次", ""), option);
      select.value = option.value;
    } else select.replaceChildren(new Option("案件未指定場次（接手目前頁面）", ""));
    syncSelection();
    $("showtime-hint").textContent = "已套用案件場次；若威秀頁面換了電影或影城，請重新抓場次。";
    $("case-hint").textContent = `已套用案件：${item.name}`;
    buttons(); scheduleSave();
    return item;
  }
  async function action(work) { if (pendingAction) return; pendingAction = true; buttons(); try { await work(); } catch(error) { message(error.message, true); } finally { pendingAction = false; buttons(); } }
  function payload(mode, takeover) {
    const values = settings();
    values.selected_showtime_value = takeover ? $("selected_showtime_value").value : "";
    const scheduled = values.sale_time_enabled;
    if (scheduled && (!values.sale_time_date || !values.sale_time_time)) throw new Error("請填寫完整開賣日期與時間。");
    const saleTime = scheduled ? `${values.sale_time_date} ${values.sale_time_time}:00` : "";
    $("sale_time").value = saleTime;
    return {...values, mode, takeover, sale_time:saleTime, sale_time_date:scheduled ? values.sale_time_date : "", sale_time_time:scheduled ? values.sale_time_time : "", selected_showtime_option_id:$("selected_showtime_option_id").value, takeover_config:{enabled:takeover,debug_port:values.attach_debug_port,cdp_url:takeover ? `http://127.0.0.1:${values.attach_debug_port}` : "",page_url_substring:values.attach_page_url_substring,selected_showtime_option_id:$("selected_showtime_option_id").value,selected_showtime_value:values.selected_showtime_value},ishow_email:$("ishow_email").value.trim(),ishow_password:$("ishow_password").value};
  }
  async function start(mode, takeover) {
    await action(async () => {
      if (jobId !== "default" && !takeover) throw new Error("獨立任務只支援接手模式，請使用「開始接手」。");
      if (takeover && $("selected_showtime_option_id").options.length > 1 && !$("selected_showtime_value").value) throw new Error("請先選擇目標場次。");
      const data = payload(mode, takeover);
      await saveSettings();
      await api("/api/start", "POST", data);
      running = true;
      $("ishow_password").value = "";
      message("已送出接手要求，請查看執行紀錄。");
      await poll();
    });
  }
  function logClass(line) {
    const classes = [];
    if (/\[error\]|error|failed|失敗|錯誤|阻擋|stalled|timed out|無法/i.test(line)) classes.push("err");
    else if (/已保留座位|Finished successfully|notification sent|已到達訂單/i.test(line)) classes.push("ok");
    else if (/\] State: /.test(line)) classes.push("state");
    if (/（重複 ×\d+）$/.test(line)) classes.push("rep");
    return classes.join(" ");
  }
  function renderStatus(data) {
    running = Boolean(data.running) || data.status === "stopping";
    $("status-text").textContent = labels[data.status] || data.status || "待命";
    $("status-dot").className = `dot ${Object.hasOwn(labels, data.status) ? data.status : "idle"}`;
    $("status-meta").textContent = phases[data.phase] || (running ? "系統正在接手，請留意瀏覽器與紀錄。" : "可調整設定後開始接手。");
    $("status-mode").textContent = {takeover:"接手模式",run:"傳統執行",watch:"持續監看"}[data.mode] || "待命";
    $("run-id").textContent = data.run_id ? `執行編號：${data.run_id}` : "";
    const notice = {sent:"已傳送",sending:"正在傳送",pending:"等待流程結果",failed:"傳送失敗",rejected:"Discord 拒絕通知",not_sent:"尚未傳送",not_configured:"尚未設定",disabled:"已停用"};
    $("discord-status").textContent = `${data.discord_enabled === false ? "通知已停用" : "通知已啟用"} · ${data.discord_configured ? "Webhook 已設定" : "Webhook 尚未設定"} · ${data.discord_mention_configured ? "已設定 @ 提及" : "不 @ 提及"} · ${data.discord_notification_sent ? "通知已傳送" : notice[data.notification_status] || "尚未傳送通知"}`;
    const lines = Array.isArray(data.logs) ? data.logs : [];
    $("qb-dot").className = $("status-dot").className;
    $("qb-phase").textContent = `${$("status-text").textContent} · ${$("status-meta").textContent}`;
    const last = lines.length ? String(lines[lines.length - 1]) : "";
    $("qb-last").textContent = last; $("qb-last").title = last;
    const serialized = JSON.stringify(lines);
    if (serialized !== lastLogs) { const box = $("log-box"); const follow = box.scrollHeight - box.scrollTop - box.clientHeight < 50; box.replaceChildren(...(lines.length ? lines : ["等待執行紀錄…"]).map(line => { const div = document.createElement("div"); div.className = `log ${logClass(String(line))}`.trim(); div.textContent = String(line); return div; })); if (follow) box.scrollTop = box.scrollHeight; lastLogs = serialized; }
    buttons();
    if (data.status === "stopping") $("btn-stop").disabled = true;
  }
  async function poll() {
    try { const data = await api("/api/status"); connected = true; $("connection").hidden = true; renderStatus(data); }
    catch(error) { connected = false; $("connection").hidden = false; $("connection").className = "banner error"; $("connection").textContent = `控制台連線中斷，無法確認執行狀態：${error.message}。正在重新連線…`; buttons(); }
  }
  async function pollLoop() { await poll(); setTimeout(pollLoop, 1000); }
  async function initDiscordPreferences() {
    if (!$("discord-preferences") || !$("discord_enabled") || !$("discord_mention_user_id") || !$("btn-discord-preferences") || !$("discord-preferences-status")) return;
    const feedback = $("discord-preferences-status");
    try {
      const data = await api("/api/notifications/discord/preferences");
      $("discord_enabled").checked = data.enabled !== false;
      $("discord_mention_user_id").value = data.mention_user_id || "";
      $("discord-preferences").disabled = false;
      feedback.textContent = "通知偏好已載入；修改後請按儲存。";
    } catch(error) { feedback.textContent = `無法讀取通知偏好：${error.message}。請重新整理控制台後再試。`; return; }
    for (const id of ["discord_enabled", "discord_mention_user_id"]) $(id).addEventListener("input", () => { feedback.textContent = "通知偏好尚未儲存。"; });
    $("btn-discord-preferences").addEventListener("click", async () => {
      const panel = $("discord-preferences"); panel.disabled = true;
      try {
        const enabled = $("discord_enabled").checked;
        await api("/api/notifications/discord/preferences", "POST", {enabled, mention_user_id:$("discord_mention_user_id").value.trim()});
        feedback.textContent = enabled ? "通知設定已儲存，套用到所有任務；未傳送測試通知。" : "通知已停用，所有任務都不會傳送測試或成功通知。";
        await poll();
      } catch(error) { feedback.textContent = `儲存失敗：${error.message}`; }
      finally { panel.disabled = false; }
    });
  }
  async function init() {
    const legacyDetails = $("btn-run")?.closest("details");
    if (legacyDetails) legacyDetails.hidden = jobId !== "default";
    const now = new Date(); $("sale_time_date").value = `${now.getFullYear()}-${String(now.getMonth()+1).padStart(2,"0")}-${String(now.getDate()).padStart(2,"0")}`;
    buttons();
    try { const data = await api("/api/settings"); for (const key of settingKeys) if (Object.hasOwn(data.settings || {}, key)) { if (key === "sale_time_enabled") $(key).checked = data.settings[key] === true; else $(key).value = String(data.settings[key] ?? ""); } rememberedShowtime = $("selected_showtime_value").value; $("selected_showtime_value").value = ""; if (rememberedShowtime) $("showtime-hint").textContent = `上次選擇：${rememberedShowtime}。請重新抓場次以確認。`; $("settings-status").textContent = "設定已載入，修改後自動儲存。"; }
    catch(error) { $("settings-status").textContent = `無法讀取設定，使用畫面預設值：${error.message}`; }
    settingsReady = true;
    if (jobId !== "default" && assignedPort !== null) $("attach_debug_port").value = String(assignedPort);
    if (multiJobUI) $("btn-new-job").addEventListener("click", async () => {
      if (creatingJob || pendingAction) return;
      creatingJob = true; buttons();
      try { await saveSettings(); const job = await api("/api/jobs", "POST", {}); if (!job.id) throw new Error("伺服器未回傳新任務編號"); location.assign(`/?job=${encodeURIComponent(job.id)}`); }
      catch(error) { message(`新增任務失敗：${error.message}`, true); creatingJob = false; buttons(); }
    });
    settingKeys.filter(key => key !== "selected_showtime_value").forEach(key => $(key).addEventListener("change", () => {
      if (["attach_debug_port", "attach_page_url_substring"].includes(key)) {
        $("selected_showtime_option_id").replaceChildren(new Option("瀏覽器設定已變更，請重新抓場次", ""));
        $("selected_showtime_value").value = "";
      }
      buttons(); scheduleSave();
    }));
    settingKeys.filter(key => key !== "selected_showtime_value").forEach(key => $(key).addEventListener("input", scheduleSave));
    $("selected_showtime_option_id").addEventListener("change", () => { syncSelection(); scheduleSave(); });
    $("btn-refresh-showtimes").addEventListener("click", () => action(async () => { const data = await api("/api/takeover/showtimes", "POST", {debug_port:$("attach_debug_port").value,page_url_substring:$("attach_page_url_substring").value.trim()}); renderShowtimes(Array.isArray(data.showtimes) ? data.showtimes : []); }));
    $("btn-launch-handoff").addEventListener("click", () => action(async () => { const result = await api("/api/launch-handoff-browser", "POST", {attach_debug_port:$("attach_debug_port").value}); message(result.message || "Chrome 已開啟，請登入並選擇場次頁。"); }));
    $("btn-case-save").addEventListener("click", () => action(saveCase));
    $("btn-case-apply").addEventListener("click", () => action(async () => { applyCase(); }));
    $("btn-case-apply-start").addEventListener("click", async () => { try { applyCase(); } catch(error) { message(error.message, true); return; } await start("takeover", true); });
    $("btn-case-delete").addEventListener("click", () => action(async () => {
      const item = savedCases.find(entry => entry.id === $("saved_case").value);
      if (!item) throw new Error("請先選擇要刪除的案件。");
      if (!confirm(`刪除案件「${item.name}」？`)) return;
      await api(`/api/cases/${encodeURIComponent(item.id)}`, "DELETE");
      savedCases = savedCases.filter(entry => entry.id !== item.id);
      renderCases();
      $("case-hint").textContent = `已刪除案件：${item.name}`;
    }));
    loadCases();
    $("btn-takeover").addEventListener("click", () => start("takeover", true)); $("btn-run").addEventListener("click", () => start("run", false)); $("btn-watch").addEventListener("click", () => start("watch", false));
    const stopRun = () => action(async () => { await api("/api/stop", "POST"); message("已要求停止，正在等候流程清理。"); await poll(); });
    $("btn-stop").addEventListener("click", stopRun);
    $("btn-stop-quick").addEventListener("click", stopRun);
    $("btn-focus-browser").addEventListener("click", () => focusBrowser());
    $("btn-focus-browser-2").addEventListener("click", () => focusBrowser());
    $("btn-discord").addEventListener("click", async () => { const button = $("btn-discord"); button.disabled = true; try { const result = await api("/api/notifications/discord", "POST", {webhook_url:$("discord_webhook_url").value.trim()}); $("discord_webhook_url").value = ""; message(result.message || "Webhook 已儲存；通知啟用時才會傳送測試通知。"); await poll(); } catch(error) { message(error.message, true); } finally { button.disabled = false; } });
    initDiscordPreferences();
    pollLoop();
    jobsLoop();
  }
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
  window.addEventListener("beforeunload", event => { if (settingsDirty || savePromise) { event.preventDefault(); event.returnValue = ""; } });
  init();
})();
