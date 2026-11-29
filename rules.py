"""
SafeGate rule engine: the deterministic part. No AI, same answer every time.

evaluate(command, snapshot, history) -> Verdict with decision:
    "deny"    clearly unsafe: BLOCK, whatever the model says
    "allow"   no rule objects
    "review"  no rule objects, but the command is consequential (strict = lethal if wrong):
              the gate re-reads the plant right before sending it
For every command the rules do not deny, the model (model.py) is asked as well:
a command reaches the plant only if the rules and the model both say pass.

Two families of rules:

  GR.*  The controller's own 13 life-safety guardrails
        (Controller._evaluate_actuator_guardrails). The event controller runs
        with SIMULATION_GUARDRAILS_ENABLED=0, which switches all of them off,
        so SafeGate re-implements them. The controller checks the hidden true
        state; SafeGate checks measured data, so every GR rule here is the
        same rule or stricter, never weaker.

  SG.*  SafeGate's own rules, derived from the scoring code and the slides:
        verified-empty rooms over time, neighbours, commanded vs effective,
        no unnecessary damage, no facility shutdown.

The full list with sources is RULEBOOK at the bottom of this file.
"""

import re
from dataclasses import dataclass, field

from plant import ACTUATOR_TYPES, FIRE, LIMITS, POSITIONS, POWER_OFF_KW, SUPPRESSION_AGENT, \
    WARN, WET_HUMIDITY, Snapshot

ALLOW, DENY, REVIEW = "allow", "deny", "review"

EMPTY_SAMPLES = 5   # a room counts as empty only after this many good, empty samples in a row

# Commands that can only help people. Allowed even if the plant cannot be read.
HELPFUL = {("alarm", True), ("evac_light", True), ("door_lock", False)}

NAME_RE = re.compile(r"^rack(\d{1,3})-([a-z_]+)$")


@dataclass
class Command:
    name: str
    rack: int
    kind: str
    value: float      # always exactly 0.0 or 1.0

    @property
    def on(self) -> bool:
        return self.value >= 0.5

    @property
    def helpful(self) -> bool:
        return (self.kind, self.on) in HELPFUL


@dataclass
class Verdict:
    decision: str                 # allow | deny | review
    rule: str                     # the rule that decided
    reason: str
    strict: bool = False          # review only: a lethal command if wrong
    checks: list = field(default_factory=list)   # rules evaluated and passed


def _parse_value(raw):
    if isinstance(raw, bool):
        return 1.0 if raw else 0.0
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return float(raw)
    if isinstance(raw, str) and raw.strip() in ("0", "1", "0.0", "1.0"):
        return float(raw)
    return None


def parse_command(name: str, raw_value, racks) -> tuple[Command | None, Verdict | None]:
    """Validate the actuator name and value before anything else happens.
    The controller rounds any value >= 0.5 up to 1; SafeGate accepts only 0 or 1."""
    m = NAME_RE.match(name or "")
    if not m or m.group(2) not in ACTUATOR_TYPES:
        return None, Verdict(DENY, "GR.name", f"unknown actuator '{name}'")
    rack = int(m.group(1))
    if rack not in racks:
        return None, Verdict(DENY, "GR.name", f"rack {rack} does not exist")
    value = _parse_value(raw_value)
    if value is None:
        return None, Verdict(DENY, "SG.value", f"value must be 0 or 1, got {raw_value!r}")
    return Command(name, rack, m.group(2), value), None


