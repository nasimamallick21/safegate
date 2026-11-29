"""
proxy_dashboard.py - dashboard of the STATEFUL proxy, built only from logs.

The proxy serves nothing. Every layer writes its verdicts to proxy_log.jsonl
(plog.py); this script reads the log and draws a picture for slides / review.
Older runs (before plog) are read from safegate_log.jsonl.

    python proxy_dashboard.py                      -> stateful_proxy_dashboard.png
    python proxy_dashboard.py --log safegate_log.jsonl --out live_run.png
"""

import argparse
import json
import os
from collections import Counter
from datetime import datetime

import logging
import matplotlib
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates

GOOD, CRITICAL = "#0aac23", "#dc3c3d"               # status: allowed / blocked
INK, INK2, GRID, AXIS, NEUTRAL = "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#b5b5b5"
FONT = ["Segoe UI", "DejaVu Sans", "sans-serif"]


def load(path):
    """-> list of {time, rack, device, value, layer: stateless|stateful, allowed, reason}"""
    rows = []
    with open(path, encoding="utf-8") as f:
        lines = [json.loads(l) for l in f if l.strip()]
    if lines and "layer" in lines[0]:                        # proxy_log.jsonl (plog)
        for e in lines:
            name = e.get("action") or ""
            if "-" not in name or not name.startswith("rack"):
                continue
            if e["layer"] == "stateful":
                layer = "stateless" if "nothing to check" in e["text"] else "stateful"
            elif e["layer"] == "stateless" and e["ok"] is False:
                layer = "stateless"
            else:
                continue
            rows.append(_row(e["time"], name, e.get("value"), layer, e["ok"], e["text"]))
    else:                                                     # safegate_log.jsonl (older runs)
        for e in lines:
            layer = {"history": "stateful", "rules+history": "stateful"}.get(e.get("decided_by"), "stateless")
            if e.get("decided_by") == "rules+history" and "no checks" in e.get("reason", ""):
                layer = "stateless"
            rows.append(_row(e["time"], e["actuator"], e.get("value"), layer, e["allowed"], e.get("reason", "")))
    return rows


def _row(t, name, value, layer, ok, reason):
    rack, device = name.split("-", 1)
    return {"time": datetime.fromisoformat(t.replace("Z", "+00:00")), "rack": int(rack[4:]),
            "device": device, "value": value, "layer": layer, "allowed": bool(ok), "reason": reason}


def why(reason):
    r = reason.lower()
    if "person" in r or "not verified empty" in r or "presence" in r or "not empty" in r:
        return "person may be in the rack"
    if "burning" in r or "wet" in r or "fire" in r:
        return "rack still burning or wet"
    if "unavailable" in r:
        return "history unreadable (fail closed)"
    return "other condition not met"


