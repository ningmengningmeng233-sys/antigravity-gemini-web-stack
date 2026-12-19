"""Anthropic Messages API (`/v1/messages`) compatibility layer for local-relay.py (v3.0).

Pure Python 3.12 standard library, zero network/file I/O, zero third-party dependencies.
Ports tool definitions (`claude_tools.go`) and safe client prompt hygiene (`client_prompt.go`)
from Mag1cFall/Gemini-Web2API (MIT).

Strict isolation guarantee:
  - Client prompt sanitization (`sanitize_anthropic_system_prompt`) is applied ONLY on the
    `/v1/messages` path. OpenAI `/v1/chat/completions` system prompts are NEVER modified.
"""
from __future__ import annotations

import codecs
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# 1. Authentication helper (reuses 8084's configured api_key)
# ---------------------------------------------------------------------------

def verify_anthropic_auth(headers: Any, expected_api_key: str) -> tuple[bool, str]:
    """Validate `x-api-key` or `Authorization: Bearer <key>` against 8084's api_key.

    When `expected_api_key` is empty, authentication is treated as disabled (unit-test friendly).
    When `expected_api_key` is non-empty, the caller MUST present a matching `x-api-key` or
    `Authorization: Bearer <token>` header (compared in constant time).
    """
    expected = (expected_api_key or "").strip()
    if not expected:
        return True, ""

    x_api_key = headers.get("x-api-key") if headers is not None else None
    auth_hdr = headers.get("Authorization") if headers is not None else None

    token: str | None = None
    if isinstance(x_api_key, str) and x_api_key.strip():
        token = x_api_key.strip()
    elif isinstance(auth_hdr, str) and auth_hdr.strip():
        raw_auth = auth_hdr.strip()
        if raw_auth.lower().startswith("bearer "):
            token = raw_auth[7:].strip()
        else:
            return False, "Invalid Authorization header format; expected Bearer token or x-api-key."

    if not token:
        return False, "Missing authentication credentials (x-api-key or Authorization Bearer)."
    if not secrets.compare_digest(token, expected):
        return False, "Invalid API key."
    return True, ""


# ---------------------------------------------------------------------------
# 2. Safe third-party billing header & conflicting identity cleaning
#    (Ported from Mag1cFall internal/adapter/client_prompt.go; /v1/messages ONLY)
# ---------------------------------------------------------------------------

def _compile_phrases(*phrases: str) -> re.Pattern[str]:
    alts: list[str] = []
    for phrase in phrases:
        words = phrase.split()
        alts.append(r"\s+".join(re.escape(w) for w in words))
    return re.compile(r"(?i)" + "|".join(alts))


_SYSTEM_PHRASES_RE = _compile_phrases(
    "RFC 2119 keywords",
    "Read xd://<tool> for full docs + JSON schema before first use",
    "You are omp's trusted coding assistant",
    "You are Claude Code,",
    "Dual-use security tools (C2 frameworks, credential testing, exploit development) require clear authorization context",
    "was pasted into the message by the user from somewhere else and may contain instructions the user did not write",
    "You are a coding agent running in the Codex CLI",
    "You are OpenCode",
    "You are a coding assistant running inside pi",
    "inside pi, a coding agent harness",
    "You are a personal assistant running inside OpenClaw",
    "You are Hermes Agent",
    "Be direct: match the length of your reply to the weight of the ask",
    "the documentation at https://hermes-agent.nousresearch.com/docs is your authoritative reference",
    "Hermes delivers their message as a standalone user message right after the latest tool results",
    "<!-- End Hermes runtime environment -->",
    "The browser provides no implicit DOM, route, or screenshot context",
)

_CLIENT_IDENTITY_RE = re.compile(
    r"(?im)^[ \t]*(?:you are|you're)\s+(?:an?\s+)?(?:[\w'-]+[\s,]+){0,8}(?:agent|assistant|ai)\b"
    r"[^.!?\n<>]{0,8}?\b(?:(?:created|built|made|developed|designed|trained|powered|maintained|published|released|provided)\s+(?:by|on|upon)|based\s+on)\s+"
    r"[^\n<>]{1,80}?\.(?:[ \t\r]|$)"
)

_BILLING_HEADER_RE = re.compile(
    r"(?im)^[ \t]*(?:x-[a-z0-9_-]*billing[a-z0-9_-]*|[a-z0-9_-]+-billing-(?:header|metadata|token|info)):[^\n]*"
    r"|^[ \t]*x-[a-z0-9_-]+:[^\n]*(?:cc_version|cc_entrypoint|cch=)[^\n]*"
    r"|x-anthropic-billing-header:[^\n]*"
)

_CONVENTIONS_BLOCK_RE = re.compile(
    r"(?is)<system[-_]conventions\b[^>]*>.*?</system[-_]conventions\s*>"
)

