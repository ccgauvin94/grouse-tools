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

BIDIRECTIONAL TOOL CALLS. A server that opts in with `streaming_tools={...}` answers a
`tools/call` for one of those names with a request-scoped `text/event-stream` instead. That
is what lets a tool call `ctx.request("elicitation/create", ...)` mid-call: the request is
written as an SSE `message` event, the client's JSON-RPC response arrives on a follow-up
POST and is matched by id, and the tool's final response is written on the same SSE stream.
This is MCP's form elicitation path (the client must negotiate the legacy 2025-11-25
protocol; the 2026 stateless protocol does not carry server->client requests).

Usage, from a server's own `serve_http.py`:

    from mcp_http import serve
    from my_server import VERSION, handle
    serve(handle, name="my-server", version=VERSION, port=8772)
"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# A tool call may carry base64 (attachments uploads 8 MiB at a time), so the cap is generous
# but finite: a request with no length, or an absurd one, must not be read into memory.
MAX_BODY = int(os.environ.get("MCP_HTTP_MAX_BODY", str(128 * 1024 * 1024)))

HEALTH_PATHS = ("/health", "/healthz", "/readyz")


class ClientRequestError(RuntimeError):
    """The client answered a server->client request with a JSON-RPC error."""


class ClientRequestTimeout(RuntimeError):
    """The client did not answer a server->client request in time."""


class _PendingClientRequest:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: dict | None = None


def _id_key(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class _ServerState:
    """State shared across one server's request threads (initialization + server requests)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pending: dict[str, _PendingClientRequest] = {}
        self.next_request_id = 0
        self.client_capabilities: dict = {}

    def set_client_capabilities(self, initialize_params: dict) -> None:
        capabilities = initialize_params.get("capabilities")
        with self.lock:
            self.client_capabilities = capabilities if isinstance(capabilities, dict) else {}

    def supports_form_elicitation(self) -> bool:
        with self.lock:
            capabilities = self.client_capabilities
        elicitation = capabilities.get("elicitation") if isinstance(capabilities, dict) else None
        return isinstance(elicitation, dict) and "form" in elicitation

    def remember_request(self, request_id: str) -> _PendingClientRequest:
        pending = _PendingClientRequest()
        with self.lock:
            self.pending[_id_key(request_id)] = pending
        return pending

    def forget_request(self, request_id: str) -> None:
        with self.lock:
            self.pending.pop(_id_key(request_id), None)

    def resolve_response(self, message: dict) -> bool:
        with self.lock:
            pending = self.pending.pop(_id_key(message.get("id")), None)
        if pending is None:
            return False
        pending.response = message
        pending.event.set()
        return True


class RequestContext:
    """Per-request handle passed to `handle(msg, ctx)` for streaming tool calls."""

    def __init__(self, state: _ServerState, emit, log) -> None:
        self._state = state
        self._emit = emit
        self._log = log

    def supports_form_elicitation(self) -> bool:
        return self._state.supports_form_elicitation()

    def request(self, method: str, params: dict, timeout: float = 320.0) -> dict:
        """Send one server->client JSON-RPC request and wait for its result."""
        with self._state.lock:
            self._state.next_request_id += 1
            request_id = f"grouse-{self._state.next_request_id}"
        pending = self._state.remember_request(request_id)
        self._log(f"server request {method} id={request_id} (waiting for client)")
        try:
            self._emit({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        except Exception:
            self._state.forget_request(request_id)
            raise
        if not pending.event.wait(timeout):
            self._state.forget_request(request_id)
            raise ClientRequestTimeout(f"client did not answer {method} within {int(timeout)}s")
        response = pending.response or {}
        if "error" in response:
            error = response.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise ClientRequestError(message or f"client returned an error for {method}")
        result = response.get("result")
        return result if isinstance(result, dict) else {"value": result}


def make_handler(handle, name: str, version: str, log, streaming_tools=frozenset()) -> type:
    streaming_tools = frozenset(streaming_tools or ())
    state = _ServerState()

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

        def _is_streaming_tool_call(self, payload: dict) -> bool:
            if payload.get("method") != "tools/call":
                return False
            params = payload.get("params")
            if not isinstance(params, dict):
                return False
            return params.get("name") in streaming_tools

        def _serve_streaming_tool_call(self, payload: dict) -> None:
            msg_id = payload.get("id")
            if msg_id is None:
                self._send(202)
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            # No Content-Length: the stream closes when the handler returns.
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def emit(message: dict) -> None:
                data = json.dumps(message, separators=(",", ":"))
                self.wfile.write(f"event: message\ndata: {data}\n\n".encode())
                self.wfile.flush()

            ctx = RequestContext(state, emit, log)
            try:
                reply = handle(payload, ctx)
            except Exception as exc:  # noqa: BLE001 - the transport must answer something
                log(f"streamed tools/call raised {type(exc).__name__}: {exc}")
                reply = {"jsonrpc": "2.0", "id": msg_id,
                         "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}}
            try:
                if reply is not None:
                    emit(reply)
            except (BrokenPipeError, ConnectionResetError):
                log("sse stream closed by client before the final response")

        # -- routes --------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler
            path = self.path.split("?")[0]
            if path in HEALTH_PATHS:
                self._send(200, b"ok", "text/plain")
                return
            if path in ("/mcp", "/"):
                # A GET on /mcp asks for the server->client SSE stream. Nothing here pushes
                # outside a tool call, so 405 is the honest answer (the spec allows it) rather
                # than holding a socket open that will never carry a message.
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

            # A JSON-RPC response from the client answers a server->client request made
            # during a streaming tool call (form elicitation). Never feed it to handle().
            if "method" not in payload and ("result" in payload or "error" in payload):
                if state.resolve_response(payload):
                    self._send(202)
                else:
                    log(f"response for unknown server request id: {payload.get('id')!r}")
                    self._send(202)
                return

            if payload.get("method") == "initialize":
                params = payload.get("params")
                state.set_client_capabilities(params if isinstance(params, dict) else {})

            if self._is_streaming_tool_call(payload):
                self._serve_streaming_tool_call(payload)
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
    streaming_tools=frozenset(),
) -> None:
    """Run `handle` over Streamable HTTP until interrupted. Blocks."""
    if log is None:
        def log(line: str) -> None:
            sys.stderr.write(f"{name}: {line}\n")
            sys.stderr.flush()

    host = host or os.environ.get("MCP_HTTP_HOST", "0.0.0.0")
    port = port or int(os.environ.get("MCP_HTTP_PORT", "8770"))

    log(f"{name} {version} (streamable HTTP) on {host}:{port}")
    server = ThreadingHTTPServer(
        (host, port),
        make_handler(handle, name, version, log, streaming_tools=streaming_tools),
    )
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
