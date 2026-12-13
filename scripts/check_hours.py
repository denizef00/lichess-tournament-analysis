"""check_hours.py - read-only: which tournaments start in the local hours that have no games.

Usage: python scripts/check_hours.py (not a pipeline step)
Shows why local hours 7 and 19 are empty on normal days (docs/design.md, section 4).
"""
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "data").exists() else HERE.parent
TZ = ZoneInfo("Europe/Istanbul")
FIRST_DAY, LAST_DAY = "2026-11-24", "2026-12-03"  # the ten normal days
HOURS = (6, 7, 8, 18, 19, 20)  # 7 and 19 are empty on normal days, the others are neighbours

con = sqlite3.connect(f"file:{(ROOT / 'data' / 'lichess.db').as_posix()}?mode=ro", uri=True)
rows = con.execute(
    "SELECT t.full_name, t.starts_at, "
    "EXISTS (SELECT 1 FROM game g WHERE g.tournament_key = t.tournament_key) "
    "FROM tournament t"
).fetchall()

counts = Counter()
for name, starts_at, has_games in rows:
    dt = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(TZ)
    if FIRST_DAY <= local.date().isoformat() <= LAST_DAY and local.hour in HOURS:
        counts[(local.hour, name, bool(has_games))] += 1

print("local_hour | tournament name | has games | n tournaments")
for (hour, name, has_games), n in sorted(counts.items(), key=lambda kv: (kv[0][0], -kv[1])):
    print(f"{hour:>10} | {name[:40]:40} | {str(has_games):5} | {n}")
con.close()