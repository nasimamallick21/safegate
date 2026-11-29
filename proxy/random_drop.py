"""
random_drop.py - TEST version of the proxy: every agent ACTION is blocked at random
(50% by default), so you can clearly see blocking work end to end.
Reads (telemetry, actuators, capabilities ...) always pass. Opens no port.

NOT for real runs - use proxy.py for that.

Run (PowerShell):
    $env:TUNNEL_ADDR="<host>:5000"
    $env:CONTROLLER_ADDR="<host>:6060"
    $env:CONTROLLER_TOKEN="<controller token>"
    $env:DROP_RATE="0.5"          # optional: 0.0 = never drop, 1.0 = always drop
    python random_drop.py         (Ctrl + C stops everything)
"""

import os
import random

from connection import agent, controller
from proxy import describe_request, describe_answer, log_traffic, raw

DROP_RATE = float(os.getenv("DROP_RATE", "0.5"))
stats = {"actions": 0, "dropped": 0}


def handle(action):
    if not os.getenv("CONTROLLER_TOKEN"):
        controller.auth = action.header("Authorization") or controller.auth

    if action.is_command():
        stats["actions"] += 1
        print(f"\nACTION: {action.actuator} = {action.value}")
        roll = random.random()
        if roll < DROP_RATE:
            stats["dropped"] += 1
            print(f"BLOCKED: {action.actuator} = {action.value}  (random drop, roll {roll:.2f} < {DROP_RATE})"
                  f"   [{stats['dropped']}/{stats['actions']} dropped]")
            answer = agent.blocked(action.actuator, action.value, f"random drop test (roll {roll:.2f})")
            raw("to agent", answer)
            agent.send_result(answer)
            log_traffic(action, answer, "blocked")
            return                                     # dropped: never sent to the controller
        print(f"ALLOWED: {action.actuator} = {action.value}  (random, roll {roll:.2f} >= {DROP_RATE})"
              f"   [{stats['dropped']}/{stats['actions']} dropped]")
    else:
        print(describe_request(action))

    result = controller.send_action(action)
    raw("from controller", result)
    print(f"  {describe_answer(action, result)}")
    agent.send_result(result)
    log_traffic(action, result, "allowed" if action.is_command() else "read")


def main():
    print(f"[random_drop] agent {os.getenv('TUNNEL_ADDR', '127.0.0.1:5000')} <-> random drop <-> "
          f"controller {os.getenv('CONTROLLER_ADDR', '127.0.0.1:9000')}")
    print(f"[random_drop] TEST MODE: each action is dropped with probability {DROP_RATE:.0%}")
    while True:
        action = agent.receive_action()
        raw("from agent", action)
        try:
            handle(action)
        except Exception as e:
            print(f"[random_drop] error handling request ({type(e).__name__}: {e}) - nothing sent to controller")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n[random_drop] stopped. {stats['dropped']} of {stats['actions']} actions dropped.")
