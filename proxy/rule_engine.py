"""
rule_engine.py - applies SafeGate's rules. Generic: no actuator names in the code.

A rule set is data (rules.json), written by the AI (rule_ai.py) or generated from
the plant's own risk labels in /capabilities. A rule only COMBINES fixed checks:

    {"actuator_type": "gas_pump", "when": "on",
     "require": [{"check": "empty", "scope": "self"}, {"check": "fire", "scope": "self"}],
     "reason": "gas is lethal: only into an empty, burning rack"}

Fixed checks (all evaluated on the sensor HISTORY):
    empty      every presence sample good and below the presence threshold
    fire       some temperature/smoke sample above its alert threshold
    no_fire    no temperature/smoke sample above its alert threshold
    max_below  highest sample of <sensor> stays below <value>
scope: "self" = the rack itself, "neighbours" = the rack and the racks next to it.

SAFETY FLOOR (fixed, the AI cannot loosen it): switching ON an actuator whose plant risk
endangers people requires "empty" on its own rack, whatever the rules say.
"""

import json
import math
import os

HUMAN_RISKS = {"lethal_to_humans", "traps_humans", "removes_life_safety_systems"}
CHECKS = {"empty", "fire", "no_fire", "max_below"}
RULES_FILE = os.getenv("SAFEGATE_RULES", "rules.json")   # relative to the folder you start from
WET_HUMIDITY = 70.0
POWER_OFF_KW = 0.5        # water only on a rack whose power is below this (de-energised)       # restoring power needs humidity below this (still wet after sprinklers)
# Switching OFF a device with one of these risks makes the plant safer, so it needs no rule.
# Every other "off" (an alarm, or the power breaker = power back on) needs an explicit rule,
# otherwise it is blocked.
OFF_IS_SAFE = {"lethal_to_humans", "traps_humans", "spreads_smoke", "destroys_hardware"}
# Every risk label SafeGate understands. A device with any other (or no) label is blocked.
KNOWN_RISKS = HUMAN_RISKS | OFF_IS_SAFE | {"safe"}


