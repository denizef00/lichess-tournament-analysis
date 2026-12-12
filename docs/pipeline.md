# Pipeline — lichess-tournament-analysis
 
This document describes the final version (tag `m5b`). Measurements carry the date they were taken; where a number changed since the first `m5` tag (2026-11-29) both are shown.
 
## 1. The graph
 
```
Lichess API ──► ingest ──► data/raw ──► load ──► lichess.db (M2 tables) ──► clean ──► *_clean tables ──► validate ──► exit code
GitHub TSVs ─┘                                                                                              │
                          pipeline_log.db  ◄────────────── run_pipeline.py logs every step ────────────────┘
```
 
| Step | Input | Output | Rebuildable from |
|---|---|---|---|
| ingest (`src/ingest.py`) | Lichess `/api/account` (credential check), `/api/tournament`, `/api/tournament/{id}/games`, chess-openings TSVs, last success in `pipeline_log.db` | `data/raw/tournaments/*.json`, `data/raw/games/*.pgn`, `data/raw/openings/*.tsv` (never overwritten) | Not rebuildable: the source lists only its 20 most recently finished tournaments, so the raw files are the only copy |
| load (`src/load.py`) | `data/raw/**` | M2 tables in `data/lichess.db` (tournament, player, opening, opening_line, game, quarantine_game) | Raw files (`--skip-ingest`) |
| clean (`src/clean.py`) | M2 tables | `tournament_clean`, `game_clean` | M2 tables |
| validate (`src/validate.py`) | clean tables, `--run-time` | 12 checks, exit code 1 on any STOP | Nothing to rebuild |
 
## 2. Design decisions
 
| Decision | Our choice | Why |
|---|---|---|
| Ingestion: where each run starts | Last successful ingest from `pipeline_log.db` minus the overlap; first run falls back to the newest raw tournament file | A run that fails or is missed does not advance the start point, so the next run covers the whole gap |
| Overlap | 120 minutes (`INGEST_OVERLAP_MINUTES`) | No tournament was ever listed late (delay table below, 0 of 352), so the overlap is only a safety margin; re-checking costs nothing because downloads are de-duplicated by tournament id |
| Bounds per run | At most 50 game downloads per run (`MAX_TOURNAMENTS`), oldest first; 5 attempts per request with doubling waits (2 s start; on HTTP 429 the `Retry-After` value or 60 s x attempt); connect/read timeouts 10 s / 60 s; 1 s pause between downloads; 300 s step timeout in the runner; the openings TSVs are downloaded at most once per 24 hours | A catch-up after a long outage must not run unbounded. A capped run lands the oldest tournaments first, prints the number left over and exits 1; because a failed run does not advance the start point, the next run continues with the rest (downloaded ids are skipped). `/api/tournament` returns the list in one response (no pagination). The source lists only 20 tournaments, so the cap of 50 cannot be reached in normal operation: it is a safety bound |
| Loading | Full reload of all raw files on every run | Simple and correct: the guarded upsert makes re-reading old files harmless. Measured on 2026-12-02 from the run log (successful runs since 2026-11-26 12:30 UTC, 544 runs): `load.py` took 20.4 s on average (maximum 122.7 s) with 316 MB of raw data and 311,660 games. The daily average grew from 3.5 s on 2026-11-24 (33 MB of raw data) to 28.2 s on 2026-12-01. Raw data grows by about 30 to 35 MB per day and load time roughly linearly (about 0.09 s per MB), so the average run would reach a 180-second limit at about 2 GB, in roughly seven weeks. The spikes matter more than the average: the slowest successful run took 122.7 s, more than four times the recent daily average (26 to 28 s), and `load` was killed by its 180-second limit three times (2026-11-28 10:34 UTC, and twice on 2026-12-01, the last at 18:49 UTC); we did not investigate the cause, the machine or network may have been slow at those times. With the same ratio a slow run reaches 180 s when the daily average is about 40 s, a matter of days. For that reason we raised the step timeouts of `load` and `clean` from 180 s to 300 s on 2026-12-02 (`src/run_pipeline.py`). With the same ratio a slow run reaches the new limit at a daily average of about 68 s, roughly 750 MB of raw data and about two weeks at 30 to 35 MB per day; at that point incremental loading is due (see below). The cost of the longer limits is that a hung step is stopped later: the four timeouts add up to 17 minutes (300 + 300 + 300 + 120 s), more than the 15-minute interval, so in the worst case the next scheduled run does not start (the lock and `IgnoreNew` prevent an overlap) and the gaps check reports it. `read_games` also keeps every parsed game in memory before writing (memory not measured). When one of these limits is a real problem we switch to incremental loading with a manifest table of loaded files, written in the same transaction as the rows it describes. |
| Version rule | `retrieved_at` (timestamp in the raw file name); upserts are guarded with `WHERE excluded.retrieved_at > <table>.retrieved_at` | A backfill that re-reads an old file cannot undo a newer value |
| Cleaning | Full rebuild | `clean.py` deletes and re-inserts both clean tables from the M2 tables in one transaction on every run, so flags are always computed on the whole history and batch boundaries cannot change them. Old flags can change as history grows: `stale_snapshot` is judged against the newest retrieval time and the IQR fences move with the data. Measured on 2026-12-02 from the run log (540 successful runs since 2026-11-26 12:30 UTC): 19.0 s on average, maximum 153.0 s, against a step timeout that was 180 s until 2026-12-02 and is now 300 s; the daily average was 23.5 s on 2026-12-02 at 311,660 games, up from 9.0 s at 138,862 games on 2026-11-29 |
| Backfill | `run_pipeline.py --skip-ingest` | Everything after raw is rebuilt on every run, so after fixing a cleaning rule one command gives identical tables for the whole history. A period of raw data that was never landed cannot be backfilled: the source no longer lists it |
| Respect of the source's terms | 15-minute interval, one request at a time | Lichess asks API clients to make one request at a time and to wait a full minute after HTTP 429 (https://lichess.org/page/api-tips); `ingest.py` does so (`Retry-After` or 60 s x attempt). Per run: one `/api/account`, one `/api/tournament`, one games request per new Hourly Bullet tournament (about two per hour), 1 s pause between downloads |
| The clock | `--run-time`, default now (UTC); every step receives it | Same run time on the same raw data gives identical tables |
| Schedule | Every 15 minutes (Windows Task Scheduler) | The source lists only its 20 most recently finished tournaments, so we poll often to keep the gap between two polls small. At all 759 polls we measured (up to 2026-12-02), the oldest listed tournament was at least 66 minutes old (median 82), so a gap of up to about an hour is covered. Two missed runs in a row (a gap of about 45 minutes) leave a margin of more than 20 minutes (we drilled this on 2026-11-26 and it happened by itself on 2026-12-01, see "Missed runs"); three missed runs (60 minutes) are at the edge of the margin; longer outages can lose tournaments |
 
