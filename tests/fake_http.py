"""An HTTP server for tests that starts at once. Python's own looks up the name of the
address it binds, which takes 35 seconds on a machine whose name lookup is broken.

As a program, `fake_http.py PORT` answers every GET with "ok"."""

from __future__ import annotations

import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer


class Server(ThreadingHTTPServer):
    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Ok(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


if __name__ == "__main__":
    Server(("127.0.0.1", int(sys.argv[1])), Ok).serve_forever()
