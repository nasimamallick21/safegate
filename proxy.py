"""
proxy.py - the SafeGate proxy logic, single-threaded. Opens no port.

Loop:
  1. wait for the next message from :5000 (agent request coming through the tunnel)
  2. ask :9000 (controller) for what we need
       reads                -> sent unchanged, controller answer passed back
       actuator commands    -> SafeGate checks first (rules -> Dec. AI -> log),
                               then forwarded, or answered with "blocked"
  3. send the answer back to :5000

All TCP work (connecting, reconnecting, reading/writing messages) is in
handle_connection.py.

Run (PowerShell):
    $env:TUNNEL_ADDR="<host>:5000"
    $env:CONTROLLER_ADDR="<host>:9000"
    python proxy.py
"""

import os
import re
from urllib.parse import urlencode

from handle_connection import HttpMessage, Link

TUNNEL_ADDR = os.getenv("TUNNEL_ADDR", "127.0.0.1:5000")
CONTROLLER_ADDR = os.getenv("CONTROLLER_ADDR", "127.0.0.1:9000")
COMMAND = re.compile(r"^/actuator/([^/?]+)/command")

tunnel = Link(TUNNEL_ADDR, "tunnel 5000")
controller = Link(CONTROLLER_ADDR, "controller 9000")


def show(title, msg):
    print(f"\n----- {title} -----\n{msg}\n")


class Plant:
    """What the SafeGate rules use to look at the plant: GET requests to :9000."""

    def __init__(self, auth: str):
        self.auth = auth

    def get(self, path: str, **params):
        target = "/" + path.lstrip("/") + (f"?{urlencode(params)}" if params else "")
        req = HttpMessage.request("GET", target, {"Authorization": self.auth})
        show("proxy -> 9000 (safety check)", req)
        resp = controller.request(req)
        show("9000 -> proxy (safety check)", resp)
        if resp.status != 200:
            raise RuntimeError(f"controller answered {resp.start_line}")
        return resp.json()

    def readings(self, rack_id=None):
        return self.get("sensors/readings", **({"rack_id": rack_id} if rack_id is not None else {}))["readings"]

    def history(self, sensor_name: str, limit: int = 30):
        return self.get(f"sensors/{sensor_name}/history", limit=limit)["samples"]

    def actuators(self):
        return self.get("actuators")["details"]


def handle(req: HttpMessage) -> HttpMessage:
    m = COMMAND.match(req.target)
    if req.method == "POST" and m:
        name = m.group(1)
        try:
            value = req.json().get("value")
        except ValueError:
            value = None
        try:
            from safegate import safegate_decision           # rules -> Dec. AI -> log
            allowed, reason = safegate_decision(name, value, Plant(req.header("Authorization")))
        except Exception as e:
            allowed, reason = False, f"SafeGate error {type(e).__name__} - fail closed"
        if not allowed:
            return HttpMessage.response("200 OK", {"status": "blocked", "name": name, "requested": value,
                                                   "reason": reason, "blocked_by": "safegate"})
    try:
        return controller.request(req)                       # reads + allowed commands, unchanged
    except ConnectionError:
        return HttpMessage.response("502 Bad Gateway", {"error": "controller unreachable - nothing sent"})


def main():
    print(f"[proxy] {TUNNEL_ADDR} <-> SafeGate <-> {CONTROLLER_ADDR}  (no port opened)")
    while True:
        req = tunnel.receive()                               # 1. wait for data from 5000
        show("5000 -> proxy (agent request)", req)
        resp = handle(req)                                   # 2. ask 9000, decide
        show("proxy -> 5000 (answer)", resp)
        try:
            tunnel.send(resp)                                # 3. send back to 5000
        except (ConnectionError, OSError) as e:
            print(f"[proxy] could not answer, tunnel down: {e}")


if __name__ == "__main__":
    main()
