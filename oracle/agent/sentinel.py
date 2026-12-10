"""Fly-side sentinel — the vendor-neutral backstop for pipeline alerts.

The local watchdog (scripts/watchdog.py) has a documented blind spot: it runs on the
same machine as the sync, so a sleeping Mac alerts only after it wakes. A cloud
scheduled agent covers that, but it belongs to an AI vendor. This module is the third
layer, on infrastructure the user already owns: the hosted MCP server runs 24/7 next to
the database that holds the sync heartbeat, so a daemon thread here can notice a dead
pipeline and push a Telegram message with no AI vendor in the loop at all.

Scope is deliberately narrower than the local watchdog: only DOWN / no-heartbeat alert
(the pipeline is properly dead). Degraded runs and failing streaks stay with the richer
layers; a backstop that comments on everything is noise, and silence means healthy.

Quiet is stateless: alerting decisions derive from hours_since alone, so no state
survives restarts and none is needed. First day past the window alerts, then every third
day while the outage persists (day 0, 3, 6, ...). check_once sends each overdue-day's
message at most once per process, however often it checks. Known wrinkle, accepted: a redeploy mid-outage restarts
the clock on the process (not the math), so an alert-day deploy can repeat that day's
message.

DB CANARY: every check first does a real 1-row read of `posts` in a worker thread with
a hard limit. A database that stops answering makes the heartbeat read hang instead of
fail, and a hung check alerts nobody. So a DB that doesn't answer within
SENTINEL_CANARY_SECONDS is an alert of its own (first detection, then once a day), and
its recovery sends one "back" line. Checks run hourly so a freeze is caught within the
hour; the heartbeat alert is sent at most once per overdue-day, so hourly checks don't
turn it into hourly noise.

Config (all optional):
  SENTINEL=0                off switch (default on; sends only if Telegram is configured)
  SENTINEL_INTERVAL_HOURS   check cadence, default 1
  SENTINEL_CANARY_SECONDS   DB canary limit, default 90
  SYNC_EXPECTED_HOURS       same window source_status uses, default health.EXPECTED_HOURS
  TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID   delivery (Fly secrets); unset -> log-only

Requires min_machines_running >= 1 (private/server/fly.toml): a machine that scales to
zero takes its sentinel down with it.
"""
import math
import os
import threading
import time

import health

DB_FIX = ("restart it: Oracle Cloud console > Autonomous Database > your database > "
          "More actions > Restart (takes ~5 min)")
DB_REMIND_HOURS = 24
_sent = set()          # heartbeat alert keys already sent by this process
_db_down_since = None  # epoch of first failed canary, None while healthy
_db_last_sent = None


def should_alert(verdict, expected_hours=None):
    """Pure + unit-tested. verdict (from health.verdict) -> message string or None.
    ok/degraded -> None. down -> message on day 0 past the window, then every 3rd day.
    no-heartbeat -> always message (pre-first-sync or missing table: worth daily noise)."""
    state = verdict.get("state")
    if state not in ("down", "no-heartbeat"):
        return None
    expected = expected_hours if expected_hours is not None else float(
        os.environ.get("SYNC_EXPECTED_HOURS", health.EXPECTED_HOURS))
    hours = verdict.get("hours_since")
    if state == "down":
        days_overdue = math.floor(max(0.0, hours - expected) / 24)
        if days_overdue % 3 != 0:
            return None
        since = f"last successful run {hours:.0f}h ago (about {hours / 24:.1f} days)"
    else:
        since = "no sync run recorded in the database at all"
    return (f"🚨 second brain backstop (Fly): the daily sync looks dead: {since}. "
            "Search and the wiki still work; new content is not being ingested. "
            "Usual cause: the Mac that runs the sync is asleep or the job is unloaded. "
            "I re-check daily and re-alert every 3 days while this persists.")


