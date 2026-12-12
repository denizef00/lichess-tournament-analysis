"""measure.py - every number in docs/design.md, reproducible.

Usage: python src/measure.py [--db PATH]
Read-only: it never changes the database. Paste its output into docs/design.md, section 4.
"""
import argparse
import pathlib
import sqlite3
import statistics
import sys
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_DB = REPO_ROOT / "data" / "lichess.db"

# Same parameter values as the M4 notebook and src/build_serving.py.
MIN_GAMES_OPENING = 30
UNKNOWN_BAND = "unknown"
OPENING_A = ("A40", "Englund Gambit")
OPENING_B = ("A40", "Horwitz Defense")

# The questions of docs/design.md, section 1: the same names and the same SQL.
# Each entry is (sql, params); no value is ever formatted into the SQL text.
QUERIES = {
    "Q1 opening win rate (n >= 30)": (
        """
        SELECT eco, opening_name, SUM(n_games) AS n_games,
               ROUND(1.0 * SUM(white_wins) / SUM(n_games), 4) AS white_win_rate,
               ROUND((SUM(white_wins) + 0.5 * SUM(draws)) / SUM(n_games), 4) AS white_expected_score,
               ROUND(1.0 * SUM(draws) / SUM(n_games), 4) AS draw_rate,
               ROUND(1.0 * SUM(sum_rating_diff) / SUM(n_rating_diff), 1) AS mean_rating_diff
        FROM serving_opening_band
        GROUP BY opening_key, eco, opening_name
        HAVING SUM(n_games) >= ?
        ORDER BY white_win_rate DESC, n_games DESC
        """,
        (MIN_GAMES_OPENING,),
    ),
    "Q2 opening by rating band": (
        """
        SELECT eco, opening_name, rating_band, n_games,
               ROUND(1.0 * white_wins / n_games, 4) AS white_win_rate,
               is_reportable_subgroup
        FROM serving_opening_band
        WHERE rating_band <> ?
        ORDER BY opening_key, rating_band
        """,
        (UNKNOWN_BAND,),
    ),
    "Q3 volume and win rate by local hour (valid days)": (
        """
        SELECT s.local_hour, COUNT(*) AS n_games,
               ROUND(AVG(s.result = '1-0'), 4) AS white_win_rate
        FROM serving_game s
        JOIN serving_day d ON d.local_date = s.local_date
        WHERE s.is_analysis_game = 1 AND d.is_valid_day = 1
        GROUP BY s.local_hour
        ORDER BY s.local_hour
        """,
        (),
    ),
    "Q4 White score vs Elo expectation by opening": (
        """
        SELECT eco, opening_name, SUM(n_games) AS n_games,
               ROUND(1.0 * SUM(white_wins) / SUM(n_games), 4) AS white_win_rate,
               ROUND(SUM(sum_elo_expected) / SUM(n_rating_diff), 4) AS elo_expected_rate,
               ROUND(SUM(white_wins) - SUM(sum_elo_expected), 2) AS excess_wins,
               ROUND(SUM(sum_elo_var), 2) AS var_sum
        FROM serving_opening_band
        GROUP BY opening_key, eco, opening_name
        HAVING SUM(n_games) >= ?
        """,
        (MIN_GAMES_OPENING,),
    ),
    "Q5 games of two openings (bootstrap input)": (
        """
        SELECT s.tournament_key, s.white_resolved_key, s.black_resolved_key,
               o.eco, o.name, s.rating_band, s.result
        FROM serving_game s
        JOIN opening o ON o.opening_key = s.opening_key
        WHERE s.is_analysis_game = 1 AND o.eco = ? AND o.name IN (?, ?)
        """,
        (OPENING_A[0], OPENING_A[1], OPENING_B[1]),
    ),
}


def plan(con, sql, params):
    return " | ".join(row[3] for row in con.execute("EXPLAIN QUERY PLAN " + sql, params))


def timed(con, sql, params, n=5):
    """Median of n runs, in milliseconds, after one warm-up run."""
    con.execute(sql, params).fetchall()
    runs = []
    for _ in range(n):
        t = time.perf_counter()
        con.execute(sql, params).fetchall()
        runs.append(time.perf_counter() - t)
    return statistics.median(runs) * 1000


def growth(con, row_counts):
    """Rows per day from valid local days, and the days until the largest table is 100x."""
    avg_games = con.execute(
        "SELECT AVG(n_games) FROM serving_day WHERE is_valid_day = 1"
    ).fetchone()[0]
    n_valid, n_all = con.execute(
        "SELECT SUM(is_valid_day), COUNT(*) FROM serving_day"
    ).fetchone()
    print(f"\nGrowth: {n_valid} valid days of {n_all} local days in serving_day")
    if not avg_games:
        print("  no valid day yet, growth not measurable")
        return
    largest = max(row_counts, key=row_counts.get)
    rows = row_counts[largest]
    days = (100 - 1) * rows / avg_games
    print(f"  games per valid day: {avg_games:,.0f}")
    print(f"  largest table: {largest} with {rows:,} rows")
    print(f"  100x ({100 * rows:,} rows) is reached in about {days:,.0f} days ({days / 365:.1f} years)")


def main():
    parser = argparse.ArgumentParser(description="Measure the serving layer (read-only)")
    parser.add_argument("--db", type=pathlib.Path, default=DEFAULT_DB)
    db = parser.parse_args().db
    if not db.exists():
        print(f"measure: {db} not found", file=sys.stderr)
        return 1
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    print(f"SQLite {sqlite3.sqlite_version} | {db.name}: {db.stat().st_size / 1e6:.1f} MB")

    tables = [name for (name,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    row_counts = {}
    for name in tables:
        sql = 'SELECT COUNT(*) FROM "' + name + '"'  # an identifier from sqlite_master, not a value
        row_counts[name] = con.execute(sql).fetchone()[0]
        print(f"  {name:28s}{row_counts[name]:>12,} rows")
    for (name, table) in con.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY name"):
        print(f"  index {name} on {table}")

    growth(con, row_counts)

    for name, (sql, params) in QUERIES.items():
        print(f"\n{name}\n  plan: {plan(con, sql, params)}\n"
              f"  rows: {len(con.execute(sql, params).fetchall()):,}\n"
              f"  time: {timed(con, sql, params):.2f} ms (median of 5)")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())