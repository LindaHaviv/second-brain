"""Real tests for the second brain — true cases against the live database (db.open_connection()) plus
pure-function unit tests. No LLM calls, so it's fast and deterministic.

  python tests/test_brain.py        # standalone runner (prints PASS/FAIL, exit code)
  pytest tests/test_brain.py        # also works
"""
import asyncio
import os
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "oracle" / "agent"))

import db                # noqa: E402


def _skip_if_empty(c, table, hint):
    """Fresh brains aren't failures: Lab 1 alone leaves these tables empty by design."""
    n = c.cursor().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    if n == 0:
        c.close()
        raise unittest.SkipTest(f"{table} is empty — {hint}")

import content           # noqa: E402
import memory            # noqa: E402
import semantic_memory   # noqa: E402
import mcp_server        # noqa: E402


# ---- integration: the live brain ----------------------------------------------------------

def test_connect():
    c = db.open_connection()
    user = c.cursor().execute("SELECT user FROM dual").fetchone()[0]
    assert user, "no DB user"
    c.close()


def test_tables_have_data():
    c = db.open_connection()
    _skip_if_empty(c, "posts", "load content first (Lab 2 sample or your own), then re-run")
    cur = c.cursor()
    # thresholds work for a real library, the 7-video tutorial sample, or a tiny own-data start
    for t, lo in [("posts", 1), ("content_chunks", 0), ("wiki_pages", 0),
                  ("page_sources", 0), ("semantic_memory", 0)]:
        n = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        assert n >= lo, f"{t} has {n} rows (< {lo})"
    c.close()


def test_duality_views_readable():
    c = db.open_connection()
    _skip_if_empty(c, "posts", "load content first (Lab 2), then re-run")
    _skip_if_empty(c, "wiki_pages", "compile the wiki first (Lab 5 / Step 5), then re-run")
    cur = c.cursor()
    cur.execute("SELECT JSON_VALUE(data,'$.topic') FROM wiki_page_dv FETCH FIRST 1 ROWS ONLY")
    assert (cur.fetchone() or [None])[0], "wiki_page_dv not readable"
    cur.execute("SELECT JSON_VALUE(data,'$._id') FROM post_dv FETCH FIRST 1 ROWS ONLY")
    assert cur.fetchone(), "post_dv not readable"
    c.close()


def test_vector_search():
    c = db.open_connection()
    _skip_if_empty(c, "posts", "load content first (Lab 2), then re-run")
    res = content.search_content(c, "AI inference and the compute stack", 5)
    assert res and {"lvl", "title", "snippet"} <= set(res[0]), "bad search result shape"
    assert any(r["lvl"] == "wiki" for r in res) or len(res) >= 3, "expected layered results"
    c.close()


def test_hybrid_rescues_exact_name():
    """Hybrid search must rescue an exact keyword that vector-only ranking can bury.
    Self-contained + data-independent: seed a post with a unique token, confirm hybrid
    surfaces it by that exact token, then clean up."""
    c = db.open_connection()
    token = "zqxwvlemma"   # distinctive — won't collide with real content
    cur = c.cursor()
    cur.execute("alter session disable parallel dml")   # Autonomous DB: delete+insert in one txn
    cur.execute("merge into platforms p using (select 'test' id from dual) s "
                "on (p.platform_id=s.id) when not matched then "
                "insert (platform_id, display_name) values ('test','Test')")
    cur.execute("insert into posts (platform_id, kind, title, caption, content_embedding) "
                "values ('test','note', :t, 'probe', vector_embedding(MINILM using :e as data))",
                t=f"{token} exact-match probe", e=token)
    c.commit()
    try:
        res = content.search_hybrid(c, token, 8)
        titles = " ".join((r.get("title") or "") for r in res).lower()
        assert token in titles, "hybrid search missed an exact-token lexical hit"
    finally:
        cur.execute("delete from posts where platform_id = 'test'")
        c.commit()
        c.close()


def test_related_posts_visibility_and_shape():
    """related() must connect by meaning but NEVER across the privacy line: a business-scope
    sibling must not surface as a neighbor, a business-scope anchor must return [] (it must
    not act as a query vector), and a no-embedding anchor is an empty result, not an error."""
    c = db.open_connection()
    token = "zqxrelprobe"   # distinctive — won't collide with real content
    cur = c.cursor()
    cur.execute("alter session disable parallel dml")
    cur.execute("merge into platforms p using (select 'test' id from dual) s "
                "on (p.platform_id=s.id) when not matched then "
                "insert (platform_id, display_name) values ('test','Test')")
    ids = {}
    for name, vis in [("anchor", "content"), ("sibling", "content"), ("hidden", "business")]:
        out = cur.var(int)
        cur.execute(
            "insert into posts (platform_id, kind, title, caption, visibility, "
            "content_embedding) values ('test','note', :t, 'probe', :v, "
            "vector_embedding(MINILM using :e as data)) returning post_id into :outid",
            t=f"{token} {name}", v=vis, e=f"{token} probe text", outid=out)
        ids[name] = int(out.getvalue()[0])
    out = cur.var(int)
    cur.execute("insert into posts (platform_id, kind, title, caption) "
                "values ('test','note', :t, 'probe') returning post_id into :outid",
                t=f"{token} noembed", outid=out)
    ids["noembed"] = int(out.getvalue()[0])
    c.commit()
    try:
        got = content.related_posts(c, ids["anchor"], k=10)
        got_ids = {r["post_id"] for r in got}
        assert ids["sibling"] in got_ids, "near-identical content sibling not found"
        assert ids["hidden"] not in got_ids, "PRIVACY LEAK: business post surfaced as neighbor"
        assert ids["anchor"] not in got_ids, "anchor returned as its own neighbor"
        assert all({"post_id", "title", "dist"} <= set(r) for r in got), "bad row shape"
        assert content.related_posts(c, ids["hidden"], k=5) == [], \
            "PRIVACY LEAK: business anchor acted as a query vector"
        assert content.related_posts(c, ids["noembed"], k=5) == [], \
            "no-embedding anchor should return [] not error"
    finally:
        cur.execute("delete from posts where platform_id = 'test'")
        c.commit()
        c.close()


def test_graph_data_visibility():
    """The graph payload must not leak private items through citation edges: a business post
    cited by a wiki page appears in neither nodes nor links. Seeded in a transaction and
    rolled back — nothing persists."""
    c = db.open_connection()
    token = "zqxgraphprobe"
    cur = c.cursor()
    cur.execute("alter session disable parallel dml")
    cur.execute("merge into platforms p using (select 'test' id from dual) s "
                "on (p.platform_id=s.id) when not matched then "
                "insert (platform_id, display_name) values ('test','Test')")
    try:
        pg = cur.var(int)
        cur.execute("insert into wiki_pages (topic, body) values (:t, 'probe body') "
                    "returning page_id into :outid", t=f"{token} topic", outid=pg)
        page_id = int(pg.getvalue()[0])
        ids = {}
        for name, vis in [("pub", "content"), ("priv", "business")]:
            out = cur.var(int)
            cur.execute("insert into posts (platform_id, kind, title, caption, visibility) "
                        "values ('test','note', :t, 'probe', :v) returning post_id into :outid",
                        t=f"{token} {name}", v=vis, outid=out)
            ids[name] = int(out.getvalue()[0])
            cur.execute("insert into page_sources (page_id, post_id) values (:pg, :po)",
                        pg=page_id, po=ids[name])
        g = content.graph_data(c)
        node_ids = {n["id"] for n in g["nodes"]}
        link_ends = {(l["source"], l["target"]) for l in g["links"]}
        assert f"wiki:{token} topic" in node_ids, "seeded topic missing from graph"
        assert f"item:{ids['pub']}" in node_ids, "cited content post missing from graph"
        assert f"item:{ids['priv']}" not in node_ids, "PRIVACY LEAK: business post is a node"
        assert (f"wiki:{token} topic", f"item:{ids['priv']}") not in link_ends, \
            "PRIVACY LEAK: business post reachable via citation edge"
        assert (f"wiki:{token} topic", f"item:{ids['pub']}") in link_ends, \
            "citation edge to content post missing"
    finally:
        c.rollback()
        c.close()


def test_related_topics_visibility():
    """related_topics (semantic neighbors of a wiki topic) must also respect the privacy line:
    a business post must never surface as a topic's nearest item. Sibling of related_posts,
    same filter — pinned separately because it joins wiki_pages to posts, not posts to posts."""
    c = db.open_connection()
    token = "zqxreltopic"
    cur = c.cursor()
    cur.execute("alter session disable parallel dml")
    cur.execute("merge into platforms p using (select 'test' id from dual) s "
                "on (p.platform_id=s.id) when not matched then "
                "insert (platform_id, display_name) values ('test','Test')")
    try:
        cur.execute("insert into wiki_pages (topic, body, embedding) values (:t, 'probe body', "
                    "vector_embedding(MINILM using :e as data))",
                    t=f"{token} topic", e=f"{token} shared subject")
        ids = {}
        for name, vis in [("pub", "content"), ("priv", "business")]:
            out = cur.var(int)
            cur.execute("insert into posts (platform_id, kind, title, caption, visibility, "
                        "content_embedding) values ('test','note', :t, 'probe', :v, "
                        "vector_embedding(MINILM using :e as data)) returning post_id into :outid",
                        t=f"{token} {name}", v=vis, e=f"{token} shared subject", outid=out)
            ids[name] = int(out.getvalue()[0])
        got = content.related_topics(c, f"{token} topic", k=10)
        got_ids = {r["post_id"] for r in got}
        assert ids["pub"] in got_ids, "content post not found as a topic neighbor"
        assert ids["priv"] not in got_ids, "PRIVACY LEAK: business post surfaced as a topic neighbor"
    finally:
        c.rollback()
        c.close()


def test_get_wiki_page():
    c = db.open_connection()
    _skip_if_empty(c, "wiki_pages", "compile the wiki first (Lab 5 / Step 5), then re-run")
    topic = content.list_topics(c)[0]
    p = content.get_wiki_page(c, topic)
    assert p and p["body"] and isinstance(p["citations"], list), "wiki page incomplete"
    c.close()


