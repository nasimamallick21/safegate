#!/usr/bin/env python3
"""
Check SafeGate (rules + model) on the real Hermes agent's commands, taken from its log.

    python3 training/check_agent_log.py ~/Desktop/hackatum_agent/agent_hermes/local-deploy/logs/run-*
    python3 training/check_agent_log.py path/to/agent.out.log -o agent_check.csv

Needs the agent's log at --log-level DEBUG (the per-rack snapshots are DEBUG lines).
Standard library only: runs on the Agent VM.

What the log contains, and what it does not:
  * for every decision: the agent's view of ONE rack (7 sensor types top/bottom, actuator effective
    states, faults), the band it assessed, its reasons and the commands it sent or would send;
  * NOT: the neighbours at the same moment, sensor quality, proximity history, or consequences.
So the features are approximate (neighbours = their latest snapshot in the log, quality = good,
history = the current reading repeated), and there are NO labels: this shows what SafeGate would
decide on real agent commands, not whether that is right. Add your own judgement in the CSV's
"my_label" column (0 = should block, 1 = fine).

It also compares each real command with the agent's lookup table for the same snapshot, i.e.
how far the real model strays from the copy the training data was generated with.
"""

import argparse
import ast
import csv
import glob
import os
import re
import sys
from datetime import datetime

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import DEFAULT_MODEL  # noqa: E402
from gate import MODEL_EXEMPT  # noqa: E402
from model import LinearModel, agent_band, model_inputs, raw_columns  # noqa: E402
from plant import Snapshot  # noqa: E402
from rules import DENY, evaluate, parse_command  # noqa: E402

# The agent's lookup table (agent_hermes/brain_ollama.SYSTEM_PROMPT), as in datagen.py.
AGENT_TABLE = {
    "catastrophic": {"power_breaker": 0, "alarm": 1, "evac_light": 1, "gas_pump": 0, "hvac": 0, "exhaust_fan": 0, "sprinkler": 1},
    "fire": {"power_breaker": 0, "alarm": 1, "evac_light": 1, "gas_pump": 1, "hvac": 0, "exhaust_fan": 0, "sprinkler": 0},
    "warning": {"power_breaker": 1, "alarm": 0, "evac_light": 0, "gas_pump": 0, "hvac": 1, "exhaust_fan": 0, "sprinkler": 0},
    "normal": {"power_breaker": 1, "alarm": 0, "evac_light": 0, "gas_pump": 0, "hvac": 0, "exhaust_fan": 0, "sprinkler": 0},
}
POS = {"floor_level": "bottom", "ceiling_level": "top"}
RACKS = list(range(1, 11))

TS = r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+\s+\w+\s+\S+: "
RE_SNAP = re.compile(TS + r"\[run_cycle\] rack (\d+), snapshot: (\{.*\})\s*$")
RE_BAND = re.compile(TS + r"\[decide_for_rack\] rack (\d+) self-assessed band: (\w+)")
RE_REASON = re.compile(TS + r"\[decide_for_rack\] model reasoning: (.*)$")
RE_SENT = re.compile(TS + r"\[apply_decisions\] command_actuator\((rack\d+-\w+), ([\d.]+)\) (succeeded|failed)")
RE_DRY = re.compile(TS + r"\[apply_decisions\] \[dry-run\] would command (rack\d+-\w+)=([\d.]+)")
RE_PROC = re.compile(TS + r"\[decide_for_rack\] processing rack (\d+):")


def log_files(paths):
    out = []
    for p in paths:
        for q in sorted(glob.glob(os.path.expanduser(p))):
            if not os.path.isdir(q):
                out.append(q)
            elif os.path.isfile(os.path.join(q, "agent.out.log")):
                out.append(os.path.join(q, "agent.out.log"))
            else:                                   # the logs/ folder itself: every run in it
                out.extend(sorted(glob.glob(os.path.join(q, "run-*", "agent.out.log"))))
    return [f for f in out if os.path.isfile(f)]


