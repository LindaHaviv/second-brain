"""Keep the brain current — and never let the derived layers go stale.

The rule: whenever new content lands, the *synthesized* layers must be rebuilt too. So this always
runs in order:  pull configured API sources  ->  classify if needed  ->  refresh the wiki  ->
consolidate memory  ->  rotate expired raw memory + write the hygiene report. (The wiki +
consolidation read only visibility='content', so private/off-topic never seep in; rotation only
touches raw layers whose lessons consolidation just distilled — see docs/LOOP_ENGINEERING.md,
"Forgetting is a designed stage".)

  ./.venv/bin/python scripts/sync.py

Schedule it (daily/weekly) as a macOS LaunchAgent for hands-off updates. Export-only sources
(ChatGPT/LinkedIn) are separate — drop a new export, run its loader, and this folds the new
content in. SAFETY NET: re-importing a chat export RESETS visibility tags (private chats would
be searchable again) — sync detects that state and reruns the classifier automatically.
"""
import os
import pathlib
import subprocess
import sys

from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parents[1]
load_dotenv(ROOT / "oracle" / ".env")   # so cred checks + child processes see the config
sys.path.insert(0, str(ROOT / "oracle" / "agent"))
PY = sys.executable

# which credential the configured LLM provider needs (ollama needs none) — the
# classify/wiki/consolidate steps are provider-agnostic via oracle/agent/llm.py
LLM_KEY = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}.get(
    os.environ.get("LLM_PROVIDER", "anthropic").lower())

# (label, argv, required_env) — a loader is skipped when its credential isn't configured.
STEPS = [
    # weekly in-place token refresh (keychain-backed tokens only) — keeps the 60-day
    # Meta expiry permanently reset so the loader can't go quietly dark again
    ("IG token refresh", [str(ROOT / "scripts" / "instagram_token.py"),
                          "--refresh", "--auto"],                       "IG_ACCESS_TOKEN"),
    ("Instagram",    [str(ROOT / "scripts" / "instagram.py")],          "IG_ACCESS_TOKEN"),
    # Metricool: official API, one token, posts + stats for IG/LinkedIn/TikTok/X/Threads/Facebook.
    # Once it's configured, the Apify self-scrapes it covers are skipped (see SUPERSEDED).
    ("Metricool",    [str(ROOT / "scripts" / "metricool.py")],          "METRICOOL_TOKEN"),
    # apify fallback keeps IG fresh while the official-API token path is unconfigured
    ("Instagram (Apify)", [str(ROOT / "scripts" / "instagram_apify.py")], "IG_HANDLE"),
    ("LinkedIn",     [str(ROOT / "scripts" / "linkedin_apify.py")],     "APIFY_TOKEN"),
    ("TikTok",       [str(ROOT / "scripts" / "tiktok_apify.py")],       "TIKTOK_HANDLE"),
    ("X",            [str(ROOT / "scripts" / "x_apify.py")],            "X_HANDLE"),
    ("Threads",      [str(ROOT / "scripts" / "threads_apify.py")],      "THREADS_HANDLE"),
    ("YouTube",      [str(ROOT / "scripts" / "youtube_harvest.py")],    "YT_CHANNEL_URL"),
    ("Obsidian",     [str(ROOT / "scripts" / "obsidian.py")],           "OBSIDIAN_VAULT"),
    ("Google Drive", [str(ROOT / "scripts" / "gdrive.py")],             "GDRIVE_KEY"),
    ("Notion",       [str(ROOT / "scripts" / "notion.py")],             "NOTION_TOKEN"),
    ("Substack",     [str(ROOT / "scripts" / "substack.py")],           "SUBSTACK_URL"),
    # after the loaders, before the derived layers: stamp the content calendar with
    # what actually shipped (its report-note then rides the wiki/consolidate rebuild)
    ("Reconcile",    [str(ROOT / "scripts" / "reconcile_content.py")],  "NOTION_CONTENT_TRACKER"),
    ("Claude Code",  [str(ROOT / "scripts" / "claude_code.py")],        None),
    # what the OTHER Claude Code folders learned about the user (their memory files +
    # explicit feedback in their sessions) -> notes, one way, before the wiki sees them
    ("Claude Code learnings", [str(ROOT / "scripts" / "claude_code_sweep.py")], LLM_KEY),
    # the spoken words of every published video, daily, newest first (TRANSCRIBE_MAX/run);
    # after every loader so new posts are seen, before the wiki so it compiles from them
    ("Transcripts",  [str(ROOT / "scripts" / "transcribe_posts.py")],   "TRANSCRIBE_BACKEND"),
    ("Wiki refresh", [str(ROOT / "oracle" / "agent" / "wiki.py"), "--refresh"], None),
    ("Consolidate",  [str(ROOT / "scripts" / "consolidate.py")],        None),
    # forgetting stages, in the only safe order: distill first (Consolidate, above), THEN
    # rotate raw logs whose lessons are distilled, then report what the human should curate
    ("Memory expiry", [str(ROOT / "scripts" / "memory_expire.py"), "--apply"],  None),
    ("Memory review", [str(ROOT / "scripts" / "memory_review.py"), "--write"],  None),
    ("Registry",     [str(ROOT / "scripts" / "build_registry.py")],     None),  # auto-detect what's built
    # after every write of this run: the repo and the brain audit themselves (tracked
    # files, hooks, untagged rows, credential shapes, notes vs the privacy deny-list).
    # A RED finding fails the step, and the watchdog reports that on the FIRST failure.
    ("Security check", [str(ROOT / "scripts" / "security_check.py")], None),
    # last, so the snapshot holds everything this run loaded: a full local copy of every
    # table, readable without the database (exports/backup/<date>/, newest 7 kept)
    ("Backup",       [str(ROOT / "scripts" / "backup.py")],             None),
]

