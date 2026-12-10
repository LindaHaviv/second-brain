"""Collect step (Metricool): your published posts + their stats, from the scheduler you
already use, through its official REST API. One token instead of a scraper per network.

Covers Instagram (posts + reels), LinkedIn, TikTok, X, Threads and Facebook (posts +
reels). YouTube stays with youtube_harvest.py: Metricool's only YouTube video endpoint
is deprecated. A network that isn't connected for the brand answers 404 and is skipped.

What it brings: the caption exactly as posted, the URL, the publish time, and the
numbers (likes, comments, views). What it can't bring: what you SAY in a video. That is
the Transcripts step's job; every video row this writes is marked reel/video so the
transcriber picks it up. Caption + transcript, both, on the same post.

Config (oracle/.env; the sync step is skipped while METRICOOL_TOKEN is unset):
  METRICOOL_TOKEN=keychain:metricool-token   # Metricool > Account Settings > API
  METRICOOL_USER_ID=<number after userId= in any Metricool app URL>
  METRICOOL_BLOG_ID=<number after blogId= : the brand>
  METRICOOL_TZ=America/New_York              # optional
API access needs a Metricool Advanced or Custom plan.

Writes are UPDATE-FIRST: a post already in the brain (from an earlier loader, matched by
the network's own post id inside the URL, so /p/ vs /reel/ or a tracking suffix can't
fork a duplicate) gets fresh caption and counts IN PLACE. Its post_id, transcript chunks,
visibility, series and sponsor tags are untouched. Only genuinely new posts are inserted.

Fail-closed: auth errors, HTTP errors and a payload with no recognisable posts exit
non-zero -> sync heartbeat -> watchdog alert (with the fix named).

  ./.venv/bin/python scripts/metricool.py                # last 30 days (the sync step)
  ./.venv/bin/python scripts/metricool.py --days 400     # backfill
  ./.venv/bin/python scripts/metricool.py --dry-run      # fetch + match, write nothing
  ./.venv/bin/python scripts/metricool.py --from-export FILE   # no token: load a saved pull

  ./.venv/bin/python scripts/metricool.py --from-sessions 60  # no token: load what an
                                                               # assistant session just pulled

--from-sessions N is the no-token daily path: an assistant session (a scheduled task) calls
the connector's getAnalyticsDataByMetrics once per network, then runs this. It reads the
connector's answers verbatim out of the session transcripts written in the last N minutes
(~/.claude/projects/**.jsonl), so no caption is ever retyped, saves them as
exports/metricool_connector_<date>.json, and loads that file.

--from-export loads posts pulled through Metricool's MCP connector (an assistant session
calls getAnalyticsDataByMetrics per network and saves the answers). FILE is a JSON list of
{"metrics": [field ids], "rows": [[...], ...]}; field ids are mapped to the same shapes
the REST endpoints return, so both paths share parse() and the same update-first write.
"""
import argparse
import datetime
import html
import json
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "oracle" / "agent"))

BASE = "https://app.metricool.com/api"
DEFAULT_DAYS = 30
CAPTION_MAX = 8000

# (endpoint, brain platform_id). Field names below are from Metricool's published
# OpenAPI spec (app.metricool.com/api/swagger.json, read 2026-12-07).
ENDPOINTS = [
    ("/v2/analytics/posts/instagram", "instagram"),
    ("/v2/analytics/reels/instagram", "instagram"),
    ("/v2/analytics/posts/linkedin", "linkedin"),
    ("/v2/analytics/posts/tiktok", "tiktok"),
    ("/v2/analytics/posts/twitter", "x"),
    ("/v2/analytics/posts/threads", "threads"),
    ("/v2/analytics/posts/facebook", "facebook"),
    ("/v2/analytics/reels/facebook", "facebook"),
]
PLATFORM_NAMES = {"instagram": "Instagram", "linkedin": "LinkedIn", "tiktok": "TikTok",
                  "x": "X", "threads": "Threads", "facebook": "Facebook"}


