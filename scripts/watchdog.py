"""Pipeline watchdog — makes the alarm PUSH, not pull. Silence means healthy.

  ./.venv/bin/python scripts/watchdog.py           # check; message only if something is wrong

The status panel only helps if you look at it, so this scheduled check reads the same
health signals the panel does and sends ONE message to your messaging channel only when
the pipeline needs a human:

  - DOWN / no heartbeat  — no sync run inside the expected window (machine off/asleep,
    job unloaded, or the sync itself is crashing before its heartbeat).
  - REPEATED FAILURES    — a step that failed every one of the last few runs (the same
    consecutive-fail streak the hygiene report headlines). One-off failures and
    deliberate skips do NOT alert: a watchdog that messages daily gets muted, then
    ignored — quiet stays the design (see docs/LOOP_ENGINEERING.md).

Delivery reuses the existing Telegram helper (oracle/agent/telegram_api.py): zero-setup
if a Claude Code Telegram channel is configured on this machine, overridable via
TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID (keychain-aware). Not configured -> the verdict
still prints to the log and the exit code still escalates; nothing breaks.

KNOWN BLIND SPOT (documented, accepted): this runs on the same machine as the sync, so
a sleeping machine alerts only after it wakes ("this broke while you were away"). The
hosted status panel remains the real-time view from other devices.

THREE MORE CHECKS, for the failure the two above cannot see: a database that stops
answering. Jobs hang on it instead of failing, so no streak grows and no heartbeat is missed:
  - DB CANARY            — a real read of `posts`, in a child process with a hard
    time limit, BEFORE anything else touches the DB. A hung database must not hang
    the watchdog too (a socket read with no limit never returns).
  - STUCK JOBS           — any scheduled brain job running past its ceiling is
    stopped (SIGTERM, then SIGKILL) and reported. A frozen sync holds the lock and
    blocks every later sync, so frozen is worse than failed.
  - NAMED FIX + NO REPEATS — every alert line says what to do, and the same alert is
    sent once, then a reminder every REMIND_DAYS, plus one "fixed" line when it clears
    (state in exports/watchdog_state.json).
Runs hourly (launchd StartInterval 3600), so a frozen DB is caught within the hour.

Exit codes: 0 healthy or alert sent, 1 degraded-and-undeliverable (so launchd logs show it).
"""
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "oracle" / "agent"))
sys.path.insert(0, str(HERE))

from dotenv import load_dotenv
load_dotenv(ROOT / "oracle" / ".env")

import datetime  # noqa: E402
import json  # noqa: E402
import signal  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

CANARY_SECONDS = int(os.environ.get("WATCHDOG_CANARY_SECONDS", "90"))
REMIND_DAYS = float(os.environ.get("WATCHDOG_REMIND_DAYS", "3"))
STATE = ROOT / "exports" / "watchdog_state.json"

DB_FIX = ("restart it: Oracle Cloud console > Autonomous Database > your database > "
          "More actions > Restart (takes ~5 min)")

# What to do when a sync step keeps failing. Keyed by sync step label; the fallback
# points at the log. Keep each one an ACTION, not a diagnosis.
FIX_HINTS = {
    "LinkedIn": "Apify token likely rejected: new token at console.apify.com > Settings > API & Integrations",
    "TikTok": "Apify token likely rejected: new token at console.apify.com > Settings > API & Integrations",
    "X": "Apify token likely rejected: new token at console.apify.com > Settings > API & Integrations",
    "Threads": "Apify token likely rejected: new token at console.apify.com > Settings > API & Integrations",
    "Instagram (Apify)": "Apify token likely rejected: new token at console.apify.com > Settings > API & Integrations",
    "Metricool": "Metricool API token rejected or plan lost API access: Metricool > Account Settings > API",
    "Transcripts": "video download or transcription failing: ask Claude to check the Transcripts step",
    "Chat exports": "a dropped export zip failed to load: ask Claude to check ingest_exports",
    "Security check": "open the newest report in private/reports/security/, or ask Claude "
                      "what the security check found",
}

# Steps whose FIRST failure is worth a message: a finding, not a flaky network call.
# Everything else waits for a streak (see compose_alert).
ALERT_ON_FIRST_FAIL = {"Security check"}