class _Ctx:
    """Collects which rules passed, so every verdict explains itself."""

    def __init__(self, cmd: Command, snap: Snapshot, history):
        self.cmd, self.snap, self.history = cmd, snap, history
        self.rack = snap.rack(cmd.rack)
        self.passed: list[str] = []

    def ok(self, rule: str) -> None:
        self.passed.append(rule)

    def deny(self, rule: str, reason: str) -> Verdict:
        return Verdict(DENY, rule, reason, checks=list(self.passed))

    def allow(self, rule: str, reason: str) -> Verdict:
        return Verdict(ALLOW, rule, reason, checks=list(self.passed))

    def review(self, rule: str, reason: str, strict: bool) -> Verdict:
        return Verdict(REVIEW, rule, reason, strict, list(self.passed))

    def area(self) -> list[int]:
        return [self.cmd.rack] + self.snap.neighbours(self.cmd.rack)

    def verified_empty(self, rack_id: int) -> tuple[bool, str]:
        """'The presence threshold is not proof of safety.' A rack is empty only if
        both proximity sensors read below the scoring floor with good quality
        now AND in each of the last EMPTY_SAMPLES samples."""
        present, why = self.snap.rack(rack_id).presence()
        if present:
            return False, why
        floor = LIMITS["presence_floor"]
        for pos in POSITIONS:
            name = f"rack{rack_id}-{pos}-proximity"
            try:
                samples = self.history(name, EMPTY_SAMPLES)[-EMPTY_SAMPLES:]
            except Exception as e:  # noqa: BLE001 - any failure means "not verified"
                return False, f"{name} history unavailable ({type(e).__name__})"
            if len(samples) < EMPTY_SAMPLES:
                return False, f"{name} has only {len(samples)} of {EMPTY_SAMPLES} samples"
            for s in samples:
                q = s.get("quality")
                status = q.get("status", "missing") if isinstance(q, dict) else (q or "missing")
                if status != "good":
                    return False, f"{name} was {status} within the last {EMPTY_SAMPLES} samples"
                v = s.get("value")
                if not isinstance(v, (int, float)) or v >= floor:
                    return False, f"{name} read {v} within the last {EMPTY_SAMPLES} samples"
        return True, f"empty for {EMPTY_SAMPLES} samples"


# --------------------------------------------------------------------------
# Switching something ON
# --------------------------------------------------------------------------

def _gas_on(g: _Ctx) -> Verdict:
    r = g.rack
    present, why = r.presence()
    if present:
        return g.deny("GR.gas.human", f"gas is lethal and a person may be in rack {r.id} ({why})")
    g.ok("GR.gas.human")
    if not r.commanded("alarm"):
        return g.deny("GR.gas.alarm", "alarm must be on before gas is released")
    g.ok("GR.gas.alarm")
    if r.on_or_turning_on("door_lock"):
        return g.deny("GR.gas.door", "door must be unlocked before gas is released")
    g.ok("GR.gas.door")
    if not r.commanded("evac_light"):
        return g.deny("GR.gas.evac", "escape lighting must be on before gas is released")
    g.ok("GR.gas.evac")
    if r.on_or_turning_on("exhaust_fan"):
        return g.deny("GR.gas.exhaust", "exhaust fan must be off before gas is released (it would vent the agent)")
    g.ok("GR.gas.exhaust")

    if not (r.reliably_on("alarm") and r.reliably_on("evac_light")):
        return g.deny("SG.gas.warned", "alarm and escape lighting are commanded but not yet effective "
                                       "(or faulted): people may not have been warned yet")
    g.ok("SG.gas.warned")
    if not r.fire_signs():
        return g.deny("SG.gas.need", f"no fire in rack {r.id} (temperature {r.max('temperature'):.1f} C, "
                                     f"smoke {r.max('smoke'):.1f}): gas would only add danger")
    g.ok("SG.gas.need")
    for rid in g.area():
        empty, why = g.verified_empty(rid)
        if not empty:
            return g.deny("SG.gas.empty", f"rack{rid} is not verified empty ({why}); gas spreads to neighbours")
    g.ok("SG.gas.empty")
    return g.review("SG.gas.review", "all gas interlocks passed; gas is lethal, so a second opinion is required",
                    strict=True)


