"""Pure tests for the watchdog's hang detection and alert dedupe (scripts/watchdog.py).

No database, no processes touched: find_stuck reads ps lines you hand it, dedupe
takes the saved state you hand it. The case pinned here: a database that stops
answering, jobs hung on it, and an alert that must be sent once, not daily.

  python tests/test_watchdog.py
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "oracle" / "agent"))

import watchdog as w  # noqa: E402

R = "/repo"
PY = "/repo/.venv/bin/python"
CEIL = {"scripts/sync.py": 6, "private/agents/day_shift.py": 2,
        "private/agents/night_shift.py": 4}


def test_parse_etime_forms():
    assert w.parse_etime("00:26") == 26
    assert w.parse_etime("01:02:03") == 3723
    assert w.parse_etime("2-11:42:10") == 2 * 86400 + 11 * 3600 + 42 * 60 + 10


def test_frozen_sync_is_found_and_fresh_one_is_not():
    ps = [f"96478 2-11:42:10 {PY} {R}/scripts/sync.py",
          f"11111    05:00 {PY} {R}/scripts/sync.py"]
    stuck = w.find_stuck(ps, root=R, ceilings=CEIL)
    assert [s["pid"] for s in stuck] == [96478]
    assert stuck[0]["job"] == "scripts/sync.py" and stuck[0]["hours"] > 59


def test_only_allowlisted_jobs_are_ever_returned():
    """An MCP server or anything else from the repo running for days is not a job."""
    ps = [f"222 9-00:00:00 {PY} {R}/oracle/agent/mcp_server.py",
          f"333 9-00:00:00 {PY} {R}/private/server/telegram_listener.py",
          f"444 9-00:00:00 /usr/bin/python3 /elsewhere/scripts/sync.py"]
    assert w.find_stuck(ps, root=R, ceilings=CEIL) == []


def test_day_shift_never_matches_night_shift():
    ps = [f"555 3:00:00 {PY} {R}/private/agents/night_shift.py"]   # 3h < 4h ceiling
    assert w.find_stuck(ps, root=R, ceilings=CEIL) == []


def test_job_with_arguments_still_matches_and_self_is_skipped():
    ps = [f"666 3:00:00 {PY} {R}/private/agents/day_shift.py poll",
          f"777 3:00:00 {PY} {R}/private/agents/day_shift.py"]
    assert [s["pid"] for s in w.find_stuck(ps, root=R, ceilings=CEIL, self_pid=777)] == [666]


def test_garbage_ps_lines_are_ignored():
    assert w.find_stuck(["", "PID ELAPSED COMMAND", "abc 1:00 x"], root=R, ceilings=CEIL) == []


DB = "second brain: DATABASE NOT ANSWERING (a 1-row read took over 90s). Fix: restart it"
DAY = 86400


def test_new_alert_sends_then_stays_quiet_then_reminds():
    send, st = w.dedupe([DB], {}, now=0)
    assert send == [DB]
    send, st = w.dedupe([DB], st, now=DAY)              # day 1: already told her
    assert send == []
    send, st = w.dedupe([DB], st, now=3 * DAY)          # day 3: one reminder
    assert len(send) == 1 and "reminder" in send[0] and "3 days" in send[0]
    send, st = w.dedupe([DB], st, now=4 * DAY)          # quiet again after the reminder
    assert send == []


def test_cleared_alert_sends_one_fixed_line_then_nothing():
    _, st = w.dedupe([DB], {}, now=0)
    send, st = w.dedupe([], st, now=DAY)
    assert len(send) == 1 and send[0].startswith("fixed:") and "DATABASE" in send[0]
    send, st = w.dedupe([], st, now=2 * DAY)
    assert send == [] and st == {}


def test_changing_numbers_is_the_same_alert():
    a = "second brain: LinkedIn step has failed 3+ runs in a row (since 2026-11-13). Fix: x"
    b = "second brain: LinkedIn step has failed 3+ runs in a row (since 2026-11-14). Fix: x"
    _, st = w.dedupe([a], {}, now=0)
    send, _ = w.dedupe([b], st, now=DAY)
    assert send == []


def test_db_down_does_not_falsely_clear_the_other_alerts():
    streak = "second brain: X step has failed 3+ runs in a row (since 2026-11-13). Fix: x"
    _, st = w.dedupe([streak], {}, now=0)
    send, st = w.dedupe([DB], st, now=DAY, carry=True)
    assert send == [DB]                                  # the new problem, nothing "fixed"
    assert len(st) == 2


def test_stopped_job_reports_always_send():
    line = "second brain: scripts/sync.py was frozen 7.0h, so I stopped it. Usually ..."
    send, st = w.dedupe([line], {}, now=0)
    assert send == [line] and st == {}
    send, _ = w.dedupe([line], st, now=60)
    assert send == [line]


def test_streak_alert_names_a_fix():
    ok = {"state": "ok", "hours_since": 3}
    msg = w.compose_alert(ok, [{"step": "LinkedIn", "consecutive_fails": 3,
                                "last_run": "2026-12-01T09:00"}])
    assert "Fix:" in msg and "apify" in msg.lower()
    msg = w.compose_alert(ok, [{"step": "Wiki refresh", "consecutive_fails": 3,
                                "last_run": "2026-12-01T09:00"}])
    assert "Fix:" in msg and "sync.log" in msg


def test_security_finding_alerts_on_the_first_failure_only_for_listed_steps():
    run = {"run_at": "2026-12-01T09:00", "steps": [
        {"label": "Security check", "status": "fail"}, {"label": "Notion", "status": "fail"}]}
    lines = w.first_fail_lines([run])
    assert len(lines) == 1 and "Security check" in lines[0] and "Fix:" in lines[0]
    ok = {"run_at": "2026-12-02T09:00", "steps": [{"label": "Security check", "status": "ok"}]}
    assert w.first_fail_lines([run, ok]) == [] and w.first_fail_lines([]) == []
    # same wording every day, so the dedupe sends it once
    assert w._key(lines[0]) == w._key(w.first_fail_lines([run, run])[0])


def test_every_scheduled_job_has_a_ceiling():
    """A new launchd job without a ceiling could freeze unnoticed again."""
    import plistlib
    agents = pathlib.Path.home() / "Library" / "LaunchAgents"
    for plist in agents.glob("*.secondbrain.*.plist"):
        args = plistlib.loads(plist.read_bytes()).get("ProgramArguments", [])
        if len(args) > 1 and args[1].startswith(str(ROOT)):
            rel = args[1][len(str(ROOT)) + 1:]
            assert rel in w.JOB_CEILING_HOURS, f"{plist.name}: {rel} has no ceiling"


def test_sentinel_db_canary_alerts_reminds_and_recovers():
    import sentinel
    H = 3600
    msg, down, last = sentinel.db_alert(True, None, 0, None, None)
    assert msg is None and down is None                       # healthy: silent
    msg, down, last = sentinel.db_alert(False, "timeout", 0, None, None)
    assert "NOT ANSWERING" in msg and "Restart" in msg and down == 0
    msg, down, last = sentinel.db_alert(False, "timeout", 5 * H, down, last)
    assert msg is None                                        # hourly checks stay quiet
    msg, down, last = sentinel.db_alert(False, "timeout", 24 * H, down, last)
    assert "STILL" in msg and "24h" in msg                    # daily reminder
    msg, down, last = sentinel.db_alert(True, None, 30 * H, down, last)
    assert "answering again" in msg and down is None and last is None


def test_sentinel_limit_returns_instead_of_hanging():
    import sentinel
    import time as _t
    t0 = _t.time()
    ok, detail = sentinel._with_limit(lambda: _t.sleep(5), 0.2)
    assert not ok and "over" in detail and _t.time() - t0 < 2
    ok, val = sentinel._with_limit(lambda: 42, 1)
    assert ok and val == 42
    ok, detail = sentinel._with_limit(lambda: 1 / 0, 1)
    assert not ok and "ZeroDivisionError" in detail


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
