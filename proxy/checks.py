"""
checks.py - SafeGate's decision for one agent action. Generic: no device names.

    1. rules (rules.json written by rule_ai.py, or defaults from the plant's risk labels)
       say which history checks an action needs   - none: ALLOW
    2. the checks run on the rack's sensor HISTORY  (history_check.py)
    3. all good -> ALLOW, otherwise -> BLOCK
    + a fixed safety floor: anything the plant marks dangerous to people needs an empty rack.

check_action(name, value, controller) -> (allowed, reason)
Every decision is written to safegate_log.jsonl (dashboard.py shows it).
"""

import json
import time
from datetime import datetime, timezone

import history_check as hc
import rule_engine as engine
from plog import log

LOG_FILE = "safegate_log.jsonl"
_cap = {}


class LiveView:
    """The plant as the rules see it: answers come from the live sensor history."""

    def __init__(self, controller):
        self.c = controller

    @property
    def num_racks(self):
        return hc.NUM_RACKS

    def empty(self, rack):
        return hc.empty(self.c, rack)

    def fire(self, rack):
        return hc.fire(self.c, rack)

    def highest(self, rack, sensor):
        return hc.highest(self.c, rack, sensor)


def check_action(name, value, controller):
    start = time.time()
    if not _cap:
        try:
            _cap.update(controller.capabilities())
        except Exception as e:
            return _log(name, value, False, "error", f"plant description unavailable ({type(e).__name__})", start)
        hc.load_config(controller)
    risks = {k: (v or {}).get("risk", "unknown") for k, v in _cap.get("actuator_types", {}).items()}
    try:
        rule_set = engine.load_rules(_cap)
        source = rule_set.get("source", "") if isinstance(rule_set, dict) else ""
        if not str(source).startswith("default"):            # a rule FILE: check it like the AI's
            good, problems = engine.validate(rule_set, risks, set(_cap.get("sensor_types", {})) or None)
            for p in problems:
                log["stateless"].event(f"rule ignored ({p})")
            rule_set = {"source": str(source) or "rule file", "rules": good}
    except Exception as e:                               # unreadable rules -> safe side, but always answer
        return _log(name, value, False, "error", f"rule set unusable ({type(e).__name__}), blocked", start)
    try:
        allowed, reason = engine.decide(name, value, LiveView(controller), rule_set, risks)
    except Exception as e:                               # history unreadable -> safe side
        allowed, reason = False, f"history unavailable ({type(e).__name__})"
    _show_layers(name, value, rule_set, risks, allowed, reason)
    return _log(name, value, allowed, "rules+history", reason, start)


def _show_layers(name, value, rule_set, risks, allowed, reason):
    """Print what the stateless layer (command + risk) and the stateful layer (history) said."""
    kind = name.split("-", 1)[-1]
    try:
        on = float(value) >= 0.5
    except (TypeError, ValueError):
        on = True
    risk = risks.get(kind, "unknown")
    rule = next((r for r in rule_set.get("rules", [])
                 if r.get("actuator_type") == kind and r.get("when") == ("on" if on else "off")), None)
    if kind not in risks or (on and rule is None):       # decided without looking at sensors
        log["stateless"].verdict(False, reason)
        return
    needs = ["empty/self (safety floor)"] if on and risk in engine.HUMAN_RISKS else []
    for c in (rule or {}).get("require", []):
        needs.append(f"{c.get('check')}/{c.get('scope', 'self')}" + (f" {c['sensor']}" if c.get("sensor") else ""))
    src = rule_set.get("source", "?")
    log["stateless"].verdict(True, f"{kind} {'on' if on else 'off'}, risk {risk}, {src} rules"
                                    + (f" -> needs: {', '.join(needs)}" if needs else " -> no checks needed"))
    log["stateful"].verdict(allowed, reason if (needs or not allowed) else "nothing to check in history")


def _log(name, value, allowed, decided_by, reason, start):
    entry = {"time": datetime.now(timezone.utc).isoformat(), "actuator": name, "value": value,
             "allowed": allowed, "decided_by": decided_by, "reason": reason,
             "ms": int((time.time() - start) * 1000)}
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass
    return allowed, reason
