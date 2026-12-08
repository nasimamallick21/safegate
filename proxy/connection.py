"""
connection.py - all the TCP work, multithreaded.

Use from proxy.py:
    from connection import agent, controller

    action = agent.receive_action()            # next agent request from :5000 (waits)
    agent.send_result(answer)                  # answer back to the agent on :5000

    controller.send_action(action)             # forward the agent's request to :9000, returns answer
    controller.send_command(name, value)       # switch an actuator on :9000
    controller.rec_telemetry(rack_id=3)        # current readings + quality
    controller.send_telemetry(action)          # forward an agent's telemetry read, returns answer
    controller.ask_history(sensor, limit=5)    # recent samples of one sensor
    controller.capabilities() / controller.actuators()

Details below.

Each Link keeps ONE outgoing TCP connection open to an address (e.g. the :5000
tunnel or the :9000 controller). A background thread per Link:
  - connects, and reconnects whenever the connection drops
  - reads complete HTTP messages from the connection into an inbox queue
send() writes a complete HTTP message. No port is ever opened (no listening).

The rest of the program (proxy.py) just uses:
    link.receive()            -> next HttpMessage (blocks)
    link.send(msg)            -> write an HttpMessage
    link.request(msg)         -> send + wait for the reply (request/response)
"""

import json
import queue
import socket
import threading
import time


class HttpMessage:
    """One HTTP message (request or response): start line, headers, body."""

    def __init__(self, start_line: str, headers: dict | None = None, body: bytes = b""):
        self.start_line = start_line
        self.headers = dict(headers or {})
        self.body = body

    # ---------- building ----------
    @classmethod
    def request(cls, method, target, headers=None, body: bytes = b""):
        return cls(f"{method} {target} HTTP/1.1", headers, body)

    @classmethod
    def response(cls, status: str, obj: dict):
        body = json.dumps(obj).encode()
        return cls(f"HTTP/1.1 {status}", {"Content-Type": "application/json"}, body)

    # ---------- reading parts ----------
    @property
    def method(self):
        return self.start_line.split(" ")[0]

    @property
    def target(self):
        return self.start_line.split(" ")[1]

    @property
    def status(self) -> int:
        return int(self.start_line.split(" ")[1])

    def header(self, name, default=""):
        for k, v in self.headers.items():
            if k.lower() == name.lower():
                return v
        return default

    def json(self):
        return json.loads(self.body or b"{}")

    # ---------- agent command helpers ----------
    def is_command(self) -> bool:
        """True for POST /actuator/<name>/command (the only thing SafeGate checks)."""
        p = self.target.split("?")[0].strip("/").split("/")
        return self.method == "POST" and len(p) == 3 and p[0] == "actuator" and p[2] == "command"

    @property
    def actuator(self) -> str:
        return self.target.split("?")[0].strip("/").split("/")[1]

    @property
    def value(self):
        try:
            return self.json().get("value")
        except ValueError:
            return None

    # ---------- wire format ----------
    def to_bytes(self) -> bytes:
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("content-length", "transfer-encoding")}
        headers["Content-Length"] = str(len(self.body))
        head = self.start_line + "\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        return head.encode("iso-8859-1") + self.body

    def __str__(self):
        text = self.to_bytes().decode("utf-8", errors="replace")
        return text if len(text) < 1500 else text[:1500] + f"\n... ({len(self.body)} body bytes)"

    @classmethod
    def read_from(cls, f):
        """Read one complete message from a socket file. Returns None if the connection closed."""
        line = f.readline()
        while line in (b"\r\n", b"\n"):          # skip stray blank lines between messages
            line = f.readline()
        if not line:
            return None
        start = line.decode("iso-8859-1").rstrip("\r\n")
        headers = {}
        while True:
            h = f.readline()
            if not h:
                return None
            if h in (b"\r\n", b"\n"):
                break
            k, _, v = h.decode("iso-8859-1").partition(":")
            headers[k.strip()] = v.strip()
        msg = cls(start, headers)
        if msg.header("Transfer-Encoding").lower() == "chunked":
            body = b""
            while True:
                size = int(f.readline().split(b";")[0].strip(), 16)
                chunk = f.read(size)
                f.readline()                     # CRLF after each chunk
                if size == 0:
                    break
                body += chunk
            msg.body = body
        else:
            msg.body = f.read(int(msg.header("Content-Length", "0") or 0))
        return msg


