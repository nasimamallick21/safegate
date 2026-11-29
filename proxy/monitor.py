"""
monitor.py - watch all traffic between agent and controller. Blocks NOTHING.
Single-threaded. Opens no port. All threads/TCP are in connection.py.

Every request from the agent (:5000) is printed, forwarded unchanged to the
controller, and the controller's answer is printed and sent back.
Commands are highlighted, and everything goes to traffic_log.jsonl (dashboard.py shows it).

Run (PowerShell):
    $env:TUNNEL_ADDR="<host>:5000"
    $env:CONTROLLER_ADDR="<host>:6060"
    $env:CONTROLLER_TOKEN="<controller token>"
    python monitor.py          (Ctrl + C stops everything)
"""

import json
import os
import re
from datetime import datetime, timezone

from connection import agent, controller
from proxy import describe_request, describe_answer, raw


def show(title, msg):
    """Print a message, but hide the token."""
    text = re.sub(r"(Authorization: Bearer )(\S{6})\S*", r"\1\2...", str(msg))
    print(f"===== {title} =====\n{text}")


def log_traffic(action, answer):
    try:
        with open("traffic_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "method": action.method,
                                "path": action.target, "status": answer.start_line.split(" ", 1)[-1],
                                "verdict": "command (monitor)" if action.is_command() else "read"}) + "\n")
    except OSError:
        pass


def main():
    print(f"[monitor] agent {os.getenv('TUNNEL_ADDR', '127.0.0.1:5000')} <-> monitor <-> "
          f"controller {os.getenv('CONTROLLER_ADDR', '127.0.0.1:9000')}")
    print("[monitor] watching only - nothing is blocked")
    while True:
        action = agent.receive_action()                # wait from 5000
        raw("from agent", action)
        if action.is_command():
            print(f"\nACTION: {action.actuator} = {action.value}   (monitor: not checked, not blocked)")
        else:
            print(describe_request(action))
        try:
            result = controller.send_action(action)    # forward unchanged
            raw("from controller", result)
            print(f"  {describe_answer(action, result)}")
            agent.send_result(result)                  # answer back to 5000
            log_traffic(action, result)
        except Exception as e:                         # one bad message must never stop the monitor
            print(f"[monitor] error ({type(e).__name__}: {e})")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[monitor] stopped (connections closed)")
