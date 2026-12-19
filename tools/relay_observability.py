"""Route validation, de-identified request feature extraction, and rotating JSONL observability logger.

Pure Python 3.10+ standard library, zero third-party dependencies.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from relay_preprocess import (
    ATTACHMENT_PART_TYPES,
    _estimate_message_text_bytes,
    _stringify_tool_content,
    _utf8_len,
)

DEFAULT_ALLOWED_ROUTES = (
    "GET /_relay/health",
    "GET /v1/models",
    "POST /v1/chat/completions",
    "POST /v1/messages",
    "POST /v1/responses",
    "GET /v1beta/models",
    "POST /v1beta/models/{model}:{action}",
    "POST /mcp",
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
VALID_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
_SAFE_MODEL_RE = re.compile(r"[^a-zA-Z0-9._:/-]")
_ATTACHMENT_PART_TYPE_SET = frozenset(ATTACHMENT_PART_TYPES)
_V1BETA_ALLOWED_ACTIONS = frozenset({"generateContent", "streamGenerateContent", "countTokens"})
_V1BETA_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_V1BETA_MODEL_ACTION_RE = re.compile(
    r"^/v1beta/models/([A-Za-z0-9._-]{1,128}):(generateContent|streamGenerateContent|countTokens)$"
)
_V1BETA_PATTERN_TOKENS = frozenset({"/v1beta/models/{model}:{action}", "/v1beta/models/*"})
_SENSITIVE_QUERY_KEYS = frozenset({"key", "api_key", "apikey", "access_token", "token"})
_FORBIDDEN_METHOD_ROUTES = frozenset({("GET", "/v1/responses")})


def _sanitize_model_name(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    cleaned = _SAFE_MODEL_RE.sub("", raw.strip())
    return cleaned[:64]


def _normalize_route_path(raw_path: str) -> tuple[str, bool]:
    """Return `(normalized_path, is_safe)` rejecting absolute URIs, backslashes, control chars, or `..`."""
    if not raw_path or not raw_path.startswith("/"):
        return "", False
    path_only = raw_path.split("?", 1)[0]
    if "://" in path_only or "\\" in path_only or any(ord(ch) < 32 or ord(ch) == 127 for ch in path_only):
        return "", False
    decoded = urllib.parse.unquote(path_only)
    if "\\" in decoded or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
        return "", False
    segments = [seg for seg in decoded.split("/") if seg != ""]
    if any(seg in (".", "..") for seg in segments):
        return "", False
    normalized = "/" + "/".join(segments) if segments else "/"
    return normalized, True


def _is_admin_path(normalized_path: str) -> bool:
    low = normalized_path.lower()
    return low == "/admin" or low.startswith("/admin/")


_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_HOSTNAME_RE = re.compile(r"^[a-z0-9._-]{1,253}$")
_SAFE_IPV6_LITERAL_RE = re.compile(r"^\[[0-9a-f:.]{2,64}\]$")


def resolve_request_id(raw: str | None) -> str:
    """Validate inbound X-Request-ID (`^[A-Za-z0-9._-]{1,64}$`) or generate a 16-byte random hex ID."""
    if isinstance(raw, str):
        cand = raw.strip()
        if _SAFE_REQUEST_ID_RE.match(cand):
            return cand
    return secrets.token_hex(16)


def is_loopback_host(host: str | None) -> bool:
    low = (host or "").strip().lower()
    return low in LOOPBACK_HOSTS


def _is_valid_port(port_str: str) -> bool:
    if not port_str or not port_str.isdigit():
        return False
    val = int(port_str)
    return 1 <= val <= 65535


def _is_allowed_host_header(host_header: str | None, *, allow_non_loopback: bool = False) -> bool:
    """Validate HTTP/1.1 Host header; missing/empty Host is always rejected."""
    if not isinstance(host_header, str):
        return False
    raw = host_header.strip().lower()
    if not raw or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return False
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        host_part = raw[: end + 1]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":") or not _is_valid_port(rest[1:]):
                return False
        if allow_non_loopback:
            return bool(_SAFE_IPV6_LITERAL_RE.match(host_part))
        return host_part in LOOPBACK_HOSTS
    if ":" in raw:
        host_part, port_part = raw.split(":", 1)
        if not _is_valid_port(port_part):
            return False
    else:
        host_part = raw
    if not host_part:
        return False
    if allow_non_loopback:
        return bool(_SAFE_HOSTNAME_RE.match(host_part))
    return host_part in LOOPBACK_HOSTS


def verify_client_auth_token(headers: Any, expected_token: str) -> tuple[bool, str]:
    """Constant-time check of Authorization: Bearer / x-api-key / x-goog-api-key against expected_token."""
    expected = (expected_token or "").strip()
    if not expected:
        return True, ""
    if headers is None:
        return False, "Missing authentication credentials."

    candidates: list[str] = []
    auth_hdr = headers.get("Authorization")
    if isinstance(auth_hdr, str) and auth_hdr.strip():
        stripped = auth_hdr.strip()
        if stripped.lower().startswith("bearer "):
            tok = stripped[7:].strip()
            if tok:
                candidates.append(tok)
    for hdr_name in ("x-api-key", "x-goog-api-key"):
        val = headers.get(hdr_name)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())

    if not candidates:
        return False, "Missing authentication credentials (Authorization Bearer, x-api-key, or x-goog-api-key)."

    exp_bytes = expected.encode("utf-8")
    for cand in candidates:
        if hmac.compare_digest(cand.encode("utf-8"), exp_bytes):
            return True, ""
    return False, "Invalid authentication credentials."


def _parse_allowed_routes(routes: tuple[str, ...]) -> dict[str, set[str]]:
    mapping: dict[str, set[str]] = {}
    for entry in routes:
        parts = str(entry).strip().split(None, 1)
        if len(parts) != 2:
            continue
        method, path = parts[0].upper(), parts[1].strip()
        norm_path, ok = _normalize_route_path(path)
        if not ok or _is_admin_path(norm_path):
            continue
        mapping.setdefault(norm_path, set()).add(method)
    return mapping


def match_v1beta_model_action(raw_path: str) -> tuple[str, str] | None:
    """Strictly validate `/v1beta/models/{model}:{action}` rejecting traversal, slashes, and percent-encoding."""
    if not raw_path or not raw_path.startswith("/"):
        return None
    path_only = raw_path.split("?", 1)[0]
    if (
        "%" in path_only
        or "\\" in path_only
        or "://" in path_only
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in path_only)
    ):
        return None
    norm_path, ok = _normalize_route_path(raw_path)
    if not ok or norm_path != path_only:
        return None
    m = _V1BETA_MODEL_ACTION_RE.match(path_only)
    if not m:
        return None
    model, action = m.group(1), m.group(2)
    if ".." in model or model in (".", "..") or not _V1BETA_MODEL_NAME_RE.match(model):
        return None
    if action not in _V1BETA_ALLOWED_ACTIONS:
        return None
    return model, action


def strip_sensitive_query_params(raw_path: str) -> str:
    """Strip sensitive credential query params (e.g. `?key=...`) while preserving safe ones like `?alt=sse`."""
    if not raw_path or "?" not in raw_path:
        return raw_path
    path_only, _, query = raw_path.partition("?")
    if not query:
        return path_only
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if k.strip().lower() not in _SENSITIVE_QUERY_KEYS]
    if not kept:
        return path_only
    return f"{path_only}?{urllib.parse.urlencode(kept, doseq=True)}"


def match_allowed_route(
    method: str,
    raw_path: str,
    norm_path: str,
    routes: tuple[str, ...],
) -> tuple[bool, int, str]:
    """Match `(method, raw_path, norm_path)` against exact and strictly bounded pattern allowlist."""
    m = method.upper()
    if (m, norm_path) in _FORBIDDEN_METHOD_ROUTES:
        return False, 403, "blocked_route"
    exact_map = _parse_allowed_routes(routes)
    if norm_path not in _V1BETA_PATTERN_TOKENS and norm_path in exact_map:
        if m in exact_map[norm_path]:
            return True, 200, "ok"
        return False, 405, "blocked_method"

    v1beta_methods: set[str] = set()
    for pat in _V1BETA_PATTERN_TOKENS:
        v1beta_methods.update(exact_map.get(pat, ()))
    if v1beta_methods and match_v1beta_model_action(raw_path) is not None:
        if m in v1beta_methods:
            return True, 200, "ok"
        return False, 405, "blocked_method"

    return False, 403, "blocked_route"


def _classify_tool_choice(payload: dict) -> str:
    if "tool_choice" not in payload:
        return "omitted"
    tc = payload.get("tool_choice")
    if tc is None:
        return "null"
    if isinstance(tc, str):
        low = tc.strip().lower()
        if low in ("auto", "none", "required"):
            return low
        return "other"
    if isinstance(tc, dict):
        return "named"
    return "other"


def _classify_reasoning_effort(payload: dict) -> str:
    val = None
    if "reasoning_effort" in payload:
        val = payload.get("reasoning_effort")
    elif isinstance(payload.get("reasoning"), dict) and "effort" in payload["reasoning"]:
        val = payload["reasoning"].get("effort")
    else:
        return "omitted"
    if val is None:
        return "omitted"
    if isinstance(val, str):
        low = val.strip().lower()
        if low in VALID_REASONING_EFFORTS:
            return low
    return "other"


def _derive_effective_tier(model: str, reasoning_effort: str) -> str:
    m = model.lower()
    if "thinking-medium" in m:
        return "thinking-medium"
    if "thinking" in m:
        if reasoning_effort in ("none", "minimal", "low", "medium", "high", "xhigh"):
            return f"thinking:{reasoning_effort}"
        return "thinking"
    if reasoning_effort in ("low", "medium", "high", "xhigh"):
        return f"effort:{reasoning_effort}"
    if m:
        return "standard"
    return "unknown"


def _empty_sanitized_features(body_b: int = 0) -> dict[str, Any]:
    return {
        "model": "",
        "stream": False,
        "body_B": body_b,
        "system_B": 0,
        "tools_B": 0,
        "history_B": 0,
        "old_tool_outputs_B": 0,
        "prompt_est_B": 0,
        "last_is_tool": False,
        "tool_count": 0,
        "tool_choice_raw": "omitted",
        "reasoning_effort": "omitted",
        "effective_tier": "unknown",
        "attachment_flag": False,
    }


def extract_sanitized_request_features_from_payload(
    route_path: str,
    payload: object,
    *,
    body_b: int = 0,
) -> dict[str, Any]:
    """Extract strictly de-identified numeric/enum telemetry from an already-parsed JSON dict."""
    feats = _empty_sanitized_features(body_b)
    v1beta_match = match_v1beta_model_action(route_path)
    if v1beta_match is not None:
        model_name, action = v1beta_match
        model = _sanitize_model_name(model_name)
        feats["model"] = model
        feats["stream"] = action == "streamGenerateContent"
        feats["effective_tier"] = _derive_effective_tier(model, "omitted")
        return feats

    if route_path == "/v1/responses":
        if not isinstance(payload, dict):
            return feats
        model = _sanitize_model_name(payload.get("model"))
        reasoning_effort = _classify_reasoning_effort(payload)
        feats["model"] = model
        feats["stream"] = bool(payload.get("stream") is True)
        feats["tool_choice_raw"] = _classify_tool_choice(payload)
        feats["reasoning_effort"] = reasoning_effort
        feats["effective_tier"] = _derive_effective_tier(model, reasoning_effort)
        tools = payload.get("tools")
        if isinstance(tools, list) and tools:
            feats["tool_count"] = len(tools)
            feats["tools_B"] = _utf8_len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
        return feats

    if route_path != "/v1/chat/completions" or not isinstance(payload, dict):
        return feats

    model = _sanitize_model_name(payload.get("model"))
    reasoning_effort = _classify_reasoning_effort(payload)
    feats["model"] = model
    feats["stream"] = bool(payload.get("stream") is True)
    feats["tool_choice_raw"] = _classify_tool_choice(payload)
    feats["reasoning_effort"] = reasoning_effort
    feats["effective_tier"] = _derive_effective_tier(model, reasoning_effort)

    tools = payload.get("tools")
    tools_b = 0
    if isinstance(tools, list) and tools:
        feats["tool_count"] = len(tools)
        tools_b = _utf8_len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
    feats["tools_B"] = tools_b

    messages = payload.get("messages")
    if isinstance(messages, list) and messages:
        # Determine latest turn boundary so old tool outputs are measured separately
        last_user_idx = -1
        for idx in range(len(messages) - 1, -1, -1):
            if isinstance(messages[idx], dict) and messages[idx].get("role") == "user":
                last_user_idx = idx
                break
        # Exclude trailing contiguous tool messages as well
        trailing_tool_start = len(messages)
        for idx in range(len(messages) - 1, -1, -1):
            if isinstance(messages[idx], dict) and messages[idx].get("role") == "tool":
                trailing_tool_start = idx
            else:
                break
        old_cutoff = min(trailing_tool_start, last_user_idx if last_user_idx >= 0 else trailing_tool_start)

        sys_b = 0
        hist_b = 0
        old_tool_b = 0
        has_attach = False
        for idx, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            mbytes = _estimate_message_text_bytes(msg)
            if role in ("system", "developer"):
                sys_b += mbytes
            else:
                hist_b += mbytes
            content = msg.get("content")
            if role == "tool" and idx < old_cutoff:
                if isinstance(content, str):
                    old_tool_b += _utf8_len(content)
                elif content is not None:
                    norm_s = _stringify_tool_content(content) or ""
                    old_tool_b += _utf8_len(norm_s)
            if not has_attach and isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in _ATTACHMENT_PART_TYPE_SET:
                        has_attach = True
                        break
        last_msg = messages[-1] if isinstance(messages[-1], dict) else {}
        feats["last_is_tool"] = bool(last_msg.get("role") == "tool")
        feats["system_B"] = sys_b
        feats["history_B"] = hist_b
        feats["old_tool_outputs_B"] = old_tool_b
        feats["prompt_est_B"] = sys_b + hist_b + tools_b
        feats["attachment_flag"] = has_attach
    else:
        feats["prompt_est_B"] = tools_b
    return feats


def extract_sanitized_request_features(route_path: str, body: bytes | None) -> dict[str, Any]:
    """Extract strictly de-identified numeric/enum telemetry from a request body.

    Never captures prompt text, tool arguments, headers, secrets, or user identifiers.
    """
    body_b = len(body) if body else 0
    if match_v1beta_model_action(route_path) is not None:
        return extract_sanitized_request_features_from_payload(route_path, None, body_b=body_b)
    if not body or route_path not in ("/v1/chat/completions", "/v1/responses"):
        return _empty_sanitized_features(body_b)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _empty_sanitized_features(body_b)
    return extract_sanitized_request_features_from_payload(route_path, payload, body_b=body_b)


class ObserveLogger:
    """Thread-safe de-identified JSONL rotating logger (10 MiB x 3, 7-day retention).

    Write errors never raise or interrupt relay traffic; they only increment `write_error_count`.
    """

    def __init__(
        self,
        path: Path | None,
        *,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 3,
        retention_days: int = 7,
        now_wall_fn: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.max_bytes = max(1024, int(max_bytes))
        self.backup_count = max(1, int(backup_count))
        self.retention_days = max(1, int(retention_days))
        self._now_wall = now_wall_fn
        self._lock = threading.Lock()
        self.write_error_count = 0
        self.written_count = 0
        self._last_prune_wall = 0.0

    def _backup_path(self, index: int) -> Path:
        assert self.path is not None
        return self.path.with_name(f"{self.path.name}.{index}")

    def _prune_expired_locked(self, now_ts: float) -> None:
        if self.path is None:
            return
        cutoff = now_ts - (self.retention_days * 86400.0)
        for idx in range(1, self.backup_count + 1):
            bp = self._backup_path(idx)
            try:
                if bp.is_file() and bp.stat().st_mtime < cutoff:
                    bp.unlink()
            except OSError:
                pass
        self._last_prune_wall = now_ts

    def _rotate_if_needed_locked(self, incoming_len: int) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            cur_size = self.path.stat().st_size
        except OSError:
            return
        if cur_size + incoming_len <= self.max_bytes:
            return
        oldest = self._backup_path(self.backup_count)
        try:
            if oldest.exists():
                oldest.unlink()
        except OSError:
            pass
        for idx in range(self.backup_count - 1, 0, -1):
            src = self._backup_path(idx)
            dst = self._backup_path(idx + 1)
            if src.exists():
                os.replace(src, dst)
        if self.path.exists():
            os.replace(self.path, self._backup_path(1))

    def emit(self, record: dict) -> bool:
        if self.path is None:
            return False
        try:
            line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        except (TypeError, ValueError):
            with self._lock:
                self.write_error_count += 1
            return False

        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                now_ts = self._now_wall()
                if now_ts - self._last_prune_wall >= 3600.0:
                    self._prune_expired_locked(now_ts)
                self._rotate_if_needed_locked(len(line))
                with self.path.open("ab") as fh:
                    fh.write(line)
                self.written_count += 1
                return True
            except OSError:
                self.write_error_count += 1
                return False


def _round_ms(delta_sec: float | None) -> float | None:
    if delta_sec is None:
        return None
    return round(max(0.0, delta_sec * 1000.0), 2)


def _classify_http_status(status: int) -> str:
    if 200 <= status < 300:
        return "ok"
    if status == 400:
        return "upstream_400"
    if status == 401:
        return "upstream_401"
    if status == 403:
        return "upstream_403"
    if status == 429:
        return "upstream_429"
    if 400 <= status < 500:
        return "upstream_4xx"
    if status == 502:
        return "upstream_502"
    if 500 <= status < 600:
        return "upstream_5xx"
    return "other"
