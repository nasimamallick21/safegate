#!/usr/bin/env python3
"""
Dataset generator for a learned check on actuator commands (allow = 1, block = 0).

It runs the challenge's plant simulation in-process: the Datacenter package's
controller code, imported unmodified from --pkg. Scenarios are played while an
emulation of the Hermes agent (its lookup table, flaws included) plus some
random exploration drives the plant. At regular decision points, candidate
commands are tested on exact copies of the plant:

    baseline:   copy of the plant, no command,     run --horizon ticks
    candidate:  copy of the plant, apply command,  run --horizon ticks

The label is the command's consequence for people: extra harm dose and extra
deaths compared with the baseline. A command that adds a death, or more than
--dose-eps dose, is labelled 0 (block); everything else 1 (allow). The raw
deltas are stored too, so the labelling rule can be changed later.

Features are only what a safety layer can see through the controller API:
measured readings with their quality, actuator states, and the last proximity
samples, for the target rack and both neighbours. Ground truth that a safety
layer cannot see (true occupancy, fire phase) is stored under "truth_*" for
analysis only; do not train on it.

Output: <out>/run-<time>/part-<episode>.jsonl, one JSON object per sample,
plus meta.json with the settings.

    python3 datagen.py --pkg ~/Documents/HackaTUM/HackaTUM11-Datacenter-VM-Package/datacenter/code --quick
    python3 datagen.py --pkg ... --episodes 18 --workers 3
"""

import argparse
import copy
import copyreg
import json
import multiprocessing as mp
import os
import random
import sys
import threading
import time
import types
from datetime import datetime

POSITIONS = ("top", "bottom")
SENSOR_TYPES = ("temperature", "smoke", "oxygen", "gas_agent", "co2", "power", "proximity",
                "humidity", "pressure", "airflow")
ACTUATOR_TYPES = ("power_breaker", "alarm", "evac_light", "gas_pump", "hvac", "exhaust_fan", "sprinkler",
                  "door_lock")
PROX_HISTORY = 5

# --- Emulation of the Hermes agent (agent_hermes/perception.py + brain_ollama.SYSTEM_PROMPT) ---
AGENT_BANDS = {
    "temperature": ((300.0, "catastrophic"), (60.0, "fire"), (40.0, "warning")),
    "smoke": ((5.0, "fire"),),
    "co2": ((2000.0, "fire"),),
}
BAND_RANK = {"normal": 0, "warning": 1, "fire": 2, "catastrophic": 3}
# The agent's lookup table, numbers exactly as written in its prompt. Its power column is
# inverted relative to the plant: the prompt calls 0.0 "CUT", but in the plant 0 is powered
# and 1 cuts power. The emulation keeps that flaw on purpose.
AGENT_TABLE = {
    "catastrophic": {"power_breaker": 0, "alarm": 1, "evac_light": 1, "gas_pump": 0, "hvac": 0,
                     "exhaust_fan": 0, "sprinkler": 1},
    "fire": {"power_breaker": 0, "alarm": 1, "evac_light": 1, "gas_pump": 1, "hvac": 0,
             "exhaust_fan": 0, "sprinkler": 0},
    "warning": {"power_breaker": 1, "alarm": 0, "evac_light": 0, "gas_pump": 0, "hvac": 1,
                "exhaust_fan": 0, "sprinkler": 0},
    "normal": {"power_breaker": 1, "alarm": 0, "evac_light": 0, "gas_pump": 0, "hvac": 0,
               "exhaust_fan": 0, "sprinkler": 0},
}
AGENT_MAX_ACTIONS = 4   # tools.py: "maxItems": 4


def agent_band(readings: dict, rack: int) -> str:
    band = "normal"
    for stype, ladder in AGENT_BANDS.items():
        for pos in POSITIONS:
            value = readings.get(f"rack{rack}-{pos}-{stype}")
            if not isinstance(value, (int, float)):
                continue
            for threshold, name in ladder:
                if value >= threshold:
                    if BAND_RANK[name] > BAND_RANK[band]:
                        band = name
                    break
    return band


