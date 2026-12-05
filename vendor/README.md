# vendor/

Snapshots of the implementations this extension composes: `attachments_mcp`, `notify_mcp`
and their sibling `acp_client`. They are vendored rather than depended on so the package stays
stdlib-only and installable from PyPI or a git URL with no build step.

**Do not edit these files here.** `scripts/sync-vendor.sh` is the only sanctioned way to
refresh them, and `tests/test_contract.py` fails if the tool lists drift from the code. When
the implementations move into this repo, delete this note and the script's copy step.

The copies here are scrubbed for publication: upstream comments name the host they were
written on. A re-sync restores those comments, so re-scrub before committing.
