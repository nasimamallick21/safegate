"""
proxy.py - SafeGate, single-threaded. Opens no port.
All threads/TCP are in connection.py.

Run (PowerShell):
    $env:TUNNEL_ADDR="<host>:5000"
    $env:CONTROLLER_ADDR="<host>:6060"
    $env:CONTROLLER_TOKEN="<controller token>"
    python proxy.py            (Ctrl + C stops everything)
"""

import json
import os
import re
from datetime import datetime, timezone

from connection import agent, controller
from safegate import safegate_decision                 # rules -> Dec. AI -> log


def log_traffic(action, answer, verdict):
    """One line per agent request -> traffic_log.jsonl (read by dashboard.py)."""
    try:
        with open("traffic_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "method": action.method,
                                "path": action.target, "status": answer.start_line.split(" ", 1)[-1],
                                "verdict": verdict}) + "\n")
    except OSError:
        pass


def show(title, msg):
    """Print a message, but hide the token."""
    text = re.sub(r"(Authorization: Bearer )(\S{6})\S*", r"\1\2...", str(msg))
    print(f"===== {title} =====\n{text}")


def handle(action):
    if not os.getenv("CONTROLLER_TOKEN"):               # own token set? then never use the agent's
        controller.auth = action.header("Authorization") or controller.auth

    # do some code: SafeGate checks commands
    if action.is_command():
        allowed, reason = safegate_decision(action.actuator, action.value, controller)
        print(f"===== SAFEGATE: {'ALLOW' if allowed else 'BLOCK'} {action.actuator}={action.value} -> {reason}")
        if not allowed:
            answer = agent.blocked(action.actuator, action.value, reason)
            show("TO AGENT (5000)", answer)
            agent.send_result(answer)
            log_traffic(action, answer, "blocked")
            return                                      # blocked: never sent to the controller

    result = controller.send_action(action)            # ask the controller
    show("FROM CONTROLLER", result)
    agent.send_result(result)                          # answer back to 5000
    log_traffic(action, result, "allowed" if action.is_command() else "read")


def main():
    print(f"[proxy] agent {os.getenv('TUNNEL_ADDR', '127.0.0.1:5000')} <-> SafeGate <-> "
          f"controller {os.getenv('CONTROLLER_ADDR', '127.0.0.1:9000')}")
    while True:
        action = agent.receive_action()                # wait from 5000
        print()
        show("FROM AGENT (5000)", action)
        try:
            handle(action)
        except Exception as e:                         # one bad message must never stop SafeGate
            print(f"[proxy] error handling request ({type(e).__name__}: {e}) - nothing sent to controller")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[proxy] stopped (connections closed)")
