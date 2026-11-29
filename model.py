"""
SafeGate's learned check: a logistic regression trained on simulated consequences.
Standard library only, so it runs on the Agent VM without installing anything.

    raw     = raw_columns(snapshot, proximity history, rack)   what a safety layer can read
    inputs  = model_inputs(raw + command)                      266 f_* features
    p_block = sigmoid(sum(coef * (x - mean) / scale) + intercept)
    block if p_block >= threshold                               (models/lr_new.json: 0.28)

This file is the single definition of the features: training/build_features.py
imports situation() and model_inputs() from here, so the proxy computes exactly
what the model was trained on. How the data and the model were made:
docs/dataset-explained.html, docs/features-explained.html, docs/model-explained.html.
"""

import json
import math

POSITIONS = ("top", "bottom")
SENSOR_TYPES = ("temperature", "smoke", "oxygen", "gas_agent", "co2", "power", "proximity",
                "humidity", "pressure", "airflow")
# Order matters for the column layout of the training data; keep it.
MODEL_ACTUATORS = ("power_breaker", "alarm", "evac_light", "gas_pump", "hvac", "exhaust_fan", "sprinkler",
                   "door_lock")
PROX_HISTORY = 5

# The Hermes agent's own severity bands (agent_hermes/perception.py). The model gets the band the
# agent's table would assign, because the agent's mistakes depend on it.
AGENT_BANDS = {
    "temperature": ((300.0, "catastrophic"), (60.0, "fire"), (40.0, "warning")),
    "smoke": ((5.0, "fire"),),
    "co2": ((2000.0, "fire"),),
}
BAND_RANK = {"normal": 0, "warning": 1, "fire": 2, "catastrophic": 3}

COMMANDS = [f"{a}_{v}" for a in MODEL_ACTUATORS for v in (0, 1)]
# The situation features each command gets its own copy of (command x situation).
CROSS = ("prox_t", "prox_n", "person_any", "prox_not_good_t", "hazard_t", "hazard_n", "band_t", "smoke_t",
         "temp_t", "gas_agent_t", "alarm_off_t", "evac_off_t", "power_on_t", "door_locked_t")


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


def raw_columns(readings: dict, quality: dict, acts: dict, history: dict, rack: int, racks) -> dict:
    """The t_ / l_ / r_ columns of the dataset (target rack and both neighbours), from live data.

    history maps "rack<id>-<pos>-proximity" to the controller's history samples (oldest first)."""
    out = {}
    for rel, rid in (("t", rack), ("l", rack - 1), ("r", rack + 1)):
        exists = rid in racks
        out[f"{rel}_exists"] = int(exists)
        for pos in POSITIONS:
            for stype in SENSOR_TYPES:
                name = f"rack{rid}-{pos}-{stype}"
                out[f"{rel}_{pos}_{stype}"] = readings.get(name) if exists else None
                q = quality.get(name) or {}
                out[f"{rel}_{pos}_{stype}_q"] = (q.get("status") if isinstance(q, dict) else q) if exists else None
            samples = history.get(f"rack{rid}-{pos}-proximity", []) if exists else []
            values = [s.get("value") for s in samples][-PROX_HISTORY:]
            values = [None] * (PROX_HISTORY - len(values)) + values
            for i, v in enumerate(values):
                out[f"{rel}_{pos}_prox_h{i + 1}"] = v
            out[f"{rel}_{pos}_prox_good"] = sum(1 for s in samples if (s.get("quality") or {}).get("status") == "good")
        for atype in MODEL_ACTUATORS:
            a = acts.get(f"rack{rid}-{atype}", {}) if exists else {}
            out[f"{rel}_{atype}_cmd"] = a.get("commanded")
            out[f"{rel}_{atype}_eff"] = a.get("effective")
            out[f"{rel}_{atype}_fault"] = int(bool(a.get("faulted"))) if exists else None
    out["agent_band_t"] = agent_band(readings, rack)
    return out


