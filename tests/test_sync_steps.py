"""Pure tests for private sync steps (scripts/sync.py: with_private_steps).

  python tests/test_sync_steps.py
"""
import json
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import sync  # noqa: E402

BASE = [("A", ["a.py"], None), ("B", ["b.py"], None), ("Backup", ["backup.py"], None)]


def _run(entries, raw=None):
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / "sync_steps.json"
        f.write_text(raw if raw is not None else json.dumps(entries))
        limits = {}
        return sync.with_private_steps(BASE, path=f, limits=limits), limits


def test_no_file_changes_nothing():
    assert sync.with_private_steps(BASE, path="/nonexistent/sync_steps.json") == BASE


def test_step_lands_after_the_named_step_with_its_limit():
    steps, limits = _run([{"label": "Mine", "argv": ["private/x.py", "go"], "need": None,
                           "after": "A", "limit_min": 12}])
    assert [s[0] for s in steps] == ["A", "Mine", "B", "Backup"]
    assert steps[1][1] == [str(ROOT / "private" / "x.py"), "go"] and limits == {"Mine": 12}


def test_without_after_it_runs_before_backup():
    steps, _ = _run([{"label": "Mine", "argv": ["private/x.py"], "after": "Nope"}])
    assert [s[0] for s in steps] == ["A", "B", "Mine", "Backup"]


def test_llm_need_maps_to_the_configured_key():
    steps, _ = _run([{"label": "Mine", "argv": ["private/x.py"], "need": "LLM"}])
    assert steps[2][2] == sync.LLM_KEY


def test_bad_entries_and_bad_files_never_stop_the_sync():
    steps, _ = _run([{"label": "A", "argv": ["private/x.py"]},            # label taken
                     {"label": "Out", "argv": ["../../etc/x.py"]},        # outside the repo
                     {"argv": ["private/x.py"]},                          # no label
                     {"label": "Ok", "argv": ["private/y.py"]}])
    assert [s[0] for s in steps] == ["A", "B", "Ok", "Backup"]
    steps, _ = _run(None, raw="{not json")
    assert steps == BASE


def test_expected_skip_only_when_metricool_carries_the_content():
    conn = {"METRICOOL_VIA_CONNECTOR": "1"}
    for label in ("X", "Instagram (Apify)", "Instagram", "IG token refresh", "Metricool"):
        assert sync.expected_skip(label, conn), label
        assert not sync.expected_skip(label, {}), label
    # with a token the Metricool step RUNS, so it skipping would be a real gap
    assert not sync.expected_skip("Metricool", {"METRICOOL_TOKEN": "t"})
    assert not sync.expected_skip("YouTube", conn)
    assert not sync.expected_skip("Notion", conn)


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_")]
    bad = 0
    for n, f in tests:
        try:
            f(); print("  PASS ", n)
        except Exception as e:  # noqa: BLE001
            bad += 1; print("  FAIL ", n, "->", type(e).__name__, e)
    print(f"\n{len(tests) - bad} passed, {bad} failed")
    sys.exit(1 if bad else 0)
