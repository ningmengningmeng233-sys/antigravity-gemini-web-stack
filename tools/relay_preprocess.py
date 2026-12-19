"""Request normalization, schema compaction, budget integration, and fallback helpers for local-relay.py.

Pure Python 3.10+ standard library, zero third-party dependencies.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any


def _load_relay_budget_module():
    mod_name = "relay_budget"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    mod_path = Path(__file__).resolve().parent / "relay_budget.py"
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


CHAT_MEDIA_EXCLUDE_KEYWORDS = (
    "image",
    "imagen",
    "veo",
    "video",
    "music",
    "lyria",
    "tts",
    "audio",
    "embed",
)

_FENCE_NUDGE_TEXT = (
    "[System reminder: Do NOT invoke any native/internal default_api function call — "
    "the web backend silently drops native function calls and returns an empty response. "
    "To call any tool, output visible text with a fenced block:\n"
    "```tool_call\n{\"name\": \"tool_name\", \"arguments\": {...}}\n```\n"
    "Otherwise reply directly in visible plain text.]"
)
_PLAIN_TEXT_ESCAPE_TEXT = (
    "[System reminder: Tool calls are disabled for this recovery turn. "
    "Reply directly to the user in clear visible plain text (if you need clarification, ask directly in plain text).]"
)

DEFAULT_CONTEXT_LENGTH = 1000000
MAX_INLINE_PROMPT_BYTES = 3800000
MAX_ATTACHMENTS_PER_REQUEST = 9
ATTACHMENT_PART_TYPES = ("image_url", "input_image", "file", "input_file", "input_audio", "audio_url")
_ATTACHMENT_PART_TYPE_SET = frozenset(ATTACHMENT_PART_TYPES)
MAX_TOOL_DESC_CHARS = 320
MAX_PROP_DESC_CHARS = 160
OLD_TOOL_RESULT_MAX_CHARS = 1200


def _utf8_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8"))


def _append_trailing_reminder(messages: list, reminder: str) -> list:
    cloned = copy.deepcopy(messages)
    if cloned and isinstance(cloned[-1], dict) and cloned[-1].get("role") == "user":
        last = cloned[-1]
        content = last.get("content")
        if isinstance(content, str):
            last["content"] = f"{content}\n\n{reminder}"
            return cloned
        if isinstance(content, list):
            content.append({"type": "text", "text": f"\n\n{reminder}"})
            return cloned
    cloned.append({"role": "user", "content": reminder})
    return cloned


def build_nonstream_fallback_body(body: bytes | None, *, mode: str = "fence_nudge") -> bytes | None:
    """Clone a streaming /v1/chat/completions JSON body with stream=False for single-shot fallback.

    v2.1 P0-1 invariant:
      - NEVER strips `tools` or `tool_choice`, and NEVER downgrades `required` or named-tool
        constraints into plain text.
      - Modes:
          * "raw": plain stream=False clone (no prompt modification)
          * "fence_nudge": stream=False + trailing anti-default_api fenced tool_call reminder (keeps tools & tool_choice)
    """
    if not body:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("stream") is not True:
        return None
    if mode == "plain_text":
        # v2.1 P0-1: plain-text downgrade that strips tools/tool_choice is permanently forbidden.
        return None
    cloned = dict(payload)
    cloned["stream"] = False
    cloned.pop("stream_options", None)
    msgs = cloned.get("messages")
    if isinstance(msgs, list) and mode == "fence_nudge" and cloned.get("tools"):
        cloned["messages"] = _append_trailing_reminder(msgs, _FENCE_NUDGE_TEXT)
    return json.dumps(cloned, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def completion_json_to_sse_chunks(
    completion: dict,
    *,
    emit_role: bool = True,
    emit_reasoning: bool = True,
) -> list[bytes]:
    """Convert a non-streaming OpenAI chat.completion dict into standard SSE data chunks."""
    choices = completion.get("choices")
    if not isinstance(choices, list) or not choices:
        return []
    choice = choices[0] if isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = message.get("content")
    reasoning = message.get("reasoning_content")
    tool_calls = message.get("tool_calls")

    has_content = isinstance(content, str) and len(content) > 0
    has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
    if not has_content and not has_tools:
        return []

    chunk_id = str(completion.get("id") or f"chatcmpl-fallback-{int(time.time())}")
    created = int(completion.get("created") or time.time())
    model = str(completion.get("model") or "")

    def make_event(delta: dict, finish_reason: str | None = None, usage: dict | None = None) -> bytes:
        frame: dict = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if usage is not None:
            frame["usage"] = usage
        return f"data: {json.dumps(frame, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")

    events: list[bytes] = []
    if emit_role:
        events.append(make_event({"role": "assistant"}))
    if emit_reasoning and isinstance(reasoning, str) and reasoning:
        events.append(make_event({"reasoning_content": reasoning}))
    if has_content:
        events.append(make_event({"content": content}))
    if has_tools:
        indexed_tcs = []
        for idx, tc in enumerate(tool_calls):
            if not isinstance(tc, dict):
                continue
            item = {
                "index": idx,
                "type": tc.get("type") or "function",
                "function": tc.get("function") or {},
            }
            if tc.get("id"):
                item["id"] = tc["id"]
            indexed_tcs.append(item)
        if indexed_tcs:
            events.append(make_event({"tool_calls": indexed_tcs}))

    finish_reason = choice.get("finish_reason") or ("tool_calls" if has_tools else "stop")
    usage = completion.get("usage") if isinstance(completion.get("usage"), dict) else None
    events.append(make_event({}, finish_reason=str(finish_reason), usage=usage))
    events.append(b"data: [DONE]\n\n")
    return events


def _collapse_and_trim(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(1, limit - 1)].rstrip() + "…"


def _compact_schema_descriptions(node: object, max_prop_desc: int) -> bool:
    changed = False
    if isinstance(node, dict):
        desc = node.get("description")
        if isinstance(desc, str) and len(desc) > max_prop_desc:
            trimmed = _collapse_and_trim(desc, max_prop_desc)
            if trimmed != desc:
                node["description"] = trimmed
                changed = True
        for key in ("properties", "$defs", "definitions"):
            sub = node.get(key)
            if isinstance(sub, dict):
                for val in sub.values():
                    if _compact_schema_descriptions(val, max_prop_desc):
                        changed = True
        for key in ("items", "additionalProperties"):
            sub = node.get(key)
            if isinstance(sub, (dict, list)):
                if _compact_schema_descriptions(sub, max_prop_desc):
                    changed = True
        for key in ("anyOf", "oneOf", "allOf"):
            sub = node.get(key)
            if isinstance(sub, list):
                for val in sub:
                    if _compact_schema_descriptions(val, max_prop_desc):
                        changed = True
    elif isinstance(node, list):
        for item in node:
            if _compact_schema_descriptions(item, max_prop_desc):
                changed = True
    return changed


def compact_tools_schema(
    tools: list,
    max_tool_desc: int = MAX_TOOL_DESC_CHARS,
    max_prop_desc: int = MAX_PROP_DESC_CHARS,
) -> bool:
    changed = False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if tool.get("type") == "function" and isinstance(tool.get("function"), dict) else tool
        if not isinstance(fn, dict):
            continue
        desc = fn.get("description")
        if isinstance(desc, str) and len(desc) > max_tool_desc:
            trimmed = _collapse_and_trim(desc, max_tool_desc)
            if trimmed != desc:
                fn["description"] = trimmed
                changed = True
        params = fn.get("parameters")
        if isinstance(params, dict) and _compact_schema_descriptions(params, max_prop_desc):
            changed = True
    return changed


def _stringify_tool_content(content: object) -> str | None:
    if isinstance(content, str):
        return None
    if content is None:
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def _estimate_message_text_bytes(msg: dict) -> int:
    total = 32
    content = msg.get("content")
    if isinstance(content, str):
        total += _utf8_len(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                ptype = part.get("type")
                if ptype in ("text", "input_text"):
                    txt = part.get("text")
                    if isinstance(txt, str):
                        total += _utf8_len(txt)
                elif ptype in _ATTACHMENT_PART_TYPE_SET:
                    total += 64  # attachments are uploaded separately, not inline prompt text
            elif isinstance(part, str):
                total += _utf8_len(part)
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        total += _utf8_len(json.dumps(tcs, ensure_ascii=False, separators=(",", ":")))
    return total


def _estimate_payload_text_bytes(messages: list, tools: object) -> int:
    total = sum(_estimate_message_text_bytes(m) for m in messages if isinstance(m, dict))
    if isinstance(tools, list) and tools:
        total += _utf8_len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
    return total


def _group_atomic_turns(msgs: list[dict]) -> list[list[dict]]:
    groups: list[list[dict]] = []
    i = 0
    n = len(msgs)
    while i < n:
        m = msgs[i]
        if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list) and m.get("tool_calls"):
            grp = [m]
            i += 1
            while i < n and msgs[i].get("role") == "tool":
                grp.append(msgs[i])
                i += 1
            groups.append(grp)
        else:
            groups.append([m])
            i += 1
    return groups


def fit_messages_within_budget(
    payload: dict,
    max_prompt_bytes: int = MAX_INLINE_PROMPT_BYTES,
) -> bool:
    """Safe hard-ceiling compaction (v2.1 P0-2).

    Reuses the exact same hard-protected set as `relay_budget.py`:
      - NEVER deletes any role=='user' message, system instruction, first-turn goal,
        write/unknown tool, error/diff, current turn, or attachment.
      - Only L3-folds eligible, expired, unreferenced whitelisted read-only tool outputs.
    """
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages or max_prompt_bytes <= 0:
        return False
    tools = payload.get("tools")
    est = _estimate_payload_text_bytes(messages, tools)
    if est <= max_prompt_bytes:
        return False

    rb = _load_relay_budget_module()
    if rb is not None and hasattr(rb, "apply_hard_ceiling_guard"):
        guarded, changed, _, _ = rb.apply_hard_ceiling_guard(
            payload,
            max_prompt_bytes=max_prompt_bytes,
            budget_mode="apply",
            enable_overflow_400=False,
        )
        if changed and isinstance(guarded.get("messages"), list):
            payload["messages"] = guarded["messages"]
            return True
    return False


def cap_attachments_in_messages(
    payload: dict,
    max_attachments: int = MAX_ATTACHMENTS_PER_REQUEST,
) -> bool:
    """Keep only the newest `max_attachments` image/file parts (reserving 1 slot for message.txt)."""
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages or max_attachments <= 0:
        return False

    seen = 0
    changed = False
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for idx in range(len(content) - 1, -1, -1):
            part = content[idx]
            if isinstance(part, dict) and part.get("type") in _ATTACHMENT_PART_TYPE_SET:
                seen += 1
                if seen > max_attachments:
                    content[idx] = {
                        "type": "text",
                        "text": "[已省略较早的历史图片/文件附件，以满足网页端单次最多 10 个附件限制]",
                    }
                    changed = True
    return changed


def _preprocess_chat_payload_internal(
    payload: dict[str, Any],
    raw_body: bytes,
    *,
    max_prompt_bytes: int = MAX_INLINE_PROMPT_BYTES,
    max_attachments: int = MAX_ATTACHMENTS_PER_REQUEST,
    budget_mode: str = "off",
    overflow_mode: str = "window",
    budget_c_read_bytes: int = 150000,
    budget_reserve_bytes: int = 4000,
    budget_inline_target_bytes: int = 124000,
    enable_overflow_400: bool = False,
    mutate_in_place: bool = True,
) -> tuple[bytes, dict | None, dict | None, dict[str, Any], int]:
    """Internal single-pass implementation operating on an already-parsed payload dict.

    Returns `(outbound_body, budget_telemetry, optional_400_error, final_payload, final_est_B)`.
    """
    changed = False
    messages = payload.get("messages")
    if isinstance(messages, list):
        call_names: dict[str, str] = {}
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role == "developer":
                msg["role"] = "system"
                changed = True
            elif role == "assistant":
                tcs = msg.get("tool_calls")
                if isinstance(tcs, list):
                    for tc in tcs:
                        if isinstance(tc, dict):
                            cid = tc.get("id")
                            fn = tc.get("function")
                            fname = fn.get("name") if isinstance(fn, dict) else None
                            if isinstance(cid, str) and cid and isinstance(fname, str) and fname:
                                call_names[cid] = fname
            elif role == "tool":
                if not msg.get("name"):
                    cid = msg.get("tool_call_id")
                    if isinstance(cid, str) and cid in call_names:
                        msg["name"] = call_names[cid]
                        changed = True
                norm_content = _stringify_tool_content(msg.get("content"))
                if norm_content is not None:
                    msg["content"] = norm_content
                    changed = True

    if "max_completion_tokens" in payload and "max_tokens" not in payload:
        payload["max_tokens"] = payload["max_completion_tokens"]
        changed = True

    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        if compact_tools_schema(tools):
            changed = True

    if cap_attachments_in_messages(payload, max_attachments=max_attachments):
        changed = True

    budget_telemetry: dict | None = None
    eff_mode = (budget_mode or "off").strip().lower()
    rb = _load_relay_budget_module()
    post_norm_est = _estimate_payload_text_bytes(
        payload.get("messages") if isinstance(payload.get("messages"), list) else [],
        payload.get("tools"),
    )
    final_est = post_norm_est
    if eff_mode in ("shadow", "apply") and rb is not None:
        bcfg = rb.BudgetConfig(
            budget_mode=eff_mode,
            overflow_mode=overflow_mode,
            c_read_bytes=budget_c_read_bytes,
            reserve_bytes=budget_reserve_bytes,
            inline_target_bytes=budget_inline_target_bytes,
            enable_overflow_400=enable_overflow_400,
        )
        # Pass precomputed_before_p to avoid re-scanning messages & re-serializing tools JSON.
        # Under apply mode on a freshly parsed payload owned exclusively by this function,
        # mutate_in_place avoids redundant 600KB deepcopies.
        try:
            bres = rb.apply_layered_budget(
                payload,
                bcfg,
                precomputed_before_p=post_norm_est,
                mutate_in_place=(mutate_in_place and eff_mode == "apply"),
            )
        except TypeError:
            bres = rb.apply_layered_budget(payload, bcfg)
        budget_telemetry = bres.to_telemetry_dict()
        budget_telemetry["telemetry_est_B"] = post_norm_est
        if bres.reject_with_400 and bres.error_payload is not None:
            return raw_body, budget_telemetry, bres.error_payload, payload, post_norm_est
        if eff_mode == "apply" and bres.changed:
            payload = bres.outbound_payload
            changed = True
            final_est = bres.after_P_B

    if rb is not None and hasattr(rb, "apply_hard_ceiling_guard"):
        # Fast-path skip when already strictly within hard ceiling
        if max_prompt_bytes > 0 and final_est > max_prompt_bytes:
            try:
                payload_after_ceil, ceil_changed, ceil_telem, ceil_err = rb.apply_hard_ceiling_guard(
                    payload,
                    max_prompt_bytes=max_prompt_bytes,
                    budget_mode=eff_mode,
                    enable_overflow_400=enable_overflow_400,
                    precomputed_cur_p=final_est,
                    mutate_in_place=(mutate_in_place and eff_mode == "apply"),
                )
            except TypeError:
                payload_after_ceil, ceil_changed, ceil_telem, ceil_err = rb.apply_hard_ceiling_guard(
                    payload,
                    max_prompt_bytes=max_prompt_bytes,
                    budget_mode=eff_mode,
                    enable_overflow_400=enable_overflow_400,
                )
            if ceil_telem:
                if budget_telemetry is None:
                    budget_telemetry = {
                        "budget_mode": eff_mode,
                        "budget_layer": "hard_ceiling_overflow",
                        "budget_before_B": post_norm_est,
                        "budget_after_B": post_norm_est,
                        "budget_P_B": post_norm_est,
                        "telemetry_est_B": post_norm_est,
                        "budget_saved_B": 0,
                        "min_protected_B": post_norm_est,
                    }
                budget_telemetry.update(ceil_telem)
            if ceil_err is not None:
                return raw_body, budget_telemetry, ceil_err, payload, final_est
            if eff_mode == "apply" and ceil_changed:
                payload = payload_after_ceil
                changed = True
                new_p = rb.estimate_outbound_prompt_bytes(payload)
                final_est = new_p
                if budget_telemetry is not None:
                    budget_telemetry["budget_after_B"] = new_p
                    budget_telemetry["budget_P_B"] = new_p
                    budget_telemetry["budget_saved_B"] = max(0, int(budget_telemetry.get("budget_before_B", new_p)) - new_p)

    if not changed:
        return raw_body, budget_telemetry, None, payload, final_est
    out_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return out_bytes, budget_telemetry, None, payload, final_est


def preprocess_chat_request_body(
    path: str,
    body: bytes | None,
    *,
    max_prompt_bytes: int = MAX_INLINE_PROMPT_BYTES,
    max_attachments: int = MAX_ATTACHMENTS_PER_REQUEST,
    budget_mode: str = "off",
    overflow_mode: str = "window",
    budget_c_read_bytes: int = 150000,
    budget_reserve_bytes: int = 4000,
    budget_inline_target_bytes: int = 124000,
    enable_overflow_400: bool = False,
) -> tuple[bytes | None, dict | None, dict | None]:
    """Normalize chat request body, run WO-03 layered budget (independent of 3.8 MB hard limit),
    and retain 3.8 MB hard guard as final fallback.

    Returns `(outbound_body, budget_telemetry_dict, optional_400_error_payload)`.
    """
    if not body or path.split("?")[0] != "/v1/chat/completions":
        return body, None, None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return body, None, None
    if not isinstance(payload, dict):
        return body, None, None

    out_body, budget_telemetry, err_payload, _, _ = _preprocess_chat_payload_internal(
        payload,
        body,
        max_prompt_bytes=max_prompt_bytes,
        max_attachments=max_attachments,
        budget_mode=budget_mode,
        overflow_mode=overflow_mode,
        budget_c_read_bytes=budget_c_read_bytes,
        budget_reserve_bytes=budget_reserve_bytes,
        budget_inline_target_bytes=budget_inline_target_bytes,
        enable_overflow_400=enable_overflow_400,
        mutate_in_place=True,
    )
    return out_body, budget_telemetry, err_payload


def normalize_chat_request_body(
    path: str,
    body: bytes | None,
    max_prompt_bytes: int = MAX_INLINE_PROMPT_BYTES,
    max_attachments: int = MAX_ATTACHMENTS_PER_REQUEST,
) -> bytes | None:
    out_body, _, _ = preprocess_chat_request_body(
        path,
        body,
        max_prompt_bytes=max_prompt_bytes,
        max_attachments=max_attachments,
        budget_mode="off",
    )
    return out_body


def enrich_models_response_body(
    path: str,
    body: bytes,
    default_context_length: int = DEFAULT_CONTEXT_LENGTH,
) -> bytes:
    if not body or path.split("?")[0] != "/v1/models":
        return body
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return body
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return body

    changed = False
    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").lower()
        if not mid.startswith("gemini"):
            continue
        if any(kw in mid for kw in CHAT_MEDIA_EXCLUDE_KEYWORDS):
            continue
        if "context_length" not in item:
            item["context_length"] = default_context_length
            changed = True
        if "supports_vision" not in item:
            item["supports_vision"] = True
            changed = True
        if "input_modalities" not in item:
            item["input_modalities"] = ["text", "image"]
            changed = True

    if not changed:
        return body
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")
