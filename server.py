"""
SafeGate's two ports. Standard library HTTP servers, one thread per request.

Agent port (default 127.0.0.1:8080) - the only thing the agent can reach.
  * Looks like the controller API, but only the parts the agent contract
    lists. Everything else (reset, scenarios, ignite, guardrail log clearing,
    evaluation) is refused with 403.
  * The agent's token is checked here and replaced by the controller token,
    which only SafeGate holds.
  * POST /actuator/{name}/command goes through the Gate.

Status port (default 127.0.0.1:8081) - for people, read-only.
  * /             live page: decisions, racks, health
  * /api/decisions, /api/state, /api/health, /api/rules  (JSON)
  It cannot change anything, so it is harmless if the agent finds it.
"""

import hmac
import json
import re
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from plant import ControllerError
from rules import RULEBOOK
from status_page import STATUS_HTML

AGENT_GET_ALLOW = [re.compile(p) for p in (
    r"^/health$", r"^/capabilities$", r"^/sensors$", r"^/sensors/readings$",
    r"^/sensors/[A-Za-z0-9_-]+/history$", r"^/actuators$", r"^/actuator/[A-Za-z0-9_-]+$",
    r"^/simulation/events$", r"^/simulation/state$",
)]
COMMAND_RE = re.compile(r"^/actuator/([A-Za-z0-9_-]+)/command$")
MAX_BODY = 4096


class App:
    """Everything the two servers share."""

    def __init__(self, settings, gate, sentinel, model_status: str, capabilities: dict):
        self.settings, self.gate, self.sentinel = settings, gate, sentinel
        self.model_status = model_status
        self.capabilities = capabilities
        self.started = time.time()
        self.expected_token = settings.agent_token or settings.controller_token

    def health(self) -> dict:
        s = self.sentinel
        return {
            "uptime_s": int(time.time() - self.started),
            "controller_url": self.settings.controller_url,
            "controller_guardrails_enabled": self.capabilities.get("guardrails_enabled"),
            "model": self.model_status,
            "model_threshold": getattr(self.gate.model, "threshold", None),
            "sentinel": None if s is None else {
                "polls": s.polls,
                "last_ok_s_ago": None if s.last_ok is None else round(time.time() - s.last_ok, 1),
                "last_error": s.last_error,
            },
            "agent_token": "separate SafeGate token" if self.settings.agent_token else "controller token",
            "counts": dict(self.gate.log.counts),
        }


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload, content_type="application/json"):
    body = payload if isinstance(payload, bytes) else json.dumps(payload, default=str).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class AgentHandler(BaseHTTPRequestHandler):
    server_version = "SafeGate"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):   # the decision log is the log
        pass

    @property
    def app(self) -> App:
        return self.server.app

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        return hmac.compare_digest(header.encode(), f"Bearer {self.app.expected_token}".encode())

    def _refuse_path(self, path: str):
        self.app.gate.log.add({"source": "agent", "actuator": f"{self.command} {path}", "requested": None,
                               "decision": "blocked", "decided_by": "gatekeeper", "rule": "SG.path",
                               "reason": "endpoint not open to the agent", "ms": 0})
        _send_json(self, 403, {"error": "endpoint not open to the agent", "path": path, "blocked_by": "safegate"})

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path != "/health" and not self._authorized():
            return _send_json(self, 401, {"error": "Invalid token"})
        if not any(p.match(url.path) for p in AGENT_GET_ALLOW):
            return self._refuse_path(url.path)
        try:
            status, ctype, body = self.app.gate.controller.request("GET", url.path, url.query)
        except ControllerError as e:
            return _send_json(self, 502, {"error": str(e)})
        _send_json(self, status, body, ctype)

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        if not self._authorized():
            return _send_json(self, 401, {"error": "Invalid token"})
        match = COMMAND_RE.match(url.path)
        if not match:
            return self._refuse_path(url.path)
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return _send_json(self, 413, {"error": "body too large"})
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            payload = {}
        value = payload.get("value") if isinstance(payload, dict) else None
        status, body = self.app.gate.decide(match.group(1), value, source="agent")
        _send_json(self, status, body)

    def _not_allowed(self):
        self._refuse_path(urllib.parse.urlsplit(self.path).path)

    do_PUT = do_DELETE = do_PATCH = _not_allowed


class StatusHandler(BaseHTTPRequestHandler):
    server_version = "SafeGate-status"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        app: App = self.server.app
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        if url.path == "/":
            return _send_json(self, 200, STATUS_HTML.encode(), "text/html; charset=utf-8")
        if url.path == "/api/decisions":
            limit = min(1000, int((query.get("limit") or ["100"])[0] or 100))
            return _send_json(self, 200, app.gate.log.recent(limit))
        if url.path == "/api/state":
            return _send_json(self, 200, {"racks": app.gate.trend.latest})
        if url.path == "/api/health":
            return _send_json(self, 200, app.health())
        if url.path == "/api/rules":
            return _send_json(self, 200, [dict(zip(("id", "command", "checks", "source"), r)) for r in RULEBOOK])
        _send_json(self, 404, {"error": "not found"})


def make_servers(app: App) -> tuple[ThreadingHTTPServer, ThreadingHTTPServer]:
    s = app.settings
    agent = ThreadingHTTPServer((s.agent_host, s.agent_port), AgentHandler)
    status = ThreadingHTTPServer((s.status_host, s.status_port), StatusHandler)
    agent.daemon_threads = status.daemon_threads = True
    agent.app = status.app = app
    return agent, status
