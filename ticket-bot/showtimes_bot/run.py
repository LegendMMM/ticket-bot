from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ticket_bot.config import AppConfig, EventConfig, SessionConfig  # noqa: E402
from ticket_bot.showtimes_takeover import ShowtimesTakeoverFlow  # noqa: E402
from showtimes_bot.runtime import apply_overrides, build_runtime_objects, load_yaml  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone ShowTimes takeover runner")
    parser.add_argument("--config", default=str(Path("showtimes_bot") / "config.yaml"), help="Path to config yaml")
    parser.add_argument("--debug-port", type=int, default=None, help="Override CDP debug port")
    parser.add_argument("--page-url-substring", default=None, help="Override CDP page URL filter")
    parser.add_argument("--showtime", default=None, help="Override showtime keyword, e.g. 19:00")
    parser.add_argument("--count", type=int, default=None, help="Override ticket count")
    return parser


async def _run_takeover(cfg: AppConfig, event: EventConfig, session: SessionConfig) -> int:
    bot = ShowtimesTakeoverFlow(cfg, event, session=session)
    bot.set_status_callback(lambda message: print(f"[showtimes] {message}"))
    try:
        success = await bot.run()
        if success:
            print("[showtimes] Order submitted; reached payment page. Complete payment manually.")
            return 0
        print("[showtimes] Flow exited before reaching payment page; order is not complete.")
        return 2
    finally:
        await bot.close()


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    config_path = Path(args.config)
    raw = load_yaml(config_path)
    cfg, event, session = build_runtime_objects(raw)
    apply_overrides(
        cfg,
        event,
        debug_port=args.debug_port,
        page_url_substring=args.page_url_substring,
        showtime_keyword=args.showtime,
        ticket_count=args.count,
    )

    print(f"[showtimes] Attach CDP: {cfg.showtimes.takeover.resolved_cdp_url()}")
    print(f"[showtimes] Page filter: {cfg.showtimes.takeover.page_url_substring}")
    print(f"[showtimes] Event: {event.name}, tickets={event.ticket_count}")

    return asyncio.run(_run_takeover(cfg, event, session))


if __name__ == "__main__":
    raise SystemExit(main())
