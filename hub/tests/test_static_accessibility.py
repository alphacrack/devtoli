"""Screen-reader live regions in the static cockpit (#48)."""

from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


def test_toasts_and_log_are_live_regions():
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<div id="toasts" class="toasts" aria-live="polite"></div>' in index
    assert '<div id="log" class="log" role="log">' in index


def test_error_toasts_are_alerts():
    api = (STATIC / "api.js").read_text(encoding="utf-8")
    assert 'if (bad) el.setAttribute("role", "alert");' in api