def _int(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _when(v):
    """DateTimeInfo {dateTime, timezone} or an ISO string -> naive datetime (as given)."""
    if isinstance(v, dict):
        v = v.get("dateTime")
    if not v:
        return None
    if re.fullmatch(r"\d{14}", str(v)):          # connector rows: 20261208234339
        return datetime.datetime.strptime(str(v), "%Y%m%d%H%M%S")
    try:
        return datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


_LI_MENTION = re.compile(r"@\[([^\]]+)\]\(urn:li:[^)]*\)")
_LI_HASHTAG = re.compile(r"\{hashtag\|\\?#\|([^}]+)\}")
_LI_ESCAPE = re.compile(r"\\([()\[\]{}#*_~<>|@&.!+=-])")


def clean_text(platform, text):
    """Pure + unit-tested: Metricool's raw text -> the post as a reader sees it.
    LinkedIn arrives with its composer markup (@[Name](urn:li:...), {hashtag|\\#|Tag},
    backslash-escaped punctuation); X arrives with HTML entities (&amp;)."""
    text = text or ""
    if platform == "linkedin":
        text = _LI_MENTION.sub(lambda m: m.group(1).replace("\\", ""), text)
        text = _LI_HASHTAG.sub(r"#\1", text)
        text = _LI_ESCAPE.sub(r"\1", text)
    elif platform == "x":
        text = html.unescape(text)
    return text.strip()


def same_text(a, b):
    """Pure + unit-tested: True when two captions differ only in whitespace, straight vs
    curly quotes or HTML entities. Sources flatten line breaks differently (one keeps
    paragraphs, another joins them with spaces); that is not an edit, so the caption
    already in the brain is kept."""
    def norm(t):
        t = html.unescape(t or "")
        t = t.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
        return re.sub(r"\s+", "", t)
    return norm(a) == norm(b)


# Connector field id -> the REST field name parse() reads. Prefix picks the endpoint.
ROW_ENDPOINTS = {"IGPO": "/v2/analytics/posts/instagram", "IGRE": "/v2/analytics/reels/instagram",
                 "LIPO": "/v2/analytics/posts/linkedin", "TKPO": "/v2/analytics/posts/tiktok",
                 "TTTW": "/v2/analytics/posts/twitter", "THPO": "/v2/analytics/posts/threads"}
ROW_FIELDS = {
    "IGPO02": "publishedAt", "IGPO03": "content", "IGPO06": "url", "IGPO07": "type",
    "IGPO13": "likes", "IGPO08": "comments", "IGPO28": "views",
    "IGRE02": "publishedAt", "IGRE03": "content", "IGRE06": "url",
    "IGRE10": "likes", "IGRE07": "comments", "IGRE23": "views",
    "LIPO02": "created", "LIPO04": "description", "LIPO08": "url", "LIPO19": "type",
    "LIPO13": "likes", "LIPO10": "comments", "LIPO12": "impressions", "LIPO16": "videoViews",
    "TKPO02": "createTime", "TKPO05": "videoDescription", "TKPO03": "shareUrl",
    "TKPO08": "likeCount", "TKPO09": "commentCount", "TKPO07": "viewCount",
    "TTTW02": "createdAt", "TTTW03": "text", "TTTW04": "tweetId", "TTTW05": "totalLikes",
    "TTTW08": "totalReplies", "TTTW11": "totalImpressions", "TTTW12": "totalVideoViews",
    "THPO02": "publishedDate", "THPO03": "text", "THPO06": "permalink", "THPO07": "mediaType",
    "THPO09": "likes", "THPO10": "replies", "THPO08": "views",
}


def from_rows(metrics, rows, x_handle=""):
    """Pure + unit-tested: one connector answer -> (endpoint, [REST-shaped items]).
    Raises ValueError on a mixed or unknown set of field ids, so a changed connector
    fails loudly instead of loading half-mapped posts."""
    prefixes = {m[:4] for m in metrics}
    if len(prefixes) != 1 or next(iter(prefixes)) not in ROW_ENDPOINTS:
        raise ValueError(f"metricool: unrecognised field ids {sorted(metrics)}")
    unknown = [m for m in metrics if m not in ROW_FIELDS]
    if unknown:
        raise ValueError(f"metricool: no mapping for field ids {unknown}")
    endpoint = ROW_ENDPOINTS[prefixes.pop()]
    items = []
    for row in rows:
        item = {ROW_FIELDS[m]: v for m, v in zip(metrics, row)}
        if endpoint.endswith("/twitter") and item.get("tweetId") and not item.get("url"):
            item["url"] = f"https://x.com/{x_handle or 'i'}/status/{item['tweetId']}"
        items.append(item)
    return endpoint, items


def match_by_time(when, times, tolerance=90):
    """Pure + unit-tested: the existing post_id published within `tolerance` seconds of
    `when`, or None. LinkedIn only: its URLs carry an activity id from one source and a
    share/ugcPost id from another, so the same post has two different ids; the publish
    second is what both agree on. Ambiguous (two candidates) -> None, never a guess."""
    if not when:
        return None
    near = [pid for pid, t in times if t and abs((t - when).total_seconds()) <= tolerance]
    return near[0] if len(near) == 1 else None


def parse(endpoint, item):
    """Pure + unit-tested: one Metricool item -> {url, text, published_at, likes,
    comments, views, kind} or None when it has no URL or no text."""
    if not isinstance(item, dict):
        return None
    if endpoint.endswith("/instagram"):
        reel = "/reels/" in endpoint
        text, url, when = item.get("content"), item.get("url"), item.get("publishedAt")
        likes, comments = item.get("likes"), item.get("comments")
        views = item.get("views") or item.get("videoViews")
        kind = "reel" if reel or "reel" in (item.get("type") or "").lower() else (
            "carousel" if "carousel" in (item.get("type") or "").lower() else "post")
    elif endpoint.endswith("/linkedin"):
        text = item.get("description") or item.get("title")
        url, when = item.get("url"), item.get("created")
        likes, comments = item.get("likes"), item.get("comments")
        views = item.get("videoViews") or item.get("impressions")
        kind = "video" if "video" in (item.get("type") or "").lower() else "post"
    elif endpoint.endswith("/tiktok"):
        text = item.get("videoDescription") or item.get("title")
        url, when = item.get("shareUrl"), item.get("createTime")
        likes, comments, views = item.get("likeCount"), item.get("commentCount"), item.get("viewCount")
        kind = "video"
    elif endpoint.endswith("/twitter"):
        text, url = item.get("text"), item.get("url")
        when = item.get("createdAt") or item.get("created")
        likes, comments = item.get("totalLikes"), item.get("totalReplies")
        views = item.get("totalImpressions")
        kind = "video" if _int(item.get("totalVideoViews")) > 0 else "post"
    elif endpoint.endswith("/threads"):
        text, url, when = item.get("text"), item.get("permalink"), item.get("publishedDate")
        likes, comments, views = item.get("likes"), item.get("replies"), item.get("views")
        kind = "video" if "video" in (item.get("mediaType") or "").lower() else "post"
    elif endpoint.endswith("/facebook"):
        text, url, when = item.get("text"), item.get("link"), item.get("created")
        likes, comments = item.get("reactions"), item.get("comments")
        views = item.get("videoViews") or item.get("impressions")
        kind = "reel" if "/reels/" in endpoint else (
            "video" if _int(item.get("videoViews")) > 0 else "post")
    else:
        return None
    platform = "x" if endpoint.endswith("/twitter") else endpoint.rsplit("/", 1)[1]
    text = clean_text(platform, text)
    url = (url or "").split("?")[0].strip()
    if not url or not text:
        return None
    return {"url": url[:1000], "text": text[:CAPTION_MAX],
            "title": text.split("\n", 1)[0][:150],
            "published_at": _when(when), "likes": _int(likes),
            "comments": _int(comments), "views": _int(views), "kind": kind}


_KEY = {
    "instagram": re.compile(r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)"),
    "tiktok": re.compile(r"/video/(\d+)"),
    "x": re.compile(r"/status(?:es)?/(\d+)"),
    "threads": re.compile(r"/post/([A-Za-z0-9_-]+)"),
    "linkedin": re.compile(r"(?:activity|share|ugcPost)[:-](\d{10,})"),
    "facebook": re.compile(r"(?:/posts/|/videos/|/reel/|story_fbid=|fbid=)([A-Za-z0-9]+)"),
}


def post_key(platform, url):
    """Pure + unit-tested: the network's own post id inside a URL, so two spellings of
    one post match. Falls back to the normalised URL when no id is recognisable."""
    url = url or ""
    m = _KEY.get(platform) and _KEY[platform].search(url)
    if m:
        return f"{platform}:{m.group(1)}"
    norm = re.sub(r"^https?://(www\.)?", "", url.split("?")[0].strip().rstrip("/").lower())
    return f"{platform}:{norm}"


def fetch(session, endpoint, start, end, auth):
    """One endpoint, one window. Token in the header, never the URL."""
    r = session.get(BASE + endpoint, timeout=120,
                    headers={"X-Mc-Auth": auth["token"]},
                    params={"userId": auth["user"], "blogId": auth["blog"],
                            "from": start.strftime("%Y-%m-%dT00:00:00"),
                            "to": end.strftime("%Y-%m-%dT23:59:59"),
                            "timezone": auth["tz"]})
    if r.status_code in (401, 403):
        sys.exit(f"metricool: {endpoint} refused (HTTP {r.status_code}) - token wrong/expired "
                 "or the plan has no API access (Metricool > Account Settings > API)")
    if r.status_code == 404:
        print(f"  {endpoint}: network not connected for this brand (404) - skipped")
        return []
    if r.status_code != 200:
        sys.exit(f"metricool: {endpoint} failed HTTP {r.status_code}: {r.text[:200]}")
    body = r.json()
    if isinstance(body, dict):
        return body.get("data") or []
    return body if isinstance(body, list) else []


def gather_rest(days):
    """Posts from the REST API for the last `days` days."""
    auth = {"token": os.environ.get("METRICOOL_TOKEN"), "user": os.environ.get("METRICOOL_USER_ID"),
            "blog": os.environ.get("METRICOOL_BLOG_ID"), "tz": os.environ.get("METRICOOL_TZ", "America/New_York")}
    missing = [k for k in ("METRICOOL_TOKEN", "METRICOOL_USER_ID", "METRICOOL_BLOG_ID")
               if not os.environ.get(k)]
    if missing:
        sys.exit(f"metricool: set {', '.join(missing)} in oracle/.env")
    import requests
    end = datetime.date.today()
    start = end - datetime.timedelta(days=days)
    session = requests.Session()
    posts, raw_total = [], 0
    for endpoint, platform in ENDPOINTS:
        items = fetch(session, endpoint, start, end, auth)
        raw_total += len(items)
        got = [dict(p, platform=platform) for p in (parse(endpoint, i) for i in items) if p]
        print(f"  {endpoint}: {len(items)} items, {len(got)} usable")
        posts.extend(got)
    return posts, raw_total


def blocks_from_transcript(lines):
    """Pure + unit-tested: connector answers found in one session transcript (JSONL lines)
    -> [{"metrics", "rows"}], in call order. A call with no parseable answer is skipped."""
    calls, answers, order = {}, {}, []
    for line in lines:
        try:
            content = (json.loads(line).get("message") or {}).get("content")
        except (ValueError, AttributeError):
            continue
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and str(b.get("name", "")).endswith("getAnalyticsDataByMetrics"):
                calls[b.get("id")] = (b.get("input") or {}).get("metrics") or []
                order.append(b.get("id"))
            elif b.get("type") == "tool_result":
                c = b.get("content")
                answers[b.get("tool_use_id")] = c if isinstance(c, str) else "".join(
                    x.get("text", "") for x in (c or []) if isinstance(x, dict))
    blocks = []
    for tid in order:
        try:
            rows = json.loads(answers.get(tid) or "")["rows"]
        except (ValueError, KeyError, TypeError):
            continue
        if calls[tid] and isinstance(rows, list):
            blocks.append({"metrics": calls[tid], "rows": rows})
    return blocks


def latest_per_network(blocks):
    """Pure + unit-tested: keep the LAST usable block per network (field-id prefix), so a
    retried or repeated pull never loads twice. Blocks with unknown field ids are dropped."""
    keep = {}
    for b in blocks:
        prefixes = {m[:4] for m in b["metrics"]}
        if len(prefixes) == 1 and next(iter(prefixes)) in ROW_ENDPOINTS:
            keep[next(iter(prefixes))] = b
    return [keep[k] for k in sorted(keep)]


def collect_from_sessions(minutes, root=None):
    """Connector answers from every session transcript modified in the last `minutes`."""
    import time
    root = pathlib.Path(root or pathlib.Path.home() / ".claude" / "projects")
    cutoff = time.time() - minutes * 60
    files = sorted((f for f in root.rglob("*.jsonl") if f.stat().st_mtime >= cutoff),
                   key=lambda f: f.stat().st_mtime)
    blocks = []
    for f in files:
        with open(f, encoding="utf-8", errors="ignore") as fh:
            blocks.extend(blocks_from_transcript(fh))
    return latest_per_network(blocks)


def gather_export(path):
    """Posts from a saved connector pull (see --from-export in the module docstring)."""
    platform_of = dict(ENDPOINTS)
    posts, raw_total = [], 0
    for block in json.load(open(path)):
        endpoint, items = from_rows(block["metrics"], block["rows"],
                                    x_handle=os.environ.get("X_HANDLE", "").lstrip("@"))
        raw_total += len(items)
        got = [dict(p, platform=platform_of[endpoint]) for p in (parse(endpoint, i) for i in items) if p]
        print(f"  {endpoint}: {len(items)} items, {len(got)} usable")
        posts.extend(got)
    return posts, raw_total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-export", metavar="FILE",
                    help="load a saved connector pull instead of calling the REST API")
    ap.add_argument("--from-sessions", metavar="MINUTES", type=int,
                    help="load what an assistant session pulled through the connector "
                         "in the last MINUTES")
    a = ap.parse_args()

    if a.from_sessions:
        blocks = collect_from_sessions(a.from_sessions)
        if not blocks:
            sys.exit(f"metricool: no connector pull found in sessions from the last "
                     f"{a.from_sessions} min - nothing loaded")
        out = ROOT / "exports" / f"metricool_connector_{datetime.date.today().isoformat()}.json"
        out.parent.mkdir(exist_ok=True)
        json.dump(blocks, open(out, "w"), ensure_ascii=False)
        print(f"metricool: {len(blocks)} network pulls saved to {out.name}")
        a.from_export = str(out)

    import db  # noqa: F401  (resolves keychain:<item> env values before we read them)
    if a.from_export:
        posts, raw_total = gather_export(a.from_export)
        span = f"in {pathlib.Path(a.from_export).name}"
    else:
        posts, raw_total = gather_rest(a.days)
        span = f"in the last {a.days}d"
    if raw_total and not posts:
        sys.exit(f"metricool: {raw_total} items came back but none had a URL + text - "
                 "the API's field names may have changed; nothing written")

    conn = db.open_connection()
    cur = conn.cursor()
    existing, captions, times = {}, {}, {}
    for platform in {p["platform"] for p in posts}:
        for pid, url, cap, pub in cur.execute(
                "select post_id, url, caption, published_at from posts "
                "where platform_id = :p and url is not null", p=platform):
            k = post_key(platform, url)
            if k not in existing:
                existing[k], captions[pid] = pid, cap
            times.setdefault(platform, []).append((pid, pub))

    def find(p):
        """post_id already holding this post, or None."""
        pid = existing.get(post_key(p["platform"], p["url"]))
        if pid is None and p["platform"] == "linkedin":
            pid = match_by_time(p["published_at"], times.get("linkedin", []))
        return pid

    seen, todo = set(), []
    for p in posts:
        k = post_key(p["platform"], p["url"])
        if k not in seen:
            seen.add(k)
            todo.append((p, find(p)))
    new = [p for p, pid in todo if pid is None]
    print(f"metricool: {len(todo)} posts {span}, "
          f"{len(todo) - len(new)} already in the brain (refresh), {len(new)} new")
    if a.dry_run:
        for p in new[:200]:
            print(f"  NEW {p['platform']:9s} {p['published_at']} {p['kind']:8s} {p['url']}")
        return

    cur.execute("alter session disable parallel dml")
    for platform in {p["platform"] for p in new}:
        cur.execute("merge into platforms t using (select :id id from dual) s "
                    "on (t.platform_id = s.id) when not matched then "
                    "insert (platform_id, display_name) values (:id, :name)",
                    id=platform, name=PLATFORM_NAMES.get(platform, platform))
    recaptioned = 0
    for p, pid in todo:
        if pid is not None:
            # stats refresh in place. The caption is replaced only when its WORDS changed
            # (an edit), never for a whitespace/entity difference between sources, so the
            # embedding is recomputed only then.
            cur.execute("""update posts set likes = :l, comments = :m, views = :v,
                               published_at = nvl(published_at, :pa)
                            where post_id = :id""",
                        l=p["likes"], m=p["comments"], v=p["views"], pa=p["published_at"], id=pid)
            if pid in captions and not same_text(captions[pid], p["text"]):
                recaptioned += 1
                cur.execute("""update posts set caption = :c, title = nvl(title, :t),
                                   content_embedding = vector_embedding(MINILM using :e as data)
                                where post_id = :id""",
                            c=p["text"], t=p["title"], e=(p["title"] + ". " + p["text"])[:3000],
                            id=pid)
        else:
            cur.execute(
                """insert into posts (platform_id, kind, title, caption, url, published_at,
                       likes, comments, views, visibility, content_embedding)
                   values (:pl, :k, :t, :c, :u, :pa, :l, :m, :v, 'content',
                       vector_embedding(MINILM using :e as data))""",
                pl=p["platform"], k=p["kind"], t=p["title"], c=p["text"], u=p["url"],
                pa=p["published_at"], l=p["likes"], m=p["comments"], v=p["views"],
                e=(p["title"] + ". " + p["text"])[:3000])
    conn.commit()
    print(f"metricool: wrote {len(new)} new, refreshed {len(todo) - len(new)} "
          f"({recaptioned} with an edited caption)")


if __name__ == "__main__":
    main()
