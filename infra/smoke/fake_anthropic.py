"""A stand-in for the Anthropic Messages API, used only by the smoke test.

The backend's coordinator talks to Claude through the Anthropic SDK, which honours ANTHROPIC_BASE_URL.
`docker-compose.smoke.yml` points it here, so the smoke test can run the whole request path (gateway, WAF,
backend, Redis session store) with no API key and no network. Every request gets the same short answer
and no tool calls, so no sub-agent (and no OpenAI call) ever runs.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ANSWER = "Smoke test reply: the request reached the coordinator through the gateway and the WAF."


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        if not self.path.split("?")[0].endswith("/v1/messages"):
            self._send(404, {"error": "not found"})
            return
        self._send(
            200,
            {
                "id": "msg_smoke",
                "type": "message",
                "role": "assistant",
                "model": request.get("model", "fake"),
                "content": [{"type": "text", "text": ANSWER}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 18},
            },
        )

    def log_message(self, format: str, *args: object) -> None:
        print(f"fake-anthropic: {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}", flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
