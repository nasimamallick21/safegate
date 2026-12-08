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
DEBUG = os.environ.get("TUNNEL_DEBUG") == "1"     # 1 = print full traffic (tokens still hidden)


def show(data):
    """What to print for relayed bytes: never credentials; the full text only in debug mode."""
    text = data.decode("utf-8", errors="replace")
    text = re.sub(r"(?im)^(authorization|cookie|x-api-key|proxy-authorization):[^\r\n]*$", r"\1: <hidden>", text)
    text = re.sub(r'(?i)("(?:token|api_key|password)"\s*:\s*)"[^"]*"', r'\1"<hidden>"', text)
    if DEBUG:
        return text
    first = text.split("\r\n", 1)[0].split("\n", 1)[0]
    return f"{first[:120]}  ({len(data)} bytes)\n"

def shutdown_handler(sig, frame):
    print("\n[!] Shutting down proxy...")
    stop.set()

signal.signal(signal.SIGINT, shutdown_handler)
signal.signal(signal.SIGTERM, shutdown_handler)

def relay(src, dst, label, disconnected):
    try:
        while not stop.is_set():
            data = src.recv(65536)
            if not data:
                break

            print(f"\n========== {label} ==========")
            print(show(data), end="")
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
