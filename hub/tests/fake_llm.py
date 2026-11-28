"""A scripted OpenAI-compatible chat completions server for tests (stdlib only).

    python fake_llm.py --port N --script responses.json

`responses.json` is a list; each request pops the next entry: {"text": "..."} answers with plain text,
{"tool": "terminal", "args": {"command": "ls"}} answers with one tool call. When the script runs out, every further
request gets a `finish` tool call so an OpenHands agent always ends. Requests are logged as JSON lines to --log.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer


def completion(entry: dict, model: str) -> dict:
    msg: dict = {"role": "assistant", "content": entry.get("text") or None}
    finish = "stop"
    if entry.get("tool"):
        msg["tool_calls"] = [{"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                              "function": {"name": entry["tool"], "arguments": json.dumps(entry.get("args") or {})}}]
        finish = "tool_calls"
    return {"id": f"chatcmpl-{uuid.uuid4().hex[:10]}", "object": "chat.completion", "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--script", required=True)
    p.add_argument("--log", default=None)
    a = p.parse_args()
    script: list[dict] = json.loads(open(a.script).read())

    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _json(self, code: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.rstrip("/").endswith("/models"):
                return self._json(200, {"object": "list", "data": [{"id": "fake", "object": "model"}]})
            self._json(404, {"error": "no such route"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                req = json.loads(raw)
            except ValueError:
                req = {"raw": raw.decode(errors="replace")}
            if a.log:
                with open(a.log, "a") as f:
                    f.write(json.dumps({"path": self.path, "body": req}) + "\n")
            if not self.path.rstrip("/").endswith("/chat/completions"):
                return self._json(404, {"error": f"unsupported path {self.path}"})
            entry = script.pop(0) if script else {"tool": "finish", "args": {"message": "Done (scripted)."}}
            self._json(200, completion(entry, req.get("model") or "fake"))

    srv = HTTPServer(("127.0.0.1", a.port), H)
    print(f"fake-llm listening on http://127.0.0.1:{a.port}/v1", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
