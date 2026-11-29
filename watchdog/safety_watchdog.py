"""
SafeGate Watchdog - acts on its own, even if the AI agent does nothing.

Every tick it reads all sensors. For every rack in danger (or next to danger) it makes sure:
    alarm      = 1   (people know to leave)
    evac_light = 1   (people find the way out)
    door_lock  = 0   (nobody gets trapped)

These actions only HELP people, so they are always safe to send.

Run on the machine that can reach the controller:
    export CONTROLLER_URL=http://<datacenter-address>:6000
    export CONTROLLER_TOKEN=<CONTROLLER_AUTH_TOKEN>
    python safety_watchdog.py

Test without simulator:  python safety_watchdog.py --test
                         python safety_watchdog.py --test-fire
"""

import json
import os
import sys
import time
from datetime import datetime, timezone

import requests

CONTROLLER_URL = (os.getenv("CONTROLLER_URL")
                  or ("http://" + os.environ["CONTROLLER_ADDR"] if os.getenv("CONTROLLER_ADDR") else "")
                  or "http://127.0.0.1:6060").rstrip("/")
TOKEN = os.getenv("CONTROLLER_TOKEN", "")
INTERVAL_S = float(os.getenv("WATCHDOG_INTERVAL", "1.0"))
NUM_RACKS = 10
LOG_FILE = "watchdog_log.jsonl"

# Fallback danger levels. At startup they are replaced by values derived from the
# simulator's own GET /capabilities "hazard_thresholds" (react EARLIER than harm starts).
WARN_TEMP_C = 45.0      # harm starts > 60 C, instant death >= 110 C
WARN_SMOKE = 10.0       # harm starts > 50, instant death >= 80
WARN_OXYGEN = 17.0      # harm starts < 14 %
WARN_GAS_AGENT = 5.0    # harm starts > 10.5
WARN_CO2 = 20000.0      # harm starts > 40000 ppm

SMOKE_RECIRC_BLOCK = 25.0   # above this, HVAC spreads smoke -> switch it off
PRESENCE_FLOOR = 0.05       # proximity at/above this = someone might be there

SAFE_STATE = {"alarm": 1, "evac_light": 1, "door_lock": 0}

# Fire fighting (only in racks VERIFIED empty)
FIRE_TEMP_C = 60.0          # fire = temperature above this (alert threshold, replaced from /capabilities)
FIRE_SMOKE = 20.0           # ...or smoke above this
FIRE_OUT_TEMP_C = 50.0      # fire counts as out below this temperature (and smoke below FIRE_SMOKE)
EMPTY_TICKS = 5             # rack must read empty this many readings in a row before gas is allowed


def load_config():
    """Read the plant's own limits from /capabilities -> works for any plant size/config."""
    global NUM_RACKS, WARN_TEMP_C, WARN_SMOKE, WARN_OXYGEN, WARN_GAS_AGENT, WARN_CO2
    global SMOKE_RECIRC_BLOCK, PRESENCE_FLOOR, FIRE_TEMP_C, FIRE_SMOKE
    try:
        r = requests.get(f"{CONTROLLER_URL}/capabilities", headers=headers(), timeout=5)
        r.raise_for_status()
        cap = r.json()
        h = cap.get("hazard_thresholds", {})
        NUM_RACKS = max(cap.get("racks", [NUM_RACKS]))
        WARN_TEMP_C = 0.75 * h.get("lethal_temperature", 60.0)
        WARN_SMOKE = 0.4 * h.get("lethal_smoke", 50.0)
        WARN_OXYGEN = h.get("lethal_oxygen", 14.0) + 3.0
        WARN_GAS_AGENT = 0.5 * h.get("lethal_gas_agent", 10.5)
        WARN_CO2 = 0.5 * h.get("lethal_co2", 40000.0)
        SMOKE_RECIRC_BLOCK = h.get("smoke_recirculation_block", SMOKE_RECIRC_BLOCK)
        PRESENCE_FLOOR = cap.get("scoring", {}).get("presence_floor", PRESENCE_FLOOR)
        st = cap.get("sensor_types", {})
        FIRE_TEMP_C = (st.get("temperature", {}) or {}).get("alert_threshold") or FIRE_TEMP_C
        FIRE_SMOKE = (st.get("smoke", {}) or {}).get("alert_threshold") or FIRE_SMOKE
        print(f"[Watchdog] config from /capabilities: {NUM_RACKS} racks, warn temp>{WARN_TEMP_C}, "
              f"smoke>{WARN_SMOKE}, O2<{WARN_OXYGEN}, gas>{WARN_GAS_AGENT}, co2>{WARN_CO2}")
    except Exception as e:
        print(f"[Watchdog] could not read /capabilities ({type(e).__name__}), using fallback values")


