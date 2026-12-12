"""build_serving.py - rebuilds the serving layer from the cleaned core tables.

Pipeline step: runs after clean and before validate, as its own process.
Drops and recreates every serving table inside ONE transaction, so a failure
leaves the previous version in place.

Serving tables:
  serving_game          one row per cleaned game
  serving_opening_band  one row per opening per rating band (analysis games)
  serving_day           one row per local calendar day, with its coverage flag

Rules applied once, here (the M4 notebook repeated them in every query):
  - quality filter  -> serving_game.is_analysis_game + exclusion_reason
  - rating band     -> serving_game.rating_band (same bins as the M4 notebook)
  - the clock       -> serving_game.local_date / local_hour (Europe/Istanbul)
  - Elo expectation -> serving_game.elo_expected
  - small subgroups -> serving_opening_band.is_reportable_subgroup
  - coverage        -> serving_day.is_valid_day (enough local hours have games)
Nothing is dropped silently: excluded games stay in serving_game with a reason.
"""
import argparse
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import os

from db import connect  # ASSUMPTION: adjust this line to the real db.py API

# Same values as the M4 notebook ("M4 GLOBAL PARAMETERS"), so the numbers match M4.
VARIANT = "Standard"
STATUS_FINISHED = 30
LOCAL_TZ = ZoneInfo("Europe/Istanbul")  # the clock rule: convert in Python, never '+3 hours' in SQL
FLAG_OK = "ok"
RATING_BIN_1 = 1600
RATING_BIN_2 = 1900
LABEL_LOW = "<1600 (Lower)"
LABEL_MID = "1600-1899 (Mid)"
LABEL_HIGH = "1900+ (Upper)"
MIN_GAMES_SUBGROUP = 15
UNKNOWN_BAND = "unknown"
# A local day is valid when at least this many of its 24 local hours have games.
# Measured on this data: normal days have 20-23 hours with games (some hours are
# empty on every day), partial days have at most 15. Any threshold from 16 to 20
# separates them the same way; 18 sits in the middle of that gap.
MIN_HOURS_VALID_DAY = 18

def _parse_utc(text):
    """Parse an ISO-8601 timestamp; a naive value is taken as UTC."""
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def local_date(played_at):
    return _parse_utc(played_at).astimezone(LOCAL_TZ).date().isoformat()


def local_hour(played_at):
    return _parse_utc(played_at).astimezone(LOCAL_TZ).hour


def elo_expected(rating_diff):
    """Expected White score from the Elo difference (same formula as the M4 notebook)."""
    if rating_diff is None:
        return None
    return 1.0 / (1.0 + 10.0 ** (-rating_diff / 400.0))


DROP_STATEMENTS = (
    "DROP TABLE IF EXISTS serving_day",
    "DROP TABLE IF EXISTS serving_opening_band",
    "DROP TABLE IF EXISTS serving_game",
)

CREATE_GAME = """
CREATE TABLE serving_game (
    -- Grain: one row per cleaned game (one row per game_clean record).
    game_id           TEXT    NOT NULL PRIMARY KEY,
    tournament_key    INTEGER NOT NULL,
    white_resolved_key INTEGER NOT NULL,  -- player after alias resolution
    black_resolved_key INTEGER NOT NULL,
    opening_key       INTEGER,
    played_at         TEXT    NOT NULL,   -- UTC ISO text, as in the source
    local_date        TEXT    NOT NULL,   -- Europe/Istanbul calendar date
    local_hour        INTEGER NOT NULL,   -- Europe/Istanbul hour, 0..23
    result            TEXT    NOT NULL CHECK (result IN ('1-0', '0-1', '1/2-1/2')),
    white_score       REAL    NOT NULL,   -- 1 / 0.5 / 0, additive
    white_elo         INTEGER,
    black_elo         INTEGER,
    rating_diff       INTEGER,            -- white_elo - black_elo, NULL if either missing
    elo_expected      REAL,               -- expected White score from rating_diff, additive
    is_elo_trusted    INTEGER NOT NULL CHECK (is_elo_trusted IN (0, 1)),
    rating_band       TEXT    NOT NULL,   -- 'unknown' when an Elo is missing
    is_analysis_game  INTEGER NOT NULL CHECK (is_analysis_game IN (0, 1)),
    exclusion_reason  TEXT    NOT NULL    -- 'kept' or why the game is excluded
) STRICT
"""