def first_fail_lines(history, labels=ALERT_ON_FIRST_FAIL):
    """Pure + unit-tested: one line per listed step that failed on the LATEST sync run."""
    if not history:
        return []
    return [f"second brain: {s.get('label')} found something on the last sync. "
            f"Fix: {FIX_HINTS.get(s.get('label'), 'ask Claude to read the sync log')}"
            for s in history[-1].get("steps", [])
            if s.get("label") in labels and s.get("status") == "fail"]

# Scheduled jobs (launchd ProgramArguments[1], relative to the repo) and the most hours
# a single run may take. Only these are ever stopped: MCP servers and other long-lived
# processes started from this repo are not scheduled jobs and are never touched.
JOB_CEILING_HOURS = {
    "scripts/sync.py": 6,            # sync's own per-step limits sum below this
    "scripts/review.py": 2,
    "scripts/security_check.py": 2,
    "scripts/autosave_repo.py": 1,
    "scripts/watchdog.py": 1,
    "private/agents/athena.py": 2,
    "private/agents/backlog.py": 2,
    "private/agents/day_shift.py": 2,
    "private/agents/night_shift.py": 4,
    "private/agents/weekly_digest.py": 2,
    "private/agents/freshness_check.py": 1,
    "private/agents/invoicing.py": 2,
    "private/agents/payments.py": 2,
    "private/agents/content_ops.py": 2,
}


