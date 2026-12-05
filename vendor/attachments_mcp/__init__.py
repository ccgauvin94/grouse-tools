#!/usr/bin/env python3
"""attachments-mcp -- receive files from ACP clients, and extract their text.

WHY THIS EXISTS. An ACP client can send an *image* inline, but there is no file-upload
method in the protocol, and the prompt converter drops a `resource` block whose contents are
a blob. So a client that wants to hand the agent a PDF has nowhere to put the bytes. This
server is that place: the client uploads in chunks via deterministic
`_goose/unstable/tools/call` (which never enters the conversation), the bytes land on disk,
and the prompt then carries an ordinary `resource_link` pointing at the path.

FIVE RULES, EACH EARNED THE HARD WAY:

1. ZERO DEPENDENCIES, and nothing on the startup path may touch the network.
   `uvx --from <path>` resolves declared dependencies AT INVOCATION. A stdio extension that
   fails to start aborts a whole scheduled run before its recipe is attached, so a PyPI
   hiccup here would silently kill every run.

2. PDF text is resolved LAZILY, at tool-call time, by shelling out to
   `uv run --with pypdf`. That moves the failure boundary from "no extension" to "one tool
   result says the extractor is unavailable", which the model can read and work around.
   docx/xlsx are zip+XML and are parsed with the stdlib, so they cost nothing at all.

3. stdout is the MCP CHANNEL. Every human-readable line goes to stderr. One
   stray print to stdout corrupts the JSON-RPC stream and the extension dies
   with a parse error that looks nothing like the bug.

4. NEVER SILENTLY RETURN NOTHING. An empty extraction says why (a scanned PDF
   has no text layer), and a truncated one says where it stopped and how to
   continue. An empty string is indistinguishable from a bug.

5. THE PATH IS SANITISED; THE NAME IS NOT. Two names, deliberately: `stored`
   (safe on disk, `<sha16>-<sanitised>`) and `name` (exactly what the picker
   gave, spaces and all). Reporting the sanitised form back makes every client
   show a mangled name for a file the user named something else.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path
from xml.etree import ElementTree

VERSION = "0.1.0"

# Where uploads land. A bind mount, so the agent's own tools can read the path
# the moment `commit` returns it.
def store_base(env: str | None = None, workspace: Path = Path("/workspace")) -> Path:
    """Where uploads land and shared files live.

    `ATTACHMENTS_DIR` wins. Otherwise prefer `workspace/attachments`.

    **The fallback matters for a SESSION-scoped add.** `session/extensions/add`
    converts the extension with `..._without_secrets`, which DISCARDS a stdio
    server's literal env values (only their NAMES survive, as `envKeys`, and those
    resolve against the secret store — where a config.yaml `envs:` value is not).
    So an extension re-added into a live chat starts with NO `ATTACHMENTS_DIR`, and
    a hard default can make it die on `mkdir` in a directory it cannot write.
    Falling back to a directory beside this module makes a re-add work with no env
    at all.
    """
    if env:
        return Path(env).expanduser()
    if workspace.is_dir() and os.access(workspace, os.W_OK):
        return workspace / "attachments"
    # A per-user directory, so a machine without the container's /workspace still works.
    return Path.home() / ".local" / "share" / "grouse-tools" / "attachments"


BASE = store_base(os.environ.get("ATTACHMENTS_DIR"))
# A single upload ceiling. Not a protocol limit -- a disk one: without it, a
# runaway client fills the workspace and takes the session with it.
MAX_BYTES = int(os.environ.get("ATTACHMENTS_MAX_BYTES", str(100 * 1024 * 1024)))
# Extraction budget, in characters (~4 chars/token, so 200k is ~50k tokens).
DEFAULT_MAX_CHARS = int(os.environ.get("ATTACHMENTS_MAX_EXTRACT_CHARS", "200000"))
# How long the lazy PDF extractor may take before we call it failed.
PDF_TIMEOUT_S = int(os.environ.get("ATTACHMENTS_PDF_TIMEOUT_S", "180"))

PARTIAL = BASE / ".partial"

# Bytes of RAW file content returned by one `attachment_read`.
#
# 512 KiB, not the upload path's 8 MiB, because this direction has a tighter
# ceiling: the roam transport frames ACP as newline-delimited JSON with a 1 MiB
# maximum frame, and bytes past that cap are DROPPED until the next newline — an
# oversized frame is not a slow download, it is a corrupt one. 512 KiB base64-encodes
# to ~683 KiB, which leaves the JSON envelope comfortable headroom under 1 MiB. A
# client that wants speed asks for a bigger `length`; this is the DEFAULT so the
# transport cannot bite by accident.
MAX_READ = int(os.environ.get("ATTACHMENTS_MAX_READ", str(512 * 1024)))
# Extracted text, one file per upload. See cached_text() for why this exists.
CACHE = BASE / ".text"

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def log(message: str) -> None:
    """stderr only -- see rule 3."""
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def display_name(name: str) -> str:
    """The name the user's own picker gave, kept as it was.

    This is DISPLAY metadata: it is what a chat bubble captions and what the
    `resource_link` says. Spaces, parentheses and non-ASCII are all legitimate
    in a filename a person chose, so nothing is rewritten -- only the parts that
    would make it an ADDRESS are removed (a path separator, a leading dot so it
    cannot hide, control characters).
    """
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    name = name.lstrip(".")
    return (name or "file")[:120]


def safe_name(name: str) -> str:
    """A filename we are willing to WRITE -- deliberately not the name we show.

    The client controls this string, so on disk it may not contain a path
    separator, a leading dot, or anything a shell or a filesystem would treat
    specially. Sanitising it here used to also be how the name was REPORTED,
    which meant a file the user picked as `Q3 report (final).pdf` came back as
    `Q3-report-final-.pdf` and every client showed the mangled one. The rename
    is now confined to the path: `display_name` is what the transcript keeps.
    """
    name = (name or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    name = _UNSAFE.sub("-", name).strip(".-")
    if not name:
        name = "file"
    return name[:120]


def inside_base(path: Path) -> bool:
    """True when `path` is under BASE. Guards every caller-supplied path."""
    try:
        path.resolve().relative_to(BASE.resolve())
        return True
    except (ValueError, OSError):
        return False


def sidecar(upload_id: str) -> Path:
    return PARTIAL / f"{upload_id}.json"


def import_roots() -> tuple[Path, ...]:
    """Directories `attachment_share` may COPY a file in from. Empty by default.

    The store boundary exists so a prompt-injected agent cannot hand the user a
    file such as `~/.config/goose/config.yaml` (which can carry credentials inline)
    or `/etc/passwd`. Nothing is readable here unless it is LISTED, and listing a
    directory is an explicit act by whoever wrote the env. In practice the roots
    are render output dirs, so a picture the agent just made can be shown without
    first copying it in by hand.

    Read at call time, not import time, so a test (or a restart with new env) is
    honest about what is allowed.
    """
    raw = os.environ.get("ATTACHMENTS_IMPORT_ROOTS", "")
    return tuple(Path(part).expanduser() for part in raw.split(":") if part.strip())


def import_root_of(path: Path) -> Path | None:
    """The configured root `path` really lives under, or None.

    Resolved before the comparison, so a symlink inside an allowed root that points
    at `~/.ssh/id_ed25519` is not a way in, and a `..` in the name is not either.
    """
    try:
        real = path.resolve(strict=True)
    except OSError:
        return None
    for root in import_roots():
        try:
            real.relative_to(root.resolve())
            return root
        except (ValueError, OSError):
            continue
    return None


def import_into_store(path: Path) -> Path:
    """Copy one file from an allowed root into the store, content-addressed.

    Content-addressed for the same reason an upload is: sharing the same render
    twice must cost one copy, and the name the client is shown comes from
    `shared_name`, so the digest prefix never reaches a caption.
    """
    real = path.resolve(strict=True)
    if not real.is_file():
        raise ValueError(f"not a file: {path}")
    size = real.stat().st_size
    if size > MAX_BYTES:
        raise ValueError(
            f"{size} bytes exceeds the {MAX_BYTES}-byte ceiling (ATTACHMENTS_MAX_BYTES)"
        )
    digest = hashlib.sha256()
    with real.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    landed = BASE / f"{digest.hexdigest()[:16]}-{safe_name(real.name)}"
    if not landed.exists():
        BASE.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(real, landed)
    log(f"imported {real} -> {landed}")
    return landed


def share_source(args: dict) -> Path:
    """Resolve what `attachment_share` is being asked to announce.

    Strictly store-first. A path outside it is only accepted when it resolves under
    a configured import root, and even then it is COPIED IN -- the client keeps
    fetching from the store, so there is exactly one read path and one boundary.
    """
    raw = str(args.get("path") or "").strip()
    if not raw:
        raise ValueError("path is required")
    path = Path(raw)
    if inside_base(path) and path.is_file():
        return path
    if import_root_of(path) is not None:
        return import_into_store(path)
    raise ValueError(
        f"{raw!r} is outside the attachments directory ({BASE}). Copy it in first "
        f"(cp <file> {BASE}/) and share that path, or add its directory to "
        f"ATTACHMENTS_IMPORT_ROOTS."
    )


def partial_bin(upload_id: str) -> Path:
    return PARTIAL / f"{upload_id}.bin"


def mime_for(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


# ---------------------------------------------------------------------------
# Upload: begin / chunk / commit
# ---------------------------------------------------------------------------


def tool_begin(args: dict) -> dict:
    # Two names from here on: `display` is what the client and the transcript
    # keep, `stored` is what the filesystem will hold. They differ only when the
    # user's own name contains something a path cannot.
    display = display_name(args.get("name", ""))
    stored = safe_name(display)
    mime = str(args.get("mime") or mimetypes.guess_type(display)[0] or "application/octet-stream")
    size = int(args.get("size") or 0)
    if size > MAX_BYTES:
        raise ValueError(
            f"{size} bytes exceeds the {MAX_BYTES}-byte ceiling (ATTACHMENTS_MAX_BYTES)"
        )
    PARTIAL.mkdir(parents=True, exist_ok=True)
    upload_id = uuid.uuid4().hex
    sidecar(upload_id).write_text(
        json.dumps(
            {
                "name": display,
                "stored": stored,
                "mime": mime,
                "size": size,
                "created": time.time(),
            }
        )
    )
    partial_bin(upload_id).write_bytes(b"")
    return {"uploadId": upload_id, "name": display, "mime": mime, "maxBytes": MAX_BYTES}


def tool_chunk(args: dict) -> dict:
    upload_id = str(args.get("uploadId") or "")
    offset = int(args.get("offset") or 0)
    data = args.get("data") or ""
    if not sidecar(upload_id).exists():
        raise ValueError(f"unknown uploadId {upload_id!r} (call attachment_begin first)")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError(f"data is not valid base64: {error}") from error
    target = partial_bin(upload_id)
    current = target.stat().st_size
    # Out-of-order or repeated chunks are a client bug, and guessing would
    # corrupt the file silently -- exactly the failure this server exists to
    # avoid. Refuse and say what the server expects.
    if offset != current:
        raise ValueError(f"offset {offset} does not match the {current} bytes already received")
    if current + len(raw) > MAX_BYTES:
        raise ValueError(f"upload would exceed the {MAX_BYTES}-byte ceiling")
    with target.open("ab") as handle:
        handle.write(raw)
    return {"received": len(raw), "total": current + len(raw)}


def tool_commit(args: dict) -> dict:
    upload_id = str(args.get("uploadId") or "")
    meta_path = sidecar(upload_id)
    if not meta_path.exists():
        raise ValueError(f"unknown uploadId {upload_id!r}")
    meta = json.loads(meta_path.read_text())
    blob = partial_bin(upload_id)
    size = blob.stat().st_size
    declared = int(meta.get("size") or 0)
    if declared and declared != size:
        raise ValueError(f"declared {declared} bytes but received {size}; upload incomplete")

    digest = hashlib.sha256()
    with blob.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    sha = digest.hexdigest()

    # Content-addressed so the same file sent twice costs one copy, and so the
    # agent can tell two uploads apart by path alone.
    stored = meta.get("stored") or safe_name(meta.get("name", ""))
    final = BASE / f"{sha[:16]}-{stored}"
    BASE.mkdir(parents=True, exist_ok=True)
    if final.exists():
        blob.unlink()
    else:
        shutil.move(str(blob), str(final))
    meta_path.unlink()
    log(f"commit {meta.get('name')}: {size} bytes -> {final}")
    return {
        "path": str(final),
        # The name is the CLIENT's, not the path's: `final.name` carries the
        # sha16 prefix and the sanitised form, and reporting that back is how
        # every client ended up showing a name the user never chose.
        "name": meta.get("name") or stored,
        "mime": meta["mime"],
        "bytes": size,
        "sha256": sha,
    }


def shared_name(path: Path) -> str:
    """The user-facing name of a stored file.

    Stored names are `<sha16>-<safe name>` (content-addressed, so the same file
    sent twice costs one copy). The sha prefix is a storage detail — reporting it
    back made every client caption a file with a name nobody chose, which is the
    bug the commit path already fixed. So strip it here too.
    """
    name = path.name
    head, sep, tail = name.partition("-")
    if sep and len(head) == 16 and all(c in "0123456789abcdef" for c in head) and tail:
        return tail
    return name


def stored_file(args: dict) -> Path:
    """Resolve a caller-supplied path, refusing anything outside the store.

    The store is the boundary on purpose. A prompt-injected agent must not be
    able to hand the phone `~/.ssh/id_ed25519` from the container: anything it
    wants to share, it copies into the attachments directory first, which is a
    visible act and the same directory the client already owns.
    """
    raw = str(args.get("path") or "").strip()
    if not raw:
        raise ValueError("path is required")
    path = Path(raw)
    if not inside_base(path):
        raise ValueError(f"{raw!r} is outside the attachments directory")
    if not path.is_file():
        raise ValueError(f"no such file: {raw}")
    return path


def tool_share(args: dict) -> dict:
    """Announce a file to the client: identity and size, never the bytes.

    This is what puts a card in the transcript. The client sees the tool call
    itself (see the core's `attachments::share_request`), so the VALUES here are
    mostly for the model's own confirmation; the client re-derives them from the
    call's arguments and then fetches the bytes with `attachment_read`.
    """
    path = share_source(args)
    name = str(args.get("name") or "").strip() or shared_name(path)
    size = path.stat().st_size
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    sha = digest.hexdigest()
    log(f"share {name}: {size} bytes at {path}")
    return {
        "path": str(path),
        "name": name,
        "mime": str(args.get("mime") or mime_for(path)),
        "bytes": size,
        "sha256": sha,
    }


def tool_read(args: dict) -> dict:
    """One window of a stored file, base64, for the client to assemble.

    Deliberately a TEXT payload rather than an embedded resource block: text is
    the one content shape goose forwards unchanged on every path, and the client
    needs the offsets and the digest alongside the bytes — which a resource block
    has no room for (goose drops its `_meta`).
    """
    path = stored_file(args)
    total = path.stat().st_size
    offset = int(args.get("offset") or 0)
    if offset < 0 or offset > total:
        raise ValueError(f"offset {offset} is outside 0..{total}")
    wanted = int(args.get("length") or 0)
    if wanted <= 0:
        wanted = MAX_READ
    length = min(wanted, MAX_READ, total - offset)
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read(length)
    return {
        "path": str(path),
        "name": str(args.get("name") or "").strip() or shared_name(path),
        "mime": str(args.get("mime") or mime_for(path)),
        "total": total,
        "offset": offset,
        "length": len(data),
        "sha256": str(args.get("sha256") or ""),
        "data": base64.b64encode(data).decode(),
    }


def tool_list(args: dict) -> dict:
    BASE.mkdir(parents=True, exist_ok=True)
    entries = []
    for path in sorted(BASE.iterdir()):
        if path.name.startswith(".") or not path.is_file():
            continue
        stat = path.stat()
        # The on-disk name is `<sha16>-<sanitised name>`; strip both so the agent
        # sees a name it can recognise. Only a listing hint -- the transcript's
        # own record (`commit`'s `name`) is the authority.
        short = re.sub(r"^[0-9a-f]{16}-", "", path.name)
        entries.append(
            {
                "path": str(path),
                "name": short,
                "bytes": stat.st_size,
                "mime": mime_for(path),
                "modified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime)),
            }
        )
    return {"count": len(entries), "uploads": entries, "directory": str(BASE)}


# ---------------------------------------------------------------------------
# Extraction -- text, docx, xlsx (stdlib), pdf (lazy pypdf)
# ---------------------------------------------------------------------------


def _read_zip_member(path: Path, member: str) -> bytes:
    with zipfile.ZipFile(path) as archive:
        return archive.read(member)


def docx_text(path: Path) -> str:
    """Word text via the stdlib: a .docx is a zip whose document.xml holds the runs."""
    root = ElementTree.fromstring(_read_zip_member(path, "word/document.xml"))
    lines = []
    for paragraph in root.iter(f"{W_NS}p"):
        text = "".join(node.text or "" for node in paragraph.iter(f"{W_NS}t"))
        lines.append(text)
    return "\n".join(lines)


def xlsx_text(path: Path, max_rows: int = 5000) -> str:
    """Sheet text via the stdlib: sharedStrings + each worksheet's rows."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.iter(f"{S_NS}si"):
                shared.append("".join(node.text or "" for node in item.iter(f"{S_NS}t")))
        sheets = sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        out: list[str] = []
        for sheet in sheets:
            out.append(f"## {sheet}")
            root = ElementTree.fromstring(archive.read(sheet))
            row_count = 0
            for row in root.iter(f"{S_NS}row"):
                if row_count >= max_rows:
                    out.append(f"[stopped at {max_rows} rows]")
                    break
                cells = []
                for cell in row.iter(f"{S_NS}c"):
                    kind = cell.get("t")
                    if kind == "s":
                        value = _cell_int(cell)
                        cells.append(shared[value] if 0 <= value < len(shared) else "")
                    elif kind == "inlineStr":
                        cells.append("".join(n.text or "" for n in cell.iter(f"{S_NS}t")))
                    else:
                        cells.append(_cell_text(cell))
                out.append("\t".join(cells))
                row_count += 1
    return "\n".join(out)


def _cell_text(cell: ElementTree.Element) -> str:
    value = cell.find(f"{S_NS}v")
    return value.text if value is not None and value.text else ""


def _cell_int(cell: ElementTree.Element) -> int:
    try:
        return int(_cell_text(cell))
    except (TypeError, ValueError):
        return -1


def pdf_text(path: Path, first_page: int, last_page: int) -> dict:
    """PDF text through the lazy `uv run --with pypdf` hop (rule 2).

    Deliberately a subprocess: resolving pypdf here means an unreachable PyPI is
    one failed tool result instead of a dead extension.
    """
    helper = Path(__file__).with_name("pdftext.py")
    command = [
        "uv", "run", "--quiet", "--no-project", "--with", "pypdf",
        "python", str(helper), str(path), str(first_page), str(last_page),
    ]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=PDF_TIMEOUT_S
        )
    except FileNotFoundError:
        return {"ok": False, "error": "uv is not on PATH, so the PDF extractor cannot be resolved"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"PDF extraction exceeded {PDF_TIMEOUT_S}s"}
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        hint = ""
        if "network was disabled" in done.stderr or "unsatisfiable" in done.stderr:
            hint = " (pypdf is not cached and PyPI is unreachable; warm it with: uv run --with pypdf python -c 'import pypdf')"
        return {"ok": False, "error": (detail[-1] if detail else "extractor failed") + hint}
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError:
        return {"ok": False, "error": "PDF extractor returned unparseable output"}