# step label -> the env var whose presence retires it. Apify scrapes stay as the fallback
# for a clone without Metricool, and come back if the token is removed.
SUPERSEDED = {"Instagram (Apify)": "METRICOOL_TOKEN", "LinkedIn": "METRICOOL_TOKEN",
              "TikTok": "METRICOOL_TOKEN", "X": "METRICOOL_TOKEN",
              "Threads": "METRICOOL_TOKEN"}
# Metricool without a token: a scheduled assistant task pulls through the connector and runs
# `metricool.py --from-sessions` (see that file). METRICOOL_VIA_CONNECTOR=1 says so, and
# retires the same scrapes.
METRICOOL_SWITCHES = ("METRICOOL_TOKEN", "METRICOOL_VIA_CONNECTOR")


def superseded(label, env):
    """True when Metricool (by token or by connector) covers this step."""
    return label in SUPERSEDED and any(env.get(k) for k in METRICOOL_SWITCHES)


# Steps that skip for want of a credential, yet lose nothing while Metricool carries the
# same content: the Instagram Graph API pair, and the token loader itself when the pull
# comes through the connector.
COVERED_WHEN_METRICOOL = {"IG token refresh", "Instagram"}


def expected_skip(label, env):
    """True when this step skipping is the plan, not a gap. The heartbeat marks those so
    the status panel reports only skips that cost something."""
    if superseded(label, env):
        return True
    on = any(env.get(k) for k in METRICOOL_SWITCHES)
    if label in COVERED_WHEN_METRICOOL:
        return on
    if label == "Metricool":
        return bool(env.get("METRICOOL_VIA_CONNECTOR")) and not env.get("METRICOOL_TOKEN")
    return False


# Steps of your own, kept out of the public repo: private/sync_steps.json, a list of
#   {"label": "My step", "argv": ["private/agents/my_step.py", "run"],
#    "need": "SOME_ENV_VAR" | "LLM" | null, "after": "Claude Code learnings", "limit_min": 30}
# argv[0] is relative to the repo root. `after` names an existing step; without it (or
# with an unknown name) the step runs at the end, just before Backup. They get the same
# time limit, heartbeat and failure alerts as every other step.
PRIVATE_STEPS_FILE = ROOT / "private" / "sync_steps.json"


