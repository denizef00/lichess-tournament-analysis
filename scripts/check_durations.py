"""check_durations.py - read-only: step durations and failures of the last 24 hours.

Usage: python scripts/check_durations.py (not a pipeline step)
Compare the slowest run of each step with its timeout
in run_pipeline.py (ingest 300 s, load 300 s, clean 300 s, build_serving 120 s, validate 120 s).
"""
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE if (HERE / "data").exists() else HERE.parent

con = sqlite3.connect(f"file:{(ROOT / 'data' / 'pipeline_log.db').as_posix()}?mode=ro", uri=True)
print("step           runs  slowest_s  average_s  not_success")
for row in con.execute(
        "SELECT step, COUNT(*), MAX(duration_sec), AVG(duration_sec), SUM(status <> 'SUCCESS') "
        "FROM pipeline_run "
        "WHERE started_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-1 day') "
        "GROUP BY step ORDER BY MIN(started_at)"):
    print(f"{row[0]:14s} {row[1]:>4}  {row[2]:>9.1f}  {row[3]:>9.1f}  {row[4]:>11}")
con.close()