def parse_etime(etime):
    """Pure: ps etime '[[dd-]hh:]mm:ss' -> seconds."""
    days, _, rest = etime.strip().rpartition("-")
    parts = [int(x) for x in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, sec = parts
    return (int(days) if days else 0) * 86400 + h * 3600 + m * 60 + sec


def find_stuck(ps_lines, root=str(ROOT), ceilings=JOB_CEILING_HOURS, self_pid=None):
    """Pure + unit-tested: `ps -axo pid=,etime=,command=` lines -> [{pid, job, hours}]
    for scheduled jobs past their ceiling. Matches the job script as a whole path
    argument, so `day_shift.py` never matches `night_shift.py` and nothing outside the
    allowlist is ever returned."""
    out = []
    for line in ps_lines:
        bits = line.strip().split(None, 2)
        if len(bits) < 3 or not bits[0].isdigit():
            continue
        pid, etime, cmd = int(bits[0]), bits[1], bits[2]
        if pid == self_pid:
            continue
        for job, ceiling in ceilings.items():
            path = f"{root}/{job}"
            if cmd.endswith(path) or f"{path} " in cmd:
                try:
                    secs = parse_etime(etime)
                except ValueError:
                    break
                if secs > ceiling * 3600:
                    out.append({"pid": pid, "job": job, "hours": round(secs / 3600, 1)})
                break
    return out


def stop_stuck():
    """Find and stop frozen scheduled jobs. Returns alert lines (one per job stopped).
    Only the matched PIDs are signalled — never a parent, never a process group."""
    try:
        ps = subprocess.run(["ps", "-axo", "pid=,etime=,command="],
                            capture_output=True, text=True, timeout=30).stdout.splitlines()
    except Exception as e:
        return [f"second brain: couldn't list running jobs ({type(e).__name__})"]
    lines = []
    for j in find_stuck(ps, self_pid=os.getpid()):
        try:
            os.kill(j["pid"], signal.SIGTERM)
            for _ in range(10):
                time.sleep(1)
                os.kill(j["pid"], 0)          # raises once it is gone
            os.kill(j["pid"], signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            lines.append(f"second brain: {j['job']} frozen {j['hours']}h and could not be stopped")
            continue
        lines.append(f"second brain: {j['job']} was frozen {j['hours']}h, so I stopped it. "
                     f"Usually means the database stopped answering; next run starts clean.")
    return lines


CANARY_CODE = (
    "import sys; sys.path.insert(0, {agent!r}); import db; c = db.open_connection(); "
    "cur = c.cursor(); cur.execute('select 1 from posts fetch first 1 rows only'); "
    "cur.fetchall(); print('ok')")


def db_canary(seconds=CANARY_SECONDS):
    """A real read of the posts table, in a CHILD process with a hard limit: a hung
    socket read can't be interrupted from a thread, but a child can be killed.
    Returns None when healthy, else an alert line naming the fix."""
    code = CANARY_CODE.format(agent=str(ROOT / "oracle" / "agent"))
    t0 = time.time()
    try:
        r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, timeout=seconds)
    except subprocess.TimeoutExpired:
        return (f"second brain: DATABASE NOT ANSWERING (a 1-row read took over {seconds}s). "
                f"Nothing can load or search until it's back. Fix: {DB_FIX}")
    if r.returncode == 0 and "ok" in r.stdout:
        print(f"watchdog: db canary ok ({time.time() - t0:.1f}s)")
        return None
    err = (r.stderr.strip().splitlines() or ["unknown error"])[-1][:160]
    return (f"second brain: DATABASE NOT ANSWERING ({err}). "
            f"Nothing can load or search until it's back. Fix: {DB_FIX}")


def _key(line):
    """Stable identity for an alert line, so 'frozen 7.2h' and 'frozen 8.1h' are the
    same alert: drop digits."""
    return "".join(ch for ch in line.split("(")[0] if not ch.isdigit())[:120]


def dedupe(lines, state, now, remind_days=REMIND_DAYS, carry=False):
    """Pure + unit-tested: (current alert lines, saved state) -> (lines to send, new state).
    New alert -> send. Same alert again -> silent until remind_days have passed since it
    was last sent, then a reminder. An alert that is gone -> one 'fixed' line.
    One-shot reports (a job I already stopped) always send: each is a separate event.
    carry=True (the DB is down, so the DB-based checks didn't run): alerts that are
    absent are kept silently instead of being declared fixed."""
    send, new_state = [], {}
    for line in lines:
        if "so I stopped it" in line:
            send.append(line)
            continue
        k = _key(line)
        prev = state.get(k)
        if prev is None:
            send.append(line)
            new_state[k] = {"first": now, "last": now}
        elif now - prev["last"] >= remind_days * 86400:
            days = int((now - prev["first"]) // 86400)
            send.append(f"{line} (reminder: still true after {days} days)")
            new_state[k] = {"first": prev["first"], "last": now}
        else:
            new_state[k] = prev
    for k in state:
        if k in new_state:
            continue
        if carry:
            new_state[k] = state[k]
        else:
            send.append(f"fixed: {k.replace('second brain: ', '').strip()[:90]}")
    return send, new_state


def _load_state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def compose_alert(verdict, streaks):
    """Pure + unit-tested: the message to push, or None when nothing warrants one.
    Alert-worthy = pipeline down / never ran, or a consecutive-fail streak. A merely
    'degraded' run (one-off fail, deliberate skip) stays silent — the hygiene report
    and status panel carry those."""
    lines = []
    if verdict["state"] in ("down", "no-heartbeat"):
        since = (f"last sync run {verdict['hours_since']}h ago"
                 if verdict["hours_since"] is not None else "no sync run recorded yet")
        lines.append(f"second brain: pipeline {verdict['state'].upper()} — {since}")
    for s in streaks:
        fix = FIX_HINTS.get(s["step"], "ask Claude to read ~/Library/Logs/secondbrain-sync.log")
        lines.append(f"second brain: {s['step']} step has failed "
                     f"{s['consecutive_fails']}+ runs in a row (since {s['last_run'][:10]}). "
                     f"Fix: {fix}")
    return "\n".join(lines) or None


def webhook_alert(expected_url, info, now=None):
    """Pure + unit-tested: is the chat webhook (a phone front door pointed at the
    hosted server) still receiving? Alert when the webhook is unset/wrong — a
    polling listener silently steals it back — or when Telegram reports delivery
    errors in the last 24h. `info` = getWebhookInfo()['result']. Silence must be
    loud: a deaf front door looks identical to a quiet day without this check."""
    if not expected_url:
        return None
    url = (info or {}).get("url") or ""
    if url != expected_url:
        what = "UNSET" if not url else f"WRONG ({url})"
        return (f"second brain: chat webhook {what} — the phone front door is deaf. "
                f"Expected {expected_url}; a polling listener may have stolen it "
                f"(re-run setWebhook).")
    led = (info or {}).get("last_error_date")
    pending = (info or {}).get("pending_update_count") or 0
    # A delivery error with NOTHING pending is a transient that already healed —
    # on a scale-to-zero host the classic case is a cold start outrunning the
    # sender's patience, after which the retry lands. Alerting on that trains
    # her to ignore the channel. Only a real backlog means messages are stuck.
    if led and now and 0 <= (now - led) < 24 * 3600 and pending > 0:
        msg = ((info or {}).get("last_error_message") or "")[:120]
        return (f"second brain: chat webhook deliveries FAILING — {pending} message(s) "
                f"stuck, last error {int((now - led) // 3600)}h ago: {msg}")
    return None


def _check_webhook():
    """Fetch getWebhookInfo when TELEGRAM_WEBHOOK_URL is configured; a fetch
    failure is itself alert-worthy (can't-check must not read as healthy).
    SELF-REPAIR: when the webhook is unset/wrong and TELEGRAM_WEBHOOK_SECRET is
    available, re-run setWebhook instead of only complaining — a stray polling
    listener deletes the webhook as a side effect of starting, and the fix is
    deterministic. The alert still fires, downgraded to a repair notice."""
    expected = os.environ.get("TELEGRAM_WEBHOOK_URL", "").strip()
    if not expected:
        return None
    import telegram_api
    import time
    import urllib.parse
    import urllib.request
    tok = telegram_api._token()
    if not tok:
        return "second brain: TELEGRAM_WEBHOOK_URL set but no bot token — can't check the front door"
    try:
        with urllib.request.urlopen(
                f"https://api.telegram.org/bot{tok}/getWebhookInfo", timeout=30) as r:
            info = json.loads(r.read()).get("result", {})
    except Exception as e:
        return f"second brain: webhook check FAILED ({type(e).__name__}) — front door state unknown"
    alert = webhook_alert(expected, info, now=time.time())
    secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if alert and ("UNSET" in alert or "WRONG" in alert) and secret:
        try:
            data = urllib.parse.urlencode({
                "url": expected, "secret_token": secret,
                "allowed_updates": '["message"]'}).encode()
            with urllib.request.urlopen(
                    f"https://api.telegram.org/bot{tok}/setWebhook", data=data,
                    timeout=30) as r:
                ok = json.loads(r.read()).get("ok")
            if ok:
                return ("second brain: chat webhook was UNSET (a polling listener "
                        "stole it) — REPAIRED, front door is back. Root fix: stop "
                        "whatever polls this bot.")
        except Exception as e:
            return alert + f" (auto-repair failed: {type(e).__name__})"
    return alert


def _deliver(text):
    import telegram_api
    if not telegram_api.configured():
        print("watchdog: no messaging channel configured — alert is log-only "
              "(set TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID or pair the Claude Code channel)")
        return False
    telegram_api.send_message(text)
    print("watchdog: alert delivered")
    return True


def main():
    lines = stop_stuck()                      # first: frozen jobs hold locks and sessions
    db_down = db_canary()
    if db_down:
        lines.append(db_down)                 # skip every DB read below: it would hang
    else:
        import db
        import health
        conn = db.open_connection()
        try:
            verdict = health.verdict(health.last_heartbeat(conn))
        finally:
            conn.close()
        try:
            from memory_review import failing_streaks
            status = ROOT / "exports" / "sync_status.json"
            history = json.loads(status.read_text()) if status.exists() else []
            streaks = [s for s in failing_streaks(history)
                       if s["step"] not in ALERT_ON_FIRST_FAIL]   # those have their own line
            first = first_fail_lines(history)
        except Exception:
            streaks, first = [], []   # a malformed ledger must not silence the down check
        alert = compose_alert(verdict, streaks)
        lines.extend(first)
        if alert:
            lines.extend(alert.splitlines())
        elif not first:
            print(f"watchdog: pipeline ok (state={verdict['state']}, "
                  f"last run {verdict['hours_since']}h ago)")
    wh = _check_webhook()
    if wh:
        lines.append(wh)

    send, state = dedupe(lines, _load_state(), time.time(), carry=bool(db_down))
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1))
    if lines and not send:
        print(f"watchdog: {len(lines)} known issue(s), already sent — quiet until reminder:\n"
              + "\n".join(lines))
    if not send:
        if not lines:
            print("watchdog: healthy — silence means healthy")
        return
    print(f"watchdog: ALERT {datetime.datetime.now():%Y-%m-%d %H:%M}\n" + "\n".join(send))
    if not _deliver("\n".join(send)):
        sys.exit(1)


if __name__ == "__main__":
    main()
