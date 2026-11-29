"""Drill: re-load an old raw file after newer versions are in the database. Works on a COPY.
Run from the repository root:  python logs\\drill_old_file.py"""
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "src")
import load  # noqa: E402

COPY = Path("logs/drill_copy.db")

src = sqlite3.connect("file:data/lichess.db?mode=ro", uri=True)
con = sqlite3.connect(COPY)
src.backup(con)  # consistent copy of the live database
src.close()


def versions():
    return {row[0]: row[1:] for row in con.execute(
        "SELECT source_id, status, nb_players, retrieved_at FROM tournament")}


def records_of(path):
    """Read one raw tournaments file the way load.py does."""
    tmp = Path(tempfile.mkdtemp())
    (tmp / "tournaments").mkdir()
    shutil.copy(path, tmp / "tournaments" / path.name)
    load.RAW = tmp
    return load.read_tournaments(load.Stats())


before = versions()
candidates = [p for p in sorted(Path("data/raw/tournaments").glob("*.json")) if p.name >= "20261123"][:10]
best = None
for p in candidates:
    recs = records_of(p)
    differing = [r for r in recs if r["source_id"] in before
                 and (r["status"], r["nb_players"]) != before[r["source_id"]][:2]]
    if best is None or len(differing) > len(best[2]):
        best = (p, recs, differing)
path, recs, differing = best

with con:
    for r in recs:
        load.upsert_tournament(con, r)
after = versions()
changed = [k for k in before if after[k] != before[k]]
print(f"old file {path.name}: {len(recs)} tournaments, {len(differing)} differ from the newer version in the database")
print(f"after re-loading the old file: {len(changed)} rows changed (expected 0)")

with con:  # control: the same old records, stamped as newer than everything
    for r in recs:
        load.upsert_tournament(con, {**r, "retrieved_at": "2099-01-01T00:00:00Z"})
control = versions()
changed_control = [k for k in before if control[k][:2] != before[k][:2]]
print(f"control, same file stamped as newer: {len(changed_control)} rows changed (expected {len(differing)})")

con.close()
COPY.unlink()