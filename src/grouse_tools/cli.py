"""Console entry points.

    grouse-tools         stdio — the transport for a `type: stdio` goose extension
    grouse-tools-http    Streamable HTTP on $GROUSE_TOOLS_HTTP_PORT (8770)

`uvx grouse-tools` therefore runs the stdio server, which is what makes the one-block install
(`goose://extension?cmd=uvx&arg=grouse-tools`) work without any files on the machine.
"""


def stdio_main() -> None:
    from .stdio_server import serve

    raise SystemExit(serve())


def http_main() -> None:
    from .http_server import serve

    serve()