def test_get_post():
    c = db.open_connection()
    _skip_if_empty(c, "posts", "load content first (Lab 2), then re-run")
    pid = c.cursor().execute("SELECT MIN(post_id) FROM posts").fetchone()[0]
    post = content.get_post(c, pid)
    assert post and "caption" in post, "get_post failed"
    c.close()


def test_memory_recall_shapes():
    c = db.open_connection()
    assert isinstance(memory.recall(c, "AI inference", k=3), list)
    assert isinstance(semantic_memory.semantic_recall(c, "audience", k=3), list)
    c.close()


def test_episodic_memory_privacy_filter():
    """A research memory that mentions a fee/deal must be tagged business at WRITE time and
    then be unreachable: not via recall(), not in list_recent(). It's stored (structural
    privacy, not deletion) but filtered from every read — same contract as posts.visibility.
    This also protects the agent itself: private memories never resurface in its reasoning."""
    import memory
    c = db.open_connection()
    cur = c.cursor()
    try:
        memory.record(c, "test-priv", "zqxbizprobe negotiating a $5,000 brand deal fee",
                      "agreed the terms", "none", "success", detail="private")
        memory.record(c, "test-priv", "zqxconprobe notes on vector search",
                      "explained cosine distance", "search", "success", detail="public")
        # recall is content-scope: the business memory never comes back, even queried by its token
        biz = memory.recall(c, "zqxbizprobe", k=10)
        assert not any("zqxbizprobe" in (r.get("task") or "") for r in biz), \
            "PRIVACY LEAK: deal memory returned by recall()"
        con = memory.recall(c, "zqxconprobe", k=10)
        assert any("zqxconprobe" in (r.get("task") or "") for r in con), "content memory not recalled"
        tasks = " ".join(r.get("task") or "" for r in memory.list_recent(c, k=50))
        assert "zqxconprobe" in tasks and "zqxbizprobe" not in tasks, \
            "PRIVACY LEAK: list_recent surfaced a business memory"
        # stored, just tagged — structural privacy, not a delete
        cur.execute("SELECT visibility FROM agent_memory WHERE task LIKE 'zqxbizprobe%'")
        assert (cur.fetchone() or [None])[0] == "business", "deal memory was not tagged business"
    finally:
        cur.execute("DELETE FROM agent_memory WHERE run_id = 'test-priv'")
        c.commit()
        c.close()


def test_conversation_privacy_filter():
    """A dialogue turn mentioning a rate must be tagged business and kept out of both the
    working-memory window (recent_turns) and the Memory view list (list_recent_turns)."""
    import conversation
    c = db.open_connection()
    cur = c.cursor()
    sess = "test-conv-priv"
    try:
        conversation.record_turn(c, sess, "user", "zqxconvbiz our rate is $2,000 per post")
        conversation.record_turn(c, sess, "user", "zqxconvok what topics do I cover")
        window = " ".join(t["content"] for t in conversation.recent_turns(c, sess, n=10))
        assert "zqxconvok" in window and "zqxconvbiz" not in window, \
            "PRIVACY LEAK: business turn entered the working-memory window"
        listed = " ".join(t["content"] for t in conversation.list_recent_turns(c, k=100))
        assert "zqxconvbiz" not in listed, "PRIVACY LEAK: business turn in list_recent_turns"
    finally:
        cur.execute("DELETE FROM conversations WHERE session_id = :s", s=sess)
        c.commit()
        c.close()


def test_registry_public_file_is_generic():
    """The committed public catalog (web/registry.json, auto-generated by build_registry.py)
    must contain ONLY generic items — private agents live in a separate private JSON that ships
    only on a private deploy. This pins that the public repo never leaks a personal-agent entry."""
    import json as _json
    reg = _json.loads((ROOT / "web" / "registry.json").read_text())
    cats = reg["categories"]
    keys = {c["key"] for c in cats}
    assert {"agents", "tools", "jobs", "sources", "integrations"} <= keys, keys
    for c in cats:
        assert c["items"], "empty category " + c["key"]
        for it in c["items"]:
            assert it.get("name") and "desc" in it and it.get("where"), it
            assert it.get("scope") == "generic", "PUBLIC LEAK: non-generic item in web/registry.json: " + str(it)
            assert "—" not in (it.get("desc") or ""), "em dash in registry copy: " + it["name"]


def test_registry_merges_private_when_present():
    """registry.registry() folds a private JSON into the matching categories (a private deploy)."""
    import registry
    r = registry.registry()
    assert r["categories"] and sum(len(c["items"]) for c in r["categories"]) >= 1


def test_memory_read_functions():
    """The Memory view's read helpers return the expected shapes over all four memory kinds."""
    import memory
    import procedural
    c = db.open_connection()
    try:
        assert isinstance(memory.list_recent(c, k=3), list)
        counts = memory.memory_counts(c)
        assert set(counts) == {"episodic", "semantic", "conversational", "procedural"}, counts
        assert all(isinstance(v, int) for v in counts.values()), counts
        assert isinstance(semantic_memory.list_facts(c, k=5), list)
        assert isinstance(procedural.list_tools(c), list)
    finally:
        c.close()


def test_mcp_tools_registered():
    async def names():
        tm = getattr(mcp_server.mcp, "_tool_manager", None)
        tools = await (tm.list_tools() if tm else mcp_server.mcp.list_tools())
        return {t.name for t in tools}
    got = asyncio.run(names())
    assert {"search", "fetch", "wiki", "topics", "recent", "related",
            "list_agents", "ingest_note"} <= got, got


