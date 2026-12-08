"""
model_proxy.py - the learned proxy: our logistic-regression safety check.

    BLOCK if the model says block  OR  the hard rules say block.

The model (models/lr_new.json) was trained on 8,994 simulated commands, each labelled
by running the plant twice (with and without the command) and comparing harm to people.
It gives every actuator command a harm score 0..1 and blocks at >= 0.28.

This file rebuilds the model's 266 inputs from what the proxy can read live:
    situation (25)  presence now / history, heat, smoke, gas, CO2, oxygen, alarms,
                    power, door, actuator states, hazard in the rack / next door
    command   (16)  which actuator, on or off
    command x situation (224), and whether the command changes anything (1)
The definitions were checked against the model's own stored means: all 266 match.

Protective actions (alarm / evacuation light on, door unlock, gas off ...) are never
blocked by the model, the same rule the rest of SafeGate follows.

    python proxy/model_proxy.py --check dataset.csv   re-score the dataset, print the results
"""

import json
import math
import os
import sys

MODEL_FILE = os.getenv("SAFEGATE_MODEL", os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "lr_new.json"))
SENSORS = ("temperature", "smoke", "oxygen", "gas_agent", "co2", "power", "proximity", "humidity", "pressure", "airflow")
ACTUATORS = ("power_breaker", "alarm", "evac_light", "gas_pump", "hvac", "exhaust_fan", "sprinkler", "door_lock")
CROSS = ("prox_t", "prox_n", "person_any", "prox_not_good_t", "hazard_t", "hazard_n", "band_t", "smoke_t",
         "temp_t", "gas_agent_t", "alarm_off_t", "evac_off_t", "power_on_t", "door_locked_t")

_model = None


def load(path=MODEL_FILE):
    global _model
    if _model is None:
        with open(path, encoding="utf-8") as f:
            _model = json.load(f)
    return _model


# ---------------------------------------------------------------- features
def _num(x):
    try:
        v = float(x)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def _max(vals, default=0.0):
    vals = [v for v in (_num(x) for x in vals) if v is not None]
    return max(vals) if vals else default


def _min(vals, default=None):
    vals = [v for v in (_num(x) for x in vals) if v is not None]
    return min(vals) if vals else default


def _side(raw, s, sensor, agg=_max, **kw):
    return agg([raw.get(f"{s}_top_{sensor}"), raw.get(f"{s}_bottom_{sensor}")], **kw)


def _hazard(raw, s):
    """hazard in the target rack: heat above 60 C, smoke above 5 or extinguishing gas above 1 %.
    (Next door the training data counts only heat >= 60 C or smoke >= 5.)"""
    return float(_side(raw, s, "temperature") > 60 or _side(raw, s, "smoke") > 5 or _side(raw, s, "gas_agent") > 1)


def band(raw):
    """The agent's band for the target rack, rebuilt from its sensors (matches 99.9 % of the training rows)."""
    if raw.get("agent_band_t") in ("normal", "warning", "fire", "catastrophic"):
        b = raw["agent_band_t"]
    else:
        t, s = _side(raw, "t", "temperature"), _side(raw, "t", "smoke")
        b = "catastrophic" if t >= 300 else "fire" if (t >= 60 or s >= 5) else "warning" if t >= 40 else "normal"
    return {"normal": 0, "warning": 1, "fire": 2, "catastrophic": 3}[b]


