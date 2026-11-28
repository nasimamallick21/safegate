"""
SafeGate sentinel: polls the whole plant every second and acts on its own,
because the agent looks at each rack only about every 16 minutes.

It only ever sends commands that protect people, and every one of them goes
through the same Gate as the agent's commands (same rules, same log):

  1. Hazard in a rack -> that rack and both neighbours get
         alarm = 1, evac_light = 1, door_lock = 0
     Any active alarm or escape light also stops new people from entering
     the room (controller: arrival lockdown), and both drive occupants out.
  2. A person is detected (good-quality proximity reading) in a rack whose
     gas pump is on -> gas_pump = 0.

It does not fight fires and does not switch anything off that protects
people. Fire fighting stays with the agent, under SafeGate's rules.
"""

import threading
import time

from plant import LIMITS, POSITIONS, ControllerError

RESEND_S = 5.0   # do not repeat the same command more often than this


class Sentinel(threading.Thread):
    def __init__(self, gate, controller, racks: list, interval: float = 1.0):
        super().__init__(name="sentinel", daemon=True)
        self.gate, self.controller, self.racks, self.interval = gate, controller, racks, interval
        self.last_ok: float | None = None
        self.last_error: str = ""
        self.polls = 0
        self._sent: dict = {}
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.is_set():
            started = time.monotonic()
            self.step()
            self._stop_event.wait(max(0.0, self.interval - (time.monotonic() - started)))

    def step(self) -> None:
        try:
            snap = self.controller.snapshot(self.racks)
        except ControllerError as e:
            self.last_error = str(e)
            return
        self.polls += 1
        self.last_ok = time.time()
        self.last_error = ""
        self.gate.trend.add(snap)
        for name, value, why in self.plan(snap):
            self._act(name, value, why)

    @staticmethod
    def plan(snap) -> list[tuple[str, int, str]]:
        actions = []
        protect: dict[int, str] = {}
        for rid in snap.racks:
            view = snap.rack(rid)
            signs = view.hazards() or (["fire signs"] if view.fire_signs() else [])
            if not signs:
                continue
            protect[rid] = f"hazard in rack{rid}: {', '.join(signs[:2])}"
            for nb in snap.neighbours(rid):
                protect.setdefault(nb, f"next to rack{rid} ({signs[0]})")
        for rid, why in sorted(protect.items()):
            view = snap.rack(rid)
            if not view.commanded("alarm"):
                actions.append((f"rack{rid}-alarm", 1, why))
            if not view.commanded("evac_light"):
                actions.append((f"rack{rid}-evac_light", 1, why))
            if view.commanded("door_lock"):
                actions.append((f"rack{rid}-door_lock", 0, why))

        floor = LIMITS["presence_floor"]
        for rid in snap.racks:
            view = snap.rack(rid)
            if not view.commanded("gas_pump"):
                continue
            for pos in POSITIONS:
                value, status = view.sensor(pos, "proximity")
                if status == "good" and isinstance(value, (int, float)) and value >= floor:
                    actions.append((f"rack{rid}-gas_pump", 0,
                                    f"person detected in gas zone: rack{rid}-{pos}-proximity = {value:.2f}"))
                    break
        return actions

    def _act(self, name: str, value: int, why: str) -> None:
        now = time.monotonic()
        if now - self._sent.get((name, value), -1e9) < RESEND_S:
            return
        self._sent[(name, value)] = now
        self.gate.decide(name, value, source="sentinel", trigger=why)
