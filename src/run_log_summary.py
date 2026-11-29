"""Run log summary for docs/pipeline.md (read-only, stays in logs/).
Usage, from the repository root:  python logs\\run_log_summary.py"""
import sqlite3

con = sqlite3.connect("file:data/pipeline_log.db?mode=ro", uri=True)

first, last, runs, days, rows = con.execute(
    "SELECT MIN(run_time), MAX(run_time), COUNT(DISTINCT run_id), "
    "COUNT(DISTINCT substr(run_time, 1, 10)), COUNT(*) FROM pipeline_run").fetchone()
print(f"first run {first}\nlast run  {last}\nruns {runs}, step rows {rows}, days covered {days}")

print("--- per day (UTC): runs, scheduled-pattern runs (about), runs with a failed step")
for row in con.execute("""
    WITH runs AS (
        SELECT run_id, MIN(run_time) AS run_time, MAX(exit_code) AS worst
        FROM pipeline_run GROUP BY run_id)
    SELECT substr(run_time, 1, 10) AS day, COUNT(*),
           SUM(CAST(substr(run_time, 15, 2) AS INTEGER) % 15 IN (3, 4)),
           SUM(worst <> 0)
    FROM runs GROUP BY day ORDER BY day"""):
    print(row)

print("--- failures by step and exit code: count, first, last")
for row in con.execute("""
    SELECT step, exit_code, COUNT(*), MIN(substr(run_time, 1, 16)), MAX(substr(run_time, 1, 16))
    FROM pipeline_run WHERE exit_code <> 0 GROUP BY step, exit_code ORDER BY step, exit_code"""):
    print(row)