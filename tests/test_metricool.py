"""Pure tests for the Metricool loader (scripts/metricool.py). No network, no DB.

Item shapes follow Metricool's published OpenAPI schemas (InstagramPost/Reel,
LinkedinPost, TikTokPost, TwitterPost, FacebookPost). The matching tests pin the rule
that protects transcripts: a post already in the brain must be FOUND, whatever URL
spelling the earlier loader used, so it's updated in place, never re-inserted.

  python tests/test_metricool.py
"""
import datetime
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "oracle" / "agent"))

import metricool as m  # noqa: E402

WHEN = {"dateTime": "2026-12-01T18:30:00", "timezone": "America/New_York"}


def test_instagram_reel():
    p = m.parse("/v2/analytics/reels/instagram",
                {"reelId": "1", "url": "https://www.instagram.com/reel/DAbc123/?igsh=x",
                 "content": "What is inference?\nA thread", "publishedAt": WHEN,
                 "likes": 900, "comments": 40, "views": 52000})
    assert p["kind"] == "reel" and p["url"] == "https://www.instagram.com/reel/DAbc123/"
    assert p["title"] == "What is inference?" and p["views"] == 52000
    assert p["published_at"] == datetime.datetime(2026, 12, 1, 18, 30)


def test_instagram_carousel_keeps_its_kind():
    # the brain already labels carousels 'carousel'; a plain image stays 'post'
    p = m.parse("/v2/analytics/posts/instagram",
                {"url": "https://www.instagram.com/p/DXyz/", "content": "40 terms",
                 "type": "FEED_CAROUSEL_ALBUM", "publishedAt": WHEN, "likes": "12"})
    assert p["kind"] == "carousel" and p["likes"] == 12 and p["views"] == 0
    q = m.parse("/v2/analytics/posts/instagram",
                {"url": "https://www.instagram.com/p/DAbc/", "content": "hi", "type": "FEED_IMAGE"})
    assert q["kind"] == "post"


def test_linkedin_tiktok_x_facebook_fields():
    li = m.parse("/v2/analytics/posts/linkedin",
                 {"url": "https://www.linkedin.com/feed/update/urn:li:activity:7400000000000000000",
                  "description": "Top Voice post", "created": WHEN, "type": "VIDEO",
                  "likes": 5, "comments": 2, "videoViews": 300})
    assert li["kind"] == "video" and li["views"] == 300
    tt = m.parse("/v2/analytics/posts/tiktok",
                 {"shareUrl": "https://www.tiktok.com/@h/video/7300000000000000001",
                  "videoDescription": "harness", "createTime": "2026-12-02T10:00:00Z",
                  "likeCount": 7, "commentCount": 1, "viewCount": 999})
    assert tt["kind"] == "video" and tt["views"] == 999
    assert tt["published_at"] == datetime.datetime(2026, 12, 2, 10, 0)
    x = m.parse("/v2/analytics/posts/twitter",
                {"url": "https://x.com/h/status/1860000000000000000", "text": "hi",
                 "createdAt": WHEN, "totalLikes": 3, "totalReplies": 1,
                 "totalImpressions": 400, "totalVideoViews": 0})
    assert x["kind"] == "post" and x["comments"] == 1 and x["views"] == 400
    fb = m.parse("/v2/analytics/reels/facebook",
                 {"link": "https://www.facebook.com/reel/123", "text": "a reel", "created": WHEN})
    assert fb["kind"] == "reel"


def test_threads_post_and_matching():
    p = m.parse("/v2/analytics/posts/threads",
                {"permalink": "https://www.threads.com/@h/post/DQabc_12?xmt=1", "text": "a thought",
                 "publishedDate": WHEN, "likes": 9, "replies": 2, "views": 700,
                 "mediaType": "TEXT_POST"})
    assert p["kind"] == "post" and p["comments"] == 2 and p["views"] == 700
    assert p["url"] == "https://www.threads.com/@h/post/DQabc_12"
    v = m.parse("/v2/analytics/posts/threads",
                {"permalink": "https://www.threads.com/@h/post/DQv", "text": "clip",
                 "mediaType": "VIDEO"})
    assert v["kind"] == "video"
    k = m.post_key
    assert (k("threads", "https://www.threads.net/@h/post/DQabc_12")
            == k("threads", "https://www.threads.com/@h/post/DQabc_12/"))


def test_items_without_url_or_text_are_dropped():
    assert m.parse("/v2/analytics/posts/instagram", {"content": "no url"}) is None
    assert m.parse("/v2/analytics/posts/instagram", {"url": "https://instagram.com/p/A/"}) is None
    assert m.parse("/v2/analytics/posts/instagram", "junk") is None
    assert m.parse("/v2/analytics/posts/unknown", {"url": "u", "content": "c"}) is None


