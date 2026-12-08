"use strict";
// 秀泰在派遣板裡的設定畫面（畫面本體在同資料夾的 dispatch_panel.html）。
// 派遣板只負責載入這個檔、把畫面放進設定頁；欄位、儲存、抓場次、開始時送什麼，都在這裡。
// 設定存在這個瀏覽器（沿用原本秀泰控制台的儲存格式）。host 是派遣板給的工具箱，見 cinema_app/static/console.js。
(() => {
  const script = document.currentScript;
  const TEMPLATE = new URL("dispatch_panel.html", script.src);
  const API_ROOT = new URL("..", script.src).pathname.replace(/\/$/, "");   // "/s"

  window.CinemaPanels.define(script, (host) => {
    const $ = (id) => document.getElementById(id);
    const TICKET_TYPES = {full: "全票", student: "學生票", child: "兒童票", senior: "敬老票", love: "愛心票"};
    const SHOWTIME_HINT = "先登入並停在目標場次頁再按「抓場次」。開始前會重新核對，不會改搶其他場。";
    const FIELDS = ["page_url_substring", "event_name", "seat_selection_mode", "seat_anchor", "skip_concessions", "sale_time", "ticket_fallback_index", "seat_url_fallback"];
    const TIMING = {
      presale_far_retry_seconds: 1, presale_near_retry_seconds: 0.2, presale_rush_retry_seconds: 0.05,
      seat_release_retry_seconds: 0.2, seat_stale_refresh_seconds: 1, event_restore_retry_seconds: 2,
      ticket_status_scan_seconds: 0.2, ticket_next_retry_seconds: 30, concessions_next_retry_seconds: 45,
      cdp_recovery_delay_seconds: 1,
    };
    const DEFAULTS = {page_url_substring: "showtimes.com.tw/ticketing", event_name: "ShowTimes Takeover",
      seat_selection_mode: "center_auto", seat_anchor: "", skip_concessions: true, sale_time: "", ticket_fallback_index: "0", seat_url_fallback: false};
    const formKey = (id) => `showtimes_job_${id}_form_v1`;
    const timingKey = (id) => `showtimes_job_${id}_timing_seconds_v1`;

    let jobId = "default";
    let ready = false;          // 這個任務的設定已經載入，可以存檔
    let ticketCount = "2";
    let cases = [];             // 已存場次（所有秀泰任務共用，存在伺服器）
    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

    // 秀泰自己的 API：主要任務在根路徑，其他任務在 /jobs/<id> 底下；任務清單類的路徑共用。
    function api(path, method, body) {
      const shared = path.startsWith("/api/jobs") || jobId === "default";
      return host.send(new URL(shared ? `${API_ROOT}${path}` : `${API_ROOT}/jobs/${encodeURIComponent(jobId)}${path}`, location.origin), method, body);
    }

    // ---------- 表單 ----------
    function setTicketCount(value) {
      ticketCount = value;
      for (const button of $("s-ticket-count-seg").children) button.setAttribute("aria-checked", String(button.dataset.value === value));
    }
    function setTicketTypes(value = "full") {
      const select = $("s_ticket_type");
      select.replaceChildren(...Object.entries(TICKET_TYPES).map(([key, label]) => new Option(label, key)));
      select.value = Object.hasOwn(TICKET_TYPES, value) ? value : "full";
    }
    // 場次選單：option.value 是網站的場次編號，dataset.value 是場次文字。
    function selectedShowtime() {
      const option = $("s_showtime").selectedOptions[0];
      const value = option?.dataset.value || "";
      const optionId = option && !["", "saved"].includes(option.value) ? option.value : "";
      return {value, optionId, text: option && option.value ? (option.dataset.label || option.textContent) : ""};
    }
    function showtimeOption(label, id, value) {
      const option = new Option(label, id);
      option.dataset.value = value;
      option.dataset.label = label;
      return option;
    }
    function setRememberedShowtime(value, optionId = "saved", text = "") {
      const options = [new Option("請先抓 Chrome 裡的場次", "")];
      if (value) {
        const option = showtimeOption(`${text || value}（已記住，開始前會重新核對）`, optionId, value);
        option.dataset.label = text || value;
        options.push(option);
      }
      $("s_showtime").replaceChildren(...options);
      $("s_showtime").value = value ? optionId : "";
    }
    function readSettings() {
      const values = {};
      for (const key of FIELDS) { const el = $(`s_${key}`); values[key] = el.type === "checkbox" ? el.checked : el.value; }
      values.ticket_count = ticketCount;
      values.ticket_type = $("s_ticket_type").value;
      const show = selectedShowtime();
      values.showtime = show.optionId && show.value ? {option_id: show.optionId, value: show.value, text: show.text} : null;
      return values;
    }
    function readTiming() {
      return Object.fromEntries(Object.entries(TIMING).map(([key, fallback]) => {
        const value = Number($(`s_${key}`).value);
        return [key, Number.isFinite(value) && value >= 0.05 ? Math.min(600, value) : fallback];
      }));
    }
    function applySettings(id) {
      fillForm({...DEFAULTS, ...host.store.read(formKey(id))}, host.store.read(timingKey(id)));
    }
    function fillForm(saved, timing) {
      for (const key of FIELDS) {
        const el = $(`s_${key}`);
        if (el.type === "checkbox") el.checked = DEFAULTS[key] === false ? saved[key] === true : saved[key] !== false;
        else if (el.tagName === "SELECT") el.value = Array.from(el.options).some((o) => o.value === saved[key]) ? saved[key] : DEFAULTS[key];
        else el.value = String(saved[key] ?? "");
      }
      setTicketCount(/^[1-6]$/.test(String(saved.ticket_count)) ? String(saved.ticket_count) : "2");
      setTicketTypes(String(saved.ticket_type || "full"));
      const show = saved.showtime;
      if (show && show.option_id && show.value) setRememberedShowtime(String(show.value), String(show.option_id), String(show.text || show.value));
      else setRememberedShowtime("");
      for (const [key, fallback] of Object.entries(TIMING)) {
        const value = Number(timing[key]);
        $(`s_${key}`).value = Number.isFinite(value) && value > 0 ? value : fallback;
      }
      syncAnchorField();
    }
    function syncAnchorField() { $("s-anchor-field").hidden = $("s_seat_selection_mode").value !== "center_anchor"; }

    // ---------- 儲存 ----------
    function save() {
      if (!ready) return;
      host.store.write(formKey(jobId), readSettings());
      host.store.write(timingKey(jobId), readTiming());
      host.saveState("已自動儲存（這個瀏覽器）");
    }
    function scheduleSave() {
      if (!ready) return;
      save();
      host.render();      // 卡片上的「要搶什麼」是從這裡存的設定讀的
    }

    // ---------- 動作 ----------
    // forStart：開始前的核對；場次變了就要求重新選，不自動換場。
    async function fetchShowtimes(forStart = false) {
      const previous = selectedShowtime();
      const data = await api("/api/takeover/showtimes", "POST",
        {debug_port: host.job()?.debug_port, page_url_substring: $("s_page_url_substring").value.trim()});
      const items = Array.isArray(data.showtimes) ? data.showtimes : [];
      const options = [new Option(items.length ? "請選擇場次" : "尚未找到場次，請確認所在頁面", "")];
      for (const [index, item] of items.entries()) {
        const label = String(item.text || item.value || `場次 ${index + 1}`);
        options.push(showtimeOption(item.unavailable ? `${label}（售完／未開放）` : label,
          String(item.optionId ?? item.option_id ?? index), String(item.value || item.text || "")));
        options[options.length - 1].dataset.label = label;
      }
      const select = $("s_showtime");
      select.replaceChildren(...options);
      const fresh = options.slice(1);
      const match = fresh.find((option) => option.value === previous.optionId && option.dataset.value === previous.value);
      if (match) select.value = match.value;
      else if (fresh.length && (!forStart || (!previous.value && fresh.length === 1))) select.selectedIndex = 1;
      $("s-showtime-hint").textContent = items.length ? `抓到 ${items.length} 個場次。開始前會再核對一次。` : "這一頁沒有場次。請在 Chrome 停在目標場次頁再抓一次。";
      if (forStart && !items.length) throw new Error("目前頁面找不到場次，請確認 Chrome 停在目標場次頁。");
      if (forStart && !select.value) throw new Error("目前頁面的場次已變更，請先重新選擇要搶的時間。");
      scheduleSave();
    }
    function startPayload() {
      const values = readSettings();
      const show = selectedShowtime();
      return {
        debug_port: host.job()?.debug_port,
        page_url_substring: values.page_url_substring.trim(), event_name: values.event_name.trim(),
        selected_showtime_option_id: show.optionId, selected_showtime_value: show.value, showtime_keyword: show.value,
        ticket_count: Number(ticketCount || 2), ticket_type: values.ticket_type,
        ticket_fallback_index: Number(values.ticket_fallback_index) || 0,
        seat_selection_mode: values.seat_selection_mode, seat_anchor: values.seat_anchor.trim(),
        seat_url_fallback: values.seat_url_fallback === true,
        skip_concessions: values.skip_concessions, sale_time: values.sale_time.trim(),
        ...readTiming(),
      };
    }
    async function start() {
      if ($("s_seat_selection_mode").value === "center_anchor"
          && !/^(?:\d+\s*排\s*\d+\s*號?|\d+\s*[-－–—]\s*\d+)$/.test($("s_seat_anchor").value.trim())) {
        $("s_seat_anchor").focus();
        throw new Error("指定中央座位請填完整排數與座號，例如 4排8號 或 4-8。");
      }
      if (!(await host.beforeStart())) return;
      // 開始前重新核對場次，避免沿用上一個活動的舊時間。
      await fetchShowtimes(true);
      save();
      await host.bot("start", "POST", startPayload());
      await host.started("已開始接手");
    }
    // ---------- 已存場次 ----------
    function renderCases(selectId = "") {
      const select = $("s_saved_case");
      select.replaceChildren(new Option(cases.length ? "選擇已存場次…" : "尚無已存場次", ""));
      for (const item of cases) select.append(new Option(String(item.name || item.id), String(item.id)));
      if (selectId) select.value = selectId;
      renderCaseDetail();
      host.render();
    }
    async function loadCases() {
      try { const data = await host.send(new URL(`${API_ROOT}/api/cases`, location.origin), "GET"); cases = Array.isArray(data.cases) ? data.cases : []; renderCases(); }
      catch (error) { host.toast(`讀不到已存場次：${error.message}`, true); }
    }
    const pickedCase = () => cases.find((entry) => entry.id === $("s_saved_case").value);
    function renderCaseDetail() {
      const item = pickedCase();
      $("s-case-detail").textContent = item
        ? `套用後 Chrome 會前往${item.movie_title ? `「${item.movie_title}」` : "這個場次"}的場次頁，並選好 ${item.showtime?.text || item.showtime?.value || "存下的時間"}。`
        : "";
    }
    async function saveCase() {
      const values = readSettings();
      const show = selectedShowtime();
      if (!show.value) throw new Error("請先抓場次並選好要搶的時間，再存成場次。");
      const settings = {...values};
      delete settings.showtime;
      const data = await api("/api/cases", "POST", {
        tickets: `${ticketCount} 張${TICKET_TYPES[values.ticket_type] || ""}`,
        debug_port: host.job()?.debug_port, page_url_substring: values.page_url_substring.trim(),
        showtime: {option_id: show.optionId, value: show.value, text: show.text},
        settings, timing: readTiming(),
      });
      cases = [data.case, ...cases.filter((item) => item.id !== data.case.id)];
      renderCases(data.case.id);
      host.toast(`已存成場次：${data.case.name}`);
    }
    async function applyCase() {
      const item = pickedCase();
      if (!item) throw new Error("請先選一個已存場次。");
      const show = item.showtime || {};
      fillForm({...DEFAULTS, ...readSettings(), ...(item.settings || {}),
        showtime: show.option_id && show.value ? show : null}, {...readTiming(), ...(item.timing || {})});
      scheduleSave();
      if (!host.chromeOpen()) await host.launchChrome();
      await api("/api/navigate", "POST", {url: item.page_url, debug_port: host.job()?.debug_port,
        page_url_substring: $("s_page_url_substring").value.trim()});
      $("s-showtime-hint").textContent = "已前往已存場次的場次頁，正在抓場次…";
      await wait(2000);
      await fetchShowtimes(true);
      if (show.value && selectedShowtime().value !== show.value) {
        throw new Error(`這一頁找不到存下的場次 ${show.text || show.value}，請手動選擇場次。`);
      }
      return item;
    }
    async function deleteCase() {
      const item = pickedCase();
      if (!item || !(await host.ask(item.name, {title: "刪除這個已存場次？", ok: "刪除", danger: true}))) return;
      await host.send(new URL(`${API_ROOT}/api/cases/${encodeURIComponent(item.id)}`, location.origin), "DELETE");
      cases = cases.filter((entry) => entry.id !== item.id);
      renderCases();
      host.toast("已刪除場次");
    }

    async function clearReservations() {
      const result = await api(`/api/jobs/${encodeURIComponent(jobId)}/clear-reservations`, "POST");
      host.toast(result.message || "已清除舊的座位避讓。");
      await host.refresh();
    }

    // ---------- 建立畫面 ----------
    function build() {
      const seg = $("s-ticket-count-seg");
      for (let n = 1; n <= 6; n += 1) {
        const button = document.createElement("button");
        button.type = "button"; button.textContent = String(n); button.dataset.value = String(n);
        button.setAttribute("role", "radio"); button.setAttribute("aria-label", `${n} 張`);
        button.addEventListener("click", () => { setTicketCount(String(n)); scheduleSave(); });
        seg.append(button);
      }
      setTicketCount(ticketCount);
      setTicketTypes();
      $("s-showtime-hint").textContent = SHOWTIME_HINT;
      for (const id of ["s_showtime", "s_ticket_type", ...FIELDS.map((key) => `s_${key}`), ...Object.keys(TIMING).map((key) => `s_${key}`)]) {
        $(id).addEventListener("input", scheduleSave);
        $(id).addEventListener("change", scheduleSave);
      }
      $("s_sale_time").addEventListener("change", host.render);
      $("s_seat_selection_mode").addEventListener("change", syncAnchorField);
      $("btn-s-timing-reset").addEventListener("click", () => {
        for (const [key, value] of Object.entries(TIMING)) $(`s_${key}`).value = value;
        scheduleSave(); host.toast("重試秒數已恢復預設");
      });
      $("btn-s-fetch-showtimes").addEventListener("click", () => host.act(() => fetchShowtimes()));
      $("btn-s-clear-reservations").addEventListener("click", () => host.act(clearReservations));
      $("s_saved_case").addEventListener("change", () => { renderCaseDetail(); host.render(); });
      $("btn-s-case-save").addEventListener("click", () => host.act(saveCase));
      $("btn-s-case-apply").addEventListener("click", () => host.act(async () => { const item = await applyCase(); host.toast(`已套用：${item.name}`); }));
      $("btn-s-case-apply-start").addEventListener("click", () => host.act(async () => { await applyCase(); await start(); }));
      $("btn-s-case-delete").addEventListener("click", () => host.act(deleteCase));
      loadCases();
    }

    return {
      async mount({main, advanced}) {
        const response = await fetch(TEMPLATE);
        if (!response.ok) throw new Error(`讀不到秀泰的設定畫面（${response.status}）`);
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        main.append(...page.querySelector('[data-slot="main"]').children);
        advanced.append(...page.querySelector('[data-slot="advanced"]').children);
        build();
      },
      load(id) {
        ready = false;
        jobId = id;
        $("s-showtime-hint").textContent = SHOWTIME_HINT;
        applySettings(id);
        host.saveState("修改會自動儲存（這個瀏覽器）");
        ready = true;
      },
      flush: save,
      leave: save,
      start,
      forget(id) {      // 任務收回後，別把它的表單再存回去
        if (id === jobId) ready = false;
        host.store.remove(formKey(id)); host.store.remove(timingKey(id));
      },
      saleTarget: () => host.parseTime($("s_sale_time").value),
      // 卡片上的「要搶什麼」：秀泰的設定存在這個瀏覽器，伺服器不知道，所以由這裡提供。
      summary(job) {
        const saved = host.store.read(formKey(job.id));
        const show = saved.showtime?.text || saved.showtime?.value, count = saved.ticket_count, type = TICKET_TYPES[saved.ticket_type];
        return [show || "目前頁面", count ? `${count} 張${type || ""}` : ""].filter(Boolean).join(" · ");
      },
      update(state) {
        for (const id of ["s-settings", "s-settings-speed", "s-settings-advanced"]) $(id).disabled = state.locked;
        $("btn-s-fetch-showtimes").disabled = state.locked || !state.open;
        $("btn-s-clear-reservations").disabled = state.busy || !state.connected;
        const hasCase = Boolean($("s_saved_case").value);
        $("s_saved_case").disabled = state.locked;
        $("btn-s-case-apply").disabled = state.locked || !hasCase;
        $("btn-s-case-apply-start").disabled = state.locked || !hasCase;
        $("btn-s-case-delete").disabled = state.busy || !hasCase;
        $("btn-s-case-save").disabled = state.busy;
        const reserved = Number(state.job?.extras?.reservation_count) || 0;
        $("s-reservation-note").textContent = reserved ? `這個任務目前有 ${reserved} 席本機避讓紀錄。` : "同場多開時，任務之間會互相避開已保留的座位。";
      },
    };
  });
})();
