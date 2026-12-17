"""build_training.py - builds the training table from the serving layer.

Pipeline step: runs after build_serving and before validate.
Grain: one row per prediction = one game, predicted right after ply 10.
Drop, create and insert run in ONE transaction, so a failure keeps the previous table.
"""
import argparse
import os
import re
import sys

from db import connect

FEATURE_PLY = 10
# Fixed end of the data, so the report numbers do not move while ingest keeps running.
DATA_CUTOFF_UTC = "2026-12-16T00:00:00+00:00"
NO_OPENING = "none"

# Drill, off by default: PIPELINE_DRILL_TRAINING=late_opening matches openings on 20 plies.
DRILLS = ("late_opening",)
DRILL_PLY = 20

MOVE_NUMBER = re.compile(r"\d+\.+")

CREATE_TRAINING = """
CREATE TABLE training_game (
    -- Grain: one row per game; the prediction is made right after ply 10.
    game_id        TEXT    NOT NULL PRIMARY KEY,
    tournament_key INTEGER NOT NULL,
    played_at      TEXT    NOT NULL,
    local_date     TEXT    NOT NULL,
    white_score    REAL    NOT NULL,
    elo_expected   REAL    NOT NULL,
    target         REAL    NOT NULL,   -- white_score - elo_expected
    rating_diff    INTEGER NOT NULL,   -- pre-game white_elo - black_elo
    avg_elo        REAL    NOT NULL,
    white_berserk  INTEGER NOT NULL,
    black_berserk  INTEGER NOT NULL,
    opening_key    INTEGER,            -- matched from the first plies only
    opening_eco    TEXT    NOT NULL,   -- 'none' when no reference line matches
    opening_ply    INTEGER NOT NULL,   -- length of the matched line, 0 if none
    feature_ply    INTEGER NOT NULL    -- the prediction time, in plies
) STRICT
"""

SELECT_SOURCE = """
SELECT s.game_id, s.tournament_key, s.played_at, s.local_date, s.white_score,
       s.elo_expected, s.rating_diff, s.white_elo, s.black_elo,
       g.white_berserk, g.black_berserk, r.moves
FROM serving_game s
JOIN game g ON g.game_id = s.game_id
JOIN game_resolved r ON r.game_id = s.game_id
WHERE s.is_analysis_game = 1
  AND s.elo_expected IS NOT NULL
  AND julianday(s.played_at) < julianday(?)
ORDER BY s.game_id
"""

SELECT_LINES = """
SELECT l.pgn, o.opening_key, o.eco
FROM opening_line l
JOIN opening o ON o.opening_key = l.opening_key
ORDER BY o.opening_key, l.pgn
"""

INSERT_TRAINING = """
INSERT INTO training_game VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def plies(text):
    """SAN moves as a list; move numbers such as '1.' are removed."""
    return MOVE_NUMBER.sub(" ", text or "").split()


def load_lines(con):
    lines = {}
    for pgn, key, eco in con.execute(SELECT_LINES):
        lines.setdefault(tuple(plies(pgn)), (key, eco))
    return lines


def match_opening(moves, lines, max_ply):
    """Longest reference line that is a prefix of the first max_ply moves."""
    for n in range(min(max_ply, len(moves)), 0, -1):
        hit = lines.get(tuple(moves[:n]))
        if hit:
            return hit[0], hit[1], n
    return None, NO_OPENING, 0


def build(con, drill=""):
    if drill and drill not in DRILLS:
        raise ValueError(f"unknown PIPELINE_DRILL_TRAINING {drill!r}, expected one of {DRILLS}")
    match_ply = DRILL_PLY if drill == "late_opening" else FEATURE_PLY
    con.execute("BEGIN")
    try:
        lines = load_lines(con)
        rows = []
        for (game_id, t_key, played_at, day, score, expected, diff, w_elo, b_elo,
             w_bers, b_bers, moves_text) in con.execute(SELECT_SOURCE, (DATA_CUTOFF_UTC,)):
            moves = plies(moves_text)
            if len(moves) < FEATURE_PLY:
                continue
            key, eco, ply = match_opening(moves, lines, match_ply)
            rows.append((game_id, t_key, played_at, day, score, expected, score - expected,
                         diff, (w_elo + b_elo) / 2.0, w_bers, b_bers, key, eco, ply, FEATURE_PLY))
        matched = sum(r[13] > 0 for r in rows)
        if not matched:  # empty table, or pgn and moves are in different formats
            raise ValueError(f"no opening matched in {len(rows)} rows")
        con.execute("DROP TABLE IF EXISTS training_game")
        con.execute(CREATE_TRAINING)
        con.executemany(INSERT_TRAINING, rows)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(rows), matched


def main():
    parser = argparse.ArgumentParser(description="Build the training table")
    parser.add_argument("--run-time", default=None, help="Accepted for the runner, unused")
    parser.parse_args()

    con = connect()
    con.isolation_level = None
    try:
        drill = os.getenv("PIPELINE_DRILL_TRAINING", "")
        if drill:
            print(f"build_training: DRILL ACTIVE: {drill}")
        n_rows, n_matched = build(con, drill)
        print(f"build_training: training_game: {n_rows} rows, {n_matched} with an opening")
    except Exception as exc:
        print(f"build_training: failed, previous version kept: {exc}", file=sys.stderr)
        return 1
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
