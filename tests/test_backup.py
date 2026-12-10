"""Pure tests for the local backup (scripts/backup.py) and the Substack feed parser.
No network, no DB.

The backup is the only copy of the brain outside the database, so the encoding must be
lossless (vectors, bytes, dates), a half-written snapshot must never count as one, and
pruning must never delete the newest.

  python tests/test_backup.py
"""
import array
import datetime
import decimal
import gzip
import json
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "oracle" / "agent"))

import backup as b  # noqa: E402


def test_vector_round_trip():
    v = array.array("f", [0.25, -1.5, 3.0])
    enc = b.encode(v)
    assert enc["dim"] == 3 and b.decode_vector(enc) == [0.25, -1.5, 3.0]
    json.dumps(enc)


def test_double_vector_stored_as_float32():
    enc = b.encode(array.array("d", [0.5, 2.0]))
    assert enc["dim"] == 2 and b.decode_vector(enc) == [0.5, 2.0]


def test_scalars():
    assert b.encode(None) is None and b.encode("x") == "x" and b.encode(7) == 7
    assert b.encode(decimal.Decimal("12")) == 12 and isinstance(b.encode(decimal.Decimal("12")), int)
    assert b.encode(decimal.Decimal("1.5")) == 1.5
    assert b.encode(datetime.datetime(2026, 12, 10, 9, 30)) == "2026-12-10T09:30:00"
    assert b.encode(b"\x00\xff") == {"__bytes__": "AP8="}
    assert b.encode({"a": [decimal.Decimal("2"), b"\x01"]}) == {"a": [2, {"__bytes__": "AQ=="}]}


def test_internal_tables_skipped():
    assert b.is_internal("DM$P5MINILM") and b.is_internal("DR$BRAIN_RECORD_CHUNKS_CONTENT_HVX_I$K")
    assert b.is_internal("VECTOR$DR$X$IVF_FLAT_CENTROIDS")
    for real in ("POSTS", "CONTENT_CHUNKS", "BRAIN_MEMORY", "WIKI_PAGES", "SYNC_RUNS"):
        assert not b.is_internal(real)


def _snap(dest, name, rows, claimed=None, complete=True):
    d = dest / name
    d.mkdir()
    with gzip.open(d / "T.jsonl.gz", "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    if complete:
        json.dump({"tables": {"T": {"rows": len(rows) if claimed is None else claimed}}},
                  open(d / "manifest.json", "w"))
    return d


def test_verify_catches_short_file():
    with tempfile.TemporaryDirectory() as t:
        dest = pathlib.Path(t)
        assert b.verify(_snap(dest, "ok", [{"a": 1}, {"a": 2}])) == []
        assert b.verify(_snap(dest, "short", [{"a": 1}], claimed=2)) == [("T", 2, 1)]


def test_prune_keeps_newest_and_ignores_partials():
    with tempfile.TemporaryDirectory() as t:
        dest = pathlib.Path(t)
        for name in ("2026-12-01_0900", "2026-12-02_0900", "2026-12-03_0900"):
            _snap(dest, name, [{"a": 1}])
        _snap(dest, ".partial-2026-12-04_0900", [{"a": 1}], complete=False)
        assert b.prune(dest, 2) == ["2026-12-01_0900"]
        left = sorted(p.name for p in dest.iterdir())
        assert left == [".partial-2026-12-04_0900", "2026-12-02_0900", "2026-12-03_0900"]
        assert b.prune(dest, 5) == []


def test_substack_archive_page_shapes():
    import substack as s
    posts, cur = s.archive_page({"posts": [{"slug": "a"}, {"slug": "b"}], "nextCursor": "abc"})
    assert [p["slug"] for p in posts] == ["a", "b"] and cur == "abc"
    assert s.archive_page({"posts": [], "nextCursor": None}) == ([], None)
    assert s.archive_page([{"slug": "old"}]) == ([{"slug": "old"}], None)
    assert s.archive_page({"errors": [{"msg": "Invalid value"}]}) == ([], None)


def test_backup_is_a_sync_step_after_the_loaders():
    import sync
    labels = [s[0] for s in sync.STEPS]
    assert "Backup" in labels and labels.index("Backup") > labels.index("Wiki refresh")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"{len(fns)} passed")
