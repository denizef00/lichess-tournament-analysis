# Serving Layer Design — Lichess tournament analysis

> Status: final
> Numbers in sections 2 and 4 come from `src/measure.py` and `src/measure_index_cost.py`;
> refresh them from the fresh `--skip-ingest` build on submission day.

## 1. The questions

All five questions come from the M4 notebook (`notebooks/m4_eda.ipynb`). The M7 question is not decided yet; `serving_game` carries the per-game fields a model would need (Elo, rating difference, rating band, local hour, opening).

| # | Question (plain words) | Core query today | Asked how often, by whom | Rules the core query repeats |
|---|---|---|---|---|
| Q1 | Which openings give White the best results? | `SQL_OPENING_SUMMARY` (notebook): `game_resolved` ⋈ `tournament_named` ⋈ `opening`, grouped by opening, `HAVING COUNT(*) >= 30` | Once per report, by the team | filter · coverage (n ≥ 30) |
| Q2 | Do the openings behave differently for weaker and stronger players? | `SQL_CLEAN_GAMES` (notebook), then `pd.cut` on the mean pair Elo in pandas | Once per report, by the team | filter · rating band (bins in Python) · coverage (n ≥ 15 per cell) |
| Q3 | When during the day are games played, and does White's result change with the hour? | `SQL_CLEAN_GAMES`, then UTC → Europe/Istanbul in pandas, grouped by local date and hour | Once per report, by the team | filter · clock · coverage (partial days) · calendar (local day) |
| Q4 | Does an opening score better or worse than the Elo gap alone predicts? | `SQL_CLEAN_GAMES`, then the Elo expected score per game in pandas, summed per opening | Once per report, by the team | filter · Elo formula · coverage (n ≥ 30) |
| Q5 | Are two openings really different once players are accounted for? | `SQL_CLEAN_GAMES` for two openings, then a cluster bootstrap on (tournament, player), 2,000 resamples (notebook section 2.7) | Once per report; the bootstrap needs one row per game | filter · rating band · resolved player keys |

The five rules, and where the build applies them now:

| Rule | Where it was repeated | Applied once in `build_serving.py` as |
|---|---|---|
| Quality filter (variant `Standard`, status 30, `status_flag`, `opening_key_flag`, `moves_flag` all trusted) | every query, as a five-line `WHERE` | `serving_game.is_analysis_game` and `exclusion_reason` (excluded games stay in the table) |
| Clock | pandas, `Europe/Istanbul` | `serving_game.local_date`, `local_hour`, converted in Python with `zoneinfo` (never `+3 hours` in SQL) |
| Coverage | `HAVING COUNT(*) >= 30`, `MIN_GAMES_SUBGROUP = 15`, partial days checked by eye | `serving_opening_band.is_reportable_subgroup` (≥ 15 games), `serving_day.is_valid_day` (≥ 18 of 24 local hours have games). Nothing is dropped. |
| Calendar | pandas `local_date`, `local_hour` | `serving_day`: one row per local day, including days with no games |
| Entity history | not handled; one snapshot per entity | see section 3 |

## 2. The design

```
game_resolved ───┐
tournament_named ┴──► serving_game ──┬──► serving_opening_band ◄── opening (eco, name)
                     1 row / game    │     1 row / opening / rating band
                                     └──► serving_day
                                           1 row / local calendar day
```

| Table | Grain (one sentence) | Built from | Rebuilt |
|---|---|---|---|
| `serving_game` | One row per cleaned game. | `game_resolved`, `tournament_named` | every run, one transaction (drop, create, insert, index) |
| `serving_opening_band` | One row per opening per rating band, over analysis games only. | `serving_game`, `opening` | same transaction |
| `serving_day` | One row per local calendar day between the first and the last game, including days with no games. | `serving_game` | same transaction |

| Column | Table | Additive / semi-additive / non-additive | Stored with |
|---|---|---|---|
| `n_games` | opening_band, day | additive | — |
| `white_wins`, `draws`, `black_wins` | opening_band | additive | — |
| win rate, draw rate, White expected score | not stored | non-additive | computed from `white_wins`, `draws`, `n_games` |
| `sum_rating_diff`, `n_rating_diff` | opening_band | additive | mean rating difference = sum / count (not stored) |
| `sum_elo_expected`, `sum_elo_var` | opening_band | additive | `n_rating_diff` |
| `white_score`, `elo_expected`, `rating_diff` | game | additive per game | — |
| `white_elo`, `black_elo` | game | non-additive (a level; averaged only with a count) | — |
| `n_hours_with_games` | day | non-additive (distinct count, cannot be summed over days) | `is_valid_day` is derived from it |
| `is_reportable_subgroup`, `is_valid_day`, `is_analysis_game` | opening_band, day, game | flags, not summable | `n_games`, `n_hours_with_games`, the trusted flags |

