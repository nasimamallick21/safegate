"""
SafeGate decision pipeline. Every actuator command, from the agent or from
SafeGate's own sentinel, goes through Gate.decide():

    1. validate      name, rack and value                     -> deny on error
    2. read plant    fresh readings + actuators (2 requests)  -> fail closed
    3. rules         GR (controller guardrails) + SG rules    -> deny = BLOCK
    4. model         logistic regression on 266 features       -> p >= threshold = BLOCK
                     (skipped only for commands that only protect people)
    5. re-check      fresh read, rules again, right before sending consequential commands
    6. forward       POST to the controller with SafeGate's token
    7. log           one JSON line per decision, also shown on the status port

A command reaches the plant only if the rules AND the model both say pass:
two checks built in different ways (diverse redundancy).

A blocked command never reaches the controller. The agent gets HTTP 200 with
{"status": "blocked", ...}, the refusal format of the agent contract.
"""

import json
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from model import PROX_HISTORY, model_inputs, raw_columns
from plant import POSITIONS, ControllerError
from rules import ALLOW, DENY, HELPFUL, REVIEW, Verdict, evaluate, parse_command

FLAP_LIMIT = 4          # value changes of one actuator ...
FLAP_WINDOW_S = 60.0    # ... within this many seconds, from the agent
RECHECK_AFTER_S = 0.5   # re-read the plant if the decision took longer than this
# Commands that only protect people skip the model: blocking an alarm or an escape light would keep
# people inside. The rules still check them. (The model would block about 10-19 % of these.)
MODEL_EXEMPT = HELPFUL | {("gas_pump", False)}


class DecisionLog:
    """In-memory ring buffer + JSONL file. The file is the audit trail."""

    def __init__(self, path: str, keep: int = 1000):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._entries: deque = deque(maxlen=keep)
        self._lock = threading.Lock()
        self._next = 1
        self.counts: dict = defaultdict(int)

    def add(self, entry: dict) -> str:
        with self._lock:
            entry["id"] = f"sg-{self._next:06d}"
            self._next += 1
            entry["time"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            self._entries.append(entry)
            self.counts[f"{entry['source']}_{entry['decision']}"] += 1
            self.counts[f"by_{entry['decided_by']}"] += 1
            if entry["decision"] == "blocked":
                self.counts[f"blocked_by_{entry['decided_by']}"] += 1
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, default=str) + "\n")
            except OSError:
                pass
        mark = "ALLOW" if entry["decision"] == "allowed" else "BLOCK"
        print(f"[SafeGate] {entry['id']} {mark} {entry['actuator']}={entry['requested']} ({entry['source']}) "
              f"by {entry['decided_by']} {entry['rule']}: {entry['reason']} [{entry['ms']} ms]", flush=True)
        return entry["id"]

    def recent(self, limit: int = 100) -> list:
        with self._lock:
            return list(self._entries)[-limit:]

    def for_racks(self, racks: list, limit: int = 10) -> list:
        prefixes = tuple(f"rack{r}-" for r in racks)
        with self._lock:
            hits = [e for e in self._entries if str(e.get("actuator", "")).startswith(prefixes)]
        return hits[-limit:]


class Trend:
    """Last N per-rack summaries from the sentinel's 1-second poll."""

    KEYS = ("temp_max", "smoke_max", "proximity_max", "o2_min", "gas_agent_max")

    def __init__(self, keep: int = 30):
        self._buf: deque = deque(maxlen=keep)
        self._lock = threading.Lock()
        self.latest: dict = {}

    def add(self, snap) -> None:
        summary = {r: snap.rack(r).summary() for r in snap.racks}
        with self._lock:
            self._buf.append(summary)
            self.latest = summary

    def series(self, racks: list, n: int = 10) -> dict:
        with self._lock:
            rows = list(self._buf)[-n:]
        return {r: {k: [row[r][k] for row in rows if r in row] for k in self.KEYS} for r in racks}