def with_private_steps(steps, path=None, limits=None):
    """steps + the ones declared in private/sync_steps.json. A missing file changes
    nothing; a broken file or entry is reported and skipped, never fatal."""
    import json
    path = pathlib.Path(path or PRIVATE_STEPS_FILE)
    limits = STEP_LIMITS_MIN if limits is None else limits
    steps = list(steps)
    if not path.exists():
        return steps
    try:
        entries = json.loads(path.read_text())
        assert isinstance(entries, list)
    except Exception as e:  # noqa: BLE001
        print(f"!! {path.name} unreadable ({type(e).__name__}): private steps skipped")
        return steps
    for e in entries:
        try:
            label, argv = e["label"], [str(a) for a in e["argv"]]
            script = (ROOT / argv[0]).resolve()
            if any(s[0] == label for s in steps) or not script.is_relative_to(ROOT):
                raise ValueError("label already in use, or script outside the repo")
            need = LLM_KEY if e.get("need") == "LLM" else e.get("need")
            step = (label, [str(script), *argv[1:]], need)
            names = [s[0] for s in steps]
            at = (names.index(e["after"]) + 1 if e.get("after") in names
                  else names.index("Backup") if "Backup" in names else len(steps))
            steps.insert(at, step)
            if e.get("limit_min"):
                limits[label] = int(e["limit_min"])
        except Exception as err:  # noqa: BLE001
            print(f"!! {path.name}: entry {e!r} skipped ({type(err).__name__}: {err})")
    return steps


def resolve_memory_backend(env):
    """Mirrors research_agent._resolve_backend: unset -> oamp, except ollama -> custom.
    Parity is enforced by tests/test_brain.py::test_backend_resolution_parity."""
    return (env.get("MEMORY_BACKEND") or (
        "custom" if env.get("LLM_PROVIDER", "anthropic").lower() == "ollama"
        else "oamp")).lower()


# ship path only: sweep the package's extracted memories against the structural
# privacy deny-list (the prompt guard filters; this enforces). No-op on custom.
if resolve_memory_backend(os.environ) == "oamp":
    STEPS.append(("OAMP privacy sweep", [str(ROOT / "scripts" / "oamp_sweep.py")], None))


def _tags_look_reset():
    """True when chat posts exist but NONE are tagged business/archived — the signature of a
    fresh chat re-import (loaders reset visibility to the default). In that state private chats
    are searchable again, so classification must run BEFORE the wiki/memory rebuild."""
    try:
        import db
        conn = db.open_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM posts WHERE platform_id IN "
                        "('chatgpt','claude','claude_code')")
            chats = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM posts WHERE platform_id IN "
                        "('chatgpt','claude','claude_code') AND visibility IN "
                        "('business','archived')")
            tagged = cur.fetchone()[0]
        conn.close()
        return chats > 50 and tagged == 0
    except Exception as e:
        print(f"  (classify guard check failed: {e})")
        return False


def _write_status(results):
    """Append this run's per-step outcomes to exports/sync_status.json (last 30 runs kept),
    so a weekly report (yours to write — see docs/LOOP_ENGINEERING.md) can escalate
    a step that fails or skips REPEATEDLY into a headline instead of a log line."""
    import datetime
    import json
    path = ROOT / "exports" / "sync_status.json"
    try:
        history = json.loads(path.read_text()) if path.exists() else []
    except Exception:
        history = []
    history.append({"run_at": datetime.datetime.now().isoformat(timespec="seconds"),
                    "steps": results})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history[-30:], indent=1))
    # HEARTBEAT: the same outcomes into the DB (oracle/schema/09_sync_runs.sql), so the
    # hosted status panel can prove the pipeline ran — readable from any device, even
    # with this machine closed. Best-effort: a heartbeat failure never fails the sync.
    try:
        import socket
        import db
        import health
        conn = db.open_connection()
        try:
            health.record_run(conn, results, host=socket.gethostname())
        finally:
            conn.close()
        print("  (heartbeat written to the brain)")
    except Exception as e:
        print(f"  (heartbeat write failed — panel ages until next success: {e})")


# Hard ceiling per step, in minutes. A step that hangs (a DB read that never returns, a
# stuck HTTP call) would otherwise hold sync.lock indefinitely, so no later sync could
# start. Past its limit a step is killed and recorded as a fail; the sync moves on.
# Limits sit well above each step's slowest normal run in exports/sync_status.json.
STEP_LIMIT_MIN = int(os.environ.get("SYNC_STEP_LIMIT_MIN", "30"))
STEP_LIMITS_MIN = {"Claude Code": 90, "Wiki refresh": 90, "Google Drive": 60,
                   "Notion": 45, "Live posts": 75, "Transcripts": 90, "Metricool": 30}


