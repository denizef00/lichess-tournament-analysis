# Lichess Opening Outcomes Pipeline

## The question

We want to investigate which chess openings are associated with different game outcomes after accounting for the rating difference between the players and each player's color, and whether these patterns change across rating groups. We will first explore win rates and sample sizes by opening and rating band. We will then build a model that predicts game result using rating difference, color, and opening, with a time-based train/test split and a rating-only baseline to measure whether opening information adds predictive value. The results can show which openings perform differently from what rating alone would predict at different rating levels, providing evidence that can inform which openings to study for bullet chess.

## Data sources

Full details for each source are in `docs/sources.md`.

- Lichess recent finished tournaments (metadata, JSON) via the Lichess API.
- Lichess tournament games (bullet-speed arena tournaments, PGN export) via the Lichess API.
- Lichess chess-openings (ECO reference table, TSV) from `lichess-org/chess-openings`.

Data from lichess.org, released under CC0 1.0 (no attribution required, credited here anyway). A bounded sample of the raw data is committed to `data/raw/` so the repository can be inspected without an API token; the raw game files contain player usernames, which are not part of the analysis. Anyone with a Lichess token can regenerate or extend the data by running the pipeline.

## How to run

### 1. Ingest (M1): land the raw data

1. Clone the repository and enter it:
   ```bash
   git clone https://github.com/denizef00/lichess-tournament-analysis
   cd lichess-tournament-analysis
   ```
2. Create and activate a virtual environment:
   ```bash
   python -m venv .venv
   # Windows:  .venv\Scripts\activate
   # macOS/Linux:  source .venv/bin/activate
   ```
3. Install requirements:
   ```bash
   pip install -r requirements.txt
   ```
4. Create a Lichess API token at https://lichess.org/account/oauth/token (no special scopes needed).
5. Copy `.env.example` to `.env` and put your token in it:
   ```env
   LICHESS_API_TOKEN=your-token-here
   ```
6. Optional variables (defaults in brackets): `LICHESS_NAME_FILTER` [Hourly Bullet], `MAX_TOURNAMENTS` [50], `MAX_RETRIES` [5], `INGEST_OVERLAP_MINUTES` [120], `CONTACT_INFO` [student-project]. The normal way to run ingestion is `python src/run_pipeline.py` (see "Pipeline (M5)").
7. Run the ingestion from the repository root:
   ```bash
   python src/ingest.py
   ```
Each run creates new timestamped files under `data/raw/` and prints a run summary at the end (files, records, failures). Earlier files are never overwritten.

### 2. Build the database (M2)

The database is derived data and is not committed. From a fresh clone with landed raw data in `data/raw/` (the committed sample is enough, no API token needed), run from the repository root:

```bash
python src/load.py      # builds the database from scratch, or updates it; safe to run repeatedly
python src/checks.py    # runs the six checks against a temporary copy of the database
```

The database is written to `data/lichess.db` (ignored by git). `load.py` reads only `data/raw/` and never calls the API. It needs SQLite 3.37 or newer (STRICT tables); check with `python -c "import sqlite3; print(sqlite3.sqlite_version)"`.

### 3. Clean and validate (M3)

From a fresh clone with landed raw data, run from the repository root:

```bash
python src/load.py       # raw files -> M2 tables
python src/clean.py      # M2 tables -> cleaned layer (reads only the database; M2 tables are never modified)
python src/validate.py   # data-quality expectations: PASS / WARN / STOP per check
python src/test_stops.py # breaks a temporary copy once per check and confirms each one fires
```