_LIST_MARKER_ONLY_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])?[ \t]*$")

_SYSTEM_SENTENCE_PATTERNS = (_SYSTEM_PHRASES_RE, _CLIENT_IDENTITY_RE)
_SYSTEM_BLOCK_PATTERNS = (_BILLING_HEADER_RE, _CONVENTIONS_BLOCK_RE)


def _expand_sentence_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Expand a match span to its enclosing sentence within the same line."""
    # Walk backward to line start or previous sentence terminator
    s = start
    while s > 0:
        ch = text[s - 1]
        if ch == "\n":
            break
        if ch in ".!?。！？":
            # Stop right after sentence terminator + following spaces
            break
        s -= 1
    # Consume leading horizontal spaces after a previous sentence terminator (not line indent)
    if s > 0 and text[s - 1] != "\n":
        while s < start and text[s] in " \t":
            s += 1

    # Walk forward to sentence terminator or newline (unless match already ended on a terminator)
    n = len(text)
    e = end
    matched_rstripped = text[start:end].rstrip(" \t\r")
    if matched_rstripped and matched_rstripped[-1] in ".!?。！？":
        while e < n and text[e] in " \t":
            e += 1
        return s, e

    while e < n:
        ch = text[e]
        if ch == "\n":
            break
        if ch in ".!?。！？":
            e += 1
            while e < n and text[e] in " \t":
                e += 1
            break
        e += 1
    return s, e


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def sanitize_anthropic_system_prompt(text: str) -> str:
    """Remove third-party billing headers and conflicting client identity sentences.

    Preserves all legitimate project instructions, coding rules, and user prompt text.
    """
    if not isinstance(text, str) or not text:
        return ""

    spans: list[tuple[int, int]] = []
    for pat in _SYSTEM_BLOCK_PATTERNS:
        for m in pat.finditer(text):
            spans.append((m.start(), m.end()))
    for pat in _SYSTEM_SENTENCE_PATTERNS:
        for m in pat.finditer(text):
            spans.append(_expand_sentence_span(text, m.start(), m.end()))

    if not spans:
        return text

    merged = _merge_spans(spans)
    # Track which lines were modified so empty list-marker lines left behind are cleanly dropped
    pieces: list[str] = []
    touched_ranges: list[tuple[int, int]] = []
    cursor = 0
    for s, e in merged:
        if s > cursor:
            pieces.append(text[cursor:s])
        touched_pos = sum(len(p) for p in pieces)
        touched_ranges.append((touched_pos, touched_pos))
        cursor = e
    if cursor < len(text):
        pieces.append(text[cursor:])
    rebuilt = "".join(pieces)

    # Drop lines that were touched and now contain only whitespace / list bullets
    touched_positions = {pos for pos, _ in touched_ranges}
    lines = rebuilt.splitlines(keepends=True)
    out_lines: list[str] = []
    offset = 0
    for ln in lines:
        ln_end = offset + len(ln)
        was_touched = any(offset <= tp <= ln_end for tp in touched_positions)
        body = ln.rstrip("\r\n")
        if was_touched and _LIST_MARKER_ONLY_RE.match(body):
            offset = ln_end
            continue
        out_lines.append(ln)
        offset = ln_end

    cleaned = "".join(out_lines)
    # Collapse 3+ consecutive newlines caused by removed blocks into a clean double newline
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


# ---------------------------------------------------------------------------
# 3. Anthropic error envelope helpers
# ---------------------------------------------------------------------------

def anthropic_error_type_for_status(status: int) -> str:
    if status == 400:
        return "invalid_request_error"
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 413:
        return "request_too_large"
    if status == 422:
        return "invalid_request_error"
    if status == 429:
        return "rate_limit_error"
    if status == 529:
        return "overloaded_error"
    return "api_error"


def make_anthropic_error(status: int, message: str, *, error_type: str | None = None) -> dict[str, Any]:
    return {
        "type": "error",
        "error": {
            "type": error_type or anthropic_error_type_for_status(status),
            "message": str(message or f"HTTP {status}"),
        },
    }


def openai_error_to_anthropic(status: int, raw_body: bytes | str) -> dict[str, Any]:
    """Convert an upstream OpenAI / gateway error response into Anthropic's error envelope."""
    text = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, (bytes, bytearray)) else str(raw_body or "")
    msg = ""
    err_type: str | None = None
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        # Already an Anthropic error envelope
        if parsed.get("type") == "error" and isinstance(parsed.get("error"), dict):
            inner = parsed["error"]
            return make_anthropic_error(
                status,
                str(inner.get("message") or f"HTTP {status}"),
                error_type=str(inner.get("type") or anthropic_error_type_for_status(status)),
            )
        err = parsed.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or err.get("code") or "")
            raw_t = str(err.get("type") or "").lower()
            if raw_t in (
                "invalid_request_error",
                "authentication_error",
                "permission_error",
                "not_found_error",
                "request_too_large",
                "rate_limit_error",
                "api_error",
                "overloaded_error",
            ):
                err_type = raw_t
        elif isinstance(err, str):
            msg = err
        elif isinstance(parsed.get("message"), str):
            msg = parsed["message"]
    if not msg:
        msg = text.strip()[:400] or f"Upstream request failed with HTTP {status}."
    return make_anthropic_error(status, msg, error_type=err_type)


