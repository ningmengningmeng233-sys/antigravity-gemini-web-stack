"""Citation marker stripping & late-reasoning scrubbing for local-relay.py (v3.0).

Pure Python 3.12 standard library, zero network/file I/O, zero third-party dependencies.
Ported from 501NoClue lib/cite.mjs with two defensive hardening extensions:
  1. Preserves escaped brackets (`\\[cite: 1]`, `\\[cite_start]`, `\\[cite_end]`).
  2. Preserves literal citation markers inside fenced code blocks (```` ``` ```` / `~~~`),
     including fenced blocks embedded inside JSON tool-call arguments.

Ordering invariant (matching lib/cite.mjs):
  - CiteFilter runs FIRST on chat completion chunks (content, reasoning_content, reasoning,
    tool_calls[].function.arguments). When `release_reasoning_before_content=True`, any
    reasoning tail still held by CiteFilter is flushed right before a choice emits its first
    non-empty `delta.content`.
  - LateReasoningScrubber (`drop_late_reasoning`) runs SECOND on every chat SSE stream
    (even when citation stripping is disabled): once a choice emits non-empty `delta.content`,
    all subsequent `delta.reasoning` / `delta.reasoning_content` chunks for that choice are
    dropped, while preserving `finish_reason`, `usage`, `[DONE]`, comments, and error frames.
  - NEVER synthesizes `[DONE]` on truncated streams so v2.2 `incomplete_stream` detection
    remains 100% accurate.
"""
from __future__ import annotations

import codecs
import json
import re
from typing import Any

REASONING_FIELDS = ("reasoning_content", "reasoning")
TEXT_FIELDS = ("content", "reasoning_content", "reasoning")
CHUNK_ENVELOPE = frozenset({"id", "object", "created", "model", "choices"})

# Matches optional horizontal whitespace before `[cite: N, M]` OR `[cite_start]` / `[cite_end]`.
_MARKER_RE = re.compile(
    r"([ \t]*)(\[cite:\s*\d+(?:\s*,\s*\d+)*\s*\]|\[cite_(?:start|end)\])"
)

# Tail that may be the start of a marker completed by the next chunk, including preceding
# horizontal spaces (for `[cite: n]`) and trailing backslashes (to preserve escape parity).
_PARTIAL_RE = re.compile(
    r"(?:\\+|[ \t]*\\*)(?:\[(?:c(?:i(?:t(?:e(?:_(?:s(?:t(?:a(?:r(?:t)?)?)?)?|e(?:n(?:d)?)?)?|:[\d,\s]*)?)?)?)?)?)?$"
)

# Opening markdown fence at start of a line (0-3 spaces/tabs + 3+ backticks or tildes).
_OPEN_FENCE_LINE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})([^\n]*)\r?$")
# Partial potential fence opener at start of line at end of chunk (0-3 spaces/tabs + 0..2 backticks/tildes).
_PARTIAL_FENCE_START_RE = re.compile(r"^[ \t]{0,3}(?:`{1,2}|~{1,2})$")