`clean.py` is idempotent and atomic: it rebuilds the cleaned tables in one transaction, prints flag counts and the number of mapping rows loaded, and exits non-zero on failure. `validate.py` runs 18 checks (11 STOP, 7 WARN) since M6: the 6 STOP checks on the cleaned layer plus 5 STOP checks on the serving layer. It prints one PASS, WARN or STOP line per check; it exits non-zero if any STOP check fails. `test_stops.py` works on a temporary copy of the database and never touches the real one: it breaks each of the 6 STOP checks once (each exits 1 with STOP) and each of 3 WARN checks once (each exits 0 with WARN). To write a deliberately broken row it switches off SQLite CHECK constraints on the copy only, because the schema would otherwise reject the row before `validate.py` could see it. The profiling notebook is `notebooks/m3_profile.ipynb` (run it after `load.py`; it opens the database read-only). The serving checks are broken on purpose with PIPELINE_DRILL_SERVING (see docs/pipeline.md).

## Pipeline (M5)

    python src/run_pipeline.py                #fetch, load, clean, build serving layer, validate
    python src/run_pipeline.py --skip-ingest  # rebuild from landed raw data
    python src/monitor.py                     # is it healthy?

**Schedule:** every 15 minutes, Windows Task Scheduler on one team member's computer. The task definitions are committed in `ops/task_scheduler.xml` (pipeline) and `ops/monitor_task.xml` (monitor).

**When something fails:** the runner stops at the first failing step, exits with that step's code (124 = timeout, 75 = another run in progress) and records every step in `data/pipeline_log.db`. `monitor.py` runs separately and raises an ALARM for a stalled pipeline, missed runs, missing tournaments or stale data. Design, evidence and known weak points: [docs/pipeline.md](docs/pipeline.md).

Pipeline running on a schedule since 2026-11-23.

**Rebuilding.** `data/raw/` in the repository is a bounded sample; the raw files the pipeline landed so far are submitted as a zip. To rebuild everything from a fresh clone, unzip them into `data/raw/` and run `python src/run_pipeline.py --skip-ingest`; with the sample alone the build works but is small. The numbers in the Data Model, Data Quality and Exploration sections describe the sample as of M3 and M4; the database built by the pipeline has grown (see `docs/pipeline.md`).


## Serving layer (M6)

The pipeline builds three serving tables from the cleaned core, in one transaction, after `clean` and before `validate`. They apply the quality filter, the rating band, the local clock (Europe/Istanbul) and the coverage rules once, so questions are answered in milliseconds.

| Table | One row is... |
| :--- | :--- |
| `serving_game` | one cleaned game, with its local date and hour, rating band, Elo expectation and an `is_analysis_game` flag (excluded games stay, with a reason) |
| `serving_opening_band` | one opening in one rating band, over analysis games only, stored as additive parts (counts and sums) |
| `serving_day` | one local calendar day between the first and the last game, including days with no games, with an `is_valid_day` flag |

```text
game_resolved ───┐
tournament_named ┴──► serving_game ──┬──► serving_opening_band ◄── opening (eco, name)
                     1 row / game    │     1 row / opening / rating band
                                     └──► serving_day
                                           1 row / local calendar day
```

Design, evidence, plans, index costs and the failure drill of every STOP check: [docs/design.md](docs/design.md).

```bash
python src/run_pipeline.py --skip-ingest   # rebuilds core and serving layer, then validates
python src/measure.py                      # sizes, plans and times quoted in docs/design.md
python src/history_evidence.py             # evidence behind the history decisions
```

The diagnostics quoted in the design document (data gaps, empty hours, step durations) are in `scripts/`.


**Known data gap.** The ingest PC had no internet connection from 4 December (last good ingest 17:34 UTC) until 11 December (resumed 06:33 UTC). There is no successful ingest on 5-8 and 10 December, and the gap was not backfilled. Scheduled collection also only started on 23 November, so 10 October - 22 November is empty. `serving_day` keeps these days with `is_valid_day = 0` instead of dropping them, and `validate.py` warns when yesterday is not a valid day. Details and the gap table: [docs/design.md](docs/design.md), section 4.

## Repository structure