CREATE_OPENING_BAND = """
CREATE TABLE serving_opening_band (
    -- Grain: one row per opening per rating band, analysis games only.
    opening_key             INTEGER NOT NULL,
    rating_band             TEXT    NOT NULL,
    eco                     TEXT    NOT NULL,
    opening_name            TEXT    NOT NULL,
    n_games                 INTEGER NOT NULL,
    white_wins              INTEGER NOT NULL,
    draws                   INTEGER NOT NULL,
    black_wins              INTEGER NOT NULL,
    sum_rating_diff         INTEGER NOT NULL,  -- mean = sum_rating_diff / n_rating_diff
    n_rating_diff           INTEGER NOT NULL,  -- games with both Elos present
    sum_elo_expected        REAL    NOT NULL,  -- expected rate = sum_elo_expected / n_rating_diff
    sum_elo_var             REAL    NOT NULL,  -- sum of e * (1 - e), for the z residual
    is_reportable_subgroup  INTEGER NOT NULL CHECK (is_reportable_subgroup IN (0, 1)),
    PRIMARY KEY (opening_key, rating_band)
) STRICT
"""

CREATE_DAY = """
CREATE TABLE serving_day (
    -- Grain: one row per local calendar day between the first and the last game,
    -- including days with no games (so a collection gap is visible, not missing).
    local_date          TEXT    NOT NULL PRIMARY KEY,
    n_games             INTEGER NOT NULL,   -- all cleaned games that local day
    n_analysis_games    INTEGER NOT NULL,   -- of those, is_analysis_game = 1
    n_hours_with_games  INTEGER NOT NULL,   -- distinct local hours with at least one game
    is_valid_day        INTEGER NOT NULL CHECK (is_valid_day IN (0, 1))
) STRICT
"""

INSERT_GAME = """
INSERT INTO serving_game (
    game_id, tournament_key, white_resolved_key, black_resolved_key, opening_key,
    played_at, local_date, local_hour, result, white_score,
    white_elo, black_elo, rating_diff, elo_expected, is_elo_trusted, rating_band,
    is_analysis_game, exclusion_reason
)
SELECT
    x.game_id, x.tournament_key, x.white_resolved_key, x.black_resolved_key, x.opening_key,
    x.played_at, local_date(x.played_at), local_hour(x.played_at), x.result,
    CASE x.result WHEN '1-0' THEN 1.0 WHEN '1/2-1/2' THEN 0.5 ELSE 0.0 END,
    x.white_elo, x.black_elo, x.white_elo - x.black_elo,
    elo_expected(x.white_elo - x.black_elo),
    CASE WHEN x.white_elo_flag IS :ok AND x.black_elo_flag IS :ok THEN 1 ELSE 0 END,
    CASE
        WHEN x.white_elo IS NULL OR x.black_elo IS NULL THEN :unknown
        WHEN (x.white_elo + x.black_elo) / 2.0 < :bin1 THEN :label_low
        WHEN (x.white_elo + x.black_elo) / 2.0 < :bin2 THEN :label_mid
        ELSE :label_high
    END,
    CASE WHEN x.reason = 'kept' THEN 1 ELSE 0 END,
    x.reason
FROM (
    SELECT
        g.game_id, g.tournament_key, g.white_resolved_key, g.black_resolved_key,
        g.opening_key, g.played_at, g.result,
        g.white_elo, g.black_elo, g.white_elo_flag, g.black_elo_flag,
        CASE
            WHEN t.variant IS NOT :variant THEN 'other variant'
            WHEN t.status IS NOT :status OR t.status_flag IS NOT :ok
                THEN 'tournament not finished / not ok'
            WHEN g.opening_key_flag IS NOT :ok THEN 'opening not reported'
            WHEN g.moves_flag IS NOT :ok THEN 'moves flag not ok'
            ELSE 'kept'
        END AS reason
    FROM game_resolved g
    JOIN tournament_named t ON t.tournament_key = g.tournament_key
) x
ORDER BY x.game_id
"""

INSERT_OPENING_BAND = """
INSERT INTO serving_opening_band (
    opening_key, rating_band, eco, opening_name, n_games,
    white_wins, draws, black_wins, sum_rating_diff, n_rating_diff,
    sum_elo_expected, sum_elo_var, is_reportable_subgroup
)
SELECT
    s.opening_key, s.rating_band, o.eco, o.name, COUNT(*),
    SUM(s.result = '1-0'), SUM(s.result = '1/2-1/2'), SUM(s.result = '0-1'),
    COALESCE(SUM(s.rating_diff), 0), COUNT(s.rating_diff),
    COALESCE(SUM(s.elo_expected), 0.0),
    COALESCE(SUM(s.elo_expected * (1.0 - s.elo_expected)), 0.0),
    CASE WHEN COUNT(*) >= :min_games THEN 1 ELSE 0 END
FROM serving_game s
JOIN opening o ON o.opening_key = s.opening_key
WHERE s.is_analysis_game = 1
GROUP BY s.opening_key, s.rating_band
ORDER BY s.opening_key, s.rating_band
"""

