"""A stand-in for a cockpit service in the supervisor tests: answers /internal/status, /internal/drain and
/api/gateway the way the real ones do, on a port or on an inherited socket (--fd), and 'finishes' its work a second
after it is asked to drain."""
import argparse
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

STATE = {"draining": False, "drained_at": None, "active": int(os.environ.get("FAKE_ACTIVE", "1"))}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        active = STATE["active"]
        if STATE["draining"] and STATE["drained_at"] and time.time() - STATE["drained_at"] > 1.0:
            active = 0
        if self.path.startswith("/internal/status") or self.path.startswith("/api/gateway"):
            self._json(200, {"ok": True, "instance": os.environ.get("DEVTOLI_INSTANCE_ID"), "id": os.environ.get("DEVTOLI_INSTANCE_ID"),
                             "role": os.environ.get("DEVTOLI_ROLE"), "active": active, "draining": STATE["draining"], "pid": os.getpid(),
                             "whisper_port": os.environ.get("DEVTOLI_WHISPER_PORT")})
        else:
            self._json(404, {"detail": "nope"})

    def do_POST(self):
        if self.path.startswith("/internal/drain"):
            STATE["draining"], STATE["drained_at"] = True, time.time()
            self._json(200, {"ok": True, "draining": True})
        else:
            self._json(404, {"detail": "nope"})


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int)
    p.add_argument("--fd", type=int)
    p.add_argument("--crash-after", type=float, default=0)
    a = p.parse_args()
    if a.fd is not None and a.fd >= 0:
        srv = HTTPServer(("127.0.0.1", 0), H, bind_and_activate=False)
        srv.socket = socket.fromfd(a.fd, socket.AF_INET, socket.SOCK_STREAM)
        srv.server_address = srv.socket.getsockname()
    else:
        srv = HTTPServer(("127.0.0.1", a.port), H)
    if a.crash_after:
        threading.Timer(a.crash_after, lambda: os._exit(3)).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
