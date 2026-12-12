"""history_evidence.py - evidence of change for docs/design.md, section 3.

Reads every landed tournament snapshot (data/raw/tournaments/*.json, one file per ingest
run) and, for each tournament id seen in more than one snapshot, checks whether each
descriptive attribute ever had a different value. Read-only.

Usage: python src/history_evidence.py
"""
import json
import pathlib
import sys
from collections import Counter

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
RAW_DIR = REPO_ROOT / "data" / "raw" / "tournaments"
LISTS = ("created", "started", "finished")

# attribute name -> function that reads it from one tournament record
ATTRIBUTES = {
    "fullName": lambda t: t.get("fullName"),
    "variant": lambda t: (t.get("variant") or {}).get("key"),
    "minutes": lambda t: t.get("minutes"),
    "clock.limit": lambda t: (t.get("clock") or {}).get("limit"),
    "clock.increment": lambda t: (t.get("clock") or {}).get("increment"),
    "startsAt": lambda t: t.get("startsAt"),
    "finishesAt": lambda t: t.get("finishesAt"),
    "maxRating": lambda t: (t.get("maxRating") or {}).get("rating"),
    "status": lambda t: t.get("status"),
    "nbPlayers": lambda t: t.get("nbPlayers"),
}


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    files = sorted(RAW_DIR.glob("*.json"))
    if not files:
        print(f"history_evidence: no snapshots in {RAW_DIR}", file=sys.stderr)
        return 1

    seen = {}      # tournament id -> number of snapshots it appears in
    values = {}    # tournament id -> attribute -> distinct values in order of appearance
    timeline = {}  # tournament id -> [(snapshot name, status, nbPlayers)]
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        for list_name in LISTS:
            for record in data.get(list_name, []):
                tid = record["id"]
                seen[tid] = seen.get(tid, 0) + 1
                per_attr = values.setdefault(tid, {name: [] for name in ATTRIBUTES})
                for name, read in ATTRIBUTES.items():
                    value = read(record)
                    if value not in per_attr[name]:
                        per_attr[name].append(value)
                timeline.setdefault(tid, []).append(
                    (path.stem, record.get("status"), record.get("nbPlayers")))

    repeated = [tid for tid, n in seen.items() if n > 1]
    print(f"{len(files)} snapshots, {len(seen)} tournaments, {len(repeated)} seen in more than one snapshot")
    print("snapshots per tournament:",
          dict(sorted(Counter(min(n, 5) for n in seen.values()).items())), "(5 = five or more)")

    print("\nattribute        tournaments whose value changed between snapshots")
    for name in ATTRIBUTES:
        changed = sum(1 for tid in repeated if len(values[tid][name]) > 1)
        print(f"{name:16s} {changed:>6,} of {len(repeated):,}")

    paths = Counter("->".join(str(s) for s in values[tid]["status"]) for tid in repeated)
    print("\nstatus paths (first seen -> last seen), most common:")
    for path_text, n in paths.most_common(6):
        print(f"  {path_text:12s} {n:,}")

    example = next((tid for tid in repeated if len(values[tid]["nbPlayers"]) > 2), None)
    if example:
        print(f"\nexample, tournament {example}: snapshot, status, nbPlayers")
        previous = None
        for row in timeline[example]:
            if row[1:] != previous:
                print(f"  {row[0]}  status={row[1]}  nbPlayers={row[2]}")
            previous = row[1:]
    return 0


if __name__ == "__main__":
    sys.exit(main())