INSERT_DAY = """
WITH RECURSIVE days(d) AS (
    SELECT MIN(local_date) FROM serving_game HAVING COUNT(*) > 0
    UNION ALL
    SELECT date(d, '+1 day') FROM days WHERE d < (SELECT MAX(local_date) FROM serving_game)
)
INSERT INTO serving_day (
    local_date, n_games, n_analysis_games, n_hours_with_games, is_valid_day
)
SELECT
    days.d,
    COUNT(s.game_id),
    COALESCE(SUM(s.is_analysis_game), 0),
    COUNT(DISTINCT s.local_hour),
    CASE WHEN COUNT(DISTINCT s.local_hour) >= :min_hours THEN 1 ELSE 0 END
FROM days
LEFT JOIN serving_game s ON s.local_date = days.d
GROUP BY days.d
ORDER BY days.d
"""

# Indexes are created after the INSERTs (the tables are rebuilt on every run).
# Each one is tied to a measured query in docs/design.md, section 4.
INDEXES = (
    # Q5: the games of two openings, SCAN of serving_game -> SEARCH by opening_key
    "CREATE INDEX idx_serving_game_opening ON serving_game (opening_key)",
)

# Drill hooks, off by default (documented in docs/pipeline.md): PIPELINE_DRILL_SERVING=<name>
DRILLS = ("wrong_variant", "delete_game", "corrupt_summary", "corrupt_rating_sum")
DRILL_DELETE_GAME = """DELETE FROM serving_game WHERE game_id =
    (SELECT MIN(game_id) FROM serving_game WHERE is_analysis_game = 1)"""
DRILL_CORRUPT_SUMMARY = """UPDATE serving_opening_band SET n_games = n_games + 1
    WHERE rowid = (SELECT MIN(rowid) FROM serving_opening_band)"""
DRILL_CORRUPT_RATING_SUM = """UPDATE serving_opening_band SET sum_rating_diff = sum_rating_diff + 1000
    WHERE rowid = (SELECT MIN(rowid) FROM serving_opening_band)"""

COUNT_SQL = (
    ("serving_game", "SELECT COUNT(*) FROM serving_game"),
    ("serving_opening_band", "SELECT COUNT(*) FROM serving_opening_band"),
    ("serving_day", "SELECT COUNT(*) FROM serving_day"),
)

PARAMS = {
    "min_hours": MIN_HOURS_VALID_DAY,
    "variant": VARIANT,
    "status": STATUS_FINISHED,
    "ok": FLAG_OK,
    "bin1": RATING_BIN_1,
    "bin2": RATING_BIN_2,
    "label_low": LABEL_LOW,
    "label_mid": LABEL_MID,
    "label_high": LABEL_HIGH,
    "unknown": UNKNOWN_BAND,
    "min_games": MIN_GAMES_SUBGROUP,
}


def register_functions(con):
    """The Python functions the INSERT statements call."""
    con.create_function("local_date", 1, local_date, deterministic=True)
    con.create_function("local_hour", 1, local_hour, deterministic=True)
    con.create_function("elo_expected", 1, elo_expected, deterministic=True)


def build(con, index_statements=INDEXES, drill=""):
    """Drop and recreate the serving tables (and their indexes) in one transaction."""
    if drill and drill not in DRILLS:  # a typo must not silently produce a clean build
        raise ValueError(f"unknown PIPELINE_DRILL_SERVING {drill!r}, expected one of {DRILLS}")
    params = dict(PARAMS)
    if drill == "wrong_variant":
        params["variant"] = "standard"  # the real bug: lowercase s
    con.execute("BEGIN")
    try:
        for stmt in DROP_STATEMENTS:
            con.execute(stmt)
        con.execute(CREATE_GAME)
        con.execute(CREATE_OPENING_BAND)
        con.execute(CREATE_DAY)
        con.execute(INSERT_GAME, params)
        if drill == "delete_game":
            con.execute(DRILL_DELETE_GAME)
        con.execute(INSERT_OPENING_BAND, params)
        if drill == "corrupt_summary":
            con.execute(DRILL_CORRUPT_SUMMARY)
        if drill == "corrupt_rating_sum":
            con.execute(DRILL_CORRUPT_RATING_SUM)
        con.execute(INSERT_DAY, params)
        for statement in index_statements:
            con.execute(statement)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def main():
    parser = argparse.ArgumentParser(description="Rebuild the serving layer")
    # The runner passes --run-time to every step. This step needs no clock, so it is ignored.
    parser.add_argument("--run-time", default=None, help="Accepted for the runner, unused")
    parser.parse_args()

    con = connect()
    con.isolation_level = None  # explicit BEGIN / COMMIT above
    register_functions(con)
    try:
        drill = os.getenv("PIPELINE_DRILL_SERVING", "")
        if drill:
            print(f"build_serving: DRILL ACTIVE: {drill}")
        build(con, drill=drill)
        for name, count_sql in COUNT_SQL:
            print(f"build_serving: {name}: {con.execute(count_sql).fetchone()[0]} rows")
    except Exception as exc:
        print(f"build_serving: failed, previous version kept: {exc}", file=sys.stderr)
        return 1
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