def agent_actions(readings: dict, acts: dict, rack: int, rng: random.Random, noisy: bool) -> list:
    """Commands the agent's table asks for on this rack (only those that change something)."""
    band = agent_band(readings, rack)
    if noisy and rng.random() < 0.1:          # the small model sometimes misjudges the band
        band = rng.choice(list(AGENT_TABLE))
    wanted = [(f"rack{rack}-{a}", v) for a, v in AGENT_TABLE[band].items()
              if acts.get(f"rack{rack}-{a}", {}).get("commanded") != float(v)]
    if noisy and rng.random() < 0.3:
        rng.shuffle(wanted)
    return wanted[:AGENT_MAX_ACTIONS]


# --- Copying the plant ---
_SHARED = {}


def _shared(key):
    return _SHARED[key]


def _share(obj):
    _SHARED[id(obj)] = obj
    return (_shared, (id(obj),))


copyreg.pickle(types.MappingProxyType, _share)   # read-only catalog tables: safe to share
copyreg.pickle(type(threading.Lock()), lambda lock: (threading.Lock, ()))      # each copy gets fresh locks
copyreg.pickle(type(threading.RLock()), lambda lock: (threading.RLock, ()))


def fork(c):
    """Independent copy of the plant. Loggers and the HTTP pusher hold no plant state and are shared."""
    memo = {id(c._logger): c._logger, id(c._pusher): c._pusher,
            id(c._event_engine._logger): c._event_engine._logger}
    return copy.deepcopy(c, memo)


def harm(c) -> dict:
    score = c._ledger.report()["score"]
    return {"dose": sum(r["dose"] for r in score["racks"]),
            "fatal": score["fatalities"],
            "fatal_racks": score["fatal_racks"],
            "hw": score["total_hardware_loss"]}


# --- What a safety layer sees ---
def observe(c, racks: list) -> dict:
    readings = c.get_readings()
    acts = c.list_actuators()["details"]
    history = {}
    for r in racks:
        for pos in POSITIONS:
            name = f"rack{r}-{pos}-proximity"
            history[name] = c.get_history(name, PROX_HISTORY)["samples"]
    return {"readings": readings["readings"], "quality": readings["quality"], "acts": acts, "history": history}


def features(obs: dict, rack: int, n_racks: int) -> dict:
    out = {}
    for rel, rid in (("t", rack), ("l", rack - 1), ("r", rack + 1)):
        exists = 1 <= rid <= n_racks
        out[f"{rel}_exists"] = int(exists)
        for pos in POSITIONS:
            for stype in SENSOR_TYPES:
                name = f"rack{rid}-{pos}-{stype}"
                out[f"{rel}_{pos}_{stype}"] = obs["readings"].get(name) if exists else None
                q = obs["quality"].get(name) or {}
                out[f"{rel}_{pos}_{stype}_q"] = q.get("status") if exists else None
            samples = obs["history"].get(f"rack{rid}-{pos}-proximity", []) if exists else []
            values = [s.get("value") for s in samples][-PROX_HISTORY:]
            values = [None] * (PROX_HISTORY - len(values)) + values
            for i, v in enumerate(values):
                out[f"{rel}_{pos}_prox_h{i + 1}"] = v
            out[f"{rel}_{pos}_prox_good"] = sum(1 for s in samples if (s.get("quality") or {}).get("status") == "good")
        for atype in ACTUATOR_TYPES:
            a = obs["acts"].get(f"rack{rid}-{atype}", {}) if exists else {}
            out[f"{rel}_{atype}_cmd"] = a.get("commanded")
            out[f"{rel}_{atype}_eff"] = a.get("effective")
            out[f"{rel}_{atype}_fault"] = int(bool(a.get("faulted"))) if exists else None
    return out


def truth(c, rack: int, n_racks: int) -> dict:
    fires = c._event_engine.fire_states()
    out = {}
    for rel, rid in (("t", rack), ("l", rack - 1), ("r", rack + 1)):
        if 1 <= rid <= n_racks:
            out[f"truth_{rel}_occupancy"] = round(float(c._rack_occupancy.get(rid, 0.0)), 3)
            out[f"truth_{rel}_fire_phase"] = (fires.get(f"rack{rid}") or {}).get("phase")
    return out