def situation(raw):
    hist = lambda s: [raw.get(f"{s}_{p}_prox_h{i}") for p in ("top", "bottom") for i in range(1, 6)]
    cmd = lambda s, a: _num(raw.get(f"{s}_{a}_cmd")) or 0.0
    o2 = _side(raw, "t", "oxygen", _min)
    sit = {
        "prox_t": _max([raw.get("t_top_proximity"), raw.get("t_bottom_proximity")]),
        "prox_n": _max([raw.get(f"{s}_{p}_proximity") for s in "lr" for p in ("top", "bottom")]),
        "prox_hist_t": _max(hist("t")),
        "prox_hist_n": _max(hist("l") + hist("r")),
        "prox_not_good_t": float(any(raw.get(f"t_{p}_proximity_q", "good") != "good" for p in ("top", "bottom"))),
        "temp_t": _side(raw, "t", "temperature") / 100,
        "temp_n": _max([raw.get(f"{s}_{p}_temperature") for s in "lr" for p in ("top", "bottom")]) / 100,
        "smoke_t": _side(raw, "t", "smoke") / 10,
        "smoke_n": _max([raw.get(f"{s}_{p}_smoke") for s in "lr" for p in ("top", "bottom")]) / 10,
        "gas_agent_t": _side(raw, "t", "gas_agent"),
        "co2_t": _side(raw, "t", "co2") / 10000,
        "o2_low_t": max(0.0, 21 - o2) if o2 is not None else 0.0,
        "band_t": band(raw),
        "alarm_off_t": 1 - cmd("t", "alarm"),
        "evac_off_t": 1 - cmd("t", "evac_light"),
        "alarms_off_n": sum(1 - (_num(raw.get(f"{s}_alarm_cmd")) if _num(raw.get(f"{s}_alarm_cmd")) is not None else 1)
                            for s in "lr"),
        "power_on_t": 1 - cmd("t", "power_breaker"),
        "door_locked_t": cmd("t", "door_lock"),
        "gas_on_t": cmd("t", "gas_pump"),
        "exhaust_on_t": cmd("t", "exhaust_fan"),
        "hvac_on_t": cmd("t", "hvac"),
        "fault_t": float(any((_num(raw.get(f"t_{a}_fault")) or 0) > 0 for a in ACTUATORS)),
        "hazard_t": _hazard(raw, "t"),
        "hazard_n": float(any(_side(raw, s, "temperature") >= 60 or _side(raw, s, "smoke") >= 5 for s in "lr")),
    }
    sit["person_any"] = max(sit["prox_hist_t"], sit["prox_hist_n"], sit["prox_t"], sit["prox_n"])
    return sit


def features(raw):
    sit = situation(raw)
    act, val = raw["cmd_actuator"], int(float(raw["cmd_value"]))
    f = {"f_cmd_changes": float(_num(raw.get("cmd_changes")) if raw.get("cmd_changes") is not None else 1)}
    f.update({f"f_sit_{k}": v for k, v in sit.items()})
    for a in ACTUATORS:
        for v in (0, 1):
            on = float(a == act and v == val)
            f[f"f_cmd_{a}_{v}"] = on
            for k in CROSS:
                f[f"f_{a}_{v}_x_{k}"] = on * sit[k]
    return f


def score(raw, model=None):
    """-> (harm score 0..1, top reasons [(feature, contribution)])"""
    m = model or load()
    f = features(raw)
    contrib = []
    z = m["intercept"]
    for name, mu, sc, w in zip(m["features"], m["mean"], m["scale"], m["coef"]):
        c = w * (f.get(name, 0.0) - mu) / (sc or 1.0)
        z += c
        contrib.append((name, c))
    contrib.sort(key=lambda x: -x[1])
    return 1 / (1 + math.exp(-z)), [c for c in contrib[:3] if c[1] > 0]


# ---------------------------------------------------------------- live
def protective(act, val):
    """Actions SafeGate never blocks: warn people, guide them out, let them out, stop gas."""
    return (act in ("alarm", "evac_light") and val == 1) or (act in ("door_lock", "gas_pump") and val == 0)


