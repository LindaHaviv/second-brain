"""Pure tests for the source freshness report (scripts/freshness.py).

No database: report() takes the per-source stats dict collect() would build.
The case pinned here is the one that hid a dead loader for weeks: an auto
source whose rows keep getting touched by other sync steps (so "last loaded
1d ago") while no new post has arrived in a month.

  python tests/test_freshness.py
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import freshness as f  # noqa: E402


def _line(body, source):
    return next(l for l in body.splitlines() if l.split("] ", 1)[-1].startswith(source + ":"))


def _stats(**over):
    base = {"count": 10, "newest_days": 2, "touched_days": 1}
    base.update(over)
    return base


def test_touched_but_nothing_new_is_stale():
    """Rows touched yesterday, newest post 33 days old: must alarm, not say ok."""
    body = f.report({"linkedin": _stats(newest_days=33, touched_days=1)})
    assert _line(body, "linkedin").startswith("[!!]"), body
    assert "nothing new in 33d" in body
    assert "ACTION NEEDED: nothing" not in body


def test_recent_post_and_recent_touch_is_ok():
    body = f.report({"linkedin": _stats(newest_days=3, touched_days=1)})
    assert _line(body, "linkedin").startswith("[ok]"), body


def test_quiet_window_is_inclusive():
    """Exactly at the quiet limit is still fine; one day past it alarms."""
    quiet = f.RULES["instagram"][3]
    assert _line(f.report({"instagram": _stats(newest_days=quiet)}), "instagram").startswith("[ok]")
    assert _line(f.report({"instagram": _stats(newest_days=quiet + 1)}), "instagram").startswith("[!!]")


def test_untouched_loader_still_alarms_with_its_own_action():
    """The original touch check keeps working, and its action wins over the quiet one."""
    body = f.report({"x": _stats(newest_days=40, touched_days=20)})
    assert _line(body, "x").startswith("[!!]")
    assert "check the Metricool pull" in body
    assert "nothing new in" not in body


def test_source_without_dates_is_judged_by_touch_only():
    """notion/claude_code rows carry no published_at: no quiet check, no crash."""
    body = f.report({"notion": _stats(newest_days=None, touched_days=1)})
    assert _line(body, "notion").startswith("[ok]"), body
    assert "quiet limit" not in _line(body, "notion")


def test_export_sources_ignore_quiet_logic():
    body = f.report({"chatgpt": _stats(newest_days=10, touched_days=200)})
    assert _line(body, "chatgpt").startswith("[ok]"), body
    body = f.report({"chatgpt": _stats(newest_days=31, touched_days=0)})
    assert _line(body, "chatgpt").startswith("[!!]"), body


def test_every_quiet_limit_is_at_least_the_touch_limit():
    """A quiet window shorter than the loader cadence would alarm between normal runs."""
    for src, (mode, limit, _action, *extra) in f.RULES.items():
        if extra:
            assert mode == "auto", src
            assert extra[0] >= limit, src


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
