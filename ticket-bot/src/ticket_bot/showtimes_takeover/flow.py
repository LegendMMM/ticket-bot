"""ShowTimes takeover flow with guarded automatic seat selection."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any, Callable
from urllib.parse import urlparse

from ticket_bot.browser.cdp_takeover import CDPError, CDPTakeoverEngine
from ticket_bot.config import AppConfig, EventConfig, SessionConfig

logger = logging.getLogger(__name__)

TAIPEI_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Taipei")
PRESALE_FAR_RETRY_SECONDS = 1.0
PRESALE_NEAR_RETRY_SECONDS = 0.2
PRESALE_RUSH_RETRY_SECONDS = 0.05
PRESALE_NEAR_WINDOW_SECONDS = 30.0
PRESALE_RUSH_WINDOW_SECONDS = 3.0
PRESALE_MODAL_SETTLE_SECONDS = 0.03
SEAT_RELEASE_RETRY_SECONDS = 0.2
SEAT_STALE_REFRESH_SECONDS = 1.0
EVENT_RESTORE_RETRY_SECONDS = 2.0
SHOWTIME_RETRY_DELAY_SECONDS = SEAT_RELEASE_RETRY_SECONDS
CDP_RECOVERY_DELAY_SECONDS = 1.0
CDP_MAX_RECOVERY_ATTEMPTS = 3
TICKET_NEXT_RETRY_SECONDS = 5.0
CONCESSIONS_NEXT_RETRY_SECONDS = 45.0
CONFIRM_READY_TIMEOUT_SECONDS = 30.0
CONFIRM_SUBMIT_TIMEOUT_SECONDS = 60.0
PAYMENT_GATEWAY_POLL_SECONDS = 0.05
RECEIPT_GATE_RETRY_SECONDS = 0.25
RECOVERABLE_CDP_ERRORS = (CDPError, EOFError, ConnectionError, asyncio.IncompleteReadError)


SHOWTIMES_TICKETING_URL = "https://www.showtimes.com.tw/ticketing"


READ_PAGE_STATE_JS = """
(() => {
  const text = String((document.body && (document.body.innerText || document.body.textContent)) || "")
    .replace(/\\s+/g, " ")
    .trim();
  const url = String(location.href || "");
  let state = "unknown";

  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(url)) state = "confirm_order";
  else if (/\\/ticketing\\/cart\\/selectConcessions/i.test(url)) state = "select_concessions";
  else if (/\\/ticketing\\/cart\\/selectSeats/i.test(url)) state = "select_seats";
  else if (/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(url)) state = "select_ticket_types";
  else if (/\\/ticketing\\/selectEvents\\//i.test(url)) state = "select_events";
  else if (/showtimes\\.com\\.tw\\/ticketing/i.test(url) && /\\b\\d{1,2}:\\d{2}\\b/.test(text)) state = "select_events";

  return {
    state,
    url,
    readyState: String(document.readyState || ""),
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


READ_TICKET_ROWS_JS = """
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
  const hasIcon = (node, name) => {
    const selector = name === "plus"
      ? "svg.lucide-plus,svg[data-lucide='plus'],[class~='lucide-plus']"
      : "svg.lucide-minus,svg[data-lucide='minus'],[class~='lucide-minus']";
    return Boolean(node && node.querySelector(selector));
  };
  const isPlus = (node, text) => /^\\+$/.test(text)
    || /\\badd\\b|\\u52a0|\\u589e/.test(text)
    || hasIcon(node, "plus");
  const isMinus = (node, text) => /^-$/.test(text)
    || /minus|remove|\\u6e1b/.test(text)
    || hasIcon(node, "minus");

  const rows = [];
  const seen = new Set();
  const buttons = Array.from(document.querySelectorAll("button")).filter(isVisible);
  for (const plusBtn of buttons) {
    const plusText = textOf(plusBtn).toLowerCase();
    if (!isPlus(plusBtn, plusText)) continue;

    const container = plusBtn.closest("[data-slot='card'],article,li,tr,.card,.ticket,.ticket-item")
      || plusBtn.parentElement?.parentElement
      || plusBtn.parentElement;
    if (!container || !isVisible(container)) continue;

    const controls = plusBtn.parentElement || container;
    const rowButtons = Array.from(controls.querySelectorAll("button")).filter(isVisible);
    const minusBtn = rowButtons.find(
      (btn) => isMinus(btn, textOf(btn).toLowerCase())
    ) || null;
    const qtyNode = Array.from(controls.querySelectorAll("div,span,p,strong,b")).find(
      (node) => /^\\d+$/.test(textOf(node))
    ) || null;

    const plusRect = plusBtn.getBoundingClientRect();
    const key = `${Math.round(plusRect.top)}:${Math.round(plusRect.left)}`;
    if (seen.has(key)) continue;
    seen.add(key);

    const minusRect = minusBtn ? minusBtn.getBoundingClientRect() : null;
    const qty = qtyNode ? Number(textOf(qtyNode)) : -1;
    rows.push({
      rowId: String(rows.length),
      label: textOf(container),
      quantity: Number.isFinite(qty) ? qty : -1,
      plus: {
        x: plusRect.left + plusRect.width / 2,
        y: plusRect.top + plusRect.height / 2,
      },
      minus: minusRect ? {
        x: minusRect.left + minusRect.width / 2,
        y: minusRect.top + minusRect.height / 2,
      } : null,
      top: plusRect.top,
      left: plusRect.left,
    });
  }

  rows.sort((a, b) => (a.top - b.top) || (a.left - b.left));
  return rows;
})()
"""


SET_TICKET_QUANTITY_JS_TEMPLATE = """
(async () => {
  if (!/\\/ticketing\\/cart\\/selectTicketTypes\\//i.test(String(location.pathname || ""))) {
    return { changed: false, reason: "route-changed", quantity: -1 };
  }
  const rowId = __ROW_ID__;
  const target = __TARGET_COUNT__;
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\\s+/g, " ")
    .trim();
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
  const hasIcon = (node, name) => {
    const selector = name === "plus"
      ? "svg.lucide-plus,svg[data-lucide='plus'],[class~='lucide-plus']"
      : "svg.lucide-minus,svg[data-lucide='minus'],[class~='lucide-minus']";
    return Boolean(node && node.querySelector(selector));
  };
  const isPlus = (node) => {
    const text = textOf(node).toLowerCase();
    return /^\\+$/.test(text) || /\\badd\\b|\\u52a0|\\u589e/.test(text) || hasIcon(node, "plus");
  };
  const isMinus = (node) => {
    const text = textOf(node).toLowerCase();
    return /^-$/.test(text) || /minus|remove|\\u6e1b/.test(text) || hasIcon(node, "minus");
  };
  const findRow = () => {
    const plusButtons = Array.from(document.querySelectorAll("button"))
      .filter((node) => isVisible(node) && isPlus(node));
    const plus = plusButtons[rowId] || null;
    if (!plus) return null;
    const container = plus.closest("[data-slot='card'],article,li,tr,.card,.ticket,.ticket-item")
      || plus.parentElement?.parentElement
      || plus.parentElement;
    const controls = plus.parentElement || container;
    if (!container || !controls) return null;
    const buttons = Array.from(controls.querySelectorAll("button")).filter(isVisible);
    const minus = buttons.find(isMinus) || null;
    const quantityNode = Array.from(controls.querySelectorAll("div,span,p,strong,b")).find(
      (node) => /^\\d+$/.test(textOf(node))
    ) || null;
    return {
      plus,
      minus,
      quantity: quantityNode ? Number(textOf(quantityNode)) : -1,
    };
  };

  let changed = false;
  let row = findRow();
  let quantity = row ? row.quantity : -1;
  if (row && quantity >= 0 && quantity !== target) {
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
      row = findRow();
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
"""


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
  const scope = Array.from(document.querySelectorAll(dialogSelectors))
    .find((node) => isVisible(node) && presalePattern.test(textOf(node)));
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
"""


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

  let requiredFromPage = 0;
  const content = textOf(document.body);
  const matches = content.match(/\\b(\\d{1,2})\\s*\\/\\s*(\\d{1,2})\\b/g) || [];
  for (const raw of matches) {
    const m = raw.match(/(\\d{1,2})\\s*\\/\\s*(\\d{1,2})/);
    if (!m) continue;
    const lhs = Number(m[1] || "0");
    const rhs = Number(m[2] || "0");
    if (!Number.isFinite(lhs) || !Number.isFinite(rhs) || rhs <= 0 || lhs > rhs) continue;
    if (rhs > 10) continue;
    if (!requiredFromPage || rhs < requiredFromPage) requiredFromPage = rhs;
  }

  return {
    selectedCount: selected.length,
    requiredFromPage,
  };
})()
"""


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

  let requiredFromPage = 0;
  const content = textOf(document.body);
  const matches = content.match(/\\b(\\d{1,2})\\s*\\/\\s*(\\d{1,2})\\b/g) || [];
  for (const raw of matches) {
    const parsed = raw.match(/(\\d{1,2})\\s*\\/\\s*(\\d{1,2})/);
    if (!parsed) continue;
    const selected = Number(parsed[1] || "0");
    const required = Number(parsed[2] || "0");
    if (selected < 0 || required <= 0 || selected > required || required > 10) continue;
    if (!requiredFromPage || required < requiredFromPage) requiredFromPage = required;
  }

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
    selectedCount: seats.filter((seat) => seat.selected).length,
    requiredFromPage,
    seats,
  };
})()
"""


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
  for (const scope of scopes) {
    const button = Array.from(scope.querySelectorAll("button,a,[role='button']")).find((node) => {
      const label = textOf(node);
      return isVisible(node)
        && !node.disabled
        && node.getAttribute("aria-disabled") !== "true"
        && /(關閉|確定|知道了|重新選擇|close|ok)/i.test(label);
    });
    if (!button) continue;
    const label = textOf(button);
    button.click();
    return { dismissed: true, label };
  }
  return null;
})()
"""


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
  const scopes = Array.from(document.querySelectorAll(dialogSelectors)).filter(isVisible);
  let best = null;
  for (const scope of scopes) {
    if (seatFailure.test(textOf(scope))) continue;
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
"""


READ_NO_SEAT_OK_BUTTON_JS = """
(() => {
  const pathname = String(location.pathname || "");
  if (/\\/ticketing\\/cart\\/confirmOrder/i.test(pathname)) return null;
  if (!(/\\/ticketing\\/selectEvents\\//i.test(pathname) || /\\/ticketing\\/cart\\/selectSeats\\/?$/i.test(pathname))) {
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
  const noSeatPattern = /(\\u5ea7\\u4f4d\\u5df2\\u6eff|\\u5df2\\u6eff\\u5ea7|\\u5ea7\\u4f4d\\u6578\\u4e0d\\u8db3|\\u53ef\\u9078\\u64c7\\u7684\\u5ea7\\u4f4d\\u6578\\u4e0d\\u8db3|\\u7121\\u53ef\\u7528\\u5ea7\\u4f4d|\\u6c92\\u6709\\u53ef\\u7528\\u5ea7\\u4f4d|\\u76ee\\u524d\\u6c92\\u6709\\u53ef\\u9078\\u5ea7\\u4f4d|\\u66ab\\u6642\\u9396\\u5b9a|\\u672c\\u5834\\u6b21\\u5df2\\u552e\\u5b8c|\\u8acb\\u9078\\u64c7\\u5176\\u4ed6\\u5834\\u6b21|sold out|fully booked|not enough seats?|insufficient seats?|no seats? available)/i;
  const dialogSelectors = ".swal2-popup,.swal2-container,.modal.show,[role='dialog'],.ui-dialog,[class*='popup'],[class*='dialog']";
  const scope = Array.from(document.querySelectorAll(dialogSelectors))
    .find((node) => isVisible(node) && noSeatPattern.test(textOf(node)));
  if (!scope) return null;

  const message = textOf(scope);
  if (/\\/ticketing\\/cart\\/selectSeats\\/?$/i.test(pathname)) {
    return { detected: true, action: "reload-seat", message };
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
  const include = /(\\u4e0b\\u4e00\\u6b65|\\u78ba\\u8a8d\\u8a02\\u55ae|\\u524d\\u5f80\\u7d50\\u5e33|\\u7e7c\\u7e8c|next|continue)/i;
  const exclude = /(\\u53d6\\u6d88|\\u8fd4\\u56de|\\u95dc\\u9589|\\u4e0a\\u4e00\\u6b65|cancel|back|close)/i;

  let best = null;
  for (const node of document.querySelectorAll("button,a,input[type='button'],input[type='submit'],[role='button']")) {
    if (!isVisible(node)) continue;
    if (node.disabled || node.getAttribute("aria-disabled") === "true") continue;
    const label = textOf(node);
    if (!include.test(label) || exclude.test(label)) continue;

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


CLICK_CONFIRM_ORDER_SUBMIT_JS = r"""
(() => {
  const pathname = String(location.pathname || "");
  if (!/^\/ticketing\/cart\/confirmOrder\/?$/i.test(pathname)) {
    return { action: "route-changed" };
  }

  const isVisible = (node) => {
    if (!node) return false;
    const rect = node.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(node);
    if (!style) return false;
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || "1") >= 0.05;
  };
  const textOf = (node) => String((node && (node.innerText || node.textContent || node.value)) || "")
    .replace(/\s+/g, " ")
    .trim();
  const isEnabled = (node) => (
    isVisible(node)
    && !node.disabled
    && node.getAttribute("aria-disabled") !== "true"
  );
  const exactLeaf = (node, label) => Array.from(node.querySelectorAll("div,p,span"))
    .some((child) => child.children.length === 0 && textOf(child) === label);
  const sectionFor = (headingLabel) => {
    const heading = Array.from(document.querySelectorAll("h3"))
      .find((node) => isVisible(node) && textOf(node) === headingLabel);
    return heading && heading.parentElement ? heading.parentElement.parentElement : null;
  };
  const receiptSection = sectionFor("\u767c\u7968\u9078\u9805");
  if (!receiptSection) return { action: "loading" };
  const receiptCard = (label) => Array.from(receiptSection.querySelectorAll("button"))
    .filter(isEnabled)
    .find((node) => exactLeaf(node, label));
  const detailOf = (node) => textOf(
    node && node.querySelector("div.text-brand-600.mt-1.truncate.text-xs")
  );
  const isConfiguredDetail = (detail) => Boolean(detail)
    && !/^\u9ede\u64ca\u8a2d\u5b9a\s*\u2192?$/.test(detail);

  const phoneReceipt = receiptCard("\u624b\u6a5f\u8f09\u5177");
  const loveReceipt = receiptCard("\u6350\u8d08\u767c\u7968");
  const paperReceipt = receiptCard("\u7d19\u672c\u767c\u7968");
  const companyReceipt = receiptCard("\u516c\u53f8\u6236");
  const phoneReady = Boolean(phoneReceipt)
    && phoneReceipt.classList.contains("border-brand-500")
    && isConfiguredDetail(detailOf(phoneReceipt));
  const loveDetail = detailOf(loveReceipt);
  const loveReady = Boolean(loveReceipt)
    && loveReceipt.classList.contains("border-rose-500")
    && isConfiguredDetail(loveDetail)
    && /\(\d{3,7}\)\s*\u2192?$/.test(loveDetail);
  const paperReady = Boolean(paperReceipt)
    && paperReceipt.classList.contains("border-slate-500");
  const companyReady = Boolean(companyReceipt)
    && companyReceipt.classList.contains("border-amber-500")
    && isConfiguredDetail(detailOf(companyReceipt));
  if (!(phoneReady || loveReady || paperReady || companyReady)) {
    return { action: "receipt-required" };
  }

  const paymentSection = sectionFor("\u4ed8\u6b3e\u65b9\u5f0f");
  if (!paymentSection) return { action: "loading" };
  const paymentOptions = Array.from(paymentSection.querySelectorAll("button"))
    .filter(isEnabled)
    .filter((node) => exactLeaf(node, "\u5176\u4ed6\u4fe1\u7528\u5361\u4ed8\u6b3e")
      && exactLeaf(node, "\u4f7f\u7528\u4fe1\u7528\u5361\u7dda\u4e0a\u4ed8\u6b3e"));
  if (paymentOptions.length === 0) {
    const bodyText = textOf(document.body);
    return { action: bodyText.includes("\u8f09\u5165\u4ed8\u6b3e\u65b9\u5f0f\u4e2d") ? "loading" : "missing" };
  }
  if (paymentOptions.length !== 1) {
    return { action: "ambiguous", candidateCount: paymentOptions.length };
  }
  if (window.__showtimesBotOtherCreditCardStarted === true) {
    return { action: "already-started", method: "other-credit-card" };
  }

  window.__showtimesBotOtherCreditCardStarted = true;
  paymentOptions[0].scrollIntoView({ block: "center", inline: "center", behavior: "auto" });
  paymentOptions[0].click();
  return { action: "submitted", method: "other-credit-card" };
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


def _is_confirm_order_url(raw: str) -> bool:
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
        and (parsed.path or "").rstrip("/").lower()
        == "/ticketing/cart/confirmorder"
    )


def _is_external_https_payment_url(raw: str) -> bool:
    text = str(raw or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError:
        return False
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname or parsed.username or parsed.password:
        return False
    if "showtimes.com.tw" in hostname:
        return False
    return parsed.scheme.lower() == "https" and port in {None, 443}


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


def _contains_any(text: str, keywords: list[str]) -> bool:
    lowered = text.lower()
    return any(word.lower() in lowered for word in keywords)


def _ticket_keywords(ticket_type: str) -> list[str]:
    mapping = {
        "full": ["全票", "一般票", "full", "adult", "standard"],
        "student": ["學生", "student", "優待", "discount"],
        "child": ["兒童", "孩童", "child", "kid"],
        "senior": ["敬老", "senior", "elder"],
        "love": ["愛心", "身障", "disabled", "love"],
    }
    return mapping.get(ticket_type.lower(), [ticket_type])


def _ticket_exclude_keywords(ticket_type: str) -> list[str]:
    mapping = {
        "full": ["學生", "優待", "兒童", "敬老", "愛心", "discount", "student", "child", "senior", "disabled"],
        "student": ["全票", "敬老", "愛心", "full", "senior", "disabled"],
        "child": ["全票", "敬老", "愛心", "full", "senior", "disabled"],
        "senior": ["全票", "學生", "兒童", "full", "student", "child"],
        "love": ["全票", "學生", "兒童", "full", "student", "child"],
    }
    return mapping.get(ticket_type.lower(), [])


def _pick_auto_seat_plan(
    seats: list[dict[str, Any]],
    *,
    target_count: int,
    blocked_keys: set[str] | None = None,
) -> list[str]:
    """Return seats from row four outward, closest to the auditorium centre first."""
    target = max(1, int(target_count or 1))
    blocked = blocked_keys or set()
    normalized: list[dict[str, Any]] = []
    for raw in seats:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or raw.get("label") or "").strip()
        if not key:
            continue
        selected = bool(raw.get("selected"))
        available = bool(raw.get("available")) and key not in blocked
        try:
            left = float(raw.get("left") or 0)
            top = float(raw.get("top") or 0)
            width = max(1.0, float(raw.get("width") or 32))
        except (TypeError, ValueError):
            continue
        row_raw = raw.get("row")
        number_raw = raw.get("number")
        try:
            row = int(row_raw) if row_raw is not None else None
        except (TypeError, ValueError):
            row = None
        try:
            number = int(number_raw) if number_raw is not None else None
        except (TypeError, ValueError):
            number = None
        normalized.append(
            {
                "key": key,
                "selected": selected,
                "available": available,
                "left": left,
                "top": top,
                "width": width,
                "row": row,
                "number": number,
            }
        )

    if not normalized:
        return []

    layout_left = min(seat["left"] for seat in normalized)
    layout_right = max(seat["left"] + seat["width"] for seat in normalized)
    layout_center = (layout_left + layout_right) / 2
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
                        abs((seat["row"] if seat["row"] is not None else 10_000) - 4),
                        abs((seat["left"] + seat["width"] / 2) - layout_center),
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
                row_distance = abs(effective_row - 4)
                row_side_bias = 0 if effective_row >= 4 else 1
                centre_distance = abs(block_center - layout_center)
                centre_side_bias = 0 if block_center <= layout_center else 1
                candidates.append(
                    (
                        row_distance,
                        row_side_bias,
                        orphan_penalty,
                        centre_distance,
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
            abs((seat["row"] if seat["row"] is not None else 10_000) - 4),
            0 if seat["row"] is not None and seat["row"] >= 4 else 1,
            abs((seat["left"] + seat["width"] / 2) - layout_center),
            0 if seat["left"] + seat["width"] / 2 <= layout_center else 1,
            seat["top"],
            seat["left"],
            seat["key"],
        )
    )
    return [seat["key"] for seat in available[:remaining]]


def _click_one_seat_js(seat_key: str) -> str:
    return CLICK_ONE_SEAT_JS_TEMPLATE.replace(
        "__SEAT_KEY__",
        json.dumps(str(seat_key), ensure_ascii=True),
    )


def _click_seat_next_js(target_count: int) -> str:
    return CLICK_SEAT_NEXT_JS_TEMPLATE.replace("__TARGET_COUNT__", str(int(target_count)))


def _set_ticket_quantity_js(row_id: int, target_count: int) -> str:
    return SET_TICKET_QUANTITY_JS_TEMPLATE.replace("__ROW_ID__", str(int(row_id))).replace(
        "__TARGET_COUNT__",
        str(int(target_count)),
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


class ShowtimesTakeoverFlow:
    """Take over a ShowTimes tab, submit once, and stop at the external payment page."""

    def __init__(self, config: AppConfig, event: EventConfig, session: SessionConfig | None = None):
        self.config = config
        self.event = event
        self.session = session
        self.cdp = CDPTakeoverEngine(auto_accept_dialogs=False)
        self._status_callback: Callable[[str], None] | None = None
        self._stop_requested = False
        self._last_state = ""
        self._last_wait_second: int | None = None
        self._last_seat_progress = ""
        self._seat_checkout_active = False
        self._seat_blacklist: set[str] = set()
        self._seat_attempted_keys: set[str] = set()
        self._seat_next_inflight = False
        self._seat_next_started_at = 0.0
        self._seat_unavailable_reported = False
        self._seat_unavailable_since = 0.0
        self._seat_map_loading_reported = False
        self._auth_gate_reported = False
        self._ticket_rows_missing_reported = False
        self._ticket_quantity_done = False
        self._ticket_next_inflight = False
        self._ticket_next_started_at = 0.0
        self._concessions_next_inflight = False
        self._concessions_next_started_at = 0.0
        self._confirm_page_started_at = 0.0
        self._confirm_submit_inflight = False
        self._confirm_submit_started_at = 0.0
        self._receipt_gate_reported = False
        self._sale_time = _parse_sale_time(event.sale_time)
        self._invalid_sale_time = bool(str(event.sale_time or "").strip()) and self._sale_time is None
        self._official_sale_time: datetime | None = None
        self._last_presale_message = ""
        self._target_event_url = ""
        self._event_restore_pending = False
        self._event_restore_inflight = False
        self._event_restore_started_at = 0.0
        self._showtime_click_attempts = 0
        self._showtime_missing_reported = False
        self.last_success_info = ""

    def set_status_callback(self, callback: Callable[[str], None]) -> None:
        self._status_callback = callback

    def request_stop(self) -> None:
        self._stop_requested = True

    async def close(self) -> None:
        await self.cdp.close()

    def _report(self, message: str) -> None:
        logger.info("[showtimes] %s", message)
        if self._status_callback:
            self._status_callback(message)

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

    async def _read_state(self) -> dict[str, Any]:
        payload = await self.cdp.evaluate(READ_PAGE_STATE_JS)
        if isinstance(payload, dict):
            return payload
        return {"state": "unknown", "url": "", "readyState": ""}

    async def _wait_page_ready(self, timeout: float = 1.5) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not self._stop_requested and asyncio.get_running_loop().time() < deadline:
            info = await self._read_state()
            if str(info.get("readyState") or "") in {"interactive", "complete"}:
                return
            await asyncio.sleep(0.03)

    async def _wait_for_sale_window(self) -> bool:
        sale_time = self._official_sale_time or self._sale_time
        if sale_time is None:
            return True
        seconds_left = (sale_time - datetime.now(TAIPEI_TIMEZONE)).total_seconds()
        if seconds_left <= 0:
            self._last_wait_second = None
            return True
        second = int(seconds_left)
        if second != self._last_wait_second:
            self._last_wait_second = second
            self._report(f"Sale opens in about {second}s; keeping the target showtime warm.")
        if seconds_left <= PRESALE_RUSH_WINDOW_SECONDS:
            delay = PRESALE_RUSH_RETRY_SECONDS
        elif seconds_left <= PRESALE_NEAR_WINDOW_SECONDS:
            delay = PRESALE_NEAR_RETRY_SECONDS
        else:
            delay = PRESALE_FAR_RETRY_SECONDS
        await asyncio.sleep(delay)
        return True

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
        self._showtime_click_attempts += 1
        if self._showtime_click_attempts == 1 or self._showtime_click_attempts % 10 == 0:
            self._report(
                f"Clicked target showtime: {target.get('text') or '(unknown)'} "
                f"(attempt {self._showtime_click_attempts})"
            )
        return True

    @staticmethod
    def _pick_ticket_row(rows: list[dict[str, Any]], ticket_type: str) -> dict[str, Any] | None:
        if not rows:
            return None
        include = _ticket_keywords(ticket_type)
        exclude = _ticket_exclude_keywords(ticket_type)

        best: dict[str, Any] | None = None
        best_score = -10_000
        for row in rows:
            label = str(row.get("label") or "").lower()
            score = 0
            if _contains_any(label, include):
                score += 20
            if exclude and _contains_any(label, exclude):
                score -= 18
            quantity_raw = row.get("quantity")
            try:
                quantity = int(quantity_raw) if quantity_raw is not None else -1
            except (TypeError, ValueError):
                quantity = -1
            if quantity >= 0:
                score += 1
            score -= int(row.get("top") or 0) // 100
            if score > best_score:
                best_score = score
                best = row
        return best if best is not None else rows[0]

    async def _set_ticket_quantity(self) -> bool:
        rows = list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])
        if not rows:
            return False

        ticket_type = str(self.config.showtimes.ticket_type or "full").strip() or "full"
        row = self._pick_ticket_row(rows, ticket_type=ticket_type)
        if not row:
            self._report("Unable to locate a target ticket row.")
            return False

        target_count = max(1, int(self.event.ticket_count or 2))
        try:
            row_id = int(row.get("rowId") or 0)
        except (TypeError, ValueError):
            self._report("Ticket row does not expose a stable control identifier.")
            return False

        quantity_raw = row.get("quantity")
        try:
            current = int(quantity_raw) if quantity_raw is not None else -1
        except (TypeError, ValueError):
            current = -1
        for _ in range(10):
            if current == target_count:
                break
            result = await self.cdp.evaluate(_set_ticket_quantity_js(row_id, target_count))
            if not isinstance(result, dict):
                current = -1
                break
            result_quantity = result.get("quantity")
            try:
                current = int(result_quantity) if result_quantity is not None else -1
            except (TypeError, ValueError):
                current = -1
            if current != target_count and not result.get("changed"):
                break
        if current != target_count:
            self._report(f"Ticket quantity not ready yet ({current}/{target_count}).")
            return False

        verify_rows = list(await self.cdp.evaluate(READ_TICKET_ROWS_JS) or [])
        verify_row = self._pick_ticket_row(verify_rows, ticket_type=ticket_type) if verify_rows else None
        verify_raw = (verify_row or {}).get("quantity")
        try:
            verify_qty = int(verify_raw) if verify_raw is not None else -1
        except (TypeError, ValueError):
            verify_qty = -1
        if verify_qty != target_count:
            self._report(f"Ticket quantity not ready yet ({verify_qty}/{target_count}).")
            return False

        self._report(f"Ticket quantity set: {ticket_type} x {target_count}")
        return True

    async def _dismiss_presale_if_present(self) -> bool:
        payload = await self.cdp.evaluate(READ_PRESALE_CLOSE_BUTTON_JS)
        if not isinstance(payload, dict) or not payload.get("clicked"):
            return False

        message = str(payload.get("message") or "").strip()
        observed = _parse_sale_time(str(payload.get("saleTime") or ""))
        if observed is None:
            observed = _parse_sale_time_from_message(message)
        if observed is not None:
            self._official_sale_time = observed

        if message != self._last_presale_message:
            self._last_presale_message = message
            suffix = (
                f" Official sale time: {observed.strftime('%Y-%m-%d %H:%M:%S %z')}."
                if observed is not None
                else ""
            )
            self._report(f"Sale is not open yet; closed the warning and will keep retrying.{suffix}")
        return True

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
            and loop.time() - self._event_restore_started_at < EVENT_RESTORE_RETRY_SECONDS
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
        return ""

    async def _click_next_button(self, step_name: str) -> bool:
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

    async def _click_confirm_order_submit(self) -> str:
        """Start exactly one guarded other-credit-card checkout attempt."""

        if self._confirm_submit_inflight:
            return "already-started"

        loop = asyncio.get_running_loop()
        self._confirm_submit_inflight = True
        if self._confirm_submit_started_at <= 0:
            self._confirm_submit_started_at = loop.time()

        payload = await self.cdp.evaluate(CLICK_CONFIRM_ORDER_SUBMIT_JS)
        action = str(payload.get("action") or "") if isinstance(payload, dict) else ""
        if action == "submitted":
            self._report(
                "Order submission started with the guarded other-credit-card option; "
                "waiting for the external payment page without clicking anything else."
            )
            return action
        if action == "already-started":
            self._report(
                "This confirmation-page document already recorded an order attempt. "
                "Only observing for the payment page; it will not submit again."
            )
            return action

        self._confirm_submit_inflight = False
        self._confirm_submit_started_at = 0.0
        return action or "unknown"

    async def _current_url_from_navigation_history(self) -> str:
        result = await self.cdp._send("Page.getNavigationHistory", {})  # noqa: SLF001
        entries = list(result.get("entries") or []) if isinstance(result, dict) else []
        try:
            current_index = int(result.get("currentIndex", -1))
        except (TypeError, ValueError, AttributeError):
            current_index = -1
        if 0 <= current_index < len(entries) and isinstance(entries[current_index], dict):
            return str(entries[current_index].get("url") or "")
        return ""

    async def _wait_for_payment_gateway(self) -> bool:
        """Observe URL only after submission; never reload, reconnect, or touch payment DOM."""

        loop = asyncio.get_running_loop()
        started_at = self._confirm_submit_started_at or loop.time()
        deadline = started_at + CONFIRM_SUBMIT_TIMEOUT_SECONDS
        while not self._stop_requested and loop.time() < deadline:
            current_url = await self._current_url_from_navigation_history()
            if _is_external_https_payment_url(current_url):
                self.last_success_info = "Order submitted; reached external payment page"
                self._report(
                    "Order submitted and external payment page reached. "
                    "Stopped before entering payment details or paying."
                )
                return True
            if current_url and not _is_confirm_order_url(current_url):
                self._report(
                    "Order submission left the confirmation page but did not reach the guarded "
                    "external HTTPS payment page; stopped without retrying to prevent a duplicate order."
                )
                return False
            await asyncio.sleep(PAYMENT_GATEWAY_POLL_SECONDS)

        if self._stop_requested:
            self._report("Stopped while waiting for the external payment page; order was not retried.")
        else:
            self._report(
                "Payment-page transition timed out after order submission; stopped without retrying "
                "to prevent a duplicate order."
            )
        return False

    @staticmethod
    def _seat_target_count(seat_payload: dict[str, Any], fallback_count: int) -> int:
        required_from_page = int(seat_payload.get("requiredFromPage") or 0)
        if required_from_page > 0:
            return required_from_page
        return fallback_count

    async def _continue_after_auto_seats(self, target_count: int) -> bool:
        payload = await self.cdp.evaluate(_click_seat_next_js(target_count))
        if not isinstance(payload, dict) or not payload.get("clicked"):
            return False
        self._seat_next_inflight = True
        self._seat_next_started_at = asyncio.get_running_loop().time()
        self._report(
            f"Auto seat selection complete ({target_count}/{target_count}); "
            "sent seat lock immediately."
        )
        return True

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
                self._report("Seat lock failed; cleared the stale seats and will choose another block.")
                return False
            if loop.time() - self._seat_next_started_at < 2.0:
                return True
            self._seat_next_inflight = False
            self._seat_next_started_at = 0.0
            self._report("Seat lock is still on the seat page; retrying the guarded next action.")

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
            return False
        self._seat_map_loading_reported = False

        fallback_target = max(1, int(self.event.ticket_count or 2))
        required_from_page = int(snapshot.get("requiredFromPage") or 0)
        if required_from_page > 0 and required_from_page != fallback_target:
            self._report(
                "Seat-page ticket count does not match the requested count "
                f"({required_from_page}/{fallback_target}); refusing to guess."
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

        plan = _pick_auto_seat_plan(
            seats,
            target_count=target_count,
            blocked_keys=self._seat_blacklist,
        )
        if not plan:
            now = loop.time()
            if not self._seat_unavailable_reported:
                self._seat_unavailable_reported = True
                self._report("No usable seat combination is available yet; rescanning.")
            if self._seat_unavailable_since <= 0:
                self._seat_unavailable_since = now
            elif (
                selected_count == 0
                and now - self._seat_unavailable_since >= SEAT_STALE_REFRESH_SECONDS
            ):
                self._seat_unavailable_since = now
                await self._reload_stale_seat_page()
            return False
        self._seat_unavailable_reported = False
        self._seat_unavailable_since = 0.0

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
                    SEAT_STALE_REFRESH_SECONDS
                    if no_seat_action == "reload-seat"
                    else SEAT_RELEASE_RETRY_SECONDS
                )
                await asyncio.sleep(retry_delay)
                return True
            await self._click_popup_confirm()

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
                if await self._click_next_button("seat selection"):
                    await asyncio.sleep(0.08)
                    return True

            await asyncio.sleep(0.25)

        return False

    async def _run_state_machine(self) -> bool:
        while not self._stop_requested:
            await self._wait_page_ready(timeout=1.0)
            info = await self._read_state()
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
                if state == "confirm_order":
                    self._confirm_page_started_at = asyncio.get_running_loop().time()
                elif previous_state == "confirm_order" and not self._confirm_submit_inflight:
                    self._confirm_page_started_at = 0.0
                if state == "select_seats":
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
            if state != "select_concessions":
                self._concessions_next_inflight = False
                self._concessions_next_started_at = 0.0

            if state == "confirm_order":
                action = await self._click_confirm_order_submit()
                if action in {"submitted", "already-started"}:
                    return await self._wait_for_payment_gateway()

                if action == "receipt-required":
                    if not self._receipt_gate_reported:
                        self._receipt_gate_reported = True
                        self._report(
                            "ShowTimes needs a valid receipt setting. Configure a mobile carrier or "
                            "donation code on this page; the flow will continue automatically."
                        )
                    await asyncio.sleep(RECEIPT_GATE_RETRY_SECONDS)
                    continue
                self._receipt_gate_reported = False

                loop = asyncio.get_running_loop()
                ready_started_at = self._confirm_page_started_at or loop.time()
                if action in {"loading", "missing"}:
                    if loop.time() - ready_started_at < CONFIRM_READY_TIMEOUT_SECONDS:
                        await asyncio.sleep(PAYMENT_GATEWAY_POLL_SECONDS)
                        continue
                    self._report(
                        "Confirmation page did not expose the guarded other-credit-card option in "
                        "time; stopped without submitting the order."
                    )
                    return False
                if action == "ambiguous":
                    self._report(
                        "More than one other-credit-card control was found; stopped before submitting "
                        "the order rather than risk clicking the wrong payment method."
                    )
                    return False
                self._report(
                    "Confirmation page changed unexpectedly; stopped before submitting the order."
                )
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
                await asyncio.sleep(PRESALE_RUSH_RETRY_SECONDS)
                continue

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

            no_seat_action = await self._handle_no_seat_if_present()
            if no_seat_action:
                self._seat_next_inflight = False
                self._seat_next_started_at = 0.0
                if no_seat_action == "dismiss-event" and state == "select_events":
                    self._queue_event_restore()
                    await self._reload_stale_event_page()
                retry_delay = (
                    SEAT_STALE_REFRESH_SECONDS
                    if no_seat_action == "reload-seat"
                    else SEAT_RELEASE_RETRY_SECONDS
                )
                await asyncio.sleep(retry_delay)
                continue
            await self._click_popup_confirm()

            if state == "select_events":
                if not await self._wait_for_sale_window():
                    continue
                await self._click_showtime()
                await asyncio.sleep(0.08)
                continue

            if state == "select_ticket_types":
                if not self._ticket_quantity_done:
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
                        if not self._ticket_rows_missing_reported:
                            self._ticket_rows_missing_reported = True
                            self._report("No ticket rows found; waiting for the page to finish loading.")
                if self._ticket_quantity_done:
                    self._ticket_rows_missing_reported = False
                    if (
                        self._ticket_next_inflight
                        and asyncio.get_running_loop().time() - self._ticket_next_started_at
                        >= TICKET_NEXT_RETRY_SECONDS
                    ):
                        self._ticket_next_inflight = False
                        self._ticket_next_started_at = 0.0
                        self._report("Ticket-page next did not advance; retrying once it is enabled.")
                    if not self._ticket_next_inflight:
                        self._ticket_next_inflight = await self._click_next_button("ticket type")
                        if self._ticket_next_inflight:
                            self._ticket_next_started_at = asyncio.get_running_loop().time()
                await asyncio.sleep(0.08)
                continue

            if state == "select_seats":
                if self.config.showtimes.manual_seat_selection:
                    await self._wait_manual_seat_selection()
                else:
                    await self._auto_select_seats()
                await asyncio.sleep(0.02)
                continue

            if state == "select_concessions":
                if (
                    self._concessions_next_inflight
                    and asyncio.get_running_loop().time() - self._concessions_next_started_at
                    >= CONCESSIONS_NEXT_RETRY_SECONDS
                ):
                    self._concessions_next_inflight = False
                    self._concessions_next_started_at = 0.0
                    self._report("Concessions-page next timed out; retrying the guarded action.")
                if self.config.showtimes.skip_concessions and not self._concessions_next_inflight:
                    self._concessions_next_inflight = await self._click_next_button("concessions")
                    if self._concessions_next_inflight:
                        self._concessions_next_started_at = asyncio.get_running_loop().time()
                await asyncio.sleep(0.08)
                continue

            await asyncio.sleep(0.12)

        return False

    async def run(self) -> bool:
        takeover = self.config.showtimes.takeover
        cdp_url = takeover.resolved_cdp_url()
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

        try:
            await self.cdp._send("Page.enable", {})  # noqa: SLF001
        except RECOVERABLE_CDP_ERRORS:
            pass

        recovery_attempts = 0
        while not self._stop_requested:
            try:
                return await self._run_state_machine()
            except RECOVERABLE_CDP_ERRORS as exc:
                if self._stop_requested:
                    return False
                if self._confirm_submit_inflight:
                    self._report(
                        f"CDP became unavailable after order submission may have started ({exc}); "
                        "stopped without reload, reconnect, or retry to prevent a duplicate order."
                    )
                    return False
                recovery_attempts += 1
                if recovery_attempts > CDP_MAX_RECOVERY_ATTEMPTS:
                    self._report(
                        f"CDP recovery limit reached after {CDP_MAX_RECOVERY_ATTEMPTS} attempts: {exc}"
                    )
                    return False
                self._report(
                    f"CDP stalled ({exc}); recovery {recovery_attempts}/{CDP_MAX_RECOVERY_ATTEMPTS}."
                )
                try:
                    await self.cdp._send("Page.reload", {"ignoreCache": True})  # noqa: SLF001
                    self._report("Reloaded the ShowTimes page after a CDP stall.")
                except RECOVERABLE_CDP_ERRORS as reload_exc:
                    self._report(f"Page reload failed ({reload_exc}); reconnecting to Chrome.")
                    try:
                        await self.cdp.close()
                        target = await self.cdp.connect(
                            cdp_url=cdp_url,
                            page_url_substring=page_filter,
                        )
                        self._report(f"Reattached tab: {target.url or target.title}")
                        try:
                            await self.cdp._send("Page.enable", {})  # noqa: SLF001
                        except RECOVERABLE_CDP_ERRORS:
                            pass
                    except RECOVERABLE_CDP_ERRORS as reconnect_exc:
                        self._report(f"CDP reconnect failed: {reconnect_exc}")

                self._last_state = ""
                self._ticket_quantity_done = False
                self._ticket_next_inflight = False
                self._ticket_next_started_at = 0.0
                self._concessions_next_inflight = False
                self._concessions_next_started_at = 0.0
                self._last_seat_progress = ""
                self._auth_gate_reported = False
                self._ticket_rows_missing_reported = False
                await asyncio.sleep(CDP_RECOVERY_DELAY_SECONDS)
        return False


__all__ = ["ShowtimesTakeoverFlow", "SHOWTIMES_TICKETING_URL", "read_showtime_options"]