```text
├── README.md
├── .gitignore
├── .env.example          variable names with placeholder values
├── requirements.txt
├── ops/
│   ├── task_scheduler.xml   Task Scheduler task for the pipeline (every 15 minutes)
│   ├── monitor_task.xml     task for monitor.py (every 15 minutes)
│   ├── run_pipeline.bat     wrapper the task calls; appends output to logs/
│   └── run_monitor.bat
├── logs/                    run output (not committed)
├── data/
│   ├── raw/              landed raw data (committed sample, CC0)
│   │   ├── tournaments/  tournament list responses (JSON)
│   │   ├── games/        games per tournament (PGN)
│   │   └── openings/     ECO reference files (TSV)
│   ├── mappings/         name, category and identity decisions (CSV, committed)
│   ├── lichess.db        built database (not committed)
│   └── pipeline_log.db   run log (not committed)
├── figures/              figures written by notebooks/m4_eda.ipynb (M4)
├── notebooks/
│   ├── m3_profile.ipynb  M3 profiling, committed with outputs
│   └── m4_eda.ipynb      M4 exploratory analysis, committed with outputs
├── sql/
│   ├── schema.sql        M2 tables, STRICT, safe to run more than once
│   ├── clean_schema.sql  M3 cleaned layer and mapping tables
│   └── queries/          analytical queries
├── scripts/                 read-only diagnostics quoted in docs/design.md (M6)
│   ├── check_coverage.py    days and hours with games (data-gap table)
│   ├── check_hours.py       why local hours 7 and 19 are empty
│   └── check_durations.py   step durations of the last 24 hours
├── src/
│   ├── build_serving.py     builds the three serving tables in one transaction (M6)
│   ├── measure.py           read-only: every number in docs/design.md (M6)
│   ├── measure_index_cost.py  index costs on a copy of the database (M6)
│   ├── history_evidence.py  which tournament attributes changed between snapshots (M6)
│   ├── clean_config.py      thresholds and constants for cleaning and validation (M3)
│   ├── ingest.py            ingestion script (M1)
│   ├── db.py                connect() and shared helpers
│   ├── load.py              loader: raw files -> database
│   ├── checks.py            six checks against a temporary copy
│   ├── key_tests.py         key assumptions tested on the raw data
│   ├── clean.py             cleaned layer builder (M3)
│   ├── validate.py          data-quality expectations (M3, serving checks added in M6)
│   ├── test_stops.py        makes each cleaned-layer check fail once on a temporary copy (M3)
│   ├── run_pipeline.py      runs all steps as processes; run log, lock, timeouts (M5)
│   ├── monitor.py           checks from outside the pipeline (M5)
│   ├── completeness_report.py   tournaments per finish hour (M5)
│   ├── delay_report.py      delay and source-memory measurements (M5)
│   ├── run_log_summary.py   run log summary for docs/pipeline.md (M5)
│   └── drill_old_file.py    drill: re-load an old file on a copy of the database (M5)
└── docs/
    ├── design.md         serving layer design and evidence (M6)
    ├── sources.md        data source cards
    ├── cleaning_report.md  M3 cleaning and quality report
    ├── eda_report.md     M4 exploratory analysis report
    └── pipeline.md       pipeline design, operations, evidence (M5)
```

## Data Model

### ER diagram

```mermaid
erDiagram
    TOURNAMENT ||--o{ GAME : hosts
    PLAYER ||--o{ GAME : plays_white
    PLAYER ||--o{ GAME : plays_black
    OPENING |o--o{ GAME : classifies
    OPENING ||--|{ OPENING_LINE : has
    TOURNAMENT {
        INTEGER tournament_key PK
        TEXT source_id UK
        TEXT full_name
        TEXT starts_at
        TEXT finishes_at
        INTEGER max_rating
        INTEGER status
        TEXT retrieved_at
    }
    PLAYER {
        INTEGER player_key PK
        TEXT source_id UK
        TEXT retrieved_at
    }
    OPENING {
        INTEGER opening_key PK
        TEXT eco UK "unique together with name"
        TEXT name UK "unique together with eco"
        TEXT retrieved_at
    }
    OPENING_LINE {
        INTEGER opening_key PK, FK
        TEXT pgn PK
        TEXT retrieved_at
    }
    GAME {
        TEXT game_id PK
        INTEGER tournament_key FK
        INTEGER white_player_key FK
        INTEGER black_player_key FK
        INTEGER opening_key FK
        TEXT played_at
        TEXT result
        INTEGER white_elo
        INTEGER black_elo
        INTEGER white_rating_diff
        INTEGER black_rating_diff
        TEXT retrieved_at
    }
   QUARANTINE_GAME {
        INTEGER quarantine_id PK
        TEXT game_id
        TEXT reason
        TEXT raw_record
        TEXT retrieved_at
    }
```

