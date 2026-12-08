#!/usr/bin/env bash
set -Eeuo pipefail

exec python3 -u - <<'PY'
import os
import re
import socket
import threading
import signal
import sys

PORT = 5000
PROXY_IP = os.environ.get("PROXY_IP", "")           # IP of the machine running SafeGate (required)
# Only these addresses may connect as the agent (default: this machine only).
AGENT_IPS = {a.strip() for a in os.environ.get("AGENT_IPS", "127.0.0.1,::1").split(",") if a.strip()}
if not PROXY_IP or PROXY_IP in AGENT_IPS:
    sys.exit("Set PROXY_IP to the SafeGate machine's IP (it must differ from AGENT_IPS).")
stop = threading.Event()
# Listen address. 0.0.0.0 = every network interface (needed when SafeGate runs on another
# machine). On a shared network, set TUNNEL_BIND to this machine's own IP on the right network.
BIND = os.environ.get("TUNNEL_BIND", "0.0.0.0")
DEBUG = os.environ.get("TUNNEL_DEBUG") == "1"     # 1 = print every line (credentials still hidden)


# any header whose NAME looks like a credential: Authorization, Cookie, X-Auth-Token, X-Api-Key, ...
SECRET_HEADER = re.compile(r"^\s*([A-Za-z0-9-]*(?:auth|token|secret|key|cookie|session|password|credential)[A-Za-z0-9-]*)\s*:", re.I)
SECRET_VALUE = re.compile(r"(?i)\b(bearer|basic)\s+[^\s\"',;]+"
                          r'|("(?:[^"\\]|\\.)*?(?:token|secret|password|passwd|api_?key|auth|credential|session)(?:[^"\\]|\\.)*"\s*:\s*)"(?:[^"\\]|\\.)*"', re.I)
START_LINE = re.compile(r"(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) /\S* HTTP/1\.[01]$|^HTTP/1\.[01] \d{3}\b")
QUERY_VALUE = re.compile(r"([?&][^=&#\s]*=)[^&#\s]*")        # ?key=VALUE&key2=VALUE in any URL
FORM_LINE = re.compile(r"^[^=&\s]+=[^&\s]*(?:&[^=&\s]+=[^&\s]*)*$")   # a form-encoded body line
KEY_AT_END = re.compile(r'"[^"]*(?:token|secret|password|passwd|api_?key|auth|credential|session)[^"]*"\s*:\s*$', re.I)
MAX_PENDING = 1 << 16          # a "line" longer than this is dropped, never printed


def redact(line):
    """One complete line with every credential replaced by <hidden>."""
    m = SECRET_HEADER.match(line)
    if m:
        return f"{m.group(1)}: <hidden>"
    if FORM_LINE.match(line):                       # key=value&key=value body: hide every value
        line = QUERY_VALUE.sub(r"\1<hidden>", "&" + line)[1:]
    line = QUERY_VALUE.sub(r"\1<hidden>", line)    # every query value, whatever its key is called
    return SECRET_VALUE.sub(lambda v: f"{v.group(1)} <hidden>" if v.group(1) else f'{v.group(2)}"<hidden>"', line)


class LineLog:
    """Turns relayed bytes into printable lines for ONE direction of ONE connection.

    TCP can cut a header anywhere, even inside a token, so only COMPLETE lines are ever
    looked at: the unfinished end of a chunk waits for the next one. Each complete line is
    redacted. Default mode prints only HTTP request/status lines; TUNNEL_DEBUG=1 prints all."""

    def __init__(self):
        self.pending = ""
        self.hide_next = False       # the previous line ended with a credential key: hide this value

    def feed(self, data):
        self.pending += data.decode("utf-8", errors="replace")
        *lines, self.pending = re.split(r"\r?\n", self.pending)
        if len(self.pending) > MAX_PENDING:
            self.pending = ""
        out = []
        for line in lines:
            if self.hide_next and line.strip():
                line = re.sub(r'^(\s*)"(?:[^"\\]|\\.)*"', r'\1"<hidden>"', line)
                self.hide_next = False
            if KEY_AT_END.search(line):
                self.hide_next = True
            line = redact(line)
            if DEBUG:
                out.append(line)
            else:
                m = START_LINE.search(line)
                if m:
                    out.append(m.group(0))
        return out

def shutdown_handler(sig, frame):
    print("\n[!] Shutting down proxy...")
    stop.set()

signal.signal(signal.SIGINT, shutdown_handler)
signal.signal(signal.SIGTERM, shutdown_handler)

def relay(src, dst, label, disconnected):
    lines = LineLog()
    try:
        while not stop.is_set():
            data = src.recv(65536)
            if not data:
                break

            shown = lines.feed(data)
            if shown:
                print(f"\n========== {label} ==========")
                print("\n".join(shown))
                sys.stdout.flush()

            dst.sendall(data)

    except OSError:
        pass
    finally:
        disconnected.set()

def label_of(addr):
    if addr[0] == PROXY_IP:
        return "SafeGate"
    return "localhost" if addr[0] == "127.0.0.1" else addr[0]

server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind((BIND, PORT))
server.listen(5)
server.settimeout(1)

print(f"Listening on {BIND}:{PORT}  (SafeGate proxy expected from {PROXY_IP})")

try:
    while not stop.is_set():
        proxy_c = None      # the SafeGate proxy
        agent_c = None      # the agent (or curl)

        try:
            print("\nWaiting for connections...")

            # pair by ROLE: always one agent + one SafeGate proxy, never two agents
            while (proxy_c is None or agent_c is None) and not stop.is_set():
                try:
                    conn, addr = server.accept()
                    conn.settimeout(None)
                except socket.timeout:
                    continue

                if addr[0] not in AGENT_IPS and addr[0] != PROXY_IP:
                    print(f"[-] refused connection from {addr[0]}: not SafeGate, not an allowed agent")
                    conn.close()
                    continue
                if addr[0] == PROXY_IP:
                    if proxy_c:                       # newer proxy connection replaces the old one
                        proxy_c[0].close()
                    proxy_c = (conn, addr)
                else:
                    if agent_c:                       # newer agent connection replaces the old one
                        agent_c[0].close()
                    agent_c = (conn, addr)
                print(f"[+] {label_of(addr)} connected")

            if proxy_c is None or agent_c is None:
                break

            connections = [agent_c, proxy_c]
            (first, addr1), (second, addr2) = connections

            disconnected = threading.Event()

            t1 = threading.Thread(
                target=relay,
                args=(first, second, label_of(addr1), disconnected)
            )
            t2 = threading.Thread(
                target=relay,
                args=(second, first, label_of(addr2), disconnected)
            )

            t1.start()
            t2.start()

            disconnected.wait()

            print("\n[!] Connection dropped")

            for conn, addr in connections:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()

            t1.join()
            t2.join()

            print("[+] Ready for new connections")

        except KeyboardInterrupt:
            break

finally:
    server.close()
    print("[+] Proxy terminated")
PY