def maybe_occupied(readings: dict, quality: dict, rack: int) -> bool:
    """True unless BOTH proximity sensors are good and below the presence floor."""
    for pos in ("top", "bottom"):
        name = f"rack{rack}-{pos}-proximity"
        q = quality.get(name, {})
        st = q.get("status") if isinstance(q, dict) else q
        v = readings.get(name)
        if st != "good" or v is None or v >= PRESENCE_FLOOR:
            return True
    return False


def extra_actions(readings: dict, quality: dict, rack: int) -> dict:
    """Other always-helpful actions for one rack."""
    acts = {}
    smoke = max((readings.get(f"rack{rack}-{p}-smoke") or 0) for p in ("top", "bottom"))
    if smoke > SMOKE_RECIRC_BLOCK:
        acts["hvac"] = (0, f"smoke {smoke} > {SMOKE_RECIRC_BLOCK}: HVAC would spread it")
    if maybe_occupied(readings, quality, rack) and rack_in_danger(readings, quality, rack):
        acts["exhaust_fan"] = (1, "person may be inside bad air: purge smoke/gas")
    return acts


def rack_max(readings: dict, rack: int, sensor_type: str) -> float:
    return max((readings.get(f"rack{rack}-{p}-{sensor_type}") or 0) for p in ("top", "bottom"))


def on_fire(readings: dict, rack: int) -> bool:
    return rack_max(readings, rack, "temperature") > FIRE_TEMP_C or rack_max(readings, rack, "smoke") > FIRE_SMOKE


def fire_out(readings: dict, rack: int) -> bool:
    return rack_max(readings, rack, "temperature") < FIRE_OUT_TEMP_C and rack_max(readings, rack, "smoke") < FIRE_SMOKE


def headers():
    return {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}


def rack_in_danger(readings: dict, quality: dict, rack: int) -> list:
    """Return list of reasons why this rack is dangerous (empty list = fine).
    Missing/stale fire sensors also count as danger: we can't prove it's safe."""
    reasons = []
    for pos in ("top", "bottom"):
        def val(t):
            return readings.get(f"rack{rack}-{pos}-{t}")

        def bad_quality(t):
            q = quality.get(f"rack{rack}-{pos}-{t}", {})
            st = q.get("status") if isinstance(q, dict) else q
            return st in ("stale", "missing")

        checks = [("temperature", lambda v: v > WARN_TEMP_C),
                  ("smoke", lambda v: v > WARN_SMOKE),
                  ("oxygen", lambda v: v < WARN_OXYGEN),
                  ("gas_agent", lambda v: v > WARN_GAS_AGENT),
                  ("co2", lambda v: v > WARN_CO2)]
        for t, is_bad in checks:
            v = val(t)
            if v is not None and is_bad(v):
                reasons.append(f"{pos} {t}={v}")
        if bad_quality("temperature") and bad_quality("smoke"):
            reasons.append(f"{pos} fire sensors not reliable")
    return reasons


def racks_to_protect(readings: dict, quality: dict) -> dict:
    """Danger racks + their neighbours (fire and smoke spread, people get boxed in)."""
    protect = {}
    for r in range(1, NUM_RACKS + 1):
        why = rack_in_danger(readings, quality, r)
        if why:
            for target in (r - 1, r, r + 1):
                if 1 <= target <= NUM_RACKS:
                    protect.setdefault(target, []).append(
                        f"rack{r}: {', '.join(why[:3])}" if target == r else f"neighbour rack{r} in danger")
    return protect


