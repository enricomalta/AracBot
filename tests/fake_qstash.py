"""Local fake QStash for tests: captures the RAW request line and headers and
returns scripted responses. Lets the suite assert the exact wire format our
client sends to QStash (path encoding, headers) and how failures surface."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeQStash:
    """Scriptable stand-in for the Upstash QStash HTTP API (127.0.0.1 only)."""

    def __init__(self, status=200, payload=None):
        self.status = status
        # payload may be a dict or a callable(request_record) -> dict
        self.payload = payload if payload is not None else {"messageId": "msg_fake_123"}
        self.requests = []
        self.port = None
        self._server = None

    def start(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                record = {
                    "request_line": self.requestline,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                outer.requests.append(record)
                payload = outer.payload(record) if callable(outer.payload) else outer.payload
                response = json.dumps(payload).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}"

    def last(self):
        return self.requests[-1] if self.requests else None
