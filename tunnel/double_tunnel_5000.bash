#!/usr/bin/env bash
set -Eeuo pipefail

exec python3 -u - <<'PY'
import os
import socket
import threading
import signal
import sys

PORT = 5000
PROXY_IP = os.environ.get("PROXY_IP", "127.0.0.1")   # IP of the machine running SafeGate (set PROXY_IP)
stop = threading.Event()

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
            print(data.decode("utf-8", errors="replace"), end="")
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
server.bind(("0.0.0.0", PORT))
server.listen(5)
server.settimeout(1)

print(f"Listening on 0.0.0.0:{PORT}  (SafeGate proxy expected from {PROXY_IP})")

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