def cached_text(path: Path) -> str | None:
    """Previously extracted text for this file, if we already did the work.

    A large PDF costs many seconds in pypdf, and paging through a document means
    calling extract repeatedly -- so paying it once per file is the difference
    between "readable" and "unusable". Keyed on the filename, which is
    content-addressed (`<sha16>-<name>`), so a re-upload of different bytes cannot
    collide with this cache.
    """
    cached = CACHE / f"{path.stem}.txt"
    return cached.read_text(errors="replace") if cached.is_file() else None


def store_text(path: Path, text: str) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / f"{path.stem}.txt").write_text(text)


def tool_extract(args: dict) -> dict:
    raw_path = str(args.get("path") or "")
    if not raw_path:
        raise ValueError("path is required (use the path attachment_commit returned)")
    path = Path(raw_path)
    if not path.is_absolute():
        path = BASE / path
    if not inside_base(path):
        raise ValueError(f"{path} is outside {BASE}; only uploads are readable here")
    if not path.is_file():
        raise ValueError(f"no such file: {path}")

    offset = max(int(args.get("offset") or 0), 0)
    max_chars = max(int(args.get("maxChars") or DEFAULT_MAX_CHARS), 1)
    suffix = path.suffix.lower()
    note = ""

    if suffix == ".pdf":
        body = cached_text(path)
        if body is None:
            result = pdf_text(path, 1, 10_000)
            if not result.get("ok"):
                raise ValueError(
                    f"PDF text extraction unavailable: {result.get('error')}. "
                    "computercontroller__pdf_tool can extract text too, and "
                    "computercontroller__pdf_tool with operation=extract_images renders pages "
                    "as PNGs for the vision path."
                )
            body = result.get("text", "")
            page_count = result.get("pages", 0)
            if not body.strip():
                return {
                    "text": (
                        f"# {path.name} (application/pdf, {path.stat().st_size} bytes, {page_count} pages)\n\n"
                        "No text layer: this PDF is a scan (page images only). Extract the images with "
                        "computercontroller__pdf_tool (operation=extract_images) and read them with the "
                        "vision path."
                    ),
                    "truncated": False,
                    "chars": 0,
                }
            store_text(path, body)
            note = f", {page_count} pages"
        else:
            note = ", text from cache"
    elif suffix == ".docx":
        body = cached_text(path)
        if body is None:
            body = docx_text(path)
            store_text(path, body)
    elif suffix == ".xlsx":
        body = cached_text(path)
        if body is None:
            body = xlsx_text(path)
            store_text(path, body)
    else:
        raw = path.read_bytes()
        try:
            body = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(
                f"{path.name} is not UTF-8 text. Supported: text, .pdf, .docx, .xlsx. "
                "For anything else the agent should read the path with its own tools."
            ) from None

    total = len(body)
    window = body[offset : offset + max_chars]
    truncated = offset + len(window) < total
    header = (
        f"# {path.name} ({mime_for(path)}, {path.stat().st_size} bytes{note})\n"
        f"# characters {offset}..{offset + len(window)} of {total}\n\n"
    )
    footer = ""
    if truncated:
        footer = (
            f"\n\n[truncated: {total - offset - len(window)} characters remain. "
            f"Call attachment_extract again with offset={offset + len(window)} to continue.]"
        )
    return {
        "text": header + window + footer,
        "truncated": truncated,
        "chars": total,
        "nextOffset": offset + len(window) if truncated else None,
    }


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "attachment_begin",
        "description": (
            "Start receiving a file from the client. Returns an uploadId to pass to "
            "attachment_chunk. Uploads are chunked because a single message has transport "
            "ceilings; 8 MiB of raw bytes (about 10.7 MiB base64) per chunk is comfortable."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": (
                        "Original filename as the user's picker gave it. This is DISPLAY "
                        "metadata -- it is reported back verbatim by commit, so do not "
                        "sanitise it on the way in."
                    ),
                },
                "mime": {"type": "string", "description": "MIME type, if the client knows it."},
                "size": {"type": "integer", "description": "Total bytes, when known."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "attachment_chunk",
        "description": (
            "Append one base64 slice of an in-progress upload. `offset` must equal the number "
            "of bytes already received; the server refuses a mismatch rather than guessing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "uploadId": {"type": "string"},
                "offset": {"type": "integer"},
                "data": {"type": "string", "description": "Base64-encoded bytes."},
            },
            "required": ["uploadId", "offset", "data"],
        },
    },
    {
        "name": "attachment_commit",
        "description": (
            "Finish an upload. Returns the absolute path the file now lives at, plus its "
            "sha256 and size. Reference that path in the prompt (a resource_link with a "
            "file:// URI) and the agent can read it with its own tools."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"uploadId": {"type": "string"}},
            "required": ["uploadId"],
        },
    },
    {
        "name": "attachment_share",
        "description": (
            "Put a file from the attachments directory in front of the user, as a card in "
            "the chat with a download button. Use this instead of pasting a file:// link "
            "when you have produced a file for them. The BYTES are never sent "
            "with this call: the client fetches them on demand, so the conversation stays "
            "small and reopening the chat costs nothing. A file outside the attachments "
            "directory is COPIED IN automatically when its directory is one the operator "
            "listed in ATTACHMENTS_IMPORT_ROOTS (render output dirs, typically); "
            "anything else must be copied into the attachments directory first. "
            "Sharing an IMAGE is how you show the user a picture — do that instead "
            "of describing it in prose, and do NOT read_image it first: read_image "
            "loads the pixels into YOUR context (thousands of tokens per picture, so "
            "a handful exhausts the window) and shows the user nothing. One call per "
            "file is expected; a gallery of a dozen renders is a dozen calls."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path under the attachments directory, or under a configured import root (copied in)."},
                "name": {"type": "string", "description": "Name to show the user; defaults to the stored name."},
                "mime": {"type": "string", "description": "MIME type, if you know it."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "attachment_read",
        "description": (
            "Read one window of a stored file, base64-encoded. Clients use this to download "
            "a shared file in chunks; `offset` continues where the previous call stopped and "
            "`total` says when you are done. Not for the model to call on large files — use "
            "attachment_extract for text, and never for showing a picture (that is "
            "attachment_share; this returns bytes into YOUR context instead of a card). "
            "STORE ONLY: this never reads an arbitrary path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path under the attachments directory (the value attachment_share returned)."},
                "offset": {"type": "integer", "description": "Byte offset to start at (default 0)."},
                "length": {"type": "integer", "description": "Bytes wanted; capped by the server."},
                "name": {"type": "string"},
                "mime": {"type": "string"},
                "sha256": {"type": "string", "description": "Expected digest, echoed back when known."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "attachment_list",
        "description": "List files already uploaded to the attachments directory.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "attachment_extract",
        "description": (
            "Extract text from an uploaded file. Handles PDF (text layer), .docx and .xlsx, "
            "and any UTF-8 text format. Returns a character window so a long document can be "
            "read in pieces: pass offset to continue where the previous call stopped. An "
            "empty PDF result means it is a scan, not that extraction failed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path, or a filename in the attachments directory."},
                "offset": {"type": "integer", "description": "Start character offset (default 0)."},
                "maxChars": {"type": "integer", "description": f"Window size (default {DEFAULT_MAX_CHARS})."},
            },
            "required": ["path"],
        },
    },
]