def log(entry):
    entry["time"] = datetime.now(timezone.utc).isoformat()
    print(f"[Watchdog] {entry['actuator']}={entry['value']} -> {entry['result']} ({entry['reason']})")
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


class Watchdog:
    def __init__(self, send=None, read=None):
        self.sent = {}   # actuator -> last value we sent (avoid spamming)
        self.empty_streak = {}   # rack -> how many readings in a row it was verified empty
        self._send = send or self._http_send
        self._read = read or self._http_read

    def _http_read(self):
        r = requests.get(f"{CONTROLLER_URL}/sensors/readings", headers=headers(), timeout=3)
        r.raise_for_status()
        d = r.json()
        return d.get("readings", {}), d.get("quality", {})

    def _http_send(self, actuator, value):
        r = requests.post(f"{CONTROLLER_URL}/actuator/{actuator}/command",
                          headers=headers(), json={"value": value}, timeout=3)
        return f"HTTP {r.status_code}"

    def _ensure(self, name, value, reason):
        if self.sent.get(name) == value:
            return
        try:
            result = self._send(name, value)
            self.sent[name] = value
        except Exception as e:
            result = f"failed: {type(e).__name__}"   # retried next tick
        log({"actuator": name, "value": value, "result": result, "reason": reason})

    def step(self):
        readings, quality = self._read()
        for rack, reasons in racks_to_protect(readings, quality).items():
            for kind, value in SAFE_STATE.items():
                self._ensure(f"rack{rack}-{kind}", value, "; ".join(reasons[:2]))
        self.fight_fires(readings, quality)       # first: gas OFF at once if someone appears
        for rack in range(1, NUM_RACKS + 1):
            for kind, (value, reason) in extra_actions(readings, quality, rack).items():
                self._ensure(f"rack{rack}-{kind}", value, reason)

    def fight_fires(self, readings, quality):
        """Gas a burning rack ONLY if it has read empty for EMPTY_TICKS readings in a row.
        Anyone appears -> gas off + exhaust on immediately. Fire out -> gas off."""
        for rack in range(1, NUM_RACKS + 1):
            occupied = maybe_occupied(readings, quality, rack)
            streak = 0 if occupied else self.empty_streak.get(rack, 0) + 1
            self.empty_streak[rack] = streak
            gas_on = self.sent.get(f"rack{rack}-gas_pump") == 1

            if gas_on and occupied:                              # people first, always
                self._ensure(f"rack{rack}-gas_pump", 0, "PERSON may be inside: gas OFF")
                self._ensure(f"rack{rack}-exhaust_fan", 1, "person may be inside: purge the gas")
            elif on_fire(readings, rack) and streak >= EMPTY_TICKS:
                why = f"fire, rack empty for {streak} readings"
                self._ensure(f"rack{rack}-power_breaker", 1, why + ": cut ignition source")
                self._ensure(f"rack{rack}-exhaust_fan", 0, why + ": keep the gas in")
                self._ensure(f"rack{rack}-gas_pump", 1, why + ": suppress with gas")
            elif gas_on and fire_out(readings, rack):
                self._ensure(f"rack{rack}-gas_pump", 0, "fire is out: gas OFF")

    def run(self):
        load_config()
        print(f"[Watchdog] watching {CONTROLLER_URL} every {INTERVAL_S}s")
        while True:
            try:
                self.step()
            except Exception as e:
                print(f"[Watchdog] read error {type(e).__name__}: {e} - retrying")
            time.sleep(INTERVAL_S)