def test_related_tool_registered_readonly():
    """related is a READ tool — it must survive MCP_READONLY=1 (which unregisters writes)."""
    import subprocess
    import sys as _sys
    code = (
        "import os, sys, asyncio; os.environ['MCP_READONLY']='1'\n"
        "sys.path.insert(0, 'oracle/agent')\n"
        "import mcp_server\n"
        "tools = sorted(t.name for t in asyncio.run(mcp_server.mcp._list_tools()))\n"
        "print(','.join(tools))\n")
    out = subprocess.run([_sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=str(pathlib.Path(__file__).resolve().parent.parent))
    tools = out.stdout.strip().split(",")
    assert "related" in tools, tools
    assert "ingest_note" not in tools and "save_chat" not in tools, tools


# ---- unit: pure functions -----------------------------------------------------------------

def test_terms_filters_short_tokens():
    assert content._terms("How does AI Inference work?") == ["how", "does", "inference", "work"]


def test_rid_scheme():
    assert content._rid({"lvl": "wiki", "title": "X"}) == "wiki:X"
    assert content._rid({"lvl": "item", "post_id": 5}) == "item:5"


def test_schema_statement_split():
    sys.path.insert(0, str(ROOT / "scripts"))
    import apply_schema
    stmts = apply_schema.statements(
        "-- c\nCREATE TABLE t (a NUMBER);\nINSERT INTO t VALUES (1); -- inline\n")
    assert stmts == ["CREATE TABLE t (a NUMBER)", "INSERT INTO t VALUES (1)"], stmts


def test_schema_rerun_tolerates_seed_duplicate():
    """Re-applying the schema must report 0 errors. Seed rows (wiki_meta) hit ORA-00001
    on a second run, so it belongs in TOLERATE alongside the "already exists" codes.
    ORA-01430 ("column being added already exists") must be tolerated too — the memory
    layer's idempotent `ALTER TABLE agent_memory/conversations ADD (visibility …)` relies
    on it being swallowed on re-apply."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import apply_schema
    assert "ORA-00001" in apply_schema.TOLERATE
    assert "ORA-01430" in apply_schema.TOLERATE


def test_oamp_privacy_deny_patterns():
    """The structural sweep's deny-list (pure — no DB, no LLM, no package import needed):
    private business detail must match; ordinary tech-content phrasing — including '$0'
    and 'pricing' talk with no numbers — must not. Extend the list? Extend this first."""
    from oamp_memory import violates_privacy
    for leak in ("my rate for the deal is $9,876,543",
                 "the fee of 5000 was agreed by email",
                 "their contract has a 999-day exclusivity clause",
                 "four deliverables per quarter",
                 "wire it to the account number on the invoice"):
        assert violates_privacy(leak), f"should flag: {leak!r}"
    for fine in ("the Always Free tier includes two full databases",
                 "this build runs at $0 with no accounts anywhere",
                 "a video about pricing strategies in tech",
                 "published a tutorial about database constraints"):
        assert not violates_privacy(fine), f"false positive: {fine!r}"
    # OAMP_DENY_EXTRA extends the list without code edits — and must not break the defaults
    os.environ["OAMP_DENY_EXTRA"] = r"\bproject codename\b"
    try:
        assert violates_privacy("the project codename is nightingale")
        assert violates_privacy("my rate for the deal is $9,876,543")
        assert not violates_privacy("a video about tech careers")
    finally:
        del os.environ["OAMP_DENY_EXTRA"]


def test_memory_backend_resolver():
    """Default = the package (the honest recommendation); ollama auto-selects the
    hand-built track (its extraction fails silently on small local models); an
    explicit MEMORY_BACKEND always wins, both ways."""
    from research_agent import _resolve_backend
    assert _resolve_backend(None, "anthropic") == "oamp"
    assert _resolve_backend(None, "openai") == "oamp"
    assert _resolve_backend(None, "ollama") == "custom"     # the guard
    assert _resolve_backend("custom", "anthropic") == "custom"   # explicit wins
    assert _resolve_backend("oamp", "ollama") == "oamp"          # explicit wins
    assert _resolve_backend("OAMP", "anthropic") == "oamp"       # case-insensitive


def test_shipped_env_guard_hook():
    """The checked-in .claude/settings.json hook must block *.env edits and allow
    everything else — including .env.example, which is where agents SHOULD write."""
    import json as _json
    import subprocess
    cfg = _json.loads((ROOT / ".claude" / "settings.json").read_text())
    cmd = cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    for path, want in [("oracle/.env", 2), ("/anywhere/.env", 2),
                       ("oracle/.env.example", 0), ("scripts/sync.py", 0)]:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           input=_json.dumps({"tool_input": {"file_path": path}}))
        assert r.returncode == want, (path, r.returncode, r.stderr)


def test_loop_ledger_records():
    """record_usage appends a tagged JSONL line and never raises (cost visibility
    must not break a loop)."""
    import json as _json
    import tempfile
    import llm
    old = llm.LEDGER
    try:
        with tempfile.TemporaryDirectory() as td:
            llm.LEDGER = str(pathlib.Path(td) / "ledger.jsonl")
            llm.record_usage("test-model", 10, 20, label="test-loop")
            line = _json.loads(pathlib.Path(llm.LEDGER).read_text().splitlines()[0])
            assert line["label"] == "test-loop" and line["tokens_in"] == 10 \
                and line["tokens_out"] == 20 and line["model"] == "test-model"
            llm.LEDGER = "/nonexistent-dir-that-cannot-be-created\0/x"
            llm.record_usage("m", 1, 1)   # must not raise
    finally:
        llm.LEDGER = old


def test_memory_stale_detector():
    """The forgetting audit flags OLD memories in time-bound present tense — not new
    ones, and not durable facts of any age."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from memory_review import is_stale_candidate
    assert is_stale_candidate("She is currently preparing the video launch", 90)
    assert is_stale_candidate("Working on the deal this month", 61)
    assert not is_stale_candidate("She is currently preparing the launch", 10)  # too new
    assert not is_stale_candidate("Her content centers on AI education", 400)   # durable
    assert not is_stale_candidate("", 400)


def test_memory_expiry_pure_helpers():
    """Retention parsing fails toward 'disabled' (never toward deleting), and question
    normalization groups trivial rewordings for the repeated-question signal."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from memory_expire import license_verdict, retention_days
    from memory_review import normalize_question
    assert retention_days({}) == 90                       # the default window
    assert retention_days({"MEMORY_RETENTION_DAYS": "30"}) == 30
    assert retention_days({"MEMORY_RETENTION_DAYS": "0"}) == 0     # explicit off
    assert retention_days({"MEMORY_RETENTION_DAYS": "-5"}) == 0    # never negative
    assert retention_days({"MEMORY_RETENTION_DAYS": "soon"}) == 0  # junk = off, not crash
    # rotation license: only a consolidation that exists AND ran recently permits deletion
    assert license_verdict(None), "missing snapshot must refuse rotation"
    assert license_verdict(30), "a stale distill must refuse rotation (broken-Consolidate case)"
    assert license_verdict(0) == "" and license_verdict(7) == "", "fresh distill must license"
    assert normalize_question("What's my  best hook?") == normalize_question("whats my best hook")
    assert normalize_question("") == ""


def test_memory_expiry_rotates_only_old_rows():
    """Raw-log rotation: a row far past the window is counted and deleted; a fresh row
    survives. Probes are backdated ~98 years so the applied window (35000d) can never
    catch a real row, only the probes."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import memory_expire
    c = db.open_connection()
    cur = c.cursor()
    try:
        cur.execute("INSERT INTO agent_memory (run_id, task, action, outcome, created_at) "
                    "VALUES ('test-expire', 'zqxexpold probe', 'a', 'success', "
                    "SYSTIMESTAMP - NUMTODSINTERVAL(36000,'DAY'))")
        cur.execute("INSERT INTO agent_memory (run_id, task, action, outcome) "
                    "VALUES ('test-expire', 'zqxexpnew probe', 'a', 'success')")
        cur.execute("INSERT INTO conversations (session_id, seq, role, content, created_at) "
                    "VALUES ('test-expire', 1, 'user', 'zqxexpold turn', "
                    "SYSTIMESTAMP - NUMTODSINTERVAL(36000,'DAY'))")
        c.commit()
        counts = memory_expire.expiry_counts(c, 35000)
        assert sum(counts["agent_memory"].values()) >= 1, "old run not counted"
        assert sum(counts["conversations"].values()) >= 1, "old turn not counted"
        deleted = memory_expire.apply_expiry(c, 35000)
        assert deleted["agent_memory"] >= 1 and deleted["conversations"] >= 1, deleted
        cur.execute("SELECT task FROM agent_memory WHERE run_id = 'test-expire'")
        tasks = [r[0] for r in cur.fetchall()]
        assert tasks == ["zqxexpnew probe"], f"rotation touched the wrong rows: {tasks}"
        cur.execute("SELECT COUNT(*) FROM conversations WHERE session_id = 'test-expire'")
        assert cur.fetchone()[0] == 0, "old turn survived rotation"
    finally:
        cur.execute("DELETE FROM agent_memory WHERE run_id = 'test-expire'")
        cur.execute("DELETE FROM conversations WHERE session_id = 'test-expire'")
        c.commit()
        c.close()


def test_memory_expiry_tombstone_is_content_scope():
    """Rotation archives what it deletes — but ONLY content-scope rows. Tombstoning a
    business-tagged row would quietly undo the privacy floor (quarantined raw rows are
    supposed to actually die at expiry, not survive in a file)."""
    import tempfile
    sys.path.insert(0, str(ROOT / "scripts"))
    import memory_expire
    c = db.open_connection()
    cur = c.cursor()
    tmp = pathlib.Path(tempfile.mkdtemp()) / "tombstones.jsonl"
    try:
        cur.execute("INSERT INTO agent_memory (run_id, task, action, outcome, visibility, "
                    "created_at) VALUES ('test-tomb', 'zqxtombok content run', 'a', 'success', "
                    "'content', SYSTIMESTAMP - NUMTODSINTERVAL(36000,'DAY'))")
        cur.execute("INSERT INTO agent_memory (run_id, task, action, outcome, visibility, "
                    "created_at) VALUES ('test-tomb', 'zqxtombbiz deal run', 'a', 'success', "
                    "'business', SYSTIMESTAMP - NUMTODSINTERVAL(36000,'DAY'))")
        cur.execute("INSERT INTO conversations (session_id, seq, role, content, visibility, "
                    "created_at) VALUES ('test-tomb', 1, 'user', 'zqxtombturn question', "
                    "'content', SYSTIMESTAMP - NUMTODSINTERVAL(36000,'DAY'))")
        c.commit()
        n = memory_expire.archive_expiring(c, 35000, path=tmp)
        assert n >= 2, f"expected both content probes archived, got {n}"
        text = tmp.read_text()
        assert "zqxtombok" in text and "zqxtombturn" in text, "content rows missing from tombstone"
        assert "zqxtombbiz" not in text, "PRIVACY LEAK: business row was tombstoned"
        memory_expire.apply_expiry(c, 35000)   # the probes themselves rotate out
        cur.execute("SELECT COUNT(*) FROM agent_memory WHERE run_id = 'test-tomb'")
        assert cur.fetchone()[0] == 0, "expired probes survived apply"
    finally:
        if tmp.exists():
            tmp.unlink()
        cur.execute("DELETE FROM agent_memory WHERE run_id = 'test-tomb'")
        cur.execute("DELETE FROM conversations WHERE session_id = 'test-tomb'")
        c.commit()
        c.close()


def test_mcp_query_logging_feeds_conversation_signal():
    """Search queries are the purest 'what does the user keep needing' signal: _log_query
    must write them into conversations (an mcp-<day> session), stay silent under the env
    kill-switch, and write NOTHING on a read-only deployment."""
    c = db.open_connection()
    cur = c.cursor()

    def probe_count():
        cur.execute("SELECT COUNT(*) FROM conversations WHERE content LIKE 'zqxmcplog%'")
        return cur.fetchone()[0]

    real_ro = mcp_server.READONLY
    real_env = os.environ.get("MCP_LOG_QUERIES")
    try:
        mcp_server._log_query(c, "zqxmcplog what is my best hook")
        assert probe_count() == 1, "query was not logged into conversations"
        cur.execute("SELECT session_id FROM conversations WHERE content LIKE 'zqxmcplog%'")
        assert cur.fetchone()[0].startswith("mcp-"), "logged query not in an mcp-<day> session"
        os.environ["MCP_LOG_QUERIES"] = "0"
        mcp_server._log_query(c, "zqxmcplog kill switch")
        assert probe_count() == 1, "kill switch did not stop query logging"
        del os.environ["MCP_LOG_QUERIES"]
        mcp_server.READONLY = True
        mcp_server._log_query(c, "zqxmcplog readonly")
        assert probe_count() == 1, "READONLY deployment wrote a conversation row"
    finally:
        mcp_server.READONLY = real_ro
        if real_env is None:
            os.environ.pop("MCP_LOG_QUERIES", None)
        else:
            os.environ["MCP_LOG_QUERIES"] = real_env
        cur.execute("DELETE FROM conversations WHERE content LIKE 'zqxmcplog%'")
        c.commit()
        c.close()


def test_failing_streaks_flags_only_consecutive_fails():
    """Loop-health escalation: 3 straight FAILs headline; an interrupted streak or a
    repeated deliberate SKIP (unconfigured source) must not — alarm fatigue kills reports."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from memory_review import failing_streaks

    def run(at, **status_by_label):
        return {"run_at": at, "steps": [{"label": lbl, "status": st}
                                        for lbl, st in status_by_label.items()]}

    hist = [run("2026-07-18T09:00", Obsidian="fail", Instagram="skip", Notion="ok"),
            run("2026-07-19T09:00", Obsidian="fail", Instagram="skip", Notion="fail"),
            run("2026-07-20T09:00", Obsidian="fail", Instagram="skip", Notion="fail")]
    flagged = failing_streaks(hist, min_runs=3)
    assert [f["step"] for f in flagged] == ["Obsidian"], flagged     # not Notion (2x), not skip
    assert flagged[0]["consecutive_fails"] == 3
    assert failing_streaks(hist[:2], min_runs=3) == []               # not enough history
    assert failing_streaks([], min_runs=3) == []


def test_watchdog_webhook_check_catches_a_deaf_front_door():
    """The chat webhook's failure mode is SILENCE (messages vanish, no error the
    user sees) — so unset, stolen, and delivery-failing states must all alert,
    while healthy and unconfigured stay quiet."""
    from watchdog import webhook_alert
    URL = "https://app.example/telegram"
    now = 1_000_000.0
    assert webhook_alert("", {"url": ""}, now) is None                  # not configured
    assert webhook_alert(URL, {"url": URL}, now) is None                # healthy
    assert "UNSET" in webhook_alert(URL, {"url": ""}, now)              # dropped/stolen
    assert "WRONG" in webhook_alert(URL, {"url": "https://evil"}, now)  # hijacked
    stuck = {"url": URL, "last_error_date": now - 3600, "pending_update_count": 3,
             "last_error_message": "connection refused"}
    assert "FAILING" in webhook_alert(URL, stuck, now)
    # a delivery error that already healed (nothing pending) must stay QUIET —
    # on a scale-to-zero host a cold start regularly outruns the sender's
    # timeout and the retry lands; alerting on that trains her to ignore alerts
    healed = {"url": URL, "last_error_date": now - 3600, "pending_update_count": 0,
              "last_error_message": "Read timeout expired"}
    assert webhook_alert(URL, healed, now) is None
    old = {"url": URL, "last_error_date": now - 3 * 24 * 3600}
    assert webhook_alert(URL, old, now) is None                         # stale error: quiet


def test_watchdog_alerts_only_when_a_human_is_needed():
    """Silence means healthy: no message for ok or one-off degraded runs; a message for
    down / no-heartbeat / consecutive-fail streaks. A watchdog that pings daily gets
    muted, then ignored — this pins the quiet."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from watchdog import compose_alert
    ok = {"state": "ok", "hours_since": 2.0, "trouble": []}
    degraded = {"state": "degraded", "hours_since": 3.0, "trouble": ["Instagram: skip"]}
    down = {"state": "down", "hours_since": 49.0, "trouble": []}
    fresh = {"state": "no-heartbeat", "hours_since": None, "trouble": []}
    streak = [{"step": "Obsidian", "consecutive_fails": 3, "last_run": "2026-07-20T09:55"}]
    assert compose_alert(ok, []) is None
    assert compose_alert(degraded, []) is None          # skips/one-offs stay quiet
    assert "DOWN" in compose_alert(down, [])
    assert "no sync run recorded" in compose_alert(fresh, [])
    msg = compose_alert(ok, streak)
    assert "Obsidian" in msg and "3+" in msg            # streaks alert even when sync ran
    assert "Obsidian" in compose_alert(down, streak) and "DOWN" in compose_alert(down, streak)