def _run_step(label, argv, results):
    import time
    t0 = time.time()
    env = dict(os.environ, LOOP_LABEL=label)   # tag the loop ledger per step
    limit = STEP_LIMITS_MIN.get(label, STEP_LIMIT_MIN)
    why = None
    try:
        rc = subprocess.run([PY, *argv], env=env, timeout=limit * 60).returncode
    except subprocess.TimeoutExpired:          # run() has already killed the child
        rc, why = 1, f"timed out after {limit} min (killed)"
        print(f"  {label}: {why}")
    entry = {"label": label, "status": "fail" if rc else "ok",
             "seconds": round(time.time() - t0, 1)}
    if why:
        entry["why"] = why
    results.append(entry)
    return rc


def _lock():
    """One sync at a time. The 9:00 LaunchAgent and a manual run overlapped this morning
    and both re-embedded the same transcripts; the loser of the race just exits."""
    import fcntl
    path = ROOT / "exports" / "sync.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("sync: another sync is already running (exports/sync.lock held) — exiting")
        sys.exit(0)
    fh.write(str(os.getpid()))
    fh.flush()
    return fh   # keep the handle alive for the whole run


def main():
    _lock_fh = _lock()  # noqa: F841 - released when the process exits
    results = []
    # FIRST: pick up any new chat-export zips (drop-zip-and-forget). Runs before the
    # tags-reset check so a fresh import gets classified in THIS run, not tomorrow's.
    if "Chat exports" in {x.strip() for x in os.environ.get("SYNC_SKIP_STEPS", "").split(",")}:
        print("— skip Chat exports (SYNC_SKIP_STEPS)")
        results.append({"label": "Chat exports", "status": "skip", "seconds": 0,
                        "why": "skipped on this runner (SYNC_SKIP_STEPS)"})
    else:
        print("=== Chat exports (watch folder) ===", flush=True)
        _run_step("Chat exports", [str(ROOT / "scripts" / "ingest_exports.py")], results)

    steps = with_private_steps(STEPS)
    if _tags_look_reset():
        print("!! chat visibility tags look RESET (fresh import?) — classifying before rebuild")
        # insert right before the wiki refresh: AFTER every ingest step (so freshly
        # imported chats get tagged) and BEFORE anything derived is rebuilt
        wiki_at = next(i for i, s in enumerate(steps) if s[0] == "Wiki refresh")
        steps.insert(wiki_at, ("Classify (safety net)",
                               [str(ROOT / "scripts" / "classify_private.py"), "--apply"],
                               LLM_KEY))
    # SYNC_SKIP_STEPS: comma-separated step labels to skip on THIS runner. The cloud
    # runner (private/jobs/) sets it to the steps that only make sense on the Mac
    # (local vault, local Claude Code transcripts, the Downloads watch folder); the
    # Mac runner leaves it unset. Skips are recorded like credential skips.
    skip = {x.strip() for x in os.environ.get("SYNC_SKIP_STEPS", "").split(",") if x.strip()}
    failed = []
    for label, argv, need in steps:
        if label in skip:
            print(f"— skip {label} (SYNC_SKIP_STEPS)")
            results.append({"label": label, "status": "skip", "seconds": 0,
                            "why": "skipped on this runner (SYNC_SKIP_STEPS)"})
            continue
        if superseded(label, os.environ):
            print(f"— skip {label} (covered by Metricool)")
            results.append({"label": label, "status": "skip", "seconds": 0,
                            "why": "covered by Metricool", "expected": True})
            continue
        if need and not os.environ.get(need):
            print(f"— skip {label} (no {need})")
            rec = {"label": label, "status": "skip", "seconds": 0,
                   "why": f"no {need} configured"}
            if expected_skip(label, os.environ):
                rec["why"] = ("pulled through the Metricool connector" if label == "Metricool"
                              else "covered by Metricool")
                rec["expected"] = True
            results.append(rec)
            continue
        timeouts = sum(1 for r in results if "timed out" in r.get("why", ""))
        if timeouts >= 2:
            # Two hung steps in one run = something shared is down (almost always the
            # database). Grinding through every remaining limit would hold the lock for
            # hours; stop, record why, and let the watchdog's DB check raise the alarm.
            print(f"— skip {label} (run aborted: {timeouts} steps timed out)")
            results.append({"label": label, "status": "skip", "seconds": 0,
                            "why": f"run aborted after {timeouts} timeouts"})
            continue
        print(f"\n=== {label} ===", flush=True)
        if _run_step(label, argv, results):
            print(f"  {label} FAILED — continuing")
            failed.append(label)
    _write_status(results)
    print(f"\nsync complete." + (f" failed: {', '.join(failed)}" if failed else " all steps ok."))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