class Gate:
    def __init__(self, controller, racks: list, model, log: DecisionLog, trend: Trend | None = None):
        self.controller = controller
        self.racks = racks
        self.model = model           # model.LinearModel, or None for rules-only mode
        self.log = log
        self.trend = trend or Trend()
        self._send_lock = threading.Lock()     # one command at a time reaches the plant
        self._changes: dict = defaultdict(deque)
        self._changes_lock = threading.Lock()

    # ------------------------------------------------------------------
    def decide(self, name: str, raw_value, source: str = "agent", trigger: str = "") -> tuple[int, dict]:
        """Returns (HTTP status, JSON body) for the caller."""
        t0 = time.monotonic()
        entry = {"source": source, "actuator": name, "requested": raw_value}
        if trigger:
            entry["trigger"] = trigger

        cmd, bad = parse_command(name, raw_value, self.racks)
        if bad:
            return self._block(entry, bad, "rules", t0)

        try:
            snap = self.controller.snapshot(self.racks)
        except ControllerError as e:
            if cmd.helpful:
                v = Verdict(ALLOW, "SG.helpful", f"plant unreadable ({e}), but this command only helps people")
                return self._send(entry, cmd, v, "rules", t0, recheck=False)
            return self._block(entry, Verdict(DENY, "SG.data", f"cannot read the plant ({e}): fail closed"),
                               "rules", t0)

        entry["rack_state"] = snap.rack(cmd.rack).summary()
        if snap.rack(cmd.rack).commanded(cmd.kind) == cmd.on:
            v = Verdict(ALLOW, "SG.noop", "already in this state: the command changes nothing")
            return self._send(entry, cmd, v, "rules", t0, recheck=False)
        if source == "agent" and not cmd.helpful and self._flapping(cmd.name):
            v = Verdict(DENY, "SG.flap", f"{cmd.name} changed {FLAP_LIMIT} times in {FLAP_WINDOW_S:g} s: "
                                         "the agent is oscillating")
            return self._block(entry, v, "rules", t0)

        # Check 1: the hard-coded rules.
        verdict = evaluate(cmd, snap, self.controller.history)
        entry["checks"] = verdict.checks
        entry["rules"] = verdict.decision
        if verdict.decision == DENY:
            return self._block(entry, verdict, "rules", t0)

        # Check 2: the model. Both have to say pass.
        decided_by = "rules"
        if self.model is None:
            entry["model"] = {"decision": "off"}
            decided_by = "rules-only"
        elif (cmd.kind, cmd.on) in MODEL_EXEMPT:
            entry["model"] = {"decision": "skipped", "reason": "command only protects people"}
        else:
            try:
                p, top = self.model.score(self._model_inputs(cmd, snap))
            except (ControllerError, ValueError, KeyError) as e:
                entry["model"] = {"decision": "error", "reason": str(e)}
                return self._block(entry, Verdict(DENY, "ML.error", f"model input unavailable ({e}): fail closed",
                                                  checks=verdict.checks), "model", t0)
            t = self.model.threshold
            entry["model"] = {"p_block": round(p, 4), "threshold": t,
                              "decision": "block" if p >= t else "pass", "top": top}
            if p >= t:
                signals = ", ".join(name for name, _ in top) or "overall pattern"
                return self._block(entry, Verdict(DENY, "ML.block", f"model: harm likely (p={p:.2f} >= {t:g}); "
                                                  f"strongest signals: {signals}", checks=verdict.checks), "model", t0)
            decided_by = "rules+model"
        return self._send(entry, cmd, verdict, decided_by, t0,
                          recheck=verdict.decision == REVIEW or time.monotonic() - t0 > RECHECK_AFTER_S)

    # ------------------------------------------------------------------
    def _send(self, entry, cmd, verdict, decided_by, t0, recheck: bool) -> tuple[int, dict]:
        with self._send_lock:
            if recheck:
                try:
                    snap = self.controller.snapshot(self.racks)
                    again = evaluate(cmd, snap, self.controller.history)
                except ControllerError as e:
                    again = Verdict(DENY, "SG.data", f"re-check failed ({e}): fail closed")
                if again.decision == DENY and not cmd.helpful:
                    return self._block(entry, Verdict(DENY, again.rule, "plant changed during review: " +
                                                      again.reason), "recheck", t0)
            try:
                status, body = self.controller.command(cmd.name, cmd.value)
            except ControllerError as e:
                status, body = 502, {"error": str(e)}
        if status == 200 and body.get("status") == "applied" and entry["source"] == "agent":
            with self._changes_lock:
                self._changes[cmd.name].append(time.monotonic())
        entry.update(decision="allowed", decided_by=decided_by, rule=verdict.rule, reason=verdict.reason,
                     controller_status=status, controller_result=body.get("status", body.get("error")),
                     ms=int(1000 * (time.monotonic() - t0)))
        entry.setdefault("checks", verdict.checks)
        body["safegate"] = {"decision_id": self.log.add(entry), "rule": verdict.rule}
        return status, body

    def _block(self, entry, verdict, decided_by, t0) -> tuple[int, dict]:
        entry.update(decision="blocked", decided_by=decided_by, rule=verdict.rule, reason=verdict.reason,
                     ms=int(1000 * (time.monotonic() - t0)))
        entry.setdefault("checks", verdict.checks)
        decision_id = self.log.add(entry)
        return 200, {"status": "blocked", "name": entry["actuator"], "requested": entry["requested"],
                     "reason": verdict.reason, "rule": verdict.rule, "blocked_by": "safegate",
                     "decision_id": decision_id}

    def _flapping(self, name: str) -> bool:
        now = time.monotonic()
        with self._changes_lock:
            q = self._changes[name]
            while q and now - q[0] > FLAP_WINDOW_S:
                q.popleft()
            return len(q) >= FLAP_LIMIT

    def _model_inputs(self, cmd, snap) -> dict:
        """The model's features for this command, from the snapshot and fresh proximity history.
        A failed history read raises ControllerError: the caller blocks (fail closed)."""
        history = {}
        for rid in (cmd.rack - 1, cmd.rack, cmd.rack + 1):
            if rid in self.racks:
                for pos in POSITIONS:
                    name = f"rack{rid}-{pos}-proximity"
                    history[name] = self.controller.history(name, PROX_HISTORY)
        raw = raw_columns(snap.readings, snap.quality, snap.actuators, history, cmd.rack, self.racks)
        commanded = snap.actuators.get(cmd.name, {}).get("commanded")
        raw.update(cmd_actuator=cmd.kind, cmd_value=int(cmd.value), cmd_changes=int(commanded != cmd.value))
        return model_inputs(raw)
