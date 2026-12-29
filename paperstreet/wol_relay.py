#!/usr/bin/env python3
"""Minimal host-network Wake-on-LAN HTTP relay for Docker bridge containers.

Docker bridge networks (paperstreet-net) drop L2 UDP broadcasts before they reach the LAN.
This tiny stdlib-only sidecar runs with `network_mode: host`, binds strictly to
the Docker bridge gateway (e.g. 172.18.0.1:8097), and emits real magic packets
onto the physical LAN when containers POST /wake {"mac": "aa:bb:cc:dd:ee:ff"}.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import socket

BIND_HOST = os.environ.get("WOL_RELAY_BIND", "172.18.0.1").strip()
BIND_PORT = int(os.environ.get("WOL_RELAY_PORT", "8197"))
BROADCAST_IPS = tuple(
    ip.strip()
    for ip in os.environ.get("WOL_BROADCAST_IPS", "255.255.255.255").split(",")
    if ip.strip()
)
ALLOWED_MACS = {
    re.sub(r"[^0-9a-f]", "", m.lower())
    for m in os.environ.get("WOL_ALLOWED_MACS", "").split(",")
    if m.strip()
}


def send_magic_packet(mac: str) -> tuple[bool, str]:
    clean = re.sub(r"[^0-9a-f]", "", (mac or "").lower())
    if len(clean) != 12:
        return False, f"Invalid MAC: {mac}"
    if ALLOWED_MACS and clean not in ALLOWED_MACS:
        return False, f"MAC not in WOL_ALLOWED_MACS: {mac}"
    payload = b"\xff" * 6 + bytes.fromhex(clean) * 16
    sent = False
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for ip in BROADCAST_IPS:
            for port in (9, 7):
                try:
                    sock.sendto(payload, (ip, port))
                    sent = True
                except OSError:
                    pass
    finally:
        sock.close()
    return sent, "sent" if sent else "sendto failed"


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def _send(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.startswith("/health"):
            self._send(200, {"ok": True, "bind": f"{BIND_HOST}:{BIND_PORT}", "allowed_macs": len(ALLOWED_MACS)})
            return
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if not self.path.startswith("/wake"):
            self._send(404, {"ok": False, "error": "not found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(min(length, 4096)).decode("utf-8") or "{}")
        except Exception:
            self._send(400, {"ok": False, "error": "invalid json"})
            return
        mac = str(body.get("mac") or os.environ.get("WOL_DEFAULT_MAC", ""))
        ok, msg = send_magic_packet(mac)
        if ok:
            print(f"[wol-relay] Magic packet sent for {mac} -> {BROADCAST_IPS}", flush=True)
            self._send(200, {"ok": True, "mac": mac, "broadcasts": list(BROADCAST_IPS)})
        else:
            self._send(403 if "not in" in msg else 400, {"ok": False, "error": msg})


def main() -> int:
    srv = http.server.ThreadingHTTPServer((BIND_HOST, BIND_PORT), Handler)
    print(f"[wol-relay] Listening on http://{BIND_HOST}:{BIND_PORT} (broadcasts={BROADCAST_IPS})", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
