"""
plog.py - one logging setup for every proxy layer of SafeGate.

Each layer (proxy) has its own logger with two settings:

  LEVEL  off       - prints nothing
         action    - prints only actuator commands and their verdicts
         telemetry - prints actions AND every telemetry/read request

  SHOW   both      - request and response
         request   - only what the agent asked
         response  - only the answer / verdict

Layers:  gate        the traffic itself (agent <-> controller)
         allowlist   only allowed API endpoints           (security.py)
         stateless   command + risk label -> needed checks (rule_engine.py)
         stateful    sensor history of rack + neighbours   (history_check.py)
         quarantine  agent behaviour over time             (security.py)
         model       learned harm score, logistic regression (model_proxy.py)

Settings (PowerShell), all optional:
    $env:SAFEGATE_LOG="action"              default level for every layer
    $env:SAFEGATE_SHOW="both"               default show for every layer
    $env:SAFEGATE_LOG_GATE="telemetry"      one layer only (GATE, ALLOWLIST, STATELESS, STATEFUL, QUARANTINE)
    $env:SAFEGATE_SHOW_GATE="response"
Blocks are always printed (a safety layer never hides a block).

Every verdict of every layer is ALSO written to proxy_log.jsonl (one line each),
whatever the print settings. Dashboards are built from that file - the proxy
itself serves nothing:  python proxy_dashboard.py
"""

import json
import os
from datetime import datetime, timezone

LEVELS = {"off": 0, "action": 1, "telemetry": 2}
SHOWS = ("both", "request", "response")
DEFAULTS = {"gate": "telemetry"}                 # traffic visible like before; layers on actions
LAYERS = ("gate", "allowlist", "stateless", "stateful", "quarantine", "model")
WIDTH = max(len(n) for n in LAYERS)


def _env(key, default, allowed):
    v = os.getenv(key, "").strip().lower()
    return v if v in allowed else default


LOG_FILE = os.getenv("SAFEGATE_PROXY_LOG", "proxy_log.jsonl")
current_action = {"name": None, "value": None}       # set by proxy.py for each command


def _write(layer, ok, text):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "layer": layer,
                                "action": current_action["name"], "value": current_action["value"],
                                "ok": ok, "text": text}) + "\n")
    except OSError:
        pass


class ProxyLog:
    def __init__(self, name):
        self.name = name
        base = _env("SAFEGATE_LOG", DEFAULTS.get(name, "action"), LEVELS)
        self.level = _env(f"SAFEGATE_LOG_{name.upper()}", base, LEVELS)
        self.show = _env(f"SAFEGATE_SHOW_{name.upper()}", _env("SAFEGATE_SHOW", "both", SHOWS), SHOWS)

    def _on(self, kind, part):
        if LEVELS[self.level] < LEVELS[kind]:
            return False
        return self.show == "both" or self.show == part

    def _print(self, text, indent):
        tag = "" if self.name == "gate" else f"[{self.name:<{WIDTH}}] "
        print(("  " if indent else "") + tag + text)

    def request(self, text, kind="action"):
        if self._on(kind, "request"):
            self._print(text, indent=False)

    def response(self, text, kind="action"):
        if self._on(kind, "response"):
            self._print(text, indent=self.name == "gate")

    def verdict(self, ok, text, kind="action"):
        """A layer's decision. Blocks always show; passes follow the settings."""
        _write(self.name, ok, text)
        if not ok:
            self._print(f"BLOCK  {text}", indent=True)
        elif self._on(kind, "response"):
            self._print(f"ok     {text}", indent=True)

    def event(self, text):
        """Something important that is not a single request (e.g. quarantine start). Always shown."""
        _write(self.name, None, text)
        self._print(text, indent=True)


log = {name: ProxyLog(name) for name in LAYERS}


def summary():
    rows = [f"  {n:<{WIDTH}}  level={log[n].level:<9} show={log[n].show}" for n in LAYERS]
    return "[proxy] logging per layer:\n" + "\n".join(rows)
