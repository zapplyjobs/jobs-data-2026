#!/usr/bin/env python3
"""Aggregate the bot-click archives into one rebuild file for public.clicks_bot_daily.

Used by the "Rebuild clicks_bot_daily from the archives" step of clicks-retention.yml.
Input directory, one CSV plus a `.csv.expected` sidecar (the manifest figure) per archive file:
  B_<baseline stamp>_<class>.csv     baseline archive export
  <stamp>_<class>.csv                regrowth archive of one run
Each CSV carries a header row (id, source, landing_page, referrer, user_agent, created_at).
The row count of every file must equal its expected figure, else exit 2 and nothing is written.

Rows are counted by DISTINCT id, so archives that overlap (a rehearse stamp and the execute
stamp that deleted the same rows; a dead run's stamp and its re-dispatch's; two baseline
archives after a predicate-version bump, even one that files a row under another class)
count each deleted click exactly once. A row's class is the class of the first file that
holds it (baseline files first, oldest stamp first).

Output: <out> with a header and one row per (date, source, traffic_class).
Stdout, last line: "<baseline clicks> <regrowth clicks> <rows>".
"""
import collections
import csv
import glob
import os
import sys


def traffic_class_of(name):
    """B_<stamp>_<class> and <stamp>_<class>: the class is everything after the second field."""
    return name.split("_", 2)[2] if name.startswith("B_") else name.split("_", 1)[1]


def read_rows(path):
    """(id, day, source) of each data row; the row count is checked against the manifest figure first."""
    with open(path + ".expected") as fh:
        expected = int(fh.read().strip())
    rows = []
    with open(path, newline="") as fh:
        reader = csv.reader(fh)
        next(reader, None)  # header
        for row in reader:
            if row:
                rows.append((row[0], row[5][:10], row[1]))
    if len(rows) != expected:
        print(f"CHECK FAILED: {os.path.basename(path)} holds {len(rows)} rows, its manifest says {expected}", file=sys.stderr)
        sys.exit(2)
    return rows


def main():
    tmp, out = sys.argv[1], sys.argv[2]
    files = sorted(glob.glob(os.path.join(tmp, "B_*_*.csv"))) + sorted(glob.glob(os.path.join(tmp, "[0-9]*T[0-9]*Z_*.csv")))
    if not files:
        print("CHECK FAILED: no archive file read", file=sys.stderr)
        sys.exit(2)
    counts = collections.Counter()
    parts = collections.Counter()
    seen = set()
    for path in files:
        name = os.path.basename(path)[: -len(".csv")]
        cls = traffic_class_of(name)
        part = "baseline" if name.startswith("B_") else "regrowth"
        fresh = 0
        for row_id, day, source in read_rows(path):
            if row_id in seen:
                continue
            seen.add(row_id)
            counts[(day, source, cls)] += 1
            parts[part] += 1
            fresh += 1
        print(f"  {name}: {fresh} rows not archived before it")
    with open(out, "w", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["date", "source", "traffic_class", "clicks"])
        for key in sorted(counts):
            writer.writerow([key[0], key[1], key[2], counts[key]])
    print(f"{parts['baseline']} {parts['regrowth']} {len(counts)}")


if __name__ == "__main__":
    main()
