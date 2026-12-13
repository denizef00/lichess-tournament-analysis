"""check_coverage.py - read-only coverage diagnostics (not a pipeline step).

Usage: python scripts/check_coverage.py
Prints the local days that have games, which local hours are missing on busy days,
games per local hour, and the last build_serving durations. Source of the data-gap
table and the 18-hours threshold in docs/design.md, section 4.
"""
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "data").exists() else HERE.parent
BUSY_DAY_GAMES = 20000  # a day with at least this many games counts as a normal day

con = sqlite3.connect(f"file:{(ROOT / 'data' / 'lichess.db').as_posix()}?mode=ro", uri=True)

print("== serving_day (days with games) ==")
print("local_date  n_games  hours_with_games  valid")
for d, n, h, v in con.execute(
        "SELECT local_date, n_games, n_hours_with_games, is_valid_day "
        "FROM serving_day WHERE n_games > 0 ORDER BY local_date"):
    print(f"{d}  {n:>7}  {h:>16}  {v}")

print("\n== missing local hours on busy days ==")
busy = [d for (d,) in con.execute(
    "SELECT local_date FROM serving_day WHERE n_games >= ? ORDER BY local_date", (BUSY_DAY_GAMES,))]
for d in busy:
    have = {h for (h,) in con.execute(
        "SELECT DISTINCT local_hour FROM serving_game WHERE local_date = ?", (d,))}
    missing = sorted(set(range(24)) - have)
    print(d, "missing hours:", missing if missing else "none")

print("\n== games per local hour, busy days only ==")
if busy:
    marks = ",".join("?" * len(busy))
    sql = ("SELECT local_hour, COUNT(*) FROM serving_game "
           "WHERE local_date IN (" + marks + ") GROUP BY local_hour ORDER BY local_hour")
    print({h: n for h, n in con.execute(sql, busy)})
else:
    print("no busy day found")
con.close()

print("\n== build_serving durations (last 5 runs) ==")
log = sqlite3.connect(f"file:{(ROOT / 'data' / 'pipeline_log.db').as_posix()}?mode=ro", uri=True)
for row in log.execute(
        "SELECT started_at, duration_sec, status FROM pipeline_run "
        "WHERE step = 'build_serving' ORDER BY started_at DESC LIMIT 5"):
    print(row)
log.close()