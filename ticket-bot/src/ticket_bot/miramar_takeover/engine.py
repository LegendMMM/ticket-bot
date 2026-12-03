"""Miramar CDP adapter for the two observed, explicitly armed redirect alerts."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from ticket_bot.browser.cdp_takeover import CDPError, CDPTakeoverEngine, CDPTarget


CONFIRMATION_URL = "https://www.miramarcinemas.tw/Booking/Confirm"
CONFIRMATION_ALERT = "即將進入信用卡交易，請稍作等侯..."
REDIRECT_URL = "https://www.miramarcinemas.tw/Booking/Complete"
REDIRECT_ALERT = "您將前往至金流訂票中心"
TRANSITION_ALERTS = frozenset({(CONFIRMATION_URL, CONFIRMATION_ALERT), (REDIRECT_URL, REDIRECT_ALERT)})


class MiramarNavigationPending(CDPError):
    """A read/evaluation lost its context while the original tab navigated."""


class MiramarCDPEngine(CDPTakeoverEngine):
    """Accept each observed transition alert once per submitted confirmation.

    The flow must arm immediately before its confirmation submission and disarm
    after the transition or any abandonment. Unknown dialogs remain open for
    manual handling. The shared CDP engine and its dialog policy are unchanged.
    """

    def __init__(
        self, *, command_timeout: float = 5.0, auto_accept_dialogs: bool = False,
    ) -> None:
        if auto_accept_dialogs is not False:
            raise ValueError("Miramar does not permit blanket dialog acceptance")
        super().__init__(command_timeout=command_timeout, auto_accept_dialogs=False)
        self._confirmation_dialog_armed = False
        self._remaining_dialogs: set[tuple[str, str]] = set()
        self._command_lock = asyncio.Lock()

    def arm_confirmation_dialog(self, armed: bool) -> None:
        if type(armed) is not bool:
            raise ValueError("Confirmation dialog arming requires a boolean")
        self._confirmation_dialog_armed = armed
        self._remaining_dialogs = set(TRANSITION_ALERTS) if armed else set()

    async def connect(
        self, cdp_url: str = "http://127.0.0.1:9444", page_url_substring: str = "",
    ) -> CDPTarget:
        self.arm_confirmation_dialog(False)
        try:
            target = await super().connect(cdp_url, page_url_substring)
            # Dialog-opening events are not reliable before the Page domain is enabled.
            await self._send("Page.enable")
            return target
        except BaseException:
            try:
                await self.close()
            except Exception:
                pass
            raise

    async def close(self) -> None:
        self.arm_confirmation_dialog(False)
        try:
            await super().close()
        finally:
            self._ws = None
            self._target = None
            self._pending.clear()

    def _allows_dialog(self, params: Any) -> bool:
        return (
            self._confirmation_dialog_armed
            and isinstance(params, dict)
            and params.get("type") == "alert"
            and isinstance(params.get("url"), str)
            and isinstance(params.get("message"), str)
            and (params.get("url"), params.get("message")) in self._remaining_dialogs
        )

    async def _send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        # Only one reader consumes this socket. The dialog acknowledgement is
        # handled inside the same command so out-of-order replies cannot be lost.
        async with self._command_lock:
            try:
                return await self._send_with_dialog_guard(method, params)
            except MiramarNavigationPending:
                # Complete can show the second alert after the first page's
                # execution context is destroyed. Keep its one-shot allowance.
                raise
            except BaseException:
                self.arm_confirmation_dialog(False)
                raise

    async def _send_with_dialog_guard(
        self, method: str, params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if self._ws is None:
            raise CDPError("CDP connection is not established")
        socket = self._ws
        self._next_id += 1
        command_id = self._next_id
        await socket.send_text(json.dumps({
            "id": command_id, "method": method, "params": params or {},
        }))

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._command_timeout
        command_result: dict[str, Any] | None = None
        navigation_pending = False
        dialog_ids: set[int] = set()
        pending_dialog_ids: set[int] = set()
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise CDPError(f"CDP command timed out: {method}")
            try:
                raw = await asyncio.wait_for(socket.recv_text(), timeout=remaining)
            except TimeoutError as exc:
                raise CDPError(f"CDP command timed out: {method}") from exc
            if not raw:
                continue
            try:
                response = json.loads(raw)
            except (TypeError, ValueError) as exc:
                raise CDPError("Malformed Miramar CDP response") from exc
            if not isinstance(response, dict):
                raise CDPError("Malformed Miramar CDP response")

            event = response.get("method")
            if event == "Page.javascriptDialogOpening":
                allowed = self._allows_dialog(response.get("params"))
                # Consume the permission before writing, including when the
                # command fails or the page immediately opens another dialog.
                if not allowed:
                    raise CDPError("Miramar dialog requires manual handling")
                event_params = response["params"]
                self._remaining_dialogs.remove((event_params["url"], event_params["message"]))
                self._confirmation_dialog_armed = bool(self._remaining_dialogs)
                self._next_id += 1
                dialog_id = self._next_id
                dialog_ids.add(dialog_id)
                pending_dialog_ids.add(dialog_id)
                await socket.send_text(json.dumps({
                    "id": dialog_id,
                    "method": "Page.handleJavaScriptDialog",
                    "params": {"accept": True},
                }))
                continue
            if event in {"Inspector.detached", "Inspector.targetCrashed"}:
                raise CDPError("Miramar browser target disconnected")

            response_id = response.get("id")
            if response_id == command_id or response_id in dialog_ids:
                if "error" in response:
                    error = response["error"]
                    if (response_id == command_id and method == "Runtime.evaluate"
                            and isinstance(error, dict) and error.get("code") == -32000
                            and error.get("message") in {
                                "Cannot find context with specified id",
                                "Execution context was destroyed.",
                            }):
                        navigation_pending = True
                    else:
                        operation = "confirmation dialog" if response_id in dialog_ids else method
                        raise CDPError(f"Miramar CDP command failed: {operation}")
                result = response.get("result", {})
                if not isinstance(result, dict):
                    raise CDPError("Malformed Miramar CDP command result")
                if response_id == command_id:
                    command_result = result
                else:
                    pending_dialog_ids.discard(response_id)
            if navigation_pending and not pending_dialog_ids:
                raise MiramarNavigationPending("Miramar navigation is pending")
            if command_result is not None and not pending_dialog_ids:
                return command_result
