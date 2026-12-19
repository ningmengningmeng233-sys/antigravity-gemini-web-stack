"""Pure, zero-I/O three-layer progressive context budget engine for local-relay.py (WO-03).

Zero third-party dependencies (Python 3.10+ stdlib only).
Never mutates the caller's input payload; operates strictly on a deep outbound copy.
Never alters message shells, tool_call IDs, tool names, arguments, ordering, or hard-protected sets.
"""
from __future__ import annotations

import bisect
import copy
import functools
import json
import re
from dataclasses import dataclass
from typing import Any

# Calibrated baseline default (150,000 B for backward compatibility with existing tests):
#   - Ultra/high-capacity deployments may raise `budget_c_read_bytes` via `stack-config.json`
#     (e.g. 300,000 B / 500,000 B after live readback calibration) with no hardcoded 150 KB cap.
#   - Max positive residual across templates = +1,553 B -> R = max(4000, 1553 + 1024) = 4,000 B
#   - Inline target S = min(124000, 128000 - R) = 124,000 B
DEFAULT_C_READ_BYTES = 150000
DEFAULT_RESERVE_BYTES = 4000
DEFAULT_INLINE_TARGET_BYTES = 124000
INLINE_WALL_BYTES = 128000

L1_TRIGGER_RESULT_BYTES = 4096
L1_HEAD_BYTES = 1024
L1_TAIL_BYTES = 768
MARKER_MAX_BYTES = 256

L1_MARKER_TAG = "[上下文预算L1折叠:"
L3_MARKER_TAG = "[上下文预算L3已折叠:"

ATTACHMENT_PART_TYPES = (
    "image_url",
    "input_image",
    "file",
    "input_file",
    "input_audio",
    "audio_url",
)
_ATTACHMENT_PART_TYPE_SET = frozenset(ATTACHMENT_PART_TYPES)

# Explicit read-only tool whitelist (normalized snake_case exact match).
# Only tools with a clear read-only, rereadable, side-effect-free contract may be folded.
# Unknown tools (e.g. custom_operation) and any mutating/camelCase write tools (e.g. writeFile)
# are hard-protected by default.
READ_ONLY_TOOL_WHITELIST = frozenset({
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "list_directory",
    "find_by_name",
    "grep_search",
    "ripgrep",
    "glob",
    "glob_search",
    "read_slices",
    "batch_search",
    "read_fixture",
    "get_file",
    "cat_file",
    "head_file",
    "tail_file",
    "stat_file",
    "tree_dir",
    "inspect_file",
    "verify_workspace",
    "search_files",
    "search_code",
    "file_search",
    "read_resource",
    "list_resources",
})

# Risky/mutating/side-effect tool name tokens -> ALWAYS hard-protected even if mis-annotated
_RISKY_TOOL_NAME_TOKENS = (
    "write",
    "edit",
    "patch",
    "replace",
    "delete",
    "remove",
    "unlink",
    "rmdir",
    "rm",
    "mv",
    "move",
    "rename",
    "copy",
    "cp",
    "create",
    "mkdir",
    "touch",
    "append",
    "save",
    "run",
    "exec",
    "shell",
    "bash",
    "cmd",
    "powershell",
    "terminal",
    "command",
    "spawn",
    "kill",
    "stop",
    "restart",
    "start",
    "send",
    "post",
    "put",
    "submit",
    "approve",
    "deploy",
    "commit",
    "push",
    "merge",
    "checkout",
    "install",
    "uninstall",
    "apply",
    "update",
    "set",
    "modify",
    "mutate",
    "upload",
    "sync",
    "reset",
    "clear",
    "drop",
)

# Explicit error / failure / diff markers in tool result -> whole group hard-protected
_ERROR_OR_DIFF_PATTERNS = (
    re.compile(r"traceback\s*\(most recent call last\)", re.IGNORECASE | re.ASCII),
    re.compile(r"\b(?:assertionerror|syntaxerror|typeerror|valueerror|keyerror|attributeerror|runtimeerror|importerror|oserror|filenotfounderror|permissionerror|timeout(?:error)?|exception)\b", re.IGNORECASE | re.ASCII),
    re.compile(r"(?:^|\n)\s*(?:error|fatal|panic|fail|failed)\s*:", re.IGNORECASE | re.ASCII),
    re.compile(r"\b(?:exit(?:ed)?\s+(?:with\s+)?code|returncode|exit_code|exit\s+status)\s*[:=]?\s*(?!0\b)[1-9][0-9]*", re.IGNORECASE | re.ASCII),
    re.compile(r"(?:^|\n)\s*diff\s+--git\s+", re.IGNORECASE | re.ASCII),
    re.compile(r"(?:^|\n)@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@", re.ASCII),
    re.compile(r"(?:^|\n)(?:\+\+\+\s+[ab]/|---\s+[ab]/)", re.ASCII),
    re.compile(r"\b(?:permission denied|access is denied|conflict detected|failed tests?|\d+\s+failed)\b", re.IGNORECASE | re.ASCII),
    re.compile(r'"(?:ok|success)"\s*:\s*false\b', re.IGNORECASE | re.ASCII),
)

