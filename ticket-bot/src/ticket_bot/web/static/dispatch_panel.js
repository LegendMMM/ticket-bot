"use strict";
// 威秀在派遣板裡的設定畫面（畫面本體在同資料夾的 dispatch_panel.html）。
// 派遣板只負責載入這個檔、把畫面放進設定頁；欄位、儲存、抓場次、已存案件、開始時送什麼，都在這裡。
// 設定存在伺服器（威秀自己的 API，掛在 /v）。host 是派遣板給的工具箱，見 cinema_app/static/console.js。
(() => {
  const script = document.currentScript;
  const TEMPLATE = new URL("dispatch_panel.html", script.src);
  const API_ROOT = new URL("..", script.src).pathname.replace(/\/$/, "");   // "/v"

  window.CinemaPanels.define(script, (host) => {
    const $ = (id) => document.getElementById(id);
    const pad = (n) => String(n).padStart(2, "0");
    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    const TICKET_TYPES = {full: "全票", student: "學生票", ishow: "iShow 會員票", senior: "敬老票", love: "愛心票"};
    const SHOWTIME_HINT = "Chrome 停在電影場次頁時按「抓場次」。已在票種或座位頁可以不指定。";
    const KNOBS = host.meta.panel_data?.timing_knobs || [];
    const TIMING_KEYS = KNOBS.map((knob) => `timing_${knob.key}`);
    const SETTING_KEYS = ["attach_debug_port", "attach_page_url_substring", "ticket_count", "ticket_type", "seat_preference", "watch_interval",
      "sale_time_date", "sale_time_time", "sale_time_enabled", "movie_keyword", "theater_code", "theater_keyword", "showtime_keyword", "selected_showtime_value",
      ...TIMING_KEYS];
    const FORM_KEYS = SETTING_KEYS.filter((key) => !["ticket_count", "selected_showtime_value"].includes(key));
    const CASE_KEYS = SETTING_KEYS.filter((key) => key !== "attach_debug_port");
    const SEAT_PRESETS = ["center", "front", "back"];

    let jobId = "default";
    let ready = false;          // 這個任務的設定已經載入，可以存檔
    let dirty = false;
    let saveTimer = null;
    let savePromise = null;
    let ticketCount = "2";
    let showtimeFresh = false;
    let cases = [];

    // 威秀自己的 API：除了任務清單，其餘都用 ?job= 指定任務。
    function api(path, method, body, id = jobId) {
      const url = new URL(`${API_ROOT}${path}`, location.origin);
      if (!path.startsWith("/api/jobs")) url.searchParams.set("job", id);
      return host.send(url, method, body);
    }

    // ---------- 表單 ----------
    function setTicketCount(value) {
      ticketCount = value;
      for (const button of $("ticket-count-seg").children) button.setAttribute("aria-checked", String(button.dataset.value === value));
    }
    function setTicketTypes(value = "full") {
      const select = $("ticket_type");
      select.replaceChildren(...Object.entries(TICKET_TYPES).map(([key, label]) => new Option(label, key)));
      select.value = Object.hasOwn(TICKET_TYPES, value) ? value : "full";
    }
    // 場次選單：option.value 是網站的場次編號（記住的舊場次用 "saved"），dataset.value 是場次文字。
    function selectedShowtime() {
      const option = $("showtime").selectedOptions[0];
      const value = option?.dataset.value || "";
      const real = option && !["", "saved"].includes(option.value);
      const optionId = real && showtimeFresh ? option.value : "";
      return {value, optionId, text: option && option.value ? (option.dataset.label || option.textContent) : ""};
    }
    function showtimeOption(label, id, value) {
      const option = new Option(label, id);
      option.dataset.value = value;
      option.dataset.label = label;
      return option;
    }
    function setRememberedShowtime(value, label = "上次選擇") {
      const options = [new Option("接手目前頁面（不指定）", "")];
      if (value) {
        const option = showtimeOption(`${value}（${label}）`, "saved", value);
        option.dataset.label = value;
        options.push(option);
      }
      $("showtime").replaceChildren(...options);
      $("showtime").value = value ? "saved" : "";
      showtimeFresh = false;
    }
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
        else if (key === "ticket_type") setTicketTypes(String(values[key] || "full"));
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
      if (clamped !== value) { el.value = String(clamped); host.toast(`秒數超出範圍，已調整為 ${clamped} 秒`); }
    }
    function syncSpeedSummary() {
      const custom = TIMING_KEYS.filter((key) => $(key).value.trim() !== "").length;
      $("speed-summary").textContent = custom ? ` · 已自訂 ${custom} 項` : " · 全部預設";
    }
    function syncSeatSeg() {
      // 威秀流程只認 front / back，其他值一律當成中間。
      const raw = $("seat_preference").value.trim().toLowerCase();
      const value = SEAT_PRESETS.includes(raw) ? raw : "center";
      for (const button of $("seat-seg").children) button.setAttribute("aria-checked", String(button.dataset.seat === value));
    }
    function syncSaleFields() {
      const on = $("sale_time_enabled").checked;
      $("sale-fields").hidden = !on;
      $("sale-hint").textContent = on ? "到開賣時間前每 5 秒重整場次頁，時間一到立刻開始。" : "關閉時，按「開始接手」就立刻開始。";
    }

    // ---------- 儲存 ----------
    function scheduleSave() {
      if (!ready) return;
      dirty = true;
      host.saveState("儲存中…");
      clearTimeout(saveTimer);
      saveTimer = setTimeout(() => { saveNow().catch(() => {}); }, 400);
    }
    async function saveNow() {
      clearTimeout(saveTimer);
      if (savePromise) await savePromise.catch(() => {});
      if (!ready || !dirty) return;
      const id = jobId;
      savePromise = (async () => {
        try {
          while (dirty && id === jobId) {
            const values = readSettings();
            dirty = false;
            await api("/api/settings", "PUT", {settings: values}, id);
          }
          host.saveState("已自動儲存");
        } catch (error) {
          dirty = true;
          host.saveState(`沒有儲存：${error.message}`);
          throw error;
        } finally { savePromise = null; }
      })();
      return savePromise;
    }

    // ---------- 已存案件 ----------
    function renderCases(selectId = "") {
      const select = $("saved_case");
      select.replaceChildren(new Option(cases.length ? "選擇已存案件…" : "尚無已存案件", ""));
      for (const item of cases) select.append(new Option(String(item.name || item.id), String(item.id)));
      if (selectId) select.value = selectId;
      renderCaseDetail();
      host.render();
    }
    async function loadCases() {
      try { const data = await api("/api/cases", "GET", undefined, "default"); cases = Array.isArray(data.cases) ? data.cases : []; renderCases(); }
      catch (error) { host.toast(`讀不到已存案件：${error.message}`, true); }
    }
    function caseName() {
      const show = selectedShowtime();
      const sale = $("sale_time_enabled").checked ? `${$("sale_time_date").value} ${$("sale_time_time").value} 開賣` : "立即接手";
      return `${show.value || "目前頁面"} · ${ticketCount} 張${TICKET_TYPES[$("ticket_type").value] || ""} · ${sale}`;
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
      host.toast(`已存成案件：${data.case.name}`);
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
        if (!host.chromeOpen()) await host.launchChrome();
        await api("/api/navigate", "POST", {url: item.ticket_url});
        showtimeFresh = false;
        $("showtime-hint").textContent = `已打開票種頁${item.showtime_text ? `（${item.showtime_text}）` : ""}，按開始就從選張數開始刷。`;
        await wait(1500);
        return item;
      }
      if (!item.page_url) {
        host.toast("這個案件沒有存場次頁網址，只套用了設定。", true);
        return item;
      }
      if (!host.chromeOpen()) await host.launchChrome();
      await api("/api/navigate", "POST", {url: item.page_url});
      $("showtime-hint").textContent = "已前往案件的場次頁，正在抓場次…";
      await wait(2000);
      await fetchShowtimes();
      const wanted = String(item.selected_showtime_value || "");
      if (wanted && selectedShowtime().value !== wanted) {
        throw new Error(`這一頁找不到案件的場次 ${wanted}，請手動選擇場次。`);
      }
      return item;
    }
    async function deleteCase() {
      const item = cases.find((entry) => entry.id === $("saved_case").value);
      if (!item || !(await host.ask(item.name, {title: "刪除這個已存案件？", ok: "刪除", danger: true}))) return;
      await api(`/api/cases/${encodeURIComponent(item.id)}`, "DELETE", undefined, "default");
      cases = cases.filter((entry) => entry.id !== item.id);
      renderCases();
      host.toast("已刪除案件");
    }

    // ---------- 動作 ----------
    async function fetchShowtimes() {
      const previous = selectedShowtime();
      const data = await api("/api/takeover/showtimes", "POST",
        {debug_port: $("attach_debug_port").value, page_url_substring: $("attach_page_url_substring").value.trim()});
      const items = Array.isArray(data.showtimes) ? data.showtimes : [];
      const options = [new Option(items.length ? "請選擇場次" : "接手目前頁面（不指定）", "")];
      for (const [index, item] of items.entries()) {
        const label = String(item.text || item.value || `場次 ${index + 1}`);
        options.push(showtimeOption(item.unavailable ? `${label}（售完／未開放）` : label,
          String(item.optionId ?? item.option_id ?? index), String(item.value || item.text || "")));
        options[options.length - 1].dataset.label = label;
      }
      const select = $("showtime");
      select.replaceChildren(...options);
      showtimeFresh = true;
      const match = options.slice(1).find((option) => previous.value && option.dataset.value === previous.value);
      if (match) select.value = match.value;
      else if (items.length === 1) select.selectedIndex = 1;
      $("showtime-hint").textContent = items.length ? `抓到 ${items.length} 個場次。` : "這一頁沒有場次按鈕。請在 Chrome 打開電影的場次頁再抓一次。";
      scheduleSave();
    }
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
    async function start(mode = "takeover", takeover = true) {
      if (takeover && showtimeFresh && $("showtime").options.length > 1 && !selectedShowtime().value) {
        throw new Error("已經抓到場次了，請先選一個場次。");
      }
      if (!(await host.beforeStart())) return;
      const body = startPayload(mode, takeover);
      await saveNow();
      await host.bot("start", "POST", body);
      $("ishow_password").value = "";
      await host.started(takeover ? "已開始接手" : "已開始");
    }

    // ---------- 建立畫面 ----------
    function build() {
      const seg = $("ticket-count-seg");
      for (let n = 1; n <= 6; n += 1) {
        const button = document.createElement("button");
        button.type = "button"; button.textContent = String(n); button.dataset.value = String(n);
        button.setAttribute("role", "radio"); button.setAttribute("aria-label", `${n} 張`);
        button.addEventListener("click", () => { setTicketCount(String(n)); scheduleSave(); });
        seg.append(button);
      }
      setTicketCount(ticketCount);
      setTicketTypes();
      $("showtime-hint").textContent = SHOWTIME_HINT;
      for (const [code, name] of Object.entries(host.meta.panel_data?.theaters || {})) $("theater_code").append(new Option(`${code} - ${name}`, code));
      $("timing-knobs").replaceChildren(...KNOBS.map((knob) => {
        const field = document.createElement("div"); field.className = "field";
        const label = document.createElement("label"); label.htmlFor = `timing_${knob.key}`; label.textContent = knob.label;
        const row = document.createElement("div"); row.className = "inline timing-input";
        const input = document.createElement("input");
        Object.assign(input, {id: `timing_${knob.key}`, type: "number", inputMode: "decimal", step: "0.05",
          min: String(knob.minimum), max: String(knob.maximum), placeholder: `預設 ${Number(knob.default)}`});
        row.append(input, Object.assign(document.createElement("span"), {className: "muted sm", textContent: "秒"}));
        const hint = Object.assign(document.createElement("p"), {className: "hint",
          textContent: `${knob.hint}範圍 ${Number(knob.minimum)}～${Number(knob.maximum)} 秒。`});
        field.append(label, row, hint);
        return field;
      }));
      for (const button of $("seat-seg").children) {
        button.setAttribute("role", "radio");
        button.addEventListener("click", () => { $("seat_preference").value = button.dataset.seat; syncSeatSeg(); scheduleSave(); });
      }
      // 先夾住範圍再存檔：這個 listener 比下面的存檔 listener 先註冊。
      for (const key of TIMING_KEYS) $(key).addEventListener("change", () => { clampTiming($(key)); syncSpeedSummary(); });
      $("btn-timing-reset").addEventListener("click", () => {
        for (const key of TIMING_KEYS) $(key).value = "";
        syncSpeedSummary(); scheduleSave(); host.toast("速度設定已全部恢復預設");
      });
      const today = new Date();
      $("sale_time_date").value = `${today.getFullYear()}-${pad(today.getMonth() + 1)}-${pad(today.getDate())}`;
      syncSaleFields(); syncSpeedSummary();

      for (const key of FORM_KEYS) {
        $(key).addEventListener("input", scheduleSave);
        $(key).addEventListener("change", scheduleSave);
      }
      $("sale_time_enabled").addEventListener("change", () => { syncSaleFields(); host.render(); });
      for (const key of ["sale_time_date", "sale_time_time"]) $(key).addEventListener("change", host.render);
      for (const key of ["attach_debug_port", "attach_page_url_substring"]) {
        $(key).addEventListener("change", () => { setRememberedShowtime(""); $("showtime-hint").textContent = "Chrome 設定改了，請重新抓場次。"; });
      }
      $("showtime").addEventListener("change", scheduleSave);
      $("saved_case").addEventListener("change", () => { renderCaseDetail(); host.render(); });
      $("btn-fetch-showtimes").addEventListener("click", () => host.act(fetchShowtimes));
      $("btn-case-save").addEventListener("click", () => host.act(saveCase));
      $("btn-case-apply").addEventListener("click", () => host.act(async () => { const item = await applyCase(); host.toast(`已套用：${item.name}`); }));
      $("btn-case-apply-start").addEventListener("click", () => host.act(async () => { await applyCase(); await start(); }));
      $("btn-case-delete").addEventListener("click", () => host.act(deleteCase));
      $("btn-run").addEventListener("click", () => host.act(() => start("run", false)));
      $("btn-watch").addEventListener("click", () => host.act(() => start("watch", false)));
    }

    return {
      async mount({main, advanced}) {
        const response = await fetch(TEMPLATE);
        if (!response.ok) throw new Error(`讀不到威秀的設定畫面（${response.status}）`);
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        main.append(...page.querySelector('[data-slot="main"]').children);
        advanced.append(...page.querySelector('[data-slot="advanced"]').children);
        build();
        loadCases();
      },
      async load(id) {
        ready = false; dirty = false; showtimeFresh = false;
        jobId = id;
        $("ishow_password").value = "";
        $("showtime-hint").textContent = SHOWTIME_HINT;
        setTicketTypes();
        host.saveState("讀取設定中…");
        const data = await api("/api/settings", "GET", undefined, id);
        if (id !== jobId) return;
        const values = data.settings || {};
        applySettings(values, {resetMissingTiming: true});
        setRememberedShowtime(String(values.selected_showtime_value || ""));
        host.saveState("修改會自動儲存");
        ready = true;
      },
      flush: saveNow,
      start: () => start(),
      dirty: () => dirty || Boolean(savePromise),
      hide() { $("ishow_password").value = ""; },
      forget() { ready = false; dirty = false; clearTimeout(saveTimer); },   // 不要把已收回任務的表單再存回去
      launchOptions: () => ({attach_debug_port: $("attach_debug_port").value}),   // 主要任務的埠可以在這裡改
      saleTarget() {
        if (!$("sale_time_enabled").checked) return null;
        return host.parseTime(`${$("sale_time_date").value} ${$("sale_time_time").value}`);
      },
      async afterReset(result) {
        if (!result.navigated) return;
        const id = jobId;
        await wait(2500);
        if (id !== jobId || host.jobId() !== id || host.running()) return;
        try { await fetchShowtimes(); } catch (error) { $("showtime-hint").textContent = `自動抓場次失敗：${error.message}，請手動按「抓場次」。`; }
      },
      update(state) {
        for (const id of ["settings", "settings-advanced", "settings-speed"]) $(id).disabled = state.locked;
        $("attach_debug_port").disabled = state.locked || !state.isDefault;
        $("btn-fetch-showtimes").disabled = state.locked || !state.open;
        $("legacy-block").hidden = !state.isDefault;
        const hasCase = Boolean($("saved_case").value);
        $("saved_case").disabled = state.locked;
        $("btn-case-apply").disabled = state.locked || !hasCase;
        $("btn-case-apply-start").disabled = state.locked || !hasCase;
        $("btn-case-delete").disabled = state.busy || !hasCase;
        $("btn-case-save").disabled = state.busy || !state.ready;
      },
    };
  });
})();
