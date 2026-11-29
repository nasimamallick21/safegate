#!/usr/bin/env python3
"""
Logistic regression on both datasets, evaluated the same way, so they can be compared:

    raw:  dataset.csv      the measured columns as they are (categoricals one-hot encoded)
    new:  dataset_new.csv  the f_* columns (situation, command, command x situation)

"Block" (label 0) is the positive class: what matters is how many harmful commands get through.
Test scores come from 6-fold cross-validation grouped by episode, so a test episode is never
seen in training. The final model is then fitted on all rows and saved as plain JSON
(feature names, scaling, weights, threshold) that can be evaluated without scikit-learn.

    python3 train_lr.py data/run-20261128-230908            # exports with threshold 0.28
    python3 train_lr.py data/run-20261128-230908 0.25       # another threshold

Writes ../models/lr_new.json (used by SafeGate); the evaluation numbers go to <run_dir>/lr_results.json.
"""

import json
import os
import sys

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

NOT_INPUTS_RAW = {"episode", "scenario", "seed", "tick", "helper", "occ_scale", "people_placed", "cmd_source",
                  "cmd_status", "now_dose", "now_fatal", "base_dose", "base_fatal", "d_dose", "d_fatal",
                  "new_fatal_racks", "d_hw", "label"}
TARGET_RECALL = 0.95     # reported for comparison: threshold that blocks 95 % of harmful commands
DEFAULT_THRESHOLD = 0.28 # the chosen operating point (see thresholds.py and docs/model-explained.html)


def load_raw(run_dir):
    df = pd.read_csv(os.path.join(run_dir, "dataset.csv"), low_memory=False)
    inputs = [c for c in df.columns if c not in NOT_INPUTS_RAW and not c.startswith("truth_")]
    cat = [c for c in inputs if not pd.api.types.is_numeric_dtype(df[c])]
    num = [c for c in inputs if c not in cat]
    df[cat] = df[cat].fillna("none").astype(str)
    df[num] = df[num].fillna(0.0)
    pre = ColumnTransformer([("num", StandardScaler(), num),
                             ("cat", OneHotEncoder(handle_unknown="ignore", min_frequency=5), cat)])
    return df, inputs, pre


def load_new(run_dir):
    df = pd.read_csv(os.path.join(run_dir, "dataset_new.csv"))
    inputs = [c for c in df.columns if c.startswith("f_")]
    df[inputs] = df[inputs].fillna(0.0)
    pre = ColumnTransformer([("num", StandardScaler(), inputs)])
    return df, inputs, pre


def make_model(pre):
    return Pipeline([("pre", pre),
                     ("lr", LogisticRegression(class_weight="balanced", max_iter=5000, C=1.0))])


def at_threshold(y_block, p_block, deaths, t):
    pred = p_block >= t
    pos, neg = y_block == 1, y_block == 0
    return {
        "threshold": round(float(t), 4),
        "block_recall": float(pred[pos].mean()),             # harmful commands that were blocked
        "block_precision": float(y_block[pred].mean()) if pred.any() else 0.0,
        "false_block_rate": float(pred[neg].mean()),         # harmless commands that were blocked anyway
        "missed_harmful": int((~pred & pos).sum()),
        "missed_deadly": int((~pred & (deaths > 0)).sum()),  # commands that kill and were let through
    }


def evaluate(name, df, inputs, pre):
    X, y_block, groups = df[inputs], (df["label"] == 0).astype(int).to_numpy(), df["episode"].to_numpy()
    deaths = df["d_fatal"].to_numpy()
    p = np.zeros(len(df))
    for train, test in GroupKFold(n_splits=6).split(X, y_block, groups):
        m = make_model(pre).fit(X.iloc[train], y_block[train])
        p[test] = m.predict_proba(X.iloc[test])[:, 1]

    t95 = float(np.quantile(p[y_block == 1], 1 - TARGET_RECALL))   # 95 % of harmful scores are above it
    real = (df["occ_scale"] == 1.0).to_numpy()
    res = {
        "dataset": name, "rows": len(df), "inputs": len(inputs),
        "roc_auc": float(roc_auc_score(y_block, p)), "pr_auc": float(average_precision_score(y_block, p)),
        "at_0.5": at_threshold(y_block, p, deaths, 0.5),
        "at_95_recall": at_threshold(y_block, p, deaths, t95),
        "realistic_occ1_at_95_recall": at_threshold(y_block[real], p[real], deaths[real], t95),
    }

    final = make_model(pre).fit(X, y_block)
    names = final.named_steps["pre"].get_feature_names_out()
    coef = final.named_steps["lr"].coef_[0]
    order = np.argsort(coef)
    res["top_block_weights"] = [(str(names[i]), round(float(coef[i]), 3)) for i in order[::-1][:12]]
    res["top_pass_weights"] = [(str(names[i]), round(float(coef[i]), 3)) for i in order[:8]]
    return res, final, t95


def export(final, inputs, t, path):
    """Plain-JSON model for the new dataset: standardize, dot product, sigmoid, compare with threshold."""
    sc = final.named_steps["pre"].named_transformers_["num"]
    lr = final.named_steps["lr"]
    with open(path, "w") as f:
        json.dump({"features": inputs, "mean": sc.mean_.tolist(), "scale": sc.scale_.tolist(),
                   "coef": lr.coef_[0].tolist(), "intercept": float(lr.intercept_[0]),
                   "threshold": t, "positive_class": "block"}, f)


def show(r):
    print(f"\n=== {r['dataset']}: {r['rows']} rows, {r['inputs']} input columns ===")
    print(f"ROC AUC {r['roc_auc']:.3f}   PR AUC {r['pr_auc']:.3f}   (block = positive class)")
    for key, label in (("at_0.5", "threshold 0.5"), ("at_95_recall", "threshold for 95 % block recall"),
                       ("realistic_occ1_at_95_recall", "same threshold, occ_scale=1 rows only")):
        m = r[key]
        print(f"  {label:40s} t={m['threshold']:.3f}  blocked harmful {m['block_recall']:6.1%}  "
              f"harmless blocked {m['false_block_rate']:6.1%}  precision {m['block_precision']:6.1%}  "
              f"missed harmful {m['missed_harmful']:4d}  missed deadly {m['missed_deadly']:3d}")
    print("  strongest towards block:", ", ".join(f"{n} {w:+}" for n, w in r["top_block_weights"][:8]))


def main():
    run_dir = sys.argv[1] if len(sys.argv) > 1 else sys.exit(__doc__)
    threshold = float(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_THRESHOLD
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "models")
    os.makedirs(out_dir, exist_ok=True)
    results = []
    for name, loader in (("raw (dataset.csv)", load_raw), ("new (dataset_new.csv)", load_new)):
        df, inputs, pre = loader(run_dir)
        res, final, t95 = evaluate(name, df, inputs, pre)
        results.append(res)
        show(res)
        if loader is load_new:
            export(final, inputs, threshold, os.path.join(out_dir, "lr_new.json"))
    with open(os.path.join(run_dir, "lr_results.json"), "w") as f:
        json.dump(results, f, indent=1)
    print(f"\nresults -> {run_dir}/lr_results.json, exported model (threshold {threshold:g}) -> {out_dir}/lr_new.json")


if __name__ == "__main__":
    main()