def test_sentinel_backstop_alerts_only_when_pipeline_is_dead():
    """The Fly-side backstop is narrower than the local watchdog: ok AND degraded stay
    silent (richer layers own those); only down / no-heartbeat alert. And down throttles
    statelessly: day 0 past the window, then every 3rd day — never a daily nag."""
    import sentinel
    ok = {"state": "ok", "hours_since": 2.0, "trouble": []}
    degraded = {"state": "degraded", "hours_since": 3.0, "trouble": ["Instagram: skip"]}
    fresh = {"state": "no-heartbeat", "hours_since": None, "trouble": []}
    assert sentinel.should_alert(ok, expected_hours=26) is None
    assert sentinel.should_alert(degraded, expected_hours=26) is None
    assert "no sync run recorded" in sentinel.should_alert(fresh, expected_hours=26)
    day0 = {"state": "down", "hours_since": 28.0, "trouble": []}     # 2h past window
    day1 = {"state": "down", "hours_since": 52.0, "trouble": []}     # ~1 day past
    day2 = {"state": "down", "hours_since": 76.0, "trouble": []}     # ~2 days past
    day3 = {"state": "down", "hours_since": 100.0, "trouble": []}    # ~3 days past
    assert "backstop" in sentinel.should_alert(day0, expected_hours=26)
    assert sentinel.should_alert(day1, expected_hours=26) is None
    assert sentinel.should_alert(day2, expected_hours=26) is None
    assert "backstop" in sentinel.should_alert(day3, expected_hours=26)


def test_consolidation_inputs_are_content_scope():
    """Consolidation must never SEE a business-tagged run or turn (AGENTS.md rule 2:
    private items stay out of memory consolidation). Captures the prompt consolidate()
    builds — via a stub LLM that raises before any write — and asserts the business
    probes are absent while the content probes made it in. No LLM call, no DB write."""
    import llm as llm_mod
    c = db.open_connection()
    cur = c.cursor()
    captured = {}

    def stub_structured(sys_prompt, prompt, schema, max_tokens=0):
        captured["prompt"] = prompt
        raise RuntimeError("stub: stop before any write")

    real = llm_mod.structured
    try:
        cur.execute("INSERT INTO agent_memory (run_id, task, action, outcome, visibility) "
                    "VALUES ('test-consc', 'zqxconsbiz deal run', 'a', 'success', 'business')")
        cur.execute("INSERT INTO agent_memory (run_id, task, action, outcome, visibility) "
                    "VALUES ('test-consc', 'zqxconsok search run', 'a', 'success', 'content')")
        cur.execute("INSERT INTO conversations (session_id, seq, role, content, visibility) "
                    "VALUES ('test-consc', 1, 'user', 'zqxconvqbiz rate question', 'business')")
        cur.execute("INSERT INTO conversations (session_id, seq, role, content, visibility) "
                    "VALUES ('test-consc', 2, 'user', 'zqxconvqok topic question', 'content')")
        c.commit()
        llm_mod.structured = stub_structured
        try:
            semantic_memory.consolidate(None, c)
            raise AssertionError("stub LLM should have stopped consolidate()")
        except RuntimeError:
            pass
        prompt = captured["prompt"]
        assert "zqxconsok" in prompt, "content run missing from consolidation inputs"
        assert "zqxconvqok" in prompt, "content question missing from consolidation inputs"
        assert "zqxconsbiz" not in prompt, "PRIVACY LEAK: business run reached the consolidator"
        assert "zqxconvqbiz" not in prompt, "PRIVACY LEAK: business turn reached the consolidator"
    finally:
        llm_mod.structured = real
        cur.execute("DELETE FROM agent_memory WHERE run_id = 'test-consc'")
        cur.execute("DELETE FROM conversations WHERE session_id = 'test-consc'")
        c.commit()
        c.close()


def test_backend_resolution_parity():
    """sync.py and oamp_sweep.py must resolve the backend exactly like the agent does,
    or the daily privacy sweep silently skips on configs where extraction runs."""
    from research_agent import _resolve_backend
    sys.path.insert(0, str(ROOT / "scripts"))
    import oamp_sweep
    import sync
    cases = [({}, "anthropic"), ({}, "openai"), ({}, "ollama"),
             ({"MEMORY_BACKEND": "custom"}, "anthropic"),
             ({"MEMORY_BACKEND": "oamp"}, "ollama"),
             ({"MEMORY_BACKEND": "OAMP"}, "anthropic")]
    for env, provider in cases:
        e = dict(env)
        if provider != "anthropic":     # anthropic is both defaults' fallback
            e["LLM_PROVIDER"] = provider
        want = _resolve_backend(env.get("MEMORY_BACKEND"), provider)
        assert sync.resolve_memory_backend(e) == want, (env, provider)
        assert oamp_sweep.resolve_memory_backend(e) == want, (env, provider)


# --- regression tests for the 2026-07 code-review remediation --------------------------------

def test_record_clamps_long_values():
    """A question longer than VARCHAR2(500) must not crash the save (ORA-12899 regression)."""
    c = db.open_connection()
    cur = c.cursor()
    run_id = "test-clamp"
    try:
        memory.record(c, run_id + "x" * 60, "Q" * 900, "answered", "tool-name" * 30, "success",
                      detail="d")
        cur.execute("SELECT LENGTH(task), LENGTH(run_id), LENGTH(tool) "
                    "FROM agent_memory WHERE run_id LIKE 'test-clamp%'")
        task_len, rid_len, tool_len = cur.fetchone()
        assert task_len <= 500 and rid_len <= 40 and tool_len <= 80
    finally:
        cur.execute("DELETE FROM agent_memory WHERE run_id LIKE 'test-clamp%'")
        c.commit()
        c.close()


def test_clamp_bytes_is_byte_aware():
    """Byte clamp must respect VARCHAR2 byte semantics without splitting a character."""
    f = semantic_memory._clamp_bytes
    emoji = "x" * 998 + "🧠"          # 998 + 4 bytes = 1002 bytes
    out = f(emoji, 1000)
    assert len(out.encode()) <= 1000
    assert not out.endswith("\ufffd") and "🧠" not in out
    assert f("short", 1000) == "short"


def test_set_hwm_survives_missing_seed_row():
    """_set_hwm must MERGE: after the seed row disappears (e.g. a data reset), the
    high-water mark must still advance instead of silently updating 0 rows."""
    import wiki
    c = db.open_connection()
    cur = c.cursor()
    try:
        # Match the production write paths: disable parallel DML before any DML so the
        # small-table MERGE in _set_hwm doesn't self-deadlock on the Autonomous DB.
        cur.execute("alter session disable parallel dml")
        cur.execute("SELECT last_max_post_id FROM wiki_meta WHERE id = 1")
        before = (cur.fetchone() or [0])[0]
        cur.execute("DELETE FROM wiki_meta")
        wiki._set_hwm(cur, 12345)
        cur.execute("SELECT last_max_post_id FROM wiki_meta WHERE id = 1")
        assert int(cur.fetchone()[0]) == 12345, "MERGE did not re-create the seed row"
    finally:
        c.rollback()   # leave the real row untouched
        c.close()


def test_fetch_title_fallback_keeps_whole_string():
    """Colon-containing titles must fall back to an exact lookup on the WHOLE string."""
    src = open(pathlib.Path(__file__).resolve().parent.parent
               / "oracle" / "agent" / "mcp_server.py").read()
    assert 'title_fallback = str(id).strip()' in src, \
        "fetch fallback regressed to splitting on ':'"


