"""Dedicated VieShow takeover flow (v3)."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import re
import logging
from typing import Any, Callable

from .timing import VieShowTiming
from ticket_bot.browser.cdp_takeover import CDPError, CDPTakeoverEngine
from ticket_bot.config import AppConfig, EventConfig, SessionConfig

logger = logging.getLogger(__name__)

# Defaults kept as module names for older callers; the flow reads self.timing.
SHOWTIME_RETRY_DELAY_SECONDS = VieShowTiming.showtime_retry
PRESALE_REFRESH_INTERVAL_SECONDS = VieShowTiming.presale_refresh
CDP_RECOVERY_DELAY_SECONDS = 1.0
# After clicking a "continue" button, wait for the URL to change instead of
# clicking again. VieShow's ticket -> seat navigation takes ~2.5s in practice.
CONTINUE_RETRY_INTERVAL_SECONDS = VieShowTiming.continue_max_wait
# Once a click started a navigation, never click again before the new page
# arrives (a re-click aborts the request in flight); give up after this long.
NAVIGATION_FINISH_TIMEOUT_SECONDS = 8.0
SITE_ERROR_BACKOFF_SECONDS = (5.0, 10.0, 20.0, 30.0)
STATE_LABEL = {
    "ticket_showtime": "場次", "booking_option": "購票方式", "booking_rules": "訂票規定",
    "ticket_type": "票種", "seat_selection": "選位", "order_confirm": "付款頁",
    "login_required": "登入", "site_error": "錯誤頁", "unknown": "判斷中",
}

# Read-only navigation probe: a beforeunload/pagehide flag plus a per-click
# token. A different token means a new document already loaded. Native
# functions are never patched.
ARM_NAV_PROBE_JS = """
((token) => {
  const probe = window.__vsNavProbe || (window.__vsNavProbe = {nav: false, token: ""});
  if (!probe.hooked) {
    probe.hooked = true;
    window.addEventListener("beforeunload", () => { probe.nav = true; });
    window.addEventListener("pagehide", () => { probe.nav = true; });
  }
  probe.nav = false;
  probe.token = token;
  return true;
})
"""
READ_NAV_PROBE_JS = """
(() => {
  const probe = window.__vsNavProbe;
  let asyncPostBack = false;
  try {
    const prm = window.Sys && Sys.WebForms && Sys.WebForms.PageRequestManager && Sys.WebForms.PageRequestManager.getInstance();
    asyncPostBack = !!(prm && prm.get_isInAsyncPostBack());
  } catch (e) {}
  const jq = window.jQuery && Number(window.jQuery.active || 0) > 0;
  return {token: probe ? String(probe.token || "") : "", nav: !!(probe && probe.nav),
          busy: asyncPostBack || !!jq, ready: String(document.readyState || ""), href: String(location.href || "")};
})()
"""
# VieShow runs several copies of the same booking app: the showtime/rules
# pages on /vsTicketing/, /vsTicketingSP3/ (special screenings), ... and the
# ticket/seat/payment pages on /VieShowTicketT2/, /VieShowTicketD4/, /LiveTicketT2/.
_SHOWTIME_SITE = r"/vsticketing[a-z0-9]{0,8}/"
_SHOWTIME_PAGE = re.compile(_SHOWTIME_SITE + r"ticketing/ticket\.aspx")
_BOOKING_PAGE = re.compile(_SHOWTIME_SITE + r"ticketing/booking\.aspx")
_ERROR_PAGE = re.compile(_SHOWTIME_SITE + r"error\.html")
_SALES_PAGE = re.compile(r"/(?:vieshow|live)ticket[a-z0-9]{1,4}/")
CONTINUE_MAX_CLICKS_PER_PAGE = 0  # 0 = unlimited (keep retrying until seats appear)
CHANGE_SETTLE_MAX_SECONDS = 1.0  # never wait longer than the old swallowed-click retry
NO_SEAT_POPUP_CLOSE_SECONDS = 1.0  # an answered "no seats" popup is gone well within this
# Refresh loops use a normal reload: the page itself (GET ticket.aspx, POST
# SelectSeats) is always fetched fresh, while scripts/styles come from cache.
# A hard reload re-downloads ~380 KB and re-parses every script each round,
# which roughly doubles Chrome's CPU and is what makes many tasks lag the PC.
REFRESH_RELOAD = {"ignoreCache": False}


READ_PAGE_STATE_JS = """
(() => {
  const txt = String((document.body && (document.body.innerText || document.body.textContent)) || "").replace(/\\s+/g, " ").trim();
  const url = String(location.href || "");
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = window.getComputedStyle(n);
    return !!s && s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  const loginUser = Array.from(document.querySelectorAll("input[type='email'],input[name='UserName'],input[name*='user' i]")).find(vis);
  const loginPassword = Array.from(document.querySelectorAll("input[type='password']")).find(vis);
  let state = "unknown";
  let blockedReason = "";
  const title = String(document.title || "");
  // Akamai deny page ("Access Denied" + edgesuite reference) or plain 403/429 bodies.
  if (/access denied/i.test(title + " " + txt.slice(0, 400)) && /(edgesuite|reference\\s*#)/i.test(txt)) blockedReason = "Akamai Access Denied (403)";
  else if (/^\\s*(403 forbidden|429 too many requests)/i.test(title) || /^(403 forbidden|429 too many requests)\\b/i.test(txt)) blockedReason = title || txt.slice(0, 40);
  else {
    const challenge = Array.from(document.querySelectorAll(
      "iframe[src*='recaptcha'],iframe[src*='hcaptcha'],iframe[src*='challenges.cloudflare'],#sec-if-cpt-container,#sec-cpt-if,iframe[src*='_sec/cp_challenge']"
    )).find(vis);
    if (challenge) blockedReason = "CAPTCHA / bot challenge";
  }
  if (blockedReason) state = "blocked";
  else if (loginUser && loginPassword) state = "login_required";
  else if (/\\/(?:VieShow|Live)Ticket[A-Za-z0-9]{1,4}\\/Home\\/OrderConfirm/i.test(url) || /(OrderConfirm|\\u8acb\\u9078\\u64c7\\u4ed8\\u6b3e\\u65b9\\u5f0f)/i.test(txt)) state = "order_confirm";
  else if (/\\/(?:VieShow|Live)Ticket[A-Za-z0-9]{1,4}\\/Home\\/SelectSeats/i.test(url) || /(screen|seat|\\u9078\\u64c7\\u5ea7\\u4f4d)/i.test(txt)) state = "seat_selection";
  else if (/\\/(?:VieShow|Live)Ticket[A-Za-z0-9]{1,4}\\//i.test(url) || /(ticket|\\u4e00\\u822c\\u7968\\u7a2e|\\u5168\\u7968)/i.test(txt)) state = "ticket_type";
  else if (/\\/vsTicketing[A-Za-z0-9]{0,8}\\/ticketing\\/booking\\.aspx/i.test(url)) {
    const hasRules = /(\\u8a02\\u7968\\u53ca\\u53d6\\u7968\\u898f\\u5b9a|\\u9000\\u63db\\u7968\\u898f\\u5b9a)/.test(txt) ||
      !!document.querySelector("input[type='checkbox']");
    state = hasRules ? "booking_rules" : "booking_option";
  } else if (/\\/vsTicketing[A-Za-z0-9]{0,8}\\/ticketing\\/ticket\\.aspx/i.test(url)) state = "ticket_showtime";
  return {
    state,
    url,
    blockedReason,
    readyState: String(document.readyState || ""),
    // A SweetAlert popup ("no seats", "single seat gap") is an answer, not
    // loading: counting it as busy made every sold-out retry sit out the
    // continue timeouts (~3 s a round) before the popup was even read.
    hasBusyOverlay: Array.from(document.querySelectorAll(".loading,.loader,.spinner,.blockUI,[aria-busy='true']")).some(vis),
  };
})()
"""


LOGIN_ISHOW_JS = """
(email, password) => {
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = window.getComputedStyle(n);
    return !!s && s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  const username = Array.from(document.querySelectorAll("input[type='email'],input[name='UserName'],input[name*='user' i]")).find(vis);
  const passwordInput = Array.from(document.querySelectorAll("input[type='password']")).find(vis);
  const submit = Array.from(document.querySelectorAll("button[type='submit'],input[type='submit']")).find(vis);
  if (!username || !passwordInput || !submit) return { submitted: false };
  const setValue = (node, value) => {
    const proto = Object.getPrototypeOf(node);
    const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
    if (descriptor && descriptor.set) descriptor.set.call(node, value);
    else node.value = value;
    node.dispatchEvent(new Event("input", { bubbles: true }));
    node.dispatchEvent(new Event("change", { bubbles: true }));
  };
  setValue(username, email);
  setValue(passwordInput, password);
  submit.click();
  return { submitted: true };
}
"""


# Click targets are clicked as elements (element.click()), the way the
# ShowTimes flow does it, not with mouse events at screen coordinates: a target
# below the fold of a short window (428 px) was never hit by a coordinate click.
# Finders return a CSS path (``pathOf``) next to the coordinates; coordinates
# are only a fallback when the element can no longer be found.
CLICK_ELEMENT_JS = """
((path) => {
  const el = path ? document.querySelector(path) : null;
  if (!el || !el.isConnected) return false;
  el.click();
  return true;
})
"""


READ_SHOWTIME_OPTIONS_JS = """
(() => {
  const pathOf = (el) => {
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && node !== document.documentElement; node = node.parentElement) {
      let index = 1;
      for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName === node.tagName) index++;
      }
      parts.unshift(node.tagName.toLowerCase() + ":nth-of-type(" + index + ")");
    }
    return parts.length ? "html > " + parts.join(" > ") : "";
  };
  const txt = (n) => String((n && (n.innerText || n.textContent || n.value)) || "").replace(/\\s+/g, " ").trim();
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = window.getComputedStyle(n);
    if (!s) return false;
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  const out = [];
  const seen = new Set();
  for (const n of document.querySelectorAll("a,button,input[type='button'],input[type='submit'],[onclick],[role='button']")) {
    if (!vis(n) || n.disabled || n.getAttribute("aria-disabled") === "true") continue;
    const t = txt(n);
    if (!/^\\d{1,2}:\\d{2}$/.test(t)) continue;
    const r = n.getBoundingClientRect();
    const key = `${t}|${Math.round(r.top)}|${Math.round(r.left)}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({
      optionId: String(out.length),
      text: t,
      value: t,
      label: t,
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
      path: pathOf(n),
      top: r.top,
      left: r.left,
      selected: /active|selected|current/i.test(String(n.className || "")),
      unavailable: /^\\s*(?:javascript:)?\\s*alert\\s*\\(/i.test(String(n.getAttribute("onclick") || ""))
        && /^(?:#|javascript:|$)/i.test(String(n.getAttribute("href") || "")),
    });
  }
  out.sort((a, b) => (a.top - b.top) || (a.left - b.left));
  return out;
})()
"""


READ_CHECKBOXES_JS = """
(() => {
  const pathOf = (el) => {
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && node !== document.documentElement; node = node.parentElement) {
      let index = 1;
      for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName === node.tagName) index++;
      }
      parts.unshift(node.tagName.toLowerCase() + ":nth-of-type(" + index + ")");
    }
    return parts.length ? "html > " + parts.join(" > ") : "";
  };
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = window.getComputedStyle(n);
    if (!s) return false;
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  return Array.from(document.querySelectorAll("input[type='checkbox']")).filter(vis).map((n, i) => {
    const r = n.getBoundingClientRect();
    return { index: i, checked: !!n.checked, x: r.left + r.width / 2, y: r.top + r.height / 2, path: pathOf(n) };
  });
})()
"""


# Fallback when the real click missed: a single element click() ticks it and
# fires the page's own click/change handlers. Never set .checked first; a
# click on an already-ticked box would untick it again.
TICK_FIRST_CHECKBOX_JS = """
(() => {
  const node = Array.from(document.querySelectorAll("input[type='checkbox']")).find((n) => n.getBoundingClientRect().width > 0)
    || document.querySelector("input[type='checkbox']");
  if (!node) return false;
  if (!node.checked) node.click();
  return !!node.checked;
})()
"""


READ_SHOWTIME_CONTEXT_JS = """
(path) => {
  // Movie, cinema and date of the showtime about to be clicked, for naming
  // the ticket-page case. The date heading shares the showtime's <section>.
  const txt = (n) => String((n && (n.innerText || n.textContent)) || "").replace(/\\s+/g, " ").trim();
  const el = path ? document.querySelector(path) : null;
  const section = el ? el.closest("section") : null;
  const m = section ? txt(section).match(/(\\d{4})\\s*\\u5e74\\s*(\\d{1,2})\\s*\\u6708\\s*(\\d{1,2})\\s*\\u65e5/) : null;
  const params = new URLSearchParams(location.search);
  const movie = params.get("movie") || "";
  const cinema = params.get("cinema") || "";
  const link = movie ? Array.from(document.querySelectorAll("a[href]")).find((a) => (a.getAttribute("href") || "").includes("movie=" + movie) && txt(a)) : null;
  const option = cinema ? Array.from(document.querySelectorAll("option")).find((o) => o.value === cinema) : null;
  return {date: m ? (Number(m[2]) + "/" + Number(m[3])) : "", movie: link ? txt(link) : "", cinema: option ? txt(option) : ""};
}
"""


READ_TICKET_PAGE_MOVIE_JS = """
(() => {
  // On the ticket page the movie title is the first <h3> above 「選擇電影票」.
  const txt = (n) => String((n && (n.innerText || n.textContent)) || "").replace(/\\s+/g, " ").trim();
  const marker = Array.from(document.querySelectorAll("h2")).find((h) => /\\u9078\\u64c7\\u96fb\\u5f71\\u7968/.test(txt(h)));
  for (const h of document.querySelectorAll("h3")) {
    if (h.closest(".modal")) continue;
    if (marker && !(h.compareDocumentPosition(marker) & Node.DOCUMENT_POSITION_FOLLOWING)) break;
    if (txt(h)) return txt(h).slice(0, 120);
  }
  return "";
})()
"""


OPEN_GENERAL_TICKET_SECTION_JS = """
(() => {
  // Bootstrap 3 accordion: <a href="#collapse-N" data-toggle="collapse"> and
  // the panel gets class "in" while open. Only ever open it, never close it.
  const txt = (n) => String((n && (n.innerText || n.textContent)) || "").replace(/\\s+/g, " ").trim();
  const heads = Array.from(document.querySelectorAll("[data-toggle='collapse'],[data-bs-toggle='collapse'],a[href^='#collapse']"));
  const head = heads.find((a) => /(\\u4e00\\u822c\\u7968\\u7a2e|general ticket)/i.test(txt(a)));
  if (!head) return {found: false};
  const target = head.getAttribute("href") || head.getAttribute("data-target") || head.getAttribute("data-bs-target") || "";
  const panel = /^#[\\w-]+$/.test(target) ? document.querySelector(target) : null;
  const open = panel
    ? (panel.classList.contains("in") || panel.classList.contains("show") || panel.classList.contains("collapsing"))
    : head.getAttribute("aria-expanded") === "true";
  if (open) return {found: true, open: true};
  head.click();
  return {found: true, open: false, clicked: true};
})()
"""


READ_TICKET_SELECTS_JS = """
(() => {
  const txt = (n) => String((n && (n.innerText || n.textContent || n.value)) || "").replace(/\\s+/g, " ").trim();
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = window.getComputedStyle(n);
    if (!s) return false;
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  return Array.from(document.querySelectorAll("select")).map((n, domIndex) => ({
    domIndex,
    rowText: txt(n.closest("tr")),
    label: txt(n.closest("tr,li,div,form") || n.parentElement || n),
    visible: vis(n),
    selectedIndex: Number(n.selectedIndex || 0),
    options: Array.from(n.options || []).map((o, i) => ({ index: i, text: txt(o), value: String(o.value || "") })),
  }));
})()
"""


READ_BOOKING_OPTION_CARD_JS = """
(() => {
  const pathOf = (el) => {
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && node !== document.documentElement; node = node.parentElement) {
      let index = 1;
      for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName === node.tagName) index++;
      }
      parts.unshift(node.tagName.toLowerCase() + ":nth-of-type(" + index + ")");
    }
    return parts.length ? "html > " + parts.join(" > ") : "";
  };
  const txt = (n) => String((n && (n.innerText || n.textContent || n.value)) || "").replace(/\\s+/g, " ").trim();
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width < 90 || r.height < 40) return false;
    const s = window.getComputedStyle(n);
    if (!s) return false;
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  const include = /(general|bank privilege|\\u7dda\\u4e0a\\u5373\\u6642\\u4ed8\\u6b3e|\\u4e00\\u822c|\\u9280\\u884c)/i;
  const exclude = /(corporate|movie money|\\u5718\\u9ad4|\\u611b\\u5fc3|\\u656c\\u8001|\\u514d\\u8cbb\\u514c\\u63db)/i;
  let best = null;
  for (const n of document.querySelectorAll("a,button,div,li")) {
    if (!vis(n)) continue;
    const t = txt(n);
    if (!include.test(t) || exclude.test(t)) continue;
    const r = n.getBoundingClientRect();
    const item = {
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
      path: pathOf(n),
      top: r.top,
      left: r.left,
      text: t
    };
    if (!best || item.top < best.top || (item.top === best.top && item.left < best.left)) {
      best = item;
    }
  }
  return best;
})()
"""


READ_PRIMARY_CONTINUE_BUTTON_JS = """
(() => {
  const pathOf = (el) => {
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && node !== document.documentElement; node = node.parentElement) {
      let index = 1;
      for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName === node.tagName) index++;
      }
      parts.unshift(node.tagName.toLowerCase() + ":nth-of-type(" + index + ")");
    }
    return parts.length ? "html > " + parts.join(" > ") : "";
  };
  const txt = (n) => String((n && (n.innerText || n.textContent || n.value)) || "").replace(/\\s+/g, " ").trim();
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = window.getComputedStyle(n);
    if (!s) return false;
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  const include = /(\\u7e7c\\u7e8c|\\u4e0b\\u4e00\\u6b65|\\u524d\\u5f80\\u8a02\\u7968|continue|next)/i;
  const exclude = /(\\u53d6\\u6d88|\\u8fd4\\u56de|\\u4e0a\\u4e00\\u6b65|cancel|back)/i;
  const inViewport = (n) => {
    const r = n.getBoundingClientRect();
    return r.bottom > 0 && r.right > 0 && r.top < window.innerHeight && r.left < window.innerWidth;
  };
  const good = [];
  const fallback = [];
  let disabledLabel = "";
  for (const n of document.querySelectorAll("button,a,input[type='button'],input[type='submit']")) {
    if (!vis(n)) continue;
    const t = txt(n);
    if (n.disabled || n.getAttribute("aria-disabled") === "true" || /disabled/.test(String(n.className || ""))) {
      if (!exclude.test(t) && include.test(t)) disabledLabel = t;
      continue;
    }
    const r = n.getBoundingClientRect();
    const item = { node: n, label: t, top: r.top, left: r.left, inViewport: inViewport(n) };
    if (!exclude.test(t) && include.test(t)) good.push(item);
    else if (!exclude.test(t)) fallback.push(item);
  }
  const rank = (arr) => arr.sort((a, b) => {
    if (a.inViewport !== b.inViewport) return a.inViewport ? 1 : -1;
    if (a.top !== b.top) return a.top - b.top;
    return a.left - b.left;
  });
  rank(good);
  rank(fallback);
  // The real "continue" is there but greyed out (e.g. the page does not count
  // the chosen tickets yet): say so instead of clicking some other button.
  if (!good.length && disabledLabel) return { disabled: true, label: disabledLabel };
  const chosen = good.length ? good[good.length - 1] : (fallback.length ? fallback[fallback.length - 1] : null);
  if (!chosen || !chosen.node) return null;
  const rr = chosen.node.getBoundingClientRect();
  if (rr.width <= 0 || rr.height <= 0) return null;
  if (chosen.node.disabled || chosen.node.getAttribute("aria-disabled") === "true") return null;
  if (/disabled/.test(String(chosen.node.className || ""))) return null;
  return { label: chosen.label, x: rr.left + rr.width / 2, y: rr.top + rr.height / 2, top: rr.top, left: rr.left,
           path: pathOf(chosen.node) };
})()
"""


READ_NO_SEAT_OK_BUTTON_JS = """
(() => {
  const pathOf = (el) => {
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && node !== document.documentElement; node = node.parentElement) {
      let index = 1;
      for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName === node.tagName) index++;
      }
      parts.unshift(node.tagName.toLowerCase() + ":nth-of-type(" + index + ")");
    }
    return parts.length ? "html > " + parts.join(" > ") : "";
  };
  const txt = (n) => String((n && (n.innerText || n.textContent || n.value)) || "").replace(/\\s+/g, " ").trim();
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = window.getComputedStyle(n);
    if (!s) return false;
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  const noSeatPattern = /(\\u5ea7\\u4f4d\\u6578\\u4e0d\\u8db3|\\u53ef\\u9078\\u64c7\\u7684\\u5ea7\\u4f4d\\u6578\\u4e0d\\u8db3|\\u8acb\\u9078\\u64c7\\u5176\\u4ed6\\u5834\\u6b21|\\u5ea7\\u4f4d\\u5df2\\u6eff|\\u5df2\\u6eff\\u5ea7|not enough seats?|insufficient seats?|no seats? available|sold out|fully booked)/i;
  const dialogSelectors = ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  // A SweetAlert fading out after our OK is already answered; do not click it
  // again. VieShow's SweetAlert 2 (v6) drops "swal2-in" from its container
  // while closing (the empty container itself stays on the page); newer
  // versions add swal2-hide / swal2-backdrop-hide instead.
  const closing = (n) => {
    if (n.closest(".swal2-hide,.swal2-backdrop-hide")) return true;
    const box = n.closest(".swal2-container.swal2-fade");
    return !!box && !box.classList.contains("swal2-in");
  };
  const scope = Array.from(document.querySelectorAll(dialogSelectors)).find((n) => vis(n) && !closing(n) && noSeatPattern.test(txt(n)));
  if (!scope) return null;

  let best = null;
  for (const n of scope.querySelectorAll("button,a,input[type='button'],input[type='submit']")) {
    if (!vis(n)) continue;
    const t = txt(n);
    if (!/(^(?:ok|back|close|confirm|try again)$|\\u78ba\\u5b9a|\\u77e5\\u9053\\u4e86|\\u8fd4\\u56de|\\u95dc\\u9589|\\u91cd\\u65b0\\u9078\\u64c7|\\u91cd\\u8a66)/i.test(t)) continue;
    const r = n.getBoundingClientRect();
    const style = window.getComputedStyle(n);
    const z = Number(style && style.zIndex ? style.zIndex : "0");
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const dist = Math.abs(cx - window.innerWidth / 2) + Math.abs(cy - window.innerHeight / 2);
    const item = { x: cx, y: cy, z, dist, path: pathOf(n) };
    if (!best || item.z > best.z || (item.z === best.z && item.dist < best.dist)) {
      best = item;
    }
  }
  return best;
})()
"""


READ_SEAT_INVENTORY_JS = """
(() => {
  const pathOf = (el) => {
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && node !== document.documentElement; node = node.parentElement) {
      let index = 1;
      for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.tagName === node.tagName) index++;
      }
      parts.unshift(node.tagName.toLowerCase() + ":nth-of-type(" + index + ")");
    }
    return parts.length ? "html > " + parts.join(" > ") : "";
  };
  const container = document.querySelector("#select-seats-container");
  const seats = container
    ? Array.from(container.querySelectorAll("td[data-type][data-name][data-col][data-status]"))
    : [];
  const isSelected = (n) => {
    const status = String(n.dataset.status || "");
    const type = String(n.dataset.type || "").toLowerCase();
    const image = String((n.querySelector("img") && n.querySelector("img").getAttribute("src")) || "");
    return status === "5" || type === "selected" || /standard_selected/i.test(image);
  };
  const selected = seats.filter(isSelected);
  const available = seats.filter((n) => {
    const type = String(n.dataset.type || "").toLowerCase();
    return type === "empty" && !isSelected(n);
  }).map((n) => {
    const r = n.getBoundingClientRect();
    return {
      id: String(n.id || ""),
      row: String(n.dataset.name || ""),
      col: String(n.dataset.col || ""),
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
      path: pathOf(n),
    };
  });
  const soldCount = seats.filter((n) => String(n.dataset.type || "").toLowerCase() === "sold").length;
  return {
    ready: !!container && seats.length > 0,
    seatCount: seats.length,
    availableCount: available.length,
    selectedCount: selected.length,
    selectedSeats: selected.map(n => `${n.dataset.name || ''}排 ${n.dataset.col || ''}號`),
    soldCount,
    availableSeats: available,
  };
})()
"""


# VieShow refuses a seat choice that leaves exactly one empty seat next to a
# sold seat and shows this SweetAlert. The bot does not re-pick seats; it only
# tells the user once per run (Discord) so they can fix the seat by hand.
SEAT_GAP_PATTERN = "不能在您的座位和已售出的座位之間留單個座位"
READ_SEAT_GAP_POPUP_JS = """
(() => {
  const txt = (n) => String((n && (n.innerText || n.textContent)) || "").replace(/\\s+/g, " ").trim();
  const vis = (n) => {
    const r = n.getBoundingClientRect();
    const s = window.getComputedStyle(n);
    return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
  };
  const selectors = ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  for (const n of document.querySelectorAll(selectors)) {
    const t = txt(n);
    if (vis(n) && t.includes("單個座位")) return t.slice(0, 200);
  }
  return "";
})()
"""


CLICK_PRIMARY_CONTINUE_JS = """
(() => {
  const txt = (n) => String((n && (n.innerText || n.textContent || n.value)) || "").replace(/\\s+/g, " ").trim();
  const vis = (n) => {
    if (!n) return false;
    const r = n.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = window.getComputedStyle(n);
    if (!s) return false;
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
  };
  const include = /(\\u7e7c\\u7e8c|\\u4e0b\\u4e00\\u6b65|\\u524d\\u5f80\\u8a02\\u7968|continue|next)/i;
  const exclude = /(\\u53d6\\u6d88|\\u8fd4\\u56de|\\u4e0a\\u4e00\\u6b65|cancel|back)/i;
  let best = null;
  for (const n of document.querySelectorAll("button,a,input[type='button'],input[type='submit']")) {
    if (!vis(n)) continue;
    if (n.disabled || n.getAttribute("aria-disabled") === "true" || /disabled/.test(String(n.className || ""))) continue;
    const t = txt(n);
    if (exclude.test(t) || !include.test(t)) continue;
    const r = n.getBoundingClientRect();
    const score = r.top * 100000 + r.left;
    if (!best || score > best.score) best = { node: n, score };
  }
  if (!best || !best.node) return false;
  best.node.dispatchEvent(new MouseEvent("mouseover", { bubbles: true, cancelable: true, view: window }));
  best.node.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, view: window }));
  best.node.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, view: window }));
  best.node.click();
  return true;
})()
"""


def _safe_int(raw: str) -> int | None:
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def _parse_sale_time(raw: str) -> datetime | None:
    value = str(raw or "").strip()
    if not value:
        return None
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _contains_any(text: str, words: list[str]) -> bool:
    lowered = text.lower()
    return any(word.lower() in lowered for word in words)


async def read_showtime_options(*, cdp_url: str, page_url_substring: str) -> list[dict[str, Any]]:
    cdp = CDPTakeoverEngine()
    try:
        await cdp.connect(cdp_url=cdp_url, page_url_substring=page_url_substring)
        payload = await cdp.evaluate(READ_SHOWTIME_OPTIONS_JS)
        return list(payload or [])
    finally:
        await cdp.close()


class VieShowTakeoverV3:
    """Fixed takeover state machine for VieShow booking."""

    def __init__(self, config: AppConfig, event: EventConfig, session: SessionConfig | None = None,
                 timing: VieShowTiming | None = None):
        self.config = config
        self.timing = timing or VieShowTiming()
        self.event = event
        self.session = session
        self.cdp = CDPTakeoverEngine(auto_accept_dialogs=True)
        self._status_callback: Callable[[str], None] | None = None
        self._stop_requested = False
        self._last_mouse = (140.0, 120.0)
        self._last_state = ""
        self._last_wait_second: tuple[int, int] | None = None
        self._sale_time_dt = _parse_sale_time(event.sale_time)
        self._next_presale_refresh = 0.0
        self._sale_open_refreshed = False
        self._ticket_qty_ready = False
        self._continue_disabled = False
        self._seat_refresh_count = 0
        self._seat_map_wait_count = 0
        self.last_success_info = ""
        self.notification_details = ""
        self.blocked_reason = ""
        self._current_url = ""
        self._continue_url = ""
        self._continue_clicks = 0
        self._continue_last_click = 0.0
        self._continue_exhausted_reported = False
        self._showtime_url = ""
        self._site_error_count = 0
        self._continue_token = ""
        self._nav_seq = 0
        self._state_changed_at: float | None = None
        self._first_click_at: float | None = None
        self._qty_changed_at: float | None = None
        self._rules_ticked_at: float | None = None
        self._no_seat_at: float | None = None
        self._no_seat_ok_at = 0.0
        self._picked_showtime: dict[str, Any] = {}
        self._ticket_page_callback: Callable[[str, dict[str, Any]], Any] | None = None
        self._ticket_pages_seen: set[str] = set()
        self._continue_sent_at = 0.0
        self._inflight: dict[str, float] = {}
        self._alert_callback: Callable[..., Any] | None = None
        self._alerted: set[str] = set()

    def set_status_callback(self, callback: Callable[[str], None]) -> None:
        self._status_callback = callback

    def set_alert_callback(self, callback: Callable[..., Any]) -> None:
        """Async callback(status, details) used to ask the user for help (Discord)."""
        self._alert_callback = callback

    async def _alert_once(self, key: str, status: str, details: str) -> bool:
        """Send one alert per kind per run; never let a notification break the flow."""
        if key in self._alerted:
            return False
        self._alerted.add(key)
        self._report(f"{status}：{details.splitlines()[0] if details else ''}")
        if self._alert_callback is None:
            return False
        try:
            await self._alert_callback(status, details)
        except Exception as exc:
            self._report(f"提醒送出失敗：{exc}")
            return False
        return True

    def request_stop(self) -> None:
        self._stop_requested = True

    async def close(self) -> None:
        await self.cdp.close()

    def _report(self, message: str) -> None:
        logger.info("[vieshow-v3] %s", message)
        if self._status_callback:
            self._status_callback(message)

    async def _read_state(self) -> dict[str, Any]:
        payload = await self.cdp.evaluate(READ_PAGE_STATE_JS)
        if isinstance(payload, dict):
            return payload
        return {"state": "unknown", "url": "", "readyState": "", "hasBusyOverlay": False}

    @staticmethod
    def _state_from_url(url: str, js_state: str) -> str:
        lower = str(url or "").lower()
        # A deny/challenge page keeps the original URL, so it must win over
        # URL routing; otherwise the bot would keep reloading into the block.
        if js_state == "blocked":
            return "blocked"
        # VieShow's ASP.NET error page (customErrors redirect), e.g.
        # /vsTicketing/error.html?aspxerrorpath=/vsTicketing/ticketing/ticket.aspx
        if "aspxerrorpath=" in lower or _ERROR_PAGE.search(lower) or "/home/error" in lower:
            return "site_error"
        # OrderConfirm means the seats are already held. Guests see an iShow
        # login form here, but that is the hand-off point, not a login step:
        # never treat it as login_required (which would report failure and,
        # with credentials configured, auto-submit a login on the payment page).
        if _SALES_PAGE.search(lower) and "/home/orderconfirm" in lower:
            return "order_confirm"
        if js_state == "login_required":
            return "login_required"
        if _SHOWTIME_PAGE.search(lower):
            return "ticket_showtime"
        if _BOOKING_PAGE.search(lower):
            return js_state if js_state in {"booking_rules", "booking_option"} else "booking_option"
        if _SALES_PAGE.search(lower) and "/home/selectseats" in lower:
            return "seat_selection"
        if _SALES_PAGE.search(lower):
            return "ticket_type"
        if "://www.vscinemas.com.tw/order" in lower:
            # Hand-off hop between booking.aspx and the sales site. Its text
            # can read like the ticket page, but nothing on it may be clicked:
            # wait for the real page instead of pressing a look-alike button.
            return "unknown"
        return js_state or "unknown"

    async def _login_ishow(self) -> bool:
        vieshow = self.config.vieshow
        if not (vieshow.auto_login and vieshow.ishow_email and vieshow.ishow_password):
            self._report("iShow login is required; enter the account and password in the control panel.")
            return False
        payload = await self.cdp.evaluate(
            f"({LOGIN_ISHOW_JS})({json.dumps(vieshow.ishow_email)}, {json.dumps(vieshow.ishow_password)})"
        )
        submitted = bool(isinstance(payload, dict) and payload.get("submitted"))
        self._report("Submitted iShow login form." if submitted else "Could not find the iShow login form.")
        return submitted

    async def _wait_page_ready(self, timeout: float = 1.8) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        info: dict[str, Any] = {}
        while not self._stop_requested and asyncio.get_running_loop().time() < deadline:
            info = await self._read_state()
            if str(info.get("readyState") or "") in {"interactive", "complete"} and not bool(info.get("hasBusyOverlay")):
                return info
            await asyncio.sleep(0.03)
        return info

    async def _move_and_click(self, x: float, y: float, path: str = "") -> None:
        """Click a target found by one of the READ_*_JS finders.

        With a ``path`` the element itself is clicked (element.click()), so it
        works wherever the element is on the page and whatever the window size.
        Coordinates are only used when there is no path or the element is gone.
        """
        if path:
            try:
                clicked = await self.cdp.evaluate(f"({CLICK_ELEMENT_JS})({json.dumps(path)})")
            except Exception:
                # The click usually starts a navigation, which can tear down
                # the context mid-call. Never fall back to a second click.
                return
            if clicked:
                return
        await self.cdp.dispatch_mouse_event("mouseMoved", x, y, button="none", click_count=0)
        await self.cdp.dispatch_mouse_event("mousePressed", x, y, click_count=1)
        await asyncio.sleep(0.03)
        await self.cdp.dispatch_mouse_event("mouseReleased", x, y, click_count=1)
        self._last_mouse = (x, y)

    async def _click_button(
        self,
        include_keywords: list[str],
        *,
        exclude_keywords: list[str] | None = None,
        prefer_top: bool = False,
    ) -> bool:
        payload = await self.cdp.evaluate(
            """
            (() => {
              const txt = (n) => String((n && (n.innerText || n.textContent || n.value)) || "").replace(/\\s+/g, " ").trim();
              const vis = (n) => {
                if (!n) return false;
                const r = n.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return false;
                const s = window.getComputedStyle(n);
                if (!s) return false;
                return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity || "1") >= 0.05;
              };
              const pathOf = (el) => {
                const parts = [];
                for (let node = el; node && node.nodeType === 1 && node !== document.documentElement; node = node.parentElement) {
                  let index = 1;
                  for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
                    if (sib.tagName === node.tagName) index++;
                  }
                  parts.unshift(node.tagName.toLowerCase() + ":nth-of-type(" + index + ")");
                }
                return parts.length ? "html > " + parts.join(" > ") : "";
              };
              const out = [];
              for (const n of document.querySelectorAll("button,a,input[type='button'],input[type='submit'],[onclick],[role='button']")) {
                if (!vis(n)) continue;
                const r = n.getBoundingClientRect();
                const s = window.getComputedStyle(n);
                out.push({
                  label: txt(n),
                  x: r.left + r.width / 2,
                  y: r.top + r.height / 2,
                  path: pathOf(n),
                  top: r.top,
                  left: r.left,
                  disabled: !!(n.disabled || n.getAttribute("aria-disabled") === "true" || /disabled/.test(String(n.className || ""))),
                  pointerEvents: String((s && s.pointerEvents) || "")
                });
              }
              return out;
            })()
            """
        )
        buttons = list(payload or [])
        include = [value.lower() for value in include_keywords]
        exclude = [value.lower() for value in (exclude_keywords or [])]
        candidates: list[tuple[tuple[int, int, float, float], dict[str, Any]]] = []

        for button in buttons:
            label = str(button.get("label") or "").strip().lower()
            if not label:
                continue
            if bool(button.get("disabled")):
                continue
            if str(button.get("pointerEvents") or "").strip().lower() == "none":
                continue
            if exclude and any(word in label for word in exclude):
                continue
            matches = [word for word in include if word in label]
            if not matches:
                continue
            score = (
                1 if any(word == label for word in matches) else 0,
                max(len(word) for word in matches),
                -float(button.get("y") or 0) if prefer_top else float(button.get("y") or 0),
                float(button.get("x") or 0),
            )
            candidates.append((score, button))

        if not candidates:
            return False
        _, chosen = max(candidates, key=lambda item: item[0])
        await self._move_and_click(float(chosen["x"]), float(chosen["y"]), str(chosen.get("path") or ""))
        return True

    async def _close_dialog_if_present(self) -> bool:
        try:
            await self.cdp._send("Page.handleJavaScriptDialog", {"accept": True})  # noqa: SLF001
            self._report("Detected browser dialog, accepted.")
            return True
        except CDPError:
            return False

    async def _click_no_seat_ok_if_present(self) -> bool:
        now = asyncio.get_running_loop().time()
        if self._no_seat_ok_at > self._continue_sent_at and now - self._no_seat_ok_at < NO_SEAT_POPUP_CLOSE_SECONDS:
            # Already answered this popup; it is only fading out (VieShow keeps
            # it on screen ~0.2 s after OK). A new one needs a new continue.
            return False
        payload = await self.cdp.evaluate(READ_NO_SEAT_OK_BUTTON_JS)
        if isinstance(payload, dict) and "x" in payload and "y" in payload:
            await self._move_and_click(float(payload["x"]), float(payload["y"]), str(payload.get("path") or ""))
            self._report("Detected no-seat popup, clicked OK.")
            # The server already answered "no seats", so the next continue
            # click does not need to wait for a navigation that won't come.
            self._continue_last_click = 0.0
            self._no_seat_at = self._no_seat_ok_at = asyncio.get_running_loop().time()
            return True
        return False

    async def _wait_for_sale_window(self) -> bool:
        if self._stop_requested:
            return False
        if self._sale_time_dt is None:
            return True
        seconds_left = (self._sale_time_dt - datetime.now()).total_seconds()
        if seconds_left <= 0:
            self._last_wait_second = None
            if not self._sale_open_refreshed:
                await self.cdp._send("Page.reload", REFRESH_RELOAD)  # noqa: SLF001
                self._sale_open_refreshed = True
                self._report("開賣時間已到，重整場次頁並重新確認開放狀態。")
                return False
            return True
        now = asyncio.get_running_loop().time()
        if now >= self._next_presale_refresh:
            await self.cdp._send("Page.reload", REFRESH_RELOAD)  # noqa: SLF001
            self._next_presale_refresh = now + self.timing.presale_refresh
            self._report("等待開賣：已重整場次頁。")
        # The console shows a live countdown, so the log only needs markers:
        # every 5 min when far away, then 1 min, 10 s, and each final second.
        left = int(seconds_left)
        step = 300 if left > 600 else 60 if left > 60 else 10 if left > 10 else 1
        bucket = (step, left // step)
        if self._last_wait_second != bucket:
            self._last_wait_second = bucket
            hours, rest = divmod(left, 3600)
            self._report(f"等待開賣：還有 {hours:02d}:{rest // 60:02d}:{rest % 60:02d}")
        seconds_left = (self._sale_time_dt - datetime.now()).total_seconds()
        await asyncio.sleep(min(0.5, max(0.0, seconds_left)))
        return False

    async def _click_showtime(self) -> bool:
        options = list(await self.cdp.evaluate(READ_SHOWTIME_OPTIONS_JS) or [])
        if not options:
            self._report("No showtime buttons found on ticket.aspx.")
            return False

        preferred_id = str(self.event.presale_code or "").strip()
        preferred_text = str(self.config.vieshow.showtime_keyword or self.event.date_keyword or "").strip().lower()
        target = None
        if preferred_id:
            target = next((o for o in options if str(o.get("optionId") or "").strip() == preferred_id), None)
        if not target and preferred_text:
            target = next(
                (o for o in options if preferred_text in str(o.get("text") or "").strip().lower()),
                None,
            )
        if not target:
            target = next((o for o in options if bool(o.get("selected"))), None) or options[0]

        if target.get("unavailable"):
            self._report(f"場次 {target.get('text')} 目前只顯示售完／未開放提示，重新整理等待釋票。")
            return False
        try:
            context = await self.cdp.evaluate(f"({READ_SHOWTIME_CONTEXT_JS})({json.dumps(str(target.get('path') or ''))})")
        except Exception:
            context = None  # naming the saved case must never block the click
        self._picked_showtime = {**(context if isinstance(context, dict) else {}),
                                 "time": str(target.get("text") or "").strip(), "showtime_url": self._showtime_url}
        await self._move_and_click(float(target["x"]), float(target["y"]), str(target.get("path") or ""))
        self._report(f"Clicked showtime: {target.get('text') or '(unknown)'}")
        return True

    def set_ticket_page_callback(self, callback: Callable[[str, dict[str, Any]], Any] | None) -> None:
        """Called once per ticket page (票種頁) reached in this run, with its URL."""
        self._ticket_page_callback = callback

    async def _remember_ticket_page(self, url: str) -> None:
        clean = url.split("#", 1)[0]
        if not self._ticket_page_callback or "txtsessionid=" not in clean.lower() or clean in self._ticket_pages_seen:
            return
        self._ticket_pages_seen.add(clean)
        info = dict(self._picked_showtime or {})
        if not info.get("movie"):
            try:
                info["movie"] = str(await self.cdp.evaluate(READ_TICKET_PAGE_MOVIE_JS) or "")
            except Exception:
                pass
        try:
            self._ticket_page_callback(clean, info)
        except Exception as exc:  # saving a case must never stop the booking
            self._report(f"票種頁沒有存成案件：{exc}")

    async def _click_booking_option_top(self) -> bool:
        clicked = await self._click_button(
            ["general", "bank privilege", "\u7dda\u4e0a\u5373\u6642\u4ed8\u6b3e", "\u4e00\u822c", "\u9280\u884c"],
            exclude_keywords=["corporate", "movie money", "\u5718\u9ad4", "\u611b\u5fc3", "\u656c\u8001"],
            prefer_top=True,
        )
        if clicked:
            self._report("Selected booking payment option (top card).")
            return True

        payload = await self.cdp.evaluate(READ_BOOKING_OPTION_CARD_JS)
        if isinstance(payload, dict) and "x" in payload and "y" in payload:
            await self._move_and_click(float(payload["x"]), float(payload["y"]), str(payload.get("path") or ""))
            self._report("Selected booking payment option by card-text fallback.")
            return True
        return False

    async def _has_rules_checkbox(self) -> bool:
        payload = await self.cdp.evaluate(READ_CHECKBOXES_JS)
        return bool(list(payload or []))

    async def _click_rules_agree(self) -> bool:
        payload = await self.cdp.evaluate(READ_CHECKBOXES_JS)
        checkboxes = list(payload or [])
        if not checkboxes:
            self._report("Rules checkbox not found.")
            return False
        if any(bool(item.get("checked")) for item in checkboxes):
            return True
        first = checkboxes[0]
        self._rules_ticked_at = asyncio.get_running_loop().time()
        try:
            await self._move_and_click(float(first["x"]), float(first["y"]), str(first.get("path") or ""))
            await asyncio.sleep(0.04)
        except Exception:
            pass
        for _ in range(6):
            verify = await self.cdp.evaluate(READ_CHECKBOXES_JS)
            if any(bool(item.get("checked")) for item in list(verify or [])):
                self._report("Checked booking agreement checkbox.")
                return True
            await asyncio.sleep(0.05)

        forced = await self.cdp.evaluate(TICK_FIRST_CHECKBOX_JS)
        if bool(forced):
            self._report("Checked booking agreement checkbox by JS fallback.")
            return True
        self._rules_ticked_at = None
        self._report("規定勾選框還沒勾到，稍後重勾（不會先按繼續）。")
        return False

    async def _click_primary_continue(self) -> bool:
        payload = await self.cdp.evaluate(READ_PRIMARY_CONTINUE_BUTTON_JS)
        self._continue_disabled = isinstance(payload, dict) and bool(payload.get("disabled"))
        if self._continue_disabled:
            return False
        if isinstance(payload, dict) and "x" in payload and "y" in payload:
            await self._move_and_click(float(payload["x"]), float(payload["y"]), str(payload.get("path") or ""))
            self._report("Clicked primary continue button.")
            return True
        try:
            forced = await self.cdp.evaluate(CLICK_PRIMARY_CONTINUE_JS)
        except Exception:
            forced = False
        if bool(forced):
            self._report("Clicked primary continue button by JS fallback.")
            return True
        return False

    async def _arm_navigation_probe(self) -> str:
        self._nav_seq += 1
        token = f"vs{self._nav_seq}"
        try:
            await self.cdp.evaluate(f"({ARM_NAV_PROBE_JS})({json.dumps(token)})")
        except Exception:
            return ""
        return token

    async def _navigation_state(self, token: str, since: float | None = None) -> str:
        """'new' (another document loaded), 'busy' (unloading/postback/request) or 'idle'.

        ``since`` is when our click happened; network requests started after
        it count as busy. Without it, only the page's own signals are used.
        """
        try:
            probe = await self.cdp.evaluate(READ_NAV_PROBE_JS)
        except Exception:
            return "busy"  # context torn down mid-navigation
        if not isinstance(probe, dict):
            return "busy"
        if token and str(probe.get("token") or "") != token:
            return "new"
        if not token and self._current_url and str(probe.get("href") or "") not in {"", self._current_url}:
            return "new"
        if probe.get("nav") or probe.get("busy") or str(probe.get("ready")) == "loading":
            return "busy"
        if since is not None and self._requests_in_flight_since(since):
            return "busy"
        return "idle"

    def _on_cdp_event(self, message: dict[str, Any]) -> None:
        """Track XHR/fetch/document requests so a pending submit is never re-sent."""
        method = message.get("method")
        params = message.get("params") or {}
        request_id = str(params.get("requestId") or "")
        if method == "Network.requestWillBeSent" and params.get("type") in {"XHR", "Fetch", "Document"}:
            self._inflight[request_id] = asyncio.get_running_loop().time()
        elif method in {"Network.loadingFinished", "Network.loadingFailed"}:
            self._inflight.pop(request_id, None)

    def _requests_in_flight_since(self, since: float) -> bool:
        now = asyncio.get_running_loop().time()
        # Forget requests that never report back (beacons, long polls).
        for request_id, started in list(self._inflight.items()):
            if now - started > 15.0:
                self._inflight.pop(request_id, None)
        return any(started >= since - 0.05 for started in self._inflight.values())

    async def _wait_navigation(self, token: str, start_timeout: float, since: float | None = None,
                               finish_timeout: float = NAVIGATION_FINISH_TIMEOUT_SECONDS) -> bool:
        """Wait for a click to lead to a new page. True once the new document is there.

        Phase 1: up to ``start_timeout`` for the page to start leaving (else
        the click did nothing and may be retried). Phase 2: once it started,
        wait for the new document. The old page stays on screen (readyState
        "complete") until the response arrives, so moving on early would see
        the old page, click again, and abort the navigation in flight; that
        loop never reaches the next page.
        """
        if not token:
            # The probe could not be armed (page not scriptable right now):
            # fall back to the plain wait used before the probe existed.
            await asyncio.sleep(start_timeout)
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + start_timeout
        while True:
            if self._stop_requested:
                return False
            state = await self._navigation_state(token, since)
            if state == "new":
                return True
            if state == "busy":
                break
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.05)
        deadline = loop.time() + finish_timeout
        while not self._stop_requested and loop.time() < deadline:
            await asyncio.sleep(0.05)
            if await self._navigation_state(token, since) == "new":
                return True
        return False

    async def _continue_pending(self, url: str, info: dict[str, Any] | None = None) -> bool:
        """True while this page is still reacting to our last continue click.

        If the page is unloading, posting back or showing a busy overlay we wait
        up to ``timing.continue_max_wait``; if nothing is happening the click
        did not submit anything and may be repeated after
        ``timing.continue_no_nav``. CONTINUE_MAX_CLICKS_PER_PAGE (non-zero)
        caps the clicks per page.
        """
        if not url or url != self._continue_url or self._continue_clicks == 0:
            return False
        if CONTINUE_MAX_CLICKS_PER_PAGE and self._continue_clicks >= CONTINUE_MAX_CLICKS_PER_PAGE:
            if not self._continue_exhausted_reported:
                self._continue_exhausted_reported = True
                self._report(
                    f"「繼續」已點 {self._continue_clicks} 次仍未換頁，停止自動點擊；請手動按繼續，換頁後會自動接手。"
                )
            return True
        elapsed = asyncio.get_running_loop().time() - self._continue_last_click
        if elapsed >= self.timing.continue_max_wait:
            return False
        if bool((info or {}).get("hasBusyOverlay")):
            return True
        nav = await self._navigation_state(self._continue_token, self._continue_last_click)
        if nav == "new":
            return False
        if nav == "busy":
            return True
        return elapsed < self.timing.continue_no_nav

    async def _click_continue_tracked(self, tries: int = 10, pause: float = 0.06) -> bool:
        """Click the primary continue button once and remember when/where."""
        url = self._current_url
        for _ in range(tries):
            token = await self._arm_navigation_probe()
            if await self._click_primary_continue():
                self._continue_token = token
                if url != self._continue_url:
                    self._continue_url = url
                    self._continue_clicks = 0
                    self._continue_exhausted_reported = False
                self._continue_clicks += 1
                self._continue_last_click = asyncio.get_running_loop().time()
                self._continue_sent_at = self._continue_last_click
                return True
            await asyncio.sleep(pause)
        return False

    async def _read_seat_inventory(self) -> dict[str, Any]:
        payload = await self.cdp.evaluate(READ_SEAT_INVENTORY_JS)
        if not isinstance(payload, dict):
            return {
                "ready": False,
                "seatCount": 0,
                "availableCount": 0,
                "selectedCount": 0,
                "soldCount": 0,
                "availableSeats": [],
            }
        return {
            "ready": bool(payload.get("ready")),
            "seatCount": int(payload.get("seatCount") or 0),
            "availableCount": int(payload.get("availableCount") or 0),
            "selectedCount": int(payload.get("selectedCount") or 0),
            "selectedSeats": list(payload.get("selectedSeats") or []),
            "soldCount": int(payload.get("soldCount") or 0),
            "availableSeats": list(payload.get("availableSeats") or []),
        }

    async def _select_available_seats(self, inventory: dict[str, Any], needed: int) -> bool:
        seats = [seat for seat in list(inventory.get("availableSeats") or []) if "x" in seat and "y" in seat]
        if needed <= 0:
            return True
        if len(seats) < needed:
            return False

        center_x = sum(float(seat["x"]) for seat in seats) / len(seats)
        center_y = sum(float(seat["y"]) for seat in seats) / len(seats)
        rows: dict[str, list[dict[str, Any]]] = {}
        for seat in seats:
            rows.setdefault(str(seat.get("row") or ""), []).append(seat)
        for row in rows.values():
            row.sort(key=lambda seat: float(seat["x"]))

        groups: list[list[dict[str, Any]]] = []
        for row in rows.values():
            for start in range(0, len(row) - needed + 1):
                candidate = row[start : start + needed]
                if needed == 1 or all(
                    abs(float(candidate[index + 1]["x"]) - float(candidate[index]["x"])) <= 45
                    for index in range(len(candidate) - 1)
                ):
                    groups.append(candidate)
        if not groups:
            return False

        preference = str(self.config.vieshow.seat_preference or "center").lower()

        def score(group: list[dict[str, Any]]) -> tuple[float, float]:
            avg_x = sum(float(seat["x"]) for seat in group) / len(group)
            avg_y = sum(float(seat["y"]) for seat in group) / len(group)
            if preference == "front":
                return (avg_y, abs(avg_x - center_x))
            if preference == "back":
                return (-avg_y, abs(avg_x - center_x))
            return (abs(avg_x - center_x) + abs(avg_y - center_y), abs(avg_y - center_y))

        picked = min(groups, key=score)
        for seat in picked:
            await self._move_and_click(float(seat["x"]), float(seat["y"]), str(seat.get("path") or ""))
            await asyncio.sleep(0.03)
        self._report(f"Selected available VieShow seats: {', '.join(str(seat.get('id') or '') for seat in picked)}")
        return True

    async def _reload_seat_page(self) -> None:
        self._seat_refresh_count += 1
        if self._seat_refresh_count == 1 or self._seat_refresh_count % 10 == 0:
            self._report(f"No reservable seats yet; refreshing the seat map (attempt {self._seat_refresh_count}).")
        await self.cdp._send("Page.reload", REFRESH_RELOAD)  # noqa: SLF001
        await asyncio.sleep(self.timing.seat_refresh)

    async def _click_rules_continue(self) -> bool:
        await self.cdp.evaluate("window.scrollTo(0, document.body.scrollHeight); true;")
        ticked_at, self._rules_ticked_at = self._rules_ticked_at, None
        if await self._continue_after_change(ticked_at, "勾規定", tries=20, pause=0.05):
            return True
        self._report("Rules continue button not ready.")
        return False

    async def _set_select_index(self, dom_index: int, target_index: int) -> bool:
        changed = await self.cdp.evaluate(
            f"""
            (() => {{
              const all = Array.from(document.querySelectorAll('select'));
              if ({dom_index} < 0 || {dom_index} >= all.length) return false;
              const select = all[{dom_index}];
              if ({target_index} < 0 || {target_index} >= select.options.length) return false;
              select.selectedIndex = {target_index};
              select.dispatchEvent(new Event('input', {{ bubbles: true }}));
              select.dispatchEvent(new Event('change', {{ bubbles: true }}));
              return true;
            }})()
            """
        )
        return bool(changed)

    async def _select_general_full_ticket_count(self) -> bool:
        # The \u300c\u4e00\u822c\u7968\u7a2e\u300d header is a collapse toggle: clicking it blindly closes
        # the section when it is already open (e.g. starting on the ticket page).
        opened = await self.cdp.evaluate(OPEN_GENERAL_TICKET_SECTION_JS)
        if isinstance(opened, dict) and opened.get("clicked"):
            await asyncio.sleep(0.05)

        selects = list(await self.cdp.evaluate(READ_TICKET_SELECTS_JS) or [])
        if not selects:
            self._report("No ticket quantity selects found.")
            return False

        include_full = ["\u5168\u7968", "full"]
        include_general = ["\u4e00\u822c\u7968\u7a2e", "general"]
        exclude_words = [
            "\u512a\u5f85",
            "\u5b78\u751f",
            "\u8ecd\u8b66",
            "\u611b\u5fc3",
            "\u656c\u8001",
            "\u6703\u54e1",
            "\u5957\u7968",
            "bank",
            "privilege",
            "discount",
            "student",
            "senior",
            "love",
            "ishow",
        ]

        target: dict[str, Any] | None = None
        best_score = -10_000
        for item in selects:
            text_blob = " ".join([str(item.get("rowText") or ""), str(item.get("label") or "")]).lower()
            score = 0
            if _contains_any(text_blob, include_full):
                score += 20
            if _contains_any(text_blob, include_general):
                score += 12
            if any(word in text_blob for word in exclude_words):
                score -= 14
            if bool(item.get("visible")):
                score += 2
            # Promotional bundles can add many selects before the regular-ticket
            # accordion. Keep a small tie-break preference for earlier controls
            # without making a valid full-ticket select score below threshold.
            score -= min(int(item.get("domIndex") or 0), 3)
            if score > best_score:
                best_score = score
                target = item

        if not target or best_score < 10:
            self._report("Could not identify full-ticket dropdown.")
            return False

        desired_count = max(1, int(self.event.ticket_count or 2))
        target_index = None
        for option in list(target.get("options") or []):
            if _safe_int(str(option.get("text") or "")) == desired_count or _safe_int(str(option.get("value") or "")) == desired_count:
                target_index = int(option.get("index") or 0)
                break
        if target_index is None:
            self._report(f"Ticket count option not found: {desired_count}")
            return False

        dom_index = int(target.get("domIndex") or -1)
        if dom_index < 0:
            self._report("Invalid dropdown index for full ticket.")
            return False

        already_set = int(target.get("selectedIndex") or -1) == target_index
        if already_set and self._ticket_qty_ready:
            return True
        # Not ready but already showing the count: the browser restored the
        # form (history.back after an error page) without the page's change
        # handler, so its total is still 0 and "continue" stays disabled.
        # Setting it again fires the handler.
        changed_at = asyncio.get_running_loop().time()
        changed = await self._set_select_index(dom_index, target_index)
        if not changed:
            self._report("Failed to set full ticket quantity.")
            return False

        self._ticket_qty_ready = True
        self._qty_changed_at = changed_at
        self._report(f"Full ticket quantity already set, re-applied: {desired_count}" if already_set
                     else f"Selected full ticket quantity: {desired_count}")
        return True

    async def _settle_after_change(self, since: float) -> float:
        """Wait for the page to finish reacting to our last change.

        Changing the quantity, ticking the rules box or picking seats makes
        VieShow update the order (a request plus, sometimes, a loading
        overlay). A continue click sent during that is swallowed, and the
        retry only comes ``timing.continue_no_nav`` later, so wait for exactly
        that reaction and no longer. Only requests started by the change
        count, so an older long poll never holds us up. Returns the seconds
        spent waiting.
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + CHANGE_SETTLE_MAX_SECONDS
        await asyncio.sleep(0.03)  # let the change handler send its request
        while not self._stop_requested and loop.time() < deadline:
            # Always talk to Chrome first: the CDP connection only reads its
            # events (e.g. "request finished") while a command is in flight,
            # so polling the request table alone would never see it finish.
            try:
                info = await self._read_state()
            except Exception:
                info = {}
            if not self._requests_in_flight_since(since) and not bool((info or {}).get("hasBusyOverlay")):
                break
            await asyncio.sleep(0.02)
        return loop.time() - started

    async def _sleep_unless_stopped(self, seconds: float) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, seconds)
        while not self._stop_requested and loop.time() < deadline:
            await asyncio.sleep(min(0.1, deadline - loop.time()))

    async def _continue_after_change(self, since: float | None, what: str, **click_options: Any) -> bool:
        """Press continue once the page has reacted to the change made at ``since``."""
        waited = await self._settle_after_change(since) if since is not None else 0.0
        clicked = await self._click_continue_tracked(**click_options)
        if clicked and since is not None:
            gap = asyncio.get_running_loop().time() - since
            self._report(f"⏱ {what} → 按繼續：{gap:.2f} 秒（等頁面反應 {waited:.2f} 秒）")
        return clicked

    async def _run_state_machine(self) -> bool:
        while not self._stop_requested:
            info = await self._wait_page_ready(timeout=1.0)
            if not info:
                info = await self._read_state()
            url = str(info.get("url") or "")
            self._current_url = url
            state = self._state_from_url(url, str(info.get("state") or "unknown"))

            # VieShow answers a sold-out continue with a "no seats" popup on the
            # same page. Handle it the moment it shows instead of first sitting
            # out the "continue is pending" wait below.
            if (state in {"ticket_type", "seat_selection"} and self._continue_clicks
                    and url == self._continue_url and await self._click_no_seat_ok_if_present()):
                if state == "seat_selection":
                    await self._reload_seat_page()
                else:
                    await asyncio.sleep(0.02)
                continue

            # Bug fix: do not re-click "continue" while the page is navigating.
            # Skip the whole branch so a half-loaded seat map is not mistaken
            # for "no seats" and reloaded mid-submit.
            if state in {"booking_option", "booking_rules", "ticket_type", "seat_selection"} and await self._continue_pending(url, info):
                await asyncio.sleep(0.05)
                continue

            if state != self._last_state:
                previous = self._last_state
                self._last_state = state
                if state == "ticket_type" and previous:
                    # Came back from another page (e.g. an error page and
                    # history.back): the old "count is set" no longer holds.
                    self._ticket_qty_ready = False
                self._report(f"State: {state}")
                self._report_step_time(previous, state)

            if state == "blocked":
                # Stop instead of reloading: hammering a deny/challenge page
                # only extends the block. The user must clear it by hand.
                reason = str(info.get("blockedReason") or "blocked")
                self.blocked_reason = reason
                self._report(f"偵測到威秀阻擋或驗證頁（{reason}），已停止重整，請手動處理後再重新開始。")
                return False
            if state == "site_error":
                await self._recover_from_site_error()
                continue
            self._site_error_count = 0
            if state == "ticket_showtime" and "movie=" in url.lower():
                self._showtime_url = url.split("#", 1)[0]
            if state in {"ticket_showtime", "booking_option", "booking_rules"}:
                self._ticket_qty_ready = False

            if state == "ticket_showtime":
                if not await self._wait_for_sale_window():
                    continue
                if await self._click_no_seat_ok_if_present():
                    await asyncio.sleep(self.timing.showtime_retry)
                    continue
                token = await self._arm_navigation_probe()
                clicked_at = asyncio.get_running_loop().time()
                if not await self._click_showtime():
                    if self._showtime_url and "movie=" not in url.lower():
                        # Landed on a bare ticket.aspx (e.g. after an error
                        # page): it never lists showtimes, so go back to the movie.
                        self._report("場次頁少了電影參數，回到原本的場次頁。")
                        await self.cdp._send("Page.navigate", {"url": self._showtime_url})  # noqa: SLF001
                        await asyncio.sleep(self.timing.showtime_retry)
                        continue
                    self._report("場次尚未開放，重整頁面後重試。")
                    await self.cdp._send("Page.reload", REFRESH_RELOAD)  # noqa: SLF001
                    await asyncio.sleep(self.timing.showtime_retry)
                    continue
                if self._first_click_at is None:
                    self._first_click_at = asyncio.get_running_loop().time()
                await asyncio.sleep(0.02)
                await self._close_dialog_if_present()
                # Move on the moment the page starts leaving instead of a fixed wait.
                if not await self._wait_navigation(token, self.timing.after_showtime_click, since=clicked_at):
                    self._report("點了場次但頁面沒有換頁，重新點一次。")
                continue

            if state == "booking_option":
                if await self._has_rules_checkbox():
                    self._report("Detected rules controls on booking.aspx, switching to rules step.")
                    await self._agree_rules_then_continue()
                    continue

                clicked = await self._click_booking_option_top()
                if not clicked:
                    await asyncio.sleep(0.06)
                    continue

                for _ in range(15):
                    await asyncio.sleep(0.04)
                    if await self._has_rules_checkbox():
                        self._report("Rules page appeared after payment option click.")
                        await self._agree_rules_then_continue()
                        break
                await asyncio.sleep(0.03)
                continue

            if state == "booking_rules":
                await self._agree_rules_then_continue()
                continue

            if state == "ticket_type":
                # Checked every round: the page first lands on a bare URL and
                # only then settles on the one with txtSessionId.
                await self._remember_ticket_page(url)
                if await self._click_no_seat_ok_if_present():
                    await asyncio.sleep(0.02)
                    continue

                done = self._ticket_qty_ready
                if not done:
                    done = await self._select_general_full_ticket_count()
                if done:
                    changed_at, self._qty_changed_at = self._qty_changed_at, None
                    if self._no_seat_at is not None:
                        # Sold out: re-press on a steady beat counted from the
                        # last press, not "as fast as the popup comes back".
                        self._no_seat_at = None
                        await self._sleep_unless_stopped(
                            self._continue_sent_at + self.timing.soldout_retry - asyncio.get_running_loop().time()
                        )
                        if self._stop_requested:
                            break
                    if not await self._continue_after_change(changed_at, "選數量"):
                        if self._continue_disabled:
                            self._ticket_qty_ready = False
                            self._report("票種頁「繼續」是灰的（頁面沒算到張數），重新選數量。")
                        else:
                            self._report("Ticket type page: continue button not clickable yet.")
                await asyncio.sleep(0.05)
                continue

            if state == "seat_selection":
                if await self._click_no_seat_ok_if_present():
                    await self._reload_seat_page()
                    continue
                if "seat_gap" not in self._alerted:
                    try:
                        gap_message = await self.cdp.evaluate(READ_SEAT_GAP_POPUP_JS)
                    except Exception:
                        gap_message = ""  # an alert check must never stop the run
                    if gap_message:
                        chosen = (await self._read_seat_inventory()).get("selectedSeats") or []
                        await self._alert_once(
                            "seat_gap",
                            "選位被威秀擋下，需要手動處理",
                            f"威秀提示：{gap_message}\n"
                            f"目前選的座位：{', '.join(chosen) or '未讀取'}\n"
                            "機器人不會自己換座位，會繼續按「繼續」。請到控制台按停止，"
                            "在 Chrome 按 OK、換一個不會留單個空位的座位，再自己按繼續。",
                        )

                inventory = await self._read_seat_inventory()
                if not bool(inventory.get("ready")):
                    self._seat_map_wait_count += 1
                    if self._seat_map_wait_count >= 10:
                        self._seat_map_wait_count = 0
                        await self._reload_seat_page()
                    else:
                        await asyncio.sleep(0.1)
                    continue

                self._seat_map_wait_count = 0
                required = max(1, int(self.event.ticket_count or 1))
                selected_count = int(inventory.get("selectedCount") or 0)
                available_count = int(inventory.get("availableCount") or 0)
                seats_picked_at = None
                if selected_count < required and selected_count + available_count >= required:
                    seats_picked_at = asyncio.get_running_loop().time()
                    await self._select_available_seats(inventory, required - selected_count)
                    inventory = await self._read_seat_inventory()
                    selected_count = int(inventory.get("selectedCount") or 0)

                if selected_count < required:
                    await self._reload_seat_page()
                    continue

                self._seat_refresh_count = 0
                self.notification_details = (
                    f"座位頁已選數量：{selected_count}\n"
                    f"選取座位：{', '.join(inventory.get('selectedSeats') or []) or '未讀取座號，請查看原瀏覽器'}"
                )
                if not await self._continue_after_change(seats_picked_at, "選座位"):
                    self._report("Seat page: continue button not clickable yet.")
                await asyncio.sleep(0.05)
                continue

            if state == "login_required":
                if not await self._login_ishow():
                    return False
                await asyncio.sleep(1.0)
                continue

            if state == "order_confirm":
                # Hand-off point: never log in, fill buyer data or pay here.
                needs_login = str(info.get("state") or "") == "login_required"
                message = "已保留座位，請登入後付款" if needs_login else "已保留座位，請在瀏覽器完成付款"
                self.last_success_info = message
                details = str(getattr(self, "notification_details", "") or "")
                self.notification_details = f"{message}\n{details}".strip()
                self._report(f"{message}（已到 OrderConfirm，接手流程結束，不會自動登入或付款）")
                return True

            await self._close_dialog_if_present()
            await asyncio.sleep(0.08)

        return False

    async def _recover_from_site_error(self) -> None:
        """Back off, then return to the showtime page after a VieShow error page."""
        delay = self.timing.site_error_delay(self._site_error_count)
        self._site_error_count += 1
        target = self._showtime_url
        self._report(
            f"威秀網站回傳錯誤頁（第 {self._site_error_count} 次），{delay:.0f} 秒後"
            + ("回到場次頁重試。" if target else "返回上一頁重試。")
        )
        waited = 0.0
        while waited < delay and not self._stop_requested:
            await asyncio.sleep(0.5)
            waited += 0.5
        if self._stop_requested:
            return
        if target:
            await self.cdp._send("Page.navigate", {"url": target})  # noqa: SLF001
        else:
            await self.cdp.evaluate("history.back()")
        await asyncio.sleep(self.timing.showtime_retry)

    async def _agree_rules_then_continue(self) -> bool:
        """Tick the rules box, and only press continue once it is really ticked.

        Pressing continue on an unticked box submits nothing but used to arm
        the continue wait, costing seconds; retry the tick instead.
        """
        if not await self._click_rules_agree():
            await asyncio.sleep(self.timing.rules_retry)
            return False
        clicked = await self._click_rules_continue()
        await asyncio.sleep(0.03)
        return clicked

    def _report_step_time(self, previous: str, state: str) -> None:
        now = asyncio.get_running_loop().time()
        started = self._state_changed_at
        self._state_changed_at = now
        if not previous or started is None:
            return
        label = lambda key: STATE_LABEL.get(key, key)  # noqa: E731
        line = f"⏱ {label(previous)} → {label(state)}：{now - started:.2f} 秒"
        if previous == "ticket_type" and self._continue_last_click > 0:
            # How long VieShow took to answer the last continue click.
            line += f"（最後一次按繼續後 {now - self._continue_last_click:.2f} 秒換頁）"
        self._report(line)
        if state == "order_confirm" and self._first_click_at is not None:
            self._report(f"⏱ 從點場次到付款頁共 {now - self._first_click_at:.2f} 秒")

    async def _ensure_page_visible(self) -> None:
        """Raise the Chrome window when the tab is hidden (minimized/occluded).

        Chrome stops acknowledging Input.dispatchMouseEvent on hidden pages, so
        every click would stall. Minimize-then-restore forces it to the front.
        """
        try:
            state = await self.cdp.evaluate("document.visibilityState")
            if state != "hidden":
                return
            win = await self.cdp._send("Browser.getWindowForTarget", {})  # noqa: SLF001
            window_id = (win or {}).get("windowId")
            if window_id is None:
                return
            original = str(((win or {}).get("bounds") or {}).get("windowState") or "normal")
            restore = original if original in {"maximized", "fullscreen"} else "normal"
            for window_state in ("minimized", restore):
                await self.cdp._send(  # noqa: SLF001
                    "Browser.setWindowBounds",
                    {"windowId": window_id, "bounds": {"windowState": window_state}},
                )
                await asyncio.sleep(0.3)
            await self.cdp._send("Page.bringToFront", {})  # noqa: SLF001
            self._report("Chrome 視窗被遮住或最小化，已自動叫回前景。")
        except Exception:
            pass

    async def run(self) -> bool:
        takeover = self.config.vieshow.takeover
        cdp_url = takeover.resolved_cdp_url()
        page_filter = takeover.page_url_substring or "vscinemas.com.tw"
        changed = self.timing.changed()
        if changed:
            self._report("速度設定（與預設不同）：" + "、".join(f"{key}={value:g}s" for key, value in changed.items()))
        self._report(f"Attach CDP: {cdp_url}")
        target = await self.cdp.connect(cdp_url=cdp_url, page_url_substring=page_filter)
        self._report(f"Attached tab: {target.url}")
        try:
            await self.cdp._send("Page.enable", {})  # noqa: SLF001
            self.cdp.event_listener = self._on_cdp_event
            await self.cdp._send("Network.enable", {})  # noqa: SLF001
        except CDPError:
            pass
        await self._ensure_page_visible()
        while not self._stop_requested:
            try:
                return await self._run_state_machine()
            except CDPError as exc:
                if self._stop_requested:
                    return False
                self._report(f"CDP stalled ({exc}); recovering the VieShow page.")
                await self._ensure_page_visible()
                try:
                    await self.cdp._send("Page.handleJavaScriptDialog", {"accept": True})  # noqa: SLF001
                    self._report("Accepted the blocking VieShow dialog.")
                except CDPError:
                    pass
                try:
                    await self.cdp._send("Page.reload", {"ignoreCache": True})  # noqa: SLF001
                    self._report("Reloaded the VieShow page after a CDP stall.")
                except CDPError as reload_exc:
                    self._report(f"Page reload failed ({reload_exc}); reconnecting to Chrome.")
                    await self.cdp.close()
                    target = await self.cdp.connect(cdp_url=cdp_url, page_url_substring=page_filter)
                    self._report(f"Reattached tab: {target.url}")
                    try:
                        await self.cdp._send("Page.enable", {})  # noqa: SLF001
                        self.cdp.event_listener = self._on_cdp_event
                        await self.cdp._send("Network.enable", {})  # noqa: SLF001
                    except CDPError:
                        pass
                self._last_state = ""
                self._ticket_qty_ready = False
                await asyncio.sleep(CDP_RECOVERY_DELAY_SECONDS)
        return False


__all__ = ["VieShowTakeoverV3", "read_showtime_options"]
