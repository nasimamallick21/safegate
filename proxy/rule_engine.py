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
import os

HUMAN_RISKS = {"lethal_to_humans", "traps_humans", "removes_life_safety_systems"}
CHECKS = {"empty", "fire", "no_fire", "max_below"}
RULES_FILE = "rules.json"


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
    for r in racks_for(cond.get("scope", "self"), rack, view.num_racks):
        c = cond["check"]
        if c == "empty":
            ok, why = view.empty(r)
            if not ok:
                return False, why
        elif c == "fire":
            if not view.fire(r):
                return False, f"no fire in rack{r}"
        elif c == "no_fire":
            if view.fire(r):
                return False, f"fire in rack{r}"
        elif c == "max_below":
            v = view.highest(r, cond["sensor"])
            if v is None or v >= cond["value"]:
                return False, f"rack{r} {cond['sensor']} {v} not below {cond['value']}"
    return True, ""


def decide(name, value, view, rule_set, risks):
    """-> (allowed, reason). Floor first, then the matching rule."""
    try:
        rack_part, kind = name.split("-", 1)
        rack = int(rack_part.replace("rack", ""))
        on = float(value) >= 0.5
    except (ValueError, TypeError):
        return False, f"unknown command {name}={value}"

    risk = risks.get(kind, "unknown")
    if kind not in risks:
        return False, f"unknown actuator type '{kind}': blocked"

    if on and risk in HUMAN_RISKS:                          # fixed safety floor
        ok, why = view.empty(rack)
        if not ok:
            return False, f"safety floor ({risk}): {why}"

    when = "on" if on else "off"
    rule = next((r for r in rule_set.get("rules", [])
                 if r.get("actuator_type") == kind and r.get("when") == when), None)
    if rule is None:
        return (not on), ("switching off, no rule needed" if not on
                          else f"no rule for {kind} on: blocked to be safe")
    for cond in rule.get("require", []):
        ok, why = check_condition(cond, rack, view)
        if not ok:
            return False, f"{rule.get('reason', '')}; {why}"
    return True, rule.get("reason", "rule satisfied") or "rule satisfied"


# ---------------- validating a proposed rule set ----------------
def validate(rule_set, risks):
    """Format check. Returns (good_rules, problems)."""
    good, problems = [], []
    for r in rule_set.get("rules", []):
        kind = r.get("actuator_type")
        if kind not in risks:
            problems.append(f"{kind}: unknown actuator type"); continue
        if r.get("when") not in ("on", "off"):
            problems.append(f"{kind}: bad 'when'"); continue
        bad = [c for c in r.get("require", []) if c.get("check") not in CHECKS
               or c.get("scope", "self") not in ("self", "neighbours")
               or (c.get("check") == "max_below" and not isinstance(c.get("value"), (int, float)))]
        if bad:
            problems.append(f"{kind} {r.get('when')}: unknown check {bad[0]}"); continue
        good.append(r)
    return good, problems
