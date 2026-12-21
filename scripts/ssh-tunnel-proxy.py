#!/usr/bin/env python3
"""ProxyCommand helper: SSH over the Tailscale tunnel proxy (port 3130).

Usage: ssh -o ProxyCommand="~/workspace/bin/ssh-tunnel-proxy.py %h %p" user@host
Reads the current proxy credentials from HTTPS_PROXY at runtime.
"""
import socket
import os
import base64
import sys
import select
from urllib.parse import urlparse


def main():
    host, port = sys.argv[1], int(sys.argv[2])
    base = os.environ["HTTPS_PROXY"].rsplit(":", 1)[0]
    u = urlparse(base + ":3130")
    s = socket.create_connection((u.hostname, u.port), timeout=30)
    auth = base64.b64encode(f"{u.username}:{u.password}".encode()).decode()
    s.sendall(
        f"CONNECT {host}:{port} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Proxy-Authorization: Basic {auth}\r\n"
        f"\r\n".encode()
    )
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(4096)
        if not chunk:
            sys.stderr.write("proxy closed connection during CONNECT\n")
            sys.exit(1)
        resp += chunk
    status = resp.split(b"\r\n")[0]
    if b" 200 " not in status:
        sys.stderr.write("CONNECT failed: " + status.decode(errors="replace") + "\n")
        sys.exit(1)

    stdin_fd = sys.stdin.fileno()
    os.set_blocking(stdin_fd, False)
    s.setblocking(False)
    out = sys.stdout.buffer
    buf = bytearray()
    stdin_open = True
    write_shutdown = False
    while True:
        rlist = [s]
        if stdin_open and len(buf) < (1 << 20):
            rlist.append(stdin_fd)
        wlist = [s] if buf else []
        r, w, _ = select.select(rlist, wlist, [], 300)
        if s in r:
            try:
                data = s.recv(65536)
            except BlockingIOError:
                data = b""
            if not data:
                break
            out.write(data)
            out.flush()
        if stdin_fd in r:
            try:
                data = os.read(stdin_fd, 65536)
            except BlockingIOError:
                data = b""
            if not data:
                stdin_open = False
            else:
                buf += data
        if s in w and buf:
            try:
                n = s.send(buf)
                del buf[:n]
            except BlockingIOError:
                pass
        if not stdin_open and not buf and not write_shutdown:
            try:
                s.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            write_shutdown = True


if __name__ == "__main__":
    main()