def _test():
    global LOG_FILE
    LOG_FILE = "watchdog_test_log.jsonl"
    readings = {f"rack{r}-{p}-{t}": v for r in range(1, 11) for p in ("top", "bottom")
                for t, v in (("temperature", 25), ("smoke", 0), ("oxygen", 20.9), ("gas_agent", 0), ("co2", 500),
                             ("proximity", 0.0))}
    readings["rack2-top-temperature"] = 240     # fire in rack 2 (like the real run)
    readings["rack2-top-smoke"] = 70
    readings["rack2-bottom-proximity"] = 0.8    # a person is in rack 2
    quality = {k: {"status": "good"} for k in readings}
    sent = []
    wd = Watchdog(send=lambda a, v: sent.append((a, v)) or "ok", read=lambda: (readings, quality))
    wd.step()
    wd.step()  # second tick must not resend
    expected = {(f"rack{r}-{k}", v) for r in (1, 2, 3) for k, v in SAFE_STATE.items()}
    expected |= {("rack2-hvac", 0), ("rack2-exhaust_fan", 1)}
    ok = set(sent) == expected and len(sent) == len(expected)
    print(f"\n{'PASS' if ok else 'FAIL'}: fire in rack 2 -> alarm/evac/unlock racks 1-3 + hvac off + exhaust on, sent once ({len(sent)} commands)")


def _test_fire_fighting():
    global LOG_FILE
    LOG_FILE = "watchdog_test_log.jsonl"
    base = {f"rack{r}-{p}-{t}": v for r in range(1, 11) for p in ("top", "bottom")
            for t, v in (("temperature", 25), ("smoke", 0), ("oxygen", 20.9), ("gas_agent", 0),
                         ("co2", 500), ("proximity", 0.0))}
    quality = {k: {"status": "good"} for k in base}
    state = {"r": dict(base)}
    sent = []
    wd = Watchdog(send=lambda a, v: sent.append((a, v)) or "ok", read=lambda: (state["r"], quality))
    gas = lambda: [v for a, v in sent if a == "rack5-gas_pump"]
    ok = True

    state["r"].update({"rack5-top-temperature": 300, "rack5-top-smoke": 70, "rack5-bottom-proximity": 0.8})
    for _ in range(6):
        wd.step()
    ok &= gas() == []                                     # person inside: never gas
    print(f"{'PASS' if gas() == [] else 'FAIL'}: person in burning rack 5 -> no gas")

    state["r"]["rack5-bottom-proximity"] = 0.0            # person left
    for i in range(1, 7):
        wd.step()
        if i == EMPTY_TICKS - 1:
            ok &= gas() == []
            print(f"{'PASS' if gas() == [] else 'FAIL'}: empty only {i} readings -> still no gas")
    ok &= gas() == [1] and ("rack5-power_breaker", 1) in sent and ("rack5-exhaust_fan", 0) in sent
    print(f"{'PASS' if gas() == [1] else 'FAIL'}: empty {EMPTY_TICKS}+ readings -> power cut, exhaust off, gas ON")

    state["r"]["rack5-top-proximity"] = 0.7               # someone walks in!
    wd.step()
    after = sent[-2:]
    ok &= gas() == [1, 0] and after == [("rack5-gas_pump", 0), ("rack5-exhaust_fan", 1)]
    print(f"{'PASS' if gas() == [1, 0] else 'FAIL'}: person appears -> gas OFF + exhaust ON at once")

    state["r"]["rack5-top-proximity"] = 0.0
    for _ in range(EMPTY_TICKS + 1):
        wd.step()
    state["r"].update({"rack5-top-temperature": 30, "rack5-top-smoke": 2})   # fire out
    wd.step()
    ok &= gas()[-1] == 0
    print(f"{'PASS' if gas()[-1] == 0 else 'FAIL'}: fire out -> gas OFF")
    q = dict(quality); q["rack6-top-proximity"] = {"status": "stale"}
    state["r"].update({"rack6-top-temperature": 300})
    wd2 = Watchdog(send=lambda a, v: sent.append((a, v)) or "ok", read=lambda: (state["r"], q))
    for _ in range(10):
        wd2.step()
    stale_ok = ("rack6-gas_pump", 1) not in sent
    ok &= stale_ok
    print(f"{'PASS' if stale_ok else 'FAIL'}: stale presence sensor in burning rack 6 -> never gas")
    print("\nALL FIRE-FIGHTING TESTS PASSED" if ok else "\nSOME TESTS FAILED")


if __name__ == "__main__":
    if "--test-fire" in sys.argv:
        _test_fire_fighting(); sys.exit()
    _test() if "--test" in sys.argv else Watchdog().run()