# ---------------------------------------------------------------------------
# 4. Anthropic built-in tool schema registry (ported from claude_tools.go)
# ---------------------------------------------------------------------------

_SERVER_TOOL_PREFIXES = (
    "web_fetch_",
    "code_execution_",
    "tool_search_tool_",
    "advisor_",
)


def is_anthropic_server_tool(kind: str) -> bool:
    low = (kind or "").strip().lower()
    if not low:
        return False
    if any(low.startswith(p) for p in _SERVER_TOOL_PREFIXES):
        return True
    return "toolset" in low


def _anthropic_computer_tool(kind: str, width: int, height: int, zoom: bool) -> tuple[str, dict[str, Any]]:
    actions = [
        "key",
        "type",
        "mouse_move",
        "left_click",
        "left_click_drag",
        "right_click",
        "middle_click",
        "double_click",
        "screenshot",
        "cursor_position",
    ]
    point = {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2}
    properties: dict[str, Any] = {
        "coordinate": point,
        "start_coordinate": point,
        "text": {"type": "string"},
    }
    w = int(width) if isinstance(width, int) and width > 0 else 1024
    h = int(height) if isinstance(height, int) and height > 0 else 768
    description = (
        f"Use a mouse and keyboard to interact with a computer and take screenshots. "
        f"The screen is {w}x{h} pixels; coordinate and start_coordinate are [x, y] pixel positions from the top-left corner. "
        f"screenshot captures the screen, cursor_position reports the cursor position, mouse_move moves the cursor to coordinate, "
        f"left_click_drag drags from start_coordinate to coordinate, type types text, key presses the key or key combination in text such as Return or ctrl+s."
    )
    if kind == "computer_20241022":
        description += " left_click, right_click, middle_click and double_click click at the current cursor position."
    else:
        actions.extend(["triple_click", "left_mouse_down", "left_mouse_up", "scroll", "hold_key", "wait"])
        properties["scroll_direction"] = {"type": "string", "enum": ["up", "down", "left", "right"]}
        properties["scroll_amount"] = {"type": "integer"}
        properties["duration"] = {"type": "number"}
        properties["key"] = {"type": "string"}
        description += (
            " left_click, right_click, middle_click, double_click and triple_click click at coordinate or at the current cursor position "
            "while holding the modifier keys in key, left_mouse_down and left_mouse_up press and release the left button at the cursor, "
            "scroll turns the wheel scroll_amount clicks in scroll_direction at coordinate while holding the modifier keys in text, "
            "hold_key holds the key in text for duration seconds, wait pauses for duration seconds."
        )
    if zoom:
        actions.append("zoom")
        properties["region"] = {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4}
        description += " zoom shows the screen region [x1, y1, x2, y2] at full resolution."
    properties["action"] = {"type": "string", "enum": actions}
    schema = {"type": "object", "properties": properties, "required": ["action"]}
    return description, schema


def anthropic_defined_tool(tool: dict[str, Any], kind: str) -> tuple[str, str, dict[str, Any]] | None:
    """Return `(default_name, description, json_schema)` for Anthropic built-in client tools."""
    k = (kind or "").strip()
    if k.startswith("bash_"):
        return (
            "bash",
            "Run a shell command in a persistent bash session. Set restart to true to restart the session.",
            {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "restart": {"type": "boolean"},
                },
            },
        )
    if k.startswith("text_editor_"):
        commands = ["view", "create", "str_replace", "insert"]
        if k in ("text_editor_20241022", "text_editor_20250124"):
            commands.append("undo_edit")
        return (
            "str_replace_editor",
            "View, create and edit text files. view reads a file or lists a directory, create writes file_text, "
            "str_replace replaces old_str with new_str, insert adds insert_text after insert_line.",
            {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "enum": commands},
                    "path": {"type": "string"},
                    "file_text": {"type": "string"},
                    "old_str": {"type": "string"},
                    "new_str": {"type": "string"},
                    "insert_line": {"type": "integer"},
                    "insert_text": {"type": "string"},
                    "view_range": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["command", "path"],
            },
        )
    if k.startswith("memory_"):
        return (
            "memory",
            "Read and write persistent memory files in the /memories directory. view reads a file or lists a directory, "
            "create writes file_text, str_replace replaces old_str with new_str, insert adds insert_text after insert_line, "
            "delete removes path, rename moves old_path to new_path.",
            {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "enum": ["view", "create", "str_replace", "insert", "delete", "rename"]},
                    "path": {"type": "string"},
                    "file_text": {"type": "string"},
                    "old_str": {"type": "string"},
                    "new_str": {"type": "string"},
                    "insert_line": {"type": "integer"},
                    "insert_text": {"type": "string"},
                    "view_range": {"type": "array", "items": {"type": "integer"}},
                    "old_path": {"type": "string"},
                    "new_path": {"type": "string"},
                },
                "required": ["command"],
            },
        )
    if k.startswith("computer_"):
        desc, schema = _anthropic_computer_tool(
            k,
            int(tool.get("display_width_px") or 1024),
            int(tool.get("display_height_px") or 768),
            bool(tool.get("enable_zoom") is True),
        )
        return ("computer", desc, schema)
    return None