`quarantine_game` is deliberately not linked to any table by a foreign key: it holds games that could not be loaded because no matching tournament or opening row exists.

`game` uses the Lichess GameId as its primary key because it is an event table, and the id is what identifies one game. `opening` is unique on `(eco, name)` together; `eco` alone is not unique.

`game.opening_key` is nullable: a game with no ECO/Opening tag has no opening recorded, which is a missing value, not a reference to an unknown entity. A game whose opening is given but missing from the reference table goes to `quarantine_game` (`unknown_opening`).

### Grain of every table

| Table | One row is... |
| :--- | :--- |
| `tournament` | one Lichess arena tournament (latest retrieved version) |
| `player` | one Lichess username |
| `opening` | one (ECO code, opening name) pair from the Lichess reference table |
| `opening_line` | one move sequence belonging to one opening |
| `game` | one finished game, identified by its Lichess GameId |
| `quarantine_game` | one game that could not be loaded, with the reason |
| `tournament_clean` (M3) | one tournament, same key and row count as `tournament` |
| `game_clean` (M3) | one game, same key and row count as `game` |

All tables are STRICT. Every table keeps `retrieved_at` (the landed file the row came from). Timestamps are ISO 8601 UTC text (`2026-10-08T11:55:37Z`).

### Decisions and findings

**Keys.** Entity tables (`tournament`, `player`, `opening`) have a surrogate `INTEGER PRIMARY KEY` and keep the source identifier as `NOT NULL UNIQUE` (tournament id, username, `(eco, name)`). `game` is an event table keyed on the Lichess GameId, which is what identifies one game. `opening_line` is keyed on `(opening_key, pgn)`.

Key tests run on the landed raw data:

| Test | Result |
| :--- | :--- |
| GameId unique after removing re-fetched copies | Held. 4539 game blocks in the raw files, 4539 distinct GameIds, 0 re-fetched copies. |
| Same GameId always has the same Result, WhiteElo, BlackElo, ECO, Opening | Held. 0 GameIds differ between copies (there are no copies in the committed sample, so this was trivially true). |
| `(eco, name)` repeated in the openings TSV | Did not hold as a key for the move sequence: 3865 distinct rows but only 3332 distinct `(eco, name)` pairs, and 266 pairs appear with more than one move sequence. This is why `opening_line` exists. |
| Same move sequence under more than one `(eco, name)` | Held. 0 sequences are shared, so `(opening_key, pgn)` is unique. |
| `(ECO, Opening)` pairs from games missing in the TSV | 4 of the 4152 games that carry an opening tag (0.10%). See Known issues. |
| Tournament ids (from game file names) missing from landed tournament files | 0 games. Every game's tournament is in a landed tournament file. |
| `played_at` inside the tournament's `starts_at..finishes_at` | Held. 0 games fall outside the window. |
| Usernames that differ only by case | Held. 1307 distinct usernames, 1307 case-insensitive. |
| Non-numeric WhiteElo / BlackElo, invalid Result | None found (0 and 0). |

The tests are in `src/key_tests.py`.

