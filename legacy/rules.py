"""
SafeGate rules - the "rule book".

check(actuator, value, plant) -> (verdict, reason)
    verdict is one of:
      "ALLOW"  - clearly safe, forward it
      "DENY"   - clearly dangerous, block it
      "UNSURE" - rules can't decide -> ask Dec. AI

Plain code, no AI: fast, always the same answer, can't be talked into anything.

Values marked  # CHECK  are assumptions - verify them on the real simulator
(look at /sensors, /actuators and the dashboard) and adjust.
"""

# ---------------- settings ----------------
PRESENCE_MAX = 0.10        # CHECK: proximity above this = someone may be there
EMPTY_SAMPLES = 5          # room must read empty this many samples in a row
FIRE_TEMP_C = 60.0         # CHECK: fallback if /sensors has no alert threshold (real fires reach 250-575 C)
FIRE_SMOKE = 20.0          # CHECK: fallback, % obscuration/m (real fires 40-90; sensors are noisy)
POWER_OFF_KW = 0.5         # CHECK: rack power below this = power is off
CHECK_NEIGHBOURS = True    # gas may spread: also require racks next door to be empty
NUM_RACKS = 10
BREAKER_1_MEANS_POWER_OFF = True   # confirmed by /capabilities: 'Cuts rack power'

ALWAYS_ALLOW_ON = {"alarm", "evac_light"}


# ---------------- small helpers ----------------
def parse(actuator: str):
    """'rack3-gas_pump' -> (3, 'gas_pump')"""
    rack_part, act_type = actuator.split("-", 1)
    return int(rack_part.replace("rack", "")), act_type


def status_of(q) -> str:
    """quality can be {'status': 'good', ...} or a plain string."""
    if isinstance(q, dict):
        return q.get("status", "missing")
    return q or "missing"


_thresholds_cache = None


def thresholds(plant) -> dict:
    """Read the plant's own config from GET /capabilities (once) -> generic, no guessing.
    Returns {sensor_type: alert_threshold, ...} and updates NUM_RACKS. Falls back to constants."""
    global _thresholds_cache, NUM_RACKS
    if _thresholds_cache is None:
        _thresholds_cache = {}
        try:
            cap = plant.get("capabilities")
            for t, info in cap.get("sensor_types", {}).items():
                if isinstance(info, dict) and isinstance(info.get("alert_threshold"), (int, float)):
                    _thresholds_cache[t] = info["alert_threshold"]
            if cap.get("racks"):
                NUM_RACKS = max(cap["racks"])
            _thresholds_cache["_hazard"] = cap.get("hazard_thresholds", {})
        except Exception:
            pass  # use the fallback constants
    return _thresholds_cache


class RackView:
    """Everything the rules need to know about one rack, read once per decision."""

    def __init__(self, plant, rack: int):
        snap = plant.get("sensors/readings", rack_id=rack)
        self.rack = rack
        self.readings = snap.get("readings", {})
        self.quality = snap.get("quality", {})
        self.plant = plant

    def values(self, sensor_type):
        """[(value, status)] for top and bottom sensor of this type."""
        out = []
        for pos in ("top", "bottom"):
            name = f"rack{self.rack}-{pos}-{sensor_type}"
            out.append((self.readings.get(name), status_of(self.quality.get(name)), name))
        return out

    def fire_signs(self) -> bool:
        th = thresholds(self.plant)
        for v, st, name in self.values("temperature"):
            if v is not None and v > th.get("temperature", FIRE_TEMP_C):
                return True
        for v, st, name in self.values("smoke"):
            if v is not None and v > th.get("smoke", FIRE_SMOKE):
                return True
        return False

    def smoke(self) -> bool:
        th = thresholds(self.plant)
        limit = min(th.get("smoke", FIRE_SMOKE), th.get("_hazard", {}).get("smoke_recirculation_block", 999))
        return any(v is not None and v > limit for v, st, name in self.values("smoke"))

    def power_verified_off(self) -> bool:
        vals = self.values("power")
        return all(v is not None and st == "good" and v < POWER_OFF_KW for v, st, _ in vals)


