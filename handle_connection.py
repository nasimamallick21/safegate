"""
handle_connection.py - all the TCP work, multithreaded.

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
        threading.Thread(target=self._run, name=f"link-{name}", daemon=True).start()

    def _run(self):
        while True:
            try:
                s = socket.create_connection((self.host, self.port), timeout=10)
                s.settimeout(None)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                self.sock = s
                self.connected.set()
                print(f"[{self.name}] connected to {self.addr}")
                f = s.makefile("rb")
                while True:
                    msg = HttpMessage.read_from(f)
                    if msg is None:
                        raise ConnectionError("closed by other side")
                    self.inbox.put(msg)
                    if msg.header("Connection").lower() == "close":
                        raise ConnectionError("other side asked to close")
            except (OSError, ConnectionError, ValueError) as e:
                planned = "asked to close" in str(e)
                self.connected.clear()
                try:
                    if self.sock:
                        self.sock.close()
                except OSError:
                    pass
                if planned:
                    continue                     # normal close after an answer: reconnect at once
                print(f"[{self.name}] connection lost ({e}), reconnecting in 1 s")
                time.sleep(1)

    def send(self, msg: HttpMessage, wait_s: float = 10):
        if not self.connected.wait(wait_s):
            raise ConnectionError(f"{self.name} not connected")
        with self.send_lock:
            self.sock.sendall(msg.to_bytes())

    def receive(self, timeout: float | None = None) -> HttpMessage:
        return self.inbox.get(timeout=timeout)

    def request(self, msg: HttpMessage, timeout: float = 10) -> HttpMessage:
        """Send a request and wait for its response (one at a time)."""
        while not self.inbox.empty():           # drop stale replies
            self.inbox.get_nowait()
        msg.headers.setdefault("Connection", "keep-alive")
        msg.headers["Host"] = self.addr
        for attempt in (1, 2):
            try:
                self.send(msg)
                return self.receive(timeout)
            except (ConnectionError, OSError, queue.Empty):
                if attempt == 2:
                    raise ConnectionError(f"{self.name} not answering")
                time.sleep(1)