Rules applied in the build: quality filter, rating band (bins 1600 and 1900, `unknown` when an Elo is missing), clock (Europe/Istanbul), Elo expected score, coverage (subgroup size, valid day). The constants are copied from the M4 notebook so the numbers match M4.

### Star or not

No star. Every question is answered by one of the three serving tables (the query for each is in `src/measure.py`, same names as above). What a star would add here:

- `dim_opening` would hold `eco` and `name` for 3,334 openings. The only question that slices by opening attributes needs just these two columns, and they sit in `serving_opening_band` (3,576 rows).
- `dim_player` would hold nothing: the `player` table has only `source_id`. Q5 uses the player key as a bootstrap cluster, not as something to slice by.
- `dim_tournament` would carry `variant` and `status`, which are used once, in the filter, and the filter is applied in the build.
- `dim_date`: Q3 groups by local date and hour only. No question uses weekday names, holidays or seasons, and `serving_day` already holds the local calendar with its coverage flag.

We would build a star when: a question slices by a player attribute (title, country; needs a new source); a question slices by tournament attributes such as time control (`clock_limit`, `clock_increment`), for example if the M7 model uses them; a question needs Turkish holidays or event days; or the table grows enough that repeating `opening_name` per row costs real space (see the 100× paragraph in section 4).

## 3. History

| Entity | Attribute | Type 1 / 2 | Why |
|---|---|---|---|
| opening | `eco`, `name` | type 1 | `(eco, name)` is the identity (`UNIQUE`). A renamed opening would be a new row, so there is nothing to overwrite. |
| player | `source_id` only | not applicable | No descriptive attribute is stored. `player_alias` has 0 rows, so no identity has been merged. |
| tournament | `full_name`, `starts_at`, `finishes_at`, `minutes`, `clock_limit`, `clock_increment`, `variant`, `max_rating` | type 1 | Never changed in any of the 5,536 tournaments seen in more than one snapshot (evidence below), so there is nothing to version. |
| tournament | `status`, `nb_players` | type 1 | They change while a tournament runs. The last snapshot wins, earlier values are in-progress states, and the analysis only uses finished tournaments (`status = 30`, `status_flag = 'ok'`). 750 tournaments are flagged `stale_snapshot`. |
| game | all columns | no history | A game is an event; its facts do not change. |

No type 2 dimension is built, so the six requirements of section 4.2 of the assignment do not apply.

### Evidence of change

`src/history_evidence.py` reads every landed tournament snapshot (`data/raw/tournaments/*.json`, one file per ingest run) and, for each tournament id that appears in more than one snapshot, checks whether an attribute ever had a different value. Result:

| Item | Value |
|---|---|
| Snapshots read | 1,096 |
| Tournaments seen | 5,965 |
| Seen in more than one snapshot | 5,536 (5,355 of them in five or more) |

| Attribute | Tournaments whose value changed |
|---|---|
| `fullName`, `variant`, `minutes`, `clock.limit`, `clock.increment`, `startsAt`, `finishesAt`, `maxRating` | 0 of 5,536 each |
| `status` | 5,245 of 5,536 |
| `nbPlayers` | 5,310 of 5,536 |

Most common `status` paths, first seen to last seen: 10→20→30 for 4,847 tournaments, 10 only for 248, 10→20 for 247, 10→30 for 127, 30 only for 40, 20→30 for 24. Example (tournament `QcelQkiF`): status 10 with 2 players, then 10 with 3 players, then status 30 with 80 players.

What this means:

- The configuration of a tournament (name, variant, time control, start, finish, rating cap) never changes, so it needs no history.
- `status` and `nbPlayers` change because the same tournament moves from created to started to finished, and its player count grows. These are the stages of one tournament, not corrections of an old value. We keep the last snapshot (type 1): the earlier values describe an unfinished tournament, and no question uses them.
- 495 tournaments (248 + 247) were last seen as created or started and never as finished. The clean step flags them `stale_snapshot`, and the quality filter leaves them out of the analysis.
- We would switch `status` and `nbPlayers` to type 2 if a question needed their path over time, for example "how quickly do tournaments fill up". The versions would come from the snapshot time in the file name (`valid_from`), with an error of up to one ingest interval (15 minutes normally, longer during the December outage).
- The script reads the raw files as they are now, while the database was loaded earlier, so counts such as 5,965 tournaments (raw) and 5,882 (database), or 495 and 750 stale snapshots, differ slightly. Re-run both on submission day.