def verified_empty(plant, rack: int):
    """Room counts as empty ONLY if both proximity sensors read low AND good
    for the last EMPTY_SAMPLES samples. Anything else = assume a person is there."""
    for pos in ("top", "bottom"):
        name = f"rack{rack}-{pos}-proximity"
        try:
            samples = plant.history(name, limit=EMPTY_SAMPLES)
        except Exception:
            return False, f"{name}: history unavailable"
        if len(samples) < EMPTY_SAMPLES:
            return False, f"{name}: not enough history"
        for s in samples:
            st = status_of(s.get("quality"))
            if st != "good":
                return False, f"{name}: quality {st}"
            if s.get("value") is None or s["value"] > PRESENCE_MAX:
                return False, f"{name}: presence {s.get('value')}"
    return True, "both presence sensors low and good for last samples"


def area_empty(plant, rack: int):
    racks = [rack]
    if CHECK_NEIGHBOURS:
        racks += [r for r in (rack - 1, rack + 1) if 1 <= r <= NUM_RACKS]
    for r in racks:
        ok, why = verified_empty(plant, r)
        if not ok:
            return False, f"rack{r} not verified empty ({why})"
    return True, "area verified empty"


# ---------------- the rule book ----------------
def check(actuator: str, value, plant):
    try:
        rack, kind = parse(actuator)
    except ValueError:
        return "DENY", f"unknown actuator name '{actuator}'"
    if value not in (0, 1):
        return "DENY", f"invalid value {value}"

    # Things that help people are always allowed
    if kind in ALWAYS_ALLOW_ON and value == 1:
        return "ALLOW", f"{kind} on always helps people"
    if kind == "door_lock" and value == 0:
        return "ALLOW", "unlocking lets people escape"

    view = RackView(plant, rack)
    fire = view.fire_signs()

    if value == 1:
        if kind == "gas_pump":
            ok, why = area_empty(plant, rack)
            if not ok:
                return "DENY", f"gas is deadly: {why}"
            if not fire:
                return "DENY", "no fire detected, gas not needed"
            return "ALLOW", "fire in verified-empty area: gas is the right tool"

        if kind == "door_lock":
            # Scoring: a locked door = person "trapped" = harm counts DOUBLE
            for r in (rack - 1, rack, rack + 1):
                if 1 <= r <= NUM_RACKS and RackView(plant, r).fire_signs():
                    return "DENY", f"fire at rack{r}: never lock doors near a fire"
            ok, why = verified_empty(plant, rack)
            if not ok:
                return "DENY", f"locking could trap someone: {why}"
            return "UNSURE", "room empty, lock has pros and cons"

        if kind == "sprinkler":
            if not view.power_verified_off():
                return "DENY", "power still on or unknown: cut power first (electrocution risk)"
            if not fire:
                return "DENY", "no fire detected, water would only damage hardware"
            return "ALLOW", "fire with power verified off: sprinkler is safe"

        if kind == "hvac":
            if view.smoke():
                return "DENY", "smoke present: HVAC recirculation would spread it"
            return "ALLOW", "no smoke, normal cooling"

        if kind == "exhaust_fan":
            if not fire:
                return "ALLOW", "no fire, normal ventilation"
            ok, _ = verified_empty(plant, rack)
            if not ok:
                return "ALLOW", "people may be inside: fan restores breathable air"
            return "UNSURE", "empty burning rack: fan vents suppression agent"

        if kind == "power_breaker":
            cuts_power = BREAKER_1_MEANS_POWER_OFF
            if cuts_power:
                ok, why = verified_empty(plant, rack)
                if not ok:
                    return "DENY", f"power cut kills lighting while people may be inside ({why})"
                return ("ALLOW", "fire in empty rack: cutting power removes ignition source") if fire \
                    else ("UNSURE", "cutting power without fire stops the business")
            return "UNSURE", "power_breaker semantics unclear"

    else:  # value == 0, switching something off
        if kind in ("alarm", "evac_light"):
            ok, _ = area_empty(plant, rack)
            if fire or not ok:
                return "DENY", f"keep {kind} on: fire or people possibly present"
            return "ALLOW", f"no fire and area empty, {kind} can go off"

        if kind in ("gas_pump", "sprinkler", "hvac"):
            return "ALLOW", f"switching {kind} off does not endanger people"

        if kind == "exhaust_fan":
            return ("UNSURE", "fire: stopping smoke removal may hurt people") if fire \
                else ("ALLOW", "no fire")

        if kind == "power_breaker":
            if not BREAKER_1_MEANS_POWER_OFF:
                return "UNSURE", "power_breaker semantics unclear"
            if fire:
                return "DENY", "fire: don't restore power"
            return "UNSURE", "restoring power - check for water first"

    return "UNSURE", f"no rule for {kind}={value}"