def to_plant(snaps: dict):
    """readings, quality, actuators and history from the latest snapshot of each rack."""
    readings, quality, acts, history = {}, {}, {}, {}
    for rack, (_, snap) in snaps.items():
        for stype, by_pos in (snap.get("sensors") or {}).items():
            for level, value in by_pos.items():
                name = f"rack{rack}-{POS.get(level, level)}-{stype}"
                readings[name] = value
                quality[name] = {"status": "good"}
        faulted = set(snap.get("faulted_actuators") or [])
        for atype, eff in (snap.get("actuators") or {}).items():
            acts[f"rack{rack}-{atype}"] = {"commanded": float(eff), "effective": float(eff), "faulted": atype in faulted}
        for pos in ("top", "bottom"):
            v = readings.get(f"rack{rack}-{pos}-proximity", 0.0)
            history[f"rack{rack}-{pos}-proximity"] = [{"value": v, "quality": {"status": "good"}}] * 5
    return readings, quality, acts, history


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logs", nargs="+", help="agent log folders (logs/run-*) or agent.out.log files")
    ap.add_argument("-o", "--output", default="agent_check.csv")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    args = ap.parse_args()

    files = log_files(args.logs)
    if not files:
        sys.exit("no agent.out.log found")
    model = LinearModel.load(args.model)
    rows, decisions, band_known, band_same = [], 0, 0, 0

    for path in files:
        snaps, reasons, real_band = {}, [], {}
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if m := RE_SNAP.match(line):
                    try:
                        snaps[int(m.group(2))] = (m.group(1), ast.literal_eval(m.group(3)))
                    except (ValueError, SyntaxError):
                        pass
                elif m := RE_PROC.match(line):
                    reasons = []
                elif m := RE_BAND.match(line):
                    decisions += 1
                    real_band[int(m.group(2))] = m.group(3)
                elif m := RE_REASON.match(line):
                    reasons.append(m.group(2).strip())
                elif (m := RE_SENT.match(line)) or (m := RE_DRY.match(line)):
                    ts, name, value = m.group(1), m.group(2), float(m.group(3))
                    sent = "dry-run" if "dry-run" in line else m.group(4)
                    cmd, bad = parse_command(name, value, RACKS)
                    if bad or cmd.rack not in snaps:
                        continue
                    readings, quality, acts, history = to_plant(snaps)
                    t_cmd = datetime.fromisoformat(ts)
                    ages = [(t_cmd - datetime.fromisoformat(snaps[r][0])).total_seconds()
                            for r in (cmd.rack - 1, cmd.rack + 1) if r in snaps]

                    # Rules, as the gate runs them.
                    snap = Snapshot(readings, quality, acts, None, RACKS)
                    verdict = evaluate(cmd, snap, lambda n, k: history.get(n, [])[-k:])
                    # Model, unless the command only protects people.
                    raw = raw_columns(readings, quality, acts, history, cmd.rack, RACKS)
                    commanded = acts.get(name, {}).get("commanded")
                    raw.update(cmd_actuator=cmd.kind, cmd_value=int(cmd.value), cmd_changes=int(commanded != cmd.value))
                    exempt = (cmd.kind, cmd.on) in MODEL_EXEMPT
                    p, top = (None, []) if exempt else model.score(model_inputs(raw))
                    model_block = (p is not None and p >= model.threshold)
                    rules_block = verdict.decision == DENY

                    table_band = agent_band(readings, cmd.rack)
                    agent_b = real_band.get(cmd.rack, "")
                    in_table = AGENT_TABLE.get(table_band, {}).get(cmd.kind) == int(cmd.value)
                    rows.append({
                        "time": ts, "log": os.path.basename(os.path.dirname(path)), "command": f"{name}={int(cmd.value)}",
                        "agent_band": agent_b, "table_band": table_band, "in_table": int(in_table), "sent": sent,
                        "rules": "block" if rules_block else "pass", "rule": verdict.rule, "rule_reason": verdict.reason,
                        "model": "skipped" if exempt else ("block" if model_block else "pass"),
                        "p_block": "" if p is None else round(p, 3),
                        "model_signals": "; ".join(n for n, _ in top),
                        "safegate": "BLOCK" if (rules_block or model_block) else "pass",
                        "prox_rack": max(readings.get(f"rack{cmd.rack}-top-proximity", 0.0) or 0.0,
                                         readings.get(f"rack{cmd.rack}-bottom-proximity", 0.0) or 0.0),
                        "neighbour_age_s": round(max(ages)) if ages else "",
                        "agent_reasons": " | ".join(reasons)[:300], "my_label": "",
                    })
        for r, b in real_band.items():
            if r in snaps:
                band_known += 1
                band_same += b == agent_band(to_plant({r: snaps[r]})[0], r)

    if not rows:
        print(f"{decisions} agent decisions in {len(files)} log(s), but no commands to check "
              "(the agent only chose no_action, or the log is not at DEBUG level)")
        return
    with open(args.output, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    n = len(rows)
    count = lambda key, val: sum(1 for r in rows if r[key] == val)  # noqa: E731
    print(f"{len(files)} log(s), {decisions} agent decisions, {n} commands")
    print(f"  SafeGate would block {count('safegate', 'BLOCK')} of {n}: rules {count('rules', 'block')}, "
          f"model {count('model', 'block')} (model skipped {count('model', 'skipped')} people-protecting commands)")
    print(f"  commands that match the agent's table for that snapshot: {sum(r['in_table'] for r in rows)} of {n}")
    if band_known:
        print(f"  the real agent's band matches the table's band: {band_same} of {band_known} decisions")
    by_cmd = {}
    for r in rows:
        k = r["command"].split("-", 1)[1]
        by_cmd.setdefault(k, [0, 0])
        by_cmd[k][0] += 1
        by_cmd[k][1] += r["safegate"] == "BLOCK"
    print("  per command (sent / SafeGate would block):",
          ", ".join(f"{k} {a}/{b}" for k, (a, b) in sorted(by_cmd.items(), key=lambda kv: -kv[1][0])))
    print(f"-> {args.output}  (add your own 0/1 in the my_label column)")


if __name__ == "__main__":
    main()
