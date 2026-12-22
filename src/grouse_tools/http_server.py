"""The Streamable-HTTP transport: ONE process for every session.

This is the shape to run on a server. `mcp_http` is the stdlib transport — no SDK, no pip
dependency — shipped in this wheel.
"""

import os

import grouse_tools
from grouse_tools import VERSION, handle, log


def serve() -> None:
    from mcp_http import serve as serve_http

    grouse_tools.discover_state_tools()
    log(f"grouse-tools {VERSION} (streamable HTTP); attachments "
        f"{os.environ.get('ATTACHMENTS_DIR', '?')}")
    serve_http(
        handle,
        name="grouse-tools",
        version=VERSION,
        port=int(os.environ.get("GROUSE_TOOLS_HTTP_PORT", "8770")),
        log=log,
        # ask_user answers with an SSE stream so it can elicit mid-tool-call.
        streaming_tools={"ask_user"},
    )
