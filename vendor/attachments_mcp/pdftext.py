#!/usr/bin/env python3
"""PDF text extraction, run under `uv run --with pypdf`.

A separate process on purpose: this is the one third-party dependency in the
stack, and resolving it here means an unreachable PyPI fails ONE TOOL CALL
instead of the extension at session start (which would take a scheduled run
down with it -- see rule 2 in __init__.py).

argv: <path> <first_page> <last_page>   (1-based, inclusive)
stdout: exactly one JSON object. Nothing else may be written there.
"""

import json
import sys


def main() -> None:
    path, first, last = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    try:
        from pypdf import PdfReader

        reader = PdfReader(path)
        total = len(reader.pages)
        chunks = []
        for number in range(max(first, 1), min(last, total) + 1):
            try:
                chunks.append(reader.pages[number - 1].extract_text() or "")
            except Exception as error:  # noqa: BLE001 - one bad page must not lose the rest
                chunks.append(f"[page {number} failed: {type(error).__name__}: {error}]")
        # Form feed between pages: the conventional page separator, and cheap for
        # the model to see when a page boundary matters.
        text = "\f".join(chunks)
        json.dump({"ok": True, "pages": total, "chars": len(text), "text": text}, sys.stdout)
    except Exception as error:  # noqa: BLE001 - the parent turns this into a tool error
        json.dump({"ok": False, "error": f"{type(error).__name__}: {error}"}, sys.stdout)
    sys.stdout.flush()


if __name__ == "__main__":
    main()
