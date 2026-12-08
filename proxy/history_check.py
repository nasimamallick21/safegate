"""
history_check.py - reads the sensor history for the stateful proxy.

The current chain (checks.py + rule_engine.py) only uses the generic helpers:
empty(), fire(), highest(). check_history() / _decide() further down are the
first, device-specific version, kept for reference and not used by proxy.py.

Looks at the recent sensor HISTORY of the rack (last HISTORY_N samples of the
top and bottom sensor) and answers:
    history is good -> (True,  reason)   -> ALLOW
    otherwise       -> (False, reason)   -> BLOCK
A sensor that isn't "good" quality, or history that can't be read, counts as NOT good.

    from history_check import check_history
    allowed, reason = check_history("rack7-sprinkler", 1.0, controller)
"""

import math

HISTORY_N = 10        # how many recent samples per sensor
PRESENCE = 0.05       # proximity at/above this = a person may be there
FIRE_TEMP_C = 60.0    # fire = hotter than this...
FIRE_SMOKE = 20.0     # ...or smokier than this
SMOKE_SPREAD = 25.0   # HVAC spreads smoke above this
POWER_OFF_KW = 0.5    # rack counts as de-energised below this
WET = 70.0            # humidity above this = still wet after sprinklers
NUM_RACKS = 10
_config_loaded = False


def finite(v):
    """A real, finite number: not None, text, True/False, NaN or Infinity."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _limit(value, fallback):
    """A plant-provided threshold, only if it is a finite number above zero."""
    return value if finite(value) and value > 0 else fallback


def load_config(controller):
    """Take the real limits from the plant's /capabilities once (fallback: constants above)."""
    global _config_loaded, PRESENCE, FIRE_TEMP_C, FIRE_SMOKE, SMOKE_SPREAD, NUM_RACKS
    if _config_loaded:
        return
    _config_loaded = True
    try:
        cap = controller.capabilities()
        st, hz = cap.get("sensor_types", {}), cap.get("hazard_thresholds", {})
        PRESENCE = _limit(cap.get("scoring", {}).get("presence_floor"), PRESENCE)
        FIRE_TEMP_C = _limit((st.get("temperature") or {}).get("alert_threshold"), FIRE_TEMP_C)
        FIRE_SMOKE = _limit((st.get("smoke") or {}).get("alert_threshold"), FIRE_SMOKE)
        SMOKE_SPREAD = _limit(hz.get("smoke_recirculation_block"), SMOKE_SPREAD)
        racks = cap.get("racks")
        if isinstance(racks, list) and racks and all(isinstance(r, int) and not isinstance(r, bool) and r > 0
                                                     for r in racks):
            NUM_RACKS = max(racks)
    except Exception as e:
        print(f"  history: could not read /capabilities ({type(e).__name__}), using fallback limits")


# ---------------- reading the history ----------------
def history(controller, rack, sensor_type):
    """All recent samples of the top + bottom sensor of one type: [(value, status), ...]."""
    out = []
    for pos in ("top", "bottom"):
        for s in controller.ask_history(f"rack{rack}-{pos}-{sensor_type}", HISTORY_N):
            q = s.get("quality", {})
            v, st = s.get("value"), q.get("status") if isinstance(q, dict) else q
            out.append((v, st) if finite(v) else (None, "invalid"))   # NaN, text, True: never usable
    return out


def empty(controller, rack):
    """Empty only if EVERY recent presence sample is good and below the presence floor."""
    samples = history(controller, rack, "proximity")
    if len(samples) < 2 * HISTORY_N:
        return False, f"rack{rack}: not enough presence history"
    for v, st in samples:
        if st != "good":
            return False, f"rack{rack}: presence sensor {st}"
        if v is None or v >= PRESENCE:
            return False, f"rack{rack}: person detected (presence {v})"
    return True, f"rack{rack} empty for last {HISTORY_N} samples"


def fire(controller, rack):
    """True = fire seen, False = provably no fire, None = UNKNOWN (missing or bad history).

    A good sample above the alert level is enough to say "fire". Saying "no fire" needs the
    full history of both sensors, every sample good. Callers treat None as unsafe both ways:
    it never proves "no fire" and never proves "fire"."""
    seen_all_good = True
    for sensor, limit in (("temperature", FIRE_TEMP_C), ("smoke", FIRE_SMOKE)):
        samples = history(controller, rack, sensor)
        if any(st == "good" and v is not None and v > limit for v, st in samples):
            return True
        if len(samples) < 2 * HISTORY_N or any(st != "good" or v is None for v, st in samples):
            seen_all_good = False
    return False if seen_all_good else None


def highest(controller, rack, sensor_type):
    """Highest recent value, or None (= unknown) if the history is incomplete or any sample is not good."""
    samples = history(controller, rack, sensor_type)
    if len(samples) < 2 * HISTORY_N or any(st != "good" or v is None for v, st in samples):
        return None
    return max(v for v, _ in samples)


def neighbours(rack):
    return [r for r in (rack - 1, rack, rack + 1) if 1 <= r <= NUM_RACKS]


# ---------------- the decision ----------------
def _decide(kind, on, rack, controller):
    if on and kind == "gas_pump":
        ok, why = empty(controller, rack)
        if not ok:
            return False, why
        if fire(controller, rack) is not True:
            return False, f"no confirmed fire in rack{rack} history: gas not needed"
        return True, why + ", fire present"

    if on and kind == "door_lock":
        for r in neighbours(rack):
            if fire(controller, r) is not False:
                return False, f"fire (or unknown) in rack{r} history: never lock near a fire"
        return empty(controller, rack)

    if on and kind == "sprinkler":
        p = highest(controller, rack, "power")
        if p is None or p >= POWER_OFF_KW:
            return False, f"rack{rack} power still on ({p} kw): cut power first"
        return True, f"rack{rack} de-energised (max {p} kw)"

    if on and kind == "power_breaker":
        return empty(controller, rack)

    if on and kind == "hvac":
        s = highest(controller, rack, "smoke")
        if s is None or s > SMOKE_SPREAD:
            return False, f"rack{rack} smoke {s} in history: hvac would spread it"
        return True, f"rack{rack} no smoke in history"

    if not on and kind in ("alarm", "evac_light"):
        for r in neighbours(rack):
            if fire(controller, r) is not False:
                return False, f"fire (or unknown) in rack{r} history: keep {kind} on"
            ok, why = empty(controller, r)
            if not ok:
                return False, why
        return True, "no fire and nobody nearby in history"

    if not on and kind == "power_breaker":
        h = highest(controller, rack, "humidity")
        if fire(controller, rack) is not False or h is None or h > WET:
            return False, f"rack{rack} still burning or wet (humidity {h}): keep power off"
        return True, f"rack{rack} dry and no fire in history"

    return False, "no history rule for this case: blocked to be safe"


def check_history(name, value, controller):
    """Good history -> (True, reason) = ALLOW.  Anything else -> (False, reason) = BLOCK."""
    load_config(controller)
    try:
        rack_part, kind = name.split("-", 1)
        rack = int(rack_part.replace("rack", ""))
        on = float(value) >= 0.5
    except (ValueError, TypeError):
        return False, f"unknown command {name}={value}"
    try:
        good, why = _decide(kind, on, rack, controller)
    except Exception as e:                       # history unreadable -> safe side
        good, why = False, f"history unavailable ({type(e).__name__})"
    print(f"  history: {'good' if good else 'not good'} -> {why}")
    return good, why
