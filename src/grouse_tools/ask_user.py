"""ask_user — a model-callable clarifying question rendered by the client's elicitation form.

Goose's agent has no built-in "ask the user to pick" tool, but its MCP client turns a server's
`elicitation/create` request into the same ACP form the Grouse clients render. That makes this
an MCP-only feature: one tool over the existing grouse-tools server, no goose patch.

The schema is the form Grouse already knows: a root `title`/`description` (the header and the
question) and one `oneOf` string property whose `const` is the selected label. Grouse sends
the chosen `const` back as `content.choice`; decline and cancel arrive as their own actions.

One transport detail: goose's typed MCP schema keeps `const` and `title` on `oneOf` entries but
not per-option `description` (rmcp's ConstTitle has only those two fields). When an option has
a description we append it to its title so it is not lost on the way to the phone.
"""

from __future__ import annotations

import json

from mcp_http import ClientRequestError, ClientRequestTimeout

TOOL_NAME = "ask_user"

TOOL = {
    "name": TOOL_NAME,
    "description": (
        "Ask the user a clarifying question with 2 to 5 selectable options. Use this when a "
        "choice is genuinely the user's or the request is ambiguous enough that guessing "
        "would be wrong; the client shows a picker and returns the chosen label. Put the "
        "recommended option first and say so in its description when there is one. Do not "
        "use it for questions you can answer from your own tools or memory. Returns "
        "'The user chose: <label>', or a declined/cancelled/unanswered notice."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The question to show above the choices.",
            },
            "header": {
                "type": "string",
                "description": "Optional short title for the form (e.g. 'Framework').",
            },
            "options": {
                "type": "array",
                "minItems": 2,
                "maxItems": 5,
                "description": "Two to five choices; the user selects exactly one.",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {
                            "type": "string",
                            "description": "Short text shown on the choice and returned when picked.",
                        },
                        "description": {
                            "type": "string",
                            "description": "Optional explanation of this choice.",
                        },
                    },
                    "required": ["label"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["question", "options"],
        "additionalProperties": False,
    },
    "annotations": {
        "title": "Ask User",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
}


def _text(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def normalize_params(arguments: dict) -> tuple[str, str, list[dict]]:
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    question = arguments.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be a non-empty string")
    header = arguments.get("header")
    if header is not None and not isinstance(header, str):
        raise ValueError("header must be a string")
    header = (header or "").strip() or "Question"

    options = arguments.get("options")
    if not isinstance(options, list) or not (2 <= len(options) <= 5):
        raise ValueError("options must be a list of 2 to 5 choices")
    normalized = []
    seen = set()
    for index, option in enumerate(options):
        if not isinstance(option, dict):
            raise ValueError(f"options[{index}] must be an object")
        label = option.get("label")
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"options[{index}].label must be a non-empty string")
        label = label.strip()
        if label in seen:
            raise ValueError(f"duplicate option label: {label!r}")
        seen.add(label)
        description = option.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError(f"options[{index}].description must be a string")
        description = (description or "").strip()
        normalized.append({"label": label, "description": description or None})
    return question.strip(), header, normalized


def build_schema(question: str, header: str, options: list[dict]) -> dict:
    choices = []
    for option in options:
        label = option["label"]
        description = option.get("description")
        title = f"{label} — {description}" if description else label
        choices.append({"const": label, "title": title})
    return {
        "type": "object",
        "title": header,
        "description": question,
        "properties": {
            "choice": {
                "type": "string",
                "title": "Your answer",
                "oneOf": choices,
            }
        },
        "required": ["choice"],
    }


def describe_outcome(result: dict) -> str:
    action = result.get("action") if isinstance(result, dict) else None
    if action == "accept":
        content = result.get("content")
        choice = content.get("choice") if isinstance(content, dict) else None
        if isinstance(choice, str):
            return f"The user chose: {choice}"
        return f"The user answered with: {json.dumps(content, ensure_ascii=False)}"
    if action == "decline":
        return "The user declined to answer."
    if action == "cancel":
        return "The user cancelled the question."
    return f"The user gave an unrecognized answer: {json.dumps(result, ensure_ascii=False)}"


def call_tool(arguments: dict, ctx=None, meta: dict | None = None) -> dict:
    question, header, options = normalize_params(arguments or {})
    if ctx is None:
        return _text(
            "ask_user needs an interactive MCP client that supports form elicitation; "
            "ask the user the question in plain text instead.",
            error=True,
        )
    if not ctx.supports_form_elicitation():
        return _text(
            "The connected client does not support form elicitation; ask the user the "
            "question in plain text instead.",
            error=True,
        )

    schema = build_schema(question, header, options)
    params = {"mode": "form", "message": question, "requestedSchema": schema}
    if isinstance(meta, dict) and meta:
        # goose correlates an elicitation with its in-flight tool call through this echo
        # (agent-tool-call-request-id); dropping it breaks concurrent calls on one connection.
        params["_meta"] = dict(meta)

    try:
        outcome = ctx.request("elicitation/create", params)
    except ClientRequestTimeout as exc:
        return _text(
            f"The user did not answer in time ({exc}). Continue without their answer or "
            "ask them again in text.",
            error=False,
        )
    except ClientRequestError as exc:
        return _text(f"The question could not be shown to the user: {exc}", error=True)
    return _text(describe_outcome(outcome))
