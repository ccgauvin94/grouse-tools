"""The stdio transport: newline-delimited JSON-RPC on stdin/stdout.

One child process PER SESSION, which is why a server runs `http_server` instead. Invariants
that a config edit can silently break, and that `tests/test_stdio.py` pins: one reply per
request, no output for a notification, and a process that survives a bad message.

`ask_user` needs a server->client request mid-tool-call. Over stdio that is just another line
on stdout while the input loop keeps reading stdin for the client's JSON-RPC response; the
tool call runs on a worker thread so the loop stays free to deliver that response.
"""

import json
import os
import sys
import threading

import grouse_tools
from grouse_tools import VERSION, handle, log
from mcp_http import RequestContext, _ServerState

_STREAMING_TOOLS = {"ask_user"}


def serve() -> int:
    grouse_tools.discover_state_tools()
    log(f"grouse-tools {VERSION} (stdio); attachments "
        f"{os.environ.get('ATTACHMENTS_DIR', '?')}")

    state = _ServerState()
    write_lock = threading.Lock()

    def write_message(message: dict) -> None:
        with write_lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

    def run_streaming_call(msg: dict) -> None:
        try:
            reply = handle(msg, RequestContext(state, write_message, log))
        except Exception as exc:  # noqa: BLE001 - one bad message must not kill the server
            log(f"handle raised {type(exc).__name__}: {exc}")
            reply = None if msg.get("id") is None else {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32603, "message": str(exc)},
            }
        if reply is not None:
            write_message(reply)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            log(f"bad JSON on stdin: {exc}")
            continue
        if not isinstance(msg, dict):
            log("ignoring non-object JSON-RPC message")
            continue

        # A client response to a server->client request made during a streaming call.
        if "method" not in msg and ("result" in msg or "error" in msg):
            if not state.resolve_response(msg):
                log(f"response for unknown server request id: {msg.get('id')!r}")
            continue

        if msg.get("method") == "initialize":
            params = msg.get("params")
            state.set_client_capabilities(params if isinstance(params, dict) else {})

        params = msg.get("params")
        if (msg.get("method") == "tools/call" and isinstance(params, dict)
                and params.get("name") in _STREAMING_TOOLS):
            threading.Thread(target=run_streaming_call, args=(msg,), daemon=True).start()
            continue

        try:
            reply = handle(msg)
        except Exception as exc:  # noqa: BLE001 - one bad message must not kill the server
            log(f"handle raised {type(exc).__name__}: {exc}")
            reply = None if msg.get("id") is None else {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32603, "message": str(exc)},
            }
        if reply is not None:
            write_message(reply)
    return 0
