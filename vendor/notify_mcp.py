#!/usr/bin/env python3
"""MCP stdio server exposing the things a scheduled recipe cannot do for itself:

    notify(text)      -- push to the user's phone AND post into the assistant thread
    now()             -- the local clock, and an overnight cutoff for bounding searches
    compact_thread()  -- summarise the assistant thread in place, once a day

The clock cannot be a recipe parameter: a scheduler freezes a schedule's parameter values at
registration, so a baked-in `now` would report the same minute forever.

NO MCP LIBRARY, DELIBERATELY. MCP stdio is JSON-RPC on stdin/stdout; the whole protocol
surface needed here is initialize / tools/list / tools/call. Depending on an MCP package would
buy nothing and would expose this to a library rename that breaks imports. A server with no
dependencies cannot have that happen to it.

Endpoint comes from GOOSE_PUSH_ENDPOINT in the environment. An absent endpoint is reported to
the model as a failed tool call rather than swallowed -- a notification that thinks it was
delivered and was not is the failure mode this server exists to prevent.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from acp_client import Acp  # noqa: E402  (sibling file, see acp_client.py)

NOTIFY_VERSION = "1.0.0"

TOOLS = [
    {
        "name": "notify",
        "description": (
            "Deliver text to the user: pushes it to the user's phone and posts it into the "
            "assistant thread. Calling this IS the delivery -- there is no other path, "
            "nothing else reads your final answer, and if you do not call it the user never "
            "sees the message. When to call it is the calling job's decision, stated in its "
            "own instructions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "One short plain-text sentence. No markdown, no greeting.",
                },
                "target": {
                    "type": "string",
                    "enum": ["thread", "tasks"],
                    "description": (
                        "Where the tap lands. 'thread' (default) opens the Assistant thread; "
                        "'tasks' opens My Day, which is what a message about handed-over "
                        "work should do -- the row, its result line and the rest of the "
                        "thread live there. It also refreshes the tab on arrival."
                    ),
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "compact_thread",
        "description": (
            "Compact the assistant thread: summarise its history in place so it can keep "
            "being the same thread forever instead of being replaced. Call it exactly once "
            "and report what it returns. It is a no-op if the thread was already compacted "
            "today. Takes up to a few minutes on a long thread."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "describe_image",
        "description": (
            "Look at an image and answer in TEXT, using a vision model. Use this whenever an "
            "image needs interpreting and you cannot see images yourself. Pass the user's "
            "actual question so the answer is about what they asked, not a generic caption."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "image": {
                    "type": "string",
                    "description": "Image as a data: URL, bare base64, an http(s) URL, or a "
                                   "path the agent can read.",
                },
                "question": {
                    "type": "string",
                    "description": "What to find out. Defaults to a general description.",
                },
            },
            "required": ["image"],
        },
    },
    {
        "name": "tidy_sessions",
        "description": (
            "Archive finished scheduled-job sessions, including this one. They are the per-run "
            "working sessions the scheduler creates; the results already live in the Assistant "
            "thread, so the runs themselves are clutter in every client. Archiving hides them "
            "without deleting anything. Call this LAST, once the real work is done."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keep": {
                    "type": "integer",
                    "description": "How many recent runs to keep. Defaults to 0 — keep none.",
                },
            },
        },
    },
    {
        "name": "purge_sessions",
        "description": (
            "Permanently delete finished machine-created sessions. Two sweeps: archived "
            "scheduled runs older than the cutoff, and sub_agent/hidden sessions older than "
            "the cutoff (those are never archived, so age is the only condition). Never "
            "touches a chat, a live run, or the Assistant thread. Nightly housekeeping, not "
            "something to reach for when a list looks untidy."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "older_than_days": {
                    "type": "integer",
                    "description": "Delete archived runs older than this. Defaults to 7.",
                },
            },
        },
    },
    {
        "name": "thread_note",
        "description": (
            "Append one line into a THREAD's own conversation — the chat filed under 'Thread: "
            "<Label>' — so the area reads as a log of what the assistant did about it. Use it "
            "for the assistant's own actions ('Closed: the renewal request — Sam owns it'), "
            "not for news: `notify` is what reaches the user, this is what reaches the thread "
            "the user opens later. Cheap and deterministic: one row, no model turn. If the "
            "thread has no conversation yet the note is declined and reported, which is not "
            "an error to retry. "
            "The client also uses this to give a thread chat its CONTEXT: one note per item it "
            "holds, carrying the title, the detail behind it and the row's id, re-offered on "
            "every open and written only when the key is new."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread": {"type": "string",
                           "description": "The thread label exactly as the items carry it."},
                "text": {"type": "string",
                         "description": "One plain-text line: what was done, in the assistant's voice."},
                "once": {"type": "boolean",
                         "description": "Write only if the conversation is still EMPTY. The client "
                                        "uses this for a thread's opening line, so opening a thread "
                                        "twice never repeats it. It cannot REPAIR a thread whose "
                                        "line has already landed, so `key` is the guard to reach "
                                        "for."},
                "key": {"type": "string",
                        "description": "Write only if no row in this conversation already "
                                       "mentions this string. The client passes each context "
                                       "row's own id (and `thread:<label>` for the header), which "
                                       "is what makes re-offering a thread's context on every "
                                       "open idempotent AND self-healing: a thread that gained "
                                       "an item gains exactly that item's note next time it is "
                                       "opened, and one that has not changed gets nothing."},
            },
            "required": ["thread", "text"],
        },
    },
    {
        "name": "now",
        "description": (
            "Current local date and time, plus the overnight cutoff to bound message "
            "searches with. Call this FIRST in any scheduled run: nothing else here has a "
            "clock, and every 'today' you reason about depends on it."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


ASSISTANT_TITLE = "Assistant"

# How many sessions one purge call may delete. Every session-scoped ACP call opens an event
# stream that lives for the life of this process, so the deletes are bounded by threads, not
# by time: a sweep of thousands at once exhausts the thread budget. At 300 per type a call
# costs at most 600 threads, which covers a daily sweep; the paging cap lets one call still
# drain a large backlog.
PURGE_MAX_PAGES = 200
PURGE_BATCH = 300


def assistant_session_id(acp: "Acp"):
    """Newest non-archived session titled Assistant, or None.

    Resolved by title rather than cached: an id written down anywhere can go stale, and the
    thread is the one session guaranteed to bear this exact title.
    """
    r = acp.call("session/list", {"_meta": {"types": ["user", "scheduled"]}})
    best = None
    for s in (r.get("result") or {}).get("sessions", []):
        if s.get("title") != ASSISTANT_TITLE:
            continue
        if (s.get("_meta") or {}).get("archivedAt"):
            continue
        if best is None or s.get("updatedAt", "") > best.get("updatedAt", ""):
            best = s
    return best.get("sessionId") if best else None


SESSIONS_DB = os.environ.get(
    "GOOSE_SESSIONS_DB", os.path.expanduser("~/.local/share/goose/sessions/sessions.db"))


def message_count(sid: str) -> int:
    """How many rows a session already holds — the guard behind `once`.

    A thread's OPENING line may only land in an empty conversation, and the check has to
    be here rather than in the caller: the client that opens a thread has no state of its
    own, and a relay failure at mint time must be repairable by simply opening the thread.
    """
    import sqlite3
    try:
        db = sqlite3.connect(SESSIONS_DB, timeout=10)
        try:
            row = db.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ?", (sid,)).fetchone()
            return int(row[0]) if row else 0
        finally:
            db.close()
    except Exception:
        # Unreadable is not "empty": guess the safer answer so we never write twice.
        return 1


def mentions(sid: str, key: str) -> bool:
    """Has this conversation already been told about `key`?

    The guard behind `key`, and deliberately a TEXT search rather than a key column: the
    key IS content — it is the item id written into the note's own footer line, so the
    model can act on it and this can find it — and that keeps a thread's context note
    idempotent without a schema of its own, on any conversation, including one minted
    before any of this existed.

    Unreadable counts as "yes": the safer answer is to skip a note than to write the same
    context twice into somebody's chat.
    """
    import sqlite3
    try:
        db = sqlite3.connect(SESSIONS_DB, timeout=10)
        try:
            row = db.execute(
                "SELECT 1 FROM messages WHERE session_id = ? AND instr(content_json, ?) > 0"
                " LIMIT 1", (sid, key)).fetchone()
            return row is not None
        finally:
            db.close()
    except Exception:
        return True


def relay(acp: "Acp", sid: str, text: str) -> str:
    """Append the notification into the assistant thread so it survives the notification.

    A direct sqlite INSERT, deliberately: the custom session/conversation/append ACP method
    was the one patch keeping the server off the stock release image, and writing the row
    ourselves lets the server run unmodified. The row shape is byte-compatible with what the
    append endpoint persisted: role=assistant, content_json=[{type:text,...}],
    metadata_json={userVisible,agentVisible}, created_timestamp=epoch seconds.

    Known race, accepted: a compaction rewrites this thread's history in place; a relay
    landing mid-compaction could be dropped. notify only runs during the day, so the two
    windows do not overlap in practice.
    """
    if not sid:
        return "no Assistant thread to relay into"
    import sqlite3, uuid, time

    # The append endpoint refused to write while the session had an active run: a running
    # turn works from the conversation snapshotted at its start, so a mid-run insert is
    # invisible to it and clobbered if that run compacts. Approximate the same guard from
    # outside the server: stock ACP advertises activeRunId in session _meta. Wait briefly,
    # then write anyway -- losing a digest is worse than the small clobber window.
    if acp is not None:
        for _ in range(6):
            try:
                sess = next((x for x in acp.call("session/list", {}).get("result", {})
                             .get("sessions", []) if x.get("sessionId") == sid), None)
                meta = ((sess or {}).get("_meta") or {}).get("goose") or {}
                if not meta.get("activeRunId"):
                    break
            except Exception:
                break
            time.sleep(5)

    try:
        db = sqlite3.connect(SESSIONS_DB, timeout=10)
        with db:
            db.execute(
                "INSERT INTO messages"
                " (message_id, session_id, role, content_json, created_timestamp, metadata_json)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (f"msg_{sid}_{uuid.uuid4()}", sid, "assistant",
                 json.dumps([{"type": "text", "text": text}]),
                 int(time.time()),
                 json.dumps({"userVisible": True, "agentVisible": True})))
            db.execute(
                "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (sid,))
        db.close()
    except Exception as e:  # delivery must degrade, never abort the push
        return f"relay failed: {type(e).__name__}: {str(e)[:80]}"
    return f"relayed into {sid} (direct db)"


def normalise_label(name: str | None) -> str:
    """One spelling per area, mirroring the state engine's `normalise_thread`.

    The items carry the slug; a model writing the note may pass "Nuclera Pricing".
    Both have to land on the same key or the note goes nowhere.
    """
    if not name:
        return ""
    return re.sub(r"[^a-z0-9]+", "-", str(name).strip().lower()).strip("-")


ASSISTANT_STATE_URL = os.environ.get(
    "ASSISTANT_STATE_URL", "http://127.0.0.1:8765").rstrip("/")


def thread_conversation(label: str) -> str:
    """The session id of a thread's conversation, or "" when it has none yet.

    Asks the state engine, which owns the map: `session/list` cannot answer this
    (cap of 50, 0-message sessions excluded, and the assistant project is hidden
    from every chat list), and the map has to be shared or two devices mint two
    conversations for one area.
    """
    token = os.environ.get("ASSISTANT_STATE_TOKEN", "").strip()
    if not token:
        return ""
    req = urllib.request.Request(
        ASSISTANT_STATE_URL + "/threads",
        headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            threads = (json.loads(resp.read() or b"{}") or {}).get("threads") or {}
    except (urllib.error.URLError, OSError, ValueError):
        return ""
    return str(threads.get(normalise_label(label)) or "")


def _push_endpoint(acp: "Acp | None" = None) -> str:
    """The URL to POST a push to.

    PREFER the endpoint the client self-publishes into the server config as
    GROUSE_PUSH_ENDPOINT: the client writes it there over ACP on every UnifiedPush
    registration, so a reinstall or an endpoint rotation self-heals -- the sender always
    follows the live token.

    ASKED OVER ACP, NOT READ OFF DISK. `_goose/unstable/config/read` returns the live value,
    which is what this needs, and it means this server never has to be handed the config.yaml
    -- that file can carry other credentials inline, and this process also parses uploaded
    PDFs. Reading a config key beats mounting a credential store.

    FALL BACK to config.yaml when it happens to be readable, then to the static
    GOOSE_PUSH_ENDPOINT env for a manual override or before any client has published.
    """
    try:
        client = acp or Acp(timeout=5)
        r = client.call("_goose/unstable/config/read", {"key": "GROUSE_PUSH_ENDPOINT"})
        value = ((r or {}).get("result") or {}).get("value")
        if value:
            return str(value).strip()
    except Exception as exc:  # noqa: BLE001 - a dead ACP must not stop the fallbacks
        sys.stderr.write(f"notify: endpoint lookup over ACP failed: "
                         f"{type(exc).__name__}: {exc}\n")

    cfg = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")) + "/goose/config.yaml"
    try:
        with open(cfg) as f:
            for line in f:
                if line.startswith("GROUSE_PUSH_ENDPOINT:"):
                    v = line.split(":", 1)[1].strip().strip("'\"")
                    if v:
                        return v
    except OSError:
        pass
    return os.environ.get("GOOSE_PUSH_ENDPOINT", "").strip()


def _teach_state_engine(endpoint: str) -> None:
    """Leave the live endpoint behind for the state engine.

    It pushes the one thing that cannot wait for a scheduled run — a task that
    has stopped and is waiting on the user — and it cannot find this token for
    itself: the token lives in the server's config.yaml, beside other
    credentials, and that file is not a thing to hand to a second process. So
    whoever resolves it leaves it behind, and this is the only component that
    does.

    Best effort on purpose: the push that prompted this has already been
    delivered, so a failure here must not turn a good push into an error.
    """
    token = os.environ.get("ASSISTANT_STATE_TOKEN", "").strip()
    if not endpoint or not token:
        return
    req = urllib.request.Request(
        ASSISTANT_STATE_URL + "/push-endpoint",
        data=json.dumps({"endpoint": endpoint}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            resp.read()
    except Exception as exc:  # noqa: BLE001 - delivery already happened
        sys.stderr.write(f"notify: could not leave the endpoint for "
                         f"the state engine: {type(exc).__name__}: {exc}\n")


def push(text: str, sid: str, kind: str = "briefing", acp: "Acp | None" = None) -> str:
    """POST one notification.

    `kind` is the client's cue for WHERE THE TAP GOES, not decoration: "briefing" opens
    the assistant thread, "task" opens the task list (that is where a handed-over row and
    its result live). The client core parses both and decides show/don't-show, which is the
    one policy every client shares. An older client treats an unknown type as a briefing, so
    this degrades to a correct notification with the wrong destination rather than to nothing.
    """
    endpoint = _push_endpoint(acp)
    if not endpoint:
        raise RuntimeError("no push endpoint (GROUSE_PUSH_ENDPOINT in config / GOOSE_PUSH_ENDPOINT env); nothing was sent")
    payload = json.dumps({"type": kind, "session": sid, "text": text}).encode()
    req = urllib.request.Request(
        endpoint, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        status = resp.status
    # Only a live endpoint is worth teaching: a stale one would make the state
    # engine's own pushes fail silently, which is the failure this whole path
    # exists to remove.
    _teach_state_engine(endpoint)
    return f"pushed ({status})"


# Beside the sessions database, which is the writable directory this process already uses;
# a stamp anywhere else could live in a read-only layer.
COMPACT_STAMP = os.path.join(os.path.dirname(SESSIONS_DB), ".assistant-compacted")


def compact_thread(acp: "Acp") -> str:
    """Compact the assistant thread in place, at most once per local day.

    `/compact` is a slash command intercepted on the way into a prompt, so the only way to
    trigger compaction is to send it AS a prompt -- there is no dedicated ACP method.

    Without it the thread grows until the server's automatic context-limit compaction fires
    mid-conversation, at an arbitrary moment, on whatever model is answering. Doing it
    deliberately at a fixed quiet hour is what lets the thread stay permanent.

    MEASURE TOKENS, NOT MESSAGES: compaction drops heavy tool payloads and adds a summary, so
    the message count can rise while the context collapses -- judge it by tokens.

    Idempotent by a once-per-day stamp, so a re-run or a manual trigger cannot compact twice
    and lose detail the first pass had already summarised away.
    """
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    try:
        with open(COMPACT_STAMP) as fh:
            if fh.read().strip() == today:
                return "already compacted today"
    except OSError:
        pass

    sid = assistant_session_id(acp)
    if not sid:
        return "no Assistant thread to compact"

    before = thread_message_count(acp, sid)
    before_compactions = compaction_row_count(sid)
    # Trigger compaction over ACP rather than by shelling out to the binary: `/compact` is
    # intercepted on the way into a prompt and does not start a turn, so a `session/prompt`
    # call achieves the same thing with no binary on PATH and no subprocess.
    try:
        reply = Acp(timeout=1800).call(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": "/compact"}]},
            session=sid,
        )
    except Exception as e:
        # Reported as a failure, not swallowed: an uncompacted thread still works today, and
        # silently pretending it was compacted is how it grows until something breaks.
        return f"compaction FAILED: {type(e).__name__}: {str(e)[:160]}"
    if reply.get("error"):
        return f"compaction FAILED: {str(reply.get('error'))[:200]}"

    after = thread_message_count(acp, sid)
    # VERIFY THE COMPACTION CALL HAPPENED, NOT JUST A CLEAN RETURN. A real /compact writes an
    # is_compaction=1 usage row; a no-op writes nothing. No new row -> do NOT stamp today, so
    # the next scheduled run retries automatically.
    new_calls = (
        None
        if before_compactions is None
        else (compaction_row_count(sid) or 0) - before_compactions
    )
    if new_calls is not None and new_calls < 1:
        return (
            "compaction did NOT run (exit 0 but no compaction call in the usage ledger);"
            " thread left un-compacted and unstamped"
        )
    try:
        with open(COMPACT_STAMP, "w") as fh:
            fh.write(today + "\n")
    except OSError:
        pass  # a lost stamp costs one extra compaction, not correctness
    # Message count can go UP: compaction is TOKEN-driven, and a summary plus the tail it keeps
    # can be more messages than a few long ones. Report both numbers rather than a verdict.
    return f"compacted {sid}: {before} -> {after} messages ({new_calls} compaction call)"


def compaction_row_count(sid):
    """How many is_compaction=1 usage rows the session has. None on any error, so the
    verification degrades to the old exit-code-only behaviour instead of blocking compacts."""
    try:
        import sqlite3
        db = sqlite3.connect(f"file:{SESSIONS_DB}?mode=ro", uri=True)
        n = db.execute(
            "SELECT count(*) FROM usage_ledger WHERE session_id=? AND is_compaction=1",
            (sid,),
        ).fetchone()[0]
        db.close()
        return n
    except Exception:
        return None


def thread_message_count(acp: "Acp", sid: str) -> int:
    r = acp.call("session/list", {"_meta": {"types": ["user", "scheduled"]}})
    for s in (r.get("result") or {}).get("sessions", []):
        if s.get("sessionId") == sid:
            return (s.get("_meta") or {}).get("messageCount", -1)
    return -1


# Vision proxy. Cheap, fast, and NOT a reasoning model -- reasoning models spend the token
# budget thinking about a trivial image and can return empty content. A free tier cannot back
# an interactive path.
VISION_MODEL = os.environ.get("VISION_MODEL", "openai/gpt-5-nano")
VISION_URL = os.environ.get("VISION_URL", "https://openrouter.ai/api/v1/chat/completions")
_vision_cache: dict = {}


def describe_image(image: str, question: str = "") -> str:
    """Answer a question about an image in text, so a model with no vision can use it.

    WHY NOT `read_image`. The developer extension has one, and it is not a proxy: it loads
    the file and returns an image block, so the image still lands in the token stream -- still
    invisible to a model that cannot see. There is no transcoding step anywhere.

    WHY NOT LOCALLY. A local vision model shares the GPU with the resident chat model, so
    describing an image evicts the chat model and it then has to load back. A cloud call
    avoids that churn; set VISION_MODEL/VISION_URL to point this at a local endpoint if an
    image should never leave the machine.

    THE QUESTION MATTERS. Passing the user's actual question rather than captioning blind is
    the difference between "a screenshot of a terminal" and the error message they were asking
    about.
    """
    data = image.strip()
    if data.startswith("data:"):
        url = data
    elif data.startswith(("http://", "https://")):
        url = data
    elif os.path.exists(data):
        mime = "image/png" if data.lower().endswith(".png") else "image/jpeg"
        with open(data, "rb") as fh:
            url = f"data:{mime};base64," + base64.b64encode(fh.read()).decode()
    else:
        # Bare base64. Assume png -- every provider sniffs the actual bytes anyway.
        url = "data:image/png;base64," + data

    ask = question.strip() or "Describe this image in detail."
    key = (hashlib.sha256(url.encode()).hexdigest(), ask)
    if key in _vision_cache:
        return _vision_cache[key]

    # VISION_API_KEY first: a self-hosted endpoint may run with auth on, so the local path can
    # need a credential too. Falling back to OPENROUTER_API_KEY keeps the cloud path working
    # unchanged when VISION_URL points at OpenRouter.
    api_key = os.environ.get("VISION_API_KEY", "") or os.environ.get("OPENROUTER_API_KEY", "")
    if not api_key and "openrouter" in VISION_URL:
        raise RuntimeError("OPENROUTER_API_KEY is not set; cannot describe images")

    payload = {
        "model": VISION_MODEL,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": ask},
            {"type": "image_url", "image_url": {"url": url}},
        ]}],
        "max_tokens": 1500,
    }
    # Reasoning tokens are drawn from max_tokens, so a reasoning model can spend the entire
    # budget thinking and return empty content.
    if "openrouter" in VISION_URL:
        payload["reasoning"] = {"effort": "low"}
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(VISION_URL, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        out = json.loads(resp.read().decode())
    choice = (out.get("choices") or [{}])[0]
    text = ((choice.get("message") or {}).get("content") or "").strip()
    if not text:
        why = choice.get("finish_reason") or "no finish_reason"
        raise RuntimeError(f"{VISION_MODEL} returned no text (finish_reason={why})")
    _vision_cache[key] = text
    return text


def tidy_sessions(acp: "Acp", keep: int = 0) -> str:
    """Archive scheduled-run sessions, keeping the [keep] most recent (none, by default).

    WHY THEY PILE UP. The scheduler gives every run its own session -- that is where the
    job's tool calls and reasoning live -- while the result is relayed into the assistant
    thread separately. Both are wanted: the thread is the readable record, the run session is
    the evidence when a job misbehaves. What is not wanted is a run session accumulating in
    every client's list forever.

    COUNT, NOT AGE. This is called at the END of a run, so a count keeps the arithmetic honest
    without the caller needing to know its own session id -- which an MCP server is not told.
    At the default of 0 the calling run archives ITSELF too, which is the point: nothing is
    kept once it is done.

    ARCHIVING IS NOT ENOUGH: `session/list` RETURNS archived sessions, so archiving hides
    nothing from a client that lists them. This therefore archives, then deletes the ones it
    archived on previous runs. The newest row is left alone because it is almost certainly
    THIS run -- an MCP server is not told its own session id, and a session that deletes
    itself mid-run is a bet not worth taking. So one archived row survives until the next
    run, and the periodic purge takes the last one.
    """
    r = acp.call("session/list", {"_meta": {"types": ["scheduled"]}})
    sessions = (r.get("result") or {}).get("sessions") or []
    live = [s for s in sessions if not (s.get("_meta") or {}).get("archivedAt")]
    # session/list is newest-first by last message; keep that order and drop the head.
    stale = live[keep:]
    archived = 0
    for s in stale:
        sid = s.get("sessionId")
        if not sid:
            continue
        if not acp.call("_goose/unstable/session/archive",
                        {"sessionId": sid}, session=sid).get("error"):
            archived += 1

    # Everything already archived BEFORE this call is a finished run from an earlier job, and
    # "don't keep any once they are done" means delete. Skipping index 0 of the whole list
    # keeps the caller safe whether or not it was archived a moment ago.
    deleted = 0
    for s in sessions[1:]:
        if not (s.get("_meta") or {}).get("archivedAt"):
            continue                      # was live before this call; just archived above
        sid = s.get("sessionId")
        if sid and not acp.call("session/delete", {"sessionId": sid}, session=sid).get("error"):
            deleted += 1

    kept = len(live) - len(stale)
    out = f"archived {archived} scheduled run(s); deleted {deleted} finished run(s)"
    return out + (f"; kept {kept} live" if kept else "")


def purge_sessions(acp: "Acp", older_than_days: int = 0) -> str:
    """Delete archived scheduled runs older than the cutoff (default: all of them).

    THE BACKSTOP, not the main sweep. tidy_sessions deletes finished runs at the end of every
    job, so by the time this runs there is usually just the last one left. It stays because
    tidy only ever sees what `session/list` returns -- which caps at 50 -- so a backlog larger
    than that page needs something that runs repeatedly to drain it.

    THE CUTOFF DEFAULTS TO 0. Archived runs are still listed by every client, so "keep a week
    for diagnosis" usually means "keep a week of clutter" and the diagnosis never happens.
    Pass a positive value only when a job is misbehaving and its transcript is wanted.

    THREE CONDITIONS, ALL REQUIRED, because this is the destructive one: the session must be
    type `scheduled`, must ALREADY be archived, and must be older than the cutoff. A chat, the
    assistant thread, and a currently-running job are each excluded by a different one of
    those -- so no single mistake in the list reply can put them in scope.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(0, older_than_days))).isoformat()
    # sessions.db keeps naive UTC timestamps; compare like for like.
    cutoff_sql = (datetime.now(timezone.utc) - timedelta(days=max(0, older_than_days))
                  ).strftime("%Y-%m-%d %H:%M:%S")

    def _pages(kinds):
        """session/list caps one reply at 50, so repeat while a page brings new sessions.

        Only the scheduled sweep uses this: archived runs are visible to the ACP, and there
        can be a page or two more of them than the newest reply holds.
        """
        seen = set()
        for _ in range(PURGE_MAX_PAGES):
            r = acp.call("session/list", {"_meta": {"types": kinds}})
            fresh = [s for s in ((r.get("result") or {}).get("sessions") or [])
                     if s.get("sessionId") not in seen]
            if not fresh:
                return
            seen.update(s.get("sessionId") for s in fresh)
            yield from fresh

    def _aged_ids(kind, limit=PURGE_BATCH):
        """Old ids of a session type the server's own list will not show.

        `session/list` answers nothing at all for `sub_agent` and `hidden`, so a sweep written
        against it reports success forever while the table grows. The sessions database is the
        only place those rows are visible, and this file already reads it read-only for the
        compaction check. Deletion still goes through ACP `session/delete`, never SQL, so the
        server's own bookkeeping stays consistent.
        """
        try:
            import sqlite3
            db = sqlite3.connect(
                f"file:{SESSIONS_DB}?mode=ro", uri=True, timeout=20)
            rows = db.execute(
                "SELECT id FROM sessions WHERE session_type=? "
                "AND COALESCE(updated_at, created_at) < ? "
                "ORDER BY created_at LIMIT ?", (kind, cutoff_sql, limit)).fetchall()
            db.close()
            return [r[0] for r in rows]
        except Exception:
            return []          # a missing table must not abort the rest of the sweep

    # SUB_AGENT AND HIDDEN FIRST, and by age alone. Neither is ever archived, so the
    # already-archived condition below would skip them forever while the table grows.
    #
    # Neither type is ever user-facing: a subagent's output is already summarised into the run
    # that spawned it, and `hidden` is the throwaway of an ephemeral gate. Age is the only
    # condition worth applying, and it only exists so a job still in flight cannot have its
    # own subagents deleted mid-run.
    swept = 0
    for t in ("sub_agent", "hidden"):
        for sid in _aged_ids(t):
            if not acp.call("session/delete", {"sessionId": sid}, session=sid).get("error"):
                swept += 1

    deleted = 0
    considered = 0
    stranded_floor = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    for s in _pages(["scheduled"]):
        meta = s.get("_meta") or {}
        archived_at = meta.get("archivedAt")
        if not archived_at:
            # STRANDED RUN. tidy_sessions is called LAST in a recipe, so a run that fails --
            # or that dies mid-turn -- never archives itself, and the sweep below only ever
            # considers already-archived sessions. Failure is exactly when these accumulate,
            # so "clean up after a successful run" is the one policy guaranteed not to cover
            # the case that matters.
            #
            # Six hours, not `cutoff`, because cutoff defaults to 0 and would then include a
            # job that is running right now. The longest real run here is minutes.
            if (s.get("updatedAt") or "") < stranded_floor:
                sid = s.get("sessionId")
                if sid and not acp.call("session/delete", {"sessionId": sid},
                                        session=sid).get("error"):
                    deleted += 1
            continue
        if (meta.get("sessionType") or "scheduled") != "scheduled":
            continue                      # belt and braces: the filter should already ensure it
        considered += 1
        if archived_at >= cutoff:
            continue                      # young enough to still be worth reading
        sid = s.get("sessionId")
        if sid and not acp.call("session/delete", {"sessionId": sid}, session=sid).get("error"):
            deleted += 1
    return (f"deleted {deleted} archived run(s) older than {older_than_days}d "
            f"({considered} archived seen); swept {swept} sub_agent/hidden session(s)")