HANDLERS = {
    "attachment_begin": tool_begin,
    "attachment_chunk": tool_chunk,
    "attachment_commit": tool_commit,
    "attachment_list": tool_list,
    "attachment_extract": tool_extract,
    "attachment_share": tool_share,
    "attachment_read": tool_read,
}


def call_tool(name: str, args: dict) -> dict:
    """Run one tool, turning a refusal into a tool error the model can read.

    A raise here becomes `isError: true` with the message in the content -- not a
    JSON-RPC error, because the model needs to see WHY (rule 4).
    """
    handler = HANDLERS.get(name)
    if handler is None:
        return {"content": [{"type": "text", "text": f"unknown tool {name!r}"}], "isError": True}
    try:
        result = handler(args or {})
    except Exception as error:  # noqa: BLE001 - every failure becomes a readable result
        return {"content": [{"type": "text", "text": f"{type(error).__name__}: {error}"}], "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(result)}], "isError": False}


# ---------------------------------------------------------------------------
# JSON-RPC over stdio
# ---------------------------------------------------------------------------


def handle(request: dict) -> dict | None:
    method = request.get("method")
    request_id = request.get("id")
    params = request.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "attachments-mcp", "version": VERSION},
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None  # notification: no reply, ever
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        result = call_tool(params.get("name", ""), params.get("arguments") or {})
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if request_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    PARTIAL.mkdir(parents=True, exist_ok=True)
    log(f"attachments-mcp {VERSION} ready; uploads land in {BASE} (max {MAX_BYTES} bytes)")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            log(f"dropping unparseable frame: {line[:120]!r}")
            continue
        reply = handle(request)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