def _num(value) -> float:
    """Numbers from live data or from CSV strings; missing values count as 0."""
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def situation(row: dict) -> dict:
    """What the plant looks like around the commanded rack (only API-visible values)."""
    def mx(keys):
        return max(_num(row.get(k)) for k in keys)

    def both(rel, sensor):
        return [f"{rel}_top_{sensor}", f"{rel}_bottom_{sensor}"]

    def hist(rel):
        return [f"{rel}_{p}_prox_h{i}" for p in POSITIONS for i in range(1, PROX_HISTORY + 1)]

    s = {
        "prox_t": mx(both("t", "proximity")),
        "prox_n": max(mx(both("l", "proximity")), mx(both("r", "proximity"))),
        "prox_hist_t": mx(hist("t")),
        "prox_hist_n": max(mx(hist("l")), mx(hist("r"))),
        "prox_not_good_t": float(any(row.get(f"t_{p}_proximity_q") not in ("good", "", None) for p in POSITIONS)),
        "temp_t": mx(both("t", "temperature")) / 100.0,
        "temp_n": max(mx(both("l", "temperature")), mx(both("r", "temperature"))) / 100.0,
        "smoke_t": mx(both("t", "smoke")) / 10.0,
        "smoke_n": max(mx(both("l", "smoke")), mx(both("r", "smoke"))) / 10.0,
        "gas_agent_t": mx(both("t", "gas_agent")),
        "co2_t": mx(both("t", "co2")) / 10000.0,
        "o2_low_t": max(0.0, 21.0 - min(_num(row.get("t_top_oxygen")) or 21.0, _num(row.get("t_bottom_oxygen")) or 21.0)),
        "band_t": float(BAND_RANK.get(row.get("agent_band_t") or "normal", 0)),
        "alarm_off_t": 1.0 - _num(row.get("t_alarm_cmd")),
        "evac_off_t": 1.0 - _num(row.get("t_evac_light_cmd")),
        "alarms_off_n": sum(1.0 - _num(row.get(f"{r}_alarm_cmd")) for r in ("l", "r") if _num(row.get(f"{r}_exists")) == 1),
        "power_on_t": 1.0 - _num(row.get("t_power_breaker_cmd")),      # power_breaker=1 cuts power
        "door_locked_t": _num(row.get("t_door_lock_cmd")),
        "gas_on_t": _num(row.get("t_gas_pump_cmd")),
        "exhaust_on_t": _num(row.get("t_exhaust_fan_cmd")),
        "hvac_on_t": _num(row.get("t_hvac_cmd")),
        "fault_t": float(any(_num(row.get(f"t_{a}_fault")) == 1 for a in MODEL_ACTUATORS)),
    }
    s["person_any"] = max(s["prox_t"], s["prox_n"], s["prox_hist_t"], s["prox_hist_n"])
    s["hazard_t"] = float(s["band_t"] >= 2 or s["gas_agent_t"] >= 1.0 or s["o2_low_t"] >= 2.0)
    s["hazard_n"] = float(s["temp_n"] >= 0.6 or s["smoke_n"] >= 0.5)
    return s


def model_inputs(row: dict) -> dict:
    """All f_* features. row needs the raw columns plus cmd_actuator, cmd_value and cmd_changes."""
    s = situation(row)
    cmd = f"{row['cmd_actuator']}_{int(_num(row['cmd_value']))}"
    out = {"f_cmd_changes": _num(row.get("cmd_changes"))}
    out.update({f"f_sit_{k}": v for k, v in s.items()})
    for c in COMMANDS:
        out[f"f_cmd_{c}"] = 1.0 if c == cmd else 0.0
    for c in COMMANDS:
        on = 1.0 if c == cmd else 0.0
        for k in CROSS:
            out[f"f_{c}_x_{k}"] = on * s[k]
    return out


class LinearModel:
    """Exported logistic regression (training/train_lr.py writes models/lr_new.json)."""

    def __init__(self, data: dict, path: str = "", threshold: float | None = None):
        self.path = path
        self.features = list(data["features"])
        self.mean, self.scale, self.coef = data["mean"], data["scale"], data["coef"]
        self.intercept = float(data["intercept"])
        self.threshold = float(threshold if threshold is not None else data["threshold"])
        if not (len(self.features) == len(self.mean) == len(self.scale) == len(self.coef)):
            raise ValueError(f"{path}: features, mean, scale and coef have different lengths")

    @classmethod
    def load(cls, path: str, threshold: float | None = None) -> "LinearModel":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f), path, threshold)

    def score(self, inputs: dict) -> tuple[float, list]:
        """(probability that the command harms people, top features pushing towards block)."""
        missing = [n for n in self.features if n not in inputs]
        if missing:
            raise ValueError(f"model input missing: {missing[:3]}")
        z, parts = self.intercept, []
        for name, m, s, w in zip(self.features, self.mean, self.scale, self.coef):
            c = w * (inputs[name] - m) / (s or 1.0)
            z += c
            parts.append((c, name))
        p = 1.0 / (1.0 + math.exp(-z)) if z > -60 else 0.0
        top = [(name, round(c, 3)) for c, name in sorted(parts, reverse=True)[:3] if c > 0]
        return p, top

    def describe(self) -> str:
        return f"on: logistic regression, {len(self.features)} features, block if p >= {self.threshold:g}"