def test_same_post_matches_across_url_spellings():
    k = m.post_key
    assert (k("instagram", "https://www.instagram.com/reel/DAbc123/")
            == k("instagram", "https://instagram.com/p/DAbc123?igsh=abc")
            == k("instagram", "https://www.instagram.com/somehandle/reel/DAbc123/"))
    assert (k("x", "https://x.com/h/status/1860000000000000000")
            == k("x", "https://twitter.com/h/status/1860000000000000000?s=20"))
    assert (k("linkedin", "https://www.linkedin.com/feed/update/urn:li:activity:7400000000000000000/")
            == k("linkedin", "https://www.linkedin.com/posts/linda_slug-activity-7400000000000000000-AbCd"))
    assert (k("tiktok", "https://www.tiktok.com/@h/video/7300000000000000001")
            == k("tiktok", "https://m.tiktok.com/v/7300000000000000001/video/7300000000000000001"))


def test_different_posts_never_collide():
    k = m.post_key
    assert k("instagram", "https://instagram.com/p/AAA/") != k("instagram", "https://instagram.com/p/AAB/")
    assert k("x", "https://x.com/h/status/1") != k("instagram", "https://x.com/h/status/1")


def test_unknown_url_shape_falls_back_to_normalised_url():
    k = m.post_key
    assert k("facebook", "https://www.Facebook.com/somepage/") == k("facebook", "http://facebook.com/somepage")


# ---- connector pulls (--from-export): same posts, different envelope ---------------------

def test_linkedin_markup_is_cleaned():
    raw = ("Let's walk with @[Ada Example](urn:li:person:AbCdEf0123) \\(Director at "
           "@[Acme DB](urn:li:organization:1234567)\\) {hashtag|\\#|DevConf}")
    assert m.clean_text("linkedin", raw) == "Let's walk with Ada Example (Director at Acme DB) #DevConf"
    assert m.clean_text("linkedin", "@[Big Cloud \\(BC\\)](urn:li:organization:7654321) rocks") \
        == "Big Cloud (BC) rocks"
    # other networks are left alone
    assert m.clean_text("instagram", "a \\(b\\)") == "a \\(b\\)"


def test_x_entities_are_unescaped():
    assert m.clean_text("x", "CPUs &amp; GPUs") == "CPUs & GPUs"


def test_same_text_ignores_layout_not_words():
    assert m.same_text("Batch inference \U0001f37f\n\nOnline: real time", "Batch inference \U0001f37f  Online: real time")
    assert m.same_text("Let\u2019s go", "Let's go") and m.same_text("a &amp; b", "a & b")
    assert not m.same_text("40 must-know terms", "50 must-know terms")
    assert m.same_text(None, "")


def test_compact_timestamp_and_float_counts():
    assert m._when("20261208234339") == datetime.datetime(2026, 12, 8, 23, 43, 39)
    assert m._int("515.0") == 515 and m._int(None) == 0 and m._int("x") == 0


def test_from_rows_instagram_reels():
    ep, items = m.from_rows(["IGRE02", "IGRE03", "IGRE06", "IGRE10", "IGRE07", "IGRE23"],
                            [["20261208234339", "What is an agent harness?",
                              "https://www.instagram.com/reel/DAbc123xyz/", "206", "16", "10881"]])
    p = m.parse(ep, items[0])
    assert ep == "/v2/analytics/reels/instagram" and p["kind"] == "reel"
    assert (p["likes"], p["comments"], p["views"]) == (206, 16, 10881)
    assert p["published_at"] == datetime.datetime(2026, 12, 8, 23, 43, 39)


def test_from_rows_x_builds_the_status_url():
    ep, items = m.from_rows(["TTTW02", "TTTW03", "TTTW04", "TTTW05", "TTTW08", "TTTW11"],
                            [["20261201203848", "Hello conference &amp; friends", "1900000000000000001",
                              "130.0", "14.0", "3618.0"]], x_handle="somehandle")
    p = m.parse(ep, items[0])
    assert p["url"] == "https://x.com/somehandle/status/1900000000000000001"
    assert p["text"] == "Hello conference & friends" and (p["likes"], p["comments"], p["views"]) == (130, 14, 3618)
    assert m.post_key("x", p["url"]) == m.post_key("x", "https://twitter.com/a/status/1900000000000000001")