_SAFE_TOOL_RE = re.compile(r"[^a-zA-Z0-9_.-]")
_L1_ORIG_BYTES_RE = re.compile(r"原\s+(\d+)\s+B")
_CAMEL_SPLIT_1_RE = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_SPLIT_2_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_NON_ALNUM_RE = re.compile(r"[^a-zA-Z0-9]+")
_SHORT_CONT_RE = re.compile(r"(继续|接着|确认|核对|ok|yes|go\s+on|same)", re.IGNORECASE)

_UNICODE_FILENAME_RE = re.compile(
    r"[\w\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af.-]+\.[A-Za-z0-9]{1,10}",
    re.UNICODE,
)

_CONTINUATION_REF_RE = re.compile(
    r"(按上一条|按上一步|按上一轮|照上一条|照上一步|继续上一|上一条继续|上一步继续|上一轮继续|"
    r"同上|如上|上面那个|上面那份|刚才那个|刚才那份|刚才的|接着上|继续核对|继续处理|继续检查|"
    r"\bcontinue\b|\bas\s+above\b|\bsame\s+as\s+(?:previous|above|last)\b|"
    r"\bfrom\s+the\s+(?:previous|last)\b|\bkeep\s+going\b|\bfollow\s+up\b|\bproceed\b)",
    re.IGNORECASE,
)

_STRONG_RETENTION_INTENT_RE = re.compile(
    r"(逐字|全文|原文|核对|完整内容|对照|不要遗漏|\bfull\s+text\b|\bverbatim\b|\bexact\s+content\b)",
    re.IGNORECASE,
)

_ARG_PATH_KEYS = frozenset({
    "path",
    "file",
    "file_path",
    "filepath",
    "filename",
    "file_name",
    "target_file",
    "target_path",
    "absolute_path",
    "absolutepath",
    "directory_path",
    "directorypath",
    "search_path",
    "uri",
})


@dataclass(frozen=True)
class BudgetConfig:
    budget_mode: str = "off"          # "off" | "shadow" | "apply"
    overflow_mode: str = "window"     # "window" | "strict"
    c_read_bytes: int = DEFAULT_C_READ_BYTES
    reserve_bytes: int = DEFAULT_RESERVE_BYTES
    inline_target_bytes: int = DEFAULT_INLINE_TARGET_BYTES
    enable_overflow_400: bool = False
    l1_recent_user_turns: int = 3
    l1_recent_tool_groups: int = 6
    l3_recent_user_turns: int = 2
    l3_recent_tool_groups: int = 4

    @property
    def effective_r(self) -> int:
        return max(DEFAULT_RESERVE_BYTES, int(self.reserve_bytes))

    @property
    def effective_s(self) -> int:
        # S = min(124000, 128000 - R); may be lowered if caller asks, NEVER raised above 128000 - R
        ceiling = max(1024, INLINE_WALL_BYTES - self.effective_r)
        target = min(DEFAULT_INLINE_TARGET_BYTES, int(self.inline_target_bytes))
        return max(1024, min(target, ceiling))

    @property
    def effective_c_read(self) -> int:
        return max(self.effective_s, int(self.c_read_bytes))


@dataclass
class BudgetResult:
    outbound_payload: dict[str, Any]
    changed: bool
    budget_mode: str
    overflow_mode: str
    hit_layer: str                    # "off" | "none" | "L1_inline" | "L2_attach" | "L3_window" | "overflow"
    before_P_B: int
    after_P_B: int
    after_U_B: int
    saved_B: int
    min_protected_B: int
    l1_folded_groups: int
    l3_folded_groups: int
    overflow_detected: bool
    overflow_deficit_B: int
    would_reject: bool
    reject_with_400: bool
    error_payload: dict[str, Any] | None = None
    protected_floor_exceeded: bool = False
    hard_ceiling_exceeded: bool = False

    def to_telemetry_dict(self) -> dict[str, Any]:
        return {
            "budget_mode": self.budget_mode,
            "budget_layer": self.hit_layer,
            "budget_before_B": self.before_P_B,
            "budget_after_B": self.after_P_B,
            "budget_P_B": self.after_P_B,
            "budget_saved_B": self.saved_B,
            "min_protected_B": self.min_protected_B,
            "overflow_detected": self.overflow_detected,
            "overflow_deficit_B": self.overflow_deficit_B,
            "protected_floor_exceeded": self.protected_floor_exceeded,
            "hard_ceiling_exceeded": self.hard_ceiling_exceeded,
        }


def utf8_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8"))


def utf8_slice_head(text: str, max_bytes: int) -> str:
    """Slice prefix <= max_bytes on a valid UTF-8 character boundary (preferring newline boundary)."""
    if max_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes].decode("utf-8", errors="ignore")
    # Prefer a newline in the trailing 30% so we don't chop mid-line when convenient
    nl = cut.rfind("\n")
    if nl >= int(len(cut) * 0.7):
        cut = cut[:nl]
    return cut