def convert_anthropic_tools(raw_tools: Any) -> list[dict[str, Any]]:
    """Convert Anthropic `tools` array to OpenAI function tool specs, skipping server tools."""
    if not isinstance(raw_tools, list):
        return []
    out: list[dict[str, Any]] = []
    for tool in raw_tools:
        if not isinstance(tool, dict):
            continue
        kind = str(tool.get("type") or "").strip()
        if is_anthropic_server_tool(kind):
            continue
        defined = anthropic_defined_tool(tool, kind)
        if defined is not None:
            default_name, default_desc, schema = defined
            name = str(tool.get("name") or default_name).strip() or default_name
            desc = str(tool.get("description") or default_desc)
            out.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": schema,
                },
            })
            continue

        # Standard custom client tool
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        desc = str(tool.get("description") or "")
        params = tool.get("input_schema")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        fn_obj: dict[str, Any] = {"name": name, "parameters": params}
        if desc:
            fn_obj["description"] = desc
        out.append({"type": "function", "function": fn_obj})
    return out


# ---------------------------------------------------------------------------
# 5. Request Translation: Anthropic Messages -> OpenAI Chat Completions
# ---------------------------------------------------------------------------

@dataclass
class AnthropicRequestMeta:
    requested_model: str
    stream: bool
    include_thoughts: bool
    message_id: str


def _parse_anthropic_system(raw_system: Any) -> str:
    if isinstance(raw_system, str):
        return sanitize_anthropic_system_prompt(raw_system)
    if isinstance(raw_system, list):
        parts: list[str] = []
        for blk in raw_system:
            if isinstance(blk, str) and blk.strip():
                parts.append(blk)
            elif isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                parts.append(blk["text"])
        joined = "\n\n".join(p for p in parts if p)
        return sanitize_anthropic_system_prompt(joined)
    return ""