def test_from_rows_threads_repost_without_text_is_dropped():
    ep, items = m.from_rows(["THPO02", "THPO03", "THPO06", "THPO07", "THPO09", "THPO10", "THPO08"],
                            [["20261205004827", "", "https://www.threads.com/@a/post/DAbc-123xyz",
                              "REPOST_FACADE", None, None, None]])
    assert m.parse(ep, items[0]) is None


def test_from_rows_linkedin_video_uses_video_views():
    ep, items = m.from_rows(["LIPO02", "LIPO04", "LIPO08", "LIPO19", "LIPO13", "LIPO10", "LIPO12", "LIPO16"],
                            [["20261207234600", "Batch inference \\(popcorn\\)",
                              "https://www.linkedin.com/feed/update/urn:li:ugcPost:7000000000000000001",
                              "VIDEO", "69", "4", "1979", "765"],
                             ["20261201203605", "Hello", "https://www.linkedin.com/feed/update/urn:li:share:7000000000000000002",
                              "IMAGE", "302", "19", "8476", None]])
    v, i = m.parse(ep, items[0]), m.parse(ep, items[1])
    assert v["kind"] == "video" and v["views"] == 765 and v["text"] == "Batch inference (popcorn)"
    assert i["kind"] == "post" and i["views"] == 8476


def test_from_rows_refuses_unknown_or_mixed_fields():
    for bad in (["IGPO02", "LIPO04"], ["ZZZZ01"], ["IGPO02", "IGPO99"]):
        try:
            m.from_rows(bad, [])
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass


def test_match_by_time_needs_exactly_one_candidate():
    t = datetime.datetime(2026, 10, 26, 12, 16, 2)
    times = [(11, t), (12, datetime.datetime(2026, 10, 27, 19, 57, 36)), (13, None)]
    assert m.match_by_time(datetime.datetime(2026, 10, 26, 12, 16, 1), times) == 11
    assert m.match_by_time(datetime.datetime(2026, 10, 26, 12, 30, 0), times) is None
    assert m.match_by_time(None, times) is None
    assert m.match_by_time(t, times + [(14, t)]) is None     # ambiguous: never guess


# ---- the no-token daily path: answers read back out of session transcripts ---------------

def _line(content, role="assistant"):
    import json
    return json.dumps({"message": {"role": role, "content": content}})


def test_blocks_from_transcript_pairs_calls_with_answers():
    import json
    rows = [["20261208234339", "caption \U0001f37f\nline two", "https://www.instagram.com/reel/DAbc/", "1", "2", "3"]]
    lines = [
        "not json",
        _line("plain text turn"),
        _line([{"type": "tool_use", "id": "a", "name": "mcp__x__getAnalyticsDataByMetrics",
                "input": {"metrics": ["IGRE02", "IGRE03", "IGRE06", "IGRE10", "IGRE07", "IGRE23"]}},
               {"type": "tool_use", "id": "b", "name": "mcp__x__getBrandSettings", "input": {}},
               {"type": "tool_use", "id": "c", "name": "mcp__x__getAnalyticsDataByMetrics",
                "input": {"metrics": ["TKPO02"]}}]),
        _line([{"type": "tool_result", "tool_use_id": "a",
                "content": [{"type": "text", "text": json.dumps({"rows": rows})}]},
               {"type": "tool_result", "tool_use_id": "b", "content": "{}"},
               {"type": "tool_result", "tool_use_id": "c", "content": "error: timeout"}], role="user"),
    ]
    blocks = m.blocks_from_transcript(lines)
    assert len(blocks) == 1 and blocks[0]["rows"] == rows          # text survives byte for byte
    assert blocks[0]["metrics"][0] == "IGRE02"


def test_latest_per_network_keeps_the_last_pull_only():
    a = {"metrics": ["IGRE02", "IGRE03"], "rows": [["old"]]}
    b = {"metrics": ["TKPO02"], "rows": [["tk"]]}
    c = {"metrics": ["IGRE02", "IGRE03"], "rows": [["new"]]}
    junk = {"metrics": ["ZZZZ01"], "rows": []}
    out = m.latest_per_network([a, b, junk, c])
    assert [x["rows"] for x in out] == [[["new"]], [["tk"]]]


def test_connector_switch_retires_the_scrapers():
    import sync
    assert sync.superseded("Instagram (Apify)", {"METRICOOL_VIA_CONNECTOR": "1"})
    assert sync.superseded("Threads", {"METRICOOL_TOKEN": "t"})
    assert not sync.superseded("Instagram (Apify)", {})
    assert not sync.superseded("YouTube", {"METRICOOL_VIA_CONNECTOR": "1"})


if __name__ == "__main__":
    tests = [v for kk, v in sorted(globals().items()) if kk.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
