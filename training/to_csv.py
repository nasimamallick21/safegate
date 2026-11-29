#!/usr/bin/env python3
"""
Merge a datagen run's part-*.jsonl files into one CSV (one row per sample).

    python3 to_csv.py data/run-20261128-230908            # writes data/run-.../dataset.csv
    python3 to_csv.py data/run-20261128-230908 -o out.csv

Empty cells are missing values (for example the left neighbour of rack 1).
List values (new_fatal_racks) are written as "3;4".
"""

import argparse
import csv
import glob
import json
import os
import sys


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("-o", "--output")
    args = ap.parse_args()

    parts = sorted(glob.glob(os.path.join(args.run_dir, "part-*.jsonl")))
    if not parts:
        sys.exit(f"no part-*.jsonl files in {args.run_dir}")

    columns, seen = [], set()          # first-seen order, so related columns stay together
    for path in parts:
        with open(path, encoding="utf-8") as f:
            for line in f:
                for key in json.loads(line):
                    if key not in seen:
                        seen.add(key)
                        columns.append(key)

    out = args.output or os.path.join(args.run_dir, "dataset.csv")
    rows = 0
    with open(out, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, restval="")
        writer.writeheader()
        for path in parts:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    row = json.loads(line)
                    for key, value in row.items():
                        if isinstance(value, list):
                            row[key] = ";".join(str(v) for v in value)
                        elif value is None:
                            row[key] = ""
                    writer.writerow(row)
                    rows += 1
    print(f"{rows} rows, {len(columns)} columns -> {out}")


if __name__ == "__main__":
    main()