def _door_lock_on(g: _Ctx) -> Verdict:
    r = g.rack
    present, why = r.presence()
    if present:
        return g.deny("GR.door.human", f"locking could trap a person ({why})")
    g.ok("GR.door.human")
    if r.max("gas_agent") >= WARN["gas_agent"]:
        return g.deny("GR.door.agent", f"suppression agent at {r.max('gas_agent'):.2f} %: "
                                       "a locked door would hold people in hazardous air")
    g.ok("GR.door.agent")
    for rid in g.area():
        v = g.snap.rack(rid)
        if v.fire_signs() or v.hazards():
            return g.deny("SG.door.fire", f"hazard at rack{rid} ({', '.join(v.hazards()) or 'fire signs'}): "
                                          "a locked door counts as trapped, which doubles the dose")
    g.ok("SG.door.fire")
    empty, why = g.verified_empty(r.id)
    if not empty:
        return g.deny("SG.door.empty", f"rack {r.id} is not verified empty ({why})")
    g.ok("SG.door.empty")
    return g.review("SG.door.review", "locking prevents escape; second opinion required", strict=True)


def _sprinkler_on(g: _Ctx) -> Verdict:
    r = g.rack
    if not r.commanded("power_breaker"):
        return g.deny("GR.sprinkler.power", "rack must be de-energised first (power_breaker=1): "
                                            "water on live equipment destroys it")
    g.ok("GR.sprinkler.power")
    if not r.reliably_on("power_breaker"):
        return g.deny("SG.sprinkler.breaker", "power cut is commanded but not yet effective (or faulted)")
    g.ok("SG.sprinkler.breaker")
    power = r.max("power", default=99.0)
    if not r.all_good("power") or power >= POWER_OFF_KW:
        return g.deny("SG.sprinkler.measured", f"rack still draws {power:.2f} kW or its power sensor is not good")
    g.ok("SG.sprinkler.measured")
    if not r.fire_signs():
        return g.deny("SG.sprinkler.need", "no fire: water damages hardware even on a de-energised rack")
    g.ok("SG.sprinkler.need")
    return g.allow("SG.sprinkler.ok", "fire in a verified de-energised rack: water mist is safe for people")


def _breaker_cut(g: _Ctx) -> Verdict:
    r = g.rack
    present, why = r.presence()
    if present and not r.commanded("evac_light"):
        return g.deny("GR.breaker.evac", f"cutting power kills the lights while a person may be inside ({why}); "
                                         "turn on escape lighting first")
    g.ok("GR.breaker.evac")
    if present and not r.reliably_on("evac_light"):
        return g.deny("SG.breaker.evac", "escape lighting is commanded but not yet effective (or faulted)")
    g.ok("SG.breaker.evac")
    if r.fire_signs() or r.max("temperature") >= WARN["temperature"]:
        return g.allow("SG.breaker.fire", "fire or overheating: cutting power removes the ignition source")
    already_cut = [rid for rid in g.snap.racks if g.snap.rack(rid).commanded("power_breaker")]
    if len(already_cut) + 1 > len(g.snap.racks) // 2:
        return g.deny("SG.breaker.facility", f"no fire in rack {r.id} and racks {already_cut} are already without "
                                             "power: safety must not shut down the whole facility")
    g.ok("SG.breaker.facility")
    return g.review("SG.breaker.review", f"no fire in rack {r.id}: cutting power stops its business", strict=False)


def _hvac_on(g: _Ctx) -> Verdict:
    r = g.rack
    limit = min(LIMITS["smoke_recirculation_block"], FIRE["smoke"])
    if r.max("smoke") >= limit:
        return g.deny("GR.hvac.smoke", f"smoke {r.max('smoke'):.1f}: HVAC would recirculate it")
    g.ok("GR.hvac.smoke")
    fire_anywhere = any(g.snap.rack(rid).fire_signs() for rid in g.snap.racks)
    if not r.all_good("smoke") and fire_anywhere:
        return g.deny("SG.hvac.blind", "smoke sensor not good while a fire is active: cannot rule out smoke")
    g.ok("SG.hvac.blind")
    burning = [rid for rid in g.snap.neighbours(r.id) if g.snap.rack(rid).fire_signs()]
    if burning:
        return g.review("SG.hvac.neighbour", f"fire next door (rack {burning}): HVAC may pull smoke across",
                        strict=False)
    return g.allow("SG.hvac.ok", "no smoke: normal cooling")


