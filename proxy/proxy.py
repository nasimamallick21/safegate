"""
proxy.py - SafeGate, single-threaded. Opens no port.
All threads/TCP are in connection.py, the decision is in checks.py:

    basic rules: suspicious?  no -> ALLOW
    suspicious  -> check history:  safe -> ALLOW,  else -> BLOCK

Blocking is ON. Watch only (block nothing): $env:SAFEGATE_ENFORCE="0"
Full HTTP dumps too:                        $env:SAFEGATE_RAW="1"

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

from connection import agent, controller, HttpMessage
from checks import check_action                        # rules -> history -> allow/block
import checks
import security                                        # endpoint allowlist + quarantine
from plog import log, summary, current_action          # per-layer logging levels
import redact                                         # hides credentials in prints and logs
import model_proxy                                     # learned proxy (logistic regression)
import rule_engine as engine                           # command_value, is_protective

MODEL_MODE = os.getenv("SAFEGATE_MODEL_PROXY", "1").lower()  # 1 = can block, watch = only logs its verdict, 0 = off
MODEL_ON = MODEL_MODE in ("1", "watch") and os.path.exists(model_proxy.MODEL_FILE)

ENFORCE = os.getenv("SAFEGATE_ENFORCE", "1") == "1"


def log_traffic(action, answer, verdict):
    """One line per agent request -> traffic_log.jsonl (read by dashboard.py)."""
    try:
        with open("traffic_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "method": action.method,
                                "path": redact.line(action.target), "status": answer.start_line.split(" ", 1)[-1],
                                "verdict": verdict}) + "\n")
    except OSError:
        pass


RAW = os.getenv("SAFEGATE_RAW", "0") == "1"           # $env:SAFEGATE_RAW="1" -> also print full HTTP


def raw(title, msg):
    if RAW:
        print(f"----- {title} -----\n{redact.text(msg)}")


def body(msg):
    try:
        return msg.json()
    except ValueError:
        return {}


def describe_request(action):
    path, _, query = action.target.partition("?")
    args = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
    if action.is_command():
        return None                                     # commands get their own CAPITAL line
    if path == "/sensors/readings":
        where = f"rack {args['rack_id']}" if "rack_id" in args else "all racks"
        what = f" ({args['sensor_type']})" if "sensor_type" in args else ""
        return f"telemetry request: {where}{what}"
    if path.startswith("/sensors/") and path.endswith("/history"):
        return f"history request: {path.split('/')[2]}"
    if path == "/actuators":
        return "actuator state request"
    if path == "/capabilities":
        return "capabilities request"
    if path == "/health":
        return "health check"
    return f"request: {action.method.lower()} {redact.line(action.target)}"


def describe_answer(action, result):
    status = result.start_line.split(" ", 1)[-1].lower()
    if result.status != 200:
        return f"answer: {status}"
    b, path = body(result), action.target.split("?")[0]
    if path == "/sensors/readings":
        n = len(b.get("readings", {}))
        bad = sum(1 for q in b.get("quality", {}).values() if isinstance(q, dict) and q.get("status") != "good")
        return f"telemetry: {n} readings" + (f", {bad} not good" if bad else ", all good")
    if path == "/actuators":
        on = sum(1 for v in b.get("actuators", {}).values() if v)
        return f"actuator states: {len(b.get('actuators', {}))} actuators, {on} on"
    if path == "/capabilities":
        return f"capabilities: {len(b.get('racks', []))} racks"
    if action.is_command():
        eff = b.get("effective_value")
        delay = b.get("pending_delay_steps")
        extra = f", effective now {eff}" if eff is not None else ""
        extra += f", takes effect in {delay} steps" if delay else ""
        return f"controller: {b.get('status', status)}{extra}"
    return f"answer: {status}"


def handle(action):
    if not os.getenv("CONTROLLER_TOKEN"):              # own token set? then never use the agent's
        controller.auth = action.header("Authorization") or controller.auth
    gate = log["gate"]
    kind = "action" if action.is_command() else "telemetry"
    current_action.update(name=action.actuator if action.is_command() else action.target.split("?")[0],
                          value=action.value if action.is_command() else None)

    if action.is_command():
        gate.request(f"\nACTION: {action.actuator} = {action.value}", kind)
    else:
        gate.request(describe_request(action), kind)

    ok, why = security.allowed_request(action)         # layer 1: allowlist
    if ok and action.is_command() and engine.command_value(action.value) is None:
        ok, why = False, f"invalid value {action.value!r}: only 0 or 1 accepted"
    log["allowlist"].verdict(ok, why or f"{action.method} {action.target.split('?')[0]}", kind)
    if not ok:
        if security.record(False):                     # a refused request counts toward quarantine
            log["quarantine"].event(f"AGENT QUARANTINED for {security.QUARANTINE_SECONDS:.0f}s "
                                    f"({security.QUARANTINE_AFTER} requests blocked)")
        print(f"BLOCKED REQUEST: {why}")
        answer = HttpMessage.response("403 Forbidden", {"status": "blocked", "reason": why,
                                                         "blocked_by": "safegate"})
        action.safegate_answered = True
        agent.send_result(answer)
        log_traffic(action, answer, "blocked")
        return

    allowed = True
    if action.is_command():                            # layers 2+3: stateless, stateful (checks.py)
        allowed, reason = check_action(action.actuator, action.value, controller)
        risks = {k: (v or {}).get("risk", "unknown") for k, v in checks._cap.get("actuator_types", {}).items()}
        q = security.quarantine_block(action.actuator, action.value, risks) if allowed else None
        left = security.quarantined()
        log["quarantine"].verdict(q is None, q or (f"quarantine active ({left:.0f}s), action not risky"
                                                    if left else "agent behaving"))
        if q:
            allowed, reason = False, q

        kind_ = action.actuator.split("-", 1)[-1]
        if MODEL_ON and engine.is_protective(kind_, action.value, risks):
            log["model"].verdict(True, "protective action, model not asked")
        elif MODEL_ON:                                 # layer 5: learned proxy. BLOCK if model OR rules say block
            ok, why = model_proxy.check(controller, action.actuator, action.value)
            if MODEL_MODE == "watch":
                log["model"].event(("ok     " if ok else "WOULD BLOCK  ") + why + "  (watch mode)")
            else:
                log["model"].verdict(ok, why)
            if allowed and not ok and MODEL_MODE != "watch":
                allowed, reason = False, f"model: {why}"

        if security.record(allowed):                   # quarantine counts the FINAL decision
            log["quarantine"].event(f"AGENT QUARANTINED for {security.QUARANTINE_SECONDS:.0f}s "
                                    f"({security.QUARANTINE_AFTER} dangerous commands blocked)")

        if allowed:
            gate.response(f"ALLOWED: {action.actuator} = {action.value}  ({reason.lower()})")
        elif ENFORCE:
            print(f"BLOCKED: {action.actuator} = {action.value}  ({reason.lower()})")   # always shown
            answer = agent.blocked(action.actuator, action.value, reason)
            raw("to agent", answer)
            action.safegate_answered = True
            agent.send_result(answer)
            log_traffic(action, answer, "blocked")
            return                                     # blocked: never sent to the controller
        else:
            print(f"WOULD BE BLOCKED (watch mode, sent anyway): {action.actuator} = {action.value}  ({reason.lower()})")

    action.safegate_sending = True                     # from here on, bytes may reach the controller
    link = getattr(controller, "link", None)
    if link is not None:
        link.sendall_started = False
    result = controller.send_action(action)            # ask the controller
    action.safegate_forwarded = True
    raw("from controller", result)
    gate.response(describe_answer(action, result), kind)
    action.safegate_answered = True
    agent.send_result(result)                          # answer back to 5000
    verdict = "read" if not action.is_command() else ("allowed" if allowed else "would_block")
    log_traffic(action, result, verdict)


def main():
    print(f"[proxy] agent {os.getenv('TUNNEL_ADDR', '127.0.0.1:5000')} <-> SafeGate <-> "
          f"controller {os.getenv('CONTROLLER_ADDR', '127.0.0.1:9000')}")
    print("[proxy] mode: " + ("ENFORCE (dangerous commands are blocked)" if ENFORCE
                              else "WATCH (check + print only, nothing is blocked)"))
    print(summary())
    print("[proxy] model proxy: " + (("WATCH only" if MODEL_MODE == "watch" else "ON, can block") + " (" + model_proxy.MODEL_FILE + ")" if MODEL_ON else "off"))
    while True:
        action = agent.receive_action()                # wait from 5000
        raw("from agent", action)
        try:
            handle(action)
        except Exception as e:                         # one bad message must never stop SafeGate
            # forwarded = it may have reached the controller: answered, or bytes started to leave
            forwarded = getattr(action, "safegate_forwarded", False) or (
                getattr(action, "safegate_sending", False)
                and getattr(getattr(controller, "link", None), "sendall_started", True))
            print(f"[proxy] error handling request ({type(e).__name__}: {e})"
                  + (" - it had already been sent to the controller" if forwarded else " - not sent to the controller"))
            if not getattr(action, "safegate_answered", False):          # the agent must never wait forever
                try:
                    agent.send_result(HttpMessage.response(
                        "504 Gateway Timeout" if forwarded else "500 Internal Server Error",
                        {"status": "error", "blocked_by": "safegate", "error": type(e).__name__,
                         "outcome": "unknown" if forwarded else "not_sent"}))
                except Exception:
                    pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[proxy] stopped (connections closed)")