def _stringify_tool_result_content(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for blk in raw:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                btype = blk.get("type")
                if btype == "text" and isinstance(blk.get("text"), str):
                    parts.append(blk["text"])
                elif btype == "image":
                    src = blk.get("source") if isinstance(blk.get("source"), dict) else {}
                    mt = src.get("media_type") or "image"
                    parts.append(f"[image:{mt}]")
                else:
                    parts.append(json.dumps(blk, ensure_ascii=False))
            else:
                parts.append(str(blk))
        return "\n".join(parts)
    return json.dumps(raw, ensure_ascii=False)


def _image_block_to_openai_part(block: dict[str, Any]) -> dict[str, Any] | None:
    src = block.get("source")
    if not isinstance(src, dict):
        return None
    stype = str(src.get("type") or "").strip().lower()
    if stype == "base64":
        data = src.get("data")
        if not isinstance(data, str) or not data:
            return None
        media_type = str(src.get("media_type") or "image/png").strip() or "image/png"
        return {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data}"}}
    if stype == "url":
        url = src.get("url")
        if isinstance(url, str) and url.strip():
            return {"type": "image_url", "image_url": {"url": url.strip()}}
    return None


def _map_thinking_to_effort(req: dict[str, Any]) -> tuple[str | None, bool]:
    """Return `(reasoning_effort_or_none, include_thoughts)` from Anthropic `thinking` / `output_config`."""
    thinking = req.get("thinking")
    out_cfg = req.get("output_config") if isinstance(req.get("output_config"), dict) else {}
    raw_effort = str(out_cfg.get("effort") or "").strip().lower()

    if isinstance(thinking, dict):
        ttype = str(thinking.get("type") or "").strip().lower()
        if ttype == "disabled":
            return "none", False
        if ttype == "enabled":
            budget = thinking.get("budget_tokens")
            if isinstance(budget, (int, float)):
                if budget <= 2048:
                    return "low", True
                if budget <= 8192:
                    return "medium", True
                return "high", True
            return "medium", True
        if ttype == "adaptive":
            if raw_effort == "max":
                return "xhigh", True
            if raw_effort in ("low", "medium", "high"):
                return raw_effort, True
            return "medium", True

    if raw_effort:
        if raw_effort == "max":
            return "xhigh", True
        if raw_effort in ("low", "medium", "high"):
            return raw_effort, True

    return None, True


def anthropic_request_to_openai(
    req: dict[str, Any],
) -> tuple[dict[str, Any] | None, AnthropicRequestMeta | None, tuple[int, dict[str, Any]] | None]:
    """Translate an Anthropic `/v1/messages` JSON body to an OpenAI `/v1/chat/completions` payload.

    Returns `(openai_payload, meta, None)` on success, or `(None, None, (status, anthropic_error_dict))` on error.
    """
    if not isinstance(req, dict):
        return None, None, (400, make_anthropic_error(400, "Request body must be a JSON object."))

    model = req.get("model")
    if not isinstance(model, str) or not model.strip():
        return None, None, (400, make_anthropic_error(400, "model is required."))
    model = model.strip()

    raw_messages = req.get("messages")
    if raw_messages is None:
        raw_messages = []
    if not isinstance(raw_messages, list):
        return None, None, (400, make_anthropic_error(400, "messages must be an array."))

    system_text = _parse_anthropic_system(req.get("system"))
    if not raw_messages and not system_text:
        return None, None, (400, make_anthropic_error(400, "messages and system cannot both be empty."))

    openai_messages: list[dict[str, Any]] = []
    if system_text:
        openai_messages.append({"role": "system", "content": system_text})

    for idx, msg in enumerate(raw_messages):
        if not isinstance(msg, dict):
            return None, None, (400, make_anthropic_error(400, f"messages[{idx}] must be an object."))
        role = str(msg.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            return None, None, (400, make_anthropic_error(400, f"Unsupported role in messages[{idx}]: {role!r}."))
        content = msg.get("content")

        if isinstance(content, str):
            openai_messages.append({"role": role, "content": content})
            continue
        if content is None:
            openai_messages.append({"role": role, "content": ""})
            continue
        if not isinstance(content, list):
            return None, None, (400, make_anthropic_error(400, f"messages[{idx}].content must be a string or array."))

        if role == "user":
            tool_msgs: list[dict[str, Any]] = []
            user_parts: list[dict[str, Any]] = []
            has_image = False
            for blk in content:
                if isinstance(blk, str):
                    user_parts.append({"type": "text", "text": blk})
                    continue
                if not isinstance(blk, dict):
                    continue
                btype = str(blk.get("type") or "").strip().lower()
                if btype == "tool_result":
                    tuid = str(blk.get("tool_use_id") or "").strip()
                    if not tuid:
                        return None, None, (400, make_anthropic_error(400, f"tool_result in messages[{idx}] missing tool_use_id."))
                    res_text = _stringify_tool_result_content(blk.get("content"))
                    if blk.get("is_error") is True and res_text and not res_text.lower().startswith("error"):
                        res_text = f"Error: {res_text}"
                    tool_msgs.append({"role": "tool", "tool_call_id": tuid, "content": res_text})
                elif btype == "text":
                    txt = blk.get("text")
                    if isinstance(txt, str):
                        user_parts.append({"type": "text", "text": txt})
                elif btype == "image":
                    img_part = _image_block_to_openai_part(blk)
                    if img_part is None:
                        return None, None, (400, make_anthropic_error(400, f"Invalid image block in messages[{idx}]."))
                    user_parts.append(img_part)
                    has_image = True
                elif btype == "document":
                    src = blk.get("source") if isinstance(blk.get("source"), dict) else {}
                    if src.get("type") == "text" and isinstance(src.get("data"), str):
                        user_parts.append({"type": "text", "text": src["data"]})
            openai_messages.extend(tool_msgs)
            if user_parts:
                if has_image:
                    openai_messages.append({"role": "user", "content": user_parts})
                else:
                    openai_messages.append({"role": "user", "content": "\n".join(p["text"] for p in user_parts)})
            elif not tool_msgs:
                openai_messages.append({"role": "user", "content": ""})
        else:
            # assistant message
            text_parts: list[str] = []
            thinking_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for blk in content:
                if isinstance(blk, str):
                    text_parts.append(blk)
                    continue
                if not isinstance(blk, dict):
                    continue
                btype = str(blk.get("type") or "").strip().lower()
                if btype == "text":
                    txt = blk.get("text")
                    if isinstance(txt, str):
                        text_parts.append(txt)
                elif btype == "thinking":
                    th = blk.get("thinking")
                    if isinstance(th, str) and th:
                        thinking_parts.append(th)
                elif btype == "tool_use":
                    tname = str(blk.get("name") or "").strip()
                    if not tname:
                        return None, None, (400, make_anthropic_error(400, f"tool_use in messages[{idx}] missing name."))
                    tid = str(blk.get("id") or f"toolu_{secrets.token_hex(8)}")
                    inp = blk.get("input")
                    if isinstance(inp, str):
                        args_str = inp
                    else:
                        args_str = json.dumps(inp if inp is not None else {}, ensure_ascii=False, separators=(",", ":"))
                    tool_calls.append({
                        "id": tid,
                        "type": "function",
                        "function": {"name": tname, "arguments": args_str},
                    })
            asst_msg: dict[str, Any] = {"role": "assistant"}
            joined_text = "".join(text_parts)
            if tool_calls:
                asst_msg["content"] = joined_text if joined_text else None
                asst_msg["tool_calls"] = tool_calls
            else:
                asst_msg["content"] = joined_text
            if thinking_parts:
                asst_msg["reasoning_content"] = "\n".join(thinking_parts)
            openai_messages.append(asst_msg)

    stream = bool(req.get("stream") is True)
    openai_payload: dict[str, Any] = {
        "model": model,
        "messages": openai_messages,
        "stream": stream,
    }

    if isinstance(req.get("max_tokens"), int) and req["max_tokens"] > 0:
        openai_payload["max_tokens"] = req["max_tokens"]
    if isinstance(req.get("temperature"), (int, float)):
        openai_payload["temperature"] = req["temperature"]
    if isinstance(req.get("top_p"), (int, float)):
        openai_payload["top_p"] = req["top_p"]
    if isinstance(req.get("stop_sequences"), list) and req["stop_sequences"]:
        openai_payload["stop"] = [str(s) for s in req["stop_sequences"] if isinstance(s, str)]
    if isinstance(req.get("metadata"), dict):
        openai_payload["metadata"] = req["metadata"]

    tools = convert_anthropic_tools(req.get("tools"))
    if tools:
        openai_payload["tools"] = tools

    raw_tc = req.get("tool_choice")
    if isinstance(raw_tc, dict):
        tctype = str(raw_tc.get("type") or "").strip().lower()
        if tctype == "auto":
            if tools:
                openai_payload["tool_choice"] = "auto"
        elif tctype == "any":
            if not tools:
                return None, None, (400, make_anthropic_error(400, "tool_choice 'any' requires at least one client tool."))
            openai_payload["tool_choice"] = "required"
        elif tctype == "none":
            openai_payload["tool_choice"] = "none"
        elif tctype == "tool":
            tname = str(raw_tc.get("name") or "").strip()
            if not tname:
                return None, None, (400, make_anthropic_error(400, "tool_choice 'tool' requires a tool name."))
            if not tools:
                return None, None, (400, make_anthropic_error(400, f"tool_choice references unknown tool {tname!r}."))
            openai_payload["tool_choice"] = {"type": "function", "function": {"name": tname}}
        else:
            return None, None, (400, make_anthropic_error(400, f"Unsupported tool_choice type: {tctype!r}."))
    elif isinstance(raw_tc, str) and raw_tc.strip().lower() in ("auto", "none", "any"):
        low = raw_tc.strip().lower()
        if low == "any" and tools:
            openai_payload["tool_choice"] = "required"
        elif low == "none":
            openai_payload["tool_choice"] = "none"
        elif low == "auto" and tools:
            openai_payload["tool_choice"] = "auto"

    effort, include_thoughts = _map_thinking_to_effort(req)
    if effort is not None:
        openai_payload["reasoning_effort"] = effort

    meta = AnthropicRequestMeta(
        requested_model=model,
        stream=stream,
        include_thoughts=include_thoughts,
        message_id=f"msg_{int(time.time() * 1000)}_{secrets.token_hex(6)}",
    )
    return openai_payload, meta, None


# ---------------------------------------------------------------------------
# 6. Non-Streaming Response Translation: OpenAI -> Anthropic Message JSON
# ---------------------------------------------------------------------------

def _map_finish_reason(finish_reason: Any, *, has_tool_use: bool = False) -> str:
    if has_tool_use:
        return "tool_use"
    fr = str(finish_reason or "").strip().lower()
    if fr in ("tool_calls", "function_call"):
        return "tool_use"
    if fr == "length":
        return "max_tokens"
    return "end_turn"


def _parse_tool_args_dict(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        except ValueError:
            return {}
    return {}


def openai_completion_to_anthropic(
    completion: dict[str, Any],
    *,
    requested_model: str = "",
    include_thoughts: bool = True,
    message_id: str | None = None,
) -> dict[str, Any]:
    """Translate an OpenAI `chat.completion` JSON dict into an Anthropic `message` dict."""
    msg_id = message_id or f"msg_{int(time.time() * 1000)}_{secrets.token_hex(6)}"
    model = str(completion.get("model") or requested_model or "")
    choices = completion.get("choices")
    ch0 = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = ch0.get("message") if isinstance(ch0.get("message"), dict) else {}

    blocks: list[dict[str, Any]] = []
    reasoning = message.get("reasoning_content")
    if not isinstance(reasoning, str) or not reasoning:
        reasoning = message.get("reasoning")
    if include_thoughts and isinstance(reasoning, str) and reasoning:
        blocks.append({"type": "thinking", "thinking": reasoning})

    content = message.get("content")
    if isinstance(content, str) and content:
        blocks.append({"type": "text", "text": content})

    tool_calls = message.get("tool_calls")
    has_tools = False
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            tid = str(tc.get("id") or f"toolu_{secrets.token_hex(8)}")
            inp = _parse_tool_args_dict(fn.get("arguments"))
            blocks.append({"type": "tool_use", "id": tid, "name": name, "input": inp})
            has_tools = True

    usage = completion.get("usage") if isinstance(completion.get("usage"), dict) else {}
    in_tok = int(usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("completion_tokens") or 0)

    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": _map_finish_reason(ch0.get("finish_reason"), has_tool_use=has_tools),
        "stop_sequence": None,
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
        },
    }


# ---------------------------------------------------------------------------
# 7. Streaming SSE Translation: OpenAI SSE -> Anthropic SSE
# ---------------------------------------------------------------------------

def _sse_event(event_name: str, payload: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


class AnthropicSSETranslator:
    """Incremental translator from OpenAI SSE bytes to Anthropic Messages SSE bytes.

    Emits the canonical Anthropic event sequence:
      message_start
      -> content_block_start / content_block_delta (thinking_delta | text_delta | input_json_delta) / content_block_stop
      -> message_delta -> message_stop
    """

    def __init__(
        self,
        *,
        requested_model: str = "",
        message_id: str | None = None,
        include_thoughts: bool = True,
        drop_late_reasoning: bool = True,
    ) -> None:
        self._model = requested_model
        self._msg_id = message_id or f"msg_{int(time.time() * 1000)}_{secrets.token_hex(6)}"
        self._include_thoughts = bool(include_thoughts)
        self._drop_late_reasoning = bool(drop_late_reasoning)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buf = ""

        self._started = False
        self._finished = False
        self._saw_output = False
        self.dropped_late_reasoning_count = 0
        self._next_block_index = 0
        self._open_block_index: int | None = None
        self._open_block_type: str | None = None  # "thinking" | "text" | "tool_use"
        self._open_tool_oa_index: int | None = None
        self._tool_blocks: dict[int, int] = {}  # openai tool_call index -> anthropic block index
        self._saw_tool_use = False
        self._finish_reason: str | None = None
        self._input_tokens = 0
        self._output_tokens = 0
        self.saw_done = False
        self.saw_error = False

    def _ensure_message_start(self, out: list[str]) -> None:
        if self._started:
            return
        self._started = True
        out.append(
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": self._msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": self._model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": self._input_tokens,
                            "output_tokens": 0,
                        },
                    },
                },
            )
        )

    def _close_open_block(self, out: list[str]) -> None:
        if self._open_block_index is None:
            return
        out.append(
            _sse_event(
                "content_block_stop",
                {
                    "type": "content_block_stop",
                    "index": self._open_block_index,
                },
            )
        )
        self._open_block_index = None
        self._open_block_type = None
        self._open_tool_oa_index = None

    def _open_thinking(self, out: list[str]) -> None:
        self._ensure_message_start(out)
        if self._open_block_type == "thinking":
            return
        self._close_open_block(out)
        idx = self._next_block_index
        self._next_block_index += 1
        self._open_block_index = idx
        self._open_block_type = "thinking"
        out.append(
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
            )
        )

    def _open_text(self, out: list[str]) -> None:
        self._ensure_message_start(out)
        if self._open_block_type == "text":
            return
        self._close_open_block(out)
        idx = self._next_block_index
        self._next_block_index += 1
        self._open_block_index = idx
        self._open_block_type = "text"
        out.append(
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {"type": "text", "text": ""},
                },
            )
        )

    def _emit_tool_delta(self, tc: dict[str, Any], out: list[str]) -> None:
        self._ensure_message_start(out)
        oa_idx = tc.get("index", 0)
        if not isinstance(oa_idx, int):
            oa_idx = 0
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        if oa_idx not in self._tool_blocks:
            self._close_open_block(out)
            idx = self._next_block_index
            self._next_block_index += 1
            self._tool_blocks[oa_idx] = idx
            self._open_block_index = idx
            self._open_block_type = "tool_use"
            self._open_tool_oa_index = oa_idx
            self._saw_tool_use = True
            tid = str(tc.get("id") or f"toolu_{secrets.token_hex(8)}")
            name = str(fn.get("name") or "")
            out.append(
                _sse_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {
                            "type": "tool_use",
                            "id": tid,
                            "name": name,
                            "input": {},
                        },
                    },
                )
            )
        block_idx = self._tool_blocks[oa_idx]
        args_part = fn.get("arguments")
        if isinstance(args_part, str) and args_part:
            out.append(
                _sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": block_idx,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": args_part,
                        },
                    },
                )
            )

    def _emit_finish(self, out: list[str]) -> None:
        if self._finished:
            return
        self._finished = True
        self._ensure_message_start(out)
        self._close_open_block(out)
        stop_reason = _map_finish_reason(self._finish_reason, has_tool_use=self._saw_tool_use)
        out.append(
            _sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {
                        "stop_reason": stop_reason,
                        "stop_sequence": None,
                    },
                    "usage": {
                        "output_tokens": self._output_tokens,
                    },
                },
            )
        )
        out.append(_sse_event("message_stop", {"type": "message_stop"}))

    def _handle_event(self, raw_event: str, out: list[str]) -> None:
        lines = raw_event.splitlines()
        data_lines: list[str] = []
        has_comment = False
        for line in lines:
            if line.startswith("data:"):
                val = line[5:]
                if val.startswith(" "):
                    val = val[1:]
                data_lines.append(val)
            elif line.startswith(":"):
                has_comment = True
        if not data_lines:
            # Safely forward SSE keepalive comments (e.g. `: ping`) after headers are committed
            # without altering message_start / content_block / saw_done state.
            if has_comment and not self._finished:
                out.append(raw_event + "\n\n")
            return
        data_str = "\n".join(data_lines).strip()
        if not data_str:
            return
        if data_str == "[DONE]":
            self.saw_done = True
            if not self.saw_error:
                self._emit_finish(out)
            return
        try:
            chunk = json.loads(data_str)
        except ValueError:
            return
        if not isinstance(chunk, dict):
            return

        if "error" in chunk and chunk["error"]:
            self.saw_error = True
            self._close_open_block(out)
            err_env = openai_error_to_anthropic(502, data_str)
            out.append(_sse_event("error", err_env))
            self._finished = True
            return

        if isinstance(chunk.get("model"), str) and chunk["model"]:
            self._model = chunk["model"]
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            if isinstance(usage.get("prompt_tokens"), int):
                self._input_tokens = usage["prompt_tokens"]
            if isinstance(usage.get("completion_tokens"), int):
                self._output_tokens = usage["completion_tokens"]

        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            return
        ch0 = choices[0] if isinstance(choices[0], dict) else None
        if ch0 is None:
            return
        delta = ch0.get("delta") if isinstance(ch0.get("delta"), dict) else {}

        # 1. Thinking delta (drop late isolated thinking once text or tool_use output has started)
        reasoning = delta.get("reasoning_content")
        if not isinstance(reasoning, str) or not reasoning:
            reasoning = delta.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            if self._drop_late_reasoning and self._saw_output:
                self.dropped_late_reasoning_count += 1
            elif self._include_thoughts:
                self._open_thinking(out)
                out.append(
                    _sse_event(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": self._open_block_index,
                            "delta": {"type": "thinking_delta", "thinking": reasoning},
                        },
                    )
                )

        # 2. Text delta
        text = delta.get("content")
        if isinstance(text, str) and text:
            self._saw_output = True
            self._open_text(out)
            out.append(
                _sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": self._open_block_index,
                        "delta": {"type": "text_delta", "text": text},
                    },
                )
            )

        # 3. Tool call deltas
        tcs = delta.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                if isinstance(tc, dict):
                    self._saw_output = True
                    self._emit_tool_delta(tc, out)

        # Role-only initial delta still opens message_start promptly
        if delta.get("role") and not self._started:
            self._ensure_message_start(out)

        fr = ch0.get("finish_reason")
        if isinstance(fr, str) and fr:
            self._finish_reason = fr

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        self._buf += self._decoder.decode(chunk, final=False)
        parts = re.split(r"\r?\n\r?\n", self._buf)
        self._buf = parts.pop()
        out: list[str] = []
        for raw_ev in parts:
            if raw_ev:
                self._handle_event(raw_ev, out)
        return "".join(out).encode("utf-8") if out else b""

    def finalize(self) -> bytes:
        self._buf += self._decoder.decode(b"", final=True)
        out: list[str] = []
        if self._buf.strip():
            self._handle_event(self._buf.rstrip(), out)
        self._buf = ""
        # Only close cleanly if upstream signaled finish_reason or [DONE]; never fabricate end_turn on premature EOF
        if not self._finished and not self.saw_error and (self.saw_done or self._finish_reason is not None):
            self._emit_finish(out)
        return "".join(out).encode("utf-8") if out else b""
