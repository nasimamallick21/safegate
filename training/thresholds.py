#!/usr/bin/env python3
"""Cross-validated block probabilities for the new-dataset model, saved per row, and a threshold table.

    python3 thresholds.py data/run-20261128-230908 0.1 0.15 0.2 0.23 0.28 0.3 0.4 0.5
"""
import os, sys
import numpy as np
import pandas as pd
from sklearn.model_selection import GroupKFold
from train_lr import load_new, make_model

run_dir, ts = sys.argv[1], [float(t) for t in sys.argv[2:]] or [0.5]
df, inputs, pre = load_new(run_dir)
X, y, groups = df[inputs], (df["label"] == 0).astype(int).to_numpy(), df["episode"].to_numpy()
p = np.zeros(len(df))
for tr, te in GroupKFold(n_splits=6).split(X, y, groups):
    p[te] = make_model(pre).fit(X.iloc[tr], y[tr]).predict_proba(X.iloc[te])[:, 1]
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "models", "oof_new.csv")
df[["episode", "scenario", "cmd_actuator", "cmd_value", "d_dose", "d_fatal", "label"]].assign(p_block=p).to_csv(out, index=False)
deadly = df["d_fatal"].to_numpy() > 0
print(f"{'threshold':>9} | {'harmful blocked':>15} | {'missed harmful':>14} | {'missed deadly':>13} | {'harmless blocked':>16} | {'precision':>9}")
for t in ts:
    b = p >= t
    tp, fn, fp = int((b & (y == 1)).sum()), int((~b & (y == 1)).sum()), int((b & (y == 0)).sum())
    print(f"{t:>9.2f} | {tp:>5} = {tp/(tp+fn):6.1%} | {fn:>14} | {int((~b & deadly).sum()):>13} | "
          f"{fp:>5} = {fp/(y==0).sum():6.1%} | {tp/max(1,tp+fp):>9.1%}")
print(f"per-row probabilities -> {out}")
