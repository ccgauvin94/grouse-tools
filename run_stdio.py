#!/usr/bin/env python3
"""grouse-tools over stdio, from a checkout: the transport for a `type: stdio` block.

    python3 run_stdio.py

Same code as the installed `grouse-tools` console script (`uvx grouse-tools`). Declare it in
config.yaml as:

    extensions:
      grouse-tools:
        type: stdio
        cmd: python3
        args:
        - /path/to/grouse-tools/run_stdio.py
        enabled: true

WHY THE HTTP SERVER IS STILL THE DEFAULT ON A SERVER. goose spawns one stdio child PER
SESSION. Measured on a busy host: 37 notify children holding ~785 MB — the reason this
project ships one HTTP process instead. Use stdio for a laptop or a single-user install; use
run_http.py where many sessions are live.

NO PYTHONPATH NEEDED: this file puts its own src/ and vendor/ on sys.path, so a checkout
runs from any working directory and a deeplink needs no env.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "src"), os.path.join(_HERE, "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from grouse_tools.stdio_server import serve  # noqa: E402  (path bootstrap must come first)

if __name__ == "__main__":
    raise SystemExit(serve())
