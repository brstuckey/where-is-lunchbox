# Copyright (C) 2026 Brian R. Stuckey
# SPDX-License-Identifier: GPL-3.0-only
# See the LICENSE file for the full license text.
"""Shared HTTP plumbing (inlined from homeapp/lib/httpapp.py): a
BaseHTTPRequestHandler with HTTP/1.1, Content-Length on every response,
HEAD support, and an error contract."""
import json
from http.server import BaseHTTPRequestHandler


class AppHandler(BaseHTTPRequestHandler):
    """Base handler: HTTP/1.1, Content-Length on every response, HEAD
    support, and an error contract — BrokenPipeError is swallowed, anything
    else becomes {"error": "..."} with a 500, never a stack trace."""

    protocol_version = "HTTP/1.1"
    prefix = ""            # router path prefix, stripped when present
    server_version = "Lunchbox/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---- plumbing ----
    def route_path(self):
        """Request path with the query gone and the router prefix stripped
        (the app also works bare on loopback)."""
        path = self.path.split("?")[0]
        if self.prefix and (path == self.prefix
                            or path.startswith(self.prefix + "/")):
            path = path[len(self.prefix):] or "/"
        return path

    def _send(self, code, body, ctype="text/html; charset=utf-8",
              extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json",
                   {"Cache-Control": "no-cache"})

    def _plain(self, code, body, ctype="text/plain; charset=utf-8",
               cache=None):
        self._send(code, body, ctype,
                   {"Cache-Control": cache} if cache else None)

    def _file(self, path, ctype, cache="no-cache"):
        try:
            with open(path, "rb") as f:
                self._send(200, f.read(), ctype,
                           {"Cache-Control": cache})
        except OSError:
            self._plain(404, b"not found")

    # ---- dispatch ----
    def handle_one_request(self):
        """Base class plus: a client that vanishes between requests (a
        keep-alive reset — e.g. curl | head closing early) is a non-event,
        not a journal traceback."""
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True

    def do_GET(self):
        self._dispatch(self.get)

    def do_HEAD(self):
        self._dispatch(self.get)

    def do_POST(self):
        self._dispatch(self.post)

    def _dispatch(self, hook):
        try:
            hook(self.route_path())
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self._json({"error": str(e)}, 500)
            except Exception:
                pass

    # ---- app hooks (override) ----
    def get(self, path):
        self._json({"error": "not found"}, 404)

    def post(self, path):
        self._json({"error": "not found"}, 404)