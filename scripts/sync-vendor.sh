#!/usr/bin/env bash
# Refresh vendor/ from the trees that own the implementations.
#
# The two tool groups are developed in another repo today, because a container there serves
# them. This repo vendors a snapshot so it is installable on its own; this script is the only
# sanctioned way to move the snapshot, and `tests/test_contract.py` fails if the tool lists
# here drift from the vendored code.
#
# Usage: scripts/sync-vendor.sh /path/to/upstream-checkout
#   Expects under that path: attachments-mcp/src/attachments_mcp,
#   goose-notify/{notify_mcp,acp_client}.py and mcp-http/mcp_http.py.
#
# The vendored copies in this repo are scrubbed for publication. A sync restores the upstream
# comments, so re-scrub before committing.
set -euo pipefail
src="${1:?usage: scripts/sync-vendor.sh /path/to/upstream-checkout}"
here="$(cd "$(dirname "$0")/.." && pwd)"
[[ -d "$src" ]] || { echo "sync-vendor: no such directory: $src" >&2; exit 1; }
rm -rf "$here/vendor/attachments_mcp"
cp -r "$src/attachments-mcp/src/attachments_mcp" "$here/vendor/"
cp "$src/goose-notify/notify_mcp.py" "$src/goose-notify/acp_client.py" "$here/vendor/"
cp "$src/mcp-http/mcp_http.py" "$here/src/"
find "$here/vendor" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "sync-vendor: refreshed from $src"
