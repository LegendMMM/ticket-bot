from showtimes_bot.runtime import apply_overrides, build_runtime_objects


def test_showtimes_runtime_ignores_removed_release_schedule():
    cfg, _event, _session = build_runtime_objects(
        {"showtimes": {"ticket_release_schedule": True, "ticket_next_retry_seconds": 42}}
    )

    assert cfg.showtimes.ticket_release_schedule is False
    assert cfg.showtimes.ticket_next_retry_seconds == 42


def test_showtimes_runtime_defaults_are_isolated():
    cfg, _event, session = build_runtime_objects({})

    assert cfg.showtimes.takeover.debug_port == 9333
    assert cfg.showtimes.takeover.resolved_cdp_url() == "http://127.0.0.1:9333"
    assert session.user_data_dir == "./showtimes_bot/chrome_profile"
    assert cfg.showtimes.manual_seat_selection is True
    assert cfg.showtimes.seat_selection_mode == "manual"
    assert cfg.showtimes.seat_anchor == ""
    assert cfg.showtimes.skip_concessions is True


def test_showtimes_runtime_allows_explicit_cdp_override():
    cfg, _event, session = build_runtime_objects(
        {
            "showtimes": {"takeover": {"debug_port": 9444}},
            "session": {"user_data_dir": "./showtimes_bot/custom-profile"},
        }
    )

    assert cfg.showtimes.takeover.debug_port == 9444
    assert session.user_data_dir == "./showtimes_bot/custom-profile"


def test_showtimes_runtime_loads_and_safely_clamps_timing_seconds():
    cfg, event, _session = build_runtime_objects(
        {
            "showtimes": {
                "ticket_next_retry_seconds": 42,
                "seat_release_retry_seconds": 0,
                "cdp_recovery_delay_seconds": 999,
            }
        }
    )

    assert cfg.showtimes.ticket_next_retry_seconds == 42
    assert cfg.showtimes.seat_release_retry_seconds == 0.05
    assert cfg.showtimes.cdp_recovery_delay_seconds == 600

    apply_overrides(
        cfg,
        event,
        timing_overrides={
            "ticket_next_retry_seconds": "18.5",
            "unknown_timing": 7,
        },
    )

    assert cfg.showtimes.ticket_next_retry_seconds == 18.5
    assert not hasattr(cfg.showtimes, "unknown_timing")


def test_showtimes_runtime_supports_all_new_seat_modes_and_normalizes_anchor():
    cfg, event, _session = build_runtime_objects(
        {
            "showtimes": {
                "manual_seat_selection": True,
                "seat_selection_mode": "center_anchor",
                "seat_anchor": "4-8",
            }
        }
    )

    assert cfg.showtimes.seat_selection_mode == "center_anchor"
    assert cfg.showtimes.manual_seat_selection is False
    assert cfg.showtimes.seat_anchor == "4排8號"

    apply_overrides(cfg, event, seat_selection_mode="top_right")
    assert cfg.showtimes.seat_selection_mode == "top_right"
    assert cfg.showtimes.manual_seat_selection is False

    apply_overrides(cfg, event, seat_selection_mode="manual")
    assert cfg.showtimes.seat_selection_mode == "manual"
    assert cfg.showtimes.manual_seat_selection is True


def test_showtimes_runtime_maps_legacy_manual_false_to_center_auto():
    cfg, _event, _session = build_runtime_objects(
        {"showtimes": {"manual_seat_selection": False}}
    )

    assert cfg.showtimes.seat_selection_mode == "center_auto"
    assert cfg.showtimes.manual_seat_selection is False


def test_showtimes_runtime_rejects_invalid_or_missing_anchor():
    for seat_anchor in ("", "8", "0-8", "4排0號"):
        try:
            build_runtime_objects(
                {
                    "showtimes": {
                        "seat_selection_mode": "center_anchor",
                        "seat_anchor": seat_anchor,
                    }
                }
            )
        except ValueError:
            continue
        raise AssertionError(f"seat anchor should have been rejected: {seat_anchor!r}")
