# Tool contract

The names here are the wire contract. A client (or a recipe) calls them; a rename is a
coordinated release. `tests/test_contract.py` pins the sets.

## files

| tool | arguments | notes |
|---|---|---|
| `attachment_begin` | `name`, `size?` | opens an upload; the reply carries the id the next two calls use |
| `attachment_chunk` | `id`, `offset`, `data` (base64) | `offset` must equal the bytes already received — a mismatch is refused, never guessed |
| `attachment_commit` | `id` | returns the stored path; the prompt carries a `resource_link`, never the bytes |
| `attachment_share` | `path`, `name?`, `mime?` | the client fetches the bytes with `attachment_read` in 512 KiB windows; the file must be under `ATTACHMENTS_IMPORT_ROOTS` (or the store) |
| `attachment_read` | `path`, `offset?`, `length?` | store-only: never an arbitrary path |
| `describe_image` | `path?`, `url?` | one vision call through `VISION_URL`; costs no model context |

Invariant: the transcript carries a REFERENCE (`{name, mime, bytes, path, sha256}`), never the
payload. A blob in a tool result is stored in `sessions.db`, re-sent on every replay and shown
to the model.

## notify

| tool | arguments | notes |
|---|---|---|
| `notify` | `text`, `target?` (`tasks`/`turn`), `session?`, `title?` | posts `{type, session, text}` to the live UnifiedPush endpoint. `target=tasks` opens My Day. |
| `thread_note` | `thread`, `text`, `key?` | appends one line into that thread's conversation; with `key`, only if no row already mentions it (the relay is the dedupe) |
| `compact_thread` | `thread` | compacts a thread's conversation |
| `tidy_sessions` / `purge_sessions` | `type?`, `limit?` | session housekeeping; purge reads `sessions.db` directly because `session/list` hides hidden/subagent rows |

Invariants: the endpoint is LEARNED (the server records it at `POST /push-endpoint`), never
hardcoded; `GOOSE_PUSH_ENDPOINT` is a bootstrap only. Thread labels are slugs, normalised the
same way on every side (lowercase, `-`/`_` → `-`), because the map, the note key and the title
all have to agree.

## ask

| tool | arguments | notes |
|---|---|---|
| `ask_user` | `question`, `options` (2–5 `{label, description?}`), optional `header` | renders an MCP form elicitation (`mode: form`), one titled `oneOf` string property `choice`; returns `The user chose: <label>`, declined/cancelled, or an error the model can fall back from |

Invariants: the tool is annotated `readOnlyHint` so `smart_approve` does not prompt for
permission before asking the question; the call's `_meta.agent-tool-call-request-id` is echoed
on the elicitation request so goose can correlate it with the in-flight call; the client must
have negotiated the legacy `2025-11-25` MCP protocol (server→client requests are not carried on
the 2026 stateless protocol). Option descriptions are appended to option titles because goose's
typed MCP schema keeps only `const` and `title`.

## state (proxied)

| tool | arguments |
|---|---|
| `state_items` | `state?`, `thread?`, `limit?` |
| `state_item` | `id` |
| `state_close` | `id`, `state` (`done`/`dropped`/`expired`), `resolution` |
| `state_snooze` | `id`, `until`, `reason` |
| `state_react` | `item_id`, `reaction` (`acted`/`dismissed`/`wrong`/`muted`) |
| `state_sensitivity` / `state_sensitivity_preview` | `level?` |
| `task_list` | `state?`, `limit?` |
| `thread_sessions` | — (the `{label: session_id}` map) |
| `thread_link` | `thread`, `session_id`, `session_name` |
| `thread_timeline` | `thread`, `limit?` |

Note the argument spelling: `state_react` takes `item_id` while `state_close`/`state_snooze`
take `id`. That is the store's own contract and this proxy forwards it unchanged.

## Namespacing

goose prefixes every tool with the extension block's key (`name_to_key` of the block's display
name), so under this extension the model calls `grouse-tools__state_items`.

The Grouse core still asks for the legacy names (`assistantstate__…`, `notify__…`,
`attachments__…`), and it ships a compatibility path: when the server answers "tool not found"
for a legacy prefix, the core retries once under `grouse-tools__` and remembers the winner for
that session. So ONE block works with the released clients, and the legacy blocks keep working
alongside it. The block must be named `grouse-tools`; the installer pins that.

Removing the legacy blocks from a deployment is safe once every client is rebuilt on a core
that knows the merged name (the retry makes that a no-op).