**Missing values.** A missing value in this source means "not recorded", never zero.
- `WhiteElo` / `BlackElo` that is `?` or not a number becomes `NULL`.
- `WhiteRatingDiff` / `BlackRatingDiff` with a leading sign (`+2`, `-11`) are converted to integers; anything that is not a number becomes `NULL`.
- A missing `WhiteBerserk` / `BlackBerserk` tag means no berserk (`0`), because Lichess only writes the tag when it is true.
- A missing or `?` ECO / Opening tag gives `opening_key = NULL`.
- Non-numeric values converted to `NULL` are counted in the run summary ("values cleaned").
- In the committed sample there were 0 non-numeric Elo or rating-change values, and 387 of 4539 games (8.5%) have no ECO / Opening tag, so their `opening_key` is `NULL`.

**Unknown references.** A game whose tournament id is not in any landed tournament file, or whose `(ECO, Opening)` is not in the openings table, is written to `quarantine_game` with a reason (`unknown_tournament`, `unknown_opening`, `bad_result`, `bad_timestamp`, `missing_player`) and its headers as JSON. It is never dropped silently and never crashes the load. Quarantining keeps the record visible and lets it be loaded later, once the missing tournament or reference row has been landed.

**Change over time.** We use type 1 (keep the latest version), decided by `retrieved_at`. Tournaments do change between fetches (status 10 created, 20 started, 30 finished, and `nb_players` grows), so the latest retrieved version wins. A Lichess user who renames their account will appear as a new player and split their history in two. The openings reference table can also change when Lichess updates it. M6 revisited this and kept type 1 for every attribute, with the evidence from the raw snapshots in `docs/design.md`, section 3.

**Known issues.**
- `white_rating_diff` / `black_rating_diff` are the rating change after the game. They are stored but must not be used as model features in the modelling milestone (M7) (leakage).
- Games exist for only 7 of the 278 tournaments, all bullet-speed arenas (Hourly Bullet, UltraBullet, Atomic, Chess960 and ≤2000 Bullet).
- The tournament id is not in the PGN headers; it comes from the game file name (`<tournament_id>_<timestamp>.pgn`).
- Usernames are stored in `player.source_id` and in the raw files; they are not used in the analysis.
- Games without an opening (`opening_key IS NULL`) are excluded from opening-level analysis.
- 4 of 4539 games (0.09%) are quarantined as `unknown_opening`. Three carry `Indian Defense: Budapest Defense...` (ECO A51/A52) while the reference table lists the same opening as `Indian Defense: Budapest Gambit...`; one carries `French Defense: Classical Variation, Burn Variation` with ECO C11, while the reference table lists that name under C13. We suspect the game labels and the reference table use different naming versions; this is a guess, not verified. The 4 games stay quarantined in M3 (see `docs/cleaning_report.md`).
- 387 games (8.5%) have no opening: all 338 Atomic and Chess960 games, plus 49 Standard games. The missing openings in the Atomic and Chess960 games look structural (those variants have no ECO openings); the cause for the 49 Standard games is unknown. M4 found that none of these 49 Standard games was won by White (0 of 49), so the opening-level analysis is conditioned on a game having a recorded opening (see `docs/eda_report.md`, finding F-02).
- The committed sample contains no re-fetched game copies, so "latest retrieval wins" is not exercised by real game data. `checks.py` and the tournament files (the same tournament appears in several snapshots with different status) cover it instead.
- Records counted but not stored: a tournament without a start time, a game without a GameId and an openings row with an empty field are counted in the run summary but have no row in `quarantine_game` (none occurred in the sample).

## Data Quality

The raw data is well-formed (no negative or sentinel values, no duplicate players or tournaments; 23 explicit checks found nothing), but profiling found snapshot and coverage problems. 116 tournaments were captured before they ended and never refreshed (`stale_snapshot`), so their status and `nb_players` are set to `NULL`; `nb_players` is a final count only for the 40 finished tournaments, 122 more are marked `not_final`, and 199 tournaments have no `max_rating` because they have no rating cap. Unusual ratings and large rating changes are flagged and kept, never deleted, and the 55 games whose movetext holds only the result token get `moves = NULL` (`no_moves_played`). The cleaned layer (`tournament_clean`, `game_clean`) keeps the raw value, the cleaned value and a flag for every value cleaning can change, has exactly the same rows as the raw tables (278 and 4,535), and imputes nothing. No identity or category merges were needed, so `data/mappings/*.csv` hold only their header rows. At M3 `validate.py` (10 checks) passed with 0 STOP and 1 WARN (33 finished tournaments have no games), and every check was made to fire once on a temporary copy; the M5 version has 12 checks and no permanent WARN (see `docs/pipeline.md`), and the M6 version has 18.

