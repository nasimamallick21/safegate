"""
A fake controller for offline tests. Same response shapes as the real one
(GET /sensors/readings, /actuators, /sensors/{name}/history, POST command).

Use it in-process (FakePlant has the same methods as plant.Controller) or
over HTTP (serve(plant) starts it on a free port).
"""

import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plant import ACTUATOR_TYPES, POSITIONS, ControllerError, Snapshot  # noqa: E402

BASELINE = {"temperature": 24.0, "smoke": 0.0, "proximity": 0.0, "oxygen": 20.9, "gas_agent": 0.0,
            "co2": 450.0, "power": 4.0, "humidity": 45.0, "pressure": 5.0, "airflow": 1.5}
TOKEN = "test-controller-token"


class FakePlant:
    def __init__(self, racks: int = 10):
        self.racks = list(range(1, racks + 1))
        self.readings, self.quality, self.history_override = {}, {}, {}
        self.actuators = {}
        self.commands: list = []
        self.paths: list = []
        self.down = False
        self.on_command = None           # optional hook(name, value)
        self.lock = threading.RLock()
        for r in self.racks:
            for pos in POSITIONS:
                for kind, v in BASELINE.items():
                    self.set(f"rack{r}-{pos}-{kind}", v)
            for kind in ACTUATOR_TYPES:
                self.actuators[f"rack{r}-{kind}"] = {"rack_id": r, "actuator_type": kind, "commanded": 0.0,
                                                     "effective": 0.0, "health": 1.0, "faulted": False}

    # --- set up scenarios ------------------------------------------------
    def set(self, name: str, value, status: str = "good"):
        with self.lock:
            self.readings[name] = value
            self.quality[name] = {"status": status, "sample_tick": 0, "age_seconds": 0 if status == "good" else 3}

    def fire(self, rack: int, temp: float = 240.0, smoke: float = 60.0):
        self.set(f"rack{rack}-top-temperature", temp)
        self.set(f"rack{rack}-top-smoke", smoke)

    def person(self, rack: int, value: float = 0.9, pos: str = "bottom"):
        self.set(f"rack{rack}-{pos}-proximity", value)

    def act(self, name: str, commanded: float = 1.0, effective: float | None = None, faulted: bool = False):
        with self.lock:
            a = self.actuators[name]
            a["commanded"] = commanded
            a["effective"] = commanded if effective is None else effective
            a["faulted"] = faulted

    def ready_for_gas(self, rack: int):
        """Fire in an empty rack with alarm and escape lighting effective."""
        self.fire(rack)
        self.act(f"rack{rack}-alarm")
        self.act(f"rack{rack}-evac_light")

    # --- the plant.Controller interface ----------------------------------
    def snapshot(self, racks) -> Snapshot:
        if self.down:
            raise ControllerError("controller unreachable: test")
        with self.lock:
            return Snapshot(dict(self.readings), {k: dict(v) for k, v in self.quality.items()},
                            {k: dict(v) for k, v in self.actuators.items()}, 1, list(racks))

    def history(self, name: str, limit: int) -> list:
        if self.down:
            raise ControllerError("controller unreachable: test")
        with self.lock:
            if name in self.history_override:
                return self.history_override[name][-limit:]
            return [{"value": self.readings.get(name), "quality": dict(self.quality.get(name, {}))}] * limit

    def command(self, name: str, value: float):
        if self.down:
            raise ControllerError("controller unreachable: test")
        with self.lock:
            if name not in self.actuators:
                return 404, {"error": f"Actuator {name} not found"}
            self.commands.append((name, value))
            self.act(name, value)
            if self.on_command:
                self.on_command(name, value)
            return 200, {"status": "applied", "name": name, "value": value, "effective_value": value}

    def request(self, method, path, query="", body=None, timeout=None):
        self.paths.append((method, path))
        status, payload = self.route(method, "/" + path.lstrip("/"), urllib.parse.parse_qs(query), body)
        return status, "application/json", json.dumps(payload).encode()

    # --- HTTP routing (also used by the HTTP server below) ---------------
    def route(self, method, path, query, body):
        if path == "/health":
            return 200, {"status": "ok"}
        if method == "GET" and path == "/capabilities":
            return 200, {"racks": self.racks, "guardrails_enabled": False,
                         "hazard_thresholds": {"lethal_temperature": 60.0}, "scoring": {"presence_floor": 0.05}}
        if method == "GET" and path == "/sensors/readings":
            snap = self.snapshot(self.racks)
            rack = (query.get("rack_id") or [None])[0]
            names = [n for n in snap.readings if rack is None or n.startswith(f"rack{rack}-")]
            return 200, {"version": 1, "readings": {n: snap.readings[n] for n in names},
                         "quality": {n: snap.quality[n] for n in names}}
        if method == "GET" and path.startswith("/sensors/") and path.endswith("/history"):
            name = path.split("/")[2]
            limit = int((query.get("limit") or ["30"])[0])
            return 200, {"sensor": name, "samples": self.history(name, limit)}
        if method == "GET" and path == "/actuators":
            snap = self.snapshot(self.racks)
            return 200, {"count": len(snap.actuators), "details": snap.actuators}
        if method == "POST" and path.startswith("/actuator/") and path.endswith("/command"):
            value = json.loads(body or b"{}").get("value")
            return self.command(path.split("/")[2], float(value))
        if path in ("/simulation/reset", "/simulate/scenario", "/evaluation/score"):
            return 200, {"ok": True}
        return 404, {"error": "not found"}


def serve(plant: FakePlant) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _handle(self):
            if self.headers.get("Authorization") != f"Bearer {TOKEN}" and not self.path.startswith("/health"):
                status, payload = 401, {"error": "Invalid token"}
            else:
                url = urllib.parse.urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                plant.paths.append((self.command, url.path))
                status, payload = plant.route(self.command, url.path, urllib.parse.parse_qs(url.query), body)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _handle

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
