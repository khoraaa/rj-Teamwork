"""Threaded HTTP front end for the assembled WSGI application.

Kept separate from ``src/app.py`` so the WSGI callable can be imported by
tests without binding a socket.
"""

from __future__ import annotations

import os
import sys
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from src.app import create_app

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


def resolve_host() -> str:
    for name in ("HOST", "APP_HOST"):
        value = os.environ.get(name)
        if value:
            return value.strip()
    return DEFAULT_HOST


def resolve_port() -> int:
    for name in ("PORT", "APP_PORT"):
        value = os.environ.get(name)
        if value:
            try:
                return int(str(value).strip())
            except ValueError:
                continue
    return DEFAULT_PORT


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    """Single-process, multi-threaded WSGI server with atomic write safety."""

    daemon_threads = True
    allow_reuse_address = True


class QuietRequestHandler(WSGIRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - signature fixed by base class
        if os.environ.get("APP_QUIET_LOGS"):
            return
        sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))


def run_server(host: str | None = None, port: int | None = None):
    host = host or resolve_host()
    port = port if port is not None else resolve_port()
    application = create_app()
    server = make_server(host, port, application, server_class=ThreadingWSGIServer,
                         handler_class=QuietRequestHandler)
    sys.stderr.write(f"serving on http://{host}:{port} (data dir: {os.environ.get('APP_DATA_DIR') or 'data'})\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover
        pass
    finally:
        server.server_close()
    return server


def main():
    run_server()


if __name__ == "__main__":
    main()