Full findings, flag dictionary and limitations: `docs/cleaning_report.md`. To rebuild and check everything from a fresh clone, see "3. Clean and validate (M3)" above.

## Exploration (M4)

![White win rate by opening](figures/fig1_headline_opening_winrates.png)

We explored the cleaned layer (Standard variant, finished tournaments, opening recorded: 4,148 of 4,535 games) through a read-only database connection. After requiring at least 30 games per opening, 25 of 611 openings remain (1,312 games); their White win rates range from 0.333 to 0.661, but the two highest (`Queen's Pawn Game: Modern Defense` and `Englund Gambit`) were also played with the largest average White rating edge (about +120 Elo), and across the 25 openings mean rating difference and White win rate correlate at r = 0.69, so the raw ranking largely reflects the rating mix (exploratory). Rating difference itself is strongly associated with White's result (r = 0.44, Spearman 0.45), with the same size in each rating band. A comparison of two openings (`Englund Gambit` vs `Horwitz Defense`) gives +7.6 percentage points with a 95% cluster-bootstrap interval of −10.0 to +24.9, so we see no evidence of a difference. All findings are exploratory, and the data cover only five tournaments on two days, so nothing can be said about time of day. Full report: [docs/eda_report.md](docs/eda_report.md). To reproduce everything from a fresh clone with landed raw data (the notebook opens the database read-only and writes all seven figures to `figures/`):

```bash
python src/load.py
python src/clean.py
python src/validate.py
jupyter nbconvert --to notebook --execute --inplace notebooks/m4_eda.ipynb
```

## Analytical query

File: `sql/queries/white_win_rate_by_opening.sql`

```sql
-- Question: which openings have the highest white win rate, among openings with at least 30 games?
-- Result grain: one row per opening (eco, name).
-- Each game is counted once at its own grain (one row in game); the join to opening is
-- many-to-one, so it cannot duplicate games. Games without an opening (NULL) drop out of the
-- inner join on purpose.
SELECT o.eco, o.name,
       COUNT(*) AS games,
       ROUND(AVG(g.result = '1-0'), 3) AS white_win_rate
FROM game g
JOIN opening o ON o.opening_key = g.opening_key
GROUP BY o.opening_key
HAVING COUNT(*) >= 30
ORDER BY white_win_rate DESC;
```

Output:

```text
eco  name                                              games  white_win_rate
A40  Queen's Pawn Game: Modern Defense                56   0.661
A40  Englund Gambit                                   52   0.654
C41  Philidor Defense                                 37   0.649
A00  Saragossa Opening                                48   0.604
A01  Nimzo-Larsen Attack                              45   0.600
A40  English Defense                                  32   0.594
A40  Horwitz Defense                                  71   0.577
A00  Hungarian Opening                                54   0.574
B01  Scandinavian Defense: Mieses-Kotroc Variation    44   0.568
A00  Mieses Opening                                   47   0.532
```

First 10 rows, only openings with at least 30 games. These are raw win rates for white: they do not account for the rating difference between the players, which is what the model in M7 will do. The exploration in M4 shows that the rating mix explains much of the spread in these raw rates (see "Exploration (M4)").

## Status

Status: M6 — serving layer built by the pipeline since 2026-12-12; design justified in docs/design.md.

## Team

- Deniz Efe Doğan (230717061), GitHub: denizef00
- Sudenaz Yönezer (230717025), GitHub: Sudenazyonezer