### validate.py in M5
 
- Freshness is measured from `--run-time`, not from the newest row: the newest game must be at most 4 hours before the run time. We use 4 hours because Hourly Bullet once skipped two hours in a row (2.6 hours without new games on 2026-11-23). `monitor.py` has the same limit for games.
- Volume: the number of games landed in the 3 hours before `--run-time` is compared with the median hourly count x 3; zero, or more than 10 times that, is a WARN. A per-run comparison would warn permanently, because most 15-minute runs land nothing (Hourly Bullet finishes only at about :27 and :57). Until 6 hours of history exist the check has no baseline and passes.
- The WARN "every finished tournament has games" fired on every run (508 of 568 finished tournaments without games on 2026-11-24, 1,447 of 1,612 on 2026-11-27), because by design we download games only for tournaments whose name contains "Hourly Bullet". A WARN that fires on every run stops being read, so we downgraded it deliberately: `validate.py` now only checks that at least one finished tournament has ingested games, and the stronger rule lives where it can fail for a real reason: `monitor.py` raises an ALARM for every Hourly Bullet tournament older than 90 minutes that has no games.
- On a healthy build the result is 12 checks, 0 STOP and 0 WARN.
- Freshness and volume are WARN, not STOP, so rebuilding from landed raw data at a later date still exits 0. We tried it on 2026-12-02 with `python src/run_pipeline.py --skip-ingest --run-time 2026-12-06T00:00Z`: exit code 0, 12 checks, 0 STOP, 2 WARN (freshness: newest game 88.6 h old, limit 4.0 h; volume: 0 games landed in the last 3 h against a typical 4,275). The WARNs are expected there, because the run time is far from the newest data.
### How late our data arrives
 
Measured from our own raw files with `src/delay_report.py` (759 polls up to 2026-12-02; consecutive polls at most 130 minutes apart). At the first `m5` tag (207 polls, 2026-11-26) the numbers were the same in substance.
 
| Measure | n | min | median | max (minutes) |
|---|---|---|---|---|
| Tournament finished after the previous poll, until we saw it | 352 | 6.3 | 6.7 | 57.3 |
| Tournament already finished at the previous poll but listed late | 0 | – | – | – |
| Game played_at to our download (includes our own polling interval) | 312,028 | 6.8 | 22.7 | 99.4 |
| Last game ended relative to nominal tournament end | 357 | -2.0 | -0.9 | -0.5 |
 
No tournament was listed late, no tournament metadata (nbPlayers, status) changed between polls (0 of 11,583), and all games end before the nominal end of the tournament. A tournament's games are therefore final when it first appears as finished, and one download per tournament id is enough.
 
### The source's memory
 
`/api/tournament` returns exactly the 20 most recently finished tournaments of all kinds, not a fixed time window (list size was 20 at all 759 polls). At every poll the oldest listed tournament was between 66 and 114 minutes old (minimum 66.3, median 81.7, maximum 113.6).
 
Tournaments finish in bursts at about :27 and :57, and 14 to 23 tournaments of all kinds finish per hour. Between two polls at most 20 minutes apart (719 pairs) at most 13 tournaments were new (median 0, because most polls fall between two bursts), so the list has a margin of 7. Between two polls 40 to 130 minutes apart (25 pairs, mostly from the hourly schedule) up to 20 were new (median 16), and in one pair all 20 listed tournaments were new: the list overflowed there (incident below).
 
Rule: a gap loses data only if more than 20 tournaments finish in it, in other words if it is longer than how far back the list reaches (at least 66 minutes in our measurements). With the 15-minute schedule two missed runs in a row (about 45 minutes) are covered, three (60 minutes) are at the edge, and a longer gap can lose the oldest tournaments for good.
 
