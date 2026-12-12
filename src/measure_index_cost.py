"""measure_index_cost.py - what does each candidate index cost, and what does it buy?

Usage: python src/measure_index_cost.py [--db PATH] [--runs N]

Works on a COPY of the database in a temp folder; the real database is never changed.
For every variant it rebuilds the serving layer with build_serving.build(), takes the
median build time, runs VACUUM, records the file size, and then times the questions
that the candidate index is meant to serve. Paste the output into docs/design.md, section 4.
"""
import argparse
import pathlib
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time

import build_serving
import measure

# variant name -> index statements created by the build, after the INSERTs
CANDIDATES = {
    "baseline (no index)": (),
    "index for Q5 (opening_key)": (
        "CREATE INDEX idx_serving_game_opening ON serving_game (opening_key)",
    ),
    "covering index for Q3 (by local day)": (
        "CREATE INDEX idx_serving_game_day ON serving_game "
        "(local_date, local_hour, is_analysis_game, result)",
    ),
}
QUESTION_PREFIXES = ("Q3", "Q5")  # the questions these candidates are meant to serve


def main():
    parser = argparse.ArgumentParser(description="Measure index costs on a copy of the database")
    parser.add_argument("--db", type=pathlib.Path, default=measure.DEFAULT_DB)
    parser.add_argument("--runs", type=int, default=3, help="builds per variant (median is reported)")
    args = parser.parse_args()
    if not args.db.exists():
        print(f"measure_index_cost: {args.db} not found", file=sys.stderr)
        return 1

    questions = {k: v for k, v in measure.QUERIES.items() if k.startswith(QUESTION_PREFIXES)}
    with tempfile.TemporaryDirectory() as tmp:
        copy = pathlib.Path(tmp) / "copy.db"
        shutil.copyfile(args.db, copy)
        print(f"copy of {args.db.name}: {copy.stat().st_size / 1e6:.1f} MB, {args.runs} builds per variant")

        con = sqlite3.connect(copy)
        con.isolation_level = None  # explicit BEGIN / COMMIT inside build(), plain VACUUM below
        build_serving.register_functions(con)

        for label, statements in CANDIDATES.items():
            times = []
            for _ in range(args.runs):
                start = time.perf_counter()
                build_serving.build(con, statements)
                times.append(time.perf_counter() - start)
            con.execute("VACUUM")
            print(f"\n{label}")
            print(f"  build time: {statistics.median(times):.1f} s (median of {args.runs}; "
                  f"runs: {', '.join(f'{t:.1f}' for t in times)})")
            print(f"  file size after VACUUM: {copy.stat().st_size / 1e6:.1f} MB")
            for name, (sql, params) in questions.items():
                print(f"  {name}\n    plan: {measure.plan(con, sql, params)}\n"
                      f"    time: {measure.timed(con, sql, params):.2f} ms (median of 5)")
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())