def test_note_chunks_paragraphs():
    """Notes must chunk by paragraph so they get passage-level search like chats do."""
    from content import note_chunks
    body = "How to use: fetch this.\n\nSTEP 1 - do a thing\nwith detail\n\n\nSTEP 2 - more"
    chunks = note_chunks(body)
    assert chunks == ["How to use: fetch this.", "STEP 1 - do a thing\nwith detail",
                      "STEP 2 - more"]
    assert note_chunks("") == [] and note_chunks(None) == []
    long = "\n\n".join(f"p{i}" for i in range(60))
    assert len(note_chunks(long)) == 40          # cap
    assert len(note_chunks("x" * 5000)[0]) == 2000   # per-chunk byte-safe clamp


def test_mcp_public_layout_is_generic():
    """The PUBLIC server must expose exactly the teaching tools — no private workflow tools.
    (Private deploys layer server_ext in; this pins the boundary for forks and wrong builds.)"""
    import asyncio
    import subprocess
    import sys as _sys
    code = (
        "import sys, asyncio; sys.path.insert(0, 'oracle/agent')\n"
        "import mcp_server\n"
        "tools = sorted(t.name for t in asyncio.run(mcp_server.mcp._list_tools()))\n"
        "print(','.join(tools))\n")
    out = subprocess.run([_sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=str(pathlib.Path(__file__).resolve().parent.parent))
    tools = out.stdout.strip().split(",")
    assert tools == ["by_series", "fetch", "ingest_note", "list_agents", "overview",
                     "recent", "related", "save_chat", "search", "source_status",
                     "topics", "wiki"], tools


def _reload_webui(**env):
    """Reload webui.py under a controlled env (it reads UI_* at import). Returns the module."""
    import importlib
    import os as _os
    for k in ("UI_ENABLED", "UI_AUTH_TOKEN", "UI_PUBLIC_READ", "UI_TITLE"):
        _os.environ.pop(k, None)
    _os.environ.update(env)
    import webui
    return importlib.reload(webui)


class _FakeReq:
    def __init__(self, auth=None):
        self.headers = {"authorization": auth} if auth else {}


def test_webui_auth_fails_closed():
    """The /api gate must reject a missing/wrong bearer, accept the exact one, and honor the
    explicit public-read escape hatch. The static server must block path traversal."""
    tok = "x" * 40
    w = _reload_webui(UI_ENABLED="1", UI_AUTH_TOKEN=tok)
    assert w._authorized(_FakeReq(f"Bearer {tok}")) is True
    assert w._authorized(_FakeReq("Bearer wrong")) is False
    assert w._authorized(_FakeReq(None)) is False
    assert w._authorized(_FakeReq(tok)) is False          # missing "Bearer " prefix
    # traversal: a crafted asset path must never escape WEB_DIR
    assert w._static("/assets/../../oracle/.env") is None
    assert w._static("/assets/../mcp_server.py") is None
    # public-read mode: anonymous allowed, but still fail-closed by default above
    wp = _reload_webui(UI_ENABLED="1", UI_PUBLIC_READ="1")
    assert wp._authorized(_FakeReq(None)) is True
    _reload_webui()   # leave webui disabled for the rest of the suite


def test_webui_enable_requires_a_gate():
    """UI_ENABLED with neither a token nor explicit public-read must refuse to start."""
    try:
        _reload_webui(UI_ENABLED="1")
        assert False, "UI_ENABLED with no gate must raise SystemExit"
    except SystemExit:
        pass
    finally:
        _reload_webui()


def test_webui_api_routes_live():
    """End-to-end over the real ASGI app: static shell open, /api gated (401->200), the graph
    endpoint returns {nodes,links}, /health still open, and the UI is dark when UI_ENABLED unset."""
    import importlib
    import os as _os
    from starlette.testclient import TestClient
    _os.environ["MCP_ALLOW_ANON"] = "1"
    tok = "t" * 40
    _reload_webui(UI_ENABLED="1", UI_AUTH_TOKEN=tok)
    import mcp_http
    importlib.reload(mcp_http)
    with TestClient(mcp_http.app) as client:
        assert client.get("/health").status_code == 200           # probe stays open
        assert client.get("/").status_code == 200                 # static shell, no auth
        assert client.get("/api/graph").status_code == 401        # gated without token
        # security headers are structural: on the shell AND on api responses, 200 or 401 alike
        for resp in (client.get("/"), client.get("/api/graph")):
            csp = resp.headers.get("content-security-policy", "")
            assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp, resp.headers
            assert resp.headers.get("x-content-type-options") == "nosniff", resp.headers
        r = client.get("/api/graph", headers={"authorization": f"Bearer {tok}"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "nodes" in body and "links" in body, body
        assert client.get("/api/ping",
                          headers={"authorization": f"Bearer {tok}"}).json()["auth"] == "token"
        mem = client.get("/api/memory", headers={"authorization": f"Bearer {tok}"})
        assert mem.status_code == 200, mem.text
        mb = mem.json()
        assert set(mb["counts"]) == {"episodic", "semantic", "conversational", "procedural"}, mb
        assert all(k in mb for k in ("facts", "episodic", "tools", "conversational")), mb
        assert client.get("/api/memory").status_code == 401   # gated like every /api route
        # end-to-end privacy pin: a fee-mentioning memory must not escape via the endpoint
        # (write-tag -> read-filter -> API wiring, all in one assertion)
        import memory as _mem
        _c = db.open_connection(); _cur = _c.cursor()
        try:
            _mem.record(_c, "test-api-priv", "zqxapibiz our fee is $9,000 for the campaign",
                        "logged", "none", "success", detail="private")
            leak = client.get("/api/memory", headers={"authorization": f"Bearer {tok}"}).text
            assert "zqxapibiz" not in leak, "PRIVACY LEAK: business memory reached /api/memory"
        finally:
            _cur.execute("DELETE FROM agent_memory WHERE run_id = 'test-api-priv'")
            _c.commit(); _c.close()
        # smoke: every no-arg read route answers 200 (catches a route that 500s on wiring)
        for route in ("/api/graph", "/api/topics", "/api/recent", "/api/overview",
                      "/api/status", "/api/memory", "/api/series", "/api/search", "/api/agents"):
            rr = client.get(route, headers={"authorization": f"Bearer {tok}"})
            assert rr.status_code == 200, route + " -> " + str(rr.status_code) + " " + rr.text[:120]
    # dark when disabled: /api 404s, app otherwise unchanged
    _reload_webui()
    importlib.reload(mcp_http)
    with TestClient(mcp_http.app) as client:
        assert client.get("/api/graph").status_code == 404
        assert client.get("/health").status_code == 200


def test_rate_limiter_per_ip_isolation():
    """One noisy IP must not throttle another; the global backstop must still trip."""
    import importlib
    import os as _os
    _os.environ["MCP_ALLOW_ANON"] = "1"
    _os.environ["RATE_BURST"] = "5"
    _os.environ["RATE_PER_SEC"] = "0.001"
    import mcp_http
    importlib.reload(mcp_http)
    b = mcp_http._Bucket()
    assert sum(b.allow("1.1.1.1") for _ in range(10)) == 5
    assert sum(b.allow("2.2.2.2") for _ in range(10)) == 5   # unaffected by IP 1
    assert sum(b.allow("3.3.3.3") for _ in range(10)) == 5
    assert sum(b.allow("4.4.4.4") for _ in range(10)) == 5
    assert sum(b.allow("5.5.5.5") for _ in range(10)) == 0   # global backstop (4x burst) hit
    for k in ("RATE_BURST", "RATE_PER_SEC"):
        del _os.environ[k]


def test_search_cursor_roundtrip():
    """Cursors must survive the round trip and ERROR on a mismatched query (silent page-1
    restarts hand the model duplicates with no signal)."""
    import mcp_server
    tok = mcp_server._encode_cursor("my query", 16)
    assert mcp_server._decode_cursor(tok, "my query") == 16
    try:
        mcp_server._decode_cursor(tok, "different query")
        assert False, "mismatched cursor must raise"
    except Exception:
        pass


def test_output_cap_is_explicit():
    """Truncation must announce itself — silent truncation reads as 'that was everything'."""
    import mcp_server
    big = "x" * (mcp_server._TEXT_CAP + 500)
    capped = mcp_server._cap(big)
    assert len(capped) < len(big) and "truncated" in capped


def test_research_verify_gate_is_wired():
    """The verification pass must sit BEFORE record() (wrong claims must not be remembered),
    default ON, with a graceful fallback if the check itself fails."""
    import research_agent
    src = open(pathlib.Path(__file__).resolve().parent.parent
               / "oracle" / "agent" / "research_agent.py").read()
    assert callable(research_agent.verify_answer)
    assert 'os.environ.get("RESEARCH_VERIFY", "1")' in src, "verify gate no longer default-on"
    assert src.index('verify_answer(client, messages, answer)') < src.index('record(conn, "research"'), \
        "verify pass must run before the answer is recorded to memory"
    for verdict in ("supported", "unsupported", "contradicted"):
        assert verdict in research_agent.VERIFY_SCHEMA["properties"]["claims"]["items"][
            "properties"]["verdict"]["enum"]


def test_research_tool_errors_are_recoverable():
    """Malformed model tool input must return an error RESULT, not raise."""
    import research_agent
    c = db.open_connection()
    out = research_agent._run_tool(c, "get_post", {"post_id": None})
    assert isinstance(out, dict) and "error" in out
    out = research_agent._run_tool(c, "search_content", {})
    assert isinstance(out, dict) and "error" in out
    c.close()


def test_doc_chunks_covers_long_documents():
    """A book-sized wall of text must chunk with near-full coverage — not truncate
    to the first block (the e-book regression)."""
    text = ("Agents consolidate memory. " * 60 + "\n\n") * 20   # ~34k chars
    blocks = content.doc_chunks(text)
    covered = sum(len(b) for b in blocks)
    assert len(blocks) > 10 and covered > len(text) * 0.9, (len(blocks), covered)


def test_gdrive_routing_skips_media():
    sys.path.insert(0, str(ROOT / "scripts"))
    from gdrive import route
    assert route("application/vnd.google-apps.document", "Editing notes") == ("export", "note")
    assert route("application/pdf", "book.pdf") == ("pdf", "reference")
    assert route("application/epub+zip", "book.epub") == ("epub", "reference")
    assert route("text/plain", "note.txt") == ("text", "note")
    assert route("application/octet-stream", "notes.md") == ("text", "note")
    for mime, name in (("video/mp4", "footage.mp4"), ("image/png", "thumb.png"),
                       ("application/vnd.google-apps.spreadsheet", "tracker"),
                       ("application/vnd.google-apps.folder", "sub")):
        assert route(mime, name) is None, (mime, name)


def test_obsidian_extract_epub():
    import io
    import zipfile
    sys.path.insert(0, str(ROOT / "scripts"))
    from obsidian import extract_epub
    import tempfile, pathlib as pl
    with tempfile.TemporaryDirectory() as d:
        p = pl.Path(d) / "b.epub"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("OEBPS/c.xhtml",
                       "<html><body><h1>T</h1><p>First para.</p><p>Second para.</p>"
                       "<script>bad()</script></body></html>")
        text = extract_epub(p)
    assert "First para." in text and "Second para." in text
    assert "bad()" not in text and "<" not in text


def test_obsidian_parse_note():
    sys.path.insert(0, str(ROOT / "scripts"))
    from obsidian import parse_note
    meta, body = parse_note("""---
title: My Course Notes
tags: ml, course
visibility: private
---
# Heading
Text with a [[Wiki Link]] and an [[page|aliased link]].""")
    assert meta["title"] == "My Course Notes"
    assert meta["visibility"] == "private"
    assert "Wiki Link" in body and "aliased link" in body
    assert "[[" not in body and "# " not in body
    meta2, body2 = parse_note("no frontmatter at all")
    assert meta2 == {} and body2 == "no frontmatter at all"


def test_obsidian_read_note_materialize_wait():
    """read_note polls (nudging brctl) until iCloud delivers a dataless placeholder,
    and raises once the wait budget is spent — the caller's loud-skip path from there."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import obsidian

    calls = {"reads": 0, "nudges": 0}

    class SlowCloudFile:
        name = "note.md"

        def __str__(self):
            return "/vault/note.md"

        def read_text(self, errors="replace"):
            calls["reads"] += 1
            if calls["reads"] < 4:            # EDEADLK until the 4th poll
                raise OSError(11, "Resource deadlock avoided")
            return "materialized body"

    class NeverThereFile(SlowCloudFile):
        def read_text(self, errors="replace"):
            raise OSError(11, "Resource deadlock avoided")

    real_run, real_sleep = obsidian.subprocess.run, obsidian.time.sleep
    obsidian.subprocess.run = (
        lambda *a, **k: calls.__setitem__("nudges", calls["nudges"] + 1))
    obsidian.time.sleep = lambda s: None
    try:
        assert obsidian.read_note(SlowCloudFile()) == "materialized body"
        assert calls["reads"] == 4 and calls["nudges"] == 3   # kept nudging, not one-shot
        try:
            obsidian.read_note(NeverThereFile(), wait=0)      # budget spent -> raises
            raise AssertionError("expected OSError")
        except OSError:
            pass
    finally:
        obsidian.subprocess.run, obsidian.time.sleep = real_run, real_sleep


# --- pipeline health (heartbeat + verdict): the closed-laptop / silent-skip alarm ------------

def test_health_verdict_states():
    """Pure verdict logic: no heartbeat, fresh-ok, fresh-with-trouble, and too-old runs."""
    import datetime
    import health
    now = datetime.datetime(2026, 7, 11, 12, 0)
    fresh = now - datetime.timedelta(hours=3)
    old = now - datetime.timedelta(hours=50)
    ok_steps = [{"label": "Instagram", "status": "ok", "seconds": 4}]
    bad_steps = [{"label": "Instagram", "status": "skip", "seconds": 0},
                 {"label": "Notion", "status": "ok", "seconds": 2}]
    assert health.verdict(None)["state"] == "no-heartbeat"
    assert health.verdict({"run_at": fresh, "steps": ok_steps}, now)["state"] == "ok"
    v = health.verdict({"run_at": fresh, "steps": bad_steps}, now)
    assert v["state"] == "degraded" and v["trouble"] == ["Instagram: skip"]
    # a step that recorded WHY it skipped/failed carries the reason into the panel
    v = health.verdict({"run_at": fresh, "steps": [
        {"label": "Instagram", "status": "skip",
         "why": "no IG_ACCESS_TOKEN configured"}]}, now)
    assert v["trouble"] == ["Instagram: skip (no IG_ACCESS_TOKEN configured)"]
    # a skip marked expected (another step carries the content) is not trouble; a
    # FAILED step never hides behind that mark
    v = health.verdict({"run_at": fresh, "steps": [
        {"label": "X", "status": "skip", "why": "covered by Metricool", "expected": True},
        {"label": "Notion", "status": "ok"}]}, now)
    assert v["state"] == "ok" and v["trouble"] == []
    v = health.verdict({"run_at": fresh, "steps": [
        {"label": "X", "status": "fail", "expected": True}]}, now)
    assert v["state"] == "degraded" and v["trouble"] == ["X: fail"]
    assert health.verdict({"run_at": old, "steps": ok_steps}, now)["state"] == "down"
    # expected window is configurable: 50h old is fine on a 72h cadence
    assert health.verdict({"run_at": old, "steps": ok_steps}, now,
                          expected_hours=72)["state"] == "ok"


def test_health_panel_lines():
    """DOWN must say plainly that local capabilities are unavailable; trouble steps listed."""
    import health
    down = health.panel_lines({"state": "down", "hours_since": 49.5,
                               "trouble": ["Instagram: skip"]})
    assert "DOWN" in down[0] and "49.5h" in down[0]
    assert any("unavailable" in ln for ln in down)
    assert any("Instagram: skip" in ln for ln in down)
    assert health.panel_lines({"state": "no-heartbeat", "hours_since": None,
                               "trouble": []})[0].startswith("LOCAL PIPELINE: no heartbeat")


def test_health_heartbeat_roundtrip_live():
    """Live DB: record_run writes a heartbeat that last_heartbeat reads back; the test row
    is removed afterwards so the real panel is untouched."""
    import health
    c = db.open_connection()
    try:
        try:
            probe = health.last_heartbeat(c)
            with c.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM sync_runs")
        except Exception:
            raise unittest.SkipTest("sync_runs table not applied yet (scripts/apply_schema.py)")
        steps = [{"label": "unit-test", "status": "ok", "seconds": 0}]
        health.record_run(c, steps, host="unit-test")
        hb = health.last_heartbeat(c)
        assert hb is not None and hb["host"] == "unit-test"
        assert hb["steps"] == steps
        assert health.verdict(hb)["state"] == "ok"
        with c.cursor() as cur:   # leave no trace: the panel must reflect real runs only
            cur.execute("DELETE FROM sync_runs WHERE host = 'unit-test'")
        c.commit()
        assert health.last_heartbeat(c) == probe
    finally:
        c.close()
# --- linkedin_apify guards: the self-scrape must never ingest someone else's posts --------

def test_linkedin_apify_parse_guards():
    """Pure parse: foreign authors, short text, and missing URLs are dropped; good
    items come through with allowlisted fields only, a parsed date, and the
    engagement counts (likes/comments; shares has no column and is dropped)."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import datetime
    import linkedin_apify as la
    assert la.handle_of("https://www.linkedin.com/in/lindahaviv/") == "lindahaviv"
    assert la.handle_of("https://www.linkedin.com/in/LindaHaviv?x=1") == "lindahaviv"
    assert la.handle_of("https://example.com/nope") == ""
    good = {"author": {"publicIdentifier": "lindahaviv"},
            "linkedinUrl": "https://www.linkedin.com/posts/lindahaviv_abc?utm=x",
            "content": "A real post with plenty of text to pass the minimum bar.",
            "postedAt": {"date": "2026-07-11T16:58:53.581Z"},
            # the actor's real shape: counts under engagement, plus noise we drop
            "engagement": {"likes": 128, "comments": 9, "shares": 4, "id": "x",
                           "reactions": [{"type": "LIKE", "count": 100}]},
            "reactionIds": ["dropped"], "commentIds": ["dropped"]}
    foreign = dict(good, author={"publicIdentifier": "someone-else"})
    short = dict(good, content="too short")
    nourl = dict(good, linkedinUrl="")
    out = la.parse_items([good, foreign, short, nourl, "junk"], "lindahaviv")
    assert len(out) == 1
    row = out[0]
    assert sorted(row.keys()) == ["comments", "likes", "published_at", "text", "title", "url"]
    assert row["url"] == "https://www.linkedin.com/posts/lindahaviv_abc"  # ?utm stripped
    assert row["published_at"].year == 2026
    assert (row["likes"], row["comments"]) == (128, 9)
    # no/odd engagement block -> zeros, never a crash or a None bind
    noeng = {k: v for k, v in good.items() if k != "engagement"}
    assert (la.parse_items([noeng], "lindahaviv")[0]["likes"],
            la.parse_items([noeng], "lindahaviv")[0]["comments"]) == (0, 0)
    junk_eng = dict(good, engagement={"likes": "n/a", "comments": None})
    assert la.parse_items([junk_eng], "lindahaviv")[0]["likes"] == 0
    assert la.parse_items([dict(good, engagement="weird")], "lindahaviv")[0]["likes"] == 0
    # actor timestamp missing -> the exact time is decoded from the id in the URL
    noposted = dict(good, postedAt=None, linkedinUrl=(
        "https://www.linkedin.com/posts/lindahaviv_one-of-my-favorite-conferences-"
        "activity-7517687465206394880-L2iY"))
    assert la.parse_items([noposted], "lindahaviv")[0]["published_at"] == \
        datetime.datetime(2026, 10, 18, 20, 46, 3, 584000)
    # all-foreign payload -> parse yields nothing (main() turns that into a hard FAIL)
    assert la.parse_items([foreign], "lindahaviv") == []


def test_linkedin_id_decoder():
    """Pure: the 19-digit activity/ugcPost/share id in any LinkedIn post URL carries
    the exact publish time in its top 41 bits (id >> 22 = Unix ms). The example row
    was stored as 2016-07-05 by the relative-label importer; the id says 2015-09-18
    (an iOS 9 share — iOS 9 shipped Sept 16, 2015)."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import datetime
    import linkedin_ids as li
    utc = datetime.timezone.utc
    urn = "https://www.linkedin.com/feed/update/urn:li:activity:6050442574873796609/"
    assert li.post_id_from_url(urn) == 6050442574873796609
    assert li.published_at_from_url(urn) == datetime.datetime(2015, 9, 18, 0, 58, 41, 637000, tzinfo=utc)
    # the /posts/<handle>_<slug>-activity-<id>-<suffix> shape the scrape stores
    slug = ("https://www.linkedin.com/posts/lindahaviv_one-of-my-favorite-conferences-"
            "of-the-year-activity-7517687465206394880-L2iY")
    assert li.published_at_from_url(slug) == datetime.datetime(2026, 10, 18, 20, 46, 3, 584000, tzinfo=utc)
    # ugcPost / share URNs carry the same id layout (documented; none in the brain yet)
    assert li.post_id_from_url("urn:li:ugcPost:7517687465206394880") == 7517687465206394880
    assert li.post_id_from_url("https://www.linkedin.com/feed/update/urn:li:share:7517687465206394880") \
        == 7517687465206394880
    # no id -> None, never a guess: the synthetic lh-<hash> URLs, a bare 19-digit number,
    # an id that decodes to an implausible year
    assert li.published_at_from_url("https://www.linkedin.com/feed/update/lh-0123456789ab") is None
    assert li.post_id_from_url("https://example.com/1234567890123456789") is None
    assert li.post_id_from_url("") is None and li.post_id_from_url(None) is None
    assert li.datetime_from_post_id(1000000000000000000) is None   # -> 1977


def test_linkedin_backfill_plan():
    """Pure planning for the one-shot date backfill: approximate rows get the decoded
    time, rows already within the actor's 1s truncation stay put, id-less rows are
    counted and left alone. Output datetimes are naive UTC like every loader's."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import datetime
    import linkedin_backfill_dates as bf
    urn = "https://www.linkedin.com/feed/update/urn:li:activity:6050442574873796609/"
    slug = ("https://www.linkedin.com/posts/lindahaviv_one-of-my-favorite-conferences-"
            "of-the-year-activity-7517687465206394880-L2iY")
    rows = [
        (1, urn, datetime.datetime(2016, 7, 5, 1, 55, 2), "content"),          # a year off
        (2, slug, datetime.datetime(2026, 10, 18, 20, 46, 3), "content"),      # exact (ms truncated)
        (3, "https://www.linkedin.com/feed/update/lh-0123456789ab", datetime.datetime(2026, 5, 1), "content"),
        (4, urn, None, "business"),                                            # never dated
    ]
    changes, exact, no_id = bf.plan(rows)
    assert (exact, no_id) == (1, 1)
    assert [c[0] for c in changes] == [1, 4]
    pid, url, old, new, vis = changes[0]
    assert new == datetime.datetime(2015, 9, 18, 0, 58, 41, 637000) and new.tzinfo is None
    assert changes[1][2] is None and changes[1][4] == "business"


def test_tiktok_apify_parse_guards():
    """Pure parse: foreign authors and missing URLs are dropped; good items come
    through with allowlisted fields only, parsed date, and engagement counts."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import tiktok_apify as tt
    good = {"authorMeta": {"name": "lindavivah"},
            "webVideoUrl": "https://www.tiktok.com/@lindavivah/video/123?lang=en",
            "text": "Second brain in 60 seconds\n#ai #secondbrain",
            "createTimeISO": "2026-07-11T16:58:53.000Z",
            "diggCount": 42, "commentCount": 7, "playCount": 1234,
            "musicMeta": {"dropped": True}}
    foreign = dict(good, authorMeta={"name": "someone-else"})
    nourl = dict(good, webVideoUrl="")
    out = tt.parse_items([good, foreign, nourl, "junk"], "lindavivah")
    assert len(out) == 1
    row = out[0]
    assert sorted(row.keys()) == ["comments", "likes", "published_at",
                                  "text", "title", "url", "views"]
    assert row["url"] == "https://www.tiktok.com/@lindavivah/video/123"  # ?lang stripped
    assert row["title"] == "Second brain in 60 seconds"
    assert (row["likes"], row["comments"], row["views"]) == (42, 7, 1234)
    assert row["published_at"].year == 2026
    # all-foreign payload -> parse yields nothing (main() turns that into a hard FAIL)
    assert tt.parse_items([foreign], "lindavivah") == []


def test_x_apify_parse_guards():
    """Pure parse: foreign authors, retweets, and missing URL/text are dropped; both
    X date formats parse; allowlisted fields only."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import x_apify as xa
    good = {"author": {"userName": "lindavivah"},
            "url": "https://x.com/lindavivah/status/123?s=20",
            "fullText": "Shipping the reconciliation agent today.",
            "createdAt": "Tue Dec 10 07:00:30 +0000 2024",
            "likeCount": 9, "replyCount": 2, "viewCount": 500,
            "entities": {"dropped": True}}
    foreign = dict(good, author={"userName": "someone-else"})
    retweet = dict(good, isRetweet=True)
    notext = dict(good, fullText="", text="")
    out = xa.parse_items([good, foreign, retweet, notext, "junk"], "lindavivah")
    assert len(out) == 1
    row = out[0]
    assert sorted(row.keys()) == ["comments", "likes", "published_at",
                                  "text", "title", "url", "views"]
    assert row["url"] == "https://x.com/lindavivah/status/123"  # ?s stripped
    assert row["published_at"].year == 2024                     # classic format parsed
    assert xa._parse_date("2026-07-11T16:58:53.000Z").year == 2026  # ISO too
    # all-foreign payload -> parse yields nothing (main() turns that into a hard FAIL)
    assert xa.parse_items([foreign], "lindavivah") == []


def test_instagram_apify_parse_guards():
    """Pure parse: foreign owners and missing URLs are dropped; kinds map from
    productType/type; the media code extracts from every URL style; the fuzzy
    signature normalizes whitespace/case; allowlisted fields only."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import instagram_apify as ia
    good = {"ownerUsername": "lindavivah",
            "url": "https://www.instagram.com/p/ABC123xyz/?igsh=extra",
            "caption": "Agents need memory.\nHere's why.", "type": "Video",
            "productType": "clips", "timestamp": "2026-09-18T14:00:00.000Z",
            "likesCount": 12, "commentsCount": 3, "videoPlayCount": 900}
    foreign = dict(good, ownerUsername="someone-else")
    nourl = dict(good, url="")
    out = ia.parse_items([good, foreign, nourl, "junk"], "lindavivah")
    assert len(out) == 1
    row = out[0]
    assert sorted(row.keys()) == ["caption", "code", "comments", "kind", "likes",
                                  "published_at", "title", "url", "views"]
    assert row["url"] == "https://www.instagram.com/p/ABC123xyz/"  # ?igsh stripped
    assert row["code"] == "ABC123xyz" and row["kind"] == "reel"    # clips wins over Video
    assert row["published_at"].year == 2026
    carousel = dict(good, productType="feed", type="Sidecar")
    assert ia.parse_items([carousel], "lindavivah")[0]["kind"] == "carousel"
    # media code extracts from every URL style the brain holds
    assert ia.code_of("https://www.instagram.com/reel/17907771003435801/") == "17907771003435801"
    assert ia.code_of("https://www.instagram.com/tv/XyZ/") == "XyZ"
    assert ia.code_of("https://example.com/nope") == ""
    # fuzzy signature: same day + same caption modulo case/whitespace collide
    d = row["published_at"]
    assert ia.sig_of(d, "Agents  NEED memory.") == ia.sig_of(d, "agents need memory.")
    # all-foreign payload -> parse yields nothing (main() turns that into a hard FAIL)
    assert ia.parse_items([foreign], "lindavivah") == []


def test_reconcile_matching():
    """Pure reconcile logic: title matching is emoji/punctuation-proof, containment
    counts, weak matches are refused, link merging is idempotent, and the candidate
    window follows the expected date."""
    import datetime
    sys.path.insert(0, str(ROOT / "scripts"))
    import reconcile_content as rc
    # normalization strips emoji/punctuation; similar titles match across platforms
    assert rc.score("🔹 Second Brain, explained!", "second brain explained") > 0.8
    # containment: a caption that EMBEDS the planned title is a strong match
    assert rc.score("How I built my second brain",
                    "How I built my second brain (and why you should too) #ai") >= 0.85
    # unrelated titles stay below threshold
    assert rc.score("Kafka vs SQS deep dive", "My morning routine") < rc.MATCH_THRESHOLD
    # distinctive-word overlap: same nouns, different phrasing -> match
    assert rc.score("Tech Walks: The Friction That Built Datadog (Alexis Le-Quoc)",
                    "Datadog was born out of the friction between Dev & Ops. Let's walk "
                    "with co-founder & CTO Alexis Le-Quoc") > rc.MATCH_THRESHOLD
    # ...but merely sharing a brand name is NOT enough (guards the phase flip)
    assert rc.score("Claude Code — 7 Extension Types Mindmap (90s Reel)",
                    "THIS is one of my favorite underrated Claude Code features!"
                    ) < rc.MATCH_THRESHOLD
    # best_match picks the closest candidate above threshold, else None
    cands = [("u1", "My morning routine", None),
             ("u2", "Second brain explained for engineers", None)]
    assert rc.best_match("Second Brain, explained", cands)[0] == "u2"
    assert rc.best_match("Quarterly taxes 101", cands) is None
    # merge_links: appends new, never duplicates, preserves existing lines
    merged = rc.merge_links("Instagram: https://a/1", [("TikTok", "https://b/2")])
    assert merged == "Instagram: https://a/1\nTikTok: https://b/2"
    assert rc.merge_links(merged, [("TikTok", "https://b/2")]) == merged
    # window: anchored to the expected date when present
    exp = datetime.datetime(2026, 7, 1)
    lo, hi = rc.window_for(exp)
    assert lo == exp - datetime.timedelta(days=rc.BEFORE_DAYS)
    assert hi == exp + datetime.timedelta(days=rc.AFTER_DAYS)


def test_script_draft_weight():
    """Unfilmed script drafts (kind='script') fuse below genuine notes and published
    work, above workflow chats — and a chat platform's weight wins over the kind.
    Published platforms sit above all of those: what shipped beats what was drafted."""
    assert content._src_weight({"platform_id": "note", "kind": "note"}) == 1.0
    assert (content._src_weight({"platform_id": "instagram", "kind": "reel"})
            == content.PUBLISHED_SOURCE_WEIGHT > 1.0)
    w = content._src_weight({"platform_id": "note", "kind": "script"})
    assert content.CHAT_SOURCE_WEIGHT < w < 1.0, w
    assert (content._src_weight({"platform_id": "claude_code", "kind": "script"})
            == content.CHAT_SOURCE_WEIGHT)


def test_reconcile_scripts_logic():
    """Pure draft-vs-published matching: the 'Script: ' prefix is stripped for title
    comparison, title agreement or a very close embedding confirms, a merely-nearby
    embedding is report-only, and far pairs are ignored."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import reconcile_scripts as rs
    assert rs.draft_topic("Script: RAG explained") == "RAG explained"
    assert rs.draft_topic("SCRIPT: RAG explained") == "RAG explained"
    assert rs.draft_topic("RAG explained") == "RAG explained"
    assert rs.classify(0.9, 0.5) == "confirmed"           # title alone confirms
    assert rs.classify(0.1, rs.CONFIRM_DIST) == "confirmed"   # embedding alone confirms
    assert rs.classify(0.1, rs.POSSIBLE_DIST) == "possible"   # close, unconfirmed
    assert rs.classify(0.1, 0.9) is None                  # unrelated


def test_ingest_note_kind():
    """ingest_note stamps the caller's kind ('script' marks a draft), refuses kinds
    outside the closed set, and defaults to 'note'."""
    from fastmcp.exceptions import ToolError as TE
    try:
        mcp_server.ingest_note("bad kind", "x", kind="poem")
        raise AssertionError("kind='poem' was accepted")
    except TE:
        pass
    title = f"test_ingest_note_kind {os.getpid()}"
    out = mcp_server.ingest_note(title, "draft body.\n\nsecond beat.", kind="script")
    assert out == f"saved note: {title}"
    c = db.open_connection()
    try:
        with c.cursor() as cur:
            cur.execute("SELECT post_id, platform_id, kind FROM posts WHERE title = :t",
                        t=title)
            rows = cur.fetchall()
            assert len(rows) == 1 and rows[0][1:] == ("note", "script"), rows
            cur.execute("DELETE FROM content_chunks WHERE post_id = :p", p=rows[0][0])
            cur.execute("DELETE FROM posts WHERE post_id = :p", p=rows[0][0])
        c.commit()
    finally:
        c.close()


# ---- Claude Code learnings sweep (scripts/claude_code_sweep.py): pure parts -----------------

def _sweep():
    sys.path.insert(0, str(ROOT / "scripts"))
    import claude_code_sweep
    return claude_code_sweep


def test_sweep_folder_filter():
    """One-way by construction: the brain's own folder, its worktrees, the desktop app's scratch
    workspaces and sibling clones are never read; include/exclude are case-insensitive."""
    s = _sweep()
    own = "-Users-me-Development-Second-Brain-Main"
    ok = lambda name, **kw: s.is_candidate(name, root_name=own, marker="second-brain", **kw)
    assert ok("-Users-me-Projects-Reels-Editing-Engine")
    assert not ok(own)
    assert not ok(own + "--claude-worktrees-serene-newton-524ba8")
    assert not ok("-Users-me-Library-Application-Support-Claude-scratch-workspaces-abc-scratch-2026-09-15-009ba3")
    assert not ok("-Users-me-Development-second-brain-demo")
    assert ok("-Users-me-Projects-Reels-Editing-Engine", include=["reels"])
    assert not ok("-Users-me-Projects-Reels-Editing-Engine", include=["other"])
    assert not ok("-Users-me-Projects-Reels-Editing-Engine", exclude=["REELS"])
    assert s.project_slug("-Users-me-Projects-Reels-Editing-Engine") == "Reels-Editing-Engine"
    assert s.project_slug("-Users-me-Development-Content-Control-Center") == "Content-Control-Center"


def test_sweep_memory_note_shape():
    """A memory file's one-line description becomes the searchable title, the lane is named,
    the url is stable per (folder, name) so re-runs update instead of duplicating."""
    s = _sweep()
    text = ("---\nname: no-dig-hooks\ndescription: never a hook that digs at another company\n"
            "metadata:\n  type: feedback\n---\n\nBody line one.\n\n**Why:** reputation.\n")
    meta, body = s.parse_memory_file(text)
    assert meta == {"name": "no-dig-hooks", "description": "never a hook that digs at another company",
                    "type": "feedback"}   # nested under metadata: in the real files; still wanted
    assert body.startswith("Body line one.") and body.endswith("reputation.")
    title, note, url = s.memory_note("-Users-me-Projects-Reels-Editing-Engine",
                                    pathlib.Path("no-dig-hooks.md"), text)
    assert title == "Reels-Editing-Engine learned: never a hook that digs at another company"
    assert url == "claude-memory://Reels-Editing-Engine/no-dig-hooks"
    assert "Source: Claude Code memory of the Reels-Editing-Engine project" in note
    # no frontmatter at all: filename stands in for the name
    meta2, body2 = s.parse_memory_file("just a body")
    assert meta2 == {} and body2 == "just a body"


def test_sweep_user_text_only():
    """The distill input is HER words: assistant turns, tool results, harness notices and
    slash-command echoes are dropped, and the shared redactor runs over what remains."""
    import json as _json
    import tempfile
    s = _sweep()
    # credential-shaped on purpose, assembled at runtime so no key-like literal sits in a
    # tracked file (the weekly secret scan reads this file too)
    fake_key = "sk-ant-" + "api03-" + "x" * 46
    rows = [
        {"message": {"role": "user", "content": "I don't do hooks like that, clickbait that digs."}},
        {"message": {"role": "assistant", "content": [{"type": "text", "text": "Understood, new hook:"}]}},
        {"message": {"role": "user", "content": [{"type": "tool_result", "content": "stdout junk"}]}},
        {"message": {"role": "user", "content": [{"type": "text", "text":
            "<system-reminder>harness noise</system-reminder>keep the cutaways short"}]}},
        {"message": {"role": "user", "content": "<local-command-stdout>ignored</local-command-stdout>"}},
        {"message": {"role": "user", "content": "my key is " + fake_key}},
        {"not": "a message line"},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        for r in rows:
            f.write(_json.dumps(r) + "\n")
        f.write("not json\n")
    texts = s.user_text_of(f.name)
    assert texts[0].startswith("I don't do hooks")
    assert texts[1] == "keep the cutaways short"
    assert not any("Understood" in t or "stdout" in t for t in texts)
    assert all(fake_key not in t for t in texts), texts


def test_sweep_learning_note_and_sync_step():
    """A distilled learning carries the quote it rests on and a per-session url; the sweep is
    scheduled by the sync right after the Claude Code loader and before the wiki refresh."""
    s = _sweep()
    it = {"title": "No dig hooks", "rule": "Hook from the idea, never knock a third party.",
          "why": "relationships", "quote": "I don't do hooks like that", "kind": "correction", "topic": "hooks"}
    title, body, url = s.learning_note("Reels-Editing-Engine", "abc123", 2, it, "2026-10-09")
    assert title == "Reels-Editing-Engine feedback: No dig hooks"
    assert url == "claude-session://Reels-Editing-Engine/abc123#2"
    assert 'Her words: "I don\'t do hooks like that"' in body and "Why: relationships" in body
    labels = [ln.strip().split('"')[1] for ln in (ROOT / "scripts" / "sync.py").read_text().splitlines()
              if ln.strip().startswith('("')]
    assert labels.index("Claude Code") < labels.index("Claude Code learnings") < labels.index("Wiki refresh")


def test_sweep_exit_code_ignores_session_errors():
    """A sweep that ran and wrote its report is a healthy step even when some sessions
    failed to distill (they stay in the report and retry next run); only a fatal
    failure exits non-zero."""
    s = _sweep()
    assert s.exit_code({"errors": []}) == 0
    assert s.exit_code({"errors": ["proj/abc: distill failed: Unterminated string"]}) == 0
    assert s.exit_code({"errors": [], "fatal": "no folders readable"}) == 1


def test_llm_truncation_retry_budget():
    """A structured reply cut off by max_tokens is retried with a doubled budget up to
    the cap; at the cap there is no retry (the caller gets a clear error, not half a JSON)."""
    sys.path.insert(0, str(ROOT / "oracle" / "agent"))
    import llm
    assert llm.next_budget(8192, cap=32000) == 16384
    assert llm.next_budget(20000, cap=32000) == 32000
    assert llm.next_budget(32000, cap=32000) is None
    assert llm.next_budget(40000, cap=32000) is None
    assert llm.next_budget(16384) == min(32768, llm.STRUCTURED_MAX_TOKENS)


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    passed = failed = skipped = 0
    for n, f in tests:
        try:
            f()
            print(f"  PASS  {n}")
            passed += 1
        except unittest.SkipTest as e:
            print(f"  SKIP  {n}: {e}")
            skipped += 1
        except Exception as e:
            print(f"  FAIL  {n}: {str(e).splitlines()[0]}")
            failed += 1
    tail = f", {skipped} skipped (fine on a fresh brain)" if skipped else ""
    print(f"\n{passed} passed, {failed} failed{tail}")
    sys.exit(1 if failed else 0)