def utf8_slice_tail(text: str, max_bytes: int) -> str:
    """Slice suffix <= max_bytes on a valid UTF-8 character boundary (preferring newline boundary)."""
    if max_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[-max_bytes:].decode("utf-8", errors="ignore")
    nl = cut.find("\n")
    if nl != -1 and nl <= int(len(cut) * 0.3):
        cut = cut[nl + 1 :]
    return cut


def _cap_marker(marker: str, max_bytes: int = MARKER_MAX_BYTES) -> str:
    if utf8_len(marker) <= max_bytes:
        return marker
    trimmed = utf8_slice_head(marker, max(16, max_bytes - 4)).rstrip()
    return trimmed + "...]"


def build_l1_folded_content(text: str, tool_name: str = "") -> str:
    """Fold >4,096 B read-only tool result keeping head 1,024 B + <=256 B marker + tail 768 B."""
    if L1_MARKER_TAG in text or L3_MARKER_TAG in text:
        return text
    orig_b = utf8_len(text)
    if orig_b <= L1_TRIGGER_RESULT_BYTES:
        return text
    head = utf8_slice_head(text, L1_HEAD_BYTES)
    tail = utf8_slice_tail(text, L1_TAIL_BYTES)
    omitted_b = max(0, orig_b - utf8_len(head) - utf8_len(tail))
    safe_tool = _SAFE_TOOL_RE.sub("", tool_name)[:32] if tool_name else "readonly"
    marker = _cap_marker(
        f"{L1_MARKER_TAG} 原 {orig_b} B, 已略中段 {omitted_b} B, 工具={safe_tool}; 如需中段请重读]"
    )
    return f"{head}\n{marker}\n{tail}"


def build_l3_compact_marker(text: str, tool_name: str = "") -> str:
    """Compact an older rereadable read-only tool result to a <=256 B marker with original byte length."""
    if L3_MARKER_TAG in text:
        return text
    orig_b = utf8_len(text)
    # Preserve original byte count if already L1-folded
    if L1_MARKER_TAG in text:
        m = _L1_ORIG_BYTES_RE.search(text)
        if m:
            orig_b = int(m.group(1))
    safe_tool = _SAFE_TOOL_RE.sub("", tool_name)[:32] if tool_name else "readonly"
    return _cap_marker(
        f"{L3_MARKER_TAG} 原 {orig_b} B, 工具={safe_tool}, 仅保留调用壳与ID; 如需内容请重新调用只读工具读取]"
    )


def _message_has_attachment(msg: dict) -> bool:
    content = msg.get("content")
    if not isinstance(content, list):
        return False
    return any(isinstance(p, dict) and p.get("type") in _ATTACHMENT_PART_TYPE_SET for p in content)


def _message_text_for_scan(msg: dict) -> str:
    parts: list[str] = []
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and isinstance(p.get("text"), str):
                parts.append(p["text"])
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list):
        for tc in tcs:
            if isinstance(tc, dict):
                cid = tc.get("id")
                if isinstance(cid, str):
                    parts.append(cid)
                fn = tc.get("function")
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    parts.append(fn["arguments"])
    return "\n".join(parts)