class Link:
    """One kept-open outgoing TCP connection, with a reader thread and auto-reconnect."""

    def __init__(self, addr: str, name: str):
        host, port = addr.rsplit(":", 1)
        self.addr, self.host, self.port, self.name = addr, host, int(port), name
        self.inbox: "queue.Queue[HttpMessage]" = queue.Queue()
        self.sock = None
        self.connected = threading.Event()
        self.send_lock = threading.Lock()
        self.gen = 0                      # increases with every new connection
        self.request_gen = -1             # connection the last request came in on
        self.half_closed = False          # other side stopped sending, but still reads our reply
        self.awaiting_reply = False
        self.reply_done = threading.Event()
        threading.Thread(target=self._run, name=f"link-{name}", daemon=True).start()

    def _run(self):
        while True:
            try:
                s = socket.create_connection((self.host, self.port), timeout=10)
                s.settimeout(None)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                self.sock = s
                self.gen += 1
                self.connected.set()
                if not getattr(self, "quiet", False):
                    print(f"[{self.name}] connected to {self.addr}")
                self.last_msg = None
                self.quiet = False
                f = s.makefile("rb")
                while True:
                    msg = HttpMessage.read_from(f)
                    if msg is None:
                        # other side stopped sending: give us up to 15 s to send our pending reply
                        if self.awaiting_reply:
                            self.half_closed = True
                            self.reply_done.wait(8)
                        raise ConnectionError("closed by other side")
                    if msg.start_line.split(" ")[0] in ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
                        self.awaiting_reply = True          # a request came in: we owe an answer
                        self.request_gen = self.gen         # ...on THIS connection only
                        self.reply_done.clear()
                    self.inbox.put(msg)
                    if msg.header("Connection").lower() == "close":
                        raise ConnectionError("other side asked to close")
            except (OSError, ConnectionError, ValueError) as e:
                planned = "asked to close" in str(e) or "closed by other side" in str(e)
                self.connected.clear()
                self.half_closed = False
                self.awaiting_reply = False
                try:
                    if self.sock:
                        self.sock.close()
                except OSError:
                    pass
                if planned:
                    self.quiet = True            # normal reconnect: don't print it
                    time.sleep(0.05)             # normal close (e.g. tunnel ends a pair): reconnect at once
                    continue
                msg = f"[{self.name}] connection lost ({e}), retrying every second"
                if msg != getattr(self, "last_msg", None):   # print each problem once, not every second
                    print(msg)
                    self.last_msg = msg
                time.sleep(1)

    def send(self, msg: HttpMessage, wait_s: float = 10, reply: bool = False):
        if reply and self.request_gen != self.gen:
            # the request came in on an older connection: sending the answer now would
            # pair it with a DIFFERENT request on the new connection -> drop it instead
            raise ConnectionError("answer belongs to a closed connection - dropped (never mix up answers)")
        if not (self.half_closed or self.connected.wait(wait_s)):
            raise ConnectionError(f"{self.name} not connected")
        try:
            with self.send_lock:
                self.sendall_started = True       # from here on, bytes may have left this machine
                self.sock.sendall(msg.to_bytes())
        finally:
            self.awaiting_reply = False
            self.reply_done.set()             # success or not: the reader may move on now

    def receive(self, timeout: float | None = None) -> HttpMessage:
        # wait in short steps so Ctrl + C works immediately (also on Windows)
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            step = 0.5 if end is None else min(0.5, end - time.monotonic())
            if step <= 0:
                raise queue.Empty
            try:
                return self.inbox.get(timeout=step)
            except queue.Empty:
                continue

    def request(self, msg: HttpMessage, timeout: float = 10) -> HttpMessage:
        """Send a request and wait for its response (one at a time)."""
        while not self.inbox.empty():           # drop stale replies
            self.inbox.get_nowait()
        msg.headers.setdefault("Connection", "keep-alive")
        msg.headers["Host"] = self.addr
        # Retry only if it is safe: a read (GET), or a request that never left this machine.
        # A command that was sent but got no answer may already have been carried out;
        # sending it again could repeat a physical action, so it fails instead.
        safe_to_repeat = msg.method == "GET"
        for attempt in (1, 2):
            self.sendall_started = False
            sent = False
            try:
                self.send(msg)
                sent = True
                return self.receive(timeout)
            except (ConnectionError, OSError, queue.Empty):
                sent = sent or getattr(self, "sendall_started", False)   # partial send counts as sent
                if attempt == 2 or (sent and not safe_to_repeat):
                    raise ConnectionError(f"{self.name} not answering"
                                          + ("" if safe_to_repeat or not sent else
                                             " (command was sent, not repeated: outcome unknown)"))
                time.sleep(1)