### Changes of identity

None found. The tournament `id` is the source key, and no tournament changed `fullName` or `variant` under the same id (0 of 5,536). Players have no descriptive attributes and `player_alias` has 0 rows, so no two player ids were merged. If an id ever changed its name or variant, we would treat it as a new entity and keep the old row, so a reader sees a new `tournament_key` instead of a silent rewrite.

## 4. Physical design

### Size and growth

From `src/measure.py`, run on 12 Dec (output pasted at the end of this section; refresh on submission day):

| Item | Value |
|---|---|
| Database file | 776.4 MB |
| `game`, `game_clean`, `serving_game` | 449,577 rows each |
| `tournament`, `tournament_clean` | 5,965 rows each |
| `serving_opening_band`, `serving_day` | 3,576 rows, 66 rows |
| Growth | 35,313 games per valid day (average over 10 valid days) |
| 100× of the largest table | 44,957,700 rows, reached in about 1,260 days (3.5 years) |

Data gaps, from `pipeline_log.db` and `serving_day`:

| Period (local dates) | What happened |
|---|---|
| 10 Oct – 22 Nov | Games exist only for 8 and 9 Oct (early M1 runs). The scheduled collection started on 23 Nov. |
| 4 Dec | The home PC lost its connection. The last good ingest was at 17:34 UTC; only 15 of 24 local hours have games. |
| 5 – 10 Dec | No internet. One successful ingest, at 18:03 UTC on 9 Dec (UTC date in the log). Tournaments are listed for 5 and 10 Dec but no games were fetched; 6–8 Dec have no rows at all. No backfill happened (the ingest overlap is 120 minutes). |
| 11 Dec | Ingest resumed at 06:33 UTC; the early hours of the day are missing (15 of 24 local hours). |

Growth is averaged over valid days only, so the outage does not lower it. `serving_day.is_valid_day` marks the affected days; they stay visible in the table.

Hours 7 (every day) and 19 (some days) are empty on normal days. `check_hours.py` shows that no "Hourly Bullet Arena" starts in local hour 7 on the ten normal days, and in hour 19 a "Daily Bullet Arena" replaces it on 7 of 10 days. The ingest only downloads games of tournaments named "Hourly Bullet", so these are structural gaps, not outages. Q3 therefore describes Hourly Bullet games only.

### Questions and plans

Median of 5 runs, from the `measure.py` output below, with the Q5 index in the build:

| Question | Plan | Time (ms) |
|---|---|---|
| Q1 opening win rate (n ≥ 30) | SCAN `serving_opening_band` USING INDEX (primary key) · TEMP B-TREE for GROUP BY and ORDER BY | 7.0 |
| Q2 opening by rating band | SCAN `serving_opening_band` USING INDEX (primary key) | 10.3 |
| Q3 volume by local hour (valid days) | SCAN `serving_game` · SEARCH `serving_day` USING INDEX (primary key) · TEMP B-TREE for GROUP BY | 333.7 |
| Q4 White score vs Elo expectation | SCAN `serving_opening_band` USING INDEX (primary key) · TEMP B-TREE for GROUP BY | 6.8 |
| Q5 games of two openings | SEARCH `opening` USING COVERING INDEX (eco, name) · SEARCH `serving_game` USING INDEX `idx_serving_game_opening` | 95.0 |

`SCAN` reads every row of the table. `SEARCH … USING INDEX` jumps to the matching rows. `USE TEMP B-TREE` means SQLite sorts or groups in a temporary structure. Q1, Q2 and Q4 read the 3,576-row aggregate, so they stay in milliseconds whatever the number of games. Q3 must read all games of the valid days. Timings vary from run to run: the same Q3 took 247–334 ms across our runs, and this run was made on the live database while the pipeline keeps writing to it, so compare them as orders of magnitude.

### Indexes

Measured on a copy of the database taken when it held 439,605 games, three builds per variant (`src/measure_index_cost.py`), file size after `VACUUM`. In the live database (449,577 games, not vacuumed, pipeline running) Q5 with the index takes 95 ms, against 162–169 ms for the scan before.