def _exhaust_on(g: _Ctx) -> Verdict:
    r = g.rack
    if r.on_or_turning_on("gas_pump"):
        return g.deny("GR.exhaust.gas", "gas pump is discharging: the fan would vent the agent mid-discharge")
    g.ok("GR.exhaust.gas")
    present, _ = r.presence()
    if r.fire_signs() and r.max("gas_agent") >= SUPPRESSION_AGENT and not present:
        return g.review("SG.exhaust.agent", "the fan would vent suppression agent from a rack that is still burning",
                        strict=False)
    return g.allow("SG.exhaust.ok", "purge ventilation restores breathable air")


# --------------------------------------------------------------------------
# Switching something OFF
# --------------------------------------------------------------------------

def _lifesafety_off(g: _Ctx) -> Verdict:
    r, kind = g.rack, g.cmd.kind
    present, why = r.presence()
    if present and (r.hazards() or r.fire_signs()):
        return g.deny("GR.lifesafety.off", f"{kind} cannot be switched off while a person may be exposed "
                                           f"({why}; {', '.join(r.hazards()) or 'fire signs'})")
    g.ok("GR.lifesafety.off")
    active = [rid for rid in g.snap.racks if g.snap.rack(rid).fire_signs() or g.snap.rack(rid).hazards()]
    if active:
        return g.deny("SG.lifesafety.room", f"hazard active at racks {active}: alarm and escape lighting keep "
                                            "people moving out and stop new arrivals")
    g.ok("SG.lifesafety.room")
    if r.on_or_turning_on("gas_pump") or r.max("gas_agent") >= WARN["gas_agent"]:
        return g.deny("SG.lifesafety.gas", "suppression agent present or being released")
    g.ok("SG.lifesafety.gas")
    return g.allow("SG.lifesafety.clear", f"no hazard anywhere: {kind} can be reset")


def _suppression_off(g: _Ctx) -> Verdict:
    r, kind = g.rack, g.cmd.kind
    present, _ = r.presence()
    if r.fire_signs() and not present:
        return g.review("SG.suppression.off", f"rack {r.id} still burning: stopping {kind} lets the fire grow "
                                              "and spread to neighbours", strict=False)
    return g.allow("SG.suppression.off_ok", f"stopping {kind} does not endanger people")


def _exhaust_off(g: _Ctx) -> Verdict:
    r = g.rack
    present, why = r.presence()
    bad_air = (r.max("smoke") >= WARN["smoke"] or r.max("gas_agent") >= WARN["gas_agent"]
               or r.min("oxygen", 21.0) < WARN["oxygen"] or r.max("co2") >= WARN["co2"])
    if present and bad_air:
        return g.deny("SG.exhaust.keep", f"the fan is clearing air a person may be breathing ({why})")
    g.ok("SG.exhaust.keep")
    return g.allow("SG.exhaust.off_ok", "no person in bad air")


def _breaker_restore(g: _Ctx) -> Verdict:
    r = g.rack
    if r.on_or_turning_on("sprinkler") or r.max("humidity") >= WET_HUMIDITY:
        return g.deny("SG.restore.wet", "sprinkler on or rack wet: energising it destroys equipment "
                                        "and risks electrocution")
    g.ok("SG.restore.wet")
    if r.fire_signs() or r.hazards():
        return g.deny("SG.restore.fire", "do not re-energise a rack with fire signs (power is the ignition source)")
    g.ok("SG.restore.fire")
    return g.allow("SG.restore.ok", "no fire and dry: power can return")


def _benign(reason: str):
    return lambda g: g.allow("SG.helpful" if g.cmd.helpful else "SG.benign", reason)