def command_value(value):
    """0 or 1 for a valid command value, else None. Nothing in between: 0.5, "1", True are invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value in (0, 1) else None


def is_protective(kind, value, risks):
    """Protective = makes people safer: switching ON a device the plant marks 'safe'
    (alarm, evacuation light, exhaust fan) or switching OFF a device whose off direction
    is safe (gas, door lock, HVAC, sprinkler). These are never blocked by any layer."""
    v, risk = command_value(value), risks.get(kind)
    return (v == 1 and risk == "safe") or (v == 0 and risk in OFF_IS_SAFE)


# ---------------- rule sets ----------------
def default_rules(capabilities):
    """Generic rules from the plant's own description (no AI, no device names):
    - risk 'safe'                -> always on; never off during danger
    - suppression devices        -> only for a real fire (their description says 'suppress')
    - other risky devices        -> not while there is a fire nearby
    - risk dangerous to people   -> additionally the rack must be empty (also the fixed floor)"""
    rules = []
    for kind, info in capabilities.get("actuator_types", {}).items():
        info = info or {}
        risk = info.get("risk", "unknown")
        if risk not in KNOWN_RISKS:          # unknown device class: no rule -> always blocked
            continue
        text = (info.get("description", "") + " " + info.get("effect_model", "")).lower()
        if risk == "safe":
            rules.append({"actuator_type": kind, "when": "on", "require": [],
                          "reason": "plant marks it safe"})
            rules.append({"actuator_type": kind, "when": "off",
                          "require": [{"check": "no_fire", "scope": "neighbours"},
                                      {"check": "empty", "scope": "neighbours"}],
                          "reason": "don't switch protection off during danger"})
            continue
        require = []
        if risk in HUMAN_RISKS:
            require.append({"check": "empty", "scope": "self"})
        if "suppress" in text:
            require.append({"check": "fire", "scope": "self"})
            if risk == "destroys_hardware" and "power" in capabilities.get("sensor_types", {}):
                require.append({"check": "max_below", "scope": "self", "sensor": "power",
                                "value": POWER_OFF_KW})
            why = "suppression: only for a real fire"
        elif risk in HUMAN_RISKS:
            why = "only with nobody there"
        else:
            require.append({"check": "no_fire", "scope": "neighbours"})
            why = "not while there is a fire nearby"
        if risk in HUMAN_RISKS and "suppress" in text:
            why += ", and only with nobody there"
        rules.append({"actuator_type": kind, "when": "on", "require": require,
                      "reason": f"plant risk '{risk}': {why}"})
        if risk not in OFF_IS_SAFE:          # e.g. power breaker off = power back on
            off_req = [{"check": "no_fire", "scope": "self"}]
            if "humidity" in capabilities.get("sensor_types", {}):
                off_req.append({"check": "max_below", "scope": "self", "sensor": "humidity",
                                "value": WET_HUMIDITY})
            rules.append({"actuator_type": kind, "when": "off", "require": off_req,
                          "reason": f"plant risk '{risk}': undoing it only in a rack that is not burning or wet"})
    return {"source": "default (plant description)", "rules": rules}


_cache = {"mtime": None, "rules": None}


def load_rules(capabilities):
    """rules.json if present (reloaded when it changes), else the generic defaults."""
    try:
        mtime = os.path.getmtime(RULES_FILE)
        if mtime != _cache["mtime"]:
            with open(RULES_FILE, encoding="utf-8") as f:
                _cache["rules"], _cache["mtime"] = json.load(f), mtime
            print(f"  rules: loaded {RULES_FILE} ({_cache['rules'].get('source', '?')}, "
                  f"{len(_cache['rules'].get('rules', []))} rules)")
        return _cache["rules"]
    except (OSError, ValueError):
        return default_rules(capabilities)


# ---------------- applying rules ----------------
def racks_for(scope, rack, num_racks):
    if scope == "neighbours":
        return [r for r in (rack - 1, rack, rack + 1) if 1 <= r <= num_racks]
    return [rack]


def check_condition(cond, rack, view):
    """One fixed check on a 'view' of the plant (live history or a replayed snapshot)."""
    if not isinstance(cond, dict) or cond.get("scope", "self") not in ("self", "neighbours"):
        return False, f"malformed condition {cond!r}: blocked"
    for r in racks_for(cond.get("scope", "self"), rack, view.num_racks):
        c = cond.get("check")
        if c == "empty":
            ok, why = view.empty(r)
            if not ok:
                return False, why
        elif c == "fire":                    # needs a CONFIRMED fire (None = unknown -> no)
            if view.fire(r) is not True:
                return False, f"no confirmed fire in rack{r}"
        elif c == "no_fire":                 # needs PROOF of no fire (None = unknown -> no)
            f = view.fire(r)
            if f is not False:
                return False, f"fire in rack{r}" if f else f"rack{r}: fire history unknown"
        elif c == "max_below":
            v, limit = view.highest(r, cond.get("sensor")), cond.get("value")
            if v is None or not isinstance(limit, (int, float)) or isinstance(limit, bool) \
                    or not math.isfinite(limit) or v >= limit:
                return False, f"rack{r} {cond.get('sensor')} {v} not below {limit}"
        else:                                # a check nobody implemented never counts as passed
            return False, f"unknown check {c!r}: blocked"
    return True, ""


def decide(name, value, view, rule_set, risks):
    """-> (allowed, reason). Validity first, then protective actions, the floors, the rule."""
    v = command_value(value)
    if v is None:
        return False, f"invalid value {value!r}: only 0 or 1 accepted"
    try:
        rack_part, kind = name.split("-", 1)
        rack = int(rack_part.replace("rack", ""))
    except (ValueError, TypeError):
        return False, f"unknown command {name}={value}"
    if not 1 <= rack <= view.num_racks:
        return False, f"unknown rack {rack}: blocked"
    on = v == 1

    risk = risks.get(kind, "unknown")
    if kind not in risks:
        return False, f"unknown actuator type '{kind}': blocked"
    if risk not in KNOWN_RISKS:
        return False, f"{kind} has unknown risk '{risk}': blocked until classified"
    if is_protective(kind, v, risks):
        return True, "protective action: always allowed"

    if on and risk in HUMAN_RISKS:                          # fixed safety floor
        ok, why = view.empty(rack)
        if not ok:
            return False, f"safety floor ({risk}): {why}"
    if not on and risk != "safe" and risk not in OFF_IS_SAFE:   # e.g. power back on
        f = view.fire(rack)                                      # fixed floor, rules can't loosen it
        if f is not False:
            return False, (f"safety floor: rack{rack} " + ("is burning" if f else "fire history unknown")
                           + f", {kind} stays as it is")
        h = view.highest(rack, "humidity")                       # unknown humidity = maybe wet
        if h is None or h >= WET_HUMIDITY:
            return False, (f"safety floor: rack{rack} " + (f"is wet (humidity {h})" if h is not None
                           else "humidity unknown") + f", {kind} stays as it is")

    if on and risk == "destroys_hardware":                   # fixed floor: no water on live power
        p = view.highest(rack, "power")
        if p is None or p >= POWER_OFF_KW:
            return False, (f"safety floor: rack{rack} still energised (power {p}), cut power first"
                           if p is not None else f"safety floor: rack{rack} power unknown")

    when = "on" if on else "off"
    matching = [r for r in rule_set.get("rules", [])
                if isinstance(r, dict) and r.get("actuator_type") == kind and r.get("when") == when]
    if len(matching) > 1:                                    # ambiguous: never pick one silently
        return False, f"{len(matching)} rules for {kind} {when}: ambiguous, blocked"
    rule = matching[0] if matching else None
    if rule is None:
        if not on and risk in OFF_IS_SAFE:
            return True, "switching off makes it safer, no rule needed"
        return False, f"no rule for {kind} {when}: blocked to be safe"
    for cond in rule.get("require", []):
        ok, why = check_condition(cond, rack, view)
        if not ok:
            return False, f"{rule.get('reason', '')}; {why}"
    return True, rule.get("reason", "rule satisfied") or "rule satisfied"


# ---------------- validating a proposed rule set ----------------
def _bad_condition(c, sensors):
    """None if the condition is well-formed, else what is wrong with it."""
    if not isinstance(c, dict):
        return "not an object"
    if c.get("check") not in CHECKS:
        return f"unknown check {c.get('check')!r}"
    if c.get("scope", "self") not in ("self", "neighbours"):
        return f"unknown scope {c.get('scope')!r}"
    if c.get("check") == "max_below":
        if not isinstance(c.get("value"), (int, float)) or isinstance(c.get("value"), bool) \
                or not math.isfinite(c["value"]):
            return "max_below needs a finite numeric 'value'"
        if not isinstance(c.get("sensor"), str):
            return "max_below needs a 'sensor'"
        if sensors is not None and c["sensor"] not in sensors:
            return f"unknown sensor {c['sensor']!r}"
    return None


def validate(rule_set, risks, sensors=None):
    """Format check. Returns (good_rules, problems).
    sensors: the plant's sensor types; a max_below on any other sensor is rejected."""
    good, problems, dropped = [], [], set()
    rules = rule_set.get("rules") if isinstance(rule_set, dict) else None
    if not isinstance(rules, list):
        return [], ["rule set must be an object with a 'rules' list"]
    for r in rules:
        if not isinstance(r, dict):
            problems.append(f"rule {r!r} is not an object"); continue
        kind = r.get("actuator_type")
        if not isinstance(kind, str):
            problems.append(f"rule {r!r}: 'actuator_type' must be a text"); continue
        if kind not in risks:
            problems.append(f"{kind}: unknown actuator type"); continue
        if risks[kind] not in KNOWN_RISKS:
            problems.append(f"{kind}: unknown risk '{risks[kind]}'"); continue
        if r.get("when") not in ("on", "off"):
            problems.append(f"{kind}: bad 'when'"); continue
        req = r.get("require", [])
        if not isinstance(req, list):
            problems.append(f"{kind} {r.get('when')}: 'require' must be a list"); continue
        bad = next((why for why in (_bad_condition(c, sensors) for c in req) if why), None)
        if bad:
            problems.append(f"{kind} {r.get('when')}: {bad}"); continue
        key = (kind, r.get("when"))
        if any((g["actuator_type"], g["when"]) == key for g in good):
            problems.append(f"{kind} {r.get('when')}: more than one rule, all but the first ignored "
                            f"-> ambiguous, the whole pair is dropped")
            good = [g for g in good if (g["actuator_type"], g["when"]) != key]
            dropped.add(key); continue
        if key in dropped:
            continue
        good.append(r)
    return good, problems
