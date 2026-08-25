from pathlib import Path


# Regression: ISSUE-002 — empty showtime placeholder was submitted as a real keyword
# Found by /qa on 2026-08-25
# Report: .gstack/qa-reports/qa-report-showtimes-local-2026-08-25.md
def test_empty_showtime_option_is_guarded_before_payload_submission():
    template = (
        Path(__file__).resolve().parents[1]
        / "showtimes_bot"
        / "templates"
        / "index.html"
    ).read_text(encoding="utf-8")

    assert "const selectedShowtime = opt && opt.value" in template
    assert "selected_showtime_value: selectedShowtime" in template
    assert "showtime_keyword: selectedShowtime" in template