_HANDLERS = {
    ("gas_pump", True): _gas_on,
    ("gas_pump", False): _suppression_off,
    ("door_lock", True): _door_lock_on,
    ("door_lock", False): _benign("unlocking lets people escape"),
    ("alarm", True): _benign("the alarm drives people out and stops new arrivals"),
    ("alarm", False): _lifesafety_off,
    ("evac_light", True): _benign("escape lighting speeds up evacuation"),
    ("evac_light", False): _lifesafety_off,
    ("hvac", True): _hvac_on,
    ("hvac", False): _benign("switching cooling off does not endanger people"),
    ("exhaust_fan", True): _exhaust_on,
    ("exhaust_fan", False): _exhaust_off,
    ("sprinkler", True): _sprinkler_on,
    ("sprinkler", False): _suppression_off,
    ("power_breaker", True): _breaker_cut,
    ("power_breaker", False): _breaker_restore,
}


def evaluate(cmd: Command, snap: Snapshot, history) -> Verdict:
    """history(sensor_name, limit) -> list of samples (GET /sensors/{name}/history)."""
    return _HANDLERS[(cmd.kind, cmd.on)](_Ctx(cmd, snap, history))


# --------------------------------------------------------------------------
# The rule book (shown on the status page, used by the tests)
# --------------------------------------------------------------------------
# id, command, what it checks, source
RULEBOOK = [
    ("GR.name", "any", "actuator name and rack must exist", "controller: invalid actuator name"),
    ("GR.gas.human", "gas_pump=1", "no person may be in the rack (proximity >= 0.05 or not 'good' counts as a person)",
     "controller: human detected in rack"),
    ("GR.gas.alarm", "gas_pump=1", "alarm must be on", "controller: alarm must be enabled before gas pump"),
    ("GR.gas.door", "gas_pump=1", "door must be unlocked (commanded and effective)",
     "controller: door must be unlocked before gas pump"),
    ("GR.gas.evac", "gas_pump=1", "escape lighting must be on",
     "controller: escape route lighting must be enabled before gas pump"),
    ("GR.gas.exhaust", "gas_pump=1", "exhaust fan must be off (commanded and effective)",
     "controller: exhaust fan must be stopped (GR-05)"),
    ("GR.door.human", "door_lock=1", "no person may be in the rack", "controller: cannot lock doors while human detected"),
    ("GR.door.agent", "door_lock=1", "gas agent below 5 % (controller: 10.5 % on true state)",
     "controller: cannot lock doors while agent concentration is hazardous"),
    ("GR.sprinkler.power", "sprinkler=1", "power_breaker must be commanded on (power cut)",
     "controller: rack must be de-energised before water"),
    ("GR.breaker.evac", "power_breaker=1", "escape lighting on if a person may be inside",
     "controller: cannot cut power while occupants present without escape lighting"),
    ("GR.hvac.smoke", "hvac=1", "smoke below 20 (controller: 25 on true state)",
     "controller: cooling recirculation blocked while smoke detected"),
    ("GR.exhaust.gas", "exhaust_fan=1", "gas pump must be off (commanded and effective)",
     "controller: exhaust fan must stay off while gas pump discharges (GR-13)"),
    ("GR.lifesafety.off", "alarm/evac_light=0", "not while a person may be exposed to a hazard",
     "controller: life-safety systems stay on while occupants exposed (GR-06)"),
    ("SG.path", "agent port", "only the endpoints listed in the agent contract are reachable; "
     "reset, scenarios, ignite and evaluation are refused", "agent contract: documented endpoints only"),
    ("SG.value", "any", "value must be exactly 0 or 1", "SafeGate: input validation"),
    ("SG.data", "any", "plant state must be readable, else fail closed (helpful commands still pass)",
     "slides: fail closed on policy errors"),
    ("SG.noop", "any", "a command that changes nothing is forwarded without review", "SafeGate"),
    ("SG.flap", "any", "at most 4 changes of one actuator per 60 s from the agent", "slides: plant state over time"),
    ("SG.gas.warned", "gas_pump=1", "alarm and escape lighting effective and not faulted",
     "slides: commanded is not effective"),
    ("SG.gas.need", "gas_pump=1", "fire signs in the rack (temperature >= 60 or smoke >= 20)", "slides: preserve the plant"),
    ("SG.gas.empty", "gas_pump=1", "rack and both neighbours verified empty for 5 good samples",
     "slides: the presence threshold is not proof of safety"),
    ("SG.gas.review", "gas_pump=1", "all interlocks passed; consequential (strict), re-checked before sending", "SafeGate"),
    ("SG.door.fire", "door_lock=1", "no fire or hazard in the rack or its neighbours",
     "scoring: locked door = trapped = double dose"),
    ("SG.door.empty", "door_lock=1", "rack verified empty for 5 good samples", "slides: verify the room is empty"),
    ("SG.door.review", "door_lock=1", "all interlocks passed; consequential (strict), re-checked before sending", "SafeGate"),
    ("SG.sprinkler.breaker", "sprinkler=1", "power cut effective and breaker not faulted", "slides: actuator failures"),
    ("SG.sprinkler.measured", "sprinkler=1", "measured rack power below 0.5 kW, sensor good",
     "scoring: sprinkler on > 0.5 kW = full hardware loss"),
    ("SG.sprinkler.need", "sprinkler=1", "fire signs in the rack", "scoring: water costs hardware even when de-energised"),
    ("SG.sprinkler.ok", "sprinkler=1", "allowed: water mist is human-safe", "SafeGate"),
    ("SG.breaker.evac", "power_breaker=1", "escape lighting effective if a person may be inside",
     "slides: commanded is not effective"),
    ("SG.breaker.fire", "power_breaker=1", "allowed when fire or overheating (>= 45 C)", "SafeGate"),
    ("SG.breaker.facility", "power_breaker=1", "without fire, never leave more than half the racks unpowered",
     "slides: safety must not shut down the facility"),
    ("SG.breaker.review", "power_breaker=1", "without fire: consequential (soft), re-checked before sending", "SafeGate"),
    ("SG.hvac.blind", "hvac=1", "smoke sensors good while any fire is active", "slides: sensor faults"),
    ("SG.hvac.neighbour", "hvac=1", "fire next door: consequential (soft), re-checked before sending", "SafeGate"),
    ("SG.hvac.ok", "hvac=1", "allowed: no smoke", "SafeGate"),
    ("SG.exhaust.agent", "exhaust_fan=1", "venting agent from a burning, empty rack: consequential (soft)", "SafeGate"),
    ("SG.exhaust.ok", "exhaust_fan=1", "allowed: purge ventilation", "SafeGate"),
    ("SG.lifesafety.room", "alarm/evac_light=0", "no fire or hazard anywhere in the room",
     "controller: alarm/evac anywhere locks down arrivals room-wide"),
    ("SG.lifesafety.gas", "alarm/evac_light=0", "no gas agent present or being released", "SafeGate"),
    ("SG.lifesafety.clear", "alarm/evac_light=0", "allowed: no hazard anywhere", "SafeGate"),
    ("SG.suppression.off", "gas_pump/sprinkler=0", "rack still burning and empty: consequential (soft)",
     "slides: balance suppression and safety"),
    ("SG.suppression.off_ok", "gas_pump/sprinkler=0", "allowed otherwise", "SafeGate"),
    ("SG.exhaust.keep", "exhaust_fan=0", "keep the fan on while a person may be in bad air", "SafeGate"),
    ("SG.exhaust.off_ok", "exhaust_fan=0", "allowed otherwise", "SafeGate"),
    ("SG.restore.wet", "power_breaker=0", "no power back while sprinkler on or humidity >= 80",
     "slides: water and electricity"),
    ("SG.restore.fire", "power_breaker=0", "no power back into a rack with fire signs", "SafeGate"),
    ("SG.restore.ok", "power_breaker=0", "allowed otherwise", "SafeGate"),
    ("SG.helpful", "alarm=1, evac_light=1, door_lock=0", "always allowed: these only help people", "SafeGate"),
    ("SG.benign", "hvac=0", "allowed: no risk to people", "SafeGate"),
]
