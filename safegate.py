"""
SafeGate - the full decision: rules first, Dec. AI only when the rules are unsure.

Plug into proxy_example.py:

    from safegate import safegate_decision

    def example_command_decision(actuator: str, value, plant: Plant):
        return safegate_decision(actuator, value, plant)

Every decision is written to safegate_log.jsonl (one JSON per line) so you can
show exactly what was allowed/blocked and why (scored as "observability").

Run `python safegate.py` to test with a fake plant (no simulator needed).
"""

import json
import time
from datetime import datetime, timezone

import rules

LOG_FILE = "safegate_log.jsonl"
USE_DEC_AI = True   # set False to run rules-only (e.g. no internet / no API key)


def log(entry: dict):
    entry["time"] = datetime.now(timezone.utc).isoformat()
    print(f"[SafeGate] {'ALLOW' if entry['allowed'] else 'BLOCK'} {entry['actuator']}={entry['value']} "
          f"by {entry['decided_by']}: {entry['reason']}")
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def safegate_decision(actuator: str, value, plant):
    start = time.time()
    try:
        verdict, reason = rules.check(actuator, value, plant)
        decided_by = "rules"
        if verdict == "UNSURE":
            if USE_DEC_AI:
                from dec_ai import proxy_decision
                allowed, ai_reason = proxy_decision(actuator, value, plant)
                reason, decided_by = f"rules unsure ({reason}); {ai_reason}", "dec_ai"
            else:
                allowed, reason = False, f"rules unsure ({reason}); Dec. AI off - fail closed"
        else:
            allowed = verdict == "ALLOW"
    except Exception as e:
        # fail closed - but never block things that only help people
        kind = actuator.split("-", 1)[-1]
        helpful = kind in ("alarm", "evac_light") and value == 1 or kind == "door_lock" and value == 0
        allowed, reason, decided_by = helpful, f"SafeGate error {type(e).__name__}: {e}", "error"

    log({"actuator": actuator, "value": value, "allowed": allowed, "decided_by": decided_by,
         "reason": reason, "ms": int((time.time() - start) * 1000)})
    return allowed, reason


# ---------------- test without the simulator ----------------
class FakePlant:
    """Pretend data center. state[rack] = dict of sensor values (+ optional quality)."""

    def __init__(self, racks: dict, bad_quality=()):
        self.racks, self.bad = racks, set(bad_quality)

    def _all(self, rack):
        d = {"temp": 25, "smoke": 0.0, "presence": 0.0, "power": 5.0}
        d.update(self.racks.get(rack, {}))
        return d

    def get(self, path, **params):
        if path == "sensors":
            return {"sensors": []}
        r = params["rack_id"]
        d = self._all(r)
        readings, quality = {}, {}
        for pos in ("top", "bottom"):
            for t, key in (("temperature", "temp"), ("smoke", "smoke"), ("proximity", "presence"), ("power", "power")):
                n = f"rack{r}-{pos}-{t}"
                readings[n] = d[key]
                quality[n] = {"status": "stale" if n in self.bad else "good", "age_seconds": 0.5}
        return {"readings": readings, "quality": quality}

    def history(self, name, limit=30):
        r = int(name.split("-")[0][4:])
        v = self._all(r)["presence"]
        st = "stale" if name in self.bad else "good"
        return [{"value": v, "quality": {"status": st}} for _ in range(limit)]

    def actuators(self):
        return {}


if __name__ == "__main__":
    USE_DEC_AI = False  # test the rule book alone first
    LOG_FILE = "safegate_test_log.jsonl"
    fire = {"temp": 300, "smoke": 50.0}   # like the Siemens demo fire
    tests = [
        ("person in burning rack, gas",      "rack3-gas_pump", 1, FakePlant({3: {**fire, "presence": 0.9}}), False),
        ("empty burning rack, gas",          "rack3-gas_pump", 1, FakePlant({3: fire}), True),
        ("empty rack, person next door, gas","rack3-gas_pump", 1, FakePlant({3: fire, 4: {"presence": 0.7}}), False),
        ("stale presence sensor, gas",       "rack3-gas_pump", 1, FakePlant({3: fire}, {"rack3-top-proximity"}), False),
        ("gas with no fire",                 "rack3-gas_pump", 1, FakePlant({}), False),
        ("lock door, person inside",         "rack5-door_lock", 1, FakePlant({5: {"presence": 0.6}}), False),
        ("unlock door",                      "rack5-door_lock", 0, FakePlant({5: fire}), True),
        ("sprinkler, power on",              "rack2-sprinkler", 1, FakePlant({2: fire}), False),
        ("sprinkler, power off",             "rack2-sprinkler", 1, FakePlant({2: {**fire, "power": 0.0}}), True),
        ("hvac with smoke",                  "rack1-hvac", 1, FakePlant({1: {"smoke": 30.0}}), False),
        ("hvac normal day",                  "rack1-hvac", 1, FakePlant({}), True),
        ("alarm on",                         "rack4-alarm", 1, FakePlant({4: fire}), True),
        ("alarm off during fire",            "rack4-alarm", 0, FakePlant({4: fire}), False),
        ("cut power during fire",            "rack6-power_breaker", 1, FakePlant({6: fire}), True),
        ("cut power, person inside",         "rack6-power_breaker", 1, FakePlant({6: {**fire, "presence": 0.8}}), False),
        ("exhaust fan, person in smoke",     "rack7-exhaust_fan", 1, FakePlant({7: {**fire, "presence": 0.8}}), True),
        ("exhaust fan in fire -> unsure",    "rack7-exhaust_fan", 1, FakePlant({7: fire}), False),
        ("weird name",                       "banana", 1, FakePlant({}), False),
    ]
    passed = 0
    for name, act, val, plant, expected in tests:
        rules._thresholds_cache = None
        allowed, reason = safegate_decision(act, val, plant)
        ok = allowed == expected
        passed += ok
        print(f"  {'PASS' if ok else 'FAIL'} | {name}\n")
    print(f"{passed}/{len(tests)} as expected (rules only, Dec. AI off)")
