"""The stdio transport: newline-delimited JSON-RPC on stdin/stdout.

One child process PER SESSION, which is why a server runs `http_server` instead. Invariants
that a config edit can silently break, and that `tests/test_stdio.py` pins: one reply per
request, no output for a notification, and a process that survives a bad message.
"""

import json
import os
import sys

import grouse_tools
from grouse_tools import VERSION, handle, log


def serve() -> int:
    grouse_tools.discover_state_tools()
    log(f"grouse-tools {VERSION} (stdio); attachments "
        f"{os.environ.get('ATTACHMENTS_DIR', '?')}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            log(f"bad JSON on stdin: {exc}")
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
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0
