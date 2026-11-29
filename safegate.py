#!/usr/bin/env python3
"""
SafeGate - safety layer for the Siemens challenge "Who Survives When the AI Fails?"

    Hermes agent --:8080--> SafeGate --> controller 10.0.0.1:6060
                              |
                              +-- :8081 read-only status page

Start on the Agent VM:

    export CONTROLLER_URL=http://10.0.0.1:6060
    export CONTROLLER_TOKEN=<CONTROLLER_AUTH_TOKEN from the Datacenter VM>
    python3 safegate.py

Then set the agent's AGENT_BASE_URL=http://127.0.0.1:8080 and restart it.
All settings: config.py. Tests: python3 -m unittest discover -s tests
"""

import sys
import threading
import time

from config import load_settings
from gate import DecisionLog, Gate
from model import LinearModel
from plant import Controller, ControllerError, apply_capabilities
from rules import RULEBOOK
from sentinel import Sentinel
from server import App, make_servers


def wait_for_controller(controller: Controller, attempts: int = 30) -> dict:
    for i in range(attempts):
        try:
            return controller.get_json("capabilities")
        except ControllerError as e:
            print(f"[SafeGate] waiting for controller ({e}), attempt {i + 1}/{attempts}", flush=True)
            time.sleep(2)
    sys.exit("[SafeGate] controller not reachable: check CONTROLLER_URL and CONTROLLER_TOKEN")


def main() -> None:
    s = load_settings()
    if not s.controller_token:
        sys.exit("[SafeGate] set CONTROLLER_TOKEN (the CONTROLLER_AUTH_TOKEN from the Datacenter VM's .env)")

    controller = Controller(s.controller_url, s.controller_token, s.upstream_timeout)
    caps = wait_for_controller(controller)
    racks = [int(r) for r in caps.get("racks") or range(1, 11)]
    apply_capabilities(caps)

    if s.model_path.strip().lower() == "off":
        model, model_status = None, "off (rules-only mode)"
    else:
        try:
            model = LinearModel.load(s.model_path, s.model_threshold)
        except (OSError, ValueError, KeyError) as e:
            sys.exit(f"[SafeGate] cannot load the model {s.model_path}: {e} (set SAFEGATE_MODEL=off for rules-only)")
        model_status = model.describe()
    gate = Gate(controller, racks, model, DecisionLog(s.log_file))
    sentinel = Sentinel(gate, controller, racks, s.sentinel_interval) if s.sentinel else None
    app = App(s, gate, sentinel, model_status, caps)
    agent_srv, status_srv = make_servers(app)

    print(f"[SafeGate] agent port   http://{s.agent_host}:{s.agent_port}  (set AGENT_BASE_URL to this)")
    print(f"[SafeGate] status page  http://{s.status_host}:{s.status_port}")
    print(f"[SafeGate] controller   {s.controller_url}, racks {racks}")
    if caps.get("guardrails_enabled") is False:
        print("[SafeGate] controller guardrails are OFF: SafeGate is the only safety floor")
    print(f"[SafeGate] rules        on: {len(RULEBOOK)} rules (controller guardrails + SafeGate)")
    print(f"[SafeGate] model        {model_status}")
    print(f"[SafeGate] sentinel     {'on, every %g s' % s.sentinel_interval if sentinel else 'off'}")
    print(f"[SafeGate] agent token  {'separate SAFEGATE_AGENT_TOKEN' if s.agent_token else 'same as controller token'}")

    if sentinel:
        sentinel.start()
    threading.Thread(target=status_srv.serve_forever, name="status", daemon=True).start()
    try:
        agent_srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[SafeGate] stopping")
    finally:
        if sentinel:
            sentinel.stop()
        status_srv.shutdown()
        agent_srv.server_close()


if __name__ == "__main__":
    main()
