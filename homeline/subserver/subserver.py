#!/usr/bin/env python3
"""Read-only subscription endpoint for the homeline delivery.

Serves the base64 subscription at /<token>/sub (and the plain list at
/<token>/sub.plain) on 127.0.0.1 only. Every other path returns 404.
Token lives next to this script in sub.token (mode 600).
"""
import base64, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = open(os.path.join(HERE, "sub.token")).read().strip()
B64 = base64.b64encode(open(os.path.join(HERE, "subscription.txt"), "rb").read()).decode() + "\n"
PLAIN = open(os.path.join(HERE, "subscription.plain")).read()
PORT = int(os.environ.get("HOMELINE_SUB_PORT", "18099"))


class H(BaseHTTPRequestHandler):
    server_version = "sub/1.0"

    def _ok(self, body):
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/%s/sub" % TOKEN, "/%s/sub.txt" % TOKEN):
            self._ok(B64)
        elif path == "/%s/sub.plain" % TOKEN:
            self._ok(PLAIN)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
