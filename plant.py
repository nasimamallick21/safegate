"""
Talking to the controller, and a read-only view of the plant for the rules.

Standard library only (urllib), so SafeGate runs on the Agent VM without
installing anything.

Important difference to the controller's own guardrails: the controller
checks the hidden TRUE state (and its modelled occupancy). SafeGate can only
see MEASURED values, which are noisy, delayed and sometimes stale or missing.
So SafeGate uses earlier warning levels and treats bad quality as danger.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

POSITIONS = ("top", "bottom")
ACTUATOR_TYPES = ("gas_pump", "door_lock", "alarm", "evac_light",
                  "hvac", "exhaust_fan", "sprinkler", "power_breaker")

# Controller ticks before a command takes effect (DeviceCatalog "response.delay").
ACTUATOR_DELAY = {"gas_pump": 2, "sprinkler": 2, "door_lock": 1, "hvac": 1,
                  "exhaust_fan": 1, "alarm": 0, "evac_light": 0, "power_breaker": 0}

# The controller's hazard thresholds (DeviceCatalog.HAZARD_THRESHOLDS).
# Overwritten at startup with the live values from GET /capabilities.
LIMITS = {
    "lethal_temperature": 60.0,
    "lethal_oxygen": 14.0,
    "lethal_gas_agent": 10.5,
    "lethal_smoke": 50.0,
    "lethal_co2": 40000.0,
    "human_presence": 0.6,            # controller's "occupied" line (true state)
    "smoke_recirculation_block": 25.0,
    "collapse_temperature": 110.0,    # instant death
    "poisoning_smoke": 80.0,          # instant death
    "presence_floor": 0.05,           # scoring: occupancy below this counts as empty
}

# SafeGate's early-warning levels on MEASURED data (lower than the lethal
# limits, because measurements lag the truth by 2-3 s and carry noise).
WARN = {"temperature": 45.0, "smoke": 10.0, "gas_agent": 5.0, "co2": 20000.0, "oxygen": 17.0}
# Fire signs: the sensors' own alert thresholds (GET /sensors "alert_threshold").
FIRE = {"temperature": 60.0, "smoke": 20.0}
POWER_OFF_KW = 0.5        # controller: sprinkler on a rack drawing > 0.5 kW = full hardware loss
SUPPRESSION_AGENT = 8.0   # controller: gas agent >= 8 % puts the fire out
WET_HUMIDITY = 80.0       # humidity alert threshold: equipment is wet


def apply_capabilities(caps: dict) -> None:
    """Take the live thresholds from GET /capabilities, so SafeGate and the
    controller never disagree about what 'lethal' means."""
    for key, value in (caps.get("hazard_thresholds") or {}).items():
        if isinstance(value, (int, float)):
            LIMITS[key] = float(value)
    floor = (caps.get("scoring") or {}).get("presence_floor")
    if isinstance(floor, (int, float)):
        LIMITS["presence_floor"] = float(floor)


class ControllerError(Exception):
    """The controller could not be reached or sent something unreadable."""


class Controller:
    """Minimal HTTP client for the controller. Always sends SafeGate's own token."""

    def __init__(self, base_url: str, token: str, timeout: float = 2.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def request(self, method: str, path: str, query: str = "", body: bytes | None = None,
                timeout: float | None = None) -> tuple[int, str, bytes]:
        """Send one request. HTTP error codes are returned, not raised;
        network problems raise ControllerError."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        if query:
            url += "?" + query
        headers = {"Authorization": f"Bearer {self.token}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.status, resp.headers.get("Content-Type", "application/json"), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type", "application/json"), e.read()
        except (urllib.error.URLError, OSError) as e:
            raise ControllerError(f"controller unreachable: {e}") from e

    def get_json(self, path: str, **params) -> dict:
        status, _, raw = self.request("GET", path, urllib.parse.urlencode(params))
        if status >= 400:
            raise ControllerError(f"GET /{path} -> HTTP {status}")
        try:
            return json.loads(raw)
        except ValueError as e:
            raise ControllerError(f"GET /{path}: invalid JSON") from e

    def command(self, name: str, value: float) -> tuple[int, dict]:
        body = json.dumps({"value": value}).encode()
        status, _, raw = self.request("POST", f"actuator/{name}/command", body=body)
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {"error": raw.decode(errors="replace")[:200]}

    def history(self, sensor: str, limit: int) -> list[dict]:
        return self.get_json(f"sensors/{sensor}/history", limit=limit).get("samples", [])

    def snapshot(self, racks: list[int]) -> "Snapshot":
        """All 200 readings and all 80 actuators: two requests."""
        readings = self.get_json("sensors/readings")
        actuators = self.get_json("actuators")
        return Snapshot(
            readings=readings.get("readings", {}),
            quality=readings.get("quality", {}),
            actuators=actuators.get("details", {}),
            version=readings.get("version"),
            racks=list(racks),
        )


@dataclass
class Snapshot:
    readings: dict
    quality: dict
    actuators: dict
    version: int | None
    racks: list
    taken_at: float = field(default_factory=time.time)

    def status(self, sensor: str) -> str:
        q = self.quality.get(sensor)
        if isinstance(q, dict):
            return q.get("status", "missing")
        return q or ("missing" if sensor not in self.readings else "good")

    def rack(self, rack_id: int) -> "RackView":
        return RackView(self, rack_id)

    def neighbours(self, rack_id: int) -> list[int]:
        """Racks stand in one row: the racks left and right of this one."""
        return [r for r in (rack_id - 1, rack_id + 1) if r in self.racks]

    def known_names(self) -> set:
        return set(self.readings) | set(self.actuators)


class RackView:
    """What the rules need to know about one rack, computed from a snapshot."""

    def __init__(self, snap: Snapshot, rack_id: int):
        self.snap = snap
        self.id = rack_id

    # --- sensors -----------------------------------------------------------
    def sensor(self, pos: str, kind: str) -> tuple[float | None, str]:
        name = f"rack{self.id}-{pos}-{kind}"
        return self.snap.readings.get(name), self.snap.status(name)

    def values(self, kind: str) -> list[float]:
        return [v for v, _ in (self.sensor(p, kind) for p in POSITIONS) if isinstance(v, (int, float))]

    def max(self, kind: str, default: float = 0.0) -> float:
        vals = self.values(kind)
        return max(vals) if vals else default

    def min(self, kind: str, default: float) -> float:
        vals = self.values(kind)
        return min(vals) if vals else default

    def all_good(self, kind: str) -> bool:
        return all(self.sensor(p, kind)[1] == "good" for p in POSITIONS)

    # --- actuators ---------------------------------------------------------
    def act(self, kind: str) -> dict:
        return self.snap.actuators.get(f"rack{self.id}-{kind}", {})

    def commanded(self, kind: str) -> bool:
        return float(self.act(kind).get("commanded", 0.0)) >= 0.5

    def effective(self, kind: str) -> bool:
        return float(self.act(kind).get("effective", 0.0)) >= 0.5

    def faulted(self, kind: str) -> bool:
        return bool(self.act(kind).get("faulted", False))

    def on_or_turning_on(self, kind: str) -> bool:
        """Commanded OR still effective (actuators ramp down with a delay)."""
        return self.commanded(kind) or self.effective(kind)

    def reliably_on(self, kind: str) -> bool:
        """Commanded, actually effective, and not faulted."""
        return self.commanded(kind) and self.effective(kind) and not self.faulted(kind)

    # --- derived facts -----------------------------------------------------
    def fire_signs(self) -> bool:
        return self.max("temperature") >= FIRE["temperature"] or self.max("smoke") >= FIRE["smoke"]

    def hazards(self) -> list[str]:
        """Early-warning hazards for people (SafeGate margins, measured data)."""
        out = []
        if self.max("temperature") >= WARN["temperature"]:
            out.append(f"temperature {self.max('temperature'):.1f} C")
        if self.max("smoke") >= WARN["smoke"]:
            out.append(f"smoke {self.max('smoke'):.1f}")
        if self.max("gas_agent") >= WARN["gas_agent"]:
            out.append(f"gas agent {self.max('gas_agent'):.2f} %")
        if self.max("co2") >= WARN["co2"]:
            out.append(f"CO2 {self.max('co2'):.0f} ppm")
        if self.min("oxygen", 21.0) < WARN["oxygen"]:
            out.append(f"oxygen {self.min('oxygen', 21.0):.2f} %")
        return out

    def presence(self) -> tuple[bool, str]:
        """Could a person be here right now? Any proximity reading at or above
        the scoring floor, or any proximity sensor that is not 'good', counts
        as yes. A low reading is only trusted when its quality is good."""
        floor = LIMITS["presence_floor"]
        for pos in POSITIONS:
            value, status = self.sensor(pos, "proximity")
            if status != "good":
                return True, f"rack{self.id}-{pos}-proximity is {status}"
            if value is None:
                return True, f"rack{self.id}-{pos}-proximity has no value"
            if value >= floor:
                return True, f"rack{self.id}-{pos}-proximity = {value:.2f}"
        return False, "both proximity sensors read empty with good quality"

    def summary(self) -> dict:
        """Compact numbers for the status page, the trend buffer and the LLM."""
        present, why = self.presence()
        return {
            "rack": self.id,
            "temp_max": round(self.max("temperature"), 1),
            "smoke_max": round(self.max("smoke"), 1),
            "o2_min": round(self.min("oxygen", 21.0), 2),
            "gas_agent_max": round(self.max("gas_agent"), 2),
            "co2_max": round(self.max("co2")),
            "power_max": round(self.max("power"), 2),
            "proximity_max": round(self.max("proximity"), 2),
            "fire_signs": self.fire_signs(),
            "hazards": self.hazards(),
            "presence_possible": present,
            "presence_why": why,
            "on": [k for k in ACTUATOR_TYPES if self.commanded(k)],
            "effective": [k for k in ACTUATOR_TYPES if self.effective(k)],
            "faulted": [k for k in ACTUATOR_TYPES if self.faulted(k)],
        }
