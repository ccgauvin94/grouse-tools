#!/usr/bin/env python3
"""The Streamable-HTTP transport these MCP servers share, and nothing else.

WHY THIS EXISTS. An MCP `stdio` server is spawned BY A SESSION: every goose agent that
leases the extension starts its own copy, so N chats (plus every hidden session a client
mints) means N Python processes. Three stdio servers measured on one host: 37, 35 and 34
processes, holding 785 MB, 666 MB and 664 MB. One long-lived process per server is the fix:
the count stops tracking session count, and there is one place to read errors.

WHAT IS DELIBERATELY NOT HERE: any tool. This module speaks transport only. It hands each
JSON-RPC message to the caller's `handle()`, the same function that server's stdio entry
point loops over, so the tools, their schemas, their refusals and their state cannot drift
between the two transports.

WHY STDLIB, NOT THE `mcp` SDK. Every server here is zero-dependency by rule, so it can run
as a read-only mount with no build step and nothing to go stale. The SDK would also put a
PyPI resolution on the startup path, and a dependency break there takes the extension down
before it can answer anything. Streamable HTTP for a server that only answers requests is
small enough to do honestly: POST carries one message (or a batch), the reply comes back as
`application/json`, notifications get `202`, and a GET asking for a server->client stream
gets `405` because nothing here pushes.

Usage, from a server's own `serve_http.py`:

    from mcp_http import serve
    from my_server import VERSION, handle
    serve(handle, name="my-server", version=VERSION, port=8772)
"""

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# A tool call may carry base64 (attachments uploads 8 MiB at a time), so the cap is generous
# but finite: a request with no length, or an absurd one, must not be read into memory.
MAX_BODY = int(os.environ.get("MCP_HTTP_MAX_BODY", str(128 * 1024 * 1024)))

HEALTH_PATHS = ("/health", "/healthz", "/readyz")


def make_handler(handle, name: str, version: str, log) -> type:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"{name}/{version}"

        # -- plumbing ------------------------------------------------------
        def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - BaseHTTPRequestHandler
            # stdout belongs to nothing here; keep every human line on stderr through the
            # caller's log() so the journal reads the same whichever server wrote it.
            log(f"http {self.address_string()} {fmt % args}")

        def _send(self, code: int, body: bytes = b"", content_type: str = "application/json") -> None:
            self.send_response(code)
            if body:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            # Stateless: no Mcp-Session-Id, nothing to resume, nothing to DELETE.
            self.end_headers()
            if body:
                self.wfile.write(body)

        @staticmethod
        def _reply(message) -> bytes:
            return json.dumps(message, separators=(",", ":")).encode()

        # -- routes --------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler
            path = self.path.split("?")[0]
            if path in HEALTH_PATHS:
                self._send(200, b"ok", "text/plain")
                return
            if path in ("/mcp", "/"):
                # A GET on /mcp asks for the server->client SSE stream. Nothing here pushes,
                # so 405 is the honest answer (the spec allows it) rather than holding a
                # socket open that will never carry a message.
                self._send(405, b'{"error":"no server-initiated stream"}')
                return
            self._send(404, b'{"error":"not found"}')

        def do_DELETE(self) -> None:  # noqa: N802
            # Session termination. Stateless, so there is nothing to tear down; a client
            # that deletes is satisfied either way.
            self._send(204)

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path not in ("/mcp", "/"):
                self._send(404, b'{"error":"not found"}')
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send(400, b'{"error":"bad Content-Length"}')
                return
            if length <= 0 or length > MAX_BODY:
                self._send(413 if length > MAX_BODY else 400, b'{"error":"bad body length"}')
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as error:
                self._send(400, json.dumps({"error": f"unparseable JSON: {error}"}).encode())
                return

            # A batch is legal on this transport; one message is the common case.
            if isinstance(payload, list):
                replies = [r for r in (handle(m) if isinstance(m, dict) else None for m in payload) if r]
                if not replies:
                    self._send(202)  # notifications only
                elif len(replies) == 1:
                    self._send(200, self._reply(replies[0]))
                else:
                    self._send(200, self._reply(replies))
                return

            if not isinstance(payload, dict):
                self._send(400, b'{"error":"expected a JSON-RPC object"}')
                return
            reply = handle(payload)
            if reply is None:
                self._send(202)  # a notification: accepted, never answered
                return
            self._send(200, self._reply(reply))

    return Handler


def serve(
    handle,
    *,
    name: str,
    version: str = "1.0.0",
    host: str | None = None,
    port: int | None = None,
    log=None,
) -> None:
    """Run `handle` over Streamable HTTP until interrupted. Blocks."""
    if log is None:
        def log(line: str) -> None:
            sys.stderr.write(f"{name}: {line}\n")
            sys.stderr.flush()

    host = host or os.environ.get("MCP_HTTP_HOST", "0.0.0.0")
    port = port or int(os.environ.get("MCP_HTTP_PORT", "8770"))

    log(f"{name} {version} (streamable HTTP) on {host}:{port}")
    server = ThreadingHTTPServer((host, port), make_handler(handle, name, version, log))
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
