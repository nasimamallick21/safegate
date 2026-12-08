"""
security.py - the cybersecurity part of SafeGate. Generic: no device names.

1. ENDPOINT ALLOWLIST  - the agent may only use the API it needs:
       GET  /health  /capabilities  /sensors  /sensors/readings
            /sensors/<name>/history  /actuators  /simulation/events
       POST /actuator/<name>/command
   Anything else (other paths, other methods) is blocked and never reaches the controller.

2. QUARANTINE - if the agent gets QUARANTINE_AFTER commands blocked within
   QUARANTINE_WINDOW seconds it looks broken or compromised:
   for QUARANTINE_SECONDS every attempt to switch ON a device the plant does not
   mark "safe" is blocked. Switching OFF and safe devices (alarm, lights, ...)
   still go through the normal checks, so protective actions are never stopped.

Settings (PowerShell):  $env:SAFEGATE_QUARANTINE_AFTER="3"   (blocked commands)
                        $env:SAFEGATE_QUARANTINE_WINDOW="60" (seconds)
                        $env:SAFEGATE_QUARANTINE_SECONDS="60"
"""

import os
import re
import time
from collections import deque

from rule_engine import command_value

QUARANTINE_AFTER = int(os.getenv("SAFEGATE_QUARANTINE_AFTER", "3"))
QUARANTINE_WINDOW = float(os.getenv("SAFEGATE_QUARANTINE_WINDOW", "60"))
QUARANTINE_SECONDS = float(os.getenv("SAFEGATE_QUARANTINE_SECONDS", "60"))

ALLOWED = [
    ("GET", r"/health"),
    ("GET", r"/capabilities"),
    ("GET", r"/sensors"),
    ("GET", r"/sensors/readings"),
    ("GET", r"/sensors/[A-Za-z0-9_\-]+/history"),
    ("GET", r"/actuators"),
    ("GET", r"/simulation/events"),
    ("POST", r"/actuator/rack[1-9][0-9]*-[a-z_]+/command"),
]

_blocked_times = deque()
_quarantine_until = 0.0


def allowed_request(action):
    """(True, '') if the method + path is on the allowlist, else (False, reason)."""
    path = action.target.split("?", 1)[0].rstrip("/") or "/"
    for method, pattern in ALLOWED:
        if action.method == method and re.fullmatch(pattern, path):
            return True, ""
    return False, f"endpoint not allowed: {action.method} {path}"


def record(allowed, now=None):
    """Remember a rule decision. Returns True when this block starts a quarantine."""
    global _quarantine_until
    now = time.time() if now is None else now
    if allowed:
        return False
    _blocked_times.append(now)
    while _blocked_times and now - _blocked_times[0] > QUARANTINE_WINDOW:
        _blocked_times.popleft()
    if len(_blocked_times) >= QUARANTINE_AFTER and now >= _quarantine_until:
        _quarantine_until = now + QUARANTINE_SECONDS
        _blocked_times.clear()
        return True
    return False


def quarantined(now=None):
    now = time.time() if now is None else now
    return max(0.0, _quarantine_until - now)


def quarantine_block(name, value, risks, now=None):
    """Reason to block during quarantine, or None. Only switching ON non-safe devices."""
    left = quarantined(now)
    if not left or command_value(value) == 0:        # invalid values count as "on": blocked
        return None
    kind = name.split("-", 1)[-1]
    if risks.get(kind) == "safe":
        return None
    return f"agent quarantined ({left:.0f}s left), {kind} on not accepted"
