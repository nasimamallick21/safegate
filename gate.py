"""
SafeGate decision pipeline. Every actuator command, from the agent or from
SafeGate's own sentinel, goes through Gate.decide():

    1. validate      name, rack and value                     -> deny on error
    2. read plant    fresh readings + actuators (2 requests)  -> fail closed
    3. rules         GR (controller guardrails) + SG rules    -> allow / deny / review
    4. council       only for "review": LLM reviewers veto    -> block / allow
    5. re-check      fresh read, rules again, right before sending
                     (the plant moved while the council thought)
    6. forward       POST to the controller with SafeGate's token
    7. log           one JSON line per decision, also shown on the status port

A blocked command never reaches the controller. The agent gets HTTP 200 with
{"status": "blocked", ...}, the refusal format of the agent contract.
"""

import json
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from council import build_context
from plant import POSITIONS, ControllerError
from rules import ALLOW, DENY, EMPTY_SAMPLES, REVIEW, Verdict, evaluate, parse_command

FLAP_LIMIT = 4          # value changes of one actuator ...
FLAP_WINDOW_S = 60.0    # ... within this many seconds, from the agent
RECHECK_AFTER_S = 0.5   # re-read the plant if the decision took longer than this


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
    def __init__(self, controller, racks: list, council, log: DecisionLog, trend: Trend | None = None):
        self.controller = controller
        self.racks = racks
        self.council = council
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

        verdict = evaluate(cmd, snap, self.controller.history)
        entry["checks"] = verdict.checks
        if verdict.decision == DENY:
            return self._block(entry, verdict, "rules", t0)

        decided_by = "rules"
        if verdict.decision == REVIEW:
            if self.council is None:
                decided_by = "rules-only"
                entry["council"] = {"decision": "skipped", "reason": "council off: rules-only mode"}
            else:
                context = self._context(cmd, verdict, snap)
                result = self.council.review(verdict, context, snap.known_names())
                entry["council"] = result.as_dict()
                if result.decision == "block":
                    return self._block(entry, Verdict(DENY, verdict.rule, result.reason), "council", t0)
                decided_by = "council"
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

    def _context(self, cmd, verdict, snap) -> str:
        racks = [cmd.rack] + snap.neighbours(cmd.rack)
        history = {}
        for rid in racks:
            for pos in POSITIONS:
                name = f"rack{rid}-{pos}-proximity"
                try:
                    history[name] = self.controller.history(name, EMPTY_SAMPLES)
                except ControllerError:
                    history[name] = []
        return build_context(cmd, verdict, snap, history, self.log.for_racks(racks), self.trend.series(racks))