def _is_escaped_bracket(text: str, bracket_pos: int, *, json_mode: bool = False) -> bool:
    """Return True if the `[` at `bracket_pos` is escaped by preceding backslashes.

    - In normal text: odd number of `\\` immediately before `[` means `\\[` (escaped).
    - In raw JSON strings (`json_mode=True`): a literal `\\[` in JSON is encoded as `\\\\[`
      (2 backslashes -> 1 literal backslash in decoded string), while `\\\\\\\\[` (4 backslashes)
      decodes to `\\\\[` (literal backslash + unescaped `[`). Raw single `\\[` is also treated
      as escaped defensively.
    """
    bs = 0
    idx = bracket_pos - 1
    while idx >= 0 and text[idx] == "\\":
        bs += 1
        idx -= 1
    if bs == 0:
        return False
    if json_mode:
        # 1 -> raw \[ (escaped); 2 -> JSON \\[ (escaped); 3 -> odd; 4 -> JSON \\\\[ (literal \ + unescaped [)
        return (bs % 2 == 1) or ((bs // 2) % 2 == 1)
    return (bs % 2) == 1


def _strip_markers_plain(text: str, *, json_mode: bool = False) -> str:
    """Strip unescaped citation markers from a non-fenced text segment."""
    if not text or "[cite" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        ws = match.group(1)
        marker = match.group(2)
        bracket_pos = match.start(2)
        if _is_escaped_bracket(text, bracket_pos, json_mode=json_mode):
            return match.group(0)
        # Only `[cite: ...]` eats preceding horizontal spaces; `[cite_start]`/`[cite_end]` keeps ws.
        if marker.startswith("[cite:"):
            return ""
        return ws

    return _MARKER_RE.sub(_replace, text)


def _compute_partial_tail(text: str, *, json_mode: bool = False) -> str:
    """Return trailing substring that could complete a cite marker (or json fence) on next chunk."""
    if not text:
        return ""
    m = _PARTIAL_RE.search(text)
    tail = m.group(0) if m else ""
    if json_mode:
        # Also hold 1-2 trailing backticks in case a ``` fence delimiter is split across chunks.
        bt_len = 0
        i = len(text) - 1
        while i >= 0 and text[i] == "`" and bt_len < 2:
            bt_len += 1
            i -= 1
        if bt_len > len(tail):
            tail = text[len(text) - bt_len :]
    return tail


class CiteFilter:
    """Stateful streaming citation stripper for one text channel.

    Preserves escaped `\\[` markers and all literal content inside fenced code blocks
    (```` ``` ```` / `~~~`). Calling `push()` with arbitrary chunk splits followed by
    `flush()` produces the exact same output as `strip_cites()`.
    """

    def __init__(self, *, json_mode: bool = False) -> None:
        self._json_mode = bool(json_mode)
        self._held: str = ""
        # Fence tracking state
        self._in_fence: bool = False
        self._fence_char: str = ""
        self._fence_len: int = 0
        # For normal markdown line-start fence detection
        self._at_line_start: bool = True
        self._line_prefix: str = ""  # Tracks current line inside fence to detect closing line

    @property
    def held(self) -> str:
        return self._held

    def _is_closing_fence_line(self, line_no_nl: str) -> bool:
        stripped_cr = line_no_nl[:-1] if line_no_nl.endswith("\r") else line_no_nl
        s = stripped_cr.lstrip(" \t")
        lead_len = len(stripped_cr) - len(s)
        if lead_len > 3 or not s:
            return False
        s_end = s.rstrip(" \t")
        if len(s_end) < self._fence_len:
            return False
        return all(ch == self._fence_char for ch in s_end)

    def _push_json_mode(self, piece: str) -> str:
        """Streaming filter for raw JSON tool-call arguments preserving ```...``` literal fences."""
        text = self._held + piece
        self._held = ""
        if not text:
            return ""

        out: list[str] = []
        pos = 0
        n = len(text)
        while pos < n:
            if self._in_fence:
                close_idx = text.find("```", pos)
                if close_idx == -1:
                    # Keep up to 2 trailing backticks held so a split closing ``` is detected.
                    hold = 0
                    if text.endswith("``"):
                        hold = 2
                    elif text.endswith("`"):
                        hold = 1
                    emit_end = n - hold
                    if emit_end > pos:
                        out.append(text[pos:emit_end])
                    if hold:
                        self._held = text[emit_end:]
                    break
                # Consume through closing ```
                end_bt = close_idx + 3
                while end_bt < n and text[end_bt] == "`":
                    end_bt += 1
                out.append(text[pos:end_bt])
                self._in_fence = False
                pos = end_bt
            else:
                open_idx = text.find("```", pos)
                if open_idx == -1:
                    seg = text[pos:]
                    cleaned = _strip_markers_plain(seg, json_mode=True)
                    tail = _compute_partial_tail(cleaned, json_mode=True)
                    self._held = tail
                    if len(cleaned) > len(tail):
                        out.append(cleaned[: len(cleaned) - len(tail)])
                    break
                # Process segment before ```
                before = text[pos:open_idx]
                if before:
                    out.append(_strip_markers_plain(before, json_mode=True))
                end_bt = open_idx + 3
                while end_bt < n and text[end_bt] == "`":
                    end_bt += 1
                out.append(text[open_idx:end_bt])
                self._in_fence = True
                pos = end_bt
        return "".join(out)

    def push(self, piece: str) -> str:
        if not isinstance(piece, str) or not piece:
            return ""
        if self._json_mode:
            return self._push_json_mode(piece)

        text = self._held + piece
        self._held = ""
        if not text:
            return ""

        out: list[str] = []
        pos = 0
        n = len(text)

        while pos < n:
            if self._in_fence:
                nl = text.find("\n", pos)
                if nl == -1:
                    seg = text[pos:]
                    out.append(seg)
                    self._line_prefix += seg
                    if len(self._line_prefix) > 64:
                        # Cannot be a valid closing fence line if >64 non-fence chars already accumulated
                        self._line_prefix = "X" * 65
                    break
                seg = text[pos : nl + 1]
                full_line = self._line_prefix + text[pos:nl]
                self._line_prefix = ""
                out.append(seg)
                pos = nl + 1
                if self._is_closing_fence_line(full_line):
                    self._in_fence = False
                    self._fence_char = ""
                    self._fence_len = 0
                    self._at_line_start = True
                continue

            # Not inside a fence: process line by line to accurately detect line-start fences.
            nl = text.find("\n", pos)
            if nl != -1:
                line_with_nl = text[pos : nl + 1]
                line_body = text[pos:nl]
                if self._at_line_start:
                    m_open = _OPEN_FENCE_LINE_RE.match(line_body)
                    if m_open:
                        delim = m_open.group(1)
                        info = m_open.group(2)
                        # CommonMark: backtick fence info string cannot contain backticks
                        if delim[0] == "~" or "`" not in info:
                            out.append(line_with_nl)
                            self._in_fence = True
                            self._fence_char = delim[0]
                            self._fence_len = len(delim)
                            self._line_prefix = ""
                            self._at_line_start = False
                            pos = nl + 1
                            continue
                out.append(_strip_markers_plain(line_with_nl, json_mode=False))
                self._at_line_start = True
                pos = nl + 1
                continue

            # Trailing partial line (no newline yet)
            rem = text[pos:]
            if self._at_line_start:
                # If it could still become an opening fence line, hold until newline or non-fence char
                if _PARTIAL_FENCE_START_RE.match(rem):
                    self._held = rem
                    break
                # Could be an opening fence whose info string hasn't hit \n yet (e.g. "```py")
                stripped_lead = rem.lstrip(" \t")
                lead_len = len(rem) - len(stripped_lead)
                if lead_len <= 3 and (stripped_lead.startswith("```") or stripped_lead.startswith("~~~")):
                    # Check if backtick info string is still valid fence
                    fch = stripped_lead[0]
                    flen = 0
                    while flen < len(stripped_lead) and stripped_lead[flen] == fch:
                        flen += 1
                    info = stripped_lead[flen:]
                    if fch == "~" or "`" not in info:
                        self._held = rem
                        break
                # If only 0-3 spaces/tabs at line start, normal _compute_partial_tail already holds them!

            cleaned = _strip_markers_plain(rem, json_mode=False)
            tail = _compute_partial_tail(cleaned, json_mode=False)
            emitted = cleaned[: len(cleaned) - len(tail)]
            if emitted:
                out.append(emitted)
                self._at_line_start = False
            self._held = tail
            break

        return "".join(out)

    def flush(self) -> str:
        rest = self._held
        self._held = ""
        if not rest:
            return ""
        if self._in_fence:
            return rest
        if not self._json_mode and self._at_line_start and _OPEN_FENCE_LINE_RE.match(rest):
            return rest
        return _strip_markers_plain(rest, json_mode=self._json_mode)


def strip_cites(text: Any, *, json_mode: bool = False) -> Any:
    """Strip Gemini citation markers while preserving escaped `\\[` and fenced code blocks."""
    if not isinstance(text, str) or not text:
        return text
    if "[cite" not in text:
        return text
    filt = CiteFilter(json_mode=json_mode)
    return filt.push(text) + filt.flush()


def cite_json_dict(body: Any) -> bool:
    """Strip citation markers in-place from a parsed chat.completion dict. Returns True if modified."""
    if not isinstance(body, dict):
        return False
    choices = body.get("choices")
    if not isinstance(choices, list):
        return False
    changed = False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        msg = choice.get("message")
        if not isinstance(msg, dict):
            continue
        for field in TEXT_FIELDS:
            val = msg.get(field)
            if isinstance(val, str) and "[cite" in val:
                new_val = strip_cites(val, json_mode=False)
                if new_val != val:
                    msg[field] = new_val
                    changed = True
        tcs = msg.get("tool_calls")
        if isinstance(tcs, list):
            for call in tcs:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function")
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str) and "[cite" in fn["arguments"]:
                    old_args = fn["arguments"]
                    new_args = strip_cites(old_args, json_mode=True)
                    if new_args != old_args:
                        fn["arguments"] = new_args
                        changed = True
    return changed


def cite_json(text: str | bytes) -> str | bytes:
    """Strip citation markers from a non-streaming JSON chat completion (str or bytes)."""
    is_bytes = isinstance(text, (bytes, bytearray))
    if is_bytes:
        if b"[cite" not in text:
            return bytes(text)
        try:
            decoded = bytes(text).decode("utf-8")
        except UnicodeDecodeError:
            return bytes(text)
    else:
        if "[cite" not in text:
            return text
        decoded = text

    try:
        body = json.loads(decoded)
    except ValueError:
        return text
    if not cite_json_dict(body):
        return text
    out_str = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return out_str.encode("utf-8") if is_bytes else out_str


def _non_empty_content(delta: Any) -> bool:
    return isinstance(delta, dict) and isinstance(delta.get("content"), str) and len(delta["content"]) > 0


def _non_empty_output(delta: Any) -> bool:
    if _non_empty_content(delta):
        return True
    if isinstance(delta, dict):
        tcs = delta.get("tool_calls")
        return isinstance(tcs, list) and len(tcs) > 0
    return False


def _pushed_reasoning_keys(chunk: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    choices = chunk.get("choices")
    if not isinstance(choices, list):
        return keys
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        idx = choice.get("index", 0)
        if idx is None:
            idx = 0
        for field in REASONING_FIELDS:
            if isinstance(delta.get(field), str):
                keys.add(f"{idx}:{field}")
    return keys


def _take_hold(filters: dict[str, CiteFilter], key: str) -> str:
    f = filters.get(key)
    if f is None or not f.held:
        return ""
    return f.flush()


def _reasoning_lead(
    chunk: dict[str, Any],
    filters: dict[str, CiteFilter],
    pushed: set[str],
) -> dict[str, Any] | None:
    choices = chunk.get("choices")
    if not isinstance(choices, list):
        return None
    lead_choices: list[dict[str, Any]] = []
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if not _non_empty_output(delta):
            continue
        idx = choice.get("index", 0)
        if idx is None:
            idx = 0
        lead_delta: dict[str, Any] = {}
        for field in REASONING_FIELDS:
            key = f"{idx}:{field}"
            rest = _take_hold(filters, key)
            if not rest:
                continue
            if key in pushed:
                existing = delta.get(field) if isinstance(delta.get(field), str) else ""
                delta[field] = existing + rest
            else:
                lead_delta[field] = rest
        if lead_delta:
            lead_choices.append({"index": idx, "delta": lead_delta})
    if not lead_choices:
        return None
    lead_chunk: dict[str, Any] = {"choices": lead_choices}
    for k in ("id", "object", "created", "model"):
        if k in chunk:
            lead_chunk[k] = chunk[k]
    return lead_chunk


def _held_chunk(filters: dict[str, CiteFilter], last: dict[str, Any] | None) -> dict[str, Any] | None:
    by_choice: dict[int, dict[str, Any]] = {}
    for key, f in filters.items():
        rest = f.flush()
        if not rest:
            continue
        parts = key.split(":")
        idx = int(parts[0])
        kind = parts[1]
        if idx not in by_choice:
            by_choice[idx] = {"index": idx, "delta": {}}
        delta = by_choice[idx]["delta"]
        if kind == "tool":
            call_idx = int(parts[2])
            delta.setdefault("tool_calls", []).append(
                {"index": call_idx, "function": {"arguments": rest}}
            )
        else:
            delta[kind] = rest
    if not by_choice:
        return None
    out: dict[str, Any] = {}
    if isinstance(last, dict):
        for k in ("id", "object", "created", "model"):
            if k in last:
                out[k] = last[k]
    out["choices"] = list(by_choice.values())
    return out


def _merge_held(chunk: dict[str, Any], filters: dict[str, CiteFilter]) -> None:
    held = _held_chunk(filters, chunk)
    if not held:
        return
    choices = chunk.setdefault("choices", [])
    if not isinstance(choices, list):
        return
    for h in held["choices"]:
        target = None
        for c in choices:
            if isinstance(c, dict) and (c.get("index", 0) or 0) == h["index"]:
                target = c
                break
        if target is None:
            choices.append(h)
            continue
        d = target.get("delta")
        if not isinstance(d, dict):
            d = {}
            target["delta"] = d
        for field, rest in h["delta"].items():
            if field != "tool_calls":
                existing = d.get(field) if isinstance(d.get(field), str) else ""
                d[field] = existing + rest
                continue
            tcs = d.get("tool_calls")
            if not isinstance(tcs, list):
                tcs = []
                d["tool_calls"] = tcs
            for call in rest:
                same = None
                for existing_call in tcs:
                    if isinstance(existing_call, dict) and (existing_call.get("index", 0) or 0) == call["index"]:
                        same = existing_call
                        break
                if same is not None:
                    fn = same.get("function")
                    if not isinstance(fn, dict):
                        fn = {}
                        same["function"] = fn
                    fn["arguments"] = (fn.get("arguments") or "") + call["function"]["arguments"]
                else:
                    tcs.append(call)


def _extract_sse_data(raw_event: str) -> str | None:
    """Extract concatenated `data:` payload from one raw SSE event block, or None if not a data event."""
    lines = raw_event.splitlines()
    data_lines: list[str] = []
    for line in lines:
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)
    if not data_lines:
        return None
    return "\n".join(data_lines)


def _format_sse_json(chunk: dict[str, Any]) -> str:
    return f"data: {json.dumps(chunk, ensure_ascii=False, separators=(',', ':'))}\n\n"


class CiteStreamFilter:
    """Streaming SSE citation stripper (port of 501NoClue `citeStream`)."""

    def __init__(self, *, release_reasoning_before_content: bool = True) -> None:
        self._release_reasoning = bool(release_reasoning_before_content)
        self._filters: dict[str, CiteFilter] = {}
        self._last: dict[str, Any] | None = None

    def process_event(self, raw_event: str) -> list[str]:
        """Process one SSE event (without trailing blank-line separator) and return 0+ formatted SSE blocks."""
        data = _extract_sse_data(raw_event)
        if data is None:
            return [raw_event + "\n\n"]
        if data.strip() == "[DONE]":
            out: list[str] = []
            held = _held_chunk(self._filters, self._last)
            if held is not None:
                out.append(_format_sse_json(held))
            out.append(raw_event + "\n\n")
            return out
        try:
            chunk = json.loads(data)
        except ValueError:
            return [raw_event + "\n\n"]
        if not isinstance(chunk, dict):
            return [raw_event + "\n\n"]
        if "error" in chunk and chunk["error"]:
            return [raw_event + "\n\n"]

        self._last = chunk
        pushed = _pushed_reasoning_keys(chunk) if self._release_reasoning else set()

        choices = chunk.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue
                at = choice.get("index", 0)
                if at is None:
                    at = 0
                for field in TEXT_FIELDS:
                    val = delta.get(field)
                    if isinstance(val, str):
                        key = f"{at}:{field}"
                        filt = self._filters.get(key)
                        if filt is None:
                            filt = CiteFilter(json_mode=False)
                            self._filters[key] = filt
                        delta[field] = filt.push(val)
                tcs = delta.get("tool_calls")
                if isinstance(tcs, list):
                    for call in tcs:
                        if not isinstance(call, dict):
                            continue
                        fn = call.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                            c_idx = call.get("index", 0)
                            if c_idx is None:
                                c_idx = 0
                            key = f"{at}:tool:{c_idx}"
                            filt = self._filters.get(key)
                            if filt is None:
                                filt = CiteFilter(json_mode=True)
                                self._filters[key] = filt
                            fn["arguments"] = filt.push(fn["arguments"])

        lead = _reasoning_lead(chunk, self._filters, pushed) if self._release_reasoning else None

        if isinstance(choices, list) and any(isinstance(c, dict) and c.get("finish_reason") for c in choices):
            _merge_held(chunk, self._filters)

        out_events: list[str] = []
        if lead is not None:
            out_events.append(_format_sse_json(lead))
        out_events.append(_format_sse_json(chunk))
        return out_events

    def flush(self) -> list[str]:
        held = _held_chunk(self._filters, self._last)
        if held is None:
            return []
        return [_format_sse_json(held)]


_DROP_SENTINEL = object()


def _choice_kept(choice: dict[str, Any], delta: dict[str, Any]) -> bool:
    if len(delta) > 0:
        return True
    if choice.get("finish_reason") is not None:
        return True
    return any(k not in ("index", "delta", "finish_reason") for k in choice.keys())


def _chunk_kept(chunk: dict[str, Any], choices: list[dict[str, Any]]) -> bool:
    if len(choices) > 0:
        return True
    return any(k not in CHUNK_ENVELOPE for k in chunk.keys())


class LateReasoningScrubber:
    """Drops late `reasoning` / `reasoning_content` deltas after a choice starts emitting answer content.

    Exact port of 501NoClue `dropLateReasoning`. Tracks each `choice.index` independently.
    """

    def __init__(self) -> None:
        self._started: set[int] = set()

    def _scrub_choice(self, choice: Any) -> Any:
        if not isinstance(choice, dict):
            return choice
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return choice
        idx = choice.get("index", 0)
        if idx is None:
            idx = 0
        late = idx in self._started
        next_delta = delta
        if late and any(field in delta for field in REASONING_FIELDS):
            next_delta = {k: v for k, v in delta.items() if k not in REASONING_FIELDS}
        # Answer phase starts AFTER keeping/dropping reasoning in this chunk so pre-answer
        # reasoning sharing the first answer/tool chunk stays intact.
        if _non_empty_output(next_delta):
            self._started.add(idx)
        if next_delta is delta:
            return choice
        if not _choice_kept(choice, next_delta):
            return _DROP_SENTINEL
        updated = dict(choice)
        updated["delta"] = next_delta
        return updated

    def scrub_chunk(self, chunk: Any) -> Any:
        if not isinstance(chunk, dict):
            return chunk
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            return chunk
        changed = False
        kept_choices: list[dict[str, Any]] = []
        for choice in choices:
            nxt = self._scrub_choice(choice)
            if nxt is _DROP_SENTINEL:
                changed = True
                continue
            if nxt is not choice:
                changed = True
            kept_choices.append(nxt)
        if not changed:
            return chunk
        if not _chunk_kept(chunk, kept_choices):
            return _DROP_SENTINEL
        updated = dict(chunk)
        updated["choices"] = kept_choices
        return updated

    def process_event(self, raw_event: str) -> str | None:
        """Process one SSE event (without trailing blank line). Returns formatted event or None if dropped."""
        data = _extract_sse_data(raw_event)
        if data is None or data.strip() == "[DONE]":
            return raw_event + "\n\n"
        try:
            chunk = json.loads(data)
        except ValueError:
            return raw_event + "\n\n"
        nxt = self.scrub_chunk(chunk)
        if nxt is chunk:
            return raw_event + "\n\n"
        if nxt is _DROP_SENTINEL:
            return None
        return _format_sse_json(nxt)


class SSEOutputPipeline:
    """Byte-oriented SSE pipeline combining CiteStreamFilter -> LateReasoningScrubber.

    Safe for arbitrary TCP/HTTP chunk boundaries, UTF-8 multi-byte characters, CRLF/LF
    delimiters, non-JSON SSE events, comments, and `[DONE]`. Never synthesizes `[DONE]`.
    """

    def __init__(
        self,
        *,
        strip_cites_enabled: bool = True,
        drop_late_reasoning_enabled: bool = True,
    ) -> None:
        self.strip_cites_enabled = bool(strip_cites_enabled)
        self.drop_late_reasoning_enabled = bool(drop_late_reasoning_enabled)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buf = ""
        self._cite_filter = (
            CiteStreamFilter(release_reasoning_before_content=self.drop_late_reasoning_enabled)
            if self.strip_cites_enabled
            else None
        )
        self._scrubber = LateReasoningScrubber() if self.drop_late_reasoning_enabled else None

    @property
    def active(self) -> bool:
        return self.strip_cites_enabled or self.drop_late_reasoning_enabled

    def _run_event(self, raw_event: str) -> list[str]:
        if self._cite_filter is not None:
            stage1 = self._cite_filter.process_event(raw_event)
        else:
            stage1 = [raw_event + "\n\n"]
        if self._scrubber is None:
            return stage1
        out: list[str] = []
        for formatted in stage1:
            stripped = formatted.rstrip("\r\n")
            scrubbed = self._scrubber.process_event(stripped)
            if scrubbed is not None:
                out.append(scrubbed)
        return out

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        if not self.active:
            return chunk
        self._buf += self._decoder.decode(chunk, final=False)
        parts = re.split(r"\r?\n\r?\n", self._buf)
        self._buf = parts.pop()
        out_events: list[str] = []
        for raw_ev in parts:
            if not raw_ev:
                continue
            out_events.extend(self._run_event(raw_ev))
        return "".join(out_events).encode("utf-8") if out_events else b""

    def finalize(self) -> bytes:
        if not self.active:
            return b""
        self._buf += self._decoder.decode(b"", final=True)
        out_events: list[str] = []
        if self._buf.strip():
            out_events.extend(self._run_event(self._buf.rstrip()))
        self._buf = ""
        if self._cite_filter is not None:
            for formatted in self._cite_filter.flush():
                if self._scrubber is not None:
                    scrubbed = self._scrubber.process_event(formatted.rstrip("\r\n"))
                    if scrubbed is not None:
                        out_events.append(scrubbed)
                else:
                    out_events.append(formatted)
        return "".join(out_events).encode("utf-8") if out_events else b""
