"""讓閒置的秀泰 Chrome 不再空燒 CPU。

秀泰訂票頁上有無限循環的 loading 動畫，會讓整個分頁以螢幕更新率不停重繪
（159 Hz 螢幕實測每個 Chrome 約佔 1～2 顆核心，開 7 個就把 CPU 吃滿）。
這裡透過 CDP 在秀泰分頁裡暫停「無限循環」的動畫；只播一次的轉場不受影響，
頁面功能、登入狀態與 bot 流程都不變。實測暫停後每個 Chrome 降到約 0.04 顆核心。
"""
from __future__ import annotations

import json
import logging
import time
from urllib.request import urlopen

from websockets.sync.client import connect

logger = logging.getLogger(__name__)

PAGE_FILTER = "showtimes.com.tw"
# 安裝一次後由頁面自己每 0.5 秒巡一次；整頁重新載入後由 calm_loop 補裝。
CALM_JS = """(() => {
  if (window.__cinemaCalm) return "already";
  const calm = () => {
    for (const animation of document.getAnimations()) {
      try {
        if (animation.playState === "running" && animation.effect
            && animation.effect.getComputedTiming().iterations === Infinity) animation.pause();
      } catch (error) { /* 動畫剛好結束 */ }
    }
  };
  window.__cinemaCalm = setInterval(calm, 500);
  calm();
  return "installed";
})()"""


def calm_port(port: int, *, timeout: float = 2.0) -> int:
    """Install the animation pauser in every Showtimes tab of the Chrome on `port`; returns tabs handled."""
    with urlopen(f"http://127.0.0.1:{port}/json", timeout=timeout) as response:  # noqa: S310 - localhost CDP
        targets = json.load(response)
    handled = 0
    for target in targets:
        socket_url = target.get("webSocketDebuggerUrl")
        if target.get("type") != "page" or PAGE_FILTER not in target.get("url", "") or not socket_url:
            continue
        with connect(socket_url, open_timeout=timeout, close_timeout=timeout, max_size=None) as cdp:
            cdp.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                 "params": {"expression": CALM_JS, "returnByValue": True}}))
            deadline = time.monotonic() + timeout
            while json.loads(cdp.recv(timeout=max(0.1, deadline - time.monotonic()))).get("id") != 1:
                pass
        handled += 1
    return handled


def calm_loop(get_ports, *, interval: float = 3.0, sleep=time.sleep, calm=calm_port) -> None:
    """Keep every open Showtimes bot Chrome calm. `get_ports()` returns the ports whose Chrome is open."""
    while True:
        try:
            ports = list(get_ports())
        except Exception:  # noqa: BLE001 - never let the helper thread die
            logger.debug("calm: could not list ports", exc_info=True)
            ports = []
        for port in ports:
            try:
                calm(port)
            except Exception:  # noqa: BLE001 - Chrome closing / page navigating; retry next round
                logger.debug("calm: port %s skipped", port, exc_info=True)
        sleep(interval)