Known incident: on 2026-11-24 the scheduled run at 05:18 UTC failed (network), so the gap between the successful runs at 04:18 and 06:18 was 120 minutes, still on the hourly schedule. 33 tournaments finished in that gap (15 in the 04:00 hour, 18 in the 05:00 hour) but the source lists only 20: we saw only 4 of the 15 and 16 of the 18 finishing (`src/completeness_report.py --hours 8 --now 2026-11-24T10:00:00Z`). The other 13 stay in the database as stale snapshots (`status_flag = stale_snapshot` in `tournament_clean`). None of them was an Hourly Bullet tournament (none finished in the 04:00 hour; both of the 05:00 hour have their games), so no game data was lost. This is why the schedule is now every 15 minutes.
 
How we notice: `ingest.py` compares the time of the last successful ingest with the oldest tournament in the list and prints `WARN DATA GAP` (exit code stays 0, otherwise the pipeline could never heal); `monitor.py` raises a completeness ALARM for hours with too few tournaments.
 
## 3. Operations
 
- Run by hand: `python src/run_pipeline.py` (`--run-time 2026-11-28T08:10Z` fixes the pipeline clock; default is now)
- Rebuild / backfill: `python src/run_pipeline.py --skip-ingest` rebuilds `lichess.db` and the clean tables from the landed raw data without the network; after a change to a cleaning rule this re-cleans the whole history and gives identical tables
- Check health: `python src/monitor.py [--now ISO]` (exits 1 on any ALARM); tournaments per finish hour: `python src/completeness_report.py --hours 6`; run log summary: `python src/run_log_summary.py`
- Ingest settings (environment variables, defaults in `src/ingest.py`): `LICHESS_API_TOKEN` (required, in `.env`), `LICHESS_NAME_FILTER` (default "Hourly Bullet"), `MAX_TOURNAMENTS` (50), `INGEST_OVERLAP_MINUTES` (120), `MAX_RETRIES` (5), `CONTACT_INFO` (sent in the User-Agent)
- Exit codes (the runner exits with the failing step's own code): 0 success · 1 a step failed (ingest could not fetch, hit the per-run cap or the token is missing, load or clean error, validate found a STOP) · 2 authentication failure in ingest (401/403) · 3 ingest exited 0 but landed no tournaments file · 75 another run is in progress · 124 a step timed out
- Logs: run log `data/pipeline_log.db` (table `pipeline_run`); `logs/pipeline.log` and `logs/monitor.log` (written by the `.bat` wrappers)
- Schedule: `ops/task_scheduler.xml` (pipeline) and `ops/monitor_task.xml` (monitor), imported in Windows Task Scheduler; they call `ops/run_pipeline.bat` and `ops/run_monitor.bat`
- Drill hooks (off by default, only for the failure drills in section 4): `PIPELINE_DRILL_TIMEOUT=clean=1` overrides one step's timeout in `run_pipeline.py`; `PIPELINE_DRILL_FAIL_CLEAN=1` makes `clean.py` raise after it deleted `game_clean`, inside its transaction
## 4. Evidence
 
### The schedule
 
Machine: Deniz Efe's Windows computer (host `DESKTOP-TI7C0H2`). Interval: every hour from the first scheduled run on 2026-11-23 16:18 UTC; every 15 minutes since 2026-11-24 12:03 UTC, after we measured that the source lists only its 20 most recent tournaments. Pipeline task `LichessPipeline`: starts at :03, :18, :33 and :48 (+57 s); monitor task `LichessMonitor`: :10, :25, :40 and :55 (+08 s). Turkey is UTC+3 all year, so the minutes are the same in local time and UTC; the run log stores UTC. Task settings: runs whether the user is logged on or not, does not start a new instance while one runs (`IgnoreNew`), does not catch up missed starts (`StartWhenAvailable` false). The computer has not gone to sleep since 2026-11-29. Committed files: `ops/task_scheduler.xml`, `ops/monitor_task.xml`, `ops/run_pipeline.bat`, `ops/run_monitor.bat`.
 
### The run log
 
`src/run_log_summary.py` (read-only) summarises `data/pipeline_log.db`. Output on 2026-12-02 (last run 07:18 UTC), shortly before tagging `m5b`:
 
```text
first run 2026-11-23T15:24:21.446854+00:00
last run  2026-12-02T07:18:59.264985+00:00
runs 776, step rows 3021, days covered 10
--- per day (UTC): runs, scheduled-pattern runs (about), runs with a failed step
('2026-11-23', 9, 8, 0)
('2026-11-24', 62, 61, 7)
('2026-11-25', 96, 96, 3)
('2026-11-26', 95, 94, 34)
('2026-11-27', 96, 96, 43)
('2026-11-28', 102, 96, 13)
('2026-11-29', 96, 96, 0)
('2026-11-30', 96, 96, 1)
('2026-12-01', 94, 94, 2)
('2026-12-02', 30, 30, 0)
--- failures by step and exit code: count, first, last
('clean', 1, 2, '2026-11-27T14:18', '2026-11-28T13:53')
('clean', 124, 1, '2026-11-28T13:54', '2026-11-28T13:54')
('ingest', 1, 18, '2026-11-24T05:18', '2026-11-30T18:19')
('ingest', 2, 1, '2026-11-28T17:41', '2026-11-28T17:41')
('ingest', 124, 3, '2026-11-26T14:19', '2026-11-28T15:03')
('load', 1, 2, '2026-11-24T21:19', '2026-11-28T12:34')
('load', 124, 3, '2026-11-28T10:34', '2026-12-01T18:49')
('validate', 124, 73, '2026-11-26T10:48', '2026-11-27T10:03')
```
 
At the first `m5` tag (2026-11-29 15:33 UTC) the log held 523 runs over 7 calendar days; the table above is the same query run later.
 
The first run (2026-11-23 15:24 UTC) was started by hand; the first scheduled run was at 16:18 UTC. The third column of the per-day table counts runs that started at a scheduled minute (:03, :18, :33 or :48, with up to a minute of start delay); it is an approximation, because a run started by hand at such a minute is counted too. The counts equal the number of scheduled slots of each day: 8 on 23 November (hourly), 61 on 24 November (60 slots plus the run started by hand at 11:49), 96 on 25 and 27 November, 94 on 26 November (96 minus the two runs missed on purpose, see "Missed runs"), 96 on 28, 29 and 30 November, 94 on 1 December (96 minus the two runs missed on 2026-12-01 20:04 and 20:19, see "Missed runs") and 30 on 2 December up to the snapshot. No other scheduled run was missed; the extra runs on 28 November are the ones we started by hand for the drills. Scheduled runs exist on every UTC calendar day from 2026-11-23 to 2026-12-02 (10 calendar days); counted from the first scheduled run (2026-11-23 16:18 UTC) to the last run of the snapshot it is 8 days and 15 hours.
 
The runner stops at the first failed step, so every failed run has exactly one failed step row (the one exception is the run of 2026-12-01 19:49, whose runner died during `clean`, see "Missed runs"). 103 of the 776 runs had a failed step. Counts as of 2026-12-02 07:18 UTC:
 
| Step, exit code | Runs | Cause |
|---|---|---|
| validate 124 | 73 | missing index on `game.tournament_key`, see "Validate timeouts" |
| ingest 1 | 18 | network, see "Ingest failures from network problems"; the newest one (2026-11-30 18:19) was not investigated, the schedule carried on afterwards |
| ingest 124 | 3 | 2026-11-26 14:19 and 14:34: network (output not stored then); 2026-11-28 15:03: failed tournament list followed by the openings download, over the 300 s limit |
| ingest 2 | 1 | drill 1, wrong token (deliberate) |
| load 1 | 2 | 2026-11-24 21:19: `database is locked` while we ran `validate.py` and `monitor.py` by hand; 2026-11-28 12:34: `ModuleNotFoundError: No module named 'db'`, most likely a file in `src/` that was being edited at that moment; the next run succeeded |
| load 124 | 3 | 2026-11-28 10:34 and twice on 2026-12-01 (the last at 18:49), each time the 180-second timeout; cause unknown. On 2026-11-28 the `ingest` steps of the same hour took 47, 85 and 113 s instead of 1 to 35 s, so the machine or network was slow then; we did not check the 2026-12-01 runs |
| clean 1 | 2 | drill 2 (deliberate); 2026-11-27 14:18: `NameError: name 'GAME_INSERT' is not defined`, a half-applied edit of `clean.py`; the next run succeeded |
| clean 124 | 1 | drill 3 (deliberate) |
 
Every failed run stopped at its failed step and ran nothing after it; apart from the `validate` timeouts (fixed on 2026-11-27) the schedule carried on with complete runs afterwards, without manual repair.
 
Gaps between two successful `ingest` runs at the first `m5` tag: all at most 60 minutes except one of 120 minutes (2026-11-24 04:18 to 06:18, see "The source's memory"). The source's list always reached back at least 66 minutes, so that is the only gap it could not cover and the only time the pipeline could have lost data; what was lost is described there. Since then the longest gap between two runs is 45 minutes (2026-12-01, see "Missed runs").
 
### Missed runs
 
**Deliberate (2026-11-26).** We disabled the scheduled task `LichessPipeline` after its 11:34 UTC run (the `LichessMonitor` task stayed enabled) and enabled it again at about 12:15 UTC. The scheduled runs at 11:49 and 12:04 were missed.
 
Run log (`pipeline_run`): 11:34:01 (scheduled), then 12:15:15 (started by hand when the task was re-enabled), then 12:18:59 (scheduled). The first run after the gap fetched everything that was missed.
 
What `monitor.py` said:
- 12:10 UTC (monitor task, `logs/monitor.log`): `ALARM last_success`, last complete run 0.57 h ago (limit 0.5 h).
- After the recovery run: `ALARM gaps`, max gap 0.69 h (11:34 to 12:15, limit 0.4 h); `last_success` back to PASS. The gaps ALARM stays for 48 hours (the look-back window).
Completeness before and after (`src/completeness_report.py`, evaluated as of 12:35 UTC, when the 11:00 hour is due):
 
| Hour (UTC) | listed | finished | Hourly Bullet | with games | `monitor.py` completeness |
|---|---|---|---|---|---|
| 11:00, before (snapshot 12:14) | 19 | 5 | 1 | 0 | ALARM (5 < 8) |
| 11:00, after (snapshot 12:21) | 19 | 18 | 1 | 1 | PASS |
 
Row counts went from 1,640 to 1,653 tournaments and from 105,964 to 106,941 games (+977). The next run (12:18:59) added nothing. Nothing was lost because only one finish burst (:57) fell into the 41-minute gap, fewer than the 20 tournaments the source lists. No `WARN DATA GAP` was printed.
 
**Unplanned (2026-12-01).** The run log has no runs between 19:49 and 20:34 UTC, so the scheduled runs at 20:04 and 20:19 are missing (94 runs on that day instead of 96). The computer was running the whole time. `logs/pipeline.log` shows the cause: the run of 19:49 (run id `810b41a6`) logged the start of its `clean` step and nothing after it, no result and no timeout message, so the runner process itself died or was stopped while `clean` was running (we do not know why), and it left `data/pipeline.lock` behind. The scheduled runs at 20:04 and 20:19 (23:03:59 and 23:18:59 in the local time of the log header) then printed `RESULT: NOT STARTED, another run is in progress ... Exit 75` and ran nothing. Runs that exit with 75 write no row to `pipeline_run`, which is why the run log shows a gap and not two failed runs. The run at 20:34 found the lock older than 30 minutes, treated it as stale and ran normally, so the lock did what it is meant to do, including clearing itself, at the price of two lost slots. `monitor.py` reports it as `ALARM gaps  max gap 0.75h (2026-12-01 19:49 -> 20:34, limit 0.4h ...)`, and on 2026-12-02 about 07:30 UTC, the same output shows `PASS completeness  48/48 hours have >= 8 tournaments, every Hourly Bullet tournament has games` for a window that contains the gap, so no tournament or game was lost. This is the "two missed runs in a row" case of the schedule row above, this time not planned. We noticed the ALARM only when we ran `monitor.py` by hand on 2026-12-02: nobody is notified (section 5). The gaps ALARM stays in `monitor.py` until the gap leaves its 48-hour window.
 
### Fresh build and reproducibility
 
On 2026-12-02 we cloned the pushed repository from GitHub into a temporary folder, copied the landed raw data into it (1,175 raw files, 316 MB) and ran `python src/run_pipeline.py --skip-ingest --run-time 2026-12-02T07:52Z` twice with the same run time, deleting `data/lichess.db` before the second run. Both runs exited with code 0 (`RESULT: SUCCESS`; validate: 12 checks, 0 STOP, 0 WARN; 311,660 games, 368 quarantined records). A comparison of every table of the two databases (`EXCEPT` in both directions) found no difference (the same test on 2026-11-29, with 219,973 games, found none either):
 
```text
category_map       rows         0 /         0  only in first 0  only in second 0  OK
game               rows   311,660 /   311,660  only in first 0  only in second 0  OK
game_clean         rows   311,660 /   311,660  only in first 0  only in second 0  OK
opening            rows     3,334 /     3,334  only in first 0  only in second 0  OK
opening_line       rows     3,868 /     3,868  only in first 0  only in second 0  OK
player             rows    19,815 /    19,815  only in first 0  only in second 0  OK
player_alias       rows         0 /         0  only in first 0  only in second 0  OK
quarantine_game    rows       368 /       368  only in first 0  only in second 0  OK
tournament         rows     4,114 /     4,114  only in first 0  only in second 0  OK
tournament_clean   rows     4,114 /     4,114  only in first 0  only in second 0  OK
ALL TABLES IDENTICAL
```
 
`notebooks/m4_eda.ipynb` was executed on the fresh build (the database built by the second run) with `jupyter nbconvert --execute` and exited with code 0; the executed notebook was written without errors (only Jupyter's usual Windows warnings about the event loop and unencrypted local kernel traffic were printed).
 
### Drills
 
All times UTC, run by hand on 2026-11-28; `pipeline_run` rows are in `data/pipeline_log.db`.
 
**1. Credential failure.** First attempt at 13:52 with a wrong `LICHESS_API_TOKEN`: the run succeeded, because the public Lichess endpoints accept any token (`/api/tournament` returned 200, `/api/account` returned 401). We added a credential check against `/api/account` at the start of every ingest and repeated the drill at 17:41. Result: `[Auth Error] Authorization error 401: https://lichess.org/api/account`, `RESULT: FAILED at step ingest (exit 2)`, runner exit code 2. The log has one row for the run (`ingest`, exit code 2) and none after it.
 
**2. A step that fails.** At 13:53 we ran `run_pipeline.py --skip-ingest` with `PIPELINE_DRILL_FAIL_CLEAN=1`, which makes `clean.py` raise after `DELETE FROM game_clean`, inside its transaction. `clean` exited 1, the runner stopped and exited 1. The log has `load` (0) and `clean` (1), no `validate`. The database is unchanged: `count(*), sum(white_elo), sum(white_rating_diff)` of `game_clean` was `(181671, 340268816, 16217)` before and after, so the transaction was rolled back.
 
**3. A step that hangs.** At 13:54 we ran `run_pipeline.py --skip-ingest` with `PIPELINE_DRILL_TIMEOUT=clean=1` (the timeout of `clean` set to 1 second). Result: `clean TIMEOUT (exit 124)`, `Step timed out after 1s`, runner exit code 124. The log has `load` (0) and `clean` (124), no `validate`; the same three numbers as above before and after. Real timeouts happened as well: `validate` exit 124 in 73 runs (see "Validate timeouts"), `load` exit 124 in 3 runs and `ingest` exit 124 on network outages.
 
**4. Two runs at once.** At 18:21 we started a run in the background and, 8 seconds later, a second one. While the first was working, `data/pipeline.lock` existed (`pid=164664 started_at=2026-11-28T18:21:05`). The second run printed `RESULT: NOT STARTED, another run is in progress ... Exit 75` and exited with code 75. The first run finished with exit code 0 and removed the lock. `pipeline_run` has the four steps of the first run only (run_time 2026-11-28T18:21:05.58) and no row for the second.
 
**5. An old file re-loaded.** `src/drill_old_file.py` works on a copy of the database, so it leaves no row in `pipeline_run`; its output is the evidence. It re-loads `data/raw/tournaments/20261123T221859Z.json` (142 tournaments), 122 of which differ from the newer versions in the database (different `status` or `nb_players`), through the same guarded upsert `load.py` uses (`ON CONFLICT ... DO UPDATE ... WHERE excluded.retrieved_at > tournament.retrieved_at`). Output (run again on 2026-12-02):
 
```text
old file 20261123T221859Z.json: 142 tournaments, 122 differ from the newer version in the database
after re-loading the old file: 0 rows changed (expected 0)
control, same file stamped as newer: 122 rows changed (expected 122)
```
 
Result: 0 rows changed. The control loads the same records stamped as newer than everything: 122 rows changed, so the zero is the effect of the guard.
 
**6. Missed runs.** See "Missed runs" above (2026-11-26, two scheduled runs missed on purpose, `monitor.py` ALARM, data recovered; and the unplanned gap of 2026-12-01).
 
### Ingest that did nothing (2026-11-28)
 
The run at 12:49 UTC logged its `ingest` step as SUCCESS (exit code 0) although it landed no data: a copy-and-paste mistake had put the cleaning code into `src/ingest.py`, so the "ingest" step ran `clean`. `data/raw/tournaments` has no file for that run's time (files for 12:19:01, 12:34:01 and 12:53:21 exist), and `check_landed.py` found no other successful ingest run without a file (1 of the successful ingest runs, 26.7 s). We noticed it when the repository scan for SQL string concatenation reported cleaning code inside `src/ingest.py`, restored the file, and ran the pipeline by hand at 12:53 with a 12-hour overlap: nothing was left to download (in window 2, to download 0), so no data was lost.
 
Two design choices limited the damage: the false success moved the start of the next window forward by only one 15-minute run, and the 120-minute overlap covers more. Lesson: an exit code of 0 does not prove that a step did its work. `run_pipeline.py` now also checks that ingest landed a tournaments file and otherwise stops with exit code 3 (`ingest exited 0 but landed no tournaments file`).
 
### Validate timeouts (2026-11-26 and 2026-11-27)
 
`validate` ended with exit code 124 (its 120-second timeout) in 73 runs between 2026-11-26 10:48 UTC and 2026-11-27 10:03 UTC. In all of them `ingest`, `load` and `clean` had succeeded, so the database stayed up to date, but the 12 checks did not finish and none of those runs counts as a complete success. `monitor.py` raised `ALARM last_success` for that whole period; we did not look at it for about 16 hours because nobody is notified (section 5).
 
The run time of `validate` grew from day to day (all runs of the day):
 
| Day (UTC) | runs | average (s) | maximum (s) |
|---|---|---|---|
| 2026-11-23 | 9 | 1.2 | 2.0 |
| 2026-11-24 | 55 | 12.5 | 29.4 |
| 2026-11-25 | 93 | 47.1 | 72.8 |
| 2026-11-26 | 93 | 102.6 | 121.0 |
 
Every run from 12:33 UTC on 2026-11-26 took 102 to 121 s. The first timeout was at 10:48; from 13:19 to 17:48, 7 of the 17 runs that reached `validate` were killed; every run from 18:03 on was killed.
 
Cause: the check "finished tournaments have ingested games" ran one query per tournament over the `game` table, and `game.tournament_key` had no index, so for every finished tournament without games the whole table was scanned. The work is about (finished tournaments without games) x (games): 508 x 53,882 = 27 million rows read on 2026-11-24, 1,111 x 106,941 = 119 million on 2026-11-26, 1,447 x 138,862 = 201 million on 2026-11-27.
 
Fix: `CREATE INDEX IF NOT EXISTS idx_game_tournament ON game (tournament_key)` in `sql/schema.sql`, so a rebuild with `--skip-ingest` gets it too. `validate.py` now takes 6.9 s on 138,862 games with all 12 checks PASS, and the run at 2026-11-27 10:18 UTC finished all four steps successfully.
 
### Ingest failures from network problems (2026-11-24 to 2026-11-28)
 
As of 2026-11-28 20:40 UTC, 17 runs failed in `ingest` with exit code 1 and 3 more were killed by the 300-second step timeout (exit code 124). All are network problems between this computer and Lichess. Each stopped the run at `ingest`; the next runs completed all steps again. The computer reaches Lichess through Cloudflare WARP since 2026-11-24, because the university network blocks the connection (the first failure, 2026-11-24 05:18); WARP dropouts are the likely cause of the later ones, but we did not verify it. One more `ingest` failure (exit code 1) happened on 2026-11-30 18:19 UTC; we did not examine its cause.
 
| Pattern | Runs | Duration | What the log shows |
|---|---|---|---|
| Connection failed at once | 3 | 62 to 68 s | 2026-11-24 05:18, 2026-11-25 11:18 and 11:33. The retry waits alone add up to 62 s (2+4+8+16+32), so all five attempts failed immediately |
| Connect timeouts | 12 | 263 to 274 s | One failed request takes about 262 s to give up: five attempts of about 40 s plus 62 s of waiting. Tournament list failed in 7 runs, the credential check in 4 and, on 2026-11-28 16:33, the download of one game file (the list had arrived) |
| Connection reset by the remote host (WinError 10054) | 2 | 18 to 25 s | 2026-11-24 14:03 and 20:03. The ingest of that day did not catch this exception, so the step ended with a traceback; it now retries on any `requests` error |
| Killed by the step timeout (exit code 124) | 3 | 300 s | 2026-11-26 14:19 and 14:34 (the runner did not yet store the output of a killed step); 2026-11-28 15:03: the tournament list failed after about 262 s and the openings download that followed (its 24-hour cache had expired) ran into the 300-second limit; the output shows openings a, b and c downloaded |
 
`monitor.py` raised `ALARM last_success` whenever two runs in a row failed (limit 0.5 h). The next successful run fetched everything that was missed, because the window starts at the last successful ingest and downloads are de-duplicated by tournament id.
 
### Each monitor check shown to ALARM
 
| Check | How we made it fail | Output |
|---|---|---|
| last_success | Missed-run drill 2026-11-26 (task disabled after the 11:34 run); the monitor task logged it at 12:10 UTC | `ALARM last_success last complete run 04e3870f finished 0.57h ago (limit 0.5h)` |
| gaps | Same drill, after the recovery run; again for the unplanned gap of 2026-12-01 | `ALARM gaps max gap 0.69h (2026-11-26 11:34 -> 12:15, limit 0.4h, ...)` |
| completeness | `--now` set 20 minutes ahead during the drill, when the 11:00 hour had only 5 finished tournaments; again on 2026-11-28 with `--now` six hours ahead | `ALARM completeness 1/48 hours below 8 tournaments: 2026-11-26T11h=5`; `ALARM completeness 5/47 hours below 8 tournaments: 2026-11-28T18h=0, ...; 6 Hourly Bullet tournaments without games` |
| freshness | `--now` six hours ahead, 2026-11-28 | `ALARM freshness newest finished tournament 6.44h old (limit 1.5h), newest game 7.46h old (limit 4.0h)` |
 
Alarms we did not plan:
 
- `ALARM last_success` during the validate timeouts (intermittently from 2026-11-26 13:19 UTC, continuously from 18:03 UTC until the fix on 2026-11-27 at about 10:15 UTC, see above).
- `ALARM last_success` whenever two ingest runs failed in a row (for example 2026-11-25 11:18 and 11:33), because the last complete run was then older than 0.5 h.
- `ALARM gaps` for the 45-minute gap of 2026-12-01 (19:49 to 20:34 UTC), see "Missed runs".
- The first version of the completeness check alarmed in 17 consecutive monitor runs (2026-11-24, `logs/monitor.log` lines 136 to 234) because it expected an Hourly Bullet tournament in every hour and Lichess did not run one at 16:00. We changed it to count tournaments of any kind per hour (minimum 8) and to require games for every Hourly Bullet tournament that exists; the alarms stopped.
### monitor.py when we tagged `m5` (2026-11-29)
 
Run at 15:39 UTC, after the run of 15:33 UTC had completed all four steps:
 
```text
PASS  last_success     last complete run 96179d73 finished 0.07h ago (limit 0.5h)
PASS  gaps             max gap 0.26h (2026-11-28 05:48 -> 06:04, limit 0.4h, 198 runs since 2026-11-27 15:39)
PASS  completeness     48/48 hours have >= 8 tournaments, every Hourly Bullet tournament has games (2026-11-27T15:00:00Z .. 2026-11-29T14:00:00Z)
PASS  freshness        newest finished tournament 0.20h old (limit 1.5h), newest game 0.22h old (limit 4.0h)
4 checks | 4 PASS | 0 ALARM
```
 
### monitor.py before tagging `m5b` (2026-12-02)
 
Run on 2026-12-02 at about 07:30 UTC, after the run of 07:18 UTC:
 
```text
PASS  last_success     last complete run 052c9807 finished 0.19h ago (limit 0.5h)
ALARM gaps             max gap 0.75h (2026-12-01 19:49 -> 20:34, limit 0.4h, 190 runs since 2026-11-30 07:31)
PASS  completeness     48/48 hours have >= 8 tournaments, every Hourly Bullet tournament has games (2026-11-30T07:00:00Z .. 2026-12-02T06:00:00Z)
PASS  freshness        newest finished tournament 0.56h old (limit 1.5h), newest game 0.59h old (limit 4.0h)
4 checks | 3 PASS | 1 ALARM
```
 
The ALARM is the real gap of 2026-12-01 described under "Missed runs": the pipeline is healthy now (last success, completeness and freshness pass), but the gaps check keeps reporting a gap for as long as it lies inside its 48-hour look-back window. We left it as it is instead of changing the threshold to hide it.
 
### monitor.py on the day we tagged `m5b` (2026-12-03)
 
Run on 2026-12-03 at 13:24 UTC, four minutes after the last complete run:
 
```text
PASS  last_success     last complete run 4393e624 finished 0.07h ago (limit 0.5h)
ALARM gaps             max gap 0.75h (2026-12-01 19:49 -> 20:34, limit 0.4h, 190 runs since 2026-12-01 13:24)
PASS  completeness     47/47 hours have >= 8 tournaments, every Hourly Bullet tournament has games (2026-12-01T13:00:00Z .. 2026-12-03T11:00:00Z)
PASS  freshness        newest finished tournament 0.45h old (limit 1.5h), newest game 0.46h old (limit 4.0h)
4 checks | 3 PASS | 1 ALARM
```
 
The ALARM is still the gap of 2026-12-01 (19:49 -> 20:34 UTC, see "Missed runs"), which lies inside the 48-hour look-back window; it leaves the window at about 2026-12-03 19:49 UTC. No larger gap has appeared since the snapshot of 2026-12-02. The other three checks pass, and the completeness check covers the whole gap (47 hours, 2026-12-01 13:00 to 2026-12-03 11:00 UTC), so nothing is missing from the data.
 
## 5. What can still go wrong
 
- An outage during which more than 20 tournaments finish (roughly one to two hours, depending on the minute of the hour) loses the oldest ones for good; we detect it (`WARN DATA GAP`, completeness ALARM), we cannot repair it. It happened once, on the hourly schedule (see "The source's memory"); only tournaments we do not download games for were affected.
- If the computer is off or asleep nothing runs, and nothing can report it: `monitor.py` runs on the same machine. A second machine or an external heartbeat service would be needed. The task is also set not to start on battery power. On 2026-12-01 two scheduled runs were missed although the computer stayed on: the runner died during `clean` and left its lock behind (see "Missed runs"); why it died we do not know.
- Nobody is notified when `monitor.py` raises an ALARM; it only writes to `logs/monitor.log`. On 2026-11-26/27 the pipeline had no complete successful run for about 16 hours before we noticed, and the gaps ALARM of 2026-12-01 was noticed only when we ran the monitor by hand the next morning.
- The gaps ALARM stays on for 48 hours after a gap has been fully recovered, so it does not tell "still broken" from "was broken"; `last_success` and completeness are the checks that say whether data is missing.
- A step that exits 0 without doing its work is caught only for `ingest` (file check, exit code 3; see "Ingest that did nothing"); `load`, `clean` and `validate` are trusted on their exit codes.
- Step timeouts are fixed constants (ingest 300 s, load 300 s, clean 300 s, validate 120 s; load and clean were 180 s until 2026-12-02) and the work grows with the data. `validate` reached its limit after three days; `load` (20.4 s on average, 122.7 s at most) hit the old 180 s limit three times for reasons we did not find, `clean` (19.0 s on average, 153.0 s at most) came close to it; both limits are now 300 s, which at the current growth buys about two weeks for a slow run; and the slowest successful `ingest` took 240.4 s of its 300 s.
- The connection to Lichess depends on Cloudflare WARP because the university network blocks it; 18 ingest runs failed on network errors in the first week. A failed request takes about 262 s to give up (five attempts of about 40 s plus 62 s of waiting), which leaves 38 s of the 300-second step limit, so a second slow request in the same run exceeds it; the runner then stops and the next run catches up.
- The Lichess endpoints that list and export tournaments accept any token; a revoked token is noticed only through the `/api/account` check at the start of each ingest.
- A run whose runner dies leaves `data/pipeline.lock`; a lock older than 30 minutes is treated as stale, so up to two runs exit with 75 in the meantime, and those runs leave no row in the run log. This happened on 2026-12-01 (no power cut, cause unknown); it cost two scheduled runs and no data.
- The raw files are the only copy of the data (the source forgets), they are not backed up, and the repository holds only a sample.
- We download games only for tournaments whose name contains "Hourly Bullet"; the other tournaments exist as metadata only, and 346 tournaments seen only before they finished carry `stale_snapshot` in `tournament_clean` (their status is NULL).
- `monitor.py` thresholds (at least 8 finished tournaments per hour, freshness limits) come from a few days of observation; if Lichess changes its schedule they would raise false ALARMs.
 ### Drill switch: PIPELINE_DRILL_SERVING (off by default)
Set before running the pipeline to break the serving build on purpose and watch validate.py stop it:
`wrong_variant` (VARIANT "standard"), `delete_game` (removes one analysis game from serving_game),
`corrupt_summary` (n_games + 1 in one summary row), `corrupt_rating_sum` (sum_rating_diff + 1000).
Unset or empty = normal build. An unknown value fails the build. Run a clean build afterwards.