def _with_limit(fn, seconds):
    """Run fn in a daemon thread; (True, result) or (False, error-text). A hung socket
    read can't be interrupted, so on timeout the thread is abandoned (daemon) and the
    caller moves on. That is the point: the check must not hang with the database."""
    box = {}

    def run():
        try:
            box["ok"] = fn()
        except Exception as e:  # noqa: BLE001
            box["err"] = f"{type(e).__name__}: {str(e)[:120]}"
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        return False, f"a 1-row read took over {seconds:.0f}s"
    if "err" in box:
        return False, box["err"]
    return True, box["ok"]


def db_alert(ok, detail, now, down_since, last_sent, remind_hours=DB_REMIND_HOURS):
    """Pure + unit-tested canary bookkeeping. -> (message or None, down_since, last_sent).
    First failure alerts; a continuing outage reminds every remind_hours; the first
    success after an outage sends one recovery line."""
    if ok:
        if down_since is not None:
            hrs = (now - down_since) / 3600
            return (f"✅ second brain: database answering again (was down ~{hrs:.0f}h).",
                    None, None)
        return None, None, None
    if down_since is None:
        return (f"🚨 second brain (Fly): DATABASE NOT ANSWERING ({detail}). Search, the "
                f"phone front door and every sync are blocked. Fix: {DB_FIX}", now, now)
    if now - last_sent >= remind_hours * 3600:
        hrs = (now - down_since) / 3600
        return (f"🚨 second brain (Fly): database STILL not answering after {hrs:.0f}h. "
                f"Fix: {DB_FIX}", down_since, now)
    return None, down_since, last_sent


def _send(msg):
    import telegram_api
    if telegram_api.configured():
        telegram_api.send_message(msg)
        print("[sentinel] alert delivered", flush=True)
    else:
        print("[sentinel] ALERT (log-only, no Telegram configured): " + msg, flush=True)


def check_once():
    """One check: DB canary, then (if the DB answers) the heartbeat. Returns the
    message(s) sent, or None when quiet."""
    global _db_down_since, _db_last_sent
    import db

    def read():
        conn = db.open_connection()
        try:
            cur = conn.cursor()
            cur.execute("select 1 from posts fetch first 1 rows only")
            cur.fetchall()
            return health.verdict(health.last_heartbeat(conn))
        finally:
            conn.close()

    ok, result = _with_limit(read, float(os.environ.get("SENTINEL_CANARY_SECONDS", "90")))
    msg, _db_down_since, _db_last_sent = db_alert(
        ok, result, time.time(), _db_down_since, _db_last_sent)
    sent = []
    if msg:
        _send(msg)
        sent.append(msg)
    if not ok:
        return "\n".join(sent) or None
    verdict = result
    beat = should_alert(verdict)
    if beat:
        expected = float(os.environ.get("SYNC_EXPECTED_HOURS", health.EXPECTED_HOURS))
        hours = verdict.get("hours_since") or 0
        key = f"{verdict['state']}-{math.floor(max(0.0, hours - expected) / 24)}"
        if key not in _sent:          # hourly checks, at most one message per overdue-day
            _sent.add(key)
            _send(beat)
            sent.append(beat)
    elif verdict.get("state") in ("ok", "degraded"):
        _sent.clear()
    if not sent:
        print(f"[sentinel] healthy (db ok, state={verdict['state']}, "
              f"hours_since={verdict['hours_since']}) — silence means healthy", flush=True)
    return "\n".join(sent) or None


def run_forever():
    """Daemon-thread target, same shape as mcp_http's keep-warm loop: short startup
    delay (skip transient boot states during a deploy), then check every interval.
    Failures never kill the thread — a broken check must not take the server with it."""
    time.sleep(float(os.environ.get("SENTINEL_STARTUP_DELAY", "300")))
    interval = float(os.environ.get("SENTINEL_INTERVAL_HOURS", "1")) * 3600
    while True:
        try:
            check_once()
        except Exception as e:
            print(f"[sentinel] check failed: {e}", flush=True)
        time.sleep(interval)