def estimate_message_bytes(msg: dict) -> int:
    total = 32
    content = msg.get("content")
    if isinstance(content, str):
        total += utf8_len(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                ptype = part.get("type")
                if ptype in ("text", "input_text") and isinstance(part.get("text"), str):
                    total += utf8_len(part["text"])
                elif ptype in _ATTACHMENT_PART_TYPE_SET:
                    total += 64
            elif isinstance(part, str):
                total += utf8_len(part)
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        total += utf8_len(json.dumps(tcs, ensure_ascii=False, separators=(",", ":")))
    return total


def estimate_outbound_prompt_bytes(payload: dict) -> int:
    """Estimate outbound prompt UTF-8 bytes on the exact same basis as telemetry `prompt_est_B`.

    Includes messages (32 B per message shell + UTF-8 text + compact tool_calls JSON) and compact
    tool definitions JSON. Gateway wrapper/fence positive residual (~1.5 KB) is accounted for
    explicitly via the calibrated reserve `R = 4,000 B` in `U = P + R`, eliminating any hidden
    1,550 B divergence between `prompt_est_B` and `budget_P_B`.
    Binary attachment payloads are excluded (64 B placeholder per attachment).
    """
    messages = payload.get("messages")
    tools = payload.get("tools")
    total = 0
    if isinstance(messages, list):
        total += sum(estimate_message_bytes(m) for m in messages if isinstance(m, dict))
    if isinstance(tools, list) and tools:
        total += utf8_len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
    return total


@functools.lru_cache(maxsize=512)
def _normalize_tool_name(name: str) -> str:
    """Normalize camelCase / PascalCase / kebab-case / dotted tool names to snake_case."""
    if not name or not name.strip():
        return ""
    s = name.strip()
    # Split camelCase & PascalCase boundaries before lowercasing (e.g. writeFile -> write_file)
    s = _CAMEL_SPLIT_1_RE.sub(r"\1_\2", s)
    s = _CAMEL_SPLIT_2_RE.sub(r"\1_\2", s)
    s = _NON_ALNUM_RE.sub("_", s).strip("_").lower()
    return s


def _is_risky_tool_name(name: str) -> bool:
    norm = _normalize_tool_name(name)
    if not norm:
        return True
    tokens = [tok for tok in norm.split("_") if tok]
    if not tokens:
        return True
    for tok in tokens:
        if tok in _RISKY_TOOL_NAME_TOKENS:
            return True
    return False


def _index_tool_specs(tools: Any) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    if not isinstance(tools, list):
        return mapping
    for spec in tools:
        if not isinstance(spec, dict):
            continue
        fn = spec.get("function") if isinstance(spec.get("function"), dict) else spec
        name = fn.get("name") if isinstance(fn, dict) else None
        if isinstance(name, str) and name.strip():
            mapping[name.strip()] = spec
            mapping[_normalize_tool_name(name)] = spec
    return mapping


def is_whitelisted_readonly_tool(name: str, tool_specs: dict[str, dict[str, Any]] | None = None) -> bool:
    """Return True iff the tool has an explicit, verifiable read-only contract.

    Rules:
    - Any risky/mutating token (after camelCase->snake_case splitting) is ALWAYS rejected.
    - Explicit destructiveHint=True or readOnlyHint=False / read_only=False is ALWAYS rejected.
    - Normalized name in READ_ONLY_TOOL_WHITELIST -> allowed.
    - Explicit tool spec annotation `annotations.readOnlyHint == True` or `read_only == True`
      (with no risky tokens) -> allowed.
    - All other / unknown tools (e.g. `custom_operation`) -> rejected (hard-protected by default).
    """
    norm = _normalize_tool_name(name)
    if not norm or _is_risky_tool_name(name):
        return False

    spec = None
    if tool_specs:
        spec = tool_specs.get(name.strip()) or tool_specs.get(norm)
    if isinstance(spec, dict):
        ann = spec.get("annotations")
        if isinstance(ann, dict):
            if ann.get("destructiveHint") is True or ann.get("readOnlyHint") is False:
                return False
            if ann.get("readOnlyHint") is True:
                return True
        if spec.get("read_only") is False:
            return False
        if spec.get("read_only") is True:
            return True

    return norm in READ_ONLY_TOOL_WHITELIST


def _has_error_or_diff(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    if "traceback" in low and _ERROR_OR_DIFF_PATTERNS[0].search(text):
        return True
    if ("error" in low or "exception" in low or "timeout" in low) and _ERROR_OR_DIFF_PATTERNS[1].search(text):
        return True
    if ":" in low and ("error" in low or "fatal" in low or "panic" in low or "fail" in low) and _ERROR_OR_DIFF_PATTERNS[2].search(text):
        return True
    if ("exit" in low or "returncode" in low) and _ERROR_OR_DIFF_PATTERNS[3].search(text):
        return True
    if "--git" in low and _ERROR_OR_DIFF_PATTERNS[4].search(text):
        return True
    if "@@" in low and _ERROR_OR_DIFF_PATTERNS[5].search(text):
        return True
    if ("+++" in low or "---" in low) and _ERROR_OR_DIFF_PATTERNS[6].search(text):
        return True
    if ("denied" in low or "conflict" in low or "failed" in low) and _ERROR_OR_DIFF_PATTERNS[7].search(text):
        return True
    if "false" in low and _ERROR_OR_DIFF_PATTERNS[8].search(text):
        return True
    return False


@dataclass
class _ToolGroup:
    group_idx: int
    assistant_msg_idx: int
    user_turn_idx: int
    call_ids: tuple[str, ...]
    tool_names: tuple[str, ...]
    tool_msg_indices: list[int]
    arg_refs: set[str]
    is_closed: bool
    hard_protected: bool
    protect_reasons: tuple[str, ...]


def _add_path_ref_variants(val: str, refs: set[str]) -> None:
    cleaned = val.strip().strip("\"'`")
    if not cleaned:
        return
    if len(cleaned) >= 3:
        refs.add(cleaned.lower())
    # Extract basename across both POSIX '/' and Windows '\' separators
    norm_slash = cleaned.replace("\\", "/").rstrip("/")
    if "/" in norm_slash:
        base = norm_slash.rsplit("/", 1)[-1]
        if len(base) >= 3:
            refs.add(base.lower())


def _extract_arg_refs(arguments: Any) -> set[str]:
    refs: set[str] = set()
    parsed_obj = None
    if isinstance(arguments, dict):
        parsed_obj = arguments
        raw = json.dumps(arguments, ensure_ascii=False)
    elif isinstance(arguments, str):
        raw = arguments
        try:
            cand = json.loads(arguments)
            if isinstance(cand, dict):
                parsed_obj = cand
        except (ValueError, TypeError):
            parsed_obj = None
    else:
        raw = json.dumps(arguments, ensure_ascii=False)

    if isinstance(parsed_obj, dict):
        for k, v in parsed_obj.items():
            if isinstance(v, str) and str(k).strip().lower() in _ARG_PATH_KEYS:
                _add_path_ref_variants(v, refs)
            elif isinstance(v, list) and str(k).strip().lower() in _ARG_PATH_KEYS:
                for item in v:
                    if isinstance(item, str):
                        _add_path_ref_variants(item, refs)

    for m in _UNICODE_FILENAME_RE.findall(raw):
        if len(m) >= 3:
            refs.add(m.lower())
    return refs


def _collect_active_reference_text(messages: list[dict], user_indices: list[int]) -> str:
    """Collect active reference text from the current user turn, plus previous user turns
    when the latest user message uses cross-turn continuation language (e.g. '按上一条继续')
    or when the immediately preceding user turn carried a strong verbatim/verification intent."""
    if not user_indices:
        return ""
    last_u_idx = user_indices[-1]
    parts: list[str] = [
        _message_text_for_scan(m) for m in messages[last_u_idx:] if isinstance(m, dict)
    ]
    cur_user_text = _message_text_for_scan(messages[last_u_idx]).strip()

    # Walk backwards up to 3 user turns when continuation instructions appear
    pos = len(user_indices) - 1
    steps_back = 0
    while pos > 0 and steps_back < 3:
        prev_u_idx = user_indices[pos - 1]
        prev_text = _message_text_for_scan(messages[prev_u_idx]).strip()
        is_cont = bool(_CONTINUATION_REF_RE.search(cur_user_text)) or (
            len(cur_user_text) <= 24
            and bool(_SHORT_CONT_RE.search(cur_user_text))
        )
        is_prev_strong = steps_back == 0 and bool(_STRONG_RETENTION_INTENT_RE.search(prev_text))
        if is_cont or is_prev_strong:
            parts.append(prev_text)
            cur_user_text = prev_text
            pos -= 1
            steps_back += 1
            if not is_cont:
                break
        else:
            break

    return "\n".join(parts).lower()


def _analyze_tool_groups(
    messages: list[dict],
    tool_specs: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[_ToolGroup], list[int], int]:
    """Group assistant tool_calls and their role=='tool' results by exact tool_call_id.

    Supports parallel calls and out-of-order tool results.
    Returns `(groups, user_indices, current_turn_start_idx)`.
    """
    user_indices = [i for i, m in enumerate(messages) if isinstance(m, dict) and m.get("role") == "user"]
    first_user_idx = user_indices[0] if user_indices else -1
    last_user_idx = user_indices[-1] if user_indices else -1

    # Collect active reference text (current turn + cross-turn continuation/verification context)
    current_turn_text = _collect_active_reference_text(messages, user_indices)

    # Map tool_call_id -> list of role=='tool' message indices
    tool_msgs_by_id: dict[str, list[int]] = {}
    for idx, msg in enumerate(messages):
        if isinstance(msg, dict) and msg.get("role") == "tool":
            cid = msg.get("tool_call_id")
            if isinstance(cid, str) and cid:
                tool_msgs_by_id.setdefault(cid, []).append(idx)

    # Determine which user turn index (0-based among user_indices) each message belongs to in O(log T)
    def user_turn_of(msg_idx: int) -> int:
        return bisect.bisect_right(user_indices, msg_idx) - 1

    groups: list[_ToolGroup] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        tcs = msg.get("tool_calls")
        if not isinstance(tcs, list) or not tcs:
            continue

        call_ids: list[str] = []
        tool_names: list[str] = []
        arg_refs: set[str] = set()
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            cid = str(tc.get("id") or "")
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            fname = str(fn.get("name") or "")
            call_ids.append(cid)
            tool_names.append(fname)
            arg_refs.update(_extract_arg_refs(fn.get("arguments", "")))

        matched_indices: list[int] = []
        missing_result = False
        for cid in call_ids:
            if not cid or cid not in tool_msgs_by_id:
                missing_result = True
            else:
                for t_idx in tool_msgs_by_id[cid]:
                    if t_idx not in matched_indices:
                        matched_indices.append(t_idx)
        matched_indices.sort()

        reasons: list[str] = []
        turn_idx = user_turn_of(idx)
        if missing_result:
            reasons.append("unclosed_call")
        if last_user_idx >= 0 and (idx >= last_user_idx or any(ti >= last_user_idx for ti in matched_indices)):
            reasons.append("current_turn")
        if first_user_idx >= 0 and turn_idx == 0:
            reasons.append("first_turn_goal")
        if any(not is_whitelisted_readonly_tool(n, tool_specs) for n in tool_names):
            reasons.append("non_readonly_or_unknown_tool")
        if _message_has_attachment(msg) or any(_message_has_attachment(messages[ti]) for ti in matched_indices):
            reasons.append("attachment")
        for ti in matched_indices:
            content = messages[ti].get("content")
            if isinstance(content, str) and _has_error_or_diff(content):
                reasons.append("error_or_diff")
                break
        if current_turn_text:
            if any(cid and cid.lower() in current_turn_text for cid in call_ids):
                reasons.append("referenced_call_id")
            elif any(ref in current_turn_text for ref in arg_refs):
                reasons.append("referenced_artifact")

        groups.append(
            _ToolGroup(
                group_idx=len(groups),
                assistant_msg_idx=idx,
                user_turn_idx=turn_idx,
                call_ids=tuple(call_ids),
                tool_names=tuple(tool_names),
                tool_msg_indices=matched_indices,
                arg_refs=arg_refs,
                is_closed=not missing_result,
                hard_protected=bool(reasons),
                protect_reasons=tuple(reasons),
            )
        )

    return groups, user_indices, last_user_idx


def _compute_min_protected_bytes(
    payload: dict,
    groups: list[_ToolGroup],
    config: BudgetConfig,
    *,
    base_bytes: int | None = None,
    user_indices: list[int] | None = None,
) -> int:
    """Compute minimum legal request bytes if all non-hard-protected, non-L3-window groups were L3-compacted.

    O(eligible tool msgs) incremental byte delta — zero deepcopy, zero redundant tools JSON serialization.
    """
    msgs = payload.get("messages")
    base = base_bytes if base_bytes is not None else estimate_outbound_prompt_bytes(payload)
    if not isinstance(msgs, list):
        return base
    if user_indices is None:
        user_indices = [i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "user"]
    total_turns = len(user_indices)
    min_protected_turn = max(0, total_turns - config.l3_recent_user_turns)
    min_protected_group = max(0, len(groups) - config.l3_recent_tool_groups)
    delta = 0
    seen_indices: set[int] = set()
    for grp in groups:
        if grp.hard_protected:
            continue
        if grp.user_turn_idx >= min_protected_turn or grp.group_idx >= min_protected_group:
            continue
        for ti in grp.tool_msg_indices:
            if ti in seen_indices:
                continue
            seen_indices.add(ti)
            msg = msgs[ti]
            orig = msg.get("content")
            if isinstance(orig, str):
                tname = str(msg.get("name") or (grp.tool_names[0] if grp.tool_names else ""))
                compacted = build_l3_compact_marker(orig, tname)
                if compacted != orig:
                    delta += utf8_len(compacted) - utf8_len(orig)
    return base + delta


def _fold_group_l1_delta(
    messages: list[dict],
    grp: _ToolGroup,
    *,
    copy_on_write: bool = False,
) -> tuple[bool, int]:
    changed = False
    delta = 0
    for ti in grp.tool_msg_indices:
        msg = messages[ti]
        content = msg.get("content")
        if isinstance(content, str):
            orig_b = utf8_len(content)
            if orig_b > L1_TRIGGER_RESULT_BYTES:
                tname = str(msg.get("name") or (grp.tool_names[0] if grp.tool_names else ""))
                folded = build_l1_folded_content(content, tname)
                if folded != content:
                    if copy_on_write:
                        msg = dict(msg)
                        messages[ti] = msg
                    msg["content"] = folded
                    delta += utf8_len(folded) - orig_b
                    changed = True
    return changed, delta


def _fold_group_l1(messages: list[dict], grp: _ToolGroup) -> bool:
    changed, _ = _fold_group_l1_delta(messages, grp, copy_on_write=False)
    return changed


def _fold_group_l3_delta(
    messages: list[dict],
    grp: _ToolGroup,
    *,
    copy_on_write: bool = False,
) -> tuple[bool, int]:
    changed = False
    delta = 0
    for ti in grp.tool_msg_indices:
        msg = messages[ti]
        content = msg.get("content")
        if isinstance(content, str):
            orig_b = utf8_len(content)
            tname = str(msg.get("name") or (grp.tool_names[0] if grp.tool_names else ""))
            compacted = build_l3_compact_marker(content, tname)
            if compacted != content:
                new_b = utf8_len(compacted)
                if new_b < orig_b:
                    if copy_on_write:
                        msg = dict(msg)
                        messages[ti] = msg
                    msg["content"] = compacted
                    delta += new_b - orig_b
                    changed = True
    return changed, delta


def _fold_group_l3(messages: list[dict], grp: _ToolGroup) -> bool:
    changed, _ = _fold_group_l3_delta(messages, grp, copy_on_write=False)
    return changed


def apply_layered_budget(
    payload: dict[str, Any],
    config: BudgetConfig,
    *,
    precomputed_before_p: int | None = None,
    mutate_in_place: bool = False,
) -> BudgetResult:
    """Evaluate and (when mode=='apply') apply WO-03 three-layer progressive context budget.

    Guarantees:
      - Original `payload` is NEVER mutated when `mutate_in_place=False` (default).
      - Under `budget_mode == 'off'`, returns untouched copy.
      - Under `budget_mode == 'shadow'`, computes full folding metrics without mutating
        the caller's payload, returning an untouched copy in `outbound_payload`.
      - Under `budget_mode == 'apply'`, returns the folded outbound payload.
    """
    mode = (config.budget_mode or "off").strip().lower()
    overflow_mode = (config.overflow_mode or "window").strip().lower()
    before_p = precomputed_before_p if precomputed_before_p is not None else estimate_outbound_prompt_bytes(payload)
    r_bytes = config.effective_r
    s_bytes = config.effective_s
    c_read = config.effective_c_read

    if mode == "off":
        outbound_off = payload if mutate_in_place else copy.deepcopy(payload)
        return BudgetResult(
            outbound_payload=outbound_off,
            changed=False,
            budget_mode="off",
            overflow_mode=overflow_mode,
            hit_layer="off",
            before_P_B=before_p,
            after_P_B=before_p,
            after_U_B=before_p + r_bytes,
            saved_B=0,
            min_protected_B=before_p,
            l1_folded_groups=0,
            l3_folded_groups=0,
            overflow_detected=False,
            overflow_deficit_B=0,
            would_reject=False,
            reject_with_400=False,
        )

    orig_messages = payload.get("messages")
    if not isinstance(orig_messages, list) or not orig_messages:
        outbound_empty = payload if (mutate_in_place and mode == "apply") else copy.deepcopy(payload)
        return BudgetResult(
            outbound_payload=outbound_empty,
            changed=False,
            budget_mode=mode,
            overflow_mode=overflow_mode,
            hit_layer="none",
            before_P_B=before_p,
            after_P_B=before_p,
            after_U_B=before_p + r_bytes,
            saved_B=0,
            min_protected_B=before_p,
            l1_folded_groups=0,
            l3_folded_groups=0,
            overflow_detected=False,
            overflow_deficit_B=0,
            would_reject=False,
            reject_with_400=False,
        )

    use_cow = not (mutate_in_place and mode == "apply")
    if use_cow:
        working = dict(payload)
        messages = list(orig_messages)
        working["messages"] = messages
    else:
        working = payload
        messages = orig_messages

    tool_specs = _index_tool_specs(working.get("tools"))
    groups, user_indices, _ = _analyze_tool_groups(messages, tool_specs=tool_specs)
    total_turns = len(user_indices)
    min_protected_b = _compute_min_protected_bytes(
        working, groups, config, base_bytes=before_p, user_indices=user_indices
    )

    cur_p = before_p
    l1_folded = 0
    l3_folded = 0
    changed = False
    hit_layer = "none"

    # L1: Prefer inline (P > S) -> fold oldest eligible read-only groups outside (last 3 turns U last 6 groups)
    if cur_p > s_bytes:
        l1_turn_cut = max(0, total_turns - config.l1_recent_user_turns)
        l1_group_cut = max(0, len(groups) - config.l1_recent_tool_groups)
        for grp in groups:
            if cur_p <= s_bytes:
                break
            if grp.hard_protected:
                continue
            if grp.user_turn_idx >= l1_turn_cut or grp.group_idx >= l1_group_cut:
                continue
            grp_changed, delta = _fold_group_l1_delta(messages, grp, copy_on_write=use_cow)
            if grp_changed:
                l1_folded += 1
                changed = True
                cur_p += delta

    cur_u = cur_p + r_bytes

    if cur_p <= s_bytes or cur_u <= INLINE_WALL_BYTES:
        hit_layer = "L1_inline" if l1_folded > 0 else "none"
    elif cur_u <= c_read:
        # L2: Allowed validated attachment zone (U <= C_read)
        hit_layer = "L2_attach"
    else:
        # L3: Exceeds C_read -> if overflow_mode == "window", tighten recency to (last 2 turns U last 4 groups)
        if overflow_mode == "window":
            l3_turn_cut = max(0, total_turns - config.l3_recent_user_turns)
            l3_group_cut = max(0, len(groups) - config.l3_recent_tool_groups)
            # First pass in L3 window: L1-fold any newly eligible groups (e.g., 3rd turn / 5th-6th group)
            for grp in groups:
                if cur_u <= c_read:
                    break
                if grp.hard_protected:
                    continue
                if grp.user_turn_idx >= l3_turn_cut or grp.group_idx >= l3_group_cut:
                    continue
                grp_changed, delta = _fold_group_l1_delta(messages, grp, copy_on_write=use_cow)
                if grp_changed:
                    l1_folded += 1
                    changed = True
                    cur_p += delta
                    cur_u = cur_p + r_bytes

            # Second pass in L3 window: compact oldest eligible read-only groups to <=256 B reread marker
            for grp in groups:
                if cur_u <= c_read:
                    break
                if grp.hard_protected:
                    continue
                if grp.user_turn_idx >= l3_turn_cut or grp.group_idx >= l3_group_cut:
                    continue
                grp_changed, delta = _fold_group_l3_delta(messages, grp, copy_on_write=use_cow)
                if grp_changed:
                    l3_folded += 1
                    changed = True
                    cur_p += delta
                    cur_u = cur_p + r_bytes

        if cur_u <= INLINE_WALL_BYTES:
            hit_layer = "L3_window" if l3_folded > 0 else ("L1_inline" if l1_folded > 0 else "none")
        elif cur_u <= c_read:
            hit_layer = "L3_window" if l3_folded > 0 else "L2_attach"
        else:
            hit_layer = "overflow"

    overflow_detected = cur_u > c_read
    deficit = max(0, cur_u - c_read) if overflow_detected else 0
    protected_floor_exceeded = (min_protected_b + r_bytes) > c_read
    would_reject = overflow_detected
    reject_with_400 = bool(mode == "apply" and overflow_detected and config.enable_overflow_400)
    error_payload = None
    if reject_with_400:
        error_payload = {
            "error": {
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
                "message": (
                    f"上下文经安全折叠后估算 {cur_u} B 仍超过已校准可读上限 {c_read} B（缺口 {deficit} B）。"
                    "请先运行 /compact 压缩对话历史后再继续。"
                ),
            }
        }

    saved = max(0, before_p - cur_p)
    if mode == "apply":
        outbound = working
    else:
        outbound = payload if mutate_in_place else copy.deepcopy(payload)
    return BudgetResult(
        outbound_payload=outbound,
        changed=changed if mode == "apply" else False,
        budget_mode=mode,
        overflow_mode=overflow_mode,
        hit_layer=hit_layer,
        before_P_B=before_p,
        after_P_B=cur_p,
        after_U_B=cur_u,
        saved_B=saved,
        min_protected_B=min_protected_b,
        l1_folded_groups=l1_folded,
        l3_folded_groups=l3_folded,
        overflow_detected=overflow_detected,
        overflow_deficit_B=deficit,
        would_reject=would_reject,
        reject_with_400=reject_with_400,
        error_payload=error_payload,
        protected_floor_exceeded=protected_floor_exceeded,
        hard_ceiling_exceeded=False,
    )


def apply_hard_ceiling_guard(
    payload: dict[str, Any],
    *,
    max_prompt_bytes: int,
    budget_mode: str = "apply",
    enable_overflow_400: bool = False,
    precomputed_cur_p: int | None = None,
    mutate_in_place: bool = False,
) -> tuple[dict[str, Any], bool, dict[str, Any], dict[str, Any] | None]:
    """Final hard-ceiling guard (e.g. 3.8 MB) reusing the EXACT same hard-protected set."""
    mode = (budget_mode or "off").strip().lower()
    if max_prompt_bytes <= 0:
        return payload, False, {}, None

    cur_p = precomputed_cur_p if precomputed_cur_p is not None else estimate_outbound_prompt_bytes(payload)
    if cur_p <= max_prompt_bytes:
        return payload, False, {}, None

    if mode != "apply":
        deficit = max(0, cur_p - max_prompt_bytes)
        telem = {
            "overflow_detected": True,
            "protected_floor_exceeded": True,
            "hard_ceiling_exceeded": True,
            "overflow_deficit_B": deficit,
            "compact_recommended": True,
        }
        return payload, False, telem, None

    orig_messages = payload.get("messages")
    use_cow = not mutate_in_place
    if use_cow:
        working = dict(payload)
        messages = list(orig_messages) if isinstance(orig_messages, list) else orig_messages
        if isinstance(messages, list):
            working["messages"] = messages
    else:
        working = payload
        messages = orig_messages

    changed = False
    if isinstance(messages, list) and messages:
        tool_specs = _index_tool_specs(working.get("tools"))
        groups, _, _ = _analyze_tool_groups(messages, tool_specs=tool_specs)
        for grp in groups:
            if cur_p <= max_prompt_bytes:
                break
            if grp.hard_protected:
                continue
            grp_changed, delta = _fold_group_l3_delta(messages, grp, copy_on_write=use_cow)
            if grp_changed:
                changed = True
                cur_p += delta

    still_over = cur_p > max_prompt_bytes
    deficit = max(0, cur_p - max_prompt_bytes) if still_over else 0
    telem: dict[str, Any] = {}
    err_payload: dict[str, Any] | None = None
    if still_over:
        telem = {
            "overflow_detected": True,
            "protected_floor_exceeded": True,
            "hard_ceiling_exceeded": True,
            "overflow_deficit_B": deficit,
            "compact_recommended": True,
        }
        if enable_overflow_400:
            err_payload = {
                "error": {
                    "type": "invalid_request_error",
                    "code": "context_length_exceeded",
                    "message": (
                        f"不可丢保护集估算 {cur_p} B 仍超过极限上限 {max_prompt_bytes} B（缺口 {deficit} B）。"
                        "为防止静默丢失用户原话或关键工具记录已停止截断，请先运行 /compact 压缩历史后再重试。"
                    ),
                }
            }
    return (working if changed else payload), changed, telem, err_payload
