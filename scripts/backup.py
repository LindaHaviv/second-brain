"""Copy the whole brain out of the database to dated files on this machine.

Why: the database is the only complete copy of the brain. If it stops answering or the
account is locked, everything is unreachable. This writes every table to plain
gzipped JSON-lines files, so the content can be read, searched, or loaded into another
database without the original one.

  ./.venv/bin/python scripts/backup.py              # snapshot to exports/backup/<date>/
  ./.venv/bin/python scripts/backup.py --keep 14    # keep the newest 14 snapshots
  ./.venv/bin/python scripts/backup.py --verify     # re-read the newest snapshot, check counts

One file per table: <TABLE>.jsonl.gz, one JSON object per row. Vectors are stored as
{"__vector__": "<base64 float32>", "dim": N}; raw bytes as {"__bytes__": "<base64>"};
dates as ISO strings. manifest.json records row counts and column types per table.
exports/ is gitignored: snapshots hold private content and never leave this machine.
"""
import argparse
import array
import base64
import datetime
import decimal
import gzip
import json
import pathlib
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEST = ROOT / "exports" / "backup"
# Internal tables the database rebuilds itself (model storage, text/vector index storage).
INTERNAL_PREFIXES = ("DM$", "DR$", "VECTOR$", "SYS_", "BIN$", "MLOG$")


def is_internal(table):
    return table.upper().startswith(INTERNAL_PREFIXES)


def encode(v):
    """One database value -> something json.dumps can write, losslessly."""
    if v is None or isinstance(v, (str, bool, int)):
        return v
    if isinstance(v, float):
        return v
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    if isinstance(v, array.array):
        f32 = v if v.typecode == "f" else array.array("f", v)
        return {"__vector__": base64.b64encode(f32.tobytes()).decode(), "dim": len(f32)}
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"__bytes__": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, (list, tuple)):
        return [encode(x) for x in v]
    if isinstance(v, dict):
        return {k: encode(x) for k, x in v.items()}
    if hasattr(v, "read"):                      # a LOB that was not fetched inline
        return encode(v.read())
    return str(v)


def decode_vector(obj):
    """Inverse of the vector encoding: list of floats."""
    a = array.array("f")
    a.frombytes(base64.b64decode(obj["__vector__"]))
    return list(a)


def prune(dest, keep):
    """Delete all but the newest `keep` complete snapshots. Returns removed names."""
    snaps = sorted(p for p in dest.iterdir() if p.is_dir() and (p / "manifest.json").exists())
    gone = snaps[:-keep] if keep > 0 else []
    for p in gone:
        shutil.rmtree(p)
    return [p.name for p in gone]


def dump_table(cur, table, path):
    cur.execute(f'select * from "{table}"')
    cols = [d[0] for d in cur.description]
    types = [getattr(d[1], "name", str(d[1])) for d in cur.description]
    n = 0
    with gzip.open(path, "wt", encoding="utf-8") as f:
        while True:
            rows = cur.fetchmany(500)
            if not rows:
                break
            for r in rows:
                f.write(json.dumps({c: encode(v) for c, v in zip(cols, r)},
                                   ensure_ascii=False) + "\n")
                n += 1
    return n, dict(zip(cols, types))


def verify(snap):
    """Re-read every file in a snapshot; return [(table, expected, found)] mismatches."""
    manifest = json.load(open(snap / "manifest.json"))
    bad = []
    for table, info in manifest["tables"].items():
        found = 0
        with gzip.open(snap / f"{table}.jsonl.gz", "rt", encoding="utf-8") as f:
            for line in f:
                json.loads(line)
                found += 1
        if found != info["rows"]:
            bad.append((table, info["rows"], found))
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=int, default=7, help="snapshots to keep (default 7)")
    ap.add_argument("--verify", action="store_true", help="check the newest snapshot and exit")
    args = ap.parse_args()

    if args.verify:
        snaps = sorted(p for p in DEST.iterdir() if (p / "manifest.json").exists()) if DEST.exists() else []
        if not snaps:
            sys.exit("backup: no snapshot to verify")
        bad = verify(snaps[-1])
        print(f"backup: {snaps[-1].name} " + ("OK" if not bad else f"MISMATCH {bad}"))
        sys.exit(1 if bad else 0)

    sys.path.insert(0, str(ROOT / "oracle" / "agent"))
    import db
    import oracledb
    oracledb.defaults.fetch_lobs = False        # CLOB/BLOB come back as str/bytes

    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M")
    tmp = DEST / f".partial-{stamp}"
    tmp.mkdir(parents=True, exist_ok=True)
    manifest = {"taken_at": datetime.datetime.now().isoformat(timespec="seconds"), "tables": {}}
    with db.connect() as conn:
        cur = conn.cursor()
        cur.arraysize = 500
        cur.execute("select table_name from user_tables order by table_name")
        tables = [r[0] for r in cur if not is_internal(r[0])]
        for t in tables:
            n, cols = dump_table(cur, t, tmp / f"{t}.jsonl.gz")
            manifest["tables"][t] = {"rows": n, "columns": cols}
            print(f"  {t:<40} {n:>7} rows", flush=True)
    json.dump(manifest, open(tmp / "manifest.json", "w"), indent=1)
    final = DEST / stamp
    tmp.rename(final)                           # a snapshot only "exists" once complete
    bad = verify(final)
    if bad:
        sys.exit(f"backup: wrote {final} but re-read found mismatches: {bad}")
    removed = prune(DEST, args.keep)
    size = sum(p.stat().st_size for p in final.iterdir()) / 1e6
    total = sum(t["rows"] for t in manifest["tables"].values())
    print(f"backup: {total} rows from {len(tables)} tables -> {final} ({size:.0f} MB), verified"
          + (f"; removed old: {', '.join(removed)}" if removed else ""))


if __name__ == "__main__":
    main()