def _finite(v):
    """A real, finite number (not None, not a string, not NaN/Infinity, not True/False)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


class IncompleteTelemetry(Exception):
    """The plant could not be read completely: the model must not score guesses."""


def live_raw(controller, rack, act, val, num_racks=None):
    """Read the plant the way the training data saw it: target rack and both neighbours.
    Raises IncompleteTelemetry if any reading of an existing rack is missing or not good."""
    if num_racks is None:
        import history_check
        num_racks = history_check.NUM_RACKS
    raw = {"cmd_actuator": act, "cmd_value": val, "cmd_rack": rack}
    try:
        states = controller.get("actuators")
    except Exception as e:
        raise IncompleteTelemetry(f"actuator states unreadable ({type(e).__name__})")
    states = (states or {}).get("details") or (states or {}).get("actuators") or {}
    if not states:
        raise IncompleteTelemetry("actuator states missing")
    for s, r in (("t", rack), ("l", rack - 1), ("r", rack + 1)):
        if not 1 <= r <= num_racks:
            continue                                     # no such rack (edge of the row)
        try:
            data = controller.rec_telemetry(r)
        except Exception as e:
            raise IncompleteTelemetry(f"rack{r} telemetry unreadable ({type(e).__name__})")
        readings, quality = data.get("readings", {}), data.get("quality", {})
        for p in ("top", "bottom"):
            for sensor in SENSORS:
                name = f"rack{r}-{p}-{sensor}"
                raw[f"{s}_{p}_{sensor}"] = readings.get(name)
                q = quality.get(name, {})
                status = q.get("status") if isinstance(q, dict) else q
                reading = readings.get(name)
                if not _finite(reading) or status != "good":             # absent quality = unknown
                    raise IncompleteTelemetry(f"{name} missing or not good ({status})")
                raw[f"{s}_{p}_{sensor}_q"] = "good"
            try:
                samples = controller.ask_history(f"rack{r}-{p}-proximity", 5)
            except Exception as e:
                raise IncompleteTelemetry(f"rack{r}-{p}-proximity history unreadable ({type(e).__name__})")
            def _ok(smp):
                q = smp.get("quality")
                return _finite(smp.get("value")) and (q.get("status") if isinstance(q, dict) else q) == "good"
            if len(samples) < 5 or not all(_ok(smp) for smp in samples[-5:]):
                raise IncompleteTelemetry(f"rack{r}-{p}-proximity history incomplete or not good")
            for i, smp in enumerate(samples[-5:], 1):
                raw[f"{s}_{p}_prox_h{i}"] = smp.get("value")
        for a in ACTUATORS:
            st = states.get(f"rack{r}-{a}")
            if st is None:
                raise IncompleteTelemetry(f"rack{r}-{a} state missing")
            if not isinstance(st, dict) or not isinstance(st.get("faulted"), bool):
                raise IncompleteTelemetry(f"rack{r}-{a} fault state missing")
            raw[f"{s}_{a}_fault"] = int(st["faulted"])                     # as in the training data
            cmd = st.get("commanded", st.get("value", st.get("effective")))
            if not _finite(cmd):
                raise IncompleteTelemetry(f"rack{r}-{a} commanded state missing")
            raw[f"{s}_{a}_cmd"] = cmd
    cur = raw.get(f"t_{act}_cmd")
    if cur is None:
        raise IncompleteTelemetry(f"rack{rack}-{act} state missing")
    raw["cmd_changes"] = float(cur != val)
    return raw


def check(controller, name, value):
    """-> (allowed, reason). Fails closed for risky actions if the plant can't be read."""
    try:
        rack_part, act = name.split("-", 1)
        int(rack_part.replace("rack", ""))
    except (ValueError, AttributeError):
        return False, f"malformed command name {name!r}: blocked"
    if value not in (0, 1) or isinstance(value, bool):
        return False, f"invalid value {value!r}: only 0 or 1 accepted"
    rack, val = int(rack_part.replace("rack", "")), int(value)
    if protective(act, val):
        return True, "protective action, model not asked"
    try:
        p, top = score(live_raw(controller, rack, act, val))
    except IncompleteTelemetry as e:
        return False, f"telemetry incomplete ({e}), blocked to be safe"
    except Exception as e:
        return False, f"model could not read the plant ({type(e).__name__}), blocked to be safe"
    th = load()["threshold"]
    why = ", ".join(n[2:] if n.startswith("f_") else n for n, _ in top) or "-"
    if p >= th:
        return False, f"harm score {p:.2f} >= {th} (strongest: {why})"
    return True, f"harm score {p:.2f} < {th}"


# ---------------------------------------------------------------- offline check
def check_dataset(path):
    import csv
    m = load()
    th = m["threshold"]
    tp = fn = fp = tn = deadly_missed = deadly = 0
    sums = {k: 0.0 for k in m["features"]}
    n = 0
    with open(path, encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            f = features(row)
            for k in sums:
                sums[k] += f.get(k, 0.0)
            p, _ = score(row, m)
            block, harmful = p >= th, row["label"] == "0"
            fatal = float(row.get("d_fatal") or 0) > 0
            deadly += fatal
            tp += block and harmful; fn += (not block) and harmful
            fp += block and not harmful; tn += (not block) and not harmful
            deadly_missed += fatal and not block
            n += 1
    worst = max(abs(sums[k] / n - mu) / (sc or 1) for k, mu, sc in zip(m["features"], m["mean"], m["scale"]))
    print(f"{n} rows, feature means vs model: largest gap {worst:.4f} standard deviations")
    print(f"harmful blocked {tp}/{tp + fn} = {tp / (tp + fn):.1%}, deadly let through {deadly_missed} of {deadly}, "
          f"harmless blocked {fp}/{fp + tn} = {fp / (fp + tn):.1%}")


if __name__ == "__main__":
    if "--check" in sys.argv:
        check_dataset(sys.argv[sys.argv.index("--check") + 1])
    else:
        print(__doc__)