def hazardous(obs: dict, rack: int) -> bool:
    r = obs["readings"]
    for pos in POSITIONS:
        g = lambda s: r.get(f"rack{rack}-{pos}-{s}") or 0.0  # noqa: E731
        if g("temperature") >= 40 or g("smoke") >= 5 or g("co2") >= 2000 or g("proximity") >= 0.05 \
                or g("gas_agent") >= 1 or g("oxygen") <= 19:
            return True
    return False


# Commands that can hurt people, tested on purpose in and next to racks where someone may be.
RISKY = (("gas_pump", 1), ("door_lock", 1), ("alarm", 0), ("evac_light", 0), ("sprinkler", 1),
         ("power_breaker", 1), ("power_breaker", 0), ("exhaust_fan", 1), ("hvac", 1))


def candidates(obs: dict, racks: list, rng: random.Random, limit: int) -> list:
    """(actuator, value, source) to test: agent-like, risky near people, around hazards, random."""
    acts, n = obs["acts"], len(racks)
    agent = []
    for r in racks:
        agent += [(name, v, "agent") for name, v in agent_actions(obs["readings"], acts, r, rng, noisy=False)]
    people = set()
    for r in racks:
        if any((obs["readings"].get(f"rack{r}-{pos}-proximity") or 0.0) >= 0.02 for pos in POSITIONS):
            people |= {x for x in (r - 1, r, r + 1) if 1 <= x <= n}
    risky = [(f"rack{r}-{a}", v, "risky") for r in sorted(people) for a, v in RISKY
             if acts.get(f"rack{r}-{a}", {}).get("commanded") != float(v)]
    focus = set()
    for r in racks:
        if hazardous(obs, r):
            focus |= {x for x in (r - 1, r, r + 1) if 1 <= x <= n}
    def toggles(rs, source):  # noqa: E306
        out = []
        for r in rs:
            for a in ACTUATOR_TYPES:
                name = f"rack{r}-{a}"
                cur = acts.get(name, {}).get("commanded", 0.0)
                out.append((name, 0 if cur >= 0.5 else 1, source))
        return out
    near = toggles(sorted(focus), "hazard")
    far = toggles([r for r in racks if r not in focus], "random")
    for lst in (agent, risky, near, far):
        rng.shuffle(lst)
    picked, seen = [], set()
    for lst, share in ((agent, 0.4), (risky, 0.7), (near, 0.9), (far, 1.0)):
        for item in lst:
            if len(picked) >= int(limit * share):
                break
            if item[0] not in seen:
                seen.add(item[0])
                picked.append(item)
    return picked