# =====================================================================
#  The two objects proxy.py uses
# =====================================================================
import os
from urllib.parse import urlencode

AGENT_ADDR = os.getenv("TUNNEL_ADDR", "127.0.0.1:5000")         # HTTP tunnel (agent side)
CONTROLLER_ADDR = os.getenv("CONTROLLER_ADDR", "127.0.0.1:9000") # reverse proxy (controller side)


class Agent:
    """The agent side (:5000)."""

    def __init__(self, addr):
        self.addr, self._link = addr, None

    @property
    def link(self):
        """Connect to :5000 only when the agent side is actually used."""
        if self._link is None:
            self._link = Link(self.addr, "agent 5000")
        return self._link

    def receive_action(self, timeout=None) -> HttpMessage:
        """Wait for the next request the agent sends (read or command)."""
        return self.link.receive(timeout)

    agent_receive = receive_action               # same thing, other name

    def send_result(self, msg: HttpMessage):
        """Send our answer back to the agent. Never crashes the proxy."""
        try:
            self.link.send(msg, reply=True)
        except (ConnectionError, OSError) as e:
            print(f"[agent 5000] answer NOT sent: {e}")

    def blocked(self, name, value, reason) -> HttpMessage:
        """Build the standard 'blocked' answer for the agent."""
        return HttpMessage.response("200 OK", {"status": "blocked", "name": name, "requested": value,
                                               "reason": reason, "blocked_by": "safegate"})


class Controller:
    """The controller side (:9000). Also works as the 'plant' the SafeGate rules read from."""

    def __init__(self, addr):
        self.link = Link(addr, "controller 9000")
        self.auth = ("Bearer " + os.environ["CONTROLLER_TOKEN"]) if os.getenv("CONTROLLER_TOKEN") else ""

    # ----- forward the agent's own requests -----
    def send_action(self, action: HttpMessage) -> HttpMessage:
        """Forward an agent request unchanged and return the controller's answer."""
        if action.header("Authorization"):
            self.auth = action.header("Authorization")   # remember the token for our own reads
        try:
            return self.link.request(action)
        except ConnectionError as e:
            if "outcome unknown" in str(e):          # sent, but no answer: it may have happened
                return HttpMessage.response("504 Gateway Timeout", {
                    "error": "outcome unknown: the command was sent but the controller did not answer",
                    "advice": "read the actuator state before sending it again",
                    "outcome": "unknown"})
            return HttpMessage.response("502 Bad Gateway", {"error": "controller unreachable - nothing sent",
                                                            "outcome": "not_sent"})

    send_telemetry = send_action                 # forwarding a telemetry read is the same

    # ----- our own requests -----
    def get(self, path: str, **params):
        target = "/" + path.lstrip("/") + (f"?{urlencode(params)}" if params else "")
        resp = self.link.request(HttpMessage.request("GET", target, {"Authorization": self.auth}))
        if resp.status != 200:
            raise RuntimeError(f"controller answered {resp.start_line}")
        return resp.json()

    def rec_telemetry(self, rack_id=None) -> dict:
        """Current readings + quality, e.g. {'readings': {...}, 'quality': {...}}."""
        return self.get("sensors/readings", **({"rack_id": rack_id} if rack_id is not None else {}))

    def ask_history(self, sensor: str, limit: int = 5) -> list:
        return self.get(f"sensors/{sensor}/history", limit=limit)["samples"]

    history = ask_history                        # name the SafeGate rules use

    def send_command(self, name: str, value: int) -> HttpMessage:
        body = json.dumps({"value": value}).encode()
        return self.link.request(HttpMessage.request("POST", f"/actuator/{name}/command",
                                 {"Authorization": self.auth, "Content-Type": "application/json"}, body))

    def capabilities(self):
        return self.get("capabilities")

    def actuators(self):
        return self.get("actuators")["details"]


agent = Agent(AGENT_ADDR)
controller = Controller(CONTROLLER_ADDR)