def now() -> str:
    """The clock, which a scheduled recipe cannot compute for itself.

    A scheduled recipe has no shell to compute it in, and the agent has no reliable clock of
    its own -- a turn-context timestamp is injected into a message the request proxy relocates,
    so it is not something a recipe should be made to depend on. An 18-hour lookback is enough
    to cover overnight while keeping a message search bounded.
    """
    local = datetime.now().astimezone()
    since = datetime.now(timezone.utc) - timedelta(hours=18)
    return json.dumps({
        "local": local.strftime("%Y-%m-%d %H:%M %Z"),
        "weekday": local.strftime("%A"),
        "since": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
    })


def _text(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def call_tool(name: str, arguments: dict) -> dict | None:
    """One tool call, as an MCP result. None for a name this server does not own.

    Everything a tool can raise is caught HERE, never in the transport: an exception that
    escapes takes the whole server down, and this server is shared by every session rather
    than being one process per session.
    """
    a = arguments or {}

    if name == "describe_image":
        img = (a.get("image") or "").strip()
        if not img:
            return _text("image is required", error=True)
        try:
            return _text(describe_image(img, a.get("question") or ""))
        except (urllib.error.URLError, RuntimeError, OSError, ValueError) as exc:
            # Loud: a silent failure here means the model answers about an image it never
            # saw, which is indistinguishable from answering correctly.
            return _text(f"could not read the image: {exc}", error=True)

    if name == "purge_sessions":
        try:
            days = int(a.get("older_than_days") or 7)
        except (TypeError, ValueError):
            days = 7
        try:
            return _text(purge_sessions(Acp(), days))
        except (OSError, RuntimeError) as exc:
            return _text(f"purge failed: {exc}", error=True)

    if name == "tidy_sessions":
        try:
            n = int(a.get("keep") or 0)
        except (TypeError, ValueError):
            n = 0
        try:
            return _text(tidy_sessions(Acp(), n))
        except (OSError, RuntimeError) as exc:
            return _text(f"tidy failed: {exc}", error=True)

    if name == "compact_thread":
        try:
            out = compact_thread(Acp())
            return _text(out, error=out.startswith("compaction FAILED"))
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return _text(f"compaction failed: {exc}", error=True)

    if name == "thread_note":
        label = (a.get("thread") or "").strip()
        text = (a.get("text") or "").strip()
        if not label or not text:
            return _text("thread and text are required", error=True)
        sid = thread_conversation(label)
        if not sid:
            # Not an error to retry: the thread simply has no conversation yet, and the
            # client mints one the first time it is opened or discussed.
            return _text(f"no conversation yet for thread '{normalise_label(label)}' — note "
                         f"not written")
        if a.get("once"):
            held = message_count(sid)
            if held:
                # The opening line already landed (or the thread has a real log): say so
                # instead of writing a second one.
                return _text(f"thread '{normalise_label(label)}' already has {held} line(s) — "
                             f"opening line not repeated")
        key = (a.get("key") or "").strip()
        if key and mentions(sid, key):
            # Already told about this row. This is the normal case on a re-open of a thread
            # that has not changed, and it is a skip, not an error.
            return _text(f"{normalise_label(label)}: already has {key} — note not repeated")
        try:
            out = relay(Acp(), sid, text)
        except (OSError, RuntimeError, http.client.HTTPException) as exc:
            return _text(f"thread note failed: {exc}", error=True)
        return _text(f"{normalise_label(label)}: {out}", error=out.startswith("relay failed"))

    if name == "now":
        return _text(now())

    if name != "notify":
        return None

    text = (a.get("text") or "").strip()
    target = (a.get("target") or "thread").strip().lower()
    kind = "task" if target == "tasks" else "briefing"
    if not text:
        return _text("text is required", error=True)
    # THE PUSH IS THE NOTIFICATION AND NOTHING ELSE MAY BLOCK IT. An earlier version resolved
    # the thread id inside push(), so when the ACP call started failing the push it was only
    # decorating failed with it -- the tool reported "push failed" about a push it had never
    # attempted. ACP work is best-effort on both sides of it and every ACP error is caught,
    # never raised through.
    acp, sid, notes = None, "", []
    try:
        acp = Acp()
        sid = assistant_session_id(acp) or ""
    except (OSError, RuntimeError, http.client.HTTPException) as exc:
        notes.append(f"thread lookup failed: {exc}")
    try:
        status = push(text, sid, kind=kind, acp=acp)
    except (urllib.error.URLError, RuntimeError, OSError) as exc:
        # Surfaced as a tool error so the model knows the push did NOT happen.
        return _text(f"push failed: {exc}", error=True)
    if acp is not None:
        try:
            notes.append(relay(acp, sid, text))
        except (OSError, RuntimeError, http.client.HTTPException) as exc:
            notes.append(f"relay failed: {exc}")
    # Report both outcomes so a partial success is visible rather than looking like a clean one.
    return _text("; ".join([status] + notes))


def handle(msg: dict) -> dict | None:
    """One JSON-RPC message in, one reply out (or None for a notification).

    Shared by BOTH transports: the stdio loop below and `serve_http.py`, which is what keeps
    the two from drifting. Same shape as the attachments server's `handle()`.
    """
    method, msg_id = msg.get("method"), msg.get("id")
    # Notifications (no id) get no response, per JSON-RPC. initialized lands here.
    if msg_id is None:
        return None

    if method == "initialize":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "grouse-notify", "version": NOTIFY_VERSION},
        }}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        try:
            result = call_tool(params.get("name", ""), params.get("arguments") or {})
        except Exception as exc:  # noqa: BLE001 - the transport must answer something
            result = _text(f"{type(exc).__name__}: {exc}", error=True)
        if result is None:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32602, "message": f"unknown tool {params.get('name')}"}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def main() -> int:
    """stdio: one JSON-RPC message per line, the same `handle` the HTTP transport uses."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        out = handle(msg)
        if out is None:
            continue
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