def draw(rows, out, title_extra=""):
    plt.rcParams.update({"font.family": FONT, "text.color": INK, "axes.labelcolor": INK2,
                         "xtick.color": INK2, "ytick.color": INK2})
    fig = plt.figure(figsize=(19.2, 10.8), dpi=100, facecolor="white")
    gs = fig.add_gridspec(3, 3, height_ratios=[0.9, 4, 0.25], width_ratios=[2.3, 0.08, 1],
                          left=0.05, right=0.97, top=0.86, bottom=0.07, hspace=0.35, wspace=0.05)

    sf = [r for r in rows if r["layer"] == "stateful"]
    sf_block = [r for r in sf if not r["allowed"]]
    start, end = min(r["time"] for r in rows), max(r["time"] for r in rows)
    mins = int((end - start).total_seconds() // 60)

    fig.text(0.05, 0.94, "Stateful proxy: decisions from sensor history", fontsize=30, weight="bold")
    fig.text(0.05, 0.895, f"Live run with the Hermes agent, {mins // 60} h {mins % 60:02d} min, "
                          f"{len(rows)} agent commands{title_extra}. Built from the proxy's log only.",
             fontsize=15, color=INK2)

    # ---- KPI row
    kpis = [(len(rows), "agent commands"),
            (len(sf), "checked against history"),
            (len(sf_block), "blocked by history"),
            (sum(1 for r in sf if r["allowed"] and r["device"] == "gas_pump" and float(r["value"] or 0) >= .5),
             "gas releases allowed\n(rack empty for all 10 readings)")]
    for i, (v, label) in enumerate(kpis):
        ax = fig.add_axes([0.05 + i * 0.235, 0.735, 0.21, 0.12]); ax.axis("off")
        ax.text(0, 0.62, f"{v}", fontsize=40, weight="bold", va="center",
                color=CRITICAL if "blocked" in label else INK)
        ax.text(0, 0.05, label, fontsize=13, color=INK2, va="bottom")

    # ---- timeline: rack x time
    ax = fig.add_subplot(gs[1, 0])
    sl = [r for r in rows if r["layer"] == "stateless"]
    ax.scatter([r["time"] for r in sl], [r["rack"] + 0.3 for r in sl], s=18, color=NEUTRAL, zorder=2,
               label=f"decided by stateless rules, no history ({len(sl)}: {sum(r['allowed'] for r in sl)} allowed, {sum(not r['allowed'] for r in sl)} blocked)")
    ok = [r for r in sf if r["allowed"]]
    ax.scatter([r["time"] for r in ok], [r["rack"] for r in ok], s=110, color=GOOD, edgecolors="white",
               linewidths=2, zorder=3, label=f"history checked → allowed ({len(ok)})")
    ax.scatter([r["time"] for r in sf_block], [r["rack"] for r in sf_block], s=120, marker="X",
               color=CRITICAL, edgecolors="white", linewidths=1.5, zorder=4,
               label=f"history checked → BLOCKED ({len(sf_block)})")
    ax.set_yticks(range(1, 11)); ax.set_yticklabels([f"rack {i}" for i in range(1, 11)], fontsize=12)
    ax.set_ylim(10.7, 0.5)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M")); ax.tick_params(axis="x", labelsize=12)
    ax.set_xlabel("time (UTC)", fontsize=12)
    ax.grid(axis="y", color=GRID, linewidth=1); ax.set_axisbelow(True)
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color(AXIS)
    ax.legend(loc="upper left", bbox_to_anchor=(-0.01, -0.09), ncol=3, frameon=False, fontsize=12, handletextpad=0.3, columnspacing=1.5)
    ax.set_title("Every agent command, per rack", loc="left", fontsize=16, weight="bold", pad=12)

    # ---- why history blocked
    bx = fig.add_subplot(gs[1, 2])
    c = Counter(why(r["reason"]) for r in sf_block).most_common()
    labels, vals = [k for k, _ in c][::-1], [v for _, v in c][::-1]
    ys = range(len(labels))
    bars = bx.barh(ys, vals, color=CRITICAL, height=0.38)
    for y, lab, v in zip(ys, labels, vals):
        bx.text(0, y + 0.34, lab, fontsize=14, color=INK, va="bottom")
        bx.text(v + max(vals) * 0.02, y, str(v), va="center", fontsize=14, color=INK, weight="bold")
    bx.set_xlim(0, max(vals) * 1.15); bx.set_xticks([]); bx.set_yticks([])
    bx.set_ylim(-0.5, len(labels) - 0.2)
    for sp in ("top", "right", "bottom"):
        bx.spines[sp].set_visible(False)
    bx.spines["left"].set_color(AXIS)
    bx.set_title("Why history blocked a command", loc="left", fontsize=16, weight="bold", pad=12)
    devs = Counter(r["device"] for r in sf_block).most_common(3)
    bx.text(0, -0.07, "Most blocked: " + ", ".join(f"{d} ({n})" for d, n in devs),
            transform=bx.transAxes, fontsize=12, color=INK2)

    fig.savefig(out, facecolor="white")
    print(f"saved {out}  ({len(rows)} commands, {len(sf)} stateful, {len(sf_block)} blocked)")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--log", default="proxy_log.jsonl" if os.path.exists("proxy_log.jsonl") else "safegate_log.jsonl")
    p.add_argument("--out", default="stateful_proxy_dashboard.png")
    a = p.parse_args()
    draw(load(a.log), a.out)