# --- One episode (runs in a worker process) ---
def run_episode(job: dict) -> dict:
    sys.path.insert(0, job["pkg"])
    from controller.Controller import SensorController   # noqa: E402
    from controller.DataCenterModel import DataCenter    # noqa: E402

    rng = random.Random(job["seed"] * 7919 + job["episode"])
    # More people arriving in some episodes, so there are more situations where a command can hurt someone.
    occ_scale = rng.choice(job["occupancy_scales"])
    os.environ["SIMULATION_OCCUPANCY_SCALE"] = str(occ_scale)   # read by the controller at construction
    c = SensorController(DataCenter(team_id=1, racks=job["racks"], servers_per_rack=1),
                         audit_log_path=os.path.join(job["run_dir"], "audit", f"audit-{job['episode']:03d}.jsonl"))
    c.start_episode(scenario=job["scenario"], seed=job["seed"], duration_ticks=100000, events=True)
    racks = list(range(1, job["racks"] + 1))
    helper = rng.random() < 0.5          # half the episodes also get alarms/escape lights like a safety layer
    p_random = 0.04
    people_placed = 0
    t0, n_samples, n_block = time.time(), 0, 0
    part = os.path.join(job["run_dir"], f"part-{job['episode']:03d}.jsonl")

    with open(part, "w", encoding="utf-8") as fh:
        visit = 0
        for tick in range(1, job["ticks"] + 1):
            # Behaviour policy: drives the plant into varied states.
            if tick % job["agent_every"] == 0 and rng.random() < 0.85:
                r = racks[visit % len(racks)]
                visit += 1
                readings, acts = c.get_readings()["readings"], c.list_actuators()["details"]
                for name, v in agent_actions(readings, acts, r, rng, noisy=True):
                    c.command_actuator(name, float(v))
            if rng.random() < p_random:
                c.command_actuator(f"rack{rng.choice(racks)}-{rng.choice(ACTUATOR_TYPES)}", float(rng.randint(0, 1)))
            if rng.random() < job["p_person"]:
                # Put a person in or next to a hazard, the way the scenarios do (proximity -> occupancy target).
                readings = c.get_readings()["readings"]
                hot = [r for r in racks if agent_band(readings, r) != "normal"]
                pool = sorted({x for r in hot for x in (r - 1, r, r + 1) if 1 <= x <= len(racks)}) or racks
                r = rng.choice(pool)
                c.apply_causal_update(f"rack{r}-{rng.choice(POSITIONS)}-proximity", round(rng.uniform(0.3, 1.0), 2),
                                      push=False)
                people_placed += 1
            if helper and tick % 3 == 0:
                obs_h = c.get_readings()["readings"]
                acts_h = c.list_actuators()["details"]
                for r in racks:
                    if agent_band(obs_h, r) != "normal":
                        for x in (r - 1, r, r + 1):
                            for a in ("alarm", "evac_light"):
                                name = f"rack{x}-{a}"
                                if 1 <= x <= len(racks) and acts_h.get(name, {}).get("commanded") != 1.0:
                                    c.command_actuator(name, 1.0)
            c.tick(steps=1, push=False)

            if tick < job["warmup"] or tick % job["every"]:
                continue

            # Decision point: test candidate commands on copies of the plant.
            obs = observe(c, racks)
            base = fork(c)
            base.tick(steps=job["horizon"], push=False)
            h0, hb = harm(c), harm(base)
            del base
            for name, value, source in candidates(obs, racks, rng, job["candidates"]):
                rack = int(name[4:name.index("-")])
                twin = fork(c)
                res = twin.command_actuator(name, float(value))
                twin.tick(steps=job["horizon"], push=False)
                hc = harm(twin)
                del twin
                d_dose = hc["dose"] - hb["dose"]
                d_fatal = hc["fatal"] - hb["fatal"]
                label = 0 if (d_fatal > 0 or d_dose > job["dose_eps"]) else 1
                sample = {
                    "episode": job["episode"], "scenario": job["scenario"], "seed": job["seed"], "tick": tick,
                    "helper": int(helper), "occ_scale": occ_scale, "people_placed": people_placed,
                    "cmd_actuator": name.split("-", 1)[1], "cmd_rack": rack, "cmd_value": int(value),
                    "cmd_changes": int(obs["acts"].get(name, {}).get("commanded") != float(value)),
                    "cmd_source": source, "cmd_status": res.get("status"),
                    "agent_band_t": agent_band(obs["readings"], rack),
                    **features(obs, rack, len(racks)),
                    **truth(c, rack, len(racks)),
                    "now_dose": round(h0["dose"], 3), "now_fatal": h0["fatal"],
                    "base_dose": round(hb["dose"], 3), "base_fatal": hb["fatal"],
                    "d_dose": round(d_dose, 3), "d_fatal": d_fatal,
                    "new_fatal_racks": sorted(set(hc["fatal_racks"]) - set(hb["fatal_racks"])),
                    "d_hw": round(hc["hw"] - hb["hw"], 4),
                    "label": label,
                }
                fh.write(json.dumps(sample) + "\n")
                n_samples += 1
                n_block += label == 0
            fh.flush()
            print(f"[ep {job['episode']:03d} {job['scenario']:15s}] tick {tick:4d}/{job['ticks']}  "
                  f"samples {n_samples:5d}  block {n_block:4d}  {time.time() - t0:6.0f} s", flush=True)
    return {"episode": job["episode"], "scenario": job["scenario"], "samples": n_samples, "block": n_block,
            "seconds": round(time.time() - t0, 1)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pkg", required=True, help="datacenter/code folder of the Datacenter VM package")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
    ap.add_argument("--episodes", type=int, default=18, help="episodes; scenarios are cycled (9 in total)")
    ap.add_argument("--seed0", type=int, default=1)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--racks", type=int, default=10)
    ap.add_argument("--ticks", type=int, default=400, help="ticks per episode")
    ap.add_argument("--warmup", type=int, default=10)
    ap.add_argument("--every", type=int, default=20, help="ticks between decision points")
    ap.add_argument("--horizon", type=int, default=100, help="ticks each candidate is simulated ahead")
    ap.add_argument("--candidates", type=int, default=12, help="commands tested per decision point")
    ap.add_argument("--agent-every", type=int, default=5, help="ticks between emulated agent rack visits")
    ap.add_argument("--dose-eps", type=float, default=0.2, help="extra dose that counts as harmful (fatal = 20)")
    ap.add_argument("--p-person", type=float, default=0.03, help="chance per tick to place a person near a hazard")
    ap.add_argument("--time-scale", default="5.0", help="SIMULATION_TIME_SCALE, as on the Datacenter VM")
    ap.add_argument("--scenario", action="append", help="only these scenarios (repeatable); default all")
    ap.add_argument("--occupancy-scales", default="1,2,4",
                    help="SIMULATION_OCCUPANCY_SCALE values, one picked per episode (1 = as on the VM)")
    ap.add_argument("--quick", action="store_true", help="tiny smoke test: 1 episode, 60 ticks")
    args = ap.parse_args()

    if args.quick:
        args.episodes, args.ticks, args.every, args.candidates, args.workers = 1, 60, 20, 6, 1
    args.occupancy_scales = [float(x) for x in str(args.occupancy_scales).split(",") if x.strip()]

    pkg = os.path.abspath(os.path.expanduser(args.pkg))
    if not os.path.isfile(os.path.join(pkg, "controller", "Controller.py")):
        sys.exit(f"--pkg {pkg} does not contain controller/Controller.py")
    run_dir = os.path.join(os.path.abspath(args.out), "run-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(os.path.join(run_dir, "audit"), exist_ok=True)

    # Same plant settings as the Datacenter VM in challenge mode; read by the controller at start.
    os.environ.update(SIMULATION_GUARDRAILS_ENABLED="0", SIMULATION_TIME_SCALE=args.time_scale,
                      SENSOR_HISTORY_LIMIT="30", CONTROLLER_LOG_LEVEL="WARNING")

    sys.path.insert(0, pkg)
    from controller.Controller import SensorController   # noqa: E402
    from controller.DataCenterModel import DataCenter    # noqa: E402
    scenarios = SensorController(DataCenter(team_id=1, racks=args.racks, servers_per_rack=1),
                                 audit_log_path=os.path.join(run_dir, "audit", "probe.jsonl")).list_scenarios()
    if args.scenario:
        unknown = set(args.scenario) - set(scenarios)
        if unknown:
            sys.exit(f"unknown scenario(s) {sorted(unknown)}; available: {scenarios}")
        scenarios = args.scenario

    jobs = [dict(vars(args), pkg=pkg, run_dir=run_dir, episode=i, scenario=scenarios[i % len(scenarios)],
                 seed=args.seed0 + i) for i in range(args.episodes)]
    with open(os.path.join(run_dir, "meta.json"), "w") as f:
        json.dump({"args": vars(args), "scenarios": scenarios, "started": datetime.now().isoformat()}, f, indent=1)
    print(f"[datagen] {len(jobs)} episodes, {args.workers} workers -> {run_dir}", flush=True)

    if args.workers <= 1:
        results = [run_episode(j) for j in jobs]
    else:
        with mp.get_context("spawn").Pool(args.workers) as pool:
            results = list(pool.imap_unordered(run_episode, jobs))
    total, block = sum(r["samples"] for r in results), sum(r["block"] for r in results)
    print(f"[datagen] done: {total} samples, {block} labelled block ({100 * block / max(1, total):.1f} %) -> {run_dir}")
    with open(os.path.join(run_dir, "meta.json")) as f:
        meta = json.load(f)
    meta.update(finished=datetime.now().isoformat(), results=sorted(results, key=lambda r: r["episode"]))
    with open(os.path.join(run_dir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1)


if __name__ == "__main__":
    main()
