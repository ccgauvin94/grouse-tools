#!/usr/bin/env python3
"""grouse-tools over Streamable HTTP, from a checkout: one process for every session.

    python3 run_http.py

Same code as the installed `grouse-tools-http` console script. PYTHONPATH must carry src/ and
vendor/ when this is run by hand; the packaged wheel carries both, and the Containerfile sets
it explicitly.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "src"), os.path.join(_HERE, "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from grouse_tools.http_server import serve  # noqa: E402  (path bootstrap must come first)

if __name__ == "__main__":
    serve()
