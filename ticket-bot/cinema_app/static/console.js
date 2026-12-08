"use strict";
// 影城搶票派遣板：每家影城一隻 BOT，共用這個控制台。
// 任務以 uid 區分：「<BOT 代號>:<任務 id>」，例如 v:default。
// 派遣板、標題列、開始／停止／重置都只認 BOT 的共同合約（/api/bots/…，見 src/ticket_bot/contract.py），
// 影城的名稱、狀態文字、進度條都由 BOT 自己提供，這裡不寫死任何一家。
// 設定面板有兩種：schema 是照 BOT 提供的欄位畫出來的通用畫面，新接的影城用它就不必寫前端；
// custom 是 BOT 自己寫的畫面，檔案在它自己的資料夾，這裡只負責載入（見「設定面板」）。
(() => {
  const $ = (id) => document.getElementById(id);

  // ---------- BOT 清單（伺服器隨頁面送來） ----------
  const metaNode = $("bots-meta");
  if (!metaNode) {
    // 這一頁是更新前啟動的程式送來的，新舊對不上：請使用者把舊的關掉再開。
    const box = document.createElement("div");
    box.className = "stale";
    box.textContent = "影城搶票已經更新，但背景還是舊的程式在跑。請關掉所有派遣板視窗（從命令列啟動的話，也關掉那個視窗），等幾秒後再開一次。有 bot 正在搶票的話，請等它結束再關。";
    document.body.replaceChildren(box);
    return;
  }
  const BOTS = JSON.parse(metaNode.textContent || "[]");
  const BOT = Object.fromEntries(BOTS.map((meta) => [meta.key, meta]));
  const site = (p) => BOT[p]?.label || p;
  const texts = (p) => BOT[p]?.texts || {};
  const can = (p, capability) => Boolean(BOT[p]?.capabilities?.includes(capability));

  // ---------- 對照表 ----------
  const STATUS_LABEL = {idle: "待命", starting: "啟動中", running: "執行中", stopping: "停止中", error: "沒有搶到", stopped: "已停止"};

  // ---------- 狀態 ----------
  // 畫面：board 是派遣板（所有 bot 的總覽），detail 是單一 bot 的設定與紀錄。
  const platformOf = (uid) => uid.slice(0, uid.indexOf(":"));
  const idOf = (uid) => uid.slice(uid.indexOf(":") + 1);
  const urlJob = () => {
    const uid = new URLSearchParams(location.search).get("job") || "";
    return uid.includes(":") && BOT[platformOf(uid)] && idOf(uid) ? uid : "";
  };
  let jobUid = urlJob() || `${BOTS[0]?.key || "v"}:default`;
  let view = urlJob() ? "detail" : "board";
  let lastBoardKey = "";
  const cardEls = new Map();
  let jobs = [];
  let snap = null;
  let connected = false;
  let busy = false;
  let settingsReady = false;
  let lastLogsKey = "";
  let lastJobsKey = "";
  let alertFor = null;
  let discord = {enabled: true, mention_user_id: "", configured: {}};
  const seenStatus = new Map();
  const acknowledged = new Set();
  const jobEls = new Map();

  const platform = () => platformOf(jobUid);
  const isSchema = () => BOT[platform()]?.panel === "schema";
  const isDefault = (uid = jobUid) => idOf(uid) === "default";
  const draftKey = (uid) => `cinema.draft.${uid}`;
  let schemaFor = null;    // 通用面板目前畫的是哪一隻 BOT 的欄位
  let stepperFor = null;   // 進度條目前畫的是哪一隻 BOT 的步驟

  // ---------- 工具 ----------
  async function send(url, method = "GET", body, timeout = 20000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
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
  // hub：派遣板自己的 API。bot：對某個任務做合約裡的動作（開 Chrome 要等它開好，給久一點）。
  const hub = (path, method, body, timeout) => send(new URL(path, location.origin), method, body, timeout);
  const jobPath = (uid) => `/api/bots/${encodeURIComponent(platformOf(uid))}/jobs/${encodeURIComponent(idOf(uid))}`;
  const bot = (action, method = "POST", body, uid = jobUid) =>
    hub(`${jobPath(uid)}${action ? `/${action}` : ""}`, method, body, action === "browser" ? 45000 : undefined);
  const store = {
    read(key) { try { return JSON.parse(localStorage.getItem(key) || "{}") || {}; } catch { return {}; } },
    write(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* 無法使用 localStorage */ } },
    remove(key) { try { localStorage.removeItem(key); } catch { /* 忽略 */ } },
  };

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
    busy = true; render(); renderBoard();
    try { await work(); } catch (error) { toast(error.message, true); } finally { busy = false; render(); renderBoard(); }
  }
  // 頁面自己畫的確認框：App 內建瀏覽器的 confirm()/prompt() 不會顯示。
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
  function pickCinema() {
    return new Promise((resolve) => {
      const dialog = $("dlg-new");
      dialog.returnValue = "";
      dialog.addEventListener("close", () => resolve(BOT[dialog.returnValue] ? dialog.returnValue : null), {once: true});
      dialog.showModal();
    });
  }
  const pad = (n) => String(n).padStart(2, "0");
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  function formatSpan(ms) {
    const total = Math.max(0, Math.floor(ms / 1000));
    const d = Math.floor(total / 86400), h = Math.floor((total % 86400) / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
    return d ? `${d} 天 ${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(h)}:${pad(m)}:${pad(s)}`;
  }
  function parseSaleAt(text) {
    const match = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?/.exec(String(text || ""));
    return match ? new Date(+match[1], +match[2] - 1, +match[3], +match[4], +match[5], +(match[6] || 0)).getTime() : null;
  }
  const currentJob = () => jobs.find((job) => job.uid === jobUid);
  const isRunning = () => Boolean(snap && (snap.running || snap.status === "stopping"));
  const chromeOpen = () => Boolean(currentJob()?.browser_open);
  const isBlocked = (s) => Boolean(s && s.status === "error" && s.blocked_reason);
  const statusLabel = (status, p) => status === "success" ? texts(p).done : STATUS_LABEL[status] || status || "待命";

  // ---------- 設定面板 ----------
  // 每隻 BOT 的設定畫面是一個 panel 物件。schema 面板內建在這個檔（見下一段）；
  // custom 面板由 BOT 自己的資料夾提供：派遣板載入它的 panel_script，
  // script 呼叫 CinemaPanels.define(document.currentScript, (host) => panel)。
  //
  // panel 的方法（load、start、update 一定要有，其餘用得到才寫）：
  //   mount({main, advanced})  把畫面放進兩個容器（搶票設定、進階設定），只呼叫一次
  //   load(jobId)              切到這個任務，把它的設定帶進畫面
  //   start()                  按下「開始接手」：自己驗證 → host.beforeStart() → host.bot("start", …) → host.started()
  //   update(state)            每次重畫時呼叫，用來鎖定欄位；state = {job, snap, running, busy, connected, open, ready, locked, isDefault}
  //   flush()                  離開這個任務前，把還沒存的設定存好
  //   dirty()                  有沒有還沒存好的設定（關視窗前提醒用）
  //   saleTarget()             開賣時間（毫秒）或 null，倒數用
  //   summary(job)             卡片上的「要搶什麼」；不寫就用 BOT 任務摘要裡的 summary
  //   launchOptions()          開 Chrome 時要帶的選項
  //   afterReset(result)       重置完成後
  //   forget(jobId)            任務收回後，清掉它留在瀏覽器的資料
  //   hide()、leave()          切到別的任務時、關閉頁面時
  // host 是派遣板給 panel 的工具箱，內容見 hostFor()。
  const NO_PANEL = {load() {}, update() {}, start() { throw new Error("設定畫面還在載入，請稍等一下再試。"); }};
  const PANELS = {};
  const ADVANCED_ROOT = {};
  const pendingPanels = {};
  const panelOf = (p = platform()) => PANELS[p] || NO_PANEL;
  window.CinemaPanels = {define(script, factory) { pendingPanels[script?.dataset.bot] = factory; }};
  function hostFor(key) {
    const mine = () => platform() === key;
    return {
      meta: BOT[key], send, store, toast, ask, act, parseTime: parseSaleAt,
      jobId: () => (mine() ? idOf(jobUid) : ""),
      job: () => (mine() ? currentJob() : undefined),
      bot: (action, method, body) => bot(action, method, body),      // 對目前這個任務做合約裡的動作
      chromeOpen, running: isRunning, launchChrome: () => launchChrome(),
      refresh: pollJobs,
      render: () => { renderJobs(); renderBoard(); render(); },
      saveState: (text) => { if (mine()) $("save-state").textContent = text; },
      beforeStart, started,
    };
  }
  function panelRoot(parent, key) {
    const root = document.createElement("div");
    root.dataset.bot = key; root.hidden = true;
    parent.append(root);
    return root;
  }
  function loadScript(meta) {
    return new Promise((resolve, reject) => {
      const el = document.createElement("script");
      el.src = meta.panel_script; el.dataset.bot = meta.key;
      el.onload = () => (pendingPanels[meta.key] ? resolve(pendingPanels[meta.key]) : reject(new Error("設定畫面的程式沒有註冊")));
      el.onerror = () => reject(new Error("設定畫面的程式載入失敗"));
      document.head.append(el);
    });
  }
  async function loadPanels() {
    await Promise.all(BOTS.map(async (meta) => {
      if (meta.panel === "schema") { PANELS[meta.key] = schemaPanel; return; }
      const main = panelRoot($("panel-host"), meta.key), advanced = panelRoot($("panel-advanced"), meta.key);
      ADVANCED_ROOT[meta.key] = advanced;
      try {
        const panel = (await loadScript(meta))(hostFor(meta.key));
        await panel.mount({main, advanced});
        PANELS[meta.key] = panel;
      } catch (error) {
        // 某一家的設定畫面壞掉只影響那一家，其他影城照常。
        const message = `${meta.label}的設定畫面沒有載入（${error.message}）。請重新整理頁面再試。`;
        main.replaceChildren(Object.assign(document.createElement("p"), {className: "hint", textContent: message}));
        advanced.replaceChildren();
        PANELS[meta.key] = {load() {}, update() {}, start() { throw new Error(message); }};
      }
    }));
  }
  function showPanel() {
    const p = platform(), schema = isSchema();
    for (const el of document.querySelectorAll("#panel-host > [data-bot], #panel-advanced > [data-bot]")) el.hidden = el.dataset.bot !== p;
    $("panel-schema").hidden = !schema;
    $("panel-schema-advanced").hidden = !schema;
  }
  async function flush() {
    try { await panelOf().flush?.(); } catch { /* 儲存失敗也允許離開，錯誤已顯示 */ }
  }
  async function loadSettings() {
    settingsReady = false;
    const uid = jobUid;
    document.body.dataset.platform = platform();
    showPanel();
    try { await panelOf().load(idOf(uid)); }
    catch (error) { if (uid === jobUid) $("save-state").textContent = `讀不到設定：${error.message}`; }
    if (uid === jobUid) { settingsReady = true; render(); }
  }

  // ---------- 通用面板：照 BOT 的 fields 畫表單 ----------
  const schemaFields = () => BOT[platform()]?.fields || [];
  const fieldEl = (key) => $(`f_${key}`);
  function buildSchema() {
    if (schemaFor === platform()) return;
    schemaFor = platform();
    const root = $("settings-schema");
    root.replaceChildren();
    for (const field of schemaFields()) {
      if (field.group) root.append(Object.assign(document.createElement("div"), {className: "sub-h", textContent: field.group}));
      const wrap = document.createElement("div");
      wrap.className = "field";
      const input = document.createElement(field.type === "select" ? "select" : "input");
      input.id = `f_${field.key}`;
      if (field.type === "select") input.append(...field.options.map((option) => new Option(option.label, option.value)));
      else {
        input.type = field.type;
        input.autocomplete = "off";
        for (const name of ["min", "max", "step", "placeholder"]) if (field[name] !== undefined) input[name] = String(field[name]);
        if (field.maxlength) input.maxLength = field.maxlength;
      }
      const label = document.createElement("label");
      if (field.type === "checkbox") {
        label.className = "switch";
        label.append(input, Object.assign(document.createElement("span"), {className: "track"}), field.label);
        wrap.append(label);
      } else {
        label.htmlFor = input.id; label.textContent = field.label;
        wrap.append(label, input);
        if (field.type === "text") {   // 「讀取頁面」之後可以放建議值
          const list = document.createElement("datalist");
          list.id = `f_${field.key}_options`;
          input.setAttribute("list", list.id);
          wrap.append(list);
        }
      }
      if (field.hint) wrap.append(Object.assign(document.createElement("p"), {className: "hint", textContent: field.hint}));
      for (const type of ["input", "change"]) input.addEventListener(type, () => { syncSchema(); saveDraft(); });
      root.append(wrap);
    }
    $("schema-actions").replaceChildren(...(BOT[platform()]?.actions || []).map((action) => {
      const button = Object.assign(document.createElement("button"), {type: "button", className: "btn ghost sm", textContent: action.label});
      button.addEventListener("click", () => act(() => runAction(action)));
      return button;
    }));
    $("inspect-block").hidden = !can(platform(), "inspect");
    $("btn-inspect").textContent = texts(platform()).inspect_label || "讀取頁面";
  }
  function readSchema() {
    return Object.fromEntries(schemaFields().map((field) => {
      const el = fieldEl(field.key);
      return [field.key, field.type === "checkbox" ? el.checked : el.value];
    }));
  }
  const fieldShown = (field, values) => Object.entries(field.show_if || {}).every(([key, value]) => String(values[key]) === String(value));
  function syncSchema() {
    const values = readSchema();
    for (const field of schemaFields()) fieldEl(field.key).closest(".field").hidden = !fieldShown(field, values);
  }
  function applySchema(values) {
    for (const field of schemaFields()) {
      if (!Object.hasOwn(values, field.key)) continue;
      if (field.type === "checkbox") fieldEl(field.key).checked = values[field.key] === true;
      else fieldEl(field.key).value = String(values[field.key] ?? "");
    }
    syncSchema();
  }
  function saveDraft() {
    if (!settingsReady) return;
    store.write(draftKey(jobUid), readSchema());
    $("save-state").textContent = "已記在這個瀏覽器；按「開始接手」時存進 bot";
  }
  function clearInspect() {
    $("inspect-summary").textContent = ""; $("inspect-hint").textContent = "";
    $("inspect-choices").replaceChildren();
  }
  async function loadSchema(uid) {
    buildSchema();
    clearInspect();
    $("save-state").textContent = "讀取設定中…";
    try {
      const data = await bot("settings", "GET", undefined, uid);
      if (uid !== jobUid) return;
      const draft = store.read(draftKey(uid));
      // 草稿可能是好幾天前留下的：過期的開賣時間不沿用。
      for (const field of schemaFields()) {
        if (field.type === "datetime-local" && draft[field.key] && (parseSaleAt(draft[field.key]) || 0) < Date.now()) delete draft[field.key];
      }
      applySchema({...(data.settings || {}), ...draft});
      $("save-state").textContent = "按「開始接手」時會存進 bot";
    } catch (error) {
      $("save-state").textContent = `讀不到設定：${error.message}`;
    }
  }
  async function inspectPage() {
    const result = await bot("inspect");
    $("inspect-summary").textContent = result.summary || "";
    $("inspect-hint").textContent = result.choices_hint || "";
    applySchema(result.values || {});
    for (const [key, options] of Object.entries(result.options || {})) {
      const list = $(`f_${key}_options`);
      if (list) list.replaceChildren(...options.map((value) => new Option(String(value), String(value))));
    }
    $("inspect-choices").replaceChildren(...(result.choices || []).map((choice) => {
      const button = Object.assign(document.createElement("button"), {type: "button", className: "btn ghost sm", textContent: choice.label});
      button.addEventListener("click", () => { applySchema(choice.values || {}); saveDraft(); toast(`已帶入：${choice.label}`); });
      return button;
    }));
    saveDraft();
  }
  async function runAction(action) {
    if (action.confirm && !(await ask(action.confirm, {title: `${action.label}？`, ok: action.label, danger: true}))) return;
    const result = await bot(`actions/${encodeURIComponent(action.key)}`);
    toast(result.message || "已完成");
    await Promise.all([pollStatus(), pollJobs()]);
  }
  async function startSchema() {
    const values = readSchema();
    for (const field of schemaFields()) {
      if (field.required && fieldShown(field, values) && !String(values[field.key]).trim()) {
        fieldEl(field.key).focus();
        throw new Error(`請先填「${field.label}」。`);
      }
    }
    if (!(await beforeStart())) return;
    await bot("start", "POST", {settings: values});
    store.remove(draftKey(jobUid));   // 設定已經存進 bot
    await started("已開始接手");
  }
  const schemaPanel = {
    load: () => loadSchema(jobUid),
    start: startSchema,
    saleTarget: () => parseSaleAt(currentJob()?.sale_at),
    forget: (id) => store.remove(draftKey(`${platform()}:${id}`)),
    update(state) {
      $("settings-schema").disabled = state.locked;
      $("btn-inspect").disabled = state.locked || !state.open;
      for (const button of $("schema-actions").children) button.disabled = state.busy || state.running || !state.connected;
      $("schema-note").textContent = state.snap?.note || "";
    },
  };

  // ---------- 動作 ----------
  function askNotificationPermission() {
    try { if ("Notification" in window && Notification.permission === "default") Notification.requestPermission(); } catch { /* 不支援 */ }
  }
  async function confirmRestart() {
    if (snap?.status !== "success") return true;
    return ask(texts(platform()).restart_warning, {title: "確定要重新開始？", ok: "重新開始", danger: true});
  }
  // 開始前的共同步驟：已經搶到的任務先確認，再要通知權限。
  async function beforeStart() {
    if (!(await confirmRestart())) return false;
    askNotificationPermission();
    return true;
  }
  async function started(message) {
    acknowledged.delete(jobUid);
    toast(message);
    await pollStatus();
  }
  async function start() { return panelOf().start(); }
  async function stop(uid = jobUid) {
    await bot("stop", "POST", undefined, uid);
    toast("已要求停止");
    await Promise.all([pollStatus(), pollJobs()]);
  }
  async function resetRun() {
    const t = texts(platform());
    if (snap?.status === "success" && !(await ask(t.reset_confirm, {
      title: t.reset_confirm_title || `${t.reset_label}？`, ok: t.reset_confirm_ok || t.reset_label, danger: Boolean(t.reset_danger),
    }))) return;
    const uid = jobUid;
    const result = await bot("reset", "POST", {return_to_showtimes: true}, uid);
    if (alertFor?.uid === uid) clearAlert();
    acknowledged.delete(uid);
    seenStatus.set(uid, "idle");
    lastLogsKey = "";
    toast(result.message || "已重置");
    await Promise.all([pollStatus(), pollJobs()]);
    if (uid === jobUid) await panelOf().afterReset?.(result);
  }
  async function launchChrome(uid = jobUid) {
    const options = uid === jobUid ? (panelOf().launchOptions?.() || {}) : {};
    const result = await bot("browser", "POST", options, uid);
    toast(result.message || `Chrome 已開啟，請登入${site(platformOf(uid))}並打開場次頁。`);
    await pollJobs();
  }
  async function jumpTo(uid = jobUid) {
    try {
      const result = await bot("focus", "POST", {}, uid);
      toast(`${result.message || "已切換到 Chrome"}${result.title ? `（${result.title}）` : ""}`);
    } catch (error) { toast(error.message, true); }
  }
  async function switchJob(uid, {save = true} = {}) {
    if (uid === jobUid) return;
    if (save) await flush();
    try { panelOf().hide?.(); } catch { /* 忽略 */ }
    jobUid = uid;
    if (view === "detail") history.replaceState(null, "", `/?job=${encodeURIComponent(uid)}`);
    snap = null; lastLogsKey = "";
    $("log-box").replaceChildren(logLine("讀取中…", "muted"));
    renderJobs(); render();
    await Promise.all([loadSettings(), pollStatus()]);
  }
  // 派出 bot：選影城 → 建立一隻使用獨立 Chrome 的 bot → 進它的設定頁。
  async function dispatch(p) {
    p = p || await pickCinema();
    if (!p) return;
    await flush();
    const job = await hub(`/api/bots/${encodeURIComponent(p)}/jobs`, "POST", {name: ""});
    await pollJobs();
    await openDetail(job.uid);
    toast(`已派出${site(p)} bot「${job.name}」（Chrome ${job.debug_port}）。開啟 Chrome 登入、選好場次就能開始。`);
  }

  // ---------- 畫面切換 ----------
  function setView(next) {
    view = next;
    document.body.dataset.view = next;
    render(); renderBoard();
  }
  async function openDetail(uid, {push = true} = {}) {
    if (push) history.pushState(null, "", `/?job=${encodeURIComponent(uid)}`);
    setView("detail");
    await switchJob(uid);
    renderJobs();
  }
  async function openBoard({push = true} = {}) {
    await flush();
    if (push) history.pushState(null, "", "/");
    setView("board");
  }
  async function renameJob() {
    const job = currentJob();
    if (!job?.renamable) return;
    const name = await ask("輸入新的 bot 名稱。", {title: "bot 改名", ok: "儲存", input: job.name});
    if (name === null || !name.trim()) return;
    await bot("", "PATCH", {name: name.trim()});
    await pollJobs();
  }
  async function deleteJob() {
    const job = currentJob();
    if (!job?.removable) return;
    const note = texts(platform()).delete_note || "只會從清單移除這隻 bot。";
    if (!(await ask(note, {title: `收回 bot「${job.name}」？`, ok: "收回", danger: true}))) return;
    await bot("", "DELETE");
    try { panelOf().forget?.(job.id); } catch { /* 忽略 */ }   // 清掉它留在瀏覽器的設定，也別再存回去
    settingsReady = false;
    await switchJob(`${platform()}:default`);
    await pollJobs();
    await openBoard();
    toast(`已收回「${job.name}」`);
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
    const good = kind === "ok", t = texts(job.platform), name = `${site(job.platform)}・${job.name}`;
    // 已保留座位的提醒最重要，別讓後來的「被擋下」蓋掉它。
    if (!good && alertFor?.kind === "ok" && !$("alert").hidden) {
      toast(`${name}：${t.blocked}（${job.blocked_reason}）`, true);
      renderJobs(); return;
    }
    alertFor = {uid: job.uid, kind};
    $("alert").className = `alert${good ? "" : " bad"}`;
    $("alert-title").textContent = good ? `${name}：${t.alert_title}` : `${name}：${t.blocked}，已停止`;
    $("alert-text").textContent = good ? t.alert_text
      : `原因：${job.blocked_reason}。請到 Chrome 手動處理（驗證、等一下再試），再重新開始。`;
    $("alert").hidden = false;
    if (good) beep();
    try {
      if ("Notification" in window && Notification.permission === "granted") {
        new Notification(`${site(job.platform)}：${good ? t.alert_title : `${t.blocked}，已停止`}`, {body: job.name, requireInteraction: good});
      }
    } catch { /* 系統通知失敗不影響 */ }
    renderJobs(); render();
  }
  function clearAlert() {
    if (alertFor) acknowledged.add(alertFor.uid);
    alertFor = null;
    $("alert").hidden = true;
    renderJobs(); renderBoard(); render();
  }

  // ---------- 任務清單 ----------
  const JUMP_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M9 2.5h4.5V7M13.5 2.5 7.5 8.5M12 9.5V13a.5.5 0 0 1-.5.5h-8A.5.5 0 0 1 3 13V5a.5.5 0 0 1 .5-.5H7" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  function dotClass(job) {
    if (job.running) return job.status === "stopping" ? "stopping" : "running";
    if (job.status === "error" && job.blocked_reason) return "blocked";
    return job.status || "idle";
  }
  // 要搶什麼：BOT 會在任務摘要裡給；設定只存在瀏覽器的 BOT，由它的面板補。
  function jobSummary(job) {
    try { const own = PANELS[job.platform]?.summary?.(job); if (own) return own; } catch { /* 用 BOT 給的 */ }
    return job.summary || "還沒設定要搶的場次";
  }
  function jobStateText(job, now = Date.now()) {
    const saleAt = parseSaleAt(job.sale_at);
    if (job.running) {
      if (saleAt && saleAt > now && job.step === 0) return `等開賣 ${formatSpan(saleAt - now)}`;
      return job.phase_label || "執行中";
    }
    if (job.status === "success") return `${texts(job.platform).done}！`;
    if (job.status === "error" && job.blocked_reason) return texts(job.platform).blocked;
    const label = statusLabel(job.status, job.platform);
    return job.browser_open ? label : `${label} · Chrome 未開`;
  }
  // ---------- 收合：把沒在用的 bot 收起來（只記在這個瀏覽器）----------
  const FOLD_KEY = "cinema.foldedBots";
  const foldedOpen = new Set();   // 哪幾家的「已收合」清單目前是打開的
  let folded = new Set(Object.keys(store.read(FOLD_KEY)));
  // 執行中、已搶到的 bot 一律顯示，不會被收起來藏住。
  const isFolded = (job) => folded.has(job.uid) && !job.running && job.status !== "success";
  function setFolded(uids, on) {
    for (const uid of uids) { if (on) folded.add(uid); else folded.delete(uid); }
    store.write(FOLD_KEY, Object.fromEntries([...folded].map((uid) => [uid, 1])));
    renderJobs(); renderBoard();
  }
  const unused = (job) => !job.running && job.status !== "success" && !job.browser_open;

  function renderJobs() {
    const list = $("task-list");
    const shown = jobs.filter((job) => !isFolded(job) || job.uid === jobUid);
    const hidden = jobs.length - shown.length;
    const key = JSON.stringify([shown.map((job) => job.uid), hidden]);
    if (key !== lastJobsKey) {
      jobEls.clear();
      const items = shown.map((job) => {
        const li = document.createElement("li");
        li.className = "task";
        const main = document.createElement("button");
        main.type = "button"; main.className = "task-main";
        const dot = document.createElement("span"); dot.className = "status-dot";
        const name = document.createElement("span"); name.className = "task-name";
        const tag = document.createElement("span"); tag.className = `tag ${job.platform}`; tag.textContent = site(job.platform);
        const text = document.createElement("span"); text.className = "text";
        name.append(tag, text);
        const sub = document.createElement("span"); sub.className = "task-sub";
        const state = document.createElement("span"); state.className = "task-state";
        main.append(dot, name, sub, state);
        main.addEventListener("click", () => switchJob(job.uid));
        const jump = document.createElement("button");
        jump.type = "button"; jump.className = "task-jump"; jump.innerHTML = JUMP_ICON;
        jump.addEventListener("click", () => jumpTo(job.uid));
        li.append(main, jump);
        jobEls.set(job.uid, {li, main, dot, text, sub, state, jump});
        return li;
      });
      if (hidden) items.push(Object.assign(document.createElement("li"), {className: "muted pad sm", textContent: `另有 ${hidden} 隻已收合（在派遣板展開）`}));
      list.replaceChildren(...(items.length ? items : [Object.assign(document.createElement("li"), {className: "muted pad", textContent: "還沒有 bot"})]));
      lastJobsKey = key;
    }
    for (const job of jobs) {
      const el = jobEls.get(job.uid);
      if (!el) continue;
      el.li.classList.toggle("active", job.uid === jobUid);
      el.li.classList.toggle("alerting", job.status === "success" && !acknowledged.has(job.uid));
      if (job.uid === jobUid) el.main.setAttribute("aria-current", "true"); else el.main.removeAttribute("aria-current");
      el.dot.className = `status-dot ${dotClass(job)}`;
      el.text.textContent = job.name || job.id;
      el.sub.textContent = jobSummary(job);
      el.state.textContent = jobStateText(job);
      el.state.classList.toggle("live", Boolean(job.running));
      el.jump.disabled = !job.browser_open;
      const label = job.browser_open ? `跳到「${job.name}」的 Chrome（${job.debug_port}）` : `「${job.name}」的 Chrome 還沒開（${job.debug_port}）`;
      el.jump.title = label; el.jump.setAttribute("aria-label", label);
    }
  }

  // ---------- 派遣板 ----------
  function cardAction(job) {
    if (job.running) return job.status === "stopping" ? {label: "停止中…", cls: "danger", off: true} : {label: "停止", cls: "danger", run: () => stop(job.uid)};
    if (job.status === "success" && job.browser_open) {
      return {label: texts(job.platform).done_action, cls: "primary", run: () => jumpTo(job.uid)};
    }
    if (!job.browser_open) return {label: "開啟 Chrome", cls: "", run: () => launchChrome(job.uid)};
    // 設定只存在表單裡的 BOT 不能從卡片直接開始，帶你進它的設定頁。
    if (!can(job.platform, "quick_start")) return {label: "設定並開始", cls: "primary", run: () => openDetail(job.uid)};
    return {label: "開始", cls: "primary", run: async () => {
      // 用這隻 bot 存好的設定直接開始；需要你補資料時帶你進它的設定頁。
      await switchJob(job.uid);
      try { await start(); } catch (error) { await openDetail(job.uid); throw error; }
    }};
  }
  function buildCard(job) {
    const card = document.createElement("article");
    card.className = "bot-card"; card.tabIndex = 0;
    card.setAttribute("role", "button");
    const top = document.createElement("div"); top.className = "bot-top";
    const dot = document.createElement("span"); dot.className = "status-dot";
    const name = document.createElement("strong"); name.className = "bot-name";
    const chip = document.createElement("span"); chip.className = "chip";
    top.append(dot, name, chip);
    const target = document.createElement("div"); target.className = "bot-target";
    const state = document.createElement("div"); state.className = "bot-state";
    const log = document.createElement("div"); log.className = "bot-log";
    const actions = document.createElement("div"); actions.className = "bot-actions";
    const main = document.createElement("button"); main.type = "button";
    const jump = document.createElement("button"); jump.type = "button"; jump.className = "btn ghost sm"; jump.textContent = "跳到 Chrome";
    const more = document.createElement("button"); more.type = "button"; more.className = "btn ghost sm"; more.textContent = "設定";
    const fold = document.createElement("button"); fold.type = "button"; fold.className = "btn ghost sm"; fold.textContent = "收合";
    fold.title = "先把這隻 bot 收起來，要用時再展開";
    fold.addEventListener("click", (event) => { event.stopPropagation(); setFolded([job.uid], true); });
    actions.append(main, jump, more, fold);
    card.append(top, target, state, log, actions);
    const current = () => jobs.find((item) => item.uid === job.uid) || job;
    main.addEventListener("click", (event) => { event.stopPropagation(); const action = cardAction(current()); if (action.run) act(action.run); });
    jump.addEventListener("click", (event) => { event.stopPropagation(); jumpTo(job.uid); });
    card.addEventListener("click", () => openDetail(job.uid));
    card.addEventListener("keydown", (event) => { if (event.target === card && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); openDetail(job.uid); } });
    cardEls.set(job.uid, {card, dot, name, chip, target, state, log, main, jump, fold});
    return card;
  }
  function buildFoldedRow(job) {
    const row = document.createElement("div"); row.className = "folded-row";
    const open = document.createElement("button"); open.type = "button"; open.className = "folded-name";
    open.textContent = job.name || job.id; open.title = "開啟設定與紀錄";
    open.addEventListener("click", () => openDetail(job.uid));
    const chip = document.createElement("span"); chip.className = `chip${job.browser_open ? " on" : ""}`; chip.textContent = `Chrome ${job.debug_port}`;
    const show = document.createElement("button"); show.type = "button"; show.className = "btn ghost sm"; show.textContent = "展開";
    show.addEventListener("click", () => setFolded([job.uid], false));
    row.append(open, chip, show);
    return row;
  }
  function renderBoard() {
    const running = jobs.filter((job) => job.running).length;
    const done = jobs.filter((job) => job.status === "success").length;
    const idle = jobs.length - running - done;
    $("board-totals").textContent = jobs.length
      ? [`${running} 隻執行中`, done ? `${done} 隻已搶到` : "", `${idle} 隻待命`].filter(Boolean).join(" · ") : "";
    if (view === "board") document.title = `${alertFor ? "【注意】" : running ? `(${running}) ` : ""}影城搶票 · 派遣板`;
    const key = JSON.stringify(jobs.map((job) => [job.uid, isFolded(job), isFolded(job) ? [job.name, job.browser_open] : 0]));
    if (key !== lastBoardKey) {
      cardEls.clear();
      const groups = BOTS.map((meta) => meta.key).map((p) => {
        const section = document.createElement("section"); section.className = "board-group";
        const head = document.createElement("div"); head.className = "group-head";
        const tag = document.createElement("span"); tag.className = `tag ${p}`; tag.textContent = site(p);
        const title = document.createElement("h2"); title.textContent = `${site(p)}影城`;
        const count = document.createElement("span"); count.className = "muted sm"; count.dataset.count = p;
        const add = document.createElement("button"); add.type = "button"; add.className = "btn ghost sm"; add.textContent = `＋ 派出${site(p)} bot`;
        add.addEventListener("click", () => act(() => dispatch(p)));
        const mine = jobs.filter((job) => job.platform === p);
        const away = mine.filter(isFolded);
        const foldAll = document.createElement("button"); foldAll.type = "button"; foldAll.className = "btn ghost sm fold-all"; foldAll.textContent = "收合沒在用的";
        foldAll.title = "把沒在執行、Chrome 也沒開的 bot 收起來";
        foldAll.dataset.foldAll = p;
        foldAll.addEventListener("click", () => setFolded(jobs.filter((job) => job.platform === p && unused(job)).map((job) => job.uid), true));
        head.append(tag, title, count, foldAll, add);
        const grid = document.createElement("div"); grid.className = "bot-grid";
        grid.append(...mine.filter((job) => !isFolded(job)).map(buildCard));
        section.append(head, grid);
        if (away.length) {
          const box = document.createElement("details"); box.className = "folded";
          box.open = foldedOpen.has(p);
          box.addEventListener("toggle", () => { if (box.open) foldedOpen.add(p); else foldedOpen.delete(p); });
          const summary = document.createElement("summary"); summary.textContent = `已收合 ${away.length} 隻`;
          const all = document.createElement("button"); all.type = "button"; all.className = "btn ghost sm"; all.textContent = "全部展開";
          all.addEventListener("click", () => setFolded(away.map((job) => job.uid), false));
          const rows = document.createElement("div"); rows.className = "folded-rows";
          rows.append(...away.map(buildFoldedRow), all);
          box.append(summary, rows);
          section.append(box);
        }
        return section;
      });
      $("board-groups").replaceChildren(...groups);
      lastBoardKey = key;
    }
    for (const p of BOTS.map((meta) => meta.key)) {
      const mine = jobs.filter((job) => job.platform === p);
      const el = document.querySelector(`[data-count="${p}"]`);
      if (el) el.textContent = `${mine.filter((job) => job.running).length} 隻執行中 · 共 ${mine.length} 隻`;
      const foldAll = document.querySelector(`[data-fold-all="${p}"]`);
      if (foldAll) foldAll.hidden = !mine.some((job) => unused(job) && !isFolded(job));
    }
    for (const job of jobs) {
      const el = cardEls.get(job.uid);
      if (!el) continue;
      el.card.className = `bot-card ${dotClass(job)}${job.status === "success" && !acknowledged.has(job.uid) ? " alerting" : ""}`;
      el.card.setAttribute("aria-label", `${site(job.platform)} bot ${job.name}，開啟設定與紀錄`);
      el.dot.className = `status-dot ${dotClass(job)}`;
      el.name.textContent = job.name || job.id;
      el.chip.textContent = `Chrome ${job.debug_port}`;
      el.chip.classList.toggle("on", Boolean(job.browser_open));
      el.target.textContent = jobSummary(job);
      el.state.textContent = jobStateText(job);
      el.state.classList.toggle("live", Boolean(job.running));
      el.log.textContent = job.last_log || "還沒有紀錄"; el.log.title = job.last_log || "";
      const action = cardAction(job);
      el.main.textContent = action.label;
      el.main.className = `btn sm ${action.cls}`.trim();
      el.main.disabled = Boolean(action.off) || busy;
      el.jump.disabled = !job.browser_open;
      el.fold.hidden = Boolean(job.running) || job.status === "success";
    }
  }
  async function pollJobs() {
    try {
      const data = await hub("/api/jobs");
      jobs = Array.isArray(data.jobs) ? data.jobs : [];
      $("bot-warning").hidden = !data.warning;
      $("bot-warning").textContent = data.warning || "";
      if (jobs.length && !jobs.some((job) => job.uid === jobUid)) { await switchJob(jobs[0].uid, {save: false}); return; }
      for (const job of jobs) {
        const previous = seenStatus.get(job.uid);
        const blocked = job.status === "error" && job.blocked_reason;
        if (previous !== undefined && previous !== job.status) {
          if (job.status === "success") { acknowledged.delete(job.uid); raiseAlert(job, "ok"); }
          else if (blocked) raiseAlert(job, "bad");
        }
        seenStatus.set(job.uid, job.status);
      }
      renderJobs(); renderBoard(); render();
    } catch { /* 連線狀態由 pollStatus 顯示 */ }
  }

  // ---------- 目前任務 ----------
  function logClass(line) {
    const classes = [];
    if (/\[error\]|error|failed|失敗|錯誤|阻擋|擋下|stalled|timed out|無法/i.test(line)) classes.push("err");
    else if (/已保留座位|Finished successfully|notification sent|已到達訂單|已到付款|confirmOrder|確認訂單頁|付款畫面已核對/i.test(line)) classes.push("ok");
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
    try { return panelOf().saleTarget?.() ?? null; } catch { return null; }
  }
  // 進度條：有哪些步驟、現在走到第幾格都由 BOT 說。
  function renderStepper() {
    const stepper = $("stepper"), steps = BOT[platform()]?.steps || [];
    if (stepperFor !== platform()) {
      stepperFor = platform();
      stepper.replaceChildren(...steps.map((label, index) => {
        const li = document.createElement("li");
        li.dataset.step = String(index); li.textContent = label;
        return li;
      }));
      stepper.hidden = !steps.length;
    }
    const step = Number.isInteger(snap?.step) ? snap.step : -1;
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
    const p = platform(), label = site(p), t = texts(p);
    const running = isRunning();
    const open = chromeOpen();
    const port = job?.debug_port ?? "";

    // 標題列
    $("task-name").textContent = job?.name || (isDefault() ? "主要 bot" : "bot");
    $("task-tag").textContent = label;
    $("task-tag").className = `tag ${p}`;
    if (view === "detail") document.title = `${alertFor ? "【注意】" : ""}${label}・${job?.name || "bot"} · 影城搶票`;
    $("btn-rename").hidden = !job?.renamable;
    $("chrome-chip").textContent = `Chrome ${port}`;
    $("chrome-chip").classList.toggle("on", open);
    $("chrome-chip").title = open ? "Chrome 已開啟" : "Chrome 還沒開啟";

    const blocked = isBlocked(snap);
    const status = snap?.status || "idle";
    $("status-dot").className = `status-dot ${running ? (status === "stopping" ? "stopping" : "running") : blocked ? "blocked" : status}`;
    $("status-text").textContent = blocked ? t.blocked : statusLabel(status, p);
    let phase;
    if (running) phase = snap.phase_label || t.running_hint || "執行中";
    else if (status === "success") phase = t.success_hint;
    else if (blocked) phase = `原因：${snap.blocked_reason}。手動處理後再重新開始`;
    else if (status === "error") phase = "流程結束但沒有搶到，看紀錄了解原因";
    else if (status === "stopped") phase = "已停止，可以重新開始";
    else phase = open ? "設定好後按「開始接手」" : `先開啟 Chrome 並登入${label}`;
    $("phase-text").textContent = phase;
    $("status-detail").textContent = snap?.detail || "";
    $("status-detail").hidden = !snap?.detail;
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
      primary.textContent = t.done_action;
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
    $("btn-reset").hidden = running || !can(p, "reset") || !["success", "error", "stopped"].includes(status);
    $("btn-reset").textContent = t.reset_label || "重置";
    $("btn-reset").title = t.reset_title || "";
    $("btn-reset").disabled = busy || !connected;

    // Chrome 提示
    $("chrome-callout").classList.toggle("ready", open);
    $("chrome-callout-title").textContent = open ? `Chrome 已開啟（${port}）` : `Chrome 還沒開啟（${port}）`;
    $("chrome-callout-text").textContent = (open ? t.chrome_open_hint : t.chrome_closed_hint) || "";
    $("btn-launch").disabled = busy || running || !connected;

    // 設定面板：欄位怎麼鎖由各家的面板自己決定
    const locked = running || busy || !connected || !settingsReady;
    try {
      panelOf().update({job, snap, running, busy, connected, open, ready: settingsReady, locked, isDefault: isDefault()});
    } catch (error) { console.error(error); }
    $("danger-zone").hidden = !job?.removable;
    $("delete-note").textContent = t.delete_note || "";
    $("btn-delete-job").disabled = running || busy;
    const hasAdvanced = isSchema() ? $("schema-actions").children.length > 0 : Boolean(ADVANCED_ROOT[p]?.children.length);
    $("advanced-empty").hidden = hasAdvanced || Boolean(job?.removable);
    $("btn-new-job").disabled = busy;

    // 執行資訊
    const started = snap?.started_at ? new Date(snap.started_at * 1000) : null;
    $("run-meta").textContent = snap?.run_id ? `執行編號 ${snap.run_id.slice(0, 8)}${started ? ` · ${pad(started.getHours())}:${pad(started.getMinutes())} 開始` : ""}` : "";
  }
  async function pollStatus() {
    const uid = jobUid;
    try {
      const data = await bot("status", "GET", undefined, uid);
      if (uid !== jobUid) return;
      snap = data; connected = true;
      $("offline").hidden = true;
      renderLogs(Array.isArray(data.logs) ? data.logs : []);
    } catch (error) {
      if (uid !== jobUid) return;
      connected = false;
      $("offline").hidden = false;
      $("offline").textContent = `控制台連線中斷（${error.message}），顯示的是最後狀態，不代表任務已停止。正在重新連線…`;
    }
    render();
  }
  async function checkLegacy() {
    try {
      const data = await hub("/api/health");
      const names = Array.isArray(data.legacy_consoles) ? data.legacy_consoles : [];
      $("legacy-warning").hidden = !names.length;
      $("legacy-warning").textContent = `${names.join("、")}自己的控制台還開著。請把它關掉，避免兩邊同時操作同一個 Chrome。`;
    } catch { /* 連線狀態由 pollStatus 顯示 */ }
  }

  // ---------- Discord（所有 BOT 共用） ----------
  function discordCoverage() {
    const configured = discord.configured || {};
    const on = BOTS.filter((meta) => configured[meta.key]).map((meta) => meta.label);
    return {on, all: BOTS.length > 0 && on.length === BOTS.length, none: !on.length};
  }
  function renderDiscordPill() {
    const {on, all, none} = discordCoverage();
    const enabled = discord.enabled !== false;
    const text = none ? "Discord 未設定"
      : !enabled ? "Discord 通知關閉"
      : all ? `Discord 通知開啟${discord.mention_user_id ? " · 會 @ 你" : ""}`
      : `Discord 只有${on.join("、")}已設定`;
    for (const el of document.querySelectorAll("[data-discord-dot]")) el.className = `dot ${enabled && all ? "on" : "off"}`;
    for (const el of document.querySelectorAll("[data-discord-text]")) el.textContent = text;
  }
  function discordStatusText() {
    const {on, all, none} = discordCoverage();
    const hook = all ? "Webhook 已設定" : none ? "還沒設定 Webhook" : `只有${on.join("、")}設定了 Webhook，在下方存一次就會所有影城共用`;
    return `${hook} · ${discord.enabled === false ? "通知已關閉" : "通知已開啟"}`;
  }
  async function pollDiscord() {
    try { discord = await hub("/api/discord"); renderDiscordPill(); } catch { /* 連線狀態由 pollStatus 顯示 */ }
  }
  async function openDiscord() {
    $("discord-preferences-status").textContent = "";
    await pollDiscord();
    $("discord-status").textContent = discordStatusText();
    $("discord_enabled").checked = discord.enabled !== false;
    $("discord_mention_user_id").value = discord.mention_user_id || "";
    $("dlg-discord").showModal();
  }
  async function saveDiscordPreferences() {
    discord = await hub("/api/discord/preferences", "POST",
      {enabled: $("discord_enabled").checked, mention_user_id: $("discord_mention_user_id").value.trim()});
    $("discord-preferences-status").textContent = "已儲存";
    $("discord-status").textContent = discordStatusText();
    renderDiscordPill();
  }
  async function saveWebhook() {
    const result = await hub("/api/discord/webhook", "POST", {webhook_url: $("discord_webhook_url").value.trim()});
    $("discord_webhook_url").value = "";
    discord = {enabled: result.enabled, mention_user_id: result.mention_user_id, configured: result.configured};
    $("discord-preferences-status").textContent = "已儲存並送出測試通知，所有影城共用";
    $("discord-status").textContent = discordStatusText();
    renderDiscordPill();
  }

  // ---------- 初始化 ----------
  function bind() {
    $("btn-primary").addEventListener("click", () => act(async () => {
      if (isRunning()) await stop();
      else if (snap?.status === "success" && chromeOpen()) await jumpTo();
      else if (!chromeOpen()) await launchChrome();
      else await start();
    }));
    $("btn-launch").addEventListener("click", () => act(launchChrome));
    $("btn-reset").addEventListener("click", () => act(resetRun));
    $("btn-jump").addEventListener("click", () => jumpTo());
    $("btn-inspect").addEventListener("click", () => act(inspectPage));
    $("btn-new-job").addEventListener("click", () => act(() => dispatch()));
    $("btn-rename").addEventListener("click", () => act(renameJob));
    $("btn-delete-job").addEventListener("click", () => act(deleteJob));

    $("alert-jump").addEventListener("click", () => { if (alertFor) jumpTo(alertFor.uid); });
    $("alert-close").addEventListener("click", clearAlert);
    $("dlg-ask-input").addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); $("dlg-ask").close("ok"); }
    });

    let important = false;
    try { important = localStorage.getItem("cinema.logImportant") === "1"; } catch { /* 無法使用 localStorage */ }
    $("log-important").checked = important;
    $("log-box").classList.toggle("important", important);
    $("log-important").addEventListener("change", () => {
      const on = $("log-important").checked;
      $("log-box").classList.toggle("important", on);
      try { localStorage.setItem("cinema.logImportant", on ? "1" : "0"); } catch { /* 忽略 */ }
    });
    $("btn-copy-log").addEventListener("click", async () => {
      const text = (snap?.logs || []).join("\n");
      try { await navigator.clipboard.writeText(text); toast("已複製執行紀錄"); }
      catch { toast("無法複製，請手動選取紀錄", true); }
    });

    for (const el of document.querySelectorAll("[data-open-discord]")) el.addEventListener("click", () => openDiscord());
    $("btn-dispatch").addEventListener("click", () => act(() => dispatch()));
    $("btn-back").addEventListener("click", () => openBoard());
    $("btn-back-rail").addEventListener("click", () => openBoard());
    window.addEventListener("popstate", () => {
      const uid = urlJob();
      if (uid) openDetail(uid, {push: false}); else openBoard({push: false});
    });
    $("btn-discord-preferences").addEventListener("click", () => saveDiscordPreferences().catch((error) => { $("discord-preferences-status").textContent = error.message; }));
    $("btn-discord-webhook").addEventListener("click", () => saveWebhook().catch((error) => { $("discord-preferences-status").textContent = error.message; }));

    // 有 bot 在跑時關視窗先提醒；真的關掉也不會中斷，再開一次捷徑就回到派遣板。
    window.addEventListener("beforeunload", (event) => {
      if (Object.values(PANELS).some((panel) => panel.dirty?.()) || jobs.some((job) => job.running)) { event.preventDefault(); event.returnValue = ""; }
    });
    window.addEventListener("pagehide", () => {
      for (const panel of new Set(Object.values(PANELS))) { try { panel.leave?.(); } catch { /* 關閉中，忽略 */ } }
      try { navigator.sendBeacon("/api/bye"); } catch { /* 伺服器會改用逾時判斷 */ }
    });
    window.addEventListener("pageshow", (event) => { if (event.persisted) location.reload(); });
  }
  async function loop(fn, ms) { try { await fn(); } finally { setTimeout(() => loop(fn, ms), ms); } }

  document.body.dataset.view = view;
  bind();
  render();
  loadPanels().then(loadSettings);
  loop(pollStatus, 1000);
  loop(pollJobs, 2500);
  loop(pollDiscord, 10000);
  loop(checkLegacy, 30000);
  setInterval(() => {
    renderCountdown(); renderStepper();
    for (const job of jobs) {
      const text = jobStateText(job);
      const el = jobEls.get(job.uid); if (el) el.state.textContent = text;
      const card = cardEls.get(job.uid); if (card) card.state.textContent = text;
    }
  }, 1000);
})();
