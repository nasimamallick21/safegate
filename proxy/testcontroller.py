"""
testcontroller.py - single-threaded test of the CONTROLLER side only.

Checks that connection.py can talk to the controller (6060 or 9000),
without needing the agent or the 5000 tunnel.

Run (PowerShell):
    $env:CONTROLLER_ADDR="<controller ip>:6060"
    $env:CONTROLLER_TOKEN="<real token>"
    python testcontroller.py
"""

import os

import redact
from connection import HttpMessage, controller

print(f"Testing controller at {os.getenv('CONTROLLER_ADDR', '127.0.0.1:9000')}\n")

# 1. rec_telemetry: WE ask the controller for sensor data (what SafeGate's rules use)
print("===== 1. rec_telemetry(rack_id=1) =====")
data = controller.rec_telemetry(rack_id=1)
for name, value in list(data["readings"].items())[:6]:
    q = data["quality"].get(name, {})
    print(f"  {name:28} {value:>10}   quality: {q.get('status') if isinstance(q, dict) else q}")
print(f"  ... {len(data['readings'])} sensors for rack 1\n")

# 2. send_telemetry: forward a request LIKE THE AGENT WOULD and show the raw answer
print("===== 2. send_telemetry (agent-style request) =====")
request = HttpMessage.request("GET", "/sensors/readings?rack_id=1&sensor_type=temperature",
                              {"Authorization": controller.auth})
print(f"--- request ---\n{redact.text(request)}")
answer = controller.send_telemetry(request)
print(f"--- answer ---\n{redact.text(answer)}\n")

# 3. ask_history: last samples of one presence sensor (used by the 'room empty?' rule)
print("===== 3. ask_history('rack1-top-proximity', 5) =====")
for s in controller.ask_history("rack1-top-proximity", 5):
    q = s.get("quality", {})
    print(f"  value={s.get('value')}   quality={q.get('status') if isinstance(q, dict) else q}")

# 4. capabilities: plant config
caps = controller.capabilities()
print(f"\n===== 4. capabilities =====\n  racks: {caps.get('racks')}   "
      f"presence threshold: {caps.get('hazard_thresholds', {}).get('human_presence')}")

print("\nAll controller calls worked.")
