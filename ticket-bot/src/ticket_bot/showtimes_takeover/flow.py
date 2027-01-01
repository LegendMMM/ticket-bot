"""ShowTimes takeover flow with guarded automatic seat selection."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
import re
from typing import Any, Callable
from urllib.parse import urlparse

from ticket_bot.browser.cdp_takeover import CDPError, CDPTakeoverEngine
from ticket_bot.showtimes_takeover.coordination import SeatCoordinator
from ticket_bot.config import (
    AppConfig,
    EventConfig,
    SessionConfig,
    normalize_showtimes_seat_anchor,
    normalize_showtimes_seat_selection_mode,
)

logger = logging.getLogger(__name__)


TAIPEI_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Taipei")


# Longest single sleep before the sale, so stop requests and login checks still run.
PRESALE_WAIT_STEP_SECONDS = 1.0
# The page compares its own clock with the opening time; click just after it, never before.
SALE_OPEN_MARGIN_SECONDS = 0.005
# The site refused a click without saying when the sale opens: ask again this often.
PRESALE_UNKNOWN_RETRY_SECONDS = 1.0
PRESALE_MODAL_SETTLE_SECONDS = 0.03
SEAT_RELEASE_RETRY_SECONDS = 0.2
SEAT_STALE_REFRESH_SECONDS = 1.0
EVENT_RESTORE_RETRY_SECONDS = 2.0
EVENT_RESTORE_SCAN_SECONDS = 0.05
SHOWTIME_RETRY_DELAY_SECONDS = SEAT_RELEASE_RETRY_SECONDS
CDP_RECOVERY_DELAY_SECONDS = 1.0
CDP_MAX_RECOVERY_ATTEMPTS = 3
# Stalls further apart than this are separate problems and get a fresh set of attempts.
CDP_RECOVERY_RESET_SECONDS = 60.0
# The site is still working on a request: only look, and tell the user after this long.
PROCESSING_SCAN_SECONDS = 0.2
WAIT_NOTICE_SECONDS = 60.0
# Pause after the site itself reported a failed connection: 1, 2, 4, then 5 seconds.
CONNECTION_RETRY_MAX_SECONDS = 5.0
# The seat page forgot how many tickets were ordered (its counter says "1 / 0").
TICKET_COUNT_LOST_GRACE_SECONDS = 1.0
TICKET_COUNT_LOST_RETRY_SECONDS = 5.0
TICKET_NEXT_RETRY_SECONDS = 30.0
CONCESSIONS_NEXT_RETRY_SECONDS = 45.0
CONFIRM_ORDER_STABILITY_SECONDS = 3.0
CONFIRM_ORDER_SCAN_SECONDS = 0.2
RECOVERABLE_CDP_ERRORS = (CDPError, EOFError, ConnectionError, asyncio.IncompleteReadError)


SHOWTIMES_TICKETING_URL = "https://www.showtimes.com.tw/ticketing"


# The seat page counter is an element of its own that reads "0 / 2" (spaces around the
# slash). Never search the page text for it: the date there, "01/01" or "01/07", looks
# the same and was taken for the number of tickets.
_REQUIRED_COUNT_JS = """const requiredFromPage = Array.from(document.querySelectorAll("span,div,p,strong,b"))
    .map((node) => /^(\\d{1,2})\\s+\\/\\s+(\\d{1,2})$/.exec(String(node.textContent || "").trim()))
    .filter((found) => found && Number(found[1]) <= Number(found[2]) && Number(found[2]) <= 10)
    .map((found) => Number(found[2]))[0] || 0;"""


# A dismissed dialog stays in the DOM while it fades out (forever in a window that
# draws no frames). It is not a new message and must never be read as one.
_CLOSING_DIALOG_JS = """const closing = (node) => {
    const holder = node.closest ? node.closest("[data-state]") : null;
    const own = node.getAttribute("data-state") || (holder && holder.getAttribute("data-state"));
    if (own) return own === "closed";
    // A wrapper around the dialog: closing when what it holds is closing.
    const inner = Array.from(node.querySelectorAll ? node.querySelectorAll("[data-state]") : [])
      .map((child) => child.getAttribute("data-state"));
    return inner.includes("closed") && !inner.includes("open");
  };"""


READ_PAGE_STATE_JS = """
(() => {
  const url = String(location.href || "");
  const readyState = String(document.readyState || "");
  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(url)) {
    return { state: "confirm_order", url, readyState };
  }

  let state = "unknown";
  if (/\\/ticketing\\/cart\\/selectConcessions/i.test(url)) state = "select_concessions";
  else if (/\\/ticketing\\/cart\\/selectSeats/i.test(url)) state = "select_seats";
  else if (/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(url)) state = "select_ticket_types";
  else if (/\\/ticketing\\/selectEvents\\//i.test(url)) state = "select_events";
  else if (/showtimes\\.com\\.tw\\/ticketing/i.test(url)) {
    const text = String((document.body && (document.body.innerText || document.body.textContent)) || "")
      .replace(/\\s+/g, " ")
      .trim();
    if (/\\b\\d{1,2}:\\d{2}\\b/.test(text)) state = "select_events";
  }

  // Login wall, wherever it shows up: a login URL, or a visible password box.
  let authGate = /\\/(?:login|signin|sign-in)(?:[\\/?#]|$)/i.test(String(location.pathname || ""));
  if (!authGate) {
    for (const node of document.querySelectorAll("input[type='password']")) {
      const rect = node.getBoundingClientRect();
      const style = window.getComputedStyle(node);
      if (rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden") {
        authGate = true;
        break;
      }
    }
  }

  return {
    state,
    url,
    readyState,
    authGate,
  };
})()
"""


READ_SHOWTIME_BUTTONS_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };

  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const clickTargetOf = (node) => {
    let current = node;
    let handlerTarget = null;
    while (current && current !== document.body) {
      if (
        typeof current.onclick === "function"
        || current.matches("button,a,[role='button'],[onclick]")
      ) {
        handlerTarget = current;
        break;
      }
      current = current.parentElement;
    }
    const fallbackTarget = node.closest(".cursor-pointer,[class*='cursor']");
    return handlerTarget || fallbackTarget || node;
  };
  const timeRe = /^\\d{1,2}:\\d{2}$/;

  const candidates = [];
  const seen = new Set();
  const pool = document.querySelectorAll("button,a,div,span,p,strong,h3,h4");
  for (const node of pool) {
    if (!isVisible(node)) continue;
    const text = textOf(node);
    if (!timeRe.test(text)) continue;

    const target = clickTargetOf(node);
    if (!isVisible(target)) continue;
    if (target.disabled || target.getAttribute("aria-disabled") === "true") continue;

    const rect = target.getBoundingClientRect();
    const key = `${text}|${Math.round(rect.top)}|${Math.round(rect.left)}`;
    if (seen.has(key)) continue;
    seen.add(key);

    candidates.push({
      optionId: String(candidates.length),
      text,
      value: text,
      label: textOf(target),
      x: rect.left + rect.width / 2,
      y: rect.top + rect.height / 2,
      top: rect.top,
      left: rect.left,
    });
  }

  candidates.sort((a, b) => (a.top - b.top) || (a.left - b.left));
  return candidates;
})()
"""


CLICK_SHOWTIME_JS_TEMPLATE = """
(() => {
  if (!/\\/ticketing\\/selectEvents\\//i.test(String(location.pathname || ""))) {
    return { clicked: false, reason: "route-changed" };
  }
  const targetId = __TARGET_ID__;
  const targetText = __TARGET_TEXT__;
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style)
      && style.display !== "none"
      && style.visibility !== "hidden"
      && Number(style.opacity || "1") >= 0.05;
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const clickTargetOf = (node) => {
    let current = node;
    let handlerTarget = null;
    while (current && current !== document.body) {
      if (
        typeof current.onclick === "function"
        || current.matches("button,a,[role='button'],[onclick]")
      ) {
        handlerTarget = current;
        break;
      }
      current = current.parentElement;
    }
    const fallbackTarget = node.closest(".cursor-pointer,[class*='cursor']");
    return handlerTarget || fallbackTarget || node;
  };
  const timeRe = /^\\d{1,2}:\\d{2}$/;
  const candidates = [];
  const seen = new Set();
  for (const node of document.querySelectorAll("button,a,div,span,p,strong,h3,h4")) {
    if (!isVisible(node)) continue;
    const text = textOf(node);
    if (!timeRe.test(text)) continue;
    const target = clickTargetOf(node);
    if (!isVisible(target)) continue;
    if (target.disabled || target.getAttribute("aria-disabled") === "true") continue;
    const rect = target.getBoundingClientRect();
    const key = text + "|" + Math.round(rect.top) + "|" + Math.round(rect.left);
    if (seen.has(key)) continue;
    seen.add(key);
    candidates.push({
      optionId: String(candidates.length),
      text,
      node: target,
    });
  }
  let match = candidates.find(
    (item) => item.optionId === targetId && item.text === targetText
  ) || null;
  if (!match && targetText) {
    const textMatches = candidates.filter((item) => item.text === targetText);
    if (textMatches.length === 1) match = textMatches[0];
  }
  if (!match) return { clicked: false, reason: "target-missing" };
  match.node.click();
  return {
    clicked: true,
    reason: "clicked",
    optionId: match.optionId,
    text: match.text,
  };
})()
"""


# Shared row scanner: READ and SET must enumerate rows identically so a rowId
# from READ points at the same product in SET.  Plus detection is strict so
# words such as "加購" never count as a quantity button.
TICKET_ROW_SCAN_JS = """
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style)
      && style.display !== "none"
      && style.visibility !== "hidden"
      && Number(style.opacity || "1") >= 0.05;
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const hasIcon = (node, name) => {
    const selector = name === "plus"
      ? "svg.lucide-plus,svg[data-lucide='plus'],[class~='lucide-plus']"
      : "svg.lucide-minus,svg[data-lucide='minus'],[class~='lucide-minus']";
    return Boolean(node && node.querySelector && node.querySelector(selector));
  };
  const ariaOf = (node) => String((node && node.getAttribute && node.getAttribute("aria-label")) || "")
    .trim().toLowerCase();
  const isPlus = (node) => {
    const text = textOf(node).toLowerCase();
    const aria = ariaOf(node);
    return /^\\+$/.test(text)
      || /^(?:add|plus|increase|\\u589e\\u52a0|\\u52a0\\u4e00)$/.test(text)
      || /^(?:add|plus|increase|\\u589e\\u52a0|\\u52a0\\u4e00)$/.test(aria)
      || hasIcon(node, "plus");
  };
  const isMinus = (node) => {
    const text = textOf(node).toLowerCase();
    const aria = ariaOf(node);
    return /^[-\\u2212]$/.test(text)
      || /^(?:minus|remove|decrease|\\u6e1b\\u5c11|\\u6e1b\\u4e00)$/.test(text)
      || /^(?:minus|remove|decrease|\\u6e1b\\u5c11|\\u6e1b\\u4e00)$/.test(aria)
      || hasIcon(node, "minus");
  };
  const scanRows = () => {
    const found = [];
    const seen = new Set();
    const plusButtons = Array.from(document.querySelectorAll("button"))
      .filter((node) => isVisible(node) && isPlus(node));
    for (const plus of plusButtons) {
      const rect = plus.getBoundingClientRect();
      const key = `${Math.round(rect.top)}:${Math.round(rect.left)}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const container = plus.closest("[data-slot='card'],article,li,tr,.card,.ticket,.ticket-item")
        || (plus.parentElement && plus.parentElement.parentElement)
        || plus.parentElement;
      if (!container || !isVisible(container)) continue;
      const controls = plus.parentElement || container;
      const buttons = Array.from(controls.querySelectorAll("button")).filter(isVisible);
      const minus = buttons.find(isMinus) || null;
      const qtyNode = Array.from(controls.querySelectorAll("div,span,p,strong,b,input")).find(
        (node) => /^\\d+$/.test(textOf(node))
      ) || null;
      const qty = qtyNode ? Number(textOf(qtyNode)) : -1;
      const label = textOf(container);
      // Strip only the trailing quantity controls ("- 0 +" / "0"); a plain
      // replace() would also eat digits inside the price ("$750" -> "$75").
      const controlsText = controls === container ? "" : textOf(controls);
      const identity = (controlsText && label.endsWith(controlsText)
        ? label.slice(0, label.length - controlsText.length)
        : label.replace(/\\s+[-+\\u2212]?\\s*\\d+\\s*[-+\\u2212]?$/, "")
      ).trim().replace(/^[\\u2715\\u00d7xX]\\s*\\d+\\s+/, "") || label;
      found.push({
        rowId: found.length,
        plus,
        minus,
        label,
        identity,
        quantity: Number.isFinite(qty) ? qty : -1,
        rect,
      });
    }
    return found;
  };
"""


# The ticket page can split its products over tabs. With bundles on sale it opens on
# 電影套票 and keeps 全票 behind 一般票種, so the wanted ticket is not on the screen yet.
TICKET_TAB_GENERAL = "一般票種"
TICKET_TAB_BUNDLE = "電影套票"
TICKET_TAB_SCAN_JS = """
  const ticketTabs = () => {
    const known = ["電影套票", "一般票種", "銀行優惠", "票券兌換", "員工預留"];
    const tabs = Array.from(document.querySelectorAll("button"))
      .filter((node) => isVisible(node) && known.includes(textOf(node)));
    return tabs.length > 1 ? tabs : [];
  };
  const isActiveTab = (node) => /(^|\\s)text-white(\\s|$)/.test(String((node && node.className) || ""));
"""


READ_TICKET_TABS_JS = """
(() => {
  if (!/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(String(location.pathname || ""))) return { tabs: [], active: "" };
__ROW_SCAN__
__TAB_SCAN__
  const tabs = ticketTabs();
  const active = tabs.find(isActiveTab);
  return { tabs: tabs.map(textOf), active: active ? textOf(active) : "" };
})()
""".replace("__ROW_SCAN__", TICKET_ROW_SCAN_JS).replace("__TAB_SCAN__", TICKET_TAB_SCAN_JS)


OPEN_TICKET_TAB_JS_TEMPLATE = """
(async () => {
  if (!/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(String(location.pathname || ""))) return { opened: false };
__ROW_SCAN__
__TAB_SCAN__
  const label = __LABEL__;
  const find = () => ticketTabs().find((node) => textOf(node) === label);
  const tab = find();
  if (!tab) return { opened: false };
  if (isActiveTab(tab)) return { opened: true };
  await new Promise((resolve) => {
    const observer = new MutationObserver(() => {
      if (!isActiveTab(find())) return;
      observer.disconnect();
      resolve();
    });
    observer.observe(document.body, { attributes: true, childList: true, subtree: true });
    tab.click();
    setTimeout(() => { observer.disconnect(); resolve(); }, 250);
  });
  return { opened: true };
})()
""".replace("__ROW_SCAN__", TICKET_ROW_SCAN_JS).replace("__TAB_SCAN__", TICKET_TAB_SCAN_JS)


# When a showtime sells only bundles, the site can open the ticket page on 一般票種 (empty)
# and, with a single kind on sale, draw no tab bar. 「無可選擇的票種」 then stays forever, also
# after a reload. Ask the page's own tab state for 電影套票, as its tab button would.
OPEN_HIDDEN_BUNDLE_TAB_JS = """
(async () => {
  if (!/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(String(location.pathname || ""))) return { opened: false };
  const findEmpty = () => Array.from(document.querySelectorAll("p"))
    .find((node) => String(node.textContent || "").trim() === "無可選擇的票種");
  const empty = findEmpty();
  if (!empty) return { opened: false };
  const key = Object.keys(empty).find((name) => name.startsWith("__reactFiber"));
  let fiber = key ? empty[key] : null;
  while (fiber && !Array.isArray((fiber.memoizedProps || {}).ticketTypes)) fiber = fiber.return;
  if (!fiber) return { opened: false };
  const bundle = fiber.memoizedProps.ticketTypes.some((type) => type && type.isPackageTicket
    && !type.isVoucherTicket && !type.isBankTicket && !type.isCoBrandTicket);
  if (!bundle) return { opened: false };
  let hook = fiber.memoizedState;
  while (hook && !(hook.memoizedState === "ticket" && hook.queue && typeof hook.queue.dispatch === "function")) {
    hook = hook.next;
  }
  if (!hook) return { opened: false };
  hook.queue.dispatch("package");
  for (let i = 0; i < 25 && findEmpty(); i += 1) await new Promise((resolve) => setTimeout(resolve, 10));
  return { opened: !findEmpty() };
})()
"""


# Some bundles open a meal chooser instead of counting up. Accept it only when the
# site already lets us (nothing left to choose); a real choice is the user's.
ANSWER_MEAL_CHOOSER_JS = """
(() => {
__ROW_SCAN__
  const buttons = Array.from(document.querySelectorAll("button")).filter(isVisible);
  const confirm = buttons.find((node) => /^(確認加入|確認選擇|請完成選擇)$/.test(textOf(node)));
  if (!confirm) return { open: false };
  if (!confirm.disabled && textOf(confirm) !== "請完成選擇") {
    confirm.click();
    return { open: true, accepted: true };
  }
  let scope = confirm.parentElement;
  let cancel = null;
  while (scope && !cancel) {
    cancel = Array.from(scope.querySelectorAll("button")).find((node) => textOf(node) === "取消") || null;
    scope = scope.parentElement;
  }
  if (cancel) cancel.click();
  return { open: true, accepted: false };
})()
""".replace("__ROW_SCAN__", TICKET_ROW_SCAN_JS)


READ_TICKET_ROWS_JS = """
(() => {
  if (!/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(String(location.pathname || ""))) return [];
__ROW_SCAN__
  const rows = scanRows().map((row) => {
    const minusRect = row.minus ? row.minus.getBoundingClientRect() : null;
    return {
      rowId: String(row.rowId),
      label: row.label,
      identity: row.identity,
      quantity: row.quantity,
      plus: {
        x: row.rect.left + row.rect.width / 2,
        y: row.rect.top + row.rect.height / 2,
      },
      minus: minusRect ? {
        x: minusRect.left + minusRect.width / 2,
        y: minusRect.top + minusRect.height / 2,
      } : null,
      top: row.rect.top,
      left: row.rect.left,
    };
  });
  rows.sort((a, b) => (a.top - b.top) || (a.left - b.left));
  return rows;
})()
""".replace("__ROW_SCAN__", TICKET_ROW_SCAN_JS)


SET_TICKET_QUANTITY_JS_TEMPLATE = """
(async () => {
  if (!/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(String(location.pathname || ""))) {
    return { changed: false, reason: "route-changed", quantity: -1 };
  }
  const rowId = __ROW_ID__;
  const target = __TARGET_COUNT__;
  const expectedIdentity = __EXPECTED_IDENTITY__;
__ROW_SCAN__
  // Resolve by identity first: if the page re-rendered or reordered, the
  // index may now point at another product and must never be clicked.
  const findRow = () => {
    const rows = scanRows();
    if (!expectedIdentity) return rows[rowId] || null;
    const byIndex = rows[rowId];
    if (byIndex && byIndex.identity === expectedIdentity) return byIndex;
    const matches = rows.filter((row) => row.identity === expectedIdentity);
    return matches.length === 1 ? matches[0] : null;
  };

  let changed = false;
  let row = findRow();
  if (!row) {
    return { changed: false, reason: "row-mismatch", quantity: -1, target };
  }
  let quantity = row.quantity;
  if (quantity >= 0 && quantity !== target) {
    const control = quantity < target ? row.plus : row.minus;
    if (control && !control.disabled && control.getAttribute("aria-disabled") !== "true") {
      const before = quantity;
      quantity = await new Promise((resolve) => {
        let settled = false;
        const finish = () => {
          if (settled) return;
          const currentRow = findRow();
          const current = currentRow ? currentRow.quantity : -1;
          if (current === before) return;
          settled = true;
          observer.disconnect();
          resolve(current);
        };
        const observer = new MutationObserver(finish);
        observer.observe(document.body, {
          attributes: true,
          characterData: true,
          childList: true,
          subtree: true,
        });
        control.click();
        finish();
        setTimeout(() => {
          if (settled) return;
          settled = true;
          observer.disconnect();
          const currentRow = findRow();
          resolve(currentRow ? currentRow.quantity : -1);
        }, 250);
      });
      changed = quantity !== before && quantity >= 0;
    }
  }
  return {
    changed,
    reason: quantity === target ? "ready" : "quantity-mismatch",
    quantity,
    target,
  };
})()
""".replace("__ROW_SCAN__", TICKET_ROW_SCAN_JS)


READ_AUTH_GATE_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style) && style.display !== "none" && style.visibility !== "hidden";
  };
  const password = Array.from(document.querySelectorAll("input[type='password']")).find(isVisible);
  if (!password) return { active: false };
  const scope = password.closest("form,[role='dialog'],.modal,[class*='dialog'],[class*='modal']")
    || password.parentElement
    || document.body;
  const text = String(scope.innerText || scope.textContent || "").replace(/\\s+/g, " ").trim();
  return {
    active: /(登入|登錄|login|sign in)/i.test(text),
    message: text.slice(0, 160),
  };
})()
"""


READ_HEADER_LOGIN_JS = r"""
(() => {
  const isVisible = (node) => {
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style) && style.display !== "none" && style.visibility !== "hidden";
  };
  const buttons = Array.from(document.querySelectorAll("header button")).filter(isVisible);
  const textOf = (node) => String(node.innerText || node.textContent || "").replace(/\s+/g, " ").trim();
  const login = buttons.find((node) => /^(登入|會員登入|login|log in|sign in)$/i.test(textOf(node)));
  if (!login) {
    // Logged in, the same spot shows a person icon with the member's name (never read out here).
    return { status: buttons.some((node) => node.querySelector("svg.lucide-user")) ? "logged_in" : "unknown" };
  }
  const rect = login.getBoundingClientRect();
  const x = rect.left + rect.width / 2;
  const y = rect.top + rect.height / 2;
  const top = document.elementFromPoint(x, y);
  if (!top || !login.contains(top)) return { status: "covered" };
  return { status: "logged_out", x, y };
})()
"""


READ_LOGIN_SUBMIT_JS = r"""
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style) && style.display !== "none" && style.visibility !== "hidden";
  };
  const password = Array.from(document.querySelectorAll("input[type='password']")).find(isVisible);
  if (!password) return { found: false, reason: "no-password-box" };
  let autofilled = false;
  try { autofilled = password.matches(":-webkit-autofill"); } catch (_error) { autofilled = false; }
  // Chrome hides an autofilled value from scripts until a real click, so accept either sign.
  if (!password.value && !autofilled) return { found: false, reason: "password-empty" };
  const scope = password.closest("form,[role='dialog'],.modal,[class*='dialog'],[class*='modal']")
    || document.body;
  const textOf = (node) => String(node.innerText || node.textContent || node.value || "")
    .replace(/\s+/g, " ").trim();
  const button = Array.from(scope.querySelectorAll("button,input[type='submit'],[role='button']"))
    .filter(isVisible)
    .find((node) => /^(登入會員|會員登入|登入|登錄|log ?in|sign ?in)$/i.test(textOf(node)));
  if (!button) return { found: false, reason: "no-login-button" };
  if (button.disabled || button.getAttribute("aria-disabled") === "true") {
    return { found: false, reason: "login-button-disabled" };
  }
  // The button stays enabled before Cloudflare's human check passes; pressing then only fails.
  const captcha = document.querySelector("input[name='cf-turnstile-response']");
  if (captcha && !captcha.value) return { found: false, reason: "captcha-pending" };
  button.scrollIntoView({ block: "center", inline: "center" });
  const rect = button.getBoundingClientRect();
  return {
    found: true,
    label: textOf(button),
    x: rect.left + rect.width / 2,
    y: rect.top + rect.height / 2,
  };
})()
"""


READ_PRESALE_CLOSE_BUTTON_JS = r"""
(() => {
  const pathname = String(location.pathname || "");
  if (/\/ticketing\/cart\/confirmOrder/i.test(pathname)) return null;
  if (!/\/ticketing\/selectEvents\//i.test(pathname)) return null;
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\s+/g, " ")
    .trim();
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style) && style.display !== "none" && style.visibility !== "hidden";
  };
  const presalePattern = /(\u5c1a\u672a\u958b\u653e\u552e\u7968|\u5c1a\u672a\u958b\u653e\u8cfc\u7968|\u5c1a\u672a\u958b\u8ce3|\u672a\u958b\u653e\u552e\u7968|\u5f8c\u518d\u5617\u8a66\u8a02\u7968)/i;
  const dialogSelectors = ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  __CLOSING_DIALOG__
  const scope = Array.from(document.querySelectorAll(dialogSelectors))
    .find((node) => isVisible(node) && !closing(node) && presalePattern.test(textOf(node)));
  if (!scope) return null;
  const message = textOf(scope);
  const button = Array.from(scope.querySelectorAll("button,a,[role='button']")).find((node) => {
    if (!isVisible(node) || node.disabled || node.getAttribute("aria-disabled") === "true") return false;
    return /^(\u95dc\u9589|\u78ba\u5b9a|\u78ba\u8a8d|close|ok)$/i.test(textOf(node));
  });
  if (!button) return null;
  const label = textOf(button);
  button.click();
  const match = message.match(/(20\d{2})[\/-](\d{1,2})[\/-](\d{1,2})\s+(\d{1,2}):(\d{2})/);
  return {
    clicked: true,
    label,
    message,
    saleTime: match ? `${match[1]}/${match[2]}/${match[3]} ${match[4]}:${match[5]}` : "",
  };
})()
""".replace("__CLOSING_DIALOG__", _CLOSING_DIALOG_JS)


READ_SEAT_STATUS_JS = """
(() => {
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();

  const selected = [];
  const selectedSet = new Set();
  const byAria = Array.from(document.querySelectorAll("[aria-pressed='true']")).filter(isVisible);
  const byClass = Array.from(document.querySelectorAll(
    "[class*='seat-selected'],[class*='selected'][class*='seat'],button.selected-seat,.seat.selected"
  )).filter(isVisible);

  for (const node of [...byAria, ...byClass]) {
    const label = textOf(node) || node.getAttribute("aria-label") || node.id || "";
    const cls = String(node.className || "");
    const aria = String(node.getAttribute("aria-label") || "");
    if (!/(seat|\\u5ea7|row|\\u6392|\\u9078\\u4f4d)/i.test(`${label} ${cls} ${aria}`)) continue;
    const key = `${label}|${node.id || ""}`;
    if (selectedSet.has(key)) continue;
    selectedSet.add(key);
    selected.push(label || key);
  }

  __REQUIRED_COUNT__

  return {
    selectedCount: selected.length,
    requiredFromPage,
  };
})()
""".replace("__REQUIRED_COUNT__", _REQUIRED_COUNT_JS)


READ_SEAT_MAP_JS = """
(() => {
  const routeOk = /\\/ticketing\\/cart\\/selectSeats\\/?$/i.test(String(location.pathname || ""));
  if (!routeOk) {
    return {
      routeOk: false,
      mapReady: false,
      loading: false,
      phase: "route-changed",
      selectedCount: 0,
      requiredFromPage: 0,
      seats: [],
    };
  }

  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style) && style.display !== "none" && style.visibility !== "hidden";
  };
  const seatNodes = Array.from(document.querySelectorAll("button[aria-label^='座位 ']"));
  const seats = seatNodes.map((node) => {
    const label = String(node.getAttribute("aria-label") || "").trim();
    const parsed = label.match(/(\\d+)\\s*排\\s*(\\d+)\\s*號/);
    const selected = node.getAttribute("aria-pressed") === "true";
    const disabled = Boolean(node.disabled) || node.getAttribute("aria-disabled") === "true";
    const left = Number.parseFloat(node.style.left || "");
    const top = Number.parseFloat(node.style.top || "");
    const width = Number.parseFloat(node.style.width || "");
    const height = Number.parseFloat(node.style.height || "");
    return {
      key: label,
      label,
      row: parsed ? Number(parsed[1]) : null,
      number: parsed ? Number(parsed[2]) : null,
      left: Number.isFinite(left) ? left : Number(node.offsetLeft || 0),
      top: Number.isFinite(top) ? top : Number(node.offsetTop || 0),
      width: Number.isFinite(width) ? width : Number(node.offsetWidth || 32),
      height: Number.isFinite(height) ? height : Number(node.offsetHeight || 32),
      selected,
      disabled,
      available: !selected && !disabled,
    };
  });

  const content = textOf(document.body);
  __REQUIRED_COUNT__

  // The counter reads "1 / 2"; "1 / 0" means the page lost the ordered ticket count,
  // and then every seat click only replaces the previous one. Hidden on narrow windows,
  // so read textContent.
  const ticketCountLost = Array.from(document.querySelectorAll("span"))
    .some((node) => /^\\d{1,2}\\s*\\/\\s*0$/.test(String(node.textContent || "").trim()));

  const skeletonVisible = Array.from(document.querySelectorAll('[data-slot="skeleton"]'))
    .some(isVisible);
  const mapChromeReady = ["可選", "已選", "已售出", "銀幕"]
    .every((marker) => content.includes(marker));
  const mapReady = !skeletonVisible && (seatNodes.length > 0 || mapChromeReady);

  return {
    routeOk: true,
    mapReady,
    loading: !mapReady && skeletonVisible,
    phase: mapReady ? "ready" : skeletonVisible ? "loading" : "mounting",
    pageHeading: textOf(document.querySelector('h1') || document.querySelector('h2')).slice(0, 200),
    selectedCount: seats.filter((seat) => seat.selected).length,
    requiredFromPage,
    ticketCountLost,
    seats,
  };
})()
""".replace("__REQUIRED_COUNT__", _REQUIRED_COUNT_JS)


CLICK_SEAT_ERROR_DIALOG_JS = """
(() => {
  if (!/\\/ticketing\\/cart\\/selectSeats\\/?$/i.test(String(location.pathname || ""))) {
    return null;
  }
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    return Boolean(style) && style.display !== "none" && style.visibility !== "hidden";
  };
  const failure = /(座位保留失敗|請試選取別的座位|之間不可留空|seat.+failed|select.+other.+seat)/i;
  const scopes = Array.from(document.querySelectorAll(
    ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],[class*='dialog']"
  )).filter((node) => isVisible(node) && failure.test(textOf(node)));
  __CLOSING_DIALOG__
  if (scopes.length && scopes.every(closing)) return { dismissed: false, closing: true };
  for (const scope of scopes) {
    if (closing(scope)) continue;
    const button = Array.from(scope.querySelectorAll("button,a,[role='button']")).find((node) => {
      const label = textOf(node);
      return isVisible(node)
        && !node.disabled
        && node.getAttribute("aria-disabled") !== "true"
        && /(關閉|確定|知道了|重新選擇|close|ok)/i.test(label);
    });
    if (!button) continue;
    const label = textOf(button);
    const message = textOf(scope).slice(0, 80);
    button.click();
    return { dismissed: true, label, message };
  }
  return null;
})()
""".replace("__CLOSING_DIALOG__", _CLOSING_DIALOG_JS)


CLICK_ONE_SEAT_JS_TEMPLATE = """
(async () => {
  if (!/\\/ticketing\\/cart\\/selectSeats\\/?$/i.test(String(location.pathname || ""))) {
    return { clicked: false, reason: "route-changed", before: 0, after: 0 };
  }
  const key = __SEAT_KEY__;
  const selector = "button[aria-label^='座位 ']";
  const countSelected = () => Array.from(document.querySelectorAll(selector))
    .filter((node) => node.getAttribute("aria-pressed") === "true")
    .length;
  const node = Array.from(document.querySelectorAll(selector)).find(
    (item) => String(item.getAttribute("aria-label") || "").trim() === key
  );
  const before = countSelected();
  if (!node || node.disabled || node.getAttribute("aria-disabled") === "true") {
    return { clicked: false, reason: "unavailable", before, after: before, key };
  }

  const after = await new Promise((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      const current = countSelected();
      if (current === before) return;
      settled = true;
      observer.disconnect();
      resolve(current);
    };
    const observer = new MutationObserver(finish);
    observer.observe(document.body, {
      attributes: true,
      attributeFilter: ["aria-pressed", "disabled"],
      childList: true,
      subtree: true,
    });
    node.click();
    finish();
    setTimeout(() => {
      if (settled) return;
      settled = true;
      observer.disconnect();
      resolve(countSelected());
    }, 250);
  });
  return {
    clicked: after !== before,
    reason: after !== before ? "changed" : "unchanged",
    before,
    after,
    key,
  };
})()
"""


CLICK_SEAT_NEXT_JS_TEMPLATE = """
(() => {
  if (!/\\/ticketing\\/cart\\/selectSeats\\/?$/i.test(String(location.pathname || ""))) {
    return { clicked: false, reason: "route-changed" };
  }
  const target = __TARGET_COUNT__;
  const expectedKeys = __EXPECTED_KEYS__;
  if (expectedKeys !== null) {
    const actualKeys = Array.from(document.querySelectorAll("button[aria-label^='座位 ']"))
      .filter((node) => node.getAttribute("aria-pressed") === "true")
      .map((node) => String(node.getAttribute("aria-label") || "").trim()).sort();
    if (JSON.stringify(actualKeys) !== JSON.stringify(expectedKeys.slice().sort())) {
      return { clicked: false, reason: "seat-identity-changed" };
    }
  }
  const selectedCount = Array.from(document.querySelectorAll("button[aria-label^='座位 ']"))
    .filter((node) => node.getAttribute("aria-pressed") === "true")
    .length;
  if (selectedCount !== target) {
    return { clicked: false, reason: "count-mismatch", selectedCount, target };
  }
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const next = Array.from(document.querySelectorAll("button")).find((node) => {
    const label = textOf(node);
    return !node.disabled
      && node.getAttribute("aria-disabled") !== "true"
      && /^(下一步|next)$/i.test(label);
  });
  if (!next) {
    return { clicked: false, reason: "next-unavailable", selectedCount, target };
  }
  next.click();
  return { clicked: true, reason: "continued", selectedCount, target, label: textOf(next) };
})()
"""


READ_POPUP_CONFIRM_BUTTON_JS = """
(() => {
  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(String(location.pathname || ""))) return null;
  // Concession dialogs must never be accepted by the generic confirmer.
  if (/\\/ticketing\\/cart\\/selectConcessions/i.test(String(location.pathname || ""))) return null;
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden";
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const include = /(\\u78ba\\u8a8d|\\u78ba\\u5b9a|^ok$|\\u6211\\u5df2\\u4e86\\u89e3\\uff0c\\u7e7c\\u7e8c\\u9078\\u4f4d|\\u7e7c\\u7e8c\\u9078\\u4f4d|continue)/i;
  const exclude = /(\\u53d6\\u6d88|\\u8fd4\\u56de|\\u95dc\\u9589|cancel|close|back)/i;
  const seatFailure = /(座位保留失敗|請試選取別的座位|之間不可留空|seat.+failed|select.+other.+seat)/i;
  const dialogSelectors = ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  __CLOSING_DIALOG__
  const scopes = Array.from(document.querySelectorAll(dialogSelectors))
    .filter((node) => isVisible(node) && !closing(node));
  let best = null;
  for (const scope of scopes) {
    if (seatFailure.test(textOf(scope))) continue;
    if (/(加購|套餐|餐點|爆米花|飲料|combo|popcorn|concession)/i.test(textOf(scope))) continue;
    for (const node of scope.querySelectorAll("button,a,input[type='button'],input[type='submit']")) {
      if (!isVisible(node)) continue;
      if (node.disabled || node.getAttribute("aria-disabled") === "true") continue;
      const label = textOf(node);
      if (!include.test(label) || exclude.test(label)) continue;

      const rect = node.getBoundingClientRect();
      const style = window.getComputedStyle(node);
      const z = Number(style && style.zIndex ? style.zIndex : "0");
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      const dist = Math.abs(cx - window.innerWidth / 2) + Math.abs(cy - window.innerHeight / 2);
      const item = { node, z, dist, label };
      if (!best || item.z > best.z || (item.z === best.z && item.dist < best.dist)) best = item;
    }
  }
  if (!best) return null;
  best.node.click();
  return { clicked: true, label: best.label };
})()
""".replace("__CLOSING_DIALOG__", _CLOSING_DIALOG_JS)


READ_NO_SEAT_OK_BUTTON_JS = """
(() => {
  const pathname = String(location.pathname || "");
  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(pathname)) return null;
  const isEventPage = /\\/ticketing\\/selectEvents\\//i.test(pathname);
  const isTicketPage = /\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(pathname);
  const isSeatPage = /\\/ticketing\\/cart\\/selectSeats\\/?$/i.test(pathname);
  if (!(isEventPage || isTicketPage || isSeatPage)) {
    return null;
  }
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden";
  };
  const noSeatPattern = /(\\u5ea7\\u4f4d\\u5df2\\u6eff|\\u5df2\\u6eff\\u5ea7|\\u5ea7\\u4f4d\\u6578\\u4e0d\\u8db3|\\u53ef\\u9078\\u64c7\\u7684\\u5ea7\\u4f4d\\u6578\\u4e0d\\u8db3|\\u7121\\u53ef\\u7528\\u5ea7\\u4f4d|\\u6c92\\u6709\\u53ef\\u7528\\u5ea7\\u4f4d|\\u76ee\\u524d\\u6c92\\u6709\\u53ef\\u9078\\u5ea7\\u4f4d|\\u66ab\\u6642\\u9396\\u5b9a|\\u672c\\u5834\\u6b21\\u5df2\\u552e\\u5b8c|\\u8ca9\\u552e\\u5b8c\\u7562|\\u8ca9\\u8ce3\\u5b8c\\u7562|\\u91cd\\u65b0\\u9078\\u53d6\\u7968\\u7a2e|\\u8acb\\u9078\\u64c7\\u5176\\u4ed6\\u5834\\u6b21|sold out|fully booked|not enough seats?|insufficient seats?|no seats? available)/i;
  const dialogSelectors = ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  __CLOSING_DIALOG__
  const scope = Array.from(document.querySelectorAll(dialogSelectors))
    .find((node) => isVisible(node) && !closing(node) && noSeatPattern.test(textOf(node)));
  if (!scope) return null;

  const message = textOf(scope);
  if (isSeatPage) {
    return { detected: true, action: "reload-seat", message };
  }

  if (isTicketPage) {
    const scopeRect = scope.getBoundingClientRect();
    const candidates = Array.from(scope.querySelectorAll("button,a,[role='button']"))
      .filter((node) => isVisible(node) && !node.disabled && node.getAttribute("aria-disabled") !== "true")
      .map((node) => {
        const rect = node.getBoundingClientRect();
        const label = textOf(node);
        const aria = String(node.getAttribute("aria-label") || "");
        const className = String(node.className || "");
        const semanticClose = /(close|dismiss|關閉|取消|^×$|^x$)/i.test(`${label} ${aria} ${className}`);
        const nearTopRight = rect.left >= scopeRect.right - 110 && rect.top <= scopeRect.top + 110;
        const distance = Math.abs(rect.right - scopeRect.right) + Math.abs(rect.top - scopeRect.top);
        return { node, label, semanticClose, nearTopRight, distance };
      })
      .filter((item) => item.semanticClose || item.nearTopRight)
      .sort((left, right) => Number(right.nearTopRight) - Number(left.nearTopRight)
        || Number(right.semanticClose) - Number(left.semanticClose)
        || left.distance - right.distance);
    const close = candidates[0];
    if (!close) return { detected: true, action: "wait-ticket", message };
    close.node.click();
    return {
      detected: true,
      action: "retry-ticket",
      clicked: true,
      label: close.label || "close",
      message,
    };
  }

  let best = null;
  for (const node of scope.querySelectorAll("button,a,input[type='button'],input[type='submit']")) {
    if (!isVisible(node) || node.disabled || node.getAttribute("aria-disabled") === "true") continue;
    const label = textOf(node);
    if (!/(^(?:ok|back|close|confirm|try again)$|\\u78ba\\u5b9a|\\u78ba\\u8a8d|\\u77e5\\u9053\\u4e86|\\u8fd4\\u56de|\\u95dc\\u9589|\\u91cd\\u65b0\\u9078\\u64c7|\\u91cd\\u8a66)/i.test(label)) continue;
    const rect = node.getBoundingClientRect();
    const style = window.getComputedStyle(node);
    const z = Number(style && style.zIndex ? style.zIndex : "0");
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const dist = Math.abs(x - window.innerWidth / 2) + Math.abs(y - window.innerHeight / 2);
    const item = { node, z, dist, label };
    if (!best || item.z > best.z || (item.z === best.z && item.dist < best.dist)) best = item;
  }
  if (!best) return null;
  best.node.click();
  return {
    detected: true,
    action: "dismiss-event",
    clicked: true,
    label: best.label,
    message,
  };
})()
""".replace("__CLOSING_DIALOG__", _CLOSING_DIALOG_JS)


# One look at any cart page: is a request still running, or did the site say it failed?
# The wait layer (「建立訂單中」「保留座位中」「確認價格中」) stays in the DOM; when idle it
# has no text and is switched off with classes, which also holds in a covered window.
READ_SITE_STATUS_JS = r"""
(() => {
  const path = String(location.pathname || "");
  if (!/^\/ticketing\/cart(?:\/|$)/i.test(path) || /\/confirmOrder/i.test(path)) return null;
  const text = n => String(n?.innerText || n?.textContent || "").replace(/\s+/g, " ").trim();
  for (const layer of document.querySelectorAll(".fixed")) {
    const off = layer.classList.contains("pointer-events-none") || layer.classList.contains("opacity-0");
    const message = String(layer.textContent || "").replace(/\s+/g, " ").trim();
    if (off || !message) continue;
    if (layer.querySelector("[role='status'][aria-label='Loading']")
        || /^(?:建立訂單中|保留座位中|確認價格中|處理中，請稍候)/.test(message))
      return {busy: true, message: message.slice(0, 40)};
  }
  const visible = n => {
    const r = n.getBoundingClientRect(), s = getComputedStyle(n);
    return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
  };
  __CLOSING_DIALOG__
  const failed = /網路連線失敗|連線逾時|系統忙碌|確認價格失敗|無法取得座位圖/;
  const scope = [...document.querySelectorAll("[role='dialog'],[role='alertdialog']")]
    .find(n => visible(n) && !closing(n) && failed.test(text(n)));
  if (!scope) return {busy: false};
  const button = [...scope.querySelectorAll("button")]
    .find(n => visible(n) && !n.disabled && /^(?:關閉|確定|知道了|OK|Close)$/i.test(text(n)));
  if (!button) return {busy: false};
  const message = (text(scope).match(failed) || [""])[0];
  button.click();
  return {busy: false, failed: true, message};
})()
""".replace("__CLOSING_DIALOG__", _CLOSING_DIALOG_JS)


# Move inside the cart without a full reload when the browser history allows it.
CART_BACK_JS_TEMPLATE = r"""
(() => {
  const target = __TARGET_PATH__, back = __USE_HISTORY__;
  if (!/^\/ticketing\/cart(?:\/selectSeats)?\/?$/i.test(location.pathname)) return {scheduled: false};
  if (!/^\/ticketing\/cart\/(?:selectTicketTypes\/\d+|selectSeats)\/?$/i.test(target)) return {scheduled: false};
  queueMicrotask(() => {
    window.onbeforeunload = null;
    if (back && history.length > 1) history.back(); else location.assign(target);
  });
  return {scheduled: true};
})()
"""


RELOAD_SELECT_SEATS_JS = """
(() => {
  const pathname = String(location.pathname || "");
  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(pathname)) return { scheduled: false, reason: "confirm-order" };
  if (!/\\/ticketing\\/cart\\/selectSeats\\/?$/i.test(pathname)) return { scheduled: false, reason: "route-changed" };
  queueMicrotask(() => {
    window.onbeforeunload = null;
    location.reload();
  });
  return { scheduled: true, reason: "seat-refresh" };
})()
"""


RELOAD_SELECT_EVENTS_JS = """
(() => {
  const pathname = String(location.pathname || "");
  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(pathname)) return { scheduled: false, reason: "confirm-order" };
  if (!/\\/ticketing\\/selectEvents\\//i.test(pathname)) return { scheduled: false, reason: "route-changed" };
  queueMicrotask(() => location.reload());
  return { scheduled: true, reason: "event-refresh" };
})()
"""


NAVIGATE_TO_EVENT_JS_TEMPLATE = """
(() => {
  const pathname = String(location.pathname || "");
  if (/\\/ticketing\\/cart\\/(?:selectTicketTypes|selectSeats|selectConcessions|confirmOrder)/i.test(pathname)) {
    return { scheduled: false, reason: "checkout-active" };
  }
  const target = new URL(__TARGET_URL__, location.href);
  if (target.origin !== location.origin) return { scheduled: false, reason: "cross-origin" };
  if (!/^\\/ticketing\\/selectEvents\\/\\d+\\/\\d+\\/?$/i.test(target.pathname)) {
    return { scheduled: false, reason: "unsafe-target" };
  }
  queueMicrotask(() => location.assign(target.href));
  return { scheduled: true, reason: "restore-event", url: target.href };
})()
"""


READ_FALLBACK_CONTEXT_JS = r"""
(() => {
  const text = String(document.body?.innerText || "");
  const heading = String((document.querySelector('h1') || document.querySelector('h2'))?.textContent || "").trim();
  const session = text.match(/\d{1,2}\/\d{1,2}\s*(?:[（(][^）)]{1,6}[）)])?\s*\d{1,2}:\d{2}/)?.[0]?.replace(/\s+/g, "") || "";
  const venue = text.split('\n').map(s=>s.trim()).find(s=>/秀泰.*(?:影城|廳)/.test(s) && !/線上訂票/.test(s)) || "";
  return {heading, session, venue};
})()
"""

NAVIGATE_SEATS_AFTER_FAILURE_JS = r"""
(() => {
  const expected = __EXPECTED_URL__;
  if (location.href !== expected || !/^\/ticketing\/cart\/selectTicketTypes\/\d+\/?$/i.test(location.pathname))
    return {scheduled:false};
  if (location.protocol !== 'https:' || !['showtimes.com.tw','www.showtimes.com.tw'].includes(location.hostname))
    return {scheduled:false};
  queueMicrotask(()=>location.assign('/ticketing/cart/selectSeats'));
  return {scheduled:true};
})()
"""


# The site can move on to the add-on page and only then say the seat was not held.
DISMISS_SEAT_NOT_RESERVED_JS = r"""
(() => {
  if (!/^\/ticketing\/cart\/selectConcessions\/?$/i.test(location.pathname)) return null;
  const text = n => String(n?.innerText || n?.textContent || "").replace(/\s+/g, " ").trim();
  const visible = n => {
    const r = n.getBoundingClientRect(), s = getComputedStyle(n);
    return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
  };
  __CLOSING_DIALOG__
  const scope = [...document.querySelectorAll("[role='dialog'],[role='alertdialog'],.swal2-popup,.modal.show")]
    .find(n => visible(n) && !closing(n) && /座位尚未保留成功|請重新選位/.test(text(n)));
  if (!scope) return null;
  const button = [...scope.querySelectorAll("button")]
    .find(n => visible(n) && !n.disabled && /^(關閉|確定|知道了|重新選位|OK|Close)$/i.test(text(n)));
  if (!button) return {dismissed: false, message: text(scope).slice(0, 80)};
  button.click();
  return {dismissed: true, message: text(scope).slice(0, 80)};
})()
""".replace("__CLOSING_DIALOG__", _CLOSING_DIALOG_JS)

RETURN_TO_SEATS_JS = r"""
(() => {
  if (location.protocol !== 'https:' || !['showtimes.com.tw','www.showtimes.com.tw'].includes(location.hostname))
    return {scheduled: false};
  if (!/^\/ticketing\/cart\/selectConcessions\/?$/i.test(location.pathname)) return {scheduled: false};
  queueMicrotask(() => location.assign('/ticketing/cart/selectSeats'));
  return {scheduled: true};
})()
"""


SKIP_CONCESSIONS_JS = r"""
(() => {
  if (!/^\/ticketing\/cart\/selectConcessions\/?$/i.test(location.pathname))
    return {clicked: false, reason: "route-changed"};
  const text = n => String(n?.innerText || n?.textContent || n?.value || "").replace(/\s+/g, " ").trim();
  const visible = n => {
    const r = n.getBoundingClientRect(), s = getComputedStyle(n);
    return r.width > 0 && r.height > 0 && s.display !== "none" && s.visibility !== "hidden";
  };
  const dialogs = ".swal2-popup,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  __CLOSING_DIALOG__
  const dialog = [...document.querySelectorAll(dialogs)].find(n => visible(n) && !closing(n));
  if (dialog)
    return {clicked: false, reason: "concession-dialog",
            detail: (text(dialog) || String(dialog.className || dialog.tagName)).slice(0, 120)};
  const buttons = [...document.querySelectorAll("button")].filter(visible);
  const plus = buttons.filter(n => /^(?:\+|add|增加|加入|加一)$/i.test(text(n))
    || n.querySelector("svg.lucide-plus,svg[data-lucide='plus'],[class~='lucide-plus']"));
  for (const button of plus) {
    const controls = button.parentElement;
    const qty = [...(controls?.querySelectorAll("div,span,p,strong,b") || [])].find(n => /^\d+$/.test(text(n)));
    if (!qty) return {clicked: false, reason: "concessions-loading"};
    if (Number(text(qty)) !== 0) return {clicked: false, reason: "concessions-not-empty"};
  }
  let verifiedControls = plus.length;
  // Cart summary such as "已選 0 項餐點" is direct evidence of zero extras.
  for (const node of buttons) {
    const m = text(node).match(/^已選\s*(\d+)\s*(?:項|份|個)/);
    if (!m) continue;
    if (Number(m[1]) !== 0) return {clicked: false, reason: "concessions-not-empty"};
    verifiedControls++;
  }
  for (const input of document.querySelectorAll("input[type='number'],input[type='checkbox'],input[type='radio'],select")) {
    if (!visible(input)) continue;
    const numeric = input.type === "number" || input.tagName === "SELECT";
    if ((numeric && (!/^\d+$/.test(String(input.value)) || Number(input.value) !== 0)) || input.checked)
      return {clicked: false, reason: "concessions-not-empty"};
    verifiedControls++;
  }
  const labels = new Set(["下一步", "略過", "跳過", "不加購", "略過加購", "不加購，下一步", "確認訂單", "Next"]);
  const candidates = buttons.filter(n => !n.disabled && n.getAttribute("aria-disabled") !== "true"
    && labels.has(text(n)) && !n.closest("[data-slot='card'],article,li,tr,.card,.ticket,.ticket-item"));
  if (!candidates.length) return {clicked: false, reason: "skip-not-ready"};
  if (candidates.length > 1) return {clicked: false, reason: "ambiguous-skip"};
  if (!verifiedControls && !new Set(["不加購", "略過加購", "不加購，下一步"]).has(text(candidates[0])))
    return {clicked: false, reason: "concessions-unverified"};
  candidates[0].click();
  return {clicked: true, label: text(candidates[0])};
})()
""".replace("__CLOSING_DIALOG__", _CLOSING_DIALOG_JS)


READ_NEXT_BUTTON_JS = """
(() => {
  const expectedPath = __EXPECTED_PATH__;
  const pathname = String(location.pathname || "").toLowerCase();
  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(pathname)) return null;
  if (!expectedPath || !pathname.includes(expectedPath)) return null;
  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const include = /^(下一步|確認訂單|前往結帳|繼續|next|continue)$/i;
  const exclude = /(\\u53d6\\u6d88|\\u8fd4\\u56de|\\u95dc\\u9589|\\u4e0a\\u4e00\\u6b65|cancel|back|close)/i;

  let best = null;
  for (const node of document.querySelectorAll("button,a,input[type='button'],input[type='submit'],[role='button']")) {
    if (!isVisible(node)) continue;
    if (node.disabled || node.getAttribute("aria-disabled") === "true") continue;
    const label = textOf(node);
    if (!include.test(label) || exclude.test(label)) continue;

    if (node.closest("[data-slot='card'],article,li,tr,.card,.ticket,.ticket-item,[role='dialog']")) continue;

    node.scrollIntoView({ block: "center", inline: "center", behavior: "auto" });
    const rect = node.getBoundingClientRect();
    const score = (rect.top < 320 ? 20000 : 10000) + rect.left - rect.top;
    const item = {
      node,
      label,
      score,
    };
    if (!best || item.score > best.score) best = item;
  }
  if (!best) return null;
  best.node.click();
  return { clicked: true, label: best.label };
})()
"""


_SALE_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
)
_SALE_TIME_MESSAGE_RE = re.compile(
    r"(20\d{2})[/-](\d{1,2})[/-](\d{1,2})\s+(\d{1,2}):(\d{2})"
)
_TICKET_PAGE_PATH_RE = re.compile(r"^/ticketing/cart/selectTicketTypes/\d+/?$", re.IGNORECASE)
# The request itself failed; says nothing about the seats it was for.
_CONNECTION_FAILURE_RE = re.compile(r"網路連線失敗|連線逾時|系統忙碌")
_CART_STATES = frozenset({"select_ticket_types", "select_seats", "select_concessions"})
_SELECT_EVENTS_PATH_RE = re.compile(
    r"^/ticketing/selectEvents/\d+/\d+/?$",
    re.IGNORECASE,
)


def _parse_sale_time(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        pass
    if parsed is None:
        for fmt in _SALE_TIME_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=TAIPEI_TIMEZONE)
    return parsed.astimezone(TAIPEI_TIMEZONE)


def _parse_sale_time_from_message(raw: str) -> datetime | None:
    match = _SALE_TIME_MESSAGE_RE.search(str(raw or ""))
    if not match:
        return None
    return _parse_sale_time(
        f"{match.group(1)}/{match.group(2)}/{match.group(3)} "
        f"{match.group(4)}:{match.group(5)}"
    )


def _validated_select_events_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    if parsed.scheme.lower() != "https":
        return ""
    if (parsed.hostname or "").lower() not in {"www.showtimes.com.tw", "showtimes.com.tw"}:
        return ""
    if not _SELECT_EVENTS_PATH_RE.fullmatch(parsed.path or ""):
        return ""
    return text


def _is_showtimes_ticketing_home_url(raw: str) -> bool:
    text = str(raw or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and port in {None, 443}
        and (parsed.hostname or "").lower()
        in {"www.showtimes.com.tw", "showtimes.com.tw"}
        and (parsed.path or "").rstrip("/").lower() == "/ticketing"
    )


def _select_events_identity(raw: str) -> str:
    validated = _validated_select_events_url(raw)
    if not validated:
        return ""
    return urlparse(validated).path.rstrip("/").lower()


def _navigate_to_event_js(target_url: str) -> str:
    return NAVIGATE_TO_EVENT_JS_TEMPLATE.replace(
        "__TARGET_URL__",
        json.dumps(str(target_url), ensure_ascii=True),
    )


def _cart_back_js(target_path: str, *, use_history: bool) -> str:
    return CART_BACK_JS_TEMPLATE.replace(
        "__TARGET_PATH__", json.dumps(str(target_path), ensure_ascii=True),
    ).replace("__USE_HISTORY__", json.dumps(bool(use_history)))


def _ticket_page_path(raw: str) -> str:
    try:
        path = urlparse(str(raw or "")).path
    except ValueError:
        return ""
    return path if _TICKET_PAGE_PATH_RE.fullmatch(path) else ""


def _is_cart_root_url(raw: str) -> bool:
    """/ticketing/cart itself: an empty page the site drops to when the seat map fails to load."""
    try:
        return urlparse(str(raw or "")).path.rstrip("/").lower() == "/ticketing/cart"
    except ValueError:
        return False


def _contains_any(text: str, keywords: list[str]) -> bool:
    lowered = text.lower()
    return any(word.lower() in lowered for word in keywords)


_STANDARD_TICKET_TYPES = frozenset({"full", "student", "child", "senior", "love"})
# Bundles / combos that must never stand in for a plain movie ticket.
_PACKAGE_TICKET_RE = re.compile(
    r"套票|套餐|組合|爆米花|飲料|可樂|鑰匙圈|周邊|週邊|贈品|combo|bundle|package|popcorn|snack|beverage|drink",
    re.I,
)
_TICKET_ROW_MISSING_GRACE_SECONDS = 2.0
_BUNDLE_FALLBACK_SETTLE_SECONDS = 0.25
_CONCESSIONS_SETTLE_SECONDS = 5.0
# Do not repeat the login-wall Discord alert more often than this.
_AUTH_GATE_ALERT_INTERVAL_SECONDS = 60.0
# Login wall with the password already filled in by Chrome: wait, then press 登入.
_AUTH_LOGIN_DELAY_SECONDS = 5.0
_AUTH_LOGIN_RETRY_SECONDS = 10.0
_AUTH_LOGIN_MAX_ATTEMPTS = 3      # more wrong tries could lock the account
_AUTH_CAPTCHA_GRACE_SECONDS = 10.0   # the human check often passes by itself
# Before the sale opens: if the header still says 登入, open the login box ourselves.
_PRELOGIN_WINDOW_SECONDS = 600.0
_PRELOGIN_RECHECK_SECONDS = 30.0
_PRELOGIN_RETRY_SECONDS = 2.0
_PRELOGIN_MAX_OPENS = 3
_PRELOGIN_UNKNOWN_LIMIT = 5
_AUTH_LOGIN_BLOCK_LABELS = {
    "captcha-pending": "「驗證您是人類」沒有自動通過，要你點一下",
    "no-password-box": "找不到密碼欄", "password-empty": "密碼沒有自動填入",
    "no-login-button": "找不到登入按鈕", "login-button-disabled": "登入按鈕不能按（可能要先過驗證）",
}
_AUTH_GATE_STAGE_LABELS = {
    "select_events": "場次頁", "select_ticket_types": "票種頁", "select_seats": "選位頁",
    "select_concessions": "加購頁",
}
_SELECTED_BADGE_RE = re.compile(r"^[\u2715\u00d7xX]\s*\d+\s+")


def _open_ticket_tab_js(label: str) -> str:
    return OPEN_TICKET_TAB_JS_TEMPLATE.replace("__LABEL__", json.dumps(label, ensure_ascii=False))


def _ticket_keywords(ticket_type: str) -> list[str]:
    mapping = {
        "full": ["全票", "一般票", "full", "adult", "standard"],
        "student": ["學生", "student", "優待", "discount"],
        "child": ["兒童", "孩童", "child", "kid"],
        "senior": ["敬老", "senior", "elder"],
        "love": ["愛心", "身障", "disabled", "love"],
    }
    return mapping.get(ticket_type.lower(), [ticket_type])


# Special screenings (連映／特映／活動場) sell an event ticket instead of 全票.
_EVENT_TICKET_KEYWORDS = ["活動", "連映", "聯映", "特映", "特別場", "影展", "應援", "馬拉松", "event", "special"]
_DISCOUNT_TICKET_KEYWORDS = [
    "學生", "優待", "兒童", "孩童", "敬老", "愛心", "身障",
    "discount", "student", "child", "senior", "disabled",
]


def _ticket_exclude_keywords(ticket_type: str) -> list[str]:
    mapping = {
        "full": ["學生", "優待", "兒童", "敬老", "愛心", "discount", "student", "child", "senior", "disabled"],
        "student": ["全票", "敬老", "愛心", "full", "senior", "disabled"],
        "child": ["全票", "敬老", "愛心", "full", "senior", "disabled"],
        "senior": ["全票", "學生", "兒童", "full", "student", "child"],
        "love": ["全票", "學生", "兒童", "full", "student", "child"],
    }
    return mapping.get(ticket_type.lower(), [])


def _normalize_seat_map(
    seats: list[dict[str, Any]],
    blocked_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    blocked = blocked_keys or set()
    normalized: list[dict[str, Any]] = []
    for raw in seats:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or raw.get("label") or "").strip()
        if not key:
            continue
        try:
            left = float(raw.get("left") or 0)
            top = float(raw.get("top") or 0)
            width = max(1.0, float(raw.get("width") or 32))
            height = max(1.0, float(raw.get("height") or 32))
        except (TypeError, ValueError):
            continue
        try:
            row = int(raw["row"]) if raw.get("row") is not None else None
        except (TypeError, ValueError):
            row = None
        try:
            number = int(raw["number"]) if raw.get("number") is not None else None
        except (TypeError, ValueError):
            number = None
        normalized.append(
            {
                "key": key,
                "selected": bool(raw.get("selected")),
                "available": bool(raw.get("available")) and key not in blocked,
                "left": left,
                "top": top,
                "width": width,
                "height": height,
                "center_x": left + width / 2,
                "center_y": top + height / 2,
                "row": row,
                "number": number,
            }
        )
    return normalized


def _parse_anchor_row_number(seat_anchor: str) -> tuple[int, int]:
    canonical = normalize_showtimes_seat_anchor(seat_anchor, required=True)
    match = re.fullmatch(r"(\d+)排(\d+)號", canonical)
    if match is None:  # pragma: no cover - guarded by the normalizer
        raise ValueError(f"Unable to parse normalized seat anchor: {canonical}")
    return int(match.group(1)), int(match.group(2))


def _find_anchor_seat(
    seats: list[dict[str, Any]],
    seat_anchor: str,
) -> dict[str, Any] | None:
    row, number = _parse_anchor_row_number(seat_anchor)
    return next(
        (
            seat
            for seat in _normalize_seat_map(seats)
            if seat["row"] == row and seat["number"] == number
        ),
        None,
    )


def _median(values: list[float], default: float) -> float:
    positive = sorted(value for value in values if value > 1)
    if not positive:
        return default
    middle = len(positive) // 2
    if len(positive) % 2:
        return positive[middle]
    # Prefer the lower middle value so a single aisle or missing seat does not
    # inflate the normal seat-to-seat pitch.
    return positive[middle - 1]


def _seat_map_pitch(seats: list[dict[str, Any]]) -> tuple[float, float]:
    rows: dict[int, list[dict[str, Any]]] = {}
    for seat in seats:
        rows.setdefault(round(seat["top"] / 2), []).append(seat)
    horizontal_gaps: list[float] = []
    row_centers: list[float] = []
    for row_seats in rows.values():
        centers = sorted(seat["center_x"] for seat in row_seats)
        horizontal_gaps.extend(
            centers[index] - centers[index - 1]
            for index in range(1, len(centers))
        )
        row_centers.append(sum(seat["center_y"] for seat in row_seats) / len(row_seats))
    row_centers.sort()
    vertical_gaps = [
        row_centers[index] - row_centers[index - 1]
        for index in range(1, len(row_centers))
    ]
    default_width = _median([seat["width"] for seat in seats], 32.0) + 4.0
    default_height = _median([seat["height"] for seat in seats], 32.0) + 4.0
    return _median(horizontal_gaps, default_width), _median(vertical_gaps, default_height)


def _spiral_rank(
    seat: dict[str, Any],
    anchor: dict[str, Any],
    pitch_x: float,
    pitch_y: float,
) -> tuple[Any, ...]:
    dx = (seat["center_x"] - anchor["center_x"]) / max(1.0, pitch_x)
    dy = (seat["center_y"] - anchor["center_y"]) / max(1.0, pitch_y)
    ring = max(0, math.ceil(max(abs(dx), abs(dy)) - 0.1))
    distance = dx * dx + dy * dy
    # Screen coordinates grow downward, so atan2 advances clockwise from the right.
    angle = math.atan2(dy, dx) % (2 * math.pi)
    return ring, distance, angle, seat["top"], seat["left"], seat["key"]


def _pick_auto_seat_plan(
    seats: list[dict[str, Any]],
    *,
    target_count: int,
    blocked_keys: set[str] | None = None,
) -> list[str]:
    """Prefer adjacent seats by distance from the centre of row four."""
    target = max(1, int(target_count or 1))
    normalized = _normalize_seat_map(seats, blocked_keys)

    if not normalized:
        return []

    layout_left = min(seat["left"] for seat in normalized)
    layout_right = max(seat["left"] + seat["width"] for seat in normalized)
    layout_center = (layout_left + layout_right) / 2
    pitch_x, _ = _seat_map_pitch(normalized)

    def central_rank(center_x: float, row: int | None) -> tuple[float, float, int, int]:
        row_distance = abs((row if row is not None else 10_000) - 4)
        centre_distance = abs(center_x - layout_center) / pitch_x
        # Compare row and horizontal distances in seat units. A nearby row's
        # centre must beat the far edge of row four; equally close seats prefer
        # the centre line. Orphan avoidance is only a later tie-breaker.
        distance = row_distance**2 + centre_distance**2
        row_side_bias = 0 if row is not None and row >= 4 else 1
        return distance, centre_distance, row_distance, row_side_bias

    selectable = [seat for seat in normalized if seat["selected"] or seat["available"]]
    selected_keys = {seat["key"] for seat in selectable if seat["selected"]}
    remaining = target - len(selected_keys)
    available = [seat for seat in selectable if seat["available"]]
    if remaining <= 0:
        return []
    if len(available) < remaining:
        if remaining == 2 and not selected_keys:
            paired_controls = [seat for seat in available if seat["width"] >= 64]
            if paired_controls:
                paired_controls.sort(
                    key=lambda seat: (
                        central_rank(seat["center_x"], seat["row"]),
                        seat["top"],
                        seat["left"],
                        seat["key"],
                    )
                )
                return [paired_controls[0]["key"]]
        return []

    rows: dict[tuple[Any, int], list[dict[str, Any]]] = {}
    for seat in selectable:
        row_key = (seat["row"], round(seat["top"] / 2))
        rows.setdefault(row_key, []).append(seat)

    visual_row_numbers = {
        row_key: index
        for index, row_key in enumerate(
            sorted(
                rows,
                key=lambda key: (
                    sum(seat["top"] for seat in rows[key]) / len(rows[key]),
                    str(key),
                ),
            ),
            start=1,
        )
    }

    candidates: list[tuple[Any, ...]] = []
    for row_key, row_seats in rows.items():
        row_seats.sort(key=lambda seat: seat["left"])
        known_rows = sorted(
            seat["row"] for seat in row_seats if seat["row"] is not None
        )
        effective_row = (
            known_rows[len(known_rows) // 2]
            if known_rows
            else visual_row_numbers[row_key]
        )
        runs: list[list[dict[str, Any]]] = []
        run: list[dict[str, Any]] = []
        for seat in row_seats:
            if run:
                previous = run[-1]
                edge_gap = seat["left"] - (previous["left"] + previous["width"])
                numbers_adjacent = (
                    seat["number"] is None
                    or previous["number"] is None
                    or abs(seat["number"] - previous["number"]) == 1
                )
                if edge_gap > 8 or not numbers_adjacent:
                    runs.append(run)
                    run = []
            run.append(seat)
        if run:
            runs.append(run)

        for seat_run in runs:
            if len(seat_run) < target:
                continue
            for start in range(len(seat_run) - target + 1):
                window = seat_run[start : start + target]
                window_keys = {seat["key"] for seat in window}
                if selected_keys and not selected_keys.issubset(window_keys):
                    continue
                to_click = [seat["key"] for seat in window if not seat["selected"]]
                if len(to_click) != remaining:
                    continue
                left_remainder = start
                right_remainder = len(seat_run) - (start + target)
                orphan_penalty = int(left_remainder == 1 or right_remainder == 1)
                block_center = sum(
                    seat["left"] + seat["width"] / 2 for seat in window
                ) / len(window)
                centre_side_bias = 0 if block_center <= layout_center else 1
                candidates.append(
                    (
                        central_rank(block_center, effective_row),
                        orphan_penalty,
                        centre_side_bias,
                        window[0]["top"],
                        window[0]["left"],
                        tuple(to_click),
                        to_click,
                    )
                )

    if candidates:
        candidates.sort(key=lambda item: item[:-1])
        return candidates[0][-1]

    # Under heavy load, exact adjacent seats may no longer exist. Pick any
    # available seats rather than waiting for an ideal block that will not appear.
    available.sort(
        key=lambda seat: (
            central_rank(seat["center_x"], seat["row"]),
            0 if seat["left"] + seat["width"] / 2 <= layout_center else 1,
            seat["top"],
            seat["left"],
            seat["key"],
        )
    )
    return [seat["key"] for seat in available[:remaining]]


def _pick_anchor_seat_plan(
    seats: list[dict[str, Any]],
    *,
    target_count: int,
    seat_anchor: str,
    blocked_keys: set[str] | None = None,
) -> list[str]:
    """Prefer contiguous seats in expanding visual rings around an exact anchor."""
    target = max(1, int(target_count or 1))
    normalized = _normalize_seat_map(seats, blocked_keys)
    row, number = _parse_anchor_row_number(seat_anchor)
    anchor = next(
        (
            seat
            for seat in normalized
            if seat["row"] == row and seat["number"] == number
        ),
        None,
    )
    if anchor is None:
        return []

    selectable = [seat for seat in normalized if seat["selected"] or seat["available"]]
    selected_keys = {seat["key"] for seat in selectable if seat["selected"]}
    remaining = target - len(selected_keys)
    available = [seat for seat in selectable if seat["available"]]
    if remaining <= 0:
        return []

    pitch_x, pitch_y = _seat_map_pitch(normalized)
    if len(available) < remaining:
        if remaining == 2 and not selected_keys:
            paired_controls = [seat for seat in available if seat["width"] >= 64]
            if paired_controls:
                paired_controls.sort(
                    key=lambda seat: _spiral_rank(
                        seat,
                        anchor,
                        pitch_x,
                        pitch_y,
                    )
                )
                return [paired_controls[0]["key"]]
        return []

    rows: dict[tuple[Any, int], list[dict[str, Any]]] = {}
    for seat in selectable:
        rows.setdefault((seat["row"], round(seat["top"] / 2)), []).append(seat)

    candidates: list[tuple[Any, ...]] = []
    for row_seats in rows.values():
        row_seats.sort(key=lambda seat: seat["left"])
        runs: list[list[dict[str, Any]]] = []
        run: list[dict[str, Any]] = []
        for seat in row_seats:
            if run:
                previous = run[-1]
                edge_gap = seat["left"] - (previous["left"] + previous["width"])
                numbers_adjacent = (
                    seat["number"] is None
                    or previous["number"] is None
                    or abs(seat["number"] - previous["number"]) == 1
                )
                if edge_gap > 8 or not numbers_adjacent:
                    runs.append(run)
                    run = []
            run.append(seat)
        if run:
            runs.append(run)

        for seat_run in runs:
            if len(seat_run) < target:
                continue
            for start in range(len(seat_run) - target + 1):
                window = seat_run[start : start + target]
                window_keys = {seat["key"] for seat in window}
                if selected_keys and not selected_keys.issubset(window_keys):
                    continue
                to_click = [seat["key"] for seat in window if not seat["selected"]]
                if len(to_click) != remaining:
                    continue
                spiral_ranks = [
                    _spiral_rank(seat, anchor, pitch_x, pitch_y)
                    for seat in window
                ]
                left_remainder = start
                right_remainder = len(seat_run) - (start + target)
                orphan_penalty = int(left_remainder == 1 or right_remainder == 1)
                candidates.append(
                    (
                        max(rank[0] for rank in spiral_ranks),
                        sum(rank[1] for rank in spiral_ranks),
                        tuple(sorted(spiral_ranks)),
                        orphan_penalty,
                        tuple(to_click),
                        to_click,
                    )
                )

    if candidates:
        candidates.sort(key=lambda item: item[:-1])
        return candidates[0][-1]

    available.sort(
        key=lambda seat: _spiral_rank(seat, anchor, pitch_x, pitch_y)
    )
    return [seat["key"] for seat in available[:remaining]]


def _pick_top_right_seat_plan(
    seats: list[dict[str, Any]],
    *,
    target_count: int,
    blocked_keys: set[str] | None = None,
) -> list[str]:
    """Take any available seats from the visual top-right without adjacency waits."""
    target = max(1, int(target_count or 1))
    normalized = _normalize_seat_map(seats, blocked_keys)
    selectable = [seat for seat in normalized if seat["selected"] or seat["available"]]
    selected_count = sum(1 for seat in selectable if seat["selected"])
    remaining = target - selected_count
    if remaining <= 0:
        return []
    available = [seat for seat in selectable if seat["available"]]
    if len(available) < remaining:
        if remaining == 2 and selected_count == 0:
            paired_controls = [seat for seat in available if seat["width"] >= 64]
            if paired_controls:
                paired_controls.sort(
                    key=lambda seat: (
                        seat["top"],
                        -(seat["left"] + seat["width"]),
                        seat["key"],
                    )
                )
                return [paired_controls[0]["key"]]
        return []
    available.sort(
        key=lambda seat: (
            seat["top"],
            -(seat["left"] + seat["width"]),
            seat["key"],
        )
    )
    return [seat["key"] for seat in available[:remaining]]


def _click_one_seat_js(seat_key: str) -> str:
    return CLICK_ONE_SEAT_JS_TEMPLATE.replace(
        "__SEAT_KEY__",
        json.dumps(str(seat_key), ensure_ascii=True),
    )


def _click_seat_next_js(target_count: int, expected_keys: list[str] | None = None) -> str:
    return CLICK_SEAT_NEXT_JS_TEMPLATE.replace(
        "__TARGET_COUNT__", str(int(target_count)),
    ).replace("__EXPECTED_KEYS__", json.dumps(expected_keys, ensure_ascii=True))


def _set_ticket_quantity_js(row_id: int, target_count: int, expected_identity: str = "") -> str:
    return (
        SET_TICKET_QUANTITY_JS_TEMPLATE.replace("__ROW_ID__", str(int(row_id)))
        .replace("__TARGET_COUNT__", str(int(target_count)))
        .replace("__EXPECTED_IDENTITY__", json.dumps(str(expected_identity), ensure_ascii=True))
    )


def _click_showtime_js(target: dict[str, Any]) -> str:
    return CLICK_SHOWTIME_JS_TEMPLATE.replace(
        "__TARGET_ID__",
        json.dumps(str(target.get("optionId") or "")),
    ).replace(
        "__TARGET_TEXT__",
        json.dumps(str(target.get("text") or "")),
    )


async def read_showtime_options(*, cdp_url: str, page_url_substring: str) -> list[dict[str, Any]]:
    cdp = CDPTakeoverEngine()
    try:
        await cdp.connect(cdp_url=cdp_url, page_url_substring=page_url_substring)
        payload = await cdp.evaluate(READ_SHOWTIME_BUTTONS_JS)
        return list(payload or [])
    finally:
        await cdp.close()


READ_EVENT_PAGE_INFO_JS = r"""
(() => {
  if (!/^\/ticketing\/selectEvents\//i.test(location.pathname)) return null;
  const text = n => String(n?.textContent || "").replace(/\s+/g, " ").trim();
  const venue = [...document.querySelectorAll("h2,h3")].map(text).find(s => /影城/.test(s) && s.length <= 30) || "";
  return {movie: text(document.querySelector("h1")).slice(0, 120), venue};
})()
"""


async def read_event_page_info(*, cdp_url: str, page_url_substring: str) -> dict[str, str]:
    """Movie title and cinema name shown on the showtime (event) page; read-only."""
    cdp = CDPTakeoverEngine(command_timeout=5.0)
    try:
        await cdp.connect(cdp_url=cdp_url, page_url_substring=page_url_substring)
        payload = await cdp.evaluate(READ_EVENT_PAGE_INFO_JS)
    finally:
        await cdp.close()
    payload = payload if isinstance(payload, dict) else {}
    return {key: str(payload.get(key) or "").strip() for key in ("movie", "venue")}


class ShowtimesTakeoverFlow:
    """Take over a ShowTimes tab and stop before touching confirmOrder controls."""

    def __init__(self, config: AppConfig, event: EventConfig, session: SessionConfig | None = None):
        self.config = config
        self.event = event
        self.session = session
        self.timing = config.showtimes
        self.cdp = CDPTakeoverEngine(auto_accept_dialogs=False)
        self._status_callback: Callable[[str], None] | None = None
        self._warning_callback: Callable[[str], None] | None = None
        self._availability_callback: Callable[[str], None] | None = None
        self._availability_seen: set[str] = set()
        self.seat_availability_events: list[dict[str, Any]] = []
        self._booking_heading = ""
        self._selected_seat_labels: list[str] = []
        self._stop_requested = False
        self._last_state = ""
        self._last_wait_second: int | None = None
        self._last_seat_progress = ""
        self._seat_checkout_active = False
        self._seat_blacklist: set[str] = set()
        self._seat_attempted_keys: set[str] = set()
        # Seats the site refused to hold after leaving the seat page; survives page changes.
        self._seat_rejected_keys: set[str] = set()
        self._seat_next_inflight = False
        self._seat_next_started_at = 0.0
        self._seat_unavailable_reported = False
        self._seat_unavailable_since = 0.0
        self._seat_map_loading_reported = False
        self._seat_anchor_fallback_reported = False
        self._auth_gate_reported = False
        self._auth_gate_active = False
        self._auth_gate_alerted_at = 0.0
        self._auth_gate_since = 0.0
        self._auth_login_attempts = 0
        self._auth_login_next_at = 0.0
        self._auth_login_note = ""
        self._auth_gate_needs_alert = False
        self._auth_gate_stage = ""
        self._prelogin_next_at = 0.0
        self._prelogin_last_status = ""
        self._prelogin_streak = 0
        self._prelogin_opens = 0
        self._prelogin_confirmed = False
        self._prelogin_warned = False
        self._ticket_rows_missing_reported = False
        self._ticket_row_missing_since = 0.0
        self._bundle_fallback_reported = ""
        self._bundle_only_signature: tuple[str, ...] = ()
        self._bundle_only_since = 0.0
        self._general_tab_checked = False
        self._meal_choice_bundles: set[str] = set()
        self._meal_choice_warned = False
        self._ticket_quantity_done = False
        self._ticket_next_inflight = False
        self._ticket_next_started_at = 0.0
        self._ticket_popup_confirmed = False
        self._ticket_target_identity = ""
        self._ticket_page_path = ""
        self._ticket_count_lost_since = 0.0
        self._ticket_count_lost_tried_at = 0.0
        self._ticket_count_lost_tries = 0
        self._seat_count_mismatch_warned = False
        self._connection_failures = 0
        self._waiting_for = ""
        self._waiting_since = 0.0
        self._waiting_noticed = False
        # Opt-in only: off unless the panel switch (config) or SHOWTIMES_SEAT_URL_FALLBACK=1 enables it.
        self._seat_url_fallback_enabled = (
            bool(getattr(config.showtimes, "seat_url_fallback", False))
            or os.environ.get("SHOWTIMES_SEAT_URL_FALLBACK") == "1"
        )
        self._seat_url_verified = False
        self._ticket_submission_url = ""
        self._ticket_submission_context: dict[str, str] = {}
        self._seat_url_attempted: set[str] = set()
        self._seat_url_pending = False
        self._seat_url_started_at = 0.0
        self._concessions_next_inflight = False
        self._concessions_next_started_at = 0.0
        self._concessions_wait_since = 0.0
        self._sale_time = _parse_sale_time(event.sale_time)
        self._invalid_sale_time = bool(str(event.sale_time or "").strip()) and self._sale_time is None
        self._official_sale_time: datetime | None = None
        # The site refused a click but its message carried no opening time.
        self._sale_refused_without_time = False
        self._sale_time_probed = False
        self._last_presale_message = ""
        self._target_event_url = ""
        self._event_restore_pending = False
        self._event_restore_inflight = False
        self._event_restore_started_at = 0.0
        self._showtime_click_attempts = 0
        self._showtime_missing_reported = False
        self.last_success_info = ""
        self._seat_coordinator: SeatCoordinator | None = None
        self._seat_owner = ""
        self._coordinated_event_key = ""
        self._target_websocket = ""
        self._coordination_wait_reported = False

    def set_target_websocket(self, websocket_url: str) -> None:
        """Pin managed jobs to an exact CDP target, including reconnects."""
        parsed = urlparse(websocket_url)
        if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise ValueError("Managed ShowTimes target must be a local Chrome websocket")
        self._target_websocket = websocket_url

    def set_seat_coordinator(self, coordinator: SeatCoordinator, owner: str) -> None:
        cleared = coordinator.begin_run(owner)
        self._seat_coordinator = coordinator
        self._seat_owner = owner
        if cleared:
            self._report(f"新一輪任務開始，已自動清除 {cleared} 席舊的本機避讓。")

    def _observe_coordinated_event(self, url: str) -> bool:
        if self._seat_coordinator is None:
            return True
        parsed = urlparse(url)
        if parsed.hostname not in {"showtimes.com.tw", "www.showtimes.com.tw"}:
            return True
        if re.fullmatch(
            r"/ticketing/?|/ticketing/selectEvents/[^?#]+|/ticketing/cart/selectTicketTypes/\d+/?",
            parsed.path, re.I,
        ):
            self._seat_coordinator.release(self._seat_owner)
        match = re.fullmatch(r"/ticketing/cart/selectTicketTypes/(\d+)/?", parsed.path, re.I)
        if not match:
            return True
        key = f"showtimes:{match[1]}"
        if self._coordinated_event_key and self._coordinated_event_key != key:
            self._warn("多開任務的實際場次 ID 已改變；已停止此任務，避免操作錯誤場次。")
            self.request_stop()
            return False
        if not self._coordinated_event_key:
            self._coordinated_event_key = key
            self._report(f"Multi-job seat coordination: {key}")
        return True

    def _claim_seat_plan(self, seats: list[dict[str, Any]], plan: list[str]) -> bool:
        if self._seat_coordinator is None:
            return True
        if not self._coordinated_event_key:
            self._warn("多開選位尚未取得實際場次 ID；請從選票種或場次頁重新開始。")
            self.request_stop()
            return False
        selected = {str(seat.get("key") or "") for seat in seats if seat.get("selected")} - {""}
        claimed = self._seat_coordinator.claim(
            self._coordinated_event_key, self._seat_owner, selected | set(plan),
        )
        if not claimed and not self._coordination_wait_reported:
            self._report("其他任務已保留這組座位；重新挑選不同座位。")
        self._coordination_wait_reported = not claimed
        return claimed

    def set_status_callback(self, callback: Callable[[str], None]) -> None:
        self._status_callback = callback

    def set_warning_callback(self, callback: Callable[[str], None]) -> None:
        self._warning_callback = callback

    def set_availability_callback(self, callback: Callable[[str], None]) -> None:
        self._availability_callback = callback

    def _record_seat_availability(self, snapshot: dict[str, Any]) -> None:
        if not snapshot.get("routeOk"):
            return
        self._capture_booking_details(snapshot)
        seats = [seat for seat in snapshot.get("seats", []) if isinstance(seat, dict)]
        if not seats and not snapshot.get("mapReady"):
            return
        available = {
            str(seat.get("key") or seat.get("label") or "")
            for seat in seats if seat.get("available") and not seat.get("selected")
        } - {""}
        selected = {
            str(seat.get("key") or seat.get("label") or "")
            for seat in seats if seat.get("selected")
        } - {""}
        if not available and not selected:
            self._availability_seen.clear()
            return
        new_seats = available - self._availability_seen
        self._availability_seen.update(available | selected)
        if not new_seats:
            return
        timestamp = datetime.now(TAIPEI_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
        self.seat_availability_events.append({"time": timestamp, "available_count": len(available)})
        message = (
            f"{timestamp} 刷到空位：本次座位圖有 {len(available)} 個可選座位。"
            f"場次：{self.config.showtimes.showtime_keyword or self.event.date_keyword or '目前場次'}。"
            f"頁面標題：{self._booking_heading or '尚未讀取'}。"
            "此為掃描當下數量，尚未代表成功保留。"
        )
        self._report(message)
        if self._availability_callback:
            self._availability_callback(message)

    def _capture_booking_details(self, snapshot: dict[str, Any]) -> None:
        if not snapshot.get("routeOk"):
            return
        heading = str(snapshot.get("pageHeading") or "").strip()
        if heading:
            self._booking_heading = heading
        self._selected_seat_labels = sorted({
            str(seat.get("label") or seat.get("key") or "")
            for seat in snapshot.get("seats", [])
            if isinstance(seat, dict) and seat.get("selected")
        } - {""})

    def notification_details(self) -> str:
        seats = "、".join(self._selected_seat_labels) or "未能確認座號"
        latest = self.seat_availability_events[-1] if self.seat_availability_events else None
        result = f"頁面標題：{self._booking_heading or '未讀取'}\n選取座位：{seats}"
        if latest:
            result += f"\n最近發現空位：{latest['time']}，{latest['available_count']} 個"
        return result

    def request_stop(self) -> None:
        self._stop_requested = True

    async def close(self) -> None:
        try:
            await self.cdp.close()
        finally:
            if self._seat_coordinator is not None:
                self._seat_coordinator.end_run(self._seat_owner)

    def _report(self, message: str) -> None:
        logger.info("[showtimes] %s", message)
        if self._status_callback:
            self._status_callback(message)

    def _warn(self, message: str) -> None:
        self._report(f"[warning] {message}")
        if self._warning_callback:
            self._warning_callback(message)

    def _seat_selection_mode(self) -> str:
        return normalize_showtimes_seat_selection_mode(
            self.config.showtimes.seat_selection_mode,
            legacy_manual=self.config.showtimes.manual_seat_selection,
        )

    @staticmethod
    def _state_from_url(url: str, js_state: str) -> str:
        lower = str(url or "").lower()
        if "/ticketing/cart/confirmorder" in lower:
            return "confirm_order"
        if "/ticketing/cart/selectconcessions" in lower:
            return "select_concessions"
        if "/ticketing/cart/selectseats" in lower:
            return "select_seats"
        if "/ticketing/cart/selecttickettypes/" in lower:
            return "select_ticket_types"
        if "/ticketing/selectevents/" in lower:
            return "select_events"
        return js_state or "unknown"

    async def _handle_auth_gate(self, info: dict[str, Any], state: str) -> bool:
        """Login wall at any stage: press 登入 automatically; alert on Discord only if that fails."""
        if not info.get("authGate"):
            if self._auth_gate_active:
                self._auth_gate_active = False
                self._report("登入已完成，繼續搶票流程。")
            return False
        now = asyncio.get_running_loop().time()
        if not self._auth_gate_active:
            self._auth_gate_active = True
            self._auth_gate_since = now
            self._auth_login_attempts = 0
            self._auth_login_next_at = now + _AUTH_LOGIN_DELAY_SECONDS
            self._auth_login_note = ""
            self._auth_gate_needs_alert = True
            stage = _AUTH_GATE_STAGE_LABELS.get(state, "訂票流程外的頁面")
            self._auth_gate_stage = stage
            self._report(
                f"撞到秀泰登入頁（{stage}）。密碼已填好的話，{_AUTH_LOGIN_DELAY_SECONDS:g} 秒後會自動按登入。"
            )
        elif now >= self._auth_login_next_at:
            if self._auth_login_attempts < _AUTH_LOGIN_MAX_ATTEMPTS:
                await self._press_login(now)
            else:       # the last press also had its full wait, and the wall is still here
                self._alert_login_needed(now, f"已自動按 {_AUTH_LOGIN_MAX_ATTEMPTS} 次登入仍未成功，不再自動按")
        await asyncio.sleep(1.0)
        return True

    def _alert_login_needed(self, now: float, reason: str) -> None:
        """Auto-login cannot get past this wall: tell the user, once per wall."""
        if not self._auth_gate_needs_alert:
            return
        if (self._auth_gate_alerted_at
                and now - self._auth_gate_alerted_at < _AUTH_GATE_ALERT_INTERVAL_SECONDS):
            return      # alerted moments ago; sent later if the wall is still here
        self._auth_gate_needs_alert = False
        self._auth_gate_alerted_at = now
        self._warn(
            f"秀泰自動登入失敗（{self._auth_gate_stage}）：{reason}。"
            "請到這個任務的 Chrome 手動登入，登入後會自動繼續。"
        )

    async def _prelogin_before_sale(self) -> bool:
        """Last 10 minutes before the sale: open the login box if the header says we are logged out.

        Returns True when the box was opened; _handle_auth_gate takes over from there.
        """
        sale_time = self._official_sale_time or self._sale_time
        if sale_time is None:
            return False
        seconds_left = (sale_time - datetime.now(TAIPEI_TIMEZONE)).total_seconds()
        now = asyncio.get_running_loop().time()
        if not 0 < seconds_left <= _PRELOGIN_WINDOW_SECONDS or now < self._prelogin_next_at:
            return False

        payload = await self.cdp.evaluate(READ_HEADER_LOGIN_JS)
        status = str(payload.get("status") or "unknown") if isinstance(payload, dict) else "unknown"
        self._prelogin_streak = self._prelogin_streak + 1 if status == self._prelogin_last_status else 1
        self._prelogin_last_status = status
        self._prelogin_next_at = now + _PRELOGIN_RETRY_SECONDS

        if status == "logged_in":
            self._prelogin_next_at = now + _PRELOGIN_RECHECK_SECONDS
            self._prelogin_opens = 0
            if not self._prelogin_confirmed:
                self._prelogin_confirmed = True
                self._report("開賣前檢查：秀泰已登入。")
            return False
        if status == "unknown" and self._prelogin_streak >= _PRELOGIN_UNKNOWN_LIMIT:
            self._warn_prelogin("看不出秀泰有沒有登入（視窗太窄時登入鈕會收進選單）")
            return False
        # Seen twice in a row: right after a page load the header may say 登入 for a moment.
        if status != "logged_out" or self._prelogin_streak < 2:
            return False
        if self._prelogin_opens >= _PRELOGIN_MAX_OPENS:
            self._warn_prelogin(f"已主動開啟登入視窗 {_PRELOGIN_MAX_OPENS} 次，仍未登入")
            return False

        self._prelogin_opens += 1
        self._prelogin_confirmed = False
        self._prelogin_streak = 0
        self._prelogin_next_at = now + _PRELOGIN_RECHECK_SECONDS
        self._report(f"距離開賣約 {int(seconds_left // 60)} 分 {int(seconds_left % 60)} 秒，還沒登入，主動按下登入。")
        await self.cdp.dispatch_click(float(payload["x"]), float(payload["y"]))
        for _ in range(15):     # let the box render before anything else touches the page
            if self._stop_requested or (await self._read_state()).get("authGate"):
                break
            await asyncio.sleep(0.2)
        return True

    def _warn_prelogin(self, reason: str) -> None:
        if not self._prelogin_warned:
            self._prelogin_warned = True
            self._warn(f"開賣前登入檢查：{reason}。請到這個任務的 Chrome 確認登入。")

    async def _press_login(self, now: float) -> None:
        """Press the login button with a real click. Never types anything, never touches the CAPTCHA."""
        payload = await self.cdp.evaluate(READ_LOGIN_SUBMIT_JS)
        if not isinstance(payload, dict) or not payload.get("found"):
            reason = str(payload.get("reason") or "") if isinstance(payload, dict) else "unreadable"
            if reason != self._auth_login_note:      # say why once, keep checking every second
                self._auth_login_note = reason
                self._report(f"還不能自動按登入（{reason}）；等待中，也可以手動登入。")
            if reason == "captcha-pending" and now - self._auth_gate_since < _AUTH_CAPTCHA_GRACE_SECONDS:
                return
            self._alert_login_needed(now, _AUTH_LOGIN_BLOCK_LABELS.get(reason, "無法讀取登入頁"))
            return
        await self.cdp.dispatch_click(float(payload["x"]), float(payload["y"]))
        self._auth_login_attempts += 1
        self._auth_login_next_at = now + _AUTH_LOGIN_RETRY_SECONDS
        self._auth_login_note = ""
        self._report(
            f"已自動按下「{payload.get('label') or '登入'}」"
            f"（第 {self._auth_login_attempts}/{_AUTH_LOGIN_MAX_ATTEMPTS} 次）。"
        )

    async def _read_state(self) -> dict[str, Any]:
        payload = await self.cdp.evaluate(READ_PAGE_STATE_JS)
        if isinstance(payload, dict):
            return payload
        return {"state": "unknown", "url": "", "readyState": ""}

    async def _wait_for_stable_confirm_order(self) -> bool:
        """Observe only the URL; never inspect or act on confirmation controls."""
        self._report("Confirm order URL reached; observing stability without touching controls.")
        deadline = asyncio.get_running_loop().time() + CONFIRM_ORDER_STABILITY_SECONDS
        while not self._stop_requested:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(CONFIRM_ORDER_SCAN_SECONDS, remaining))
            if self._stop_requested:
                return False
            try:
                url = await self.cdp.evaluate('String(location.href || "")')
            except RECOVERABLE_CDP_ERRORS as exc:
                self._warn(
                    f"Could not verify confirm order stability ({exc}); stopped without "
                    "reloading or touching order controls. Please check the browser manually."
                )
                self.request_stop()
                return False
            if self._state_from_url(str(url or ""), "unknown") != "confirm_order":
                if (
                    _is_showtimes_ticketing_home_url(str(url or ""))
                    and _validated_select_events_url(self._target_event_url)
                ):
                    self._queue_event_restore()
                    self._report(
                        "Transient confirm order returned to the ShowTimes home page; "
                        "restoring the event captured in this run and retrying the same showtime."
                    )
                self._report("Confirm order page did not remain stable; resuming the current page flow.")
                return False
        return False

    async def _wait_page_ready(self, timeout: float = 1.5) -> dict[str, Any] | None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not self._stop_requested and asyncio.get_running_loop().time() < deadline:
            info = await self._read_state()
            state = self._state_from_url(
                str(info.get("url") or ""),
                str(info.get("state") or "unknown"),
            )
            if state == "confirm_order":
                return info
            if str(info.get("readyState") or "") in {"interactive", "complete"}:
                return
            await asyncio.sleep(0.03)

    async def _wait_for_sale_window(self) -> bool:
        """Hold the showtime click until the opening second. True: click now.

        The first click asks the site: it either goes straight in (already on
        sale) or names the opening time. No more clicks until that moment; each
        early one would only put another "not open yet" popup in the way.
        """
        sale_time = self._official_sale_time or self._sale_time
        if self._official_sale_time is None:
            if not self._sale_time_probed:
                return True
            if sale_time is None:
                if self._sale_refused_without_time:
                    await asyncio.sleep(PRESALE_UNKNOWN_RETRY_SECONDS)
                return True
        seconds_left = (sale_time - datetime.now(TAIPEI_TIMEZONE)).total_seconds()
        if seconds_left <= 0:
            self._last_wait_second = None
            return True
        self._report_sale_countdown(seconds_left)
        if seconds_left > PRESALE_WAIT_STEP_SECONDS * 1.5:
            await asyncio.sleep(PRESALE_WAIT_STEP_SECONDS)
            return False
        await asyncio.sleep(seconds_left + SALE_OPEN_MARGIN_SECONDS)
        return not self._stop_requested

    def _report_sale_countdown(self, seconds_left: float) -> None:
        """Every 5 minutes when far away, then every minute, 10 seconds, and each final second."""
        left = int(seconds_left)
        step = 300 if left > 600 else 60 if left > 60 else 10 if left > 10 else 1
        mark = left // step * step
        if mark != self._last_wait_second:
            self._last_wait_second = mark
            self._report(f"Sale opens in about {left}s; waiting to click at the opening second.")

    @staticmethod
    def _pick_showtime_option(
        options: list[dict[str, Any]],
        *,
        preferred_text: str = "",
        preferred_option_id: str = "",
    ) -> dict[str, Any] | None:
        if not options:
            return None

        normalized_pref = preferred_text.strip().lower()
        if preferred_option_id:
            hit = next(
                (
                    item
                    for item in options
                    if str(item.get("optionId") or "").strip() == preferred_option_id
                ),
                None,
            )
            if hit and (
                not normalized_pref
                or normalized_pref in str(hit.get("text") or "").strip().lower()
            ):
                return hit

        if normalized_pref:
            hit = next(
                (
                    item
                    for item in options
                    if normalized_pref in str(item.get("text") or "").strip().lower()
                ),
                None,
            )
            if hit:
                return hit

        if preferred_option_id or normalized_pref:
            return None
        return options[0]

    async def _click_showtime(self) -> bool:
        options = list(await self.cdp.evaluate(READ_SHOWTIME_BUTTONS_JS) or [])
        preferred_text = str(
            self.config.showtimes.showtime_keyword
            or self.event.date_keyword
            or ""
        ).strip()
        preferred_option_id = str(self.event.presale_code or "").strip()
        target = self._pick_showtime_option(
            options,
            preferred_text=preferred_text,
            preferred_option_id=preferred_option_id,
        )
        if not target:
            if not self._showtime_missing_reported:
                self._showtime_missing_reported = True
                self._report("Target showtime is not present on the current event page; waiting for refresh.")
            return False
        self._showtime_missing_reported = False

        result = await self.cdp.evaluate(_click_showtime_js(target))
        if not isinstance(result, dict) or not result.get("clicked"):
            self._report("Target showtime changed before the guarded click; rescanning.")
            return False
        self._sale_time_probed = True
        self._showtime_click_attempts += 1
        if self._showtime_click_attempts == 1 or self._showtime_click_attempts % 10 == 0:
            self._report(
                f"Clicked target showtime: {target.get('text') or '(unknown)'} "
                f"(attempt {self._showtime_click_attempts})"
            )
        return True

    @staticmethod
    def _row_identity(row: dict[str, Any]) -> str:
        identity = str(row.get("identity") or row.get("label") or "").strip()
        # Selected cards gain a "✕ 2" badge in front of the name; ignore it.
        return _SELECTED_BADGE_RE.sub("", identity)

    @staticmethod
    def _row_quantity(row: dict[str, Any] | None) -> int:
        try:
            return int((row or {}).get("quantity"))
        except (TypeError, ValueError):
            return -1

    @staticmethod
    def _direct_ticket_row(rows: list[dict[str, Any]], ticket_type: str) -> dict[str, Any] | None:
        """The row whose name matches ``ticket_type`` (a pure ticket for standard types)."""
        standard = ticket_type.strip().lower() in _STANDARD_TICKET_TYPES
        include = _ticket_keywords(ticket_type)
        exclude = _ticket_exclude_keywords(ticket_type)

        candidates: list[tuple[int, int, dict[str, Any]]] = []
        for index, row in enumerate(rows):
            identity = ShowtimesTakeoverFlow._row_identity(row).lower()
            if not identity or not _contains_any(identity, include):
                continue
            if standard and (_PACKAGE_TICKET_RE.search(identity) or _contains_any(identity, exclude)):
                continue
            # Prefer names that start with the keyword ("全票 NT$330" over "早場全票").
            starts = any(identity.startswith(word.lower()) for word in include)
            candidates.append((0 if starts else 1, index, row))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[0][2]

    @staticmethod
    def _fallback_ticket_row(rows: list[dict[str, Any]], position: int = 0) -> dict[str, Any] | None:
        """No row of the asked type: the chosen position, else event ticket, else first.

        ``position`` (1-based, top to bottom) is the user's explicit choice; when
        it is 0 or the page has fewer products, the automatic order applies: a
        non-discount event ticket (連映場／活動票), then the first plain
        non-discount ticket, then the first non-bundle, then the first row.
        """
        named = [(ShowtimesTakeoverFlow._row_identity(row).lower(), row) for row in rows]
        named = [(identity, row) for identity, row in named if identity]
        if 1 <= position <= len(named):
            return named[position - 1][1]
        plain = [
            (identity, row) for identity, row in named
            if not _PACKAGE_TICKET_RE.search(identity)
        ]
        regular = [
            (identity, row) for identity, row in plain
            if not _contains_any(identity, _DISCOUNT_TICKET_KEYWORDS)
        ]
        event = [row for identity, row in regular if _contains_any(identity, _EVENT_TICKET_KEYWORDS)]
        if event:
            return event[0]
        for group in (regular, plain, named):
            if group:
                return group[0][1]
        return None

    @staticmethod
    def _pick_ticket_row(rows: list[dict[str, Any]], ticket_type: str,
                         fallback_position: int = 0) -> dict[str, Any] | None:
        """Return the single product row to buy for ``ticket_type`` or ``None``.

        Standard types (full/student/...): a pure movie ticket of that type wins.
        If the screening does not sell it (連映場、活動場、只賣套票), the event
        ticket is used, otherwise the first product on the page.
        A custom ``ticket_type`` (e.g. a bundle name) matches that product by name
        and never falls back.
        """
        if not rows:
            return None
        row = ShowtimesTakeoverFlow._direct_ticket_row(rows, ticket_type)
        if row is not None or ticket_type.strip().lower() not in _STANDARD_TICKET_TYPES:
            return row
        return ShowtimesTakeoverFlow._fallback_ticket_row(rows, fallback_position)

    @staticmethod
    def _is_bundle_row(row: dict[str, Any]) -> bool:
        return bool(_PACKAGE_TICKET_RE.search(ShowtimesTakeoverFlow._row_identity(row)))

    async def _apply_row_quantity(self, row: dict[str, Any], target: int) -> int:
        """Drive one row to ``target`` with verified DOM clicks; return the final count."""
        try:
            row_id = int(row.get("rowId") or 0)
        except (TypeError, ValueError):
            return -1
        identity = self._row_identity(row)
        current = self._row_quantity(row)
        for _ in range(10):
            if current == target:
                break
            result = await self.cdp.evaluate(_set_ticket_quantity_js(row_id, target, identity))
            if not isinstance(result, dict):
                return -1
            current = self._row_quantity(result)
            if result.get("reason") == "row-mismatch":
                return -1
            if current != target and not result.get("changed"):
                break
        return current

    def _ticket_row_missing(self, ticket_type: str, rows: list[dict[str, Any]]) -> None:
        """Stop (once the page has settled) when no pure movie ticket exists."""
        now = asyncio.get_running_loop().time()
        if not self._ticket_row_missing_since:
            self._ticket_row_missing_since = now
            self._report(f"Ticket rows found but no '{ticket_type}' movie ticket yet; re-checking.")
            return
        if now - self._ticket_row_missing_since < _TICKET_ROW_MISSING_GRACE_SECONDS:
            return
        names = "、".join(self._row_identity(row)[:24] for row in rows[:6])
        self._warn(
            f"找不到可購買的票種（{ticket_type}），已停止。"
            f"頁面上的票種：{names}"
        )
        self.request_stop()

    async def _open_ticket_tab(self, label: str) -> list[dict[str, Any]] | None:
        """Switch the ticket page to a tab and return its rows; ``None`` when it has no such tab."""
        result = await self.cdp.evaluate(_open_ticket_tab_js(label))
        if not isinstance(result, dict) or not result.get("opened"):
            return None
        return list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])

    async def _rows_from_the_right_tab(
        self, rows: list[dict[str, Any]], ticket_type: str, fallback_position: int
    ) -> list[dict[str, Any]]:
        """Look behind 一般票種 before settling for a bundle.

        Order: the asked ticket on either tab, then a normal or event ticket under
        一般票種, then the bundles. A chosen fallback position counts on the tab the
        site opens with.
        """
        if self._direct_ticket_row(rows, ticket_type) is not None:
            return rows
        page = await self.cdp.evaluate(READ_TICKET_TABS_JS)
        tabs = page.get("tabs") if isinstance(page, dict) else None
        if not isinstance(tabs, list) or TICKET_TAB_GENERAL not in tabs:
            return rows
        if not self._general_tab_checked:
            general = await self._open_ticket_tab(TICKET_TAB_GENERAL)
            if general is None:
                return rows
            if self._direct_ticket_row(general, ticket_type) is not None:
                self._report(f"已切到「{TICKET_TAB_GENERAL}」選票。")
                return general
            standard = ticket_type.strip().lower() in _STANDARD_TICKET_TYPES
            if standard and not fallback_position and any(
                not self._is_bundle_row(row)
                and not _contains_any(self._row_identity(row).lower(), _DISCOUNT_TICKET_KEYWORDS)
                for row in general
            ):
                return general
            self._general_tab_checked = True
        if TICKET_TAB_BUNDLE not in tabs:
            return rows
        return await self._open_ticket_tab(TICKET_TAB_BUNDLE) or rows

    async def _answer_meal_chooser(self, identity: str, *, chosen_by_user: bool) -> None:
        """A bundle that needs a meal choice cannot be counted up; move on or ask the user."""
        result = await self.cdp.evaluate(ANSWER_MEAL_CHOOSER_JS)
        if not isinstance(result, dict) or not result.get("open") or result.get("accepted"):
            return
        self._meal_choice_bundles.add(identity)
        if chosen_by_user:
            self._warn_meal_choice(identity)
        else:
            self._report(f"這個套票要先選餐點，改選別的：{identity[:40]}")

    def _warn_meal_choice(self, identity: str) -> None:
        if not self._meal_choice_warned:
            self._meal_choice_warned = True
            self._warn(f"套票要先選餐點，程式不會替你選。請在這個視窗自己選好票種，再按下一步：{identity[:40]}")

    async def _set_ticket_quantity(self) -> bool:
        rows = list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])
        ticket_type = str(self.config.showtimes.ticket_type or "full").strip() or "full"
        try:
            fallback_position = int(getattr(self.config.showtimes, "ticket_fallback_index", 0) or 0)
        except (TypeError, ValueError):
            fallback_position = 0
        if not rows:
            hidden = await self.cdp.evaluate(OPEN_HIDDEN_BUNDLE_TAB_JS)
            if isinstance(hidden, dict) and hidden.get("opened"):
                self._report(f"網站沒有顯示票種，已切到「{TICKET_TAB_BUNDLE}」。")
                rows = list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])
        rows = await self._rows_from_the_right_tab(rows, ticket_type, fallback_position)
        if not rows:
            return False

        chosen_by_user = bool(fallback_position) or ticket_type.lower() not in _STANDARD_TICKET_TYPES
        usable = [r for r in rows if chosen_by_user or self._row_identity(r) not in self._meal_choice_bundles]
        row = self._pick_ticket_row(usable, ticket_type=ticket_type, fallback_position=fallback_position)
        if not row and self._meal_choice_bundles:
            self._warn_meal_choice(self._row_identity(rows[0]))
            return False
        if not row:
            self._ticket_row_missing(ticket_type, rows)
            return False
        self._ticket_row_missing_since = 0.0
        target_identity = self._row_identity(row)
        if self._direct_ticket_row(rows, ticket_type) is None:
            # Substitute product: make sure it is not a half-rendered list where
            # the asked ticket shows up a moment later.
            signature = tuple(self._row_identity(item) for item in rows)
            now = asyncio.get_running_loop().time()
            if signature != self._bundle_only_signature:
                self._bundle_only_signature = signature
                self._bundle_only_since = now
                return False
            if now - self._bundle_only_since < _BUNDLE_FALLBACK_SETTLE_SECONDS:
                return False
            if self._bundle_fallback_reported != target_identity:
                self._bundle_fallback_reported = target_identity
                kind = "套票" if self._is_bundle_row(row) else "票種"
                self._report(f"此場沒有指定票種（{ticket_type}），改選{kind}：{target_identity[:40]}")
        else:
            self._bundle_only_signature = ()
        target_count = max(1, int(self.event.ticket_count or 2))

        # Anything else already in the cart (an earlier attempt, a bundle the
        # site pre-selected) is cleared so only the movie ticket is submitted.
        for other in rows:
            if self._row_identity(other) == target_identity or self._row_quantity(other) <= 0:
                continue
            if await self._apply_row_quantity(other, 0) != 0:
                self._report(f"Could not clear other product '{self._row_identity(other)[:24]}'; retrying.")
                return False
            self._report(f"Cleared other product '{self._row_identity(other)[:24]}'.")

        current = await self._apply_row_quantity(row, target_count)
        if current != target_count and self._is_bundle_row(row):
            await self._answer_meal_chooser(target_identity, chosen_by_user=chosen_by_user)
        if current != target_count:
            self._report(f"Ticket quantity not ready yet ({current}/{target_count}).")
            return False

        # Re-read the page: the target must still be the same product with the
        # requested count, and every other known quantity must be zero.
        verify_rows = list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])
        verify_row = next(
            (item for item in verify_rows if self._row_identity(item) == target_identity),
            None,
        )
        verify_qty = self._row_quantity(verify_row)
        if verify_qty != target_count:
            self._report(f"Ticket quantity not ready yet ({verify_qty}/{target_count}).")
            return False
        if any(
            self._row_quantity(item) > 0
            for item in verify_rows
            if self._row_identity(item) != target_identity
        ):
            self._report("Another product is still selected; re-checking before submit.")
            return False

        self._ticket_target_identity = target_identity
        self._report(f"Ticket quantity set: {target_identity[:24]} x {target_count}")
        return True

    async def _dismiss_presale_if_present(self) -> bool:
        """Close the "not open yet" popup. True: nothing else to do this round."""
        payload = await self.cdp.evaluate(READ_PRESALE_CLOSE_BUTTON_JS)
        if not isinstance(payload, dict) or not payload.get("clicked"):
            return False

        message = str(payload.get("message") or "").strip()
        observed = _parse_sale_time(str(payload.get("saleTime") or ""))
        if observed is None:
            observed = _parse_sale_time_from_message(message)
        self._sale_refused_without_time = observed is None
        if observed is not None:
            self._official_sale_time = observed

        if message != self._last_presale_message:
            self._last_presale_message = message
            suffix = (
                f" Official sale time: {observed.strftime('%Y-%m-%d %H:%M:%S %z')}."
                if observed is not None
                else ""
            )
            self._report(f"Sale is not open yet; closed the warning and will click when it opens.{suffix}")
        # Past the opening time a refusal is only a matter of moments: click again at once.
        sale_time = self._official_sale_time or self._sale_time
        return sale_time is None or sale_time > datetime.now(TAIPEI_TIMEZONE)

    def _queue_event_restore(self) -> None:
        self._event_restore_pending = True
        self._event_restore_inflight = False
        self._event_restore_started_at = 0.0

    async def _navigate_to_saved_event_page(self) -> bool:
        target_url = _validated_select_events_url(self._target_event_url)
        if not target_url:
            return False

        state_info = await self._read_state()
        state = self._state_from_url(
            str(state_info.get("url") or ""),
            str(state_info.get("state") or "unknown"),
        )
        if state in {
            "select_ticket_types",
            "select_seats",
            "select_concessions",
            "confirm_order",
        }:
            return False
        current_url = str(state_info.get("url") or "")
        try:
            current = urlparse(current_url)
        except ValueError:
            return False
        if current.scheme.lower() != "https" or (current.hostname or "").lower() not in {
            "www.showtimes.com.tw",
            "showtimes.com.tw",
        }:
            return False

        payload = await self.cdp.evaluate(_navigate_to_event_js(target_url))
        if not isinstance(payload, dict) or not payload.get("scheduled"):
            return False
        self._report("Returning to the saved event page to retry the same showtime.")
        return True

    async def _resume_saved_event_page(self, state: str, url: str) -> bool:
        if not self._event_restore_pending:
            return False
        if state == "confirm_order":
            return False
        if state in {"select_ticket_types", "select_seats", "select_concessions"}:
            self._event_restore_pending = False
            self._event_restore_inflight = False
            self._event_restore_started_at = 0.0
            self._report("Checkout already advanced; cancelled the saved event restore.")
            return False
        if not _validated_select_events_url(self._target_event_url):
            self._event_restore_pending = False
            self._report(
                "Cannot restore the event page because no safe selectEvents URL was captured; "
                "waiting for manual navigation."
            )
            return False

        current_event_identity = _select_events_identity(url)
        target_event_identity = _select_events_identity(self._target_event_url)
        if state == "select_events" and current_event_identity == target_event_identity:
            self._event_restore_pending = False
            self._event_restore_inflight = False
            self._event_restore_started_at = 0.0
            self._report("Saved event page restored; retrying the exact showtime.")
            return False

        loop = asyncio.get_running_loop()
        if (
            self._event_restore_inflight
            and loop.time() - self._event_restore_started_at
            < self.timing.event_restore_retry_seconds
        ):
            return True

        navigated = await self._navigate_to_saved_event_page()
        if navigated:
            self._event_restore_inflight = True
            self._event_restore_started_at = loop.time()
        return True

    async def _reload_stale_event_page(self) -> bool:
        payload = await self.cdp.evaluate(RELOAD_SELECT_EVENTS_JS)
        if not isinstance(payload, dict) or not payload.get("scheduled"):
            return False
        self._last_state = ""
        self._report("Sold-out state is stale; reloading the event page for released inventory.")
        return True

    async def _reload_stale_seat_page(self) -> bool:
        payload = await self.cdp.evaluate(RELOAD_SELECT_SEATS_JS)
        if not isinstance(payload, dict) or not payload.get("scheduled"):
            return False
        self._last_state = ""
        self._seat_blacklist.clear()
        self._seat_attempted_keys.clear()
        self._seat_next_inflight = False
        self._seat_next_started_at = 0.0
        self._seat_unavailable_reported = False
        self._seat_unavailable_since = 0.0
        self._seat_map_loading_reported = False
        self._last_seat_progress = ""
        self._event_restore_pending = False
        self._event_restore_inflight = False
        self._event_restore_started_at = 0.0
        self._report("Seat map had no usable seats; reloading it to check newly released seats.")
        return True

    def _note_waiting(self, what: str) -> None:
        """Remember what the site is busy with; tell the user once when it takes very long."""
        now = asyncio.get_running_loop().time()
        if what != self._waiting_for:
            self._waiting_for = what
            self._waiting_since = now
            self._waiting_noticed = False
        elif not self._waiting_noticed and now - self._waiting_since >= WAIT_NOTICE_SECONDS:
            self._waiting_noticed = True
            self._warn(
                f"秀泰{what}已超過 {WAIT_NOTICE_SECONDS:g} 秒。程式會繼續等，不重送也不重新載入，"
                "避免重新排隊；想放棄這個視窗請手動處理。"
            )

    def _clear_waiting(self) -> None:
        self._waiting_for = ""
        self._waiting_noticed = False

    async def _read_site_status(self) -> dict[str, Any]:
        """Is a cart request running? Also closes a "connection failed" message, if one is open."""
        payload = await self.cdp.evaluate(READ_SITE_STATUS_JS)
        return payload if isinstance(payload, dict) else {}

    async def _wait_for_site(self, state: str) -> bool:
        """True when this round must not touch the page: still processing, or just failed.

        A running request is only watched. Sending it again, or reloading, would
        throw away the time it already waited.
        """
        if state not in _CART_STATES:
            return False
        status = await self._read_site_status()
        now = asyncio.get_running_loop().time()
        if status.get("busy"):
            message = str(status.get("message") or "")
            if message.startswith("建立訂單中"):
                # Also after a reconnect: an order is on its way, whoever sent it.
                self._ticket_next_inflight = self._ticket_popup_confirmed = True
                self._ticket_next_started_at = now
                if state == "select_ticket_types":
                    await self._restore_wiped_ticket_count()
            elif message.startswith("保留座位中"):
                self._seat_next_inflight = True
                self._seat_next_started_at = now
            elif message.startswith("確認價格中"):
                self._concessions_next_inflight = True
                self._concessions_next_started_at = now
            self._note_waiting(f"處理中（{message.rstrip('.…')}）")
            await asyncio.sleep(PROCESSING_SCAN_SECONDS)
            return True
        if self._waiting_for.startswith("處理中"):
            self._clear_waiting()
        if status.get("failed"):
            await self._pause_after_connection_failure(str(status.get("message") or ""))
            return True
        return False

    async def _pause_after_connection_failure(self, message: str) -> None:
        """The site gave up on this request, so sending it again later is safe."""
        self._ticket_next_inflight = self._ticket_popup_confirmed = False
        self._ticket_next_started_at = 0.0
        self._seat_next_inflight = False
        self._seat_next_started_at = 0.0
        self._concessions_next_inflight = False
        self._concessions_next_started_at = 0.0
        self._concessions_wait_since = 0.0
        delay = min(CONNECTION_RETRY_MAX_SECONDS, 2.0 ** min(self._connection_failures, 5))
        self._connection_failures += 1
        self._report(f"秀泰回報「{message or '連線失敗'}」，這次請求已結束；{delay:g} 秒後再試，不排除座位。")
        deadline = asyncio.get_running_loop().time() + delay
        while not self._stop_requested and (left := deadline - asyncio.get_running_loop().time()) > 0:
            await asyncio.sleep(min(left, 0.5))

    async def _restore_wiped_ticket_count(self) -> None:
        """The page can empty its cart while the order is being created; put the count back.

        Nothing is sent: the running order already carries the right count, but the
        seat page reads this number and cannot hold seats when it is 0.
        """
        if not self._ticket_target_identity:
            return
        rows = list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])
        row = next((r for r in rows if self._row_identity(r) == self._ticket_target_identity), None)
        if self._row_quantity(row) != 0:
            return
        target = max(1, int(self.event.ticket_count or 2))
        if await self._apply_row_quantity(row, target) == target:
            self._report(f"票種張數被網頁清成 0，已補回 {target} 張（沒有重新送出）。")

    async def _return_for_lost_ticket_count(self) -> None:
        """Seat page with 0 ordered tickets: no seat can be held, so set the count again."""
        now = asyncio.get_running_loop().time()
        if not self._ticket_count_lost_since:
            self._ticket_count_lost_since = now
        if (now - self._ticket_count_lost_since < TICKET_COUNT_LOST_GRACE_SECONDS
                or (self._ticket_count_lost_tries
                    and now - self._ticket_count_lost_tried_at < TICKET_COUNT_LOST_RETRY_SECONDS)):
            return
        self._ticket_count_lost_tried_at = now
        self._ticket_count_lost_tries += 1
        if not self._ticket_page_path:
            if self._ticket_count_lost_tries == 1:
                self._warn("選位頁的票種張數是 0，選不了座位。請在這個視窗回票種頁重新選張數。")
            return
        payload = await self.cdp.evaluate(
            _cart_back_js(self._ticket_page_path, use_history=self._ticket_count_lost_tries % 2 == 1)
        )
        if isinstance(payload, dict) and payload.get("scheduled"):
            self._report("選位頁的票種張數變成 0，選不了座位；回票種頁重新設定張數。")

    async def _reopen_seat_page(self) -> None:
        """The seat map failed to load and the site left the seat page; the order still exists."""
        await self._read_site_status()  # closes the site's error message, if any
        use_history = self._connection_failures % 2 == 0
        await self._pause_after_connection_failure("無法取得座位圖")
        if self._stop_requested:
            return
        payload = await self.cdp.evaluate(
            _cart_back_js("/ticketing/cart/selectSeats", use_history=use_history)
        )
        if isinstance(payload, dict) and payload.get("scheduled"):
            self._report("重新打開選位頁讀座位圖；訂單沒有重送。")
        await asyncio.sleep(0.5)

    async def _try_seat_url_fallback(self, current_url: str, action: str) -> bool:
        if (not self._seat_url_fallback_enabled or action != "retry-ticket"
                or current_url != self._ticket_submission_url
                or self._seat_url_attempted
                or not all(self._ticket_submission_context.get(k) for k in ("heading", "session", "venue"))):
            return False
        self._seat_url_attempted.add(current_url)
        expression = NAVIGATE_SEATS_AFTER_FAILURE_JS.replace("__EXPECTED_URL__", json.dumps(current_url))
        payload = await self.cdp.evaluate(expression)
        if not isinstance(payload, dict) or not payload.get("scheduled"):
            return False
        self._seat_url_pending = True
        self._seat_url_started_at = asyncio.get_running_loop().time()
        self._report("票種表單已送出且明確回報無位；本輪嘗試一次網址進選位。")
        return True

    def _rearm_seat_url_fallback(self, state: str) -> bool:
        """Kicked off a verified seat page: allow one more jump after a fresh rejection."""
        if not self._seat_url_verified or state not in {"select_events", "select_ticket_types"}:
            return False
        self._seat_url_verified = False
        self._seat_url_attempted.clear()
        self._ticket_submission_url = ""
        self._ticket_submission_context = {}
        self._report("已離開選位頁；下次票種送出被拒後會再用網址回選位頁刷票。")
        return True

    async def _check_seat_url_arrival(self, state: str) -> bool:
        """True means defer all regular actions until identity and quantity are proven."""
        if not self._seat_url_pending:
            return False
        elapsed = asyncio.get_running_loop().time() - self._seat_url_started_at
        if state == "select_seats":
            seats = await self.cdp.evaluate(READ_SEAT_MAP_JS)
            if isinstance(seats, dict) and seats.get("routeOk") and seats.get("mapReady"):
                context = await self.cdp.evaluate(READ_FALLBACK_CONTEXT_JS)
                if (context != self._ticket_submission_context
                        or seats.get("requiredFromPage") != self.event.ticket_count):
                    self._warn("網址選位的場次或票數無法核對；已停止，不選座位。")
                    self.request_stop()
                    return True
                self._seat_url_pending = False
                self._seat_url_verified = True
                self._report("網址選位已核對電影、影城、日期時間及票數；開始選位頁流程。")
                return False
        if elapsed >= 30:
            self._warn("網址選位頁逾時或被退回，仍無法核對；已停止，請手動確認後重新開始正常流程。")
            self.request_stop()
        await asyncio.sleep(self.timing.ticket_status_scan_seconds)
        return True

    async def _recover_seat_not_reserved(self) -> bool:
        """Add-on page says the seat was not held: close it and go back to pick another."""
        payload = await self.cdp.evaluate(DISMISS_SEAT_NOT_RESERVED_JS)
        if not isinstance(payload, dict) or "dismissed" not in payload:
            return False
        if not payload.get("dismissed"):
            self._warn("秀泰回報座位尚未保留成功，但找不到關閉按鈕；已停止，交由你檢查。")
            self.request_stop()
            return True
        self._seat_rejected_keys.update(self._seat_attempted_keys)
        self._concessions_wait_since = 0.0
        self._concessions_next_inflight = False
        self._report("秀泰回報「座位尚未保留成功，請重新選位」；已關閉，回選位頁改選其他座位。")
        await asyncio.sleep(0.3)
        await self.cdp.evaluate(RETURN_TO_SEATS_JS)  # no-op when the site already went back
        await asyncio.sleep(self.timing.seat_release_retry_seconds)
        return True

    async def _click_popup_confirm(self) -> bool:
        payload = await self.cdp.evaluate(READ_POPUP_CONFIRM_BUTTON_JS)
        if not isinstance(payload, dict) or not payload.get("clicked"):
            return False
        self._report(f"Popup confirmed: {payload.get('label') or 'confirm'}")
        return True

    async def _handle_no_seat_if_present(self) -> str:
        payload = await self.cdp.evaluate(READ_NO_SEAT_OK_BUTTON_JS)
        if not isinstance(payload, dict):
            return ""
        action = str(payload.get("action") or "")
        if action == "reload-seat":
            self._availability_seen.clear()
            if await self._reload_stale_seat_page():
                self._report(
                    "No seats are currently free; reloading the seat page directly "
                    "without returning to the event page."
                )
            return action
        if action == "dismiss-event" and payload.get("clicked"):
            self._report(
                f"No seats for this showtime; dismissed popup "
                f"({payload.get('label') or 'confirm'})."
            )
            return action
        if action == "retry-ticket" and payload.get("clicked"):
            self._report(
                "Ticket submission found the no-seat warning; closed it and will retry now."
            )
            return action
        if action == "wait-ticket":
            return action
        return ""

    async def _click_next_button(self, step_name: str) -> bool:
        if step_name == "concessions":
            payload = await self.cdp.evaluate(SKIP_CONCESSIONS_JS)
            if isinstance(payload, dict) and payload.get("clicked"):
                self._concessions_wait_since = 0.0
                self._report(f"Skipped concessions with zero extras: {payload.get('label')}")
                return True
            reason = payload.get("reason") if isinstance(payload, dict) else "unreadable"
            if reason == "route-changed":
                return False
            if reason == "concession-dialog" and await self._recover_seat_not_reserved():
                return False
            if reason in {"concessions-not-empty", "ambiguous-skip"}:
                self._warn(f"加購頁有已選餐點或略過按鈕不明（{reason}）；已停止，交由你檢查。")
                self.request_stop()
                return False
            # The page is still rendering (no products / button yet): keep
            # re-checking for a short while instead of stopping on first sight.
            now = asyncio.get_running_loop().time()
            if not self._concessions_wait_since:
                self._concessions_wait_since = now
                self._report(f"Concessions page not ready yet ({reason}); re-checking.")
            elif now - self._concessions_wait_since >= _CONCESSIONS_SETTLE_SECONDS:
                detail = str(payload.get("detail") or "") if isinstance(payload, dict) else ""
                self._warn(
                    f"加購頁 {_CONCESSIONS_SETTLE_SECONDS:g} 秒內無法確認為零加購（{reason}）；"
                    "已停止，交由你檢查。" + (f"擋住的視窗：{detail}" if detail else "")
                )
                self.request_stop()
            return False
        expected_paths = {
            "ticket type": "/ticketing/cart/selecttickettypes/",
            "seat selection": "/ticketing/cart/selectseats",
            "concessions": "/ticketing/cart/selectconcessions",
        }
        expected_path = expected_paths.get(step_name)
        if not expected_path:
            return False
        expression = READ_NEXT_BUTTON_JS.replace(
            "__EXPECTED_PATH__",
            json.dumps(expected_path),
        )
        payload = await self.cdp.evaluate(expression)
        if not isinstance(payload, dict) or not payload.get("clicked"):
            return False
        self._report(f"Clicked next at {step_name}: {payload.get('label') or '(unknown)'}")
        return True

    @staticmethod
    def _seat_target_count(seat_payload: dict[str, Any], fallback_count: int) -> int:
        required_from_page = int(seat_payload.get("requiredFromPage") or 0)
        if required_from_page > 0:
            return required_from_page
        return fallback_count

    async def _continue_after_auto_seats(self, target_count: int) -> bool:
        expected_keys = None
        if self._availability_callback or self._seat_coordinator is not None:
            snapshot = await self.cdp.evaluate(READ_SEAT_MAP_JS)
            if isinstance(snapshot, dict):
                self._capture_booking_details(snapshot)
            if self._seat_coordinator is not None:
                if not isinstance(snapshot, dict) or not snapshot.get("routeOk"):
                    return False
                if int(snapshot.get("selectedCount") or 0) != target_count:
                    return False
                if not self._claim_seat_plan(list(snapshot.get("seats") or []), []):
                    await self._resolve_selected_seat_conflict(list(snapshot.get("seats") or []))
                    return False
                expected_keys = [
                    str(seat.get("key") or "") for seat in snapshot.get("seats", [])
                    if seat.get("selected")
                ]
        payload = await self.cdp.evaluate(_click_seat_next_js(target_count, expected_keys))
        if not isinstance(payload, dict) or not payload.get("clicked"):
            return False
        self._seat_next_inflight = True
        self._seat_next_started_at = asyncio.get_running_loop().time()
        self._report(
            f"Auto seat selection complete ({target_count}/{target_count}); "
            "sent seat lock immediately."
        )
        return True

    async def _resolve_selected_seat_conflict(self, seats: list[dict[str, Any]]) -> None:
        if self._seat_coordinator is None:
            return
        blocked = self._seat_coordinator.blocked(self._coordinated_event_key, self._seat_owner)
        conflicts = {str(seat.get("key") or "") for seat in seats if seat.get("selected")} & blocked
        if not conflicts:
            return
        self._seat_blacklist.update(conflicts)
        await self._clear_selected_seats()
        self._seat_attempted_keys.clear()
        self._seat_next_inflight = False
        self._seat_next_started_at = 0.0
        self._report("已取消與其他任務衝突的自動選位，下一輪改選不同座位。")

    async def _clear_selected_seats(self, max_clicks: int = 10) -> None:
        for _ in range(max_clicks):
            snapshot = await self.cdp.evaluate(READ_SEAT_MAP_JS)
            if not isinstance(snapshot, dict) or not snapshot.get("routeOk"):
                return
            selected = [
                seat
                for seat in list(snapshot.get("seats") or [])
                if isinstance(seat, dict) and seat.get("selected")
            ]
            if not selected:
                if (
                    self._seat_coordinator is not None
                    and snapshot.get("mapReady") is True
                    and not snapshot.get("loading")
                    and snapshot.get("selectedCount") == 0
                ):
                    self._seat_coordinator.release(self._seat_owner)
                return
            key = str(selected[0].get("key") or "")
            if not key:
                return
            await self.cdp.evaluate(_click_one_seat_js(key))

    async def _auto_select_seats(self) -> bool:
        loop = asyncio.get_running_loop()
        if self._seat_next_inflight:
            failure = await self.cdp.evaluate(CLICK_SEAT_ERROR_DIALOG_JS)
            if isinstance(failure, dict) and failure.get("dismissed"):
                lost = _CONNECTION_FAILURE_RE.search(str(failure.get("message") or ""))
                if lost:    # the seats were never judged: keep them selected and ask again
                    await self._pause_after_connection_failure(lost[0])
                    return False
                self._connection_failures = 0
                self._seat_blacklist.update(self._seat_attempted_keys)
                snapshot = await self.cdp.evaluate(READ_SEAT_MAP_JS)
                if isinstance(snapshot, dict):
                    self._seat_blacklist.update(
                        str(seat.get("key") or "")
                        for seat in list(snapshot.get("seats") or [])
                        if isinstance(seat, dict) and seat.get("selected")
                    )
                await self._clear_selected_seats()
                self._seat_attempted_keys.clear()
                self._seat_next_inflight = False
                self._seat_next_started_at = 0.0
                reason = str(failure.get("message") or "").strip()
                self._report(
                    "Seat lock failed; cleared the stale seats and will choose another block."
                    + (f" 秀泰訊息：{reason}" if reason else "")
                )
                return False
            if loop.time() - self._seat_next_started_at < 2.0:
                return True
            self._seat_next_inflight = False
            self._seat_next_started_at = 0.0
            self._report("Seat lock is still on the seat page; retrying the guarded next action.")

        # No cooldown and no waiting for the close animation: a dismissed dialog
        # that is still fading out is ignored (never read as a new failure), so
        # the next seat goes out right away. Only a still-open error is closed first.
        stale = await self.cdp.evaluate(CLICK_SEAT_ERROR_DIALOG_JS)
        if isinstance(stale, dict) and stale.get("dismissed"):
            return False

        snapshot = await self.cdp.evaluate(READ_SEAT_MAP_JS)
        if not isinstance(snapshot, dict) or not snapshot.get("routeOk"):
            return False

        seats = [seat for seat in list(snapshot.get("seats") or []) if isinstance(seat, dict)]
        map_ready = bool(snapshot.get("mapReady")) or bool(seats)
        if not map_ready:
            self._seat_unavailable_since = 0.0
            self._seat_unavailable_reported = False
            if not self._seat_map_loading_reported:
                self._seat_map_loading_reported = True
                self._report("Seat map is still loading; waiting without refreshing the page.")
            self._note_waiting("座位圖載入")
            return False
        self._seat_map_loading_reported = False
        if snapshot.get("ticketCountLost"):
            await self._return_for_lost_ticket_count()
            return False
        self._ticket_count_lost_since = 0.0
        self._clear_waiting()

        if self._seat_coordinator is not None and not self._coordinated_event_key:
            self._claim_seat_plan(seats, [])
            return False

        fallback_target = max(1, int(self.event.ticket_count or 2))
        self._record_seat_availability(snapshot)
        required_from_page = int(snapshot.get("requiredFromPage") or 0)
        if required_from_page > 0 and required_from_page != fallback_target:
            if not self._seat_count_mismatch_warned:
                self._seat_count_mismatch_warned = True
                self._warn(
                    f"選位頁訂的是 {required_from_page} 張，和設定的 {fallback_target} 張不同；"
                    "已停止選位，請回票種頁改張數。"
                )
            return False
        target_count = required_from_page or fallback_target
        selected_count = int(snapshot.get("selectedCount") or 0)
        progress = f"{selected_count}/{target_count}"
        if progress != self._last_seat_progress:
            self._last_seat_progress = progress
            self._report(f"Auto seat selection progress: {progress}")

        if selected_count > target_count:
            self._report("Too many seats are selected; refusing to continue automatically.")
            return False
        if selected_count == target_count:
            return await self._continue_after_auto_seats(target_count)

        blocked_keys = set(self._seat_blacklist) | self._seat_rejected_keys
        if self._seat_coordinator is not None:
            blocked_keys.update(self._seat_coordinator.blocked(
                self._coordinated_event_key, self._seat_owner,
            ))
        seat_mode = self._seat_selection_mode()
        if seat_mode == "top_right":
            plan = _pick_top_right_seat_plan(
                seats,
                target_count=target_count,
                blocked_keys=blocked_keys,
            )
        elif seat_mode == "center_anchor":
            seat_anchor = normalize_showtimes_seat_anchor(
                self.config.showtimes.seat_anchor,
                required=True,
            )
            if _find_anchor_seat(seats, seat_anchor) is None:
                if not self._seat_anchor_fallback_reported:
                    self._seat_anchor_fallback_reported = True
                    self._warn(
                        f"指定座位 {seat_anchor} 不存在於目前影廳；已改用自動中央選位。"
                    )
                plan = _pick_auto_seat_plan(
                    seats,
                    target_count=target_count,
                    blocked_keys=blocked_keys,
                )
            else:
                self._seat_anchor_fallback_reported = False
                plan = _pick_anchor_seat_plan(
                    seats,
                    target_count=target_count,
                    seat_anchor=seat_anchor,
                    blocked_keys=blocked_keys,
                )
        else:
            plan = _pick_auto_seat_plan(
                seats,
                target_count=target_count,
                blocked_keys=blocked_keys,
            )
        if not plan:
            self._claim_seat_plan(seats, [])
            if self._seat_rejected_keys:
                # Every remaining seat was refused once already: start over.
                self._seat_rejected_keys.clear()
                return False
            now = loop.time()
            if not self._seat_unavailable_reported:
                self._seat_unavailable_reported = True
                self._report("No usable seat combination is available yet; rescanning.")
            if self._seat_unavailable_since <= 0:
                self._seat_unavailable_since = now
            elif (
                selected_count == 0
                and now - self._seat_unavailable_since
                >= self.timing.seat_stale_refresh_seconds
            ):
                self._seat_unavailable_since = now
                await self._reload_stale_seat_page()
            return False
        self._seat_unavailable_reported = False
        self._seat_unavailable_since = 0.0

        if not self._claim_seat_plan(seats, plan):
            await self._resolve_selected_seat_conflict(seats)
            return False
        seat_key = plan[0]
        self._seat_attempted_keys.add(seat_key)
        result = await self.cdp.evaluate(_click_one_seat_js(seat_key))
        if not isinstance(result, dict):
            return False
        before = int(result.get("before") or 0)
        after = int(result.get("after") or before)
        if after > target_count:
            await self.cdp.evaluate(_click_one_seat_js(seat_key))
            self._seat_blacklist.add(seat_key)
            self._report(f"Seat {seat_key} auto-selected a pair that exceeds the target; trying another.")
            return False
        if after <= before:
            self._seat_blacklist.add(seat_key)
            return False
        if after == target_count:
            return await self._continue_after_auto_seats(target_count)
        return False

    async def _wait_manual_seat_selection(self) -> bool:
        fallback_target = max(1, int(self.event.ticket_count or 2))
        while not self._stop_requested:
            state_info = await self._read_state()
            state = self._state_from_url(
                str(state_info.get("url") or ""),
                str(state_info.get("state") or "unknown"),
            )
            if state != "select_seats":
                return True

            no_seat_action = await self._handle_no_seat_if_present()
            if no_seat_action:
                retry_delay = (
                    self.timing.seat_stale_refresh_seconds
                    if no_seat_action == "reload-seat"
                    else self.timing.seat_release_retry_seconds
                )
                await asyncio.sleep(retry_delay)
                return True
            await self._click_popup_confirm()

            snapshot = None
            if self._availability_callback or self._seat_coordinator is not None:
                snapshot = await self.cdp.evaluate(READ_SEAT_MAP_JS)
                if isinstance(snapshot, dict):
                    self._record_seat_availability(snapshot)
            seat_payload = await self.cdp.evaluate(READ_SEAT_STATUS_JS)
            if not isinstance(seat_payload, dict):
                seat_payload = {}
            selected_count = int(seat_payload.get("selectedCount") or 0)
            target_count = self._seat_target_count(seat_payload, fallback_target)
            progress = f"{selected_count}/{target_count}"
            if progress != self._last_seat_progress:
                self._last_seat_progress = progress
                self._report(f"Manual seat selection progress: {progress}")

            if selected_count >= target_count:
                if self._seat_coordinator is not None:
                    if not isinstance(snapshot, dict) or not snapshot.get("routeOk"):
                        await asyncio.sleep(0.25)
                        continue
                    if int(snapshot.get("selectedCount") or 0) != target_count:
                        await asyncio.sleep(0.25)
                        continue
                    if not self._claim_seat_plan(list(snapshot.get("seats") or []), []):
                        await asyncio.sleep(0.25)
                        continue
                    expected_keys = [
                        str(seat.get("key") or "") for seat in snapshot.get("seats", [])
                        if seat.get("selected")
                    ]
                    result = await self.cdp.evaluate(_click_seat_next_js(target_count, expected_keys))
                    continued = isinstance(result, dict) and result.get("clicked")
                else:
                    continued = await self._click_next_button("seat selection")
                if continued:
                    await asyncio.sleep(0.08)
                    return True

            await asyncio.sleep(0.25)

        return False

    async def _run_state_machine(self) -> bool:
        while not self._stop_requested:
            confirm_snapshot = await self._wait_page_ready(timeout=1.0)
            info = confirm_snapshot or await self._read_state()
            current_url = str(info.get("url") or "")
            state = self._state_from_url(current_url, str(info.get("state") or "unknown"))
            seat_checkout_expired_to_home = (
                self._seat_checkout_active
                and _is_showtimes_ticketing_home_url(current_url)
            )

            if state != self._last_state:
                previous_state = self._last_state
                self._last_state = state
                self._report(f"State: {state}")
                self._clear_waiting()
                self._general_tab_checked = False
                self._meal_choice_bundles.clear()
                self._ticket_count_lost_since = 0.0
                self._ticket_count_lost_tries = 0
                self._seat_count_mismatch_warned = False
                self._rearm_seat_url_fallback(state)
                if state == "select_seats":
                    self._availability_seen.clear()
                    self._seat_checkout_active = True
                    self._seat_blacklist.clear()
                    self._seat_attempted_keys.clear()
                    self._seat_next_inflight = False
                    self._seat_next_started_at = 0.0
                    self._seat_unavailable_reported = False
                    self._seat_unavailable_since = 0.0
                    self._seat_map_loading_reported = False
                elif state in {
                    "select_events",
                    "select_ticket_types",
                    "select_concessions",
                    "confirm_order",
                }:
                    self._seat_checkout_active = False
                elif previous_state == "select_seats":
                    self._seat_next_inflight = False
                    self._seat_next_started_at = 0.0
                if previous_state == "select_events" and state != "select_events":
                    self._showtime_click_attempts = 0
            if state != "select_ticket_types":
                self._ticket_quantity_done = False
                self._ticket_next_inflight = False
                self._ticket_next_started_at = 0.0
                self._ticket_popup_confirmed = False
            if state != "select_concessions":
                self._concessions_next_inflight = False
                self._concessions_next_started_at = 0.0
                self._concessions_wait_since = 0.0

            if state == "confirm_order":
                if not await self._wait_for_stable_confirm_order():
                    continue
                self.last_success_info = "Reached ShowTimes confirm order page"
                self._report(
                    "Reached confirm order page. Stopped before touching any payment control; "
                    "continue manually."
                )
                return True

            if await self._handle_auth_gate(info, state):
                continue

            if await self._check_seat_url_arrival(state):
                continue

            if not self._observe_coordinated_event(current_url):
                return False

            if state == "select_events":
                validated_event_url = _validated_select_events_url(current_url)
                if validated_event_url and not self._target_event_url:
                    self._target_event_url = validated_event_url

            if seat_checkout_expired_to_home:
                self._seat_checkout_active = False
                self._queue_event_restore()
                self._report(
                    "Seat checkout expired to the ShowTimes home page; "
                    "restoring the saved event and retrying the same showtime."
                )

            if await self._resume_saved_event_page(state, current_url):
                await asyncio.sleep(EVENT_RESTORE_SCAN_SECONDS)
                continue

            if _is_cart_root_url(current_url):
                await self._reopen_seat_page()
                continue
            if state == "select_ticket_types":
                self._ticket_page_path = _ticket_page_path(current_url) or self._ticket_page_path

            if state not in {
                "select_events",
                "select_ticket_types",
                "select_seats",
                "select_concessions",
            }:
                await asyncio.sleep(0.12)
                continue

            if state == "select_events" and await self._dismiss_presale_if_present():
                await asyncio.sleep(PRESALE_MODAL_SETTLE_SECONDS)
                continue

            if state == "select_events" and await self._prelogin_before_sale():
                continue

            if await self._wait_for_site(state):
                continue

            no_seat_action = await self._handle_no_seat_if_present()
            if no_seat_action:
                self._connection_failures = 0
                self._seat_next_inflight = False
                self._seat_next_started_at = 0.0
                if no_seat_action in {"retry-ticket", "wait-ticket"}:
                    if await self._try_seat_url_fallback(current_url, no_seat_action):
                        await asyncio.sleep(self.timing.ticket_status_scan_seconds)
                        continue
                    self._ticket_next_inflight = False
                    self._ticket_next_started_at = 0.0
                    self._ticket_popup_confirmed = False
                    await asyncio.sleep(self.timing.ticket_status_scan_seconds)
                    continue
                if no_seat_action == "dismiss-event" and state == "select_events":
                    self._queue_event_restore()
                    await self._reload_stale_event_page()
                retry_delay = (
                    self.timing.seat_stale_refresh_seconds
                    if no_seat_action == "reload-seat"
                    else self.timing.seat_release_retry_seconds
                )
                await asyncio.sleep(retry_delay)
                continue
            popup_confirmed = False
            if state != "select_ticket_types" or not self._ticket_popup_confirmed:
                popup_confirmed = await self._click_popup_confirm()
            if popup_confirmed and state == "select_ticket_types":
                if self._ticket_quantity_done and self._ticket_next_inflight:
                    self._ticket_submission_url = current_url
                # The confirmation is the actual order-submission boundary. Start the
                # retry cooldown here so a slow response gets the full quiet window.
                self._ticket_next_inflight = True
                self._ticket_popup_confirmed = True
                self._ticket_next_started_at = asyncio.get_running_loop().time()

            if state == "select_events":
                if not await self._wait_for_sale_window():
                    continue
                await self._click_showtime()
                await asyncio.sleep(0.08)
                continue

            if state == "select_ticket_types":
                if (
                    self._ticket_next_inflight
                    and asyncio.get_running_loop().time() - self._ticket_next_started_at
                    >= self.timing.ticket_next_retry_seconds
                ):
                    self._ticket_next_inflight = False
                    self._ticket_next_started_at = 0.0
                    self._ticket_popup_confirmed = False
                    # The timer restarts while the site is processing, so this is a click
                    # that went nowhere: no wait layer, no answer, still the same page.
                    self._report(
                        "Ticket-page next did not advance and the site showed no activity for "
                        f"{self.timing.ticket_next_retry_seconds:g} seconds; "
                        "retrying once it is enabled."
                    )
                # A rejected attempt can reset quantities without changing the URL.
                # Revalidate before every submission, but never mutate an inflight one.
                if not self._ticket_next_inflight:
                    self._ticket_quantity_done = await self._set_ticket_quantity()
                    if not self._ticket_quantity_done:
                        auth_gate = await self.cdp.evaluate(READ_AUTH_GATE_JS)
                        if isinstance(auth_gate, dict) and auth_gate.get("active"):
                            if not self._auth_gate_reported:
                                self._auth_gate_reported = True
                                self._report(
                                    "ShowTimes login required. Complete login in the dedicated Chrome; "
                                    "the flow will continue automatically."
                                )
                            await asyncio.sleep(1.0)
                            continue
                        self._auth_gate_reported = False
                        if self._stop_requested:
                            continue
                        if not self._ticket_rows_missing_reported:
                            self._ticket_rows_missing_reported = True
                            self._report("No ticket rows found; waiting for the page to finish loading.")
                        self._note_waiting("票種載入")
                if self._ticket_quantity_done:
                    self._ticket_rows_missing_reported = False
                    self._clear_waiting()
                    if not self._ticket_next_inflight:
                        if self._seat_url_fallback_enabled:
                            context = await self.cdp.evaluate(READ_FALLBACK_CONTEXT_JS)
                            self._ticket_submission_context = context if isinstance(context, dict) else {}
                        self._ticket_next_inflight = await self._click_next_button("ticket type")
                        if self._ticket_next_inflight:
                            self._ticket_popup_confirmed = False
                            self._ticket_next_started_at = asyncio.get_running_loop().time()
                await asyncio.sleep(self.timing.ticket_status_scan_seconds)
                continue

            if state == "select_seats":
                if self._seat_selection_mode() == "manual":
                    await self._wait_manual_seat_selection()
                else:
                    await self._auto_select_seats()
                await asyncio.sleep(0.02)
                continue

            if state == "select_concessions":
                if (
                    self._concessions_next_inflight
                    and asyncio.get_running_loop().time() - self._concessions_next_started_at
                    >= self.timing.concessions_next_retry_seconds
                ):
                    self._concessions_next_inflight = False
                    self._concessions_next_started_at = 0.0
                    self._concessions_wait_since = 0.0
                    self._report("Concessions-page next timed out; retrying the guarded action.")
                if self.config.showtimes.skip_concessions and not self._concessions_next_inflight:
                    self._concessions_next_inflight = await self._click_next_button("concessions")
                    if self._concessions_next_inflight:
                        self._concessions_next_started_at = asyncio.get_running_loop().time()
                await asyncio.sleep(0.08)
                continue

            await asyncio.sleep(0.12)

        return False

    async def _prepare_tab(self) -> None:
        """Best effort: page events, and a page that keeps working while its window is covered.

        A covered or minimised window counts as hidden: Chrome stops its animations
        (closed popups never go away) and the site stops retrying failed requests.
        """
        for method, params in (
            ("Page.enable", {}),
            ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
        ):
            try:
                await self.cdp._send(method, params)  # noqa: SLF001
            except RECOVERABLE_CDP_ERRORS:
                pass

    async def _reconnect(self, cdp_url: str, page_filter: str) -> None:
        try:
            await self.cdp.close()
            target = await self.cdp.connect(cdp_url=cdp_url, page_url_substring=page_filter)
            self._report(f"Reattached tab: {target.url or target.title}")
            await self._prepare_tab()
        except RECOVERABLE_CDP_ERRORS as exc:
            self._report(f"CDP reconnect failed: {exc}")

    async def run(self) -> bool:
        takeover = self.config.showtimes.takeover
        cdp_url = self._target_websocket or takeover.resolved_cdp_url()
        page_filter = takeover.page_url_substring or "showtimes.com.tw/ticketing"
        if self._invalid_sale_time:
            self._report(
                "Configured sale time is invalid; ignoring it and using ShowTimes responses "
                "for continuous retry timing."
            )
        self._report(f"Attach CDP: {cdp_url}")
        try:
            target = await self.cdp.connect(cdp_url=cdp_url, page_url_substring=page_filter)
        except RECOVERABLE_CDP_ERRORS as exc:
            self._report(f"Failed to attach CDP: {exc}")
            return False
        self._report(f"Attached tab: {target.url or target.title}")

        await self._prepare_tab()

        recovery_attempts = 0
        last_stall = 0.0
        while not self._stop_requested:
            try:
                return await self._run_state_machine()
            except RECOVERABLE_CDP_ERRORS as exc:
                if self._stop_requested:
                    return False
                now = asyncio.get_running_loop().time()
                if last_stall and now - last_stall > CDP_RECOVERY_RESET_SECONDS:
                    recovery_attempts = 0
                last_stall = now
                recovery_attempts += 1
                if recovery_attempts > CDP_MAX_RECOVERY_ATTEMPTS:
                    self._report(
                        f"CDP recovery limit reached after {CDP_MAX_RECOVERY_ATTEMPTS} attempts: {exc}"
                    )
                    return False
                self._report(
                    f"CDP stalled ({exc}); recovery {recovery_attempts}/{CDP_MAX_RECOVERY_ATTEMPTS}."
                )
                # Reconnecting leaves the page and its running request alone. A reload
                # gives up the place in line, so it is only the last attempt.
                if recovery_attempts == CDP_MAX_RECOVERY_ATTEMPTS:
                    try:
                        await self.cdp._send("Page.reload", {"ignoreCache": True})  # noqa: SLF001
                        self._report("Reloaded the ShowTimes page after repeated CDP stalls.")
                    except RECOVERABLE_CDP_ERRORS as reload_exc:
                        self._report(f"Page reload failed ({reload_exc}); reconnecting to Chrome.")
                        await self._reconnect(cdp_url, page_filter)
                else:
                    await self._reconnect(cdp_url, page_filter)

                self._last_state = ""
                self._ticket_quantity_done = False
                self._ticket_next_inflight = False
                self._ticket_next_started_at = 0.0
                self._ticket_popup_confirmed = False
                self._concessions_next_inflight = False
                self._concessions_next_started_at = 0.0
                self._concessions_wait_since = 0.0
                self._last_seat_progress = ""
                self._auth_gate_reported = False
                self._ticket_rows_missing_reported = False
                self._ticket_row_missing_since = 0.0
                await asyncio.sleep(self.timing.cdp_recovery_delay_seconds)
        return False


__all__ = ["ShowtimesTakeoverFlow", "SHOWTIMES_TICKETING_URL", "read_showtime_options"]
