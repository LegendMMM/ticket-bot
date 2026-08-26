from showtimes_bot.runtime import apply_overrides, build_runtime_objects


def test_showtimes_runtime_defaults_are_isolated():
    cfg, _event, session = build_runtime_objects({})

    assert cfg.showtimes.takeover.debug_port == 9333
    assert cfg.showtimes.takeover.resolved_cdp_url() == "http://127.0.0.1:9333"
    assert session.user_data_dir == "./showtimes_bot/chrome_profile"
    assert cfg.showtimes.manual_seat_selection is True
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
