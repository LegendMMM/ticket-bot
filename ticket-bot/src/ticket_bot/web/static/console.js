"use strict";
(() => {
  const $ = (id) => document.getElementById(id);

  // ---------- 對照表 ----------
  const STATUS_LABEL = {idle: "待命", running: "執行中", stopping: "停止中", success: "已到付款頁", error: "沒有搶到", stopped: "已停止"};
  const PHASE_LABEL = {
    idle: "等待開始", starting: "正在連接 Chrome", ticket_showtime: "等開賣／重整場次", booking_option: "選擇購票方式",
    booking_rules: "同意訂票規定", ticket_type: "選票種與張數", seat_selection: "選位／等待釋票", login_required: "等待登入 iShow",
    order_confirm: "已到付款頁", site_error: "威秀網站出錯，稍後自動重試", blocked: "被威秀擋下", unknown: "判斷頁面中",
    cleanup: "正在收尾", success: "完成", error: "已結束", stopped: "已停止",
  };
  const STEP_OF = {ticket_showtime: 1, site_error: 1, booking_option: 2, booking_rules: 2, ticket_type: 3, seat_selection: 4, order_confirm: 5, success: 5};
  const TICKET_TYPE = {full: "全票", student: "學生票", ishow: "會員票", senior: "敬老票", love: "愛心票"};
  const TIMING_KEYS = Array.from(document.querySelectorAll("[data-timing]"), (el) => el.id);
  const SETTING_KEYS = ["attach_debug_port", "attach_page_url_substring", "ticket_count", "ticket_type", "seat_preference", "watch_interval",
    "sale_time_date", "sale_time_time", "sale_time_enabled", "movie_keyword", "theater_code", "theater_keyword", "showtime_keyword", "selected_showtime_value",
    ...TIMING_KEYS];
  const FORM_KEYS = SETTING_KEYS.filter((key) => !["ticket_count", "selected_showtime_value"].includes(key));
  const CASE_KEYS = SETTING_KEYS.filter((key) => key !== "attach_debug_port");

  // ---------- 狀態 ----------
  let jobId = new URLSearchParams(location.search).get("job") || "default";
  let jobs = [];
  let snap = null;
  let connected = false;
  let busy = false;
  let settingsReady = false;
  let dirty = false;
  let saveTimer = null;
  let savePromise = null;
  let ticketCount = "2";
  let showtimeFresh = false;
  let cases = [];
  let lastLogsKey = "";
  let lastJobsKey = "";
  let alertFor = null;
  const seenStatus = new Map();
  const acknowledged = new Set();
  const jobEls = new Map();

  // ---------- 工具 ----------
  async function api(path, method = "GET", body, job = jobId) {
    const url = new URL(path, location.origin);
    if (!url.pathname.startsWith("/api/jobs") && !url.pathname.startsWith("/api/notifications/discord")) url.searchParams.set("job", job);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(url, {
        method, signal: controller.signal, headers: {"Content-Type": "application/json"},
        ...(body === undefined ? {} : {body: JSON.stringify(body)}),
      });
      let data = {};
      try { data = await response.json(); } catch { /* 非 JSON 回應 */ }
      if (!response.ok) throw new Error(data.error || `伺服器回應 ${response.status}`);
      return data;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("控制台沒有回應（逾時）");
      throw error;
    } finally { clearTimeout(timer); }
  }
  let toastTimer = null;
  function toast(text, bad = false) {
    const el = $("toast");
    el.textContent = text;
    el.className = `toast${bad ? " bad" : ""}`;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, bad ? 7000 : 3500);
  }
  async function act(work) {
    if (busy) return;
    busy = true; render();
    try { await work(); } catch (error) { toast(error.message, true); } finally { busy = false; render(); }
  }
  // 頁面自己畫的確認框。Claude App 內建瀏覽器的 confirm()/prompt() 不會顯示、
  // 會直接當成「取消」，所以不能用原生對話框。input 不是 null 時回傳輸入的文字（取消回傳 null）。
  function ask(text, {title = "確認", ok = "確定", danger = false, input = null} = {}) {
    return new Promise((resolve) => {
      const dialog = $("dlg-ask"), field = $("dlg-ask-input"), okButton = $("dlg-ask-ok");
      $("dlg-ask-title").textContent = title;
      $("dlg-ask-text").textContent = text;
      field.hidden = input === null;
      field.value = input ?? "";
      okButton.textContent = ok;
      okButton.className = `btn ${danger ? "danger" : "primary"}`;
      dialog.returnValue = "";
      dialog.addEventListener("close", () => {
        const confirmed = dialog.returnValue === "ok";
        resolve(input === null ? confirmed : (confirmed ? field.value : null));
      }, {once: true});
      dialog.showModal();
      if (input === null) okButton.focus(); else { field.focus(); field.select(); }
    });
  }
  const pad = (n) => String(n).padStart(2, "0");
  function formatSpan(ms) {
    const total = Math.max(0, Math.floor(ms / 1000));
    const d = Math.floor(total / 86400), h = Math.floor((total % 86400) / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
    return d ? `${d} 天 ${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(h)}:${pad(m)}:${pad(s)}`;
  }
  function parseSaleAt(text) {
    const match = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})/.exec(String(text || ""));
    return match ? new Date(+match[1], +match[2] - 1, +match[3], +match[4], +match[5]).getTime() : null;
  }
  const currentJob = () => jobs.find((job) => job.id === jobId);
  const isRunning = () => Boolean(snap && (snap.running || snap.status === "stopping"));
  const chromeOpen = () => Boolean(currentJob()?.browser_open);
  const isBlocked = (s) => Boolean(s && s.status === "error" && s.blocked_reason);

  // ---------- 設定表單 ----------
  function readSettings() {
    const values = {};
    for (const key of FORM_KEYS) values[key] = key === "sale_time_enabled" ? $(key).checked : $(key).value;
    values.ticket_count = ticketCount;
    values.selected_showtime_value = selectedShowtime().value;
    return values;
  }
  function applySettings(values, {resetMissingTiming = false} = {}) {
    for (const key of FORM_KEYS) {
      if (!Object.hasOwn(values, key)) {
        // 切換任務時，沒設過的秒數要回到預設，不能沿用上一個任務的值。
        if (resetMissingTiming && TIMING_KEYS.includes(key)) $(key).value = "";
        continue;
      }
      if (key === "sale_time_enabled") $(key).checked = values[key] === true;
      else $(key).value = String(values[key] ?? "");
    }
    if (Object.hasOwn(values, "ticket_count")) setTicketCount(String(values.ticket_count || "2"));
    syncSeatSeg(); syncSaleFields(); syncSpeedSummary();
  }
  function clampTiming(el) {
    if (el.value.trim() === "") return;
    const value = Number(el.value), min = Number(el.min), max = Number(el.max);
    if (!Number.isFinite(value)) { el.value = ""; return; }
    const clamped = Math.min(max, Math.max(min, value));
    if (clamped !== value) { el.value = String(clamped); toast(`秒數超出範圍，已調整為 ${clamped} 秒`); }
  }
  function syncSpeedSummary() {
    const custom = TIMING_KEYS.filter((key) => $(key).value.trim() !== "").length;
    $("speed-summary").textContent = custom ? ` · 已自訂 ${custom} 項` : " · 全部預設";
  }
  function setTicketCount(value) {
    ticketCount = value;
    for (const button of $("ticket-count-seg").children) button.setAttribute("aria-checked", String(button.dataset.value === value));
  }
  const SEAT_PRESETS = ["center", "front", "back"];
  function syncSeatSeg() {
    // 威秀流程只認 front / back，其他值（含舊的指定座位）一律當成中間。
    const raw = $("seat_preference").value.trim().toLowerCase();
    const value = SEAT_PRESETS.includes(raw) ? raw : "center";
    for (const button of $("seat-seg").children) button.setAttribute("aria-checked", String(button.dataset.seat === value));
  }
  function syncSaleFields() {
    const on = $("sale_time_enabled").checked;
    $("sale-fields").hidden = !on;
    $("sale-hint").textContent = on ? "到開賣時間前每 5 秒重整場次頁，時間一到立刻開始。" : "關閉時，按「開始接手」就立刻開始。";
  }
  function selectedShowtime() {
    const option = $("showtime").selectedOptions[0];
    const value = option?.dataset.value || "";
    const fresh = showtimeFresh && option && !["", "saved"].includes(option.value);
    return {value, optionId: fresh ? option.value : "", text: option && option.value ? option.textContent : ""};
  }
  function setShowtimeOptions(items, keepValue) {
    const select = $("showtime");
    const options = [new Option(items.length ? "請選擇場次" : "接手目前頁面（不指定）", "")];
    for (const [index, item] of items.entries()) {
      const label = String(item.text || item.value || `場次 ${index + 1}`);
      const option = new Option(item.unavailable ? `${label}（售完／未開放）` : label, String(item.optionId ?? item.option_id ?? index));
      option.dataset.value = String(item.value || item.text || "");
      options.push(option);
    }
    select.replaceChildren(...options);
    const match = Array.from(select.options).find((option) => keepValue && option.dataset.value === keepValue);
    if (match) select.value = match.value;
    else if (items.length === 1) select.selectedIndex = 1;
  }
  function setRememberedShowtime(value, label = "上次選擇") {
    const select = $("showtime");
    const options = [new Option("接手目前頁面（不指定）", "")];
    if (value) {
      const option = new Option(`${value}（${label}）`, "saved");
      option.dataset.value = value;
      options.push(option);
    }
    select.replaceChildren(...options);
    select.value = value ? "saved" : "";
    showtimeFresh = false;
  }
  function scheduleSave() {
    if (!settingsReady) return;
    dirty = true;
    $("save-state").textContent = "儲存中…";
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => { saveNow().catch(() => {}); }, 400);
  }
  async function saveNow() {
    clearTimeout(saveTimer);
    if (savePromise) await savePromise.catch(() => {});
    if (!settingsReady || !dirty) return;
    const job = jobId;
    savePromise = (async () => {
      try {
        while (dirty && job === jobId) {
          const values = readSettings();
          dirty = false;
          await api("/api/settings", "PUT", {settings: values}, job);
        }
        $("save-state").textContent = "已自動儲存";
      } catch (error) {
        dirty = true;
        $("save-state").textContent = `沒有儲存：${error.message}`;
        throw error;
      } finally { savePromise = null; }
    })();
    return savePromise;
  }
  async function loadSettings() {
    settingsReady = false;
    $("save-state").textContent = "讀取設定中…";
    const job = jobId;
    try {
      const data = await api("/api/settings", "GET", undefined, job);
      if (job !== jobId) return;
      const values = data.settings || {};
      applySettings(values, {resetMissingTiming: true});
      setRememberedShowtime(String(values.selected_showtime_value || ""));
      $("showtime-hint").textContent = "Chrome 停在電影場次頁時按「抓場次」。已在票種或座位頁可以不指定。";
      $("save-state").textContent = "修改會自動儲存";
    } catch (error) {
      $("save-state").textContent = `讀不到設定：${error.message}`;
    }
    if (job === jobId) { settingsReady = true; render(); }
  }

  // ---------- 已存案件 ----------
  function renderCases(selectId = "") {
    const select = $("saved_case");
    select.replaceChildren(new Option(cases.length ? "選擇已存案件…" : "尚無已存案件", ""));
    for (const item of cases) select.append(new Option(String(item.name || item.id), String(item.id)));
    if (selectId) select.value = selectId;
    renderCaseDetail();
    render();
  }
  async function loadCases() {
    try { const data = await api("/api/cases"); cases = Array.isArray(data.cases) ? data.cases : []; renderCases(); }
    catch (error) { toast(`讀不到已存案件：${error.message}`, true); }
  }
  function caseName() {
    const show = selectedShowtime();
    const sale = $("sale_time_enabled").checked ? `${$("sale_time_date").value} ${$("sale_time_time").value} 開賣` : "立即接手";
    return `${show.value || "目前頁面"} · ${ticketCount} 張${TICKET_TYPE[$("ticket_type").value] || ""} · ${sale}`;
  }
  async function saveCase() {
    const values = readSettings();
    const show = selectedShowtime();
    const data = await api("/api/cases", "POST", {
      name: caseName(),
      settings: Object.fromEntries(CASE_KEYS.map((key) => [key, values[key]])),
      selected_showtime_option_id: show.optionId,
      selected_showtime_value: show.value,
      showtime_text: show.text,
    });
    cases = [data.case, ...cases.filter((item) => item.id !== data.case.id)];
    renderCases(data.case.id);
    toast(`已存成案件：${data.case.name}`);
  }
  function renderCaseDetail() {
    const item = cases.find((entry) => entry.id === $("saved_case").value);
    if (!item) { $("case-detail").textContent = ""; return; }
    const place = [item.cinema_name, item.movie_title].filter(Boolean).join(" · ");
    $("case-detail").textContent = item.ticket_url
      ? `票種頁直達：套用後 Chrome 直接打開${place ? `「${place}」` : "這一場"}${item.showtime_text ? ` ${item.showtime_text}` : ""} 的選票種頁，開始後從選張數開始刷。`
      : item.page_url
      ? `套用後 Chrome 會前往：${place || "這個案件的場次頁"}`
      : "這個案件是舊的，沒有存場次頁網址，套用只會改設定。請在 Chrome 打開場次頁後重新存一次。";
  }
  async function applyCase() {
    const item = cases.find((entry) => entry.id === $("saved_case").value);
    if (!item) throw new Error("請先選一個已存案件。");
    const values = {...(item.settings || {})};
    delete values.attach_debug_port;
    applySettings(values);
    setRememberedShowtime(String(item.selected_showtime_value || values.selected_showtime_value || ""), "案件");
    scheduleSave();
    if (item.ticket_url) {
      // 票種頁直達：不用抓場次，Chrome 直接打開這一場的選票種頁。
      if (!chromeOpen()) await launchChrome();
      await api("/api/navigate", "POST", {url: item.ticket_url});
      showtimeFresh = false;  // 場次清單跟這一頁無關，開始時不用再選場次
      $("showtime-hint").textContent = `已打開票種頁${item.showtime_text ? `（${item.showtime_text}）` : ""}，按開始就從選張數開始刷。`;
      await new Promise((resolve) => setTimeout(resolve, 1500));
      return item;
    }
    if (!item.page_url) {
      toast("這個案件沒有存場次頁網址，只套用了設定。", true);
      return item;
    }
    // 帶 Chrome 回到案件的場次頁，再抓一次場次並選好案件的場次。
    if (!chromeOpen()) await launchChrome();
    await api("/api/navigate", "POST", {url: item.page_url});
    $("showtime-hint").textContent = "已前往案件的場次頁，正在抓場次…";
    await new Promise((resolve) => setTimeout(resolve, 2000));
    await fetchShowtimes();
    const wanted = String(item.selected_showtime_value || "");
    if (wanted && selectedShowtime().value !== wanted) {
      throw new Error(`這一頁找不到案件的場次 ${wanted}，請手動選擇場次。`);
    }
    return item;
  }

  // ---------- 動作 ----------
  function startPayload(mode, takeover) {
    const values = readSettings();
    const show = selectedShowtime();
    const scheduled = values.sale_time_enabled;
    if (scheduled && (!values.sale_time_date || !values.sale_time_time)) throw new Error("請填完整的開賣日期與時間。");
    const saleTime = scheduled ? `${values.sale_time_date} ${values.sale_time_time}:00` : "";
    const showtimeValue = takeover ? show.value : "";
    return {
      ...values, mode, takeover, sale_time: saleTime,
      sale_time_date: scheduled ? values.sale_time_date : "", sale_time_time: scheduled ? values.sale_time_time : "",
      selected_showtime_value: showtimeValue, selected_showtime_option_id: show.optionId,
      takeover_config: {
        enabled: takeover, debug_port: values.attach_debug_port,
        cdp_url: takeover ? `http://127.0.0.1:${values.attach_debug_port}` : "",
        page_url_substring: values.attach_page_url_substring,
        selected_showtime_option_id: show.optionId, selected_showtime_value: showtimeValue,
      },
      ishow_email: $("ishow_email").value.trim(), ishow_password: $("ishow_password").value,
    };
  }
  function askNotificationPermission() {
    try { if ("Notification" in window && Notification.permission === "default") Notification.requestPermission(); } catch { /* 不支援 */ }
  }
  async function start(mode = "takeover", takeover = true) {
    if (takeover && showtimeFresh && $("showtime").options.length > 1 && !selectedShowtime().value) {
      throw new Error("已經抓到場次了，請先選一個場次。");
    }
    if (snap?.status === "success" && !(await ask(
      "這個任務已經保留座位、正在等你付款。\n重新開始會讓 Chrome 跳離付款頁，座位可能會被放掉。",
      {title: "確定要重新開始？", ok: "重新開始", danger: true},
    ))) return;
    askNotificationPermission();
    const body = startPayload(mode, takeover);
    await saveNow();
    await api("/api/start", "POST", body);
    $("ishow_password").value = "";
    acknowledged.delete(jobId);
    toast(takeover ? "已開始接手" : "已開始");
    await pollStatus();
  }
  async function stop() {
    await api("/api/stop", "POST");
    toast("已要求停止");
    await pollStatus();
  }
  async function resetRun() {
    if (snap?.status === "success" && !(await ask(
      "座位還保留在 Chrome 的付款頁。\n重置會讓 Chrome 回到場次頁，沒付款的座位會被放掉。\n\n已經付完款、或不要這張了才按「重置」。",
      {title: "確定要重置？", ok: "重置", danger: true},
    ))) return;
    const job = jobId;
    const result = await api("/api/reset", "POST", {return_to_showtimes: true}, job);
    if (alertFor?.id === job) clearAlert();
    acknowledged.delete(job);
    seenStatus.set(job, "idle");
    lastLogsKey = "";
    toast(result.message || "已重置");
    await Promise.all([pollStatus(), pollJobs()]);
    if (result.navigated && job === jobId) {
      // 等場次頁載入後自動抓一次場次，直接選下一場。
      await new Promise((resolve) => setTimeout(resolve, 2500));
      if (job === jobId && !isRunning()) {
        try { await fetchShowtimes(); } catch (error) { $("showtime-hint").textContent = `自動抓場次失敗：${error.message}，請手動按「抓場次」。`; }
      }
    }
  }
  async function launchChrome() {
    const port = $("attach_debug_port").value;
    const result = await api("/api/launch-handoff-browser", "POST", {attach_debug_port: port});
    toast(result.message || "Chrome 已開啟，請登入並打開電影場次頁。");
    await pollJobs();
  }
  async function jumpTo(job = jobId) {
    try {
      const result = await api("/api/focus-browser", "POST", {}, job);
      toast(`${result.message || "已切換到 Chrome"}${result.title ? `（${result.title}）` : ""}`);
    } catch (error) { toast(error.message, true); }
  }
  async function fetchShowtimes() {
    const keep = selectedShowtime().value;
    const data = await api("/api/takeover/showtimes", "POST", {
      debug_port: $("attach_debug_port").value, page_url_substring: $("attach_page_url_substring").value.trim(),
    });
    const items = Array.isArray(data.showtimes) ? data.showtimes : [];
    showtimeFresh = true;
    setShowtimeOptions(items, keep);
    $("showtime-hint").textContent = items.length ? `抓到 ${items.length} 個場次。` : "這一頁沒有場次按鈕。請在 Chrome 打開電影的場次頁再抓一次。";
    scheduleSave();
  }
  async function switchJob(id) {
    if (id === jobId) return;
    try { await saveNow(); } catch { /* 儲存失敗也允許切換，錯誤已顯示 */ }
    jobId = id;
    history.replaceState(null, "", id === "default" ? "/" : `/?job=${encodeURIComponent(id)}`);
    snap = null; lastLogsKey = ""; showtimeFresh = false;
    $("log-box").replaceChildren(logLine("讀取中…", "muted"));
    $("ishow_password").value = "";
    renderJobs(); render();
    await Promise.all([loadSettings(), pollStatus()]);
  }
  async function newJob() {
    await saveNow().catch(() => {});
    const job = await api("/api/jobs", "POST", {});
    await pollJobs();
    await switchJob(job.id);
    toast(`已新增「${job.name}」，Chrome 連接埠 ${job.debug_port}`);
  }
  async function renameJob() {
    const job = currentJob();
    if (!job || job.id === "default") return;
    const name = await ask("輸入新的任務名稱。", {title: "任務改名", ok: "儲存", input: job.name});
    if (name === null || !name.trim()) return;
    await api(`/api/jobs/${encodeURIComponent(job.id)}`, "PATCH", {name: name.trim()});
    await pollJobs();
  }
  async function deleteJob() {
    const job = currentJob();
    if (!job || job.id === "default") return;
    if (!(await ask("只會從清單移除，Chrome 的登入資料會保留。", {title: `刪除任務「${job.name}」？`, ok: "刪除", danger: true}))) return;
    await api(`/api/jobs/${encodeURIComponent(job.id)}`, "DELETE");
    await switchJob("default");
    await pollJobs();
    toast(`已刪除「${job.name}」`);
  }

  // ---------- 提醒 ----------
  function beep() {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      [0, 0.25, 0.5].forEach((offset) => {
        const osc = ctx.createOscillator(), gain = ctx.createGain();
        osc.frequency.value = 880; osc.connect(gain); gain.connect(ctx.destination);
        gain.gain.setValueAtTime(0.0001, ctx.currentTime + offset);
        gain.gain.exponentialRampToValueAtTime(0.25, ctx.currentTime + offset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + offset + 0.2);
        osc.start(ctx.currentTime + offset); osc.stop(ctx.currentTime + offset + 0.22);
      });
    } catch { /* 瀏覽器不允許播放 */ }
  }
  function raiseAlert(job, kind) {
    const good = kind === "ok";
    // 已保留座位的提醒最重要，別讓後來的「被擋下」蓋掉它。
    if (!good && alertFor?.kind === "ok" && !$("alert").hidden) {
      toast(`${job.name}：被威秀擋下（${job.blocked_reason}）`, true);
      renderJobs(); return;
    }
    alertFor = {id: job.id, kind};
    $("alert").className = `alert${good ? "" : " bad"}`;
    $("alert-title").textContent = good ? `${job.name}：已保留座位！` : `${job.name}：被威秀擋下，已停止`;
    $("alert-text").textContent = good
      ? "請馬上到 Chrome 登入並付款，座位只保留約 10 分鐘。不要重新開始這個任務，會把頁面跳走。"
      : `原因：${job.blocked_reason}。請到 Chrome 手動處理（驗證、等一下再試），再重新開始。`;
    $("alert").hidden = false;
    if (good) beep();
    try {
      if ("Notification" in window && Notification.permission === "granted") {
        new Notification(good ? "威秀：已保留座位，請付款" : "威秀：被擋下，已停止", {body: job.name, requireInteraction: good});
      }
    } catch { /* 系統通知失敗不影響 */ }
    renderJobs(); render();
  }
  function clearAlert() {
    if (alertFor) acknowledged.add(alertFor.id);
    alertFor = null;
    $("alert").hidden = true;
    renderJobs(); render();
  }

  // ---------- 任務清單 ----------
  const JUMP_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M9 2.5h4.5V7M13.5 2.5 7.5 8.5M12 9.5V13a.5.5 0 0 1-.5.5h-8A.5.5 0 0 1 3 13V5a.5.5 0 0 1 .5-.5H7" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  function dotClass(job) {
    if (job.running) return job.status === "stopping" ? "stopping" : "running";
    if (job.status === "error" && job.blocked_reason) return "blocked";
    return job.status || "idle";
  }
  function jobSummary(job) {
    const s = job.summary || {};
    const show = s.showtime || "目前頁面";
    const count = s.ticket_count ? `${s.ticket_count} 張${TICKET_TYPE[s.ticket_type] || ""}` : "";
    return [show, count].filter(Boolean).join(" · ");
  }
  function jobStateText(job, now = Date.now()) {
    const saleAt = parseSaleAt(job.summary?.sale_at);
    if (job.running) {
      if (saleAt && saleAt > now && (job.phase === "ticket_showtime" || job.phase === "starting")) return `等開賣 ${formatSpan(saleAt - now)}`;
      return PHASE_LABEL[job.phase] || "執行中";
    }
    if (job.status === "success") return "已到付款頁！";
    if (job.status === "error" && job.blocked_reason) return "被威秀擋下";
    const label = STATUS_LABEL[job.status] || "待命";
    return job.browser_open ? label : `${label} · Chrome 未開`;
  }
  function renderJobs() {
    const list = $("task-list");
    const key = JSON.stringify(jobs.map((job) => job.id));
    if (key !== lastJobsKey) {
      jobEls.clear();
      const items = jobs.map((job) => {
        const li = document.createElement("li");
        li.className = "task";
        const main = document.createElement("button");
        main.type = "button"; main.className = "task-main";
        const dot = document.createElement("span"); dot.className = "status-dot";
        const name = document.createElement("span"); name.className = "task-name";
        const sub = document.createElement("span"); sub.className = "task-sub";
        const state = document.createElement("span"); state.className = "task-state";
        main.append(dot, name, sub, state);
        main.addEventListener("click", () => switchJob(job.id));
        const jump = document.createElement("button");
        jump.type = "button"; jump.className = "task-jump"; jump.innerHTML = JUMP_ICON;
        jump.addEventListener("click", () => jumpTo(job.id));
        li.append(main, jump);
        jobEls.set(job.id, {li, main, dot, name, sub, state, jump});
        return li;
      });
      list.replaceChildren(...(items.length ? items : [Object.assign(document.createElement("li"), {className: "muted pad", textContent: "沒有任務"})]));
      lastJobsKey = key;
    }
    for (const job of jobs) {
      const el = jobEls.get(job.id);
      if (!el) continue;
      el.li.classList.toggle("active", job.id === jobId);
      el.li.classList.toggle("alerting", job.status === "success" && !acknowledged.has(job.id));
      if (job.id === jobId) el.main.setAttribute("aria-current", "true"); else el.main.removeAttribute("aria-current");
      el.dot.className = `status-dot ${dotClass(job)}`;
      el.name.textContent = job.name || job.id;
      el.sub.textContent = jobSummary(job);
      el.state.textContent = jobStateText(job);
      el.state.classList.toggle("live", Boolean(job.running));
      el.jump.disabled = !job.browser_open;
      const label = job.browser_open ? `跳到「${job.name}」的 Chrome（${job.debug_port}）` : `「${job.name}」的 Chrome 還沒開（${job.debug_port}）`;
      el.jump.title = label; el.jump.setAttribute("aria-label", label);
    }
  }
  async function pollJobs() {
    try {
      const data = await api("/api/jobs");
      jobs = Array.isArray(data.jobs) ? data.jobs : [];
      if (jobs.length && !jobs.some((job) => job.id === jobId)) { await switchJob("default"); return; }
      for (const job of jobs) {
        const previous = seenStatus.get(job.id);
        const blocked = job.status === "error" && job.blocked_reason;
        if (previous !== undefined && previous !== job.status) {
          if (job.status === "success") { acknowledged.delete(job.id); raiseAlert(job, "ok"); }
          else if (blocked) raiseAlert(job, "bad");
        }
        seenStatus.set(job.id, job.status);
      }
      renderJobs(); render();
    } catch { /* 連線狀態由 pollStatus 顯示 */ }
  }

  // ---------- 目前任務 ----------
  function logClass(line) {
    const classes = [];
    if (/\[error\]|error|failed|失敗|錯誤|阻擋|擋下|stalled|timed out|無法/i.test(line)) classes.push("err");
    else if (/已保留座位|Finished successfully|notification sent|已到達訂單|已到付款/i.test(line)) classes.push("ok");
    else if (/\] State: /.test(line)) classes.push("state");
    if (/（重複 ×\d+）$/.test(line)) classes.push("rep");
    return classes.join(" ");
  }
  function logLine(text, cls = "") {
    const div = document.createElement("div");
    div.className = `log ${cls}`.trim();
    div.textContent = text;
    return div;
  }
  function renderLogs(lines) {
    const key = JSON.stringify(lines);
    if (key === lastLogsKey) return;
    lastLogsKey = key;
    const box = $("log-box");
    const follow = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    box.replaceChildren(...(lines.length ? lines.map((line) => logLine(String(line), logClass(String(line)))) : [logLine("還沒有紀錄。", "muted")]));
    if (follow) box.scrollTop = box.scrollHeight;
  }
  function saleTarget() {
    if (!$("sale_time_enabled").checked) return null;
    return parseSaleAt(`${$("sale_time_date").value} ${$("sale_time_time").value}`);
  }
  function currentStep() {
    if (!snap) return -1;
    if (snap.status === "success") return 5;
    if (!isRunning()) return -1;
    const sale = saleTarget();
    if (snap.phase === "starting") return 0;
    if (snap.phase === "ticket_showtime" && sale && sale > Date.now()) return 0;
    return STEP_OF[snap.phase] ?? -1;
  }
  function renderStepper() {
    const step = currentStep();
    const stepper = $("stepper");
    stepper.classList.toggle("finished", snap?.status === "success");
    for (const li of stepper.children) {
      const index = Number(li.dataset.step);
      li.classList.toggle("done", step > index);
      li.classList.toggle("now", step === index);
    }
  }
  function renderCountdown() {
    const sale = saleTarget();
    const el = $("countdown");
    const now = Date.now();
    if (sale && sale > now) { el.hidden = false; el.textContent = `距開賣 ${formatSpan(sale - now)}`; }
    else if (sale && isRunning() && now - sale < 6 * 3600 * 1000) { el.hidden = false; el.textContent = `已開賣 ${formatSpan(now - sale)}`; }
    else el.hidden = true;
  }
  function render() {
    const job = currentJob();
    const running = isRunning();
    const open = chromeOpen();
    const port = job?.debug_port ?? $("attach_debug_port").value;

    // 標題列
    $("task-name").textContent = job?.name || (jobId === "default" ? "主要任務" : "任務");
    document.title = `${alertFor ? "【注意】" : ""}${job?.name || "威秀搶票"} · 威秀搶票`;
    $("btn-rename").hidden = jobId === "default";
    $("chrome-chip").textContent = `Chrome ${port}`;
    $("chrome-chip").classList.toggle("on", open);
    $("chrome-chip").title = open ? "Chrome 已開啟" : "Chrome 還沒開啟";

    const blocked = isBlocked(snap);
    const status = snap?.status || "idle";
    $("status-dot").className = `status-dot ${running ? (status === "stopping" ? "stopping" : "running") : blocked ? "blocked" : status}`;
    $("status-text").textContent = blocked ? "被威秀擋下" : STATUS_LABEL[status] || status;
    let phase;
    if (running) phase = PHASE_LABEL[snap.phase] || "執行中";
    else if (status === "success") phase = "座位已保留，請到 Chrome 登入並付款";
    else if (blocked) phase = `原因：${snap.blocked_reason}。手動處理後再重新開始`;
    else if (status === "error") phase = "流程結束但沒有搶到，看紀錄了解原因";
    else if (status === "stopped") phase = "已停止，可以重新開始";
    else phase = open ? "設定好後按「開始接手」" : "先開啟 Chrome 並登入威秀";
    $("phase-text").textContent = phase;
    const logs = Array.isArray(snap?.logs) ? snap.logs : [];
    const last = logs.length ? String(logs[logs.length - 1]) : "";
    $("last-log").textContent = last; $("last-log").title = last;
    renderStepper(); renderCountdown();

    // 主按鈕
    const primary = $("btn-primary");
    if (running) {
      primary.textContent = status === "stopping" ? "停止中…" : "停止";
      primary.className = "btn danger";
      primary.disabled = status === "stopping" || busy || !connected;
    } else if (status === "success" && open) {
      primary.textContent = "到 Chrome 付款";
      primary.className = "btn primary";
      primary.disabled = !connected;
    } else if (!open) {
      primary.textContent = "開啟 Chrome";
      primary.className = "btn primary";
      primary.disabled = busy || !connected;
    } else {
      primary.textContent = "開始接手";
      primary.className = "btn primary";
      primary.disabled = busy || !connected || !settingsReady;
    }
    $("btn-jump").disabled = !open || !connected;
    $("btn-reset").hidden = running || !["success", "error", "stopped"].includes(status);
    $("btn-reset").disabled = busy || !connected;

    // Chrome 提示
    $("chrome-callout").classList.toggle("ready", open);
    $("chrome-callout-title").textContent = open ? `Chrome 已開啟（${port}）` : `Chrome 還沒開啟（${port}）`;
    $("chrome-callout-text").textContent = open
      ? "在 Chrome 登入威秀、打開要搶的電影場次頁，再按「抓場次」。"
      : "按「開啟 Chrome」，在新視窗登入威秀並打開要搶的電影場次頁。";
    $("btn-launch").disabled = busy || running || !connected;

    // 表單鎖定
    const locked = running || busy || !connected || !settingsReady;
    $("settings").disabled = locked;
    $("settings-advanced").disabled = locked;
    $("settings-speed").disabled = locked;
    $("attach_debug_port").disabled = locked || jobId !== "default";
    $("btn-fetch-showtimes").disabled = locked || !open;
    $("legacy-block").hidden = jobId !== "default";
    $("danger-zone").hidden = jobId === "default";
    $("btn-delete-job").disabled = running || busy;
    const hasCase = Boolean($("saved_case").value);
    $("saved_case").disabled = locked;
    $("btn-case-apply").disabled = locked || !hasCase;
    $("btn-case-apply-start").disabled = locked || !hasCase;
    $("btn-case-delete").disabled = busy || !hasCase;
    $("btn-case-save").disabled = busy || !settingsReady;
    $("btn-new-job").disabled = busy;

    // 執行資訊
    const started = snap?.started_at ? new Date(snap.started_at * 1000) : null;
    $("run-meta").textContent = snap?.run_id ? `執行編號 ${snap.run_id.slice(0, 8)}${started ? ` · ${pad(started.getHours())}:${pad(started.getMinutes())} 開始` : ""}` : "";
  }
  async function pollStatus() {
    const job = jobId;
    try {
      const data = await api("/api/status", "GET", undefined, job);
      if (job !== jobId) return;
      snap = data; connected = true;
      $("offline").hidden = true;
      renderLogs(Array.isArray(data.logs) ? data.logs : []);
      renderDiscordPill(data);
    } catch (error) {
      if (job !== jobId) return;
      connected = false;
      $("offline").hidden = false;
      $("offline").textContent = `控制台連線中斷（${error.message}），正在重新連線…`;
    }
    render();
  }

  // ---------- Discord ----------
  let discordSnapshot = {};
  function renderDiscordPill(data) {
    discordSnapshot = data;
    const enabled = data.discord_enabled !== false, configured = Boolean(data.discord_configured);
    $("discord-dot").className = `dot ${enabled && configured ? "on" : "off"}`;
    $("discord-pill-text").textContent = !configured ? "Discord 未設定" : enabled ? `Discord 通知開啟${data.discord_mention_configured ? " · 會 @ 你" : ""}` : "Discord 通知關閉";
  }
  async function openDiscord() {
    const s = discordSnapshot;
    $("discord-status").textContent = `${s.discord_configured ? "Webhook 已設定" : "還沒設定 Webhook"} · ${s.discord_enabled === false ? "通知已關閉" : "通知已開啟"}`;
    $("discord-preferences-status").textContent = "";
    try {
      const data = await api("/api/notifications/discord/preferences");
      $("discord_enabled").checked = data.enabled !== false;
      $("discord_mention_user_id").value = data.mention_user_id || "";
    } catch (error) { $("discord-preferences-status").textContent = `讀不到設定：${error.message}`; }
    $("dlg-discord").showModal();
  }
  async function saveDiscordPreferences() {
    const enabled = $("discord_enabled").checked;
    await api("/api/notifications/discord/preferences", "POST", {enabled, mention_user_id: $("discord_mention_user_id").value.trim()});
    $("discord-preferences-status").textContent = "已儲存";
    await pollStatus();
  }
  async function saveWebhook() {
    const result = await api("/api/notifications/discord", "POST", {webhook_url: $("discord_webhook_url").value.trim()});
    $("discord_webhook_url").value = "";
    $("discord-preferences-status").textContent = result.test_sent ? "已儲存並送出測試通知" : "已儲存";
    await pollStatus();
  }

  // ---------- 初始化 ----------
  function buildControls() {
    const seg = $("ticket-count-seg");
    for (let n = 1; n <= 6; n += 1) {
      const button = document.createElement("button");
      button.type = "button"; button.textContent = String(n); button.dataset.value = String(n);
      button.setAttribute("role", "radio"); button.setAttribute("aria-label", `${n} 張`);
      button.addEventListener("click", () => { setTicketCount(String(n)); scheduleSave(); });
      seg.append(button);
    }
    setTicketCount(ticketCount);
    for (const button of $("seat-seg").children) {
      button.setAttribute("role", "radio");
      button.addEventListener("click", () => { $("seat_preference").value = button.dataset.seat; syncSeatSeg(); scheduleSave(); });
    }
    // 先夾住範圍再存檔：這個 listener 比 bind() 裡的存檔 listener 先註冊。
    for (const key of TIMING_KEYS) $(key).addEventListener("change", () => { clampTiming($(key)); syncSpeedSummary(); });
    $("btn-timing-reset").addEventListener("click", () => {
      for (const key of TIMING_KEYS) $(key).value = "";
      syncSpeedSummary(); scheduleSave(); toast("速度設定已全部恢復預設");
    });
    syncSpeedSummary();
    const today = new Date();
    $("sale_time_date").value = `${today.getFullYear()}-${pad(today.getMonth() + 1)}-${pad(today.getDate())}`;
    syncSaleFields();
  }
  function bind() {
    for (const key of FORM_KEYS) {
      const el = $(key);
      el.addEventListener("input", scheduleSave);
      el.addEventListener("change", scheduleSave);
    }
    $("sale_time_enabled").addEventListener("change", () => { syncSaleFields(); render(); });
    $("sale_time_date").addEventListener("change", render);
    $("sale_time_time").addEventListener("change", render);
    for (const key of ["attach_debug_port", "attach_page_url_substring"]) {
      $(key).addEventListener("change", () => { setRememberedShowtime(""); $("showtime-hint").textContent = "Chrome 設定改了，請重新抓場次。"; });
    }
    $("showtime").addEventListener("change", scheduleSave);
    $("saved_case").addEventListener("change", () => { renderCaseDetail(); render(); });

    $("btn-primary").addEventListener("click", () => act(async () => {
      if (isRunning()) await stop();
      else if (snap?.status === "success" && chromeOpen()) await jumpTo();
      else if (!chromeOpen()) await launchChrome();
      else await start();
    }));
    $("btn-launch").addEventListener("click", () => act(launchChrome));
    $("btn-reset").addEventListener("click", () => act(resetRun));
    $("btn-jump").addEventListener("click", () => jumpTo());
    $("btn-fetch-showtimes").addEventListener("click", () => act(fetchShowtimes));
    $("btn-case-save").addEventListener("click", () => act(saveCase));
    $("btn-case-apply").addEventListener("click", () => act(async () => { const item = await applyCase(); toast(`已套用：${item.name}`); }));
    $("btn-case-apply-start").addEventListener("click", () => act(async () => { await applyCase(); await start(); }));
    $("btn-case-delete").addEventListener("click", () => act(async () => {
      const item = cases.find((entry) => entry.id === $("saved_case").value);
      if (!item || !(await ask(item.name, {title: "刪除這個已存案件？", ok: "刪除", danger: true}))) return;
      await api(`/api/cases/${encodeURIComponent(item.id)}`, "DELETE");
      cases = cases.filter((entry) => entry.id !== item.id);
      renderCases();
      toast("已刪除案件");
    }));
    $("btn-run").addEventListener("click", () => act(() => start("run", false)));
    $("btn-watch").addEventListener("click", () => act(() => start("watch", false)));
    $("btn-new-job").addEventListener("click", () => act(newJob));
    $("btn-rename").addEventListener("click", () => act(renameJob));
    $("btn-delete-job").addEventListener("click", () => act(deleteJob));

    $("alert-jump").addEventListener("click", () => { if (alertFor) jumpTo(alertFor.id); });
    $("alert-close").addEventListener("click", clearAlert);
    $("dlg-ask-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); $("dlg-ask").close("ok"); }
    });

    let important = false;
    try { important = localStorage.getItem("vieshow.logImportant") === "1"; } catch { /* 無法使用 localStorage */ }
    $("log-important").checked = important;
    $("log-box").classList.toggle("important", important);
    $("log-important").addEventListener("change", () => {
      const on = $("log-important").checked;
      $("log-box").classList.toggle("important", on);
      try { localStorage.setItem("vieshow.logImportant", on ? "1" : "0"); } catch { /* 忽略 */ }
    });
    $("btn-copy-log").addEventListener("click", async () => {
      const text = (snap?.logs || []).join("\n");
      try { await navigator.clipboard.writeText(text); toast("已複製執行紀錄"); }
      catch { toast("無法複製，請手動選取紀錄", true); }
    });

    $("btn-open-discord").addEventListener("click", openDiscord);
    $("btn-discord-preferences").addEventListener("click", () => saveDiscordPreferences().catch((error) => { $("discord-preferences-status").textContent = error.message; }));
    $("btn-discord-webhook").addEventListener("click", () => saveWebhook().catch((error) => { $("discord-preferences-status").textContent = error.message; }));

    window.addEventListener("beforeunload", (event) => { if (dirty || savePromise) { event.preventDefault(); event.returnValue = ""; } });
    window.addEventListener("pageshow", (event) => { if (event.persisted) location.reload(); });
  }
  async function loop(fn, ms) { try { await fn(); } finally { setTimeout(() => loop(fn, ms), ms); } }

  buildControls();
  bind();
  render();
  loadCases();
  loadSettings();
  loop(pollStatus, 1000);
  loop(pollJobs, 2500);
  setInterval(() => {
    renderCountdown(); renderStepper();
    for (const job of jobs) { const el = jobEls.get(job.id); if (el) el.state.textContent = jobStateText(job); }
  }, 1000);
})();
