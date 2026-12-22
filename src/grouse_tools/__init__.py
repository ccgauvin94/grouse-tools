"""grouse-tools — every grouse server-side feature behind ONE MCP extension.

One process, one URL, one `goose://extension` install. Four tool groups:

  files     attachment_begin/chunk/commit/share/read, describe_image   (in-process)
  notify    notify, thread_note, compact_thread, tidy_sessions, …     (in-process)
  ask       ask_user (MCP form elicitation, mid-tool-call)             (in-process)
  state     state_*, task_*, thread_*                                  (proxied)

WHAT IS *NOT* HERE, deliberately: scheduled recipes, personal-context stores, mail/calendar/
chat integrations, home automation and image generation. Each has its own auth model and
store; they are not this extension's contract.

WHY THE STATE HALF IS A PROXY. The state store owns a SQLite schema, migrations, salience, a
matcher and a maintenance timer — it is a database service, not a shim. Folding it in would
mean copying thousands of lines (a fork that drifts) or moving a live store. Proxying keeps
one tool surface for the client and leaves the store where it belongs. Point
`ASSISTANT_STATE_URL` at it; absent, the state tools are simply not advertised.

TOOL NAMES. goose namespaces a tool by its extension block, so under a block named
`grouse-tools` the model sees `grouse-tools__state_items`. Legacy blocks keep working (clients
may still ask for `assistantstate__…`, `notify__…`, `attachments__…`), which is what makes
this additive: install it, and existing clients keep their prefix until they learn the merged
one.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


def _default_paths() -> None:
    """Give a machine that is NOT a goose container sane paths.

    `uvx grouse-tools` has to work with no configuration. The vendored modules default to
    container paths, which do not exist on a laptop. Set the environment BEFORE importing
    them — their module-level constants are computed at import — and never override a value
    the deployment actually set.
    """
    data = pathlib.Path(os.environ.get("XDG_DATA_HOME")
                        or pathlib.Path.home() / ".local" / "share")
    if not os.environ.get("ATTACHMENTS_DIR") and not os.path.isdir("/workspace"):
        os.environ["ATTACHMENTS_DIR"] = str(data / "grouse-tools" / "attachments")
    if not os.environ.get("GOOSE_SESSIONS_DB"):
        candidate = data / "goose" / "sessions" / "sessions.db"
        if candidate.exists():
            os.environ["GOOSE_SESSIONS_DB"] = str(candidate)


_default_paths()

import attachments_mcp as _attachments  # noqa: E402  (env must be set first)
import notify_mcp as _notify  # noqa: E402
from . import ask_user as _ask_user  # noqa: E402

VERSION = "0.2.0"

STATE_URL = os.environ.get("ASSISTANT_STATE_URL", "").rstrip("/")
STATE_TOKEN = os.environ.get("ASSISTANT_STATE_TOKEN", "")

_local_tools = list(_attachments.TOOLS) + list(_notify.TOOLS) + [_ask_user.TOOL]
_local_names = ({t["name"] for t in _attachments.TOOLS}
                | {t["name"] for t in _notify.TOOLS}
                | {_ask_user.TOOL_NAME})
if len(_local_names) != len(_local_tools):
    raise RuntimeError("grouse-tools: local tool name collision")

# Filled at startup from the state server's `tools/list`; empty when it is not configured or
# does not answer, which is the honest state of the world (no store → no state tools).
STATE_TOOLS: list[dict] = []


def log(line: str) -> None:
    sys.stderr.write(f"grouse-tools: {line}\n")
    sys.stderr.flush()


def _text(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _state_rpc(method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
    """One JSON-RPC round trip to the state store. The transport there is stateless."""
    url = STATE_URL + "/mcp" if not STATE_URL.endswith("/mcp") else STATE_URL
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                       "params": params or {}}).encode()
    headers = {"Content-Type": "application/json"}
    if STATE_TOKEN:
        headers["Authorization"] = f"Bearer {STATE_TOKEN}"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as reply:
        payload = json.loads(reply.read() or b"{}")
    if "error" in payload:
        raise RuntimeError(payload["error"].get("message", "state error"))
    return payload.get("result") or {}


def discover_state_tools() -> None:
    """Ask the store what it has. Absent/unreachable is not fatal: no tools, one log line."""
    global STATE_TOOLS
    if not STATE_URL:
        log("no ASSISTANT_STATE_URL — state tools not advertised")
        return
    try:
        STATE_TOOLS = list(_state_rpc("tools/list", timeout=5.0).get("tools") or [])
        log(f"state: {len(STATE_TOOLS)} tools from {STATE_URL}")
    except Exception as exc:  # noqa: BLE001 - startup must not depend on the store
        STATE_TOOLS = []
        log(f"state unreachable ({type(exc).__name__}: {exc}) — state tools not advertised")


TOOLS = _local_tools + STATE_TOOLS


def call_tool(name: str, arguments: dict, ctx=None, meta: dict | None = None) -> dict | None:
    if name == _ask_user.TOOL_NAME:
        return _ask_user.call_tool(arguments or {}, ctx=ctx, meta=meta)
    if name in _local_names:
        if name in {t["name"] for t in _attachments.TOOLS}:
            return _attachments.call_tool(name, arguments or {})
        return _notify.call_tool(name, arguments or {})
    if any(t["name"] == name for t in STATE_TOOLS):
        return _state_rpc("tools/call", {"name": name, "arguments": arguments or {}})
    return None


def handle(msg: dict, ctx=None) -> dict | None:
    method, msg_id = msg.get("method"), msg.get("id")
    if msg_id is None:
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "grouse-tools", "version": VERSION},
        }}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        try:
            result = call_tool(name, params.get("arguments") or {}, ctx=ctx,
                               meta=params.get("_meta") or {})
        except Exception as exc:  # noqa: BLE001 - the transport must answer something
            log(f"{name} raised {type(exc).__name__}: {exc}")
            result = _text(f"{type(exc).__name__}: {exc}", error=True)
        if result is None:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32602, "message": f"unknown tool {name}"}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32601, "message": f"method not found: {method}"}}
