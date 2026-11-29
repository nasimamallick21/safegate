#!/usr/bin/env python3
"""
Build dataset_new.csv (the model's inputs) from a run's dataset.csv.

    python3 build_features.py data/run-20261128-230908

The features themselves are defined once, in ../model.py (situation(), model_inputs()),
which SafeGate also uses at runtime: training and the proxy can never disagree.
Model inputs all start with "f_"; the other columns are for splitting, analysis or the target.
"""

import csv
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from model import model_inputs  # noqa: E402

KEEP = ("episode", "scenario", "seed", "tick", "occ_scale", "cmd_source", "cmd_rack", "cmd_actuator", "cmd_value",
        "d_dose", "d_fatal", "label")


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    run_dir = sys.argv[1]
    src, out = os.path.join(run_dir, "dataset.csv"), os.path.join(run_dir, "dataset_new.csv")
    with open(src, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    names = list(model_inputs(rows[0]))
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(list(KEEP) + names)
        for row in rows:
            x = model_inputs(row)
            w.writerow([row[k] for k in KEEP] + [round(x[n], 4) for n in names])
    print(f"{len(rows)} rows, {len(names)} model inputs (f_*), {len(KEEP)} other columns -> {out}")


if __name__ == "__main__":
    main()
