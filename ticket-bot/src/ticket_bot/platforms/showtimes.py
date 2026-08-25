"""ShowTimes platform wrapper."""

from __future__ import annotations

from typing import Callable

from ticket_bot.config import AppConfig, EventConfig, SessionConfig
from ticket_bot.showtimes_takeover import ShowtimesTakeoverFlow


class ShowtimesBot:
    """Adapter layer matching the existing platform bot interface."""

    def __init__(self, config: AppConfig, event: EventConfig, session: SessionConfig | None = None):
        self.config = config
        self.event = event
        self.session = session
        self.flow = ShowtimesTakeoverFlow(config, event, session=session)
        self.last_success_info: str = ""

    def set_status_callback(self, callback: Callable[[str], None]) -> None:
        self.flow.set_status_callback(callback)

    def request_stop(self) -> None:
        self.flow.request_stop()

    async def run(self) -> bool:
        success = await self.flow.run()
        self.last_success_info = self.flow.last_success_info
        return success

    async def watch(self, interval: float = 5.0) -> bool:  # noqa: ARG002
        success = await self.flow.run()
        self.last_success_info = self.flow.last_success_info
        return success

    async def close(self) -> None:
        await self.flow.close()


__all__ = ["ShowtimesBot"]