| Index | For query | Plan before → after | Time before → after | Build time and size, without → with | Decision |
|---|---|---|---|---|---|
| `idx_serving_game_opening (opening_key)` | Q5 | SCAN `serving_game` → SEARCH `serving_game` USING INDEX | 168.6 → 50.0 ms | 24.0 → 22.3 s; 752.8 → 757.6 MB (+4.8 MB) | kept |
| `idx_serving_game_day (local_date, local_hour, is_analysis_game, result)` | Q3 | SCAN → SCAN USING COVERING INDEX | 252.7 → 174.3 ms | 24.0 → 23.7 s; 752.8 → 764.3 MB (+11.5 MB) | removed |

Reading the numbers:

- **Q5 index kept.** It turns a full scan into a lookup by opening, 3.4× faster, for +4.8 MB. The build time difference is smaller than the run-to-run spread (baseline runs 23.4–24.4 s, with-index runs 21.6–22.3 s; the baseline ran first, on a cold copy), so we claim no measurable build cost. The index is created after the `INSERT`, in the same transaction. The scan cost of Q5 grows with the table; the lookup grows with the number of games of the two openings.
- **Q3 index removed.** The covering index is still a scan of every valid-day row (about 80 % of the table), only narrower: 1.45× faster for +11.5 MB, more than twice the Q5 index cost for a smaller gain. Q3 is asked once per report, and 250–330 ms is acceptable. The timings carry noise: the same Q3 query measured 252.7 ms and 296.1 ms in two variants where its plan did not change.
- Q1, Q2 and Q4 use no index beyond the primary key: 7–10 ms on 3,576 rows.
- We would change our mind on Q3 when its time passes about 2 s (about 6× today's data) or when it becomes a dashboard query.

### The storage choice

SQLite fits now: one writer (the pipeline, every 15 minutes), 776 MB, 449,577 games; the full pipeline takes about two minutes and the serving build 24 s, and the questions answer in 7–10 ms (aggregate), about 95 ms (indexed lookup of two openings) and 330 ms (full scan of the valid-day games). At 100× (about 45 million games, roughly 78 GB if the file grows linearly; extrapolated, not measured) Q3 would take about 33 s if its time grows linearly with rows, and Q5 about 10 s, because its time grows with the games of the two openings. At that size we would move the game-level table to a columnar store (Parquet queried with DuckDB) or pre-aggregate it by local day and hour. Q1, Q2 and Q4 would stay fast: `serving_opening_band` grows with the number of distinct openings × 4 bands, not with the number of games. We did not build the synthetic 100× copy.

### Views or tables

- `serving_game`: a table. A view would re-run the join and the three Python functions over 449,577 rows on every query, and cannot be validated before someone reads it.
- `serving_opening_band`: a table, because it is the small aggregate that makes Q1, Q2 and Q4 cost milliseconds, and the validation step checks it against the core.
- `serving_day`: a table, because its coverage flag must be fixed at build time and checked by `validate.py`.

The M3 views (`game_resolved`, `tournament_named`) stay views: they are thin joins over the core.

### measure.py output

Output of `python src/measure.py` after `python src/run_pipeline.py --skip-ingest`, 12 Dec (refresh on submission day):

```
SQLite 3.50.4 | lichess.db: 776.4 MB
  category_map                           0 rows
  game                             449,577 rows
  game_clean                       449,577 rows
  opening                            3,334 rows
  opening_line                       3,868 rows
  player                            25,298 rows
  player_alias                           0 rows
  quarantine_game                      533 rows
  serving_day                           66 rows
  serving_game                     449,577 rows
  serving_opening_band               3,576 rows
  tournament                         5,965 rows
  tournament_clean                   5,965 rows
  index idx_game_tournament on game
  index idx_serving_game_opening on serving_game

Growth: 10 valid days of 66 local days in serving_day
  games per valid day: 35,313
  largest table: game with 449,577 rows
  100x (44,957,700 rows) is reached in about 1,260 days (3.5 years)

Q1 opening win rate (n >= 30)
  plan: SCAN serving_opening_band USING INDEX sqlite_autoindex_serving_opening_band_1 | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  rows: 819
  time: 6.96 ms (median of 5)

Q2 opening by rating band
  plan: SCAN serving_opening_band USING INDEX sqlite_autoindex_serving_opening_band_1
  rows: 3,576
  time: 10.34 ms (median of 5)

Q3 volume and win rate by local hour (valid days)
  plan: SCAN s | SEARCH d USING INDEX sqlite_autoindex_serving_day_1 (local_date=?) | USE TEMP B-TREE FOR GROUP BY
  rows: 23
  time: 333.70 ms (median of 5)

Q4 White score vs Elo expectation by opening
  plan: SCAN serving_opening_band USING INDEX sqlite_autoindex_serving_opening_band_1 | USE TEMP B-TREE FOR GROUP BY
  rows: 819
  time: 6.76 ms (median of 5)

Q5 games of two openings (bootstrap input)
  plan: SEARCH o USING COVERING INDEX sqlite_autoindex_opening_1 (eco=? AND name=?) | SEARCH s USING INDEX idx_serving_game_opening (opening_key=?)
  rows: 12,952
  time: 94.96 ms (median of 5)
```

## 5. Validation

| Check | Level | What it caught when we broke the build on purpose | Runner exit code |
| :--- | :--- | :--- | :---: |
| `serving_game` row count equals `game_clean` | `STOP` | `delete_game`: 7,768 vs. 7,769 | `1` |
| Every cleaned game appears once in `serving_game` | `STOP` | `delete_game`: 1 missing, 0 duplicated. The duplicate half cannot be broken on its own: `game_id PRIMARY KEY` rejects duplicate rows during build (`ROLLBACK`). This check acts as a second safeguard | `1` |
| `SUM(n_games)` equals analysis games in `serving_game` | `STOP` | `corrupt_summary`: 7,341 vs. 7,340. Passed on `wrong_variant` and `delete_game` because the summary is derived from a broken `serving_game` | `1` |
| Analysis games equal the core recomputation | `STOP` | `wrong_variant`: serving 0 vs. core 7,340. `delete_game`: 7,339 vs. 7,340 | `1` |
| `SUM(sum)/SUM(count)` `rating_diff` equals core mean | `STOP` | `corrupt_rating_sum`: actual 16,174 vs. expected 15,174. Also caught it in `wrong_variant` and `delete_game` | `1` |
| Yesterday is a valid serving day | `WARN` | No fault-injection drill; informational only. Currently no rows for `2026-12-11` (ingest gap) | `0` |

Because we do not use a star schema or Type 2 SCD, the "record without its dimension row" and "one current version per entity" checks do not apply.

## 6. What this design doesn't handle

| Need | What happens | Evidence / reason |
|---|---|---|
| Q3 and Q5 at 100× | Both scan or look up in `serving_game`. Q3 would take about 33 s and Q5 about 10 s, if time grows linearly with rows (extrapolated, not measured). | Today: Q3 333.7 ms, Q5 95.0 ms on 449,577 games (section 4). |
| Full rebuild every 15 minutes | The build takes about 24 s now. If it grows linearly, it reaches the runner's 120 s step timeout at about 5× today's rows (roughly 50 more valid days at 35,313 games per day), and at 100× it would take about 40 minutes, longer than the schedule. | `build_serving.py` drops and recreates `serving_game` every run; step timeout in `run_pipeline.py`. |
| Questions about one player | Not served. `serving_game` carries resolved player keys, but there is no player table with attributes, and no per-player aggregate. | `player` has only `source_id`; `player_alias` has 0 rows. |
| Slicing by time control or tournament attributes | Not served. `clock_limit`, `clock_increment` and tournament names are not carried into the serving tables. | The M4 questions never needed them; the star paragraph says when we would add them. |
| Hours 7 and 19, and the December outage | Gaps in the data, not repaired by the design. `serving_day` marks the outage days with `is_valid_day = 0`; hours 7 and 19 stay empty. Q3 describes Hourly Bullet games only. | `check_hours.py`; the gap table in section 4. |
| The coverage threshold (18 of 24 hours) | Tuned to the Hourly Bullet schedule. A different tournament filter or a different schedule needs a new threshold. | Normal days have 20-23 hours with games, partial days at most 15. |
| History of `status` and `nbPlayers` | Only the last snapshot is kept (type 1). | Section 3. |
| Repeated text per game | `serving_opening_band` repeats `opening_name` and `eco` per band. This costs little today (3,576 rows) but is the first thing a `dim_opening` would remove. | Section 2, star paragraph. |

**What we would change first:** a per-day, per-hour aggregate table for Q3 (`one row per local date and local hour`, with `n_games`, `white_wins` and the same additive parts as `serving_opening_band`). It makes Q3 independent of the number of games and also lets the build skip rescanning old days. Second, an incremental build for `serving_game` (only new games), but only together with a check that the result equals a full rebuild, as the assignment requires.