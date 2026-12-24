"""Local OpenAI, Anthropic & MCP relay for the decoupled Gemini Web2API stack.

Adds the local API key before forwarding to the upstream gateway, handles
transient 502 / proxy-cooldown auto-recovery, normalizes tool schemas and
context budgets, translates Anthropic `/v1/messages`, and exposes a local
liveness endpoint (`GET /_relay/health`).
Zero third-party dependencies.
"""
from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

# Ensure sibling relay_* modules resolve under both `python local-relay.py`
# and `importlib.util.spec_from_file_location(...)` dynamic loading.
_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)


def _load_sibling_module(mod_name: str, filename: str):
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    mod_path = Path(__file__).resolve().parent / filename
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_runtime_config_module():
    return _load_sibling_module("runtime_config", "runtime_config.py")


def _load_relay_budget_module():
    return _load_sibling_module("relay_budget", "relay_budget.py")


def _load_relay_guard_module():
    return _load_sibling_module("relay_guard", "relay_guard.py")


def _load_relay_cite_module():
    return _load_sibling_module("relay_cite", "relay_cite.py")


def _load_relay_anthropic_module():
    return _load_sibling_module("relay_anthropic", "relay_anthropic.py")


# Load decoupled sibling modules dynamically (keeps local-relay.py 100% stdlib-only in AST)
_transport = _load_sibling_module("relay_transport", "relay_transport.py")
_preprocess = _load_sibling_module("relay_preprocess", "relay_preprocess.py")
_observability = _load_sibling_module("relay_observability", "relay_observability.py")
_anthropic_handler = _load_sibling_module("relay_anthropic_handler", "relay_anthropic_handler.py")
_fallback_mod = _load_sibling_module("relay_fallback", "relay_fallback.py")
_stream_mod = _load_sibling_module("relay_stream", "relay_stream.py")

if (
    _transport is None
    or _preprocess is None
    or _observability is None
    or _anthropic_handler is None
    or _fallback_mod is None
    or _stream_mod is None
):
    raise ImportError("Missing decoupled relay_* sibling modules next to local-relay.py")

# Explicit re-exports for 100% backward compatibility with external tests & recheck scripts
UPSTREAM = _transport.UPSTREAM
_LOOPBACK_OPENER = _transport._LOOPBACK_OPENER
loopback_urlopen = _transport.loopback_urlopen
_ClientDisconnectedError = _transport._ClientDisconnectedError
_is_socket_eof_or_closed = _transport._is_socket_eof_or_closed
_abort_http_connection = _transport._abort_http_connection
ClientDisconnectWatcher = _transport.ClientDisconnectWatcher
_CancellableHTTPResponse = _transport._CancellableHTTPResponse
_HTTPResponseAdapter = _transport._HTTPResponseAdapter
open_cancellable_loopback = _transport.open_cancellable_loopback
HOP_BY_HOP = _transport.HOP_BY_HOP
REQUEST_STRIP_HEADERS = _transport.REQUEST_STRIP_HEADERS
extract_connection_tokens = _transport.extract_connection_tokens
should_strip_upstream_request_header = _transport.should_strip_upstream_request_header
DEFAULT_MAX_REQUEST_BODY_BYTES = _transport.DEFAULT_MAX_REQUEST_BODY_BYTES
RequestBodyTooLargeError = _transport.RequestBodyTooLargeError
resolve_secret_path = _transport.resolve_secret_path
load_secret_text = _transport.load_secret_text
probe_tcp_alive = _transport.probe_tcp_alive
_NO_PROXY_RESET_NEEDLES = _transport._NO_PROXY_RESET_NEEDLES
is_proxy_unavailable_error = _transport.is_proxy_unavailable_error
is_transient_502_error = _transport.is_transient_502_error
is_retryable_sse_error = _transport.is_retryable_sse_error
_TERMINAL_BODY_NEEDLES = _transport._TERMINAL_BODY_NEEDLES
RequestAttemptLedger = _transport.RequestAttemptLedger
_extract_enabled_proxy_ids = _transport._extract_enabled_proxy_ids
ResetCoordinator = _transport.ResetCoordinator

DEFAULT_ALLOWED_ROUTES = _observability.DEFAULT_ALLOWED_ROUTES
LOOPBACK_HOSTS = _observability.LOOPBACK_HOSTS
VALID_REASONING_EFFORTS = _observability.VALID_REASONING_EFFORTS
_SAFE_MODEL_RE = _observability._SAFE_MODEL_RE
_sanitize_model_name = _observability._sanitize_model_name
_normalize_route_path = _observability._normalize_route_path
_is_admin_path = _observability._is_admin_path
_is_allowed_host_header = _observability._is_allowed_host_header
is_loopback_host = _observability.is_loopback_host
resolve_request_id = _observability.resolve_request_id
verify_client_auth_token = _observability.verify_client_auth_token
_parse_allowed_routes = _observability._parse_allowed_routes
match_v1beta_model_action = _observability.match_v1beta_model_action
strip_sensitive_query_params = _observability.strip_sensitive_query_params
match_allowed_route = _observability.match_allowed_route
_classify_tool_choice = _observability._classify_tool_choice
_classify_reasoning_effort = _observability._classify_reasoning_effort
_derive_effective_tier = _observability._derive_effective_tier
extract_sanitized_request_features = _observability.extract_sanitized_request_features
extract_sanitized_request_features_from_payload = _observability.extract_sanitized_request_features_from_payload
ObserveLogger = _observability.ObserveLogger
_round_ms = _observability._round_ms
_classify_http_status = _observability._classify_http_status

CHAT_MEDIA_EXCLUDE_KEYWORDS = _preprocess.CHAT_MEDIA_EXCLUDE_KEYWORDS
_FENCE_NUDGE_TEXT = _preprocess._FENCE_NUDGE_TEXT
_PLAIN_TEXT_ESCAPE_TEXT = _preprocess._PLAIN_TEXT_ESCAPE_TEXT
_append_trailing_reminder = _preprocess._append_trailing_reminder
build_nonstream_fallback_body = _preprocess.build_nonstream_fallback_body
completion_json_to_sse_chunks = _preprocess.completion_json_to_sse_chunks
DEFAULT_CONTEXT_LENGTH = _preprocess.DEFAULT_CONTEXT_LENGTH
MAX_INLINE_PROMPT_BYTES = _preprocess.MAX_INLINE_PROMPT_BYTES
MAX_ATTACHMENTS_PER_REQUEST = _preprocess.MAX_ATTACHMENTS_PER_REQUEST
ATTACHMENT_PART_TYPES = _preprocess.ATTACHMENT_PART_TYPES
MAX_TOOL_DESC_CHARS = _preprocess.MAX_TOOL_DESC_CHARS
MAX_PROP_DESC_CHARS = _preprocess.MAX_PROP_DESC_CHARS
OLD_TOOL_RESULT_MAX_CHARS = _preprocess.OLD_TOOL_RESULT_MAX_CHARS
_collapse_and_trim = _preprocess._collapse_and_trim
_compact_schema_descriptions = _preprocess._compact_schema_descriptions
compact_tools_schema = _preprocess.compact_tools_schema
_stringify_tool_content = _preprocess._stringify_tool_content
_estimate_message_text_bytes = _preprocess._estimate_message_text_bytes
_estimate_payload_text_bytes = _preprocess._estimate_payload_text_bytes
_group_atomic_turns = _preprocess._group_atomic_turns
fit_messages_within_budget = _preprocess.fit_messages_within_budget
cap_attachments_in_messages = _preprocess.cap_attachments_in_messages
_preprocess_chat_payload_internal = _preprocess._preprocess_chat_payload_internal
preprocess_chat_request_body = _preprocess.preprocess_chat_request_body
normalize_chat_request_body = _preprocess.normalize_chat_request_body
enrich_models_response_body = _preprocess.enrich_models_response_body

_HOT_C_READ_LOCK = threading.Lock()
_HOT_C_READ_CACHE: dict[str, tuple[int, int]] = {}


def _resolve_effective_budget_c_read_bytes(config: "RelayConfig") -> int:
    """Resolve `budget_c_read_bytes` supporting safe mtime-cached hot updates from stack-config.json."""
    base = max(1024, int(config.budget_c_read_bytes))
    cfg_path = getattr(config, "config_path", None)
    if cfg_path is None:
        return base
    env_override = os.environ.get("WEBQUOTA_BUDGET_C_READ_BYTES", "").strip()
    if env_override:
        try:
            v = int(env_override)
            if v >= 1024:
                return v
        except ValueError:
            pass
    try:
        p = Path(cfg_path)
        mtime_ns = p.stat().st_mtime_ns
        key = str(p)
        with _HOT_C_READ_LOCK:
            cached = _HOT_C_READ_CACHE.get(key)
            if cached is not None and cached[0] == mtime_ns:
                return cached[1]
        rc = _load_runtime_config_module()
        val = int(rc.read_hot_budget_c_read_bytes(p, fallback=base)) if (rc is not None and hasattr(rc, "read_hot_budget_c_read_bytes")) else base
        with _HOT_C_READ_LOCK:
            _HOT_C_READ_CACHE[key] = (mtime_ns, val)
        return val
    except OSError:
        return base


def _make_cite_pipeline(config: "RelayConfig | None"):
    if config is None:
        return None
    strip_on = bool(getattr(config, "cite_strip_enabled", True))
    drop_on = bool(getattr(config, "drop_late_reasoning_enabled", True))
    if not strip_on and not drop_on:
        return None
    rcite = _load_relay_cite_module()
    if rcite is None:
        return None
    return rcite.SSEOutputPipeline(
        strip_cites_enabled=strip_on,
        drop_late_reasoning_enabled=drop_on,
    )


def _filter_nonstream_chat_body(config: "RelayConfig | None", raw_body: bytes) -> bytes:
    if config is None or not raw_body or not bool(getattr(config, "cite_strip_enabled", True)):
        return raw_body
    rcite = _load_relay_cite_module()
    if rcite is None:
        return raw_body
    res = rcite.cite_json(raw_body)
    return res if isinstance(res, bytes) else raw_body


@dataclass
class RelayConfig:
    upstream: str = UPSTREAM
    api_key: str = ""
    admin_token: str = ""
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 7897
    proxy_enabled: bool = True
    probe_timeout_sec: float = 1.0
    reset_debounce_sec: float = 3.0
    upstream_timeout_sec: float = 600.0
    admin_timeout_sec: float = 5.0
    transient_retry_delay_sec: float = 1.5
    context_length: int = 1000000
    max_inline_prompt_bytes: int = 3800000
    max_attachments: int = 9
    allowed_routes: tuple[str, ...] = DEFAULT_ALLOWED_ROUTES
    observability_log_path: Path | None = None
    observability_max_bytes: int = 10 * 1024 * 1024
    observability_backup_count: int = 3
    observability_retention_days: int = 7
    policy_summary: str = "b=off,o=window,g=observe,a=0"
    policy_source: str = "default"
    budget_mode: str = "off"
    overflow_mode: str = "window"
    budget_c_read_bytes: int = 150000
    budget_reserve_bytes: int = 4000
    budget_inline_target_bytes: int = 124000
    enable_overflow_400: bool = False
    guard_mode: str = "observe"
    anchor: bool = False
    guard_prelude_ms: float = 250.0
    guard_content_ms: float = 180.0
    guard_max_readers: int = 8
    guard_leak_threshold: int = 3
    guard_cancel_join_sec: float = 0.5
    cite_strip_enabled: bool = True
    drop_late_reasoning_enabled: bool = True
    config_path: Path | None = None
    listen_host: str = "127.0.0.1"
    client_auth_token: str = ""
    allow_unauthenticated_lan: bool = False
    max_request_body_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES
    mandatory_sse_max_buffer_bytes: int = _stream_mod.DEFAULT_MANDATORY_SSE_MAX_BUFFER_BYTES
    max_relay_attempts: int = 2
    health_deep_timeout_sec: float = 3.0


class RelayState:
    """Thread-safe counters shared across requests on one relay server instance."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.in_flight = 0
        self.admin_blocked_count = 0
        self.cors_blocked_count = 0
        self.route_blocked_count = 0
        self.auth_blocked_count = 0
        self.guard_corrected_count = 0
        self.guard_preserved_count = 0
        self.guard_contract_error_count = 0
        self.last_gateway_ok: bool | None = None
        self._reader_pool = None

    def get_reader_pool(self, config: RelayConfig):
        with self._lock:
            if self._reader_pool is None:
                rg = _load_relay_guard_module()
                if rg is not None:
                    self._reader_pool = rg.ReaderPool(
                        max_concurrent=config.guard_max_readers,
                        leak_threshold=config.guard_leak_threshold,
                    )
            return self._reader_pool

    def enter_request(self) -> None:
        with self._lock:
            self.in_flight += 1

    def leave_request(self) -> None:
        with self._lock:
            self.in_flight = max(0, self.in_flight - 1)

    def inc_admin_blocked(self) -> None:
        with self._lock:
            self.admin_blocked_count += 1

    def inc_cors_blocked(self) -> None:
        with self._lock:
            self.cors_blocked_count += 1

    def inc_route_blocked(self) -> None:
        with self._lock:
            self.route_blocked_count += 1

    def inc_auth_blocked(self) -> None:
        with self._lock:
            self.auth_blocked_count += 1

    def set_gateway_ok(self, ok: bool) -> None:
        with self._lock:
            self.last_gateway_ok = bool(ok)

    def inc_guard_corrected(self) -> None:
        with self._lock:
            self.guard_corrected_count += 1

    def inc_guard_preserved(self) -> None:
        with self._lock:
            self.guard_preserved_count += 1

    def inc_guard_contract_error(self) -> None:
        with self._lock:
            self.guard_contract_error_count += 1

    def snapshot(self) -> dict:
        with self._lock:
            pool_snap = (
                self._reader_pool.snapshot()
                if self._reader_pool is not None
                else {"active_readers": 0, "total_leaks": 0, "consecutive_leaks": 0, "window_disabled": False, "semaphore_denied_count": 0}
            )
            return {
                "in_flight": self.in_flight,
                "admin_blocked_count": self.admin_blocked_count,
                "cors_blocked_count": self.cors_blocked_count,
                "route_blocked_count": self.route_blocked_count,
                "auth_blocked_count": self.auth_blocked_count,
                "guard_corrected_count": self.guard_corrected_count,
                "guard_preserved_count": self.guard_preserved_count,
                "guard_contract_error_count": self.guard_contract_error_count,
                "guard_reader_leaks": pool_snap["total_leaks"],
                "guard_window_disabled": pool_snap["window_disabled"],
                "last_gateway_ok": self.last_gateway_ok,
            }


def validate_listen_security(
    listen_host: str,
    client_auth_token: str,
    *,
    allow_unauthenticated_lan: bool = False,
    env: dict[str, str] | None = None,
) -> None:
    """Fail-closed check: non-loopback listen requires client_auth_token unless explicitly bypassed."""
    if is_loopback_host(listen_host):
        return
    if (client_auth_token or "").strip():
        return
    environ = os.environ if env is None else env
    env_allow = str(environ.get("WEBQUOTA_ALLOW_UNAUTHENTICATED_LAN", "")).strip().lower() in (
        "1", "true", "yes", "on",
    )
    if allow_unauthenticated_lan or env_allow:
        return
    raise RuntimeError(
        f"Refusing to bind relay on non-loopback host '{listen_host}' without client_auth_token "
        "(set WEBQUOTA_RELAY_TOKEN / relay.client_auth_token, or explicitly opt in with "
        "WEBQUOTA_ALLOW_UNAUTHENTICATED_LAN=1)."
    )


def probe_upstream_gateway(
    config: RelayConfig,
    http_open: Callable = loopback_urlopen,
    *,
    timeout: float = 3.0,
    rid: str = "",
) -> tuple[bool, int | None, str]:
    """Actively probe upstream 8083 gateway via GET /v1/models with bounded timeout."""
    target = config.upstream.rstrip("/") + "/v1/models"
    headers: dict[str, str] = {}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    if rid:
        headers["X-Request-ID"] = rid
    req = urllib.request.Request(target, method="GET", headers=headers)
    eff_timeout = max(0.2, float(timeout))
    try:
        with http_open(req, timeout=eff_timeout) as resp:
            status = resp.status if hasattr(resp, "status") else resp.code
            resp.read(4096)
            ok = 200 <= int(status) < 300
            return ok, int(status), "" if ok else f"unexpected_http_{status}"
    except urllib.error.HTTPError as err:
        code = int(getattr(err, "code", 0) or 0) or None
        try:
            err.close()
        except Exception:
            pass
        return False, code, f"http_{code}" if code else "http_error"
    except (OSError, urllib.error.URLError, Exception) as err:
        return False, None, type(err).__name__


def _extract_named_tool(payload: dict[str, Any]) -> str | None:
    raw_tc = payload.get("tool_choice")
    if isinstance(raw_tc, dict):
        fn = raw_tc.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"].strip():
            return fn["name"].strip()
        if isinstance(raw_tc.get("name"), str) and raw_tc["name"].strip():
            return raw_tc["name"].strip()
    return None


class Relay(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    relay_config: RelayConfig | None = None
    reset_coordinator: ResetCoordinator | None = None
    observe_logger: ObserveLogger | None = None
    relay_state: RelayState | None = None
    probe_fn = staticmethod(probe_tcp_alive)
    http_open = staticmethod(loopback_urlopen)
    monotonic_fn = staticmethod(time.monotonic)

    def __getattr__(self, name: str):
        if name.startswith("do_"):
            return self._forward
        raise AttributeError(name)

    def _get_config(self) -> RelayConfig:
        if self.relay_config is None:
            self.relay_config = build_default_config()
        return self.relay_config

    def _get_coordinator(self) -> ResetCoordinator:
        if self.reset_coordinator is None:
            self.reset_coordinator = ResetCoordinator()
        return self.reset_coordinator

    def _get_state(self) -> RelayState:
        if self.relay_state is None:
            self.relay_state = RelayState()
        return self.relay_state

    def _get_observer(self, config: RelayConfig) -> ObserveLogger | None:
        if self.observe_logger is not None:
            return self.observe_logger
        if config.observability_log_path is not None:
            self.observe_logger = ObserveLogger(
                config.observability_log_path,
                max_bytes=config.observability_max_bytes,
                backup_count=config.observability_backup_count,
                retention_days=config.observability_retention_days,
            )
            return self.observe_logger
        return None

    def _emit_observe(
        self,
        config: RelayConfig,
        *,
        rid: str,
        attempt: int,
        final: bool,
        method: str,
        route: str,
        features: dict,
        preprocess_ms: float | None,
        ttfb_event_ms: float | None,
        first_content_ms: float | None,
        first_emit_ms: float | None,
        total_ms: float | None,
        cancelled: bool,
        status: int,
        retry_reason: str,
        result_class: str,
        committed: bool | None = None,
        stop_reason: str | None = None,
    ) -> None:
        logger = self._get_observer(config)
        if logger is None:
            return
        record = {
            "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "rid": rid,
            "attempt": int(attempt),
            "final": bool(final),
            "method": str(method)[:16],
            "route": str(route)[:192],
            "model": features.get("model", ""),
            "stream": bool(features.get("stream", False)),
            "preprocess_ms": preprocess_ms,
            "ttfb_event_ms": ttfb_event_ms,
            "first_content_ms": first_content_ms,
            "first_emit_ms": first_emit_ms,
            "total_ms": total_ms,
            "cancelled": bool(cancelled),
            "body_B": int(features.get("body_B", 0)),
            "system_B": int(features.get("system_B", 0)),
            "tools_B": int(features.get("tools_B", 0)),
            "history_B": int(features.get("history_B", 0)),
            "old_tool_outputs_B": int(features.get("old_tool_outputs_B", 0)),
            "prompt_est_B": int(features.get("prompt_est_B", 0)),
            "last_is_tool": bool(features.get("last_is_tool", False)),
            "tool_count": int(features.get("tool_count", 0)),
            "tool_choice_raw": str(features.get("tool_choice_raw", "omitted")),
            "reasoning_effort": str(features.get("reasoning_effort", "omitted")),
            "effective_tier": str(features.get("effective_tier", "unknown")),
            "attachment_flag": bool(features.get("attachment_flag", False)),
            "status": int(status),
            "retry_reason": str(retry_reason),
            "result_class": str(result_class),
            "policy_mode": config.policy_summary,
        }
        if committed is not None:
            record["committed"] = bool(committed)
        if stop_reason:
            record["stop_reason"] = str(stop_reason)
        if "telemetry_est_B" in features:
            record["telemetry_est_B"] = int(features["telemetry_est_B"])
        budget_info = features.get("budget_telemetry")
        if isinstance(budget_info, dict):
            record.update(budget_info)
        guard_info = features.get("guard_telemetry")
        if isinstance(guard_info, dict):
            record.update(guard_info)
        elif final and route == "/v1/chat/completions":
            record["guard_checked"] = False
        logger.emit(record)

    def _build_upstream_request(
        self,
        config: RelayConfig,
        body: bytes | None,
        *,
        override_path: str | None = None,
        rid: str | None = None,
        budget_applied: bool | None = None,
    ) -> urllib.request.Request:
        raw_path = override_path if override_path is not None else self.path
        clean_path = strip_sensitive_query_params(raw_path)
        target = config.upstream.rstrip("/") + clean_path
        request = urllib.request.Request(target, data=body, method=self.command)
        conn_tokens = extract_connection_tokens(self.headers)
        for name, value in self.headers.items():
            low = name.lower()
            if (
                should_strip_upstream_request_header(low, conn_tokens)
                or low in ("x-request-id", "x-relay-budget-applied")
                or (override_path is not None and low.startswith("anthropic-"))
            ):
                continue
            request.add_header(name, value)
        if override_path is not None and not request.has_header("Content-Type"):
            request.add_header("Content-Type", "application/json")
        eff_rid = rid or getattr(self, "_current_rid", "")
        if eff_rid:
            request.add_header("X-Request-ID", eff_rid)
        if budget_applied is True or (
            budget_applied is None
            and self.command == "POST"
            and clean_path.split("?", 1)[0] == "/v1/chat/completions"
        ):
            request.add_header("X-Relay-Budget-Applied", "1")
        if clean_path.startswith("/v1beta/"):
            request.add_header("x-goog-api-key", config.api_key)
        request.add_header("Authorization", f"Bearer {config.api_key}")
        return request

    def _open_upstream(self, req: urllib.request.Request, timeout: float | None, ledger: RequestAttemptLedger | None = None):
        if self.http_open is loopback_urlopen:
            client_sock = getattr(self, "connection", None)
            if isinstance(client_sock, socket.socket):
                on_disc = ledger.mark_cancelled if ledger is not None else None
                return open_cancellable_loopback(req, timeout=timeout, client_sock=client_sock, on_disconnect=on_disc)
        return self.http_open(req, timeout=timeout)

    def _send_json_error(self, status: int, payload_obj: dict) -> bool:
        payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            rid = getattr(self, "_current_rid", "")
            if rid:
                self.send_header("X-Request-ID", rid)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            return False
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return True

    def _send_buffered_response(self, status: int, headers, body: bytes) -> bool:
        try:
            rid = getattr(self, "_current_rid", "")
            self.send_response(status)
            for name, value in headers.items():
                low = name.lower()
                if low not in HOP_BY_HOP and not (rid and low == "x-request-id"):
                    self.send_header(name, value)
            if rid:
                self.send_header("X-Request-ID", rid)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if body:
                self.wfile.write(body)
            self.wfile.flush()
            return False
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return True

    def _send_sse_headers(self, status: int, headers) -> bool:
        try:
            rid = getattr(self, "_current_rid", "")
            self.send_response(status)
            for name, value in headers.items():
                low = name.lower()
                if low not in HOP_BY_HOP and low != "content-length" and not (rid and low == "x-request-id"):
                    self.send_header(name, value)
            if rid:
                self.send_header("X-Request-ID", rid)
            self.send_header("Connection", "close")
            self.end_headers()
            return False
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return True

    def _emit_guard_contract_error(
        self,
        config: RelayConfig,
        *,
        rid: str,
        attempt: int,
        route_path: str,
        features: dict,
        preprocess_ms: float | None,
        t_req_start: float,
        t_up_start: float,
        t_first_event: float | None,
        t_first_content: float | None,
        retry_reason: str,
        code: str,
    ) -> None:
        raw_code = (code or "tool_contract_violation").strip()
        enum_code = raw_code.split(":", 1)[0] or "tool_contract_violation"
        self._get_state().inc_guard_contract_error()
        cancelled = self._send_json_error(
            422,
            {"error": {"type": "tool_contract_error", "code": enum_code, "message": "Upstream response did not satisfy the required tool contract."}},
        )
        t_end = self.monotonic_fn()
        self._emit_observe(
            config, rid=rid, attempt=attempt, final=True, method=self.command, route=route_path,
            features=features, preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_ms=_round_ms(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_ms=_round_ms(t_end - t_req_start), total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled, status=422, retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "guard_contract_error",
        )

    # Thin delegation wrappers preserving Relay method signatures for any direct callers/tests
    def _try_nonstream_sse_fallback(self, config, request_body, **kwargs):
        return _stream_mod.try_nonstream_sse_fallback(self, config, request_body, **kwargs)

    def _stream_chat_sse_with_fallback(self, upstream_resp, config, request_body, **kwargs):
        return _stream_mod.stream_chat_sse_with_fallback(self, upstream_resp, config, request_body, make_cite_pipeline=_make_cite_pipeline, **kwargs)

    def _stream_mandatory_sse_sync(self, upstream_resp, config, guard_mod, guard_ctx, **kwargs):
        return _stream_mod.stream_mandatory_sse_sync(self, upstream_resp, config, guard_mod, guard_ctx, make_cite_pipeline=_make_cite_pipeline, **kwargs)

    def _stream_chat_sse_with_guard(self, upstream_resp, config, request_body, orig_payload, guard_mod, guard_ctx, reader_pool, **kwargs):
        return _stream_mod.stream_chat_sse_with_guard(self, upstream_resp, config, request_body, orig_payload, guard_mod, guard_ctx, reader_pool, make_cite_pipeline=_make_cite_pipeline, **kwargs)

    def _handle_nonstream_chat_with_guard(self, upstream_resp, config, orig_payload, guard_mod, guard_ctx, **kwargs):
        return _stream_mod.handle_nonstream_chat_with_guard(self, upstream_resp, config, orig_payload, guard_mod, guard_ctx, filter_nonstream_body=_filter_nonstream_chat_body, **kwargs)

    def _stream_response(self, upstream_resp, **kwargs):
        return _stream_mod.stream_response(self, upstream_resp, make_cite_pipeline=_make_cite_pipeline, filter_nonstream_body=_filter_nonstream_chat_body, **kwargs)

    def _handle_anthropic_messages(self, config: RelayConfig, route_path: str, rid: str, t_req_start: float) -> None:
        _anthropic_handler.handle_anthropic_messages(
            self, config, route_path, rid, t_req_start,
            resolve_c_read_fn=_resolve_effective_budget_c_read_bytes,
            make_cite_pipeline=_make_cite_pipeline,
            filter_nonstream_body=_filter_nonstream_chat_body,
        )

    def _read_request_body(self, max_bytes: int | None = None) -> tuple[bytes | None, bool]:
        limit = (
            int(max_bytes)
            if max_bytes is not None
            else int(getattr(self._get_config(), "max_request_body_bytes", DEFAULT_MAX_REQUEST_BODY_BYTES))
        )
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total_read = 0
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    return None, False
                try:
                    chunk_size = int(line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    return None, False
                if chunk_size < 0:
                    return None, False
                if chunk_size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                if limit > 0 and (total_read + chunk_size) > limit:
                    raise RequestBodyTooLargeError(limit)
                data = self.rfile.read(chunk_size)
                if len(data) != chunk_size:
                    return None, False
                total_read += chunk_size
                chunks.append(data)
                if not self.rfile.readline(4):
                    return None, False
            return b"".join(chunks), True

        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            return None, True
        try:
            length = int(raw_len.strip())
        except ValueError:
            return None, False
        if length < 0:
            return None, False
        if limit > 0 and length > limit:
            raise RequestBodyTooLargeError(limit)
        return (self.rfile.read(length) if length > 0 else None), True

    def _validate_boundary(self, config: RelayConfig) -> tuple[str, int, str] | None:
        state = self._get_state()
        norm_path, path_ok = _normalize_route_path(self.path)
        if not path_ok:
            state.inc_route_blocked()
            return ("", 403, "blocked_target")
        allow_non_loopback_host = not is_loopback_host(getattr(config, "listen_host", "127.0.0.1"))
        if not _is_allowed_host_header(self.headers.get("Host"), allow_non_loopback=allow_non_loopback_host):
            state.inc_route_blocked()
            return (norm_path, 403, "blocked_host")
        origin_hdr = self.headers.get("Origin")
        if origin_hdr is not None and origin_hdr.strip() != "":
            state.inc_cors_blocked()
            if _is_admin_path(norm_path):
                state.inc_admin_blocked()
            return (norm_path, 403, "blocked_cors_origin")
        if _is_admin_path(norm_path):
            state.inc_admin_blocked()
            return (norm_path, 403, "blocked_admin")
        allowed, deny_status, deny_reason = match_allowed_route(
            self.command, self.path, norm_path, config.allowed_routes
        )
        if not allowed:
            state.inc_route_blocked()
            return (norm_path, deny_status, deny_reason)
        return None

    def _check_client_auth(self, config: RelayConfig, route_path: str) -> tuple[bool, str]:
        if self.command == "GET" and route_path == "/_relay/health":
            return True, ""
        token = (getattr(config, "client_auth_token", "") or "").strip()
        if token:
            return verify_client_auth_token(self.headers, token)
        listen_host = getattr(config, "listen_host", "127.0.0.1")
        if not is_loopback_host(listen_host) and not bool(getattr(config, "allow_unauthenticated_lan", False)):
            return False, "Relay bound to non-loopback address without client_auth_token (fail-closed)."
        return True, ""

    def _handle_health(self, config: RelayConfig, state: RelayState, rid: str) -> None:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=False)
        is_deep = any(v.strip().lower() in ("1", "true", "yes", "on") for v in qs.get("deep", []))
        snap = state.snapshot()
        obs = self._get_observer(config)
        auth_required = bool((getattr(config, "client_auth_token", "") or "").strip()) or (
            not is_loopback_host(getattr(config, "listen_host", "127.0.0.1"))
            and not bool(getattr(config, "allow_unauthenticated_lan", False))
        )
        payload: dict[str, Any] = {
            "ok": True,
            "deep": is_deep,
            "gateway_ok": snap["last_gateway_ok"],
            "auth_required": auth_required,
            "upstream": config.upstream,
            "proxy_enabled": config.proxy_enabled,
            "proxy_host": config.proxy_host,
            "proxy_port": config.proxy_port,
            "context_length": config.context_length,
            "in_flight": snap["in_flight"],
            "admin_blocked_count": snap["admin_blocked_count"],
            "cors_blocked_count": snap["cors_blocked_count"],
            "route_blocked_count": snap["route_blocked_count"],
            "auth_blocked_count": snap["auth_blocked_count"],
            "observe_log_errors": obs.write_error_count if obs is not None else 0,
            "policy_mode": config.policy_summary,
            "policy_source": config.policy_source,
            "guard_corrected_count": snap["guard_corrected_count"],
            "guard_preserved_count": snap["guard_preserved_count"],
            "guard_contract_error_count": snap["guard_contract_error_count"],
            "guard_reader_leaks": snap["guard_reader_leaks"],
            "guard_window_disabled": snap["guard_window_disabled"],
        }
        status_code = 200
        if is_deep:
            gw_ok, gw_status, gw_err = probe_upstream_gateway(
                config,
                http_open=self.http_open,
                timeout=float(getattr(config, "health_deep_timeout_sec", 3.0)),
                rid=rid,
            )
            state.set_gateway_ok(gw_ok)
            payload["gateway_ok"] = gw_ok
            payload["gateway_status"] = gw_status
            if not gw_ok:
                payload["ok"] = False
                payload["gateway_error"] = gw_err
                status_code = 503
        self._send_json_error(status_code, payload)

    def _forward(self) -> None:
        config = self._get_config()
        t_req_start = self.monotonic_fn()
        rid = resolve_request_id(self.headers.get("X-Request-ID"))
        self._current_rid = rid
        denied = self._validate_boundary(config)
        if denied is not None:
            norm_path, status_code, result_class = denied
            err_type = "forbidden" if status_code == 403 else "method_not_allowed"
            cancelled = self._send_json_error(
                status_code,
                {"error": {"type": err_type, "code": result_class, "message": "Request blocked by local relay policy."}},
            )
            t_end = self.monotonic_fn()
            self._emit_observe(
                config, rid=rid, attempt=0, final=True, method=self.command, route=norm_path or "<invalid>",
                features=extract_sanitized_request_features("", None), preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None, first_content_ms=None, first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start), cancelled=cancelled, status=status_code,
                retry_reason="none", result_class=result_class,
            )
            return

        route_path, _ = _normalize_route_path(self.path)
        state = self._get_state()
        if self.command == "GET" and route_path == "/_relay/health":
            self._handle_health(config, state, rid)
            return

        auth_ok, auth_msg = self._check_client_auth(config, route_path)
        if not auth_ok:
            state.inc_auth_blocked()
            if route_path == "/v1/messages":
                err_payload = {"type": "error", "error": {"type": "authentication_error", "message": auth_msg}}
            else:
                err_payload = {"error": {"type": "authentication_error", "code": "unauthorized", "message": auth_msg}}
            cancelled = self._send_json_error(401, err_payload)
            t_end = self.monotonic_fn()
            self._emit_observe(
                config, rid=rid, attempt=0, final=True, method=self.command, route=route_path,
                features=extract_sanitized_request_features(route_path, None), preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None, first_content_ms=None, first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start), cancelled=cancelled, status=401,
                retry_reason="none", result_class="unauthorized",
            )
            return

        state.enter_request()
        try:
            self._forward_allowed(config, route_path, rid, t_req_start)
        finally:
            state.leave_request()

    def _prepare_chat_request(
        self,
        config: RelayConfig,
        route_path: str,
        body: bytes | None,
    ) -> tuple[bytes | None, bytes | None, dict[str, Any], dict | None, dict[str, Any] | None, str | None]:
        """Single-pass JSON parse, telemetry feature extraction, budget preprocess, and optional anchor."""
        if not body or self.command != "POST" or route_path != "/v1/chat/completions":
            return body, body, extract_sanitized_request_features(route_path, body), None, None, None
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            feats = extract_sanitized_request_features(route_path, None)
            feats["body_B"] = len(body)
            return body, body, feats, None, None, None
        if not isinstance(parsed, dict):
            feats = extract_sanitized_request_features(route_path, None)
            feats["body_B"] = len(body)
            return body, body, feats, None, None, None

        features = extract_sanitized_request_features_from_payload(route_path, parsed, body_b=len(body))
        out_body, budget_telem, overflow_err, final_payload, final_est = _preprocess_chat_payload_internal(
            parsed, body,
            max_prompt_bytes=config.max_inline_prompt_bytes,
            max_attachments=config.max_attachments,
            budget_mode=config.budget_mode,
            overflow_mode=config.overflow_mode,
            budget_c_read_bytes=_resolve_effective_budget_c_read_bytes(config),
            budget_reserve_bytes=config.budget_reserve_bytes,
            budget_inline_target_bytes=config.budget_inline_target_bytes,
            enable_overflow_400=config.enable_overflow_400,
            mutate_in_place=True,
        )
        if budget_telem is not None:
            features["budget_telemetry"] = budget_telem
        if overflow_err is not None:
            return out_body, out_body, features, overflow_err, None, None

        features["telemetry_est_B"] = final_est
        named_tool = _extract_named_tool(final_payload)
        pre_anchor_body = out_body
        pre_anchor_parsed: dict[str, Any] | None = final_payload

        if config.anchor and out_body:
            rg = _load_relay_guard_module()
            if rg is not None:
                gctx_a = rg.extract_guard_context(final_payload, guard_mode=config.guard_mode, remaining_retries=0)
                budget_ok = not bool(isinstance(budget_telem, dict) and budget_telem.get("overflow_detected"))
                anchored_payload, anchored = rg.apply_short_anchor(
                    final_payload, anchor=True, local_task=gctx_a.local_task, budget_allows=budget_ok
                )
                if anchored:
                    out_body = json.dumps(anchored_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    pre_anchor_parsed = None

        return out_body, pre_anchor_body, features, None, pre_anchor_parsed, named_tool

    def _finish_buffered_error(
        self,
        config: RelayConfig,
        *,
        rid: str,
        ledger: RequestAttemptLedger,
        route_path: str,
        features: dict[str, Any],
        preprocess_ms: float | None,
        t_req_start: float,
        ttfb_sec: float | None,
        status: int,
        headers: Any,
        body: bytes,
        retry_reason: str,
        include_stop_reason: bool = True,
    ) -> None:
        cancelled = self._send_buffered_response(status, headers, body)
        ledger.mark_committed()
        t_end = self.monotonic_fn()
        self._emit_observe(
            config, rid=rid, attempt=ledger.attempts_issued, final=True, method=self.command, route=route_path,
            features=features, preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(ttfb_sec) if ttfb_sec is not None else None,
            first_content_ms=None, first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start), cancelled=cancelled, status=status,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else _classify_http_status(status),
            committed=ledger.committed,
            stop_reason=ledger.terminal_stop_reason if include_stop_reason else None,
        )

    def _finish_cancelled_or_connect_error(
        self,
        config: RelayConfig,
        *,
        rid: str,
        ledger: RequestAttemptLedger,
        route_path: str,
        features: dict[str, Any],
        preprocess_ms: float | None,
        t_req_start: float,
        retry_reason: str,
        err: BaseException,
    ) -> None:
        t_end = self.monotonic_fn()
        if isinstance(err, _ClientDisconnectedError):
            ledger.mark_cancelled()
            self._emit_observe(
                config, rid=rid, attempt=ledger.attempts_issued, final=True, method=self.command, route=route_path,
                features=features, preprocess_ms=preprocess_ms, ttfb_event_ms=None, first_content_ms=None,
                first_emit_ms=None, total_ms=_round_ms(t_end - t_req_start), cancelled=True, status=499,
                retry_reason=retry_reason, result_class="cancelled", committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason or "cancelled",
            )
            return
        cancelled = self._send_json_error(502, {"error": {"message": f"relay cannot reach the local interface: {err}"}})
        ledger.mark_committed()
        t_end = self.monotonic_fn()
        self._emit_observe(
            config, rid=rid, attempt=ledger.attempts_issued, final=True, method=self.command, route=route_path,
            features=features, preprocess_ms=preprocess_ms, ttfb_event_ms=None, first_content_ms=None,
            first_emit_ms=_round_ms(t_end - t_req_start), total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled, status=502, retry_reason=retry_reason,
            result_class="upstream_connect_error", committed=ledger.committed,
        )

    def _handle_502_retry(
        self,
        config: RelayConfig,
        coordinator: ResetCoordinator,
        body: bytes | None,
        pre_anchor_body: bytes | None,
        pre_anchor_parsed: dict[str, Any] | None,
        *,
        err: urllib.error.HTTPError,
        route_path: str,
        rid: str,
        ledger: RequestAttemptLedger,
        features: dict[str, Any],
        t_req_start: float,
        t_up_start: float,
        preprocess_ms: float | None,
    ) -> None:
        t_err = self.monotonic_fn()
        try:
            err_body, err_headers, err_code = err.read(), err.headers, err.code
        finally:
            err.close()

        is_terminal = ledger.check_http_error_terminal(err_code, err_body)
        if err_code != 502 or is_terminal or not ledger.can_retry("502_retry", t_err):
            self._finish_buffered_error(
                config, rid=rid, ledger=ledger, route_path=route_path, features=features,
                preprocess_ms=preprocess_ms, t_req_start=t_req_start, ttfb_sec=t_err - t_up_start,
                status=err_code, headers=err_headers, body=err_body, retry_reason="none",
            )
            return

        if is_proxy_unavailable_error(err_code, err_body):
            if (
                config.proxy_enabled and config.proxy_host and config.proxy_port > 0
                and not self.probe_fn(config.proxy_host, config.proxy_port, config.probe_timeout_sec)
            ):
                cancelled = self._send_json_error(
                    502,
                    {"error": {"type": "local_proxy_unreachable", "message": f"本机代理 {config.proxy_host}:{config.proxy_port} 未连通，请检查本地代理软件（如 Clash Verge）是否已开启。"}},
                )
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config, rid=rid, attempt=ledger.attempts_issued, final=True, method=self.command, route=route_path,
                    features=features, preprocess_ms=preprocess_ms, ttfb_event_ms=_round_ms(t_err - t_up_start),
                    first_content_ms=None, first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start), cancelled=cancelled, status=502,
                    retry_reason="none", result_class="proxy_unreachable", committed=ledger.committed,
                )
                return
            retry_reason = "proxy_unavailable"
            coordinator.try_reset_proxies(config, http_open=self.http_open)
        elif is_transient_502_error(err_code, err_body):
            retry_reason = "transient_502"
            delay = max(0.0, float(config.transient_retry_delay_sec))
            if delay > 0.0:
                if not ledger.has_budget_for_wait(delay, self.monotonic_fn()):
                    ledger.stop_retries("deadline_exceeded")
                    self._finish_buffered_error(
                        config, rid=rid, ledger=ledger, route_path=route_path, features=features,
                        preprocess_ms=preprocess_ms, t_req_start=t_req_start, ttfb_sec=t_err - t_up_start,
                        status=err_code, headers=err_headers, body=err_body, retry_reason="deadline_exceeded",
                    )
                    return
                time.sleep(delay)
        else:
            self._finish_buffered_error(
                config, rid=rid, ledger=ledger, route_path=route_path, features=features,
                preprocess_ms=preprocess_ms, t_req_start=t_req_start, ttfb_sec=t_err - t_up_start,
                status=err_code, headers=err_headers, body=err_body, retry_reason="none", include_stop_reason=False,
            )
            return

        t_retry_start = self.monotonic_fn()
        retry_timeout = ledger.effective_timeout(config.upstream_timeout_sec, t_retry_start)
        if not ledger.can_retry("502_retry", t_retry_start) or retry_timeout <= 0.0:
            ledger.stop_retries("deadline_exceeded")
            self._finish_buffered_error(
                config, rid=rid, ledger=ledger, route_path=route_path, features=features,
                preprocess_ms=preprocess_ms, t_req_start=t_req_start, ttfb_sec=t_err - t_up_start,
                status=err_code, headers=err_headers, body=err_body, retry_reason="deadline_exceeded",
            )
            return

        self._emit_observe(
            config, rid=rid, attempt=ledger.attempts_issued, final=False, method=self.command, route=route_path,
            features=features, preprocess_ms=preprocess_ms, ttfb_event_ms=_round_ms(t_err - t_up_start),
            first_content_ms=None, first_emit_ms=None, total_ms=_round_ms(t_err - t_req_start),
            cancelled=False, status=err_code, retry_reason=retry_reason, result_class="upstream_502", committed=False,
        )
        ledger.consume_retry("502_retry")
        try:
            retry_resp = self._open_upstream(self._build_upstream_request(config, body), timeout=retry_timeout, ledger=ledger)
        except urllib.error.HTTPError as retry_err:
            t_rerr = self.monotonic_fn()
            try:
                r_body, r_headers, r_code = retry_err.read(), retry_err.headers, retry_err.code
            finally:
                retry_err.close()
            ledger.check_http_error_terminal(r_code, r_body)
            self._finish_buffered_error(
                config, rid=rid, ledger=ledger, route_path=route_path, features=features,
                preprocess_ms=preprocess_ms, t_req_start=t_req_start, ttfb_sec=t_rerr - t_retry_start,
                status=r_code, headers=r_headers, body=r_body, retry_reason=retry_reason,
            )
            return
        except (_ClientDisconnectedError, OSError) as retry_err:
            self._finish_cancelled_or_connect_error(
                config, rid=rid, ledger=ledger, route_path=route_path, features=features,
                preprocess_ms=preprocess_ms, t_req_start=t_req_start, retry_reason=retry_reason, err=retry_err,
            )
            return

        self._stream_response(
            retry_resp, config=config, request_body=body, orig_request_body=pre_anchor_body,
            orig_parsed_payload=pre_anchor_parsed, route_path=route_path, rid=rid, ledger=ledger,
            features=features, t_req_start=t_req_start, t_up_start=t_retry_start, preprocess_ms=preprocess_ms,
            retry_reason=retry_reason, allow_fallback=False, allow_guard_retry=False,
        )

    def _forward_allowed(self, config: RelayConfig, route_path: str, rid: str, t_req_start: float) -> None:
        if self.command == "POST" and route_path == "/v1/messages":
            self._handle_anthropic_messages(config, route_path, rid, t_req_start)
            return

        coordinator = self._get_coordinator()
        try:
            raw_body, ok = self._read_request_body()
        except RequestBodyTooLargeError as err:
            cancelled = self._send_json_error(
                413,
                {"error": {"type": "payload_too_large", "code": "payload_too_large", "message": str(err)}},
            )
            t_end = self.monotonic_fn()
            self._emit_observe(
                config, rid=rid, attempt=0, final=True, method=self.command, route=route_path,
                features=extract_sanitized_request_features(route_path, None), preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None, first_content_ms=None, first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start), cancelled=cancelled, status=413,
                retry_reason="none", result_class="payload_too_large",
            )
            return
        if not ok:
            cancelled = self._send_json_error(
                400, {"error": {"type": "invalid_request_error", "message": "Invalid Content-Length or chunked request body."}}
            )
            t_end = self.monotonic_fn()
            self._emit_observe(
                config, rid=rid, attempt=0, final=True, method=self.command, route=route_path,
                features=extract_sanitized_request_features(route_path, None), preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None, first_content_ms=None, first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start), cancelled=cancelled, status=400,
                retry_reason="none", result_class="invalid_request",
            )
            return

        body, pre_anchor_body, features, overflow_err, pre_anchor_parsed, named_tool = self._prepare_chat_request(
            config, route_path, raw_body
        )
        if overflow_err is not None:
            cancelled = self._send_json_error(400, overflow_err)
            t_end = self.monotonic_fn()
            self._emit_observe(
                config, rid=rid, attempt=0, final=True, method=self.command, route=route_path,
                features=features, preprocess_ms=_round_ms(t_end - t_req_start), ttfb_event_ms=None,
                first_content_ms=None, first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start), cancelled=cancelled, status=400,
                retry_reason="none", result_class="context_overflow_400",
            )
            return

        preprocess_ms = _round_ms(self.monotonic_fn() - t_req_start)
        max_attempts = max(1, min(2, int(getattr(config, "max_relay_attempts", 2))))
        ledger = RequestAttemptLedger(
            rid=rid, max_relay_attempts=max_attempts,
            deadline_monotonic=t_req_start + max(1.0, float(config.upstream_timeout_sec)),
            tool_choice_mode=str(features.get("tool_choice_raw", "omitted")), named_tool=named_tool,
        )
        ledger.record_attempt()
        t_up_start = self.monotonic_fn()
        try:
            upstream_resp = self._open_upstream(self._build_upstream_request(config, body), timeout=config.upstream_timeout_sec, ledger=ledger)
            self._get_state().set_gateway_ok(True)
        except urllib.error.HTTPError as err:
            self._get_state().set_gateway_ok(True)
            self._handle_502_retry(
                config, coordinator, body, pre_anchor_body, pre_anchor_parsed,
                err=err, route_path=route_path, rid=rid, ledger=ledger, features=features,
                t_req_start=t_req_start, t_up_start=t_up_start, preprocess_ms=preprocess_ms,
            )
            return
        except (_ClientDisconnectedError, OSError) as err:
            if not isinstance(err, _ClientDisconnectedError):
                self._get_state().set_gateway_ok(False)
            self._finish_cancelled_or_connect_error(
                config, rid=rid, ledger=ledger, route_path=route_path, features=features,
                preprocess_ms=preprocess_ms, t_req_start=t_req_start, retry_reason="none", err=err,
            )
            return

        if self.command == "GET" and route_path == "/v1/models":
            t_head = self.monotonic_fn()
            with upstream_resp:
                status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
                resp_raw = upstream_resp.read()
                resp_headers = upstream_resp.headers
            if status == 200:
                resp_raw = enrich_models_response_body(self.path, resp_raw, default_context_length=config.context_length)
            cancelled = self._send_buffered_response(status, resp_headers, resp_raw)
            ledger.mark_committed()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config, rid=rid, attempt=ledger.attempts_issued, final=True, method=self.command, route=route_path,
                features=features, preprocess_ms=preprocess_ms, ttfb_event_ms=_round_ms(t_head - t_up_start),
                first_content_ms=_round_ms(t_head - t_up_start) if status == 200 else None,
                first_emit_ms=_round_ms(t_end - t_req_start), total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled, status=status, retry_reason="none",
                result_class="cancelled" if cancelled else _classify_http_status(status), committed=ledger.committed,
            )
            return

        self._stream_response(
            upstream_resp, config=config, request_body=body, orig_request_body=pre_anchor_body,
            orig_parsed_payload=pre_anchor_parsed, route_path=route_path, rid=rid, ledger=ledger,
            features=features, t_req_start=t_req_start, t_up_start=t_up_start, preprocess_ms=preprocess_ms,
            retry_reason="none",
        )

    do_GET = do_POST = do_DELETE = do_OPTIONS = do_PUT = do_PATCH = do_HEAD = do_TRACE = do_CONNECT = _forward

    def log_message(self, *args):
        if sys.stderr is not None:
            try:
                sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))
            except OSError:
                pass


def make_relay_handler(
    config: RelayConfig,
    reset_coordinator: ResetCoordinator | None = None,
    probe_fn: Callable[[str, int, float], bool] = probe_tcp_alive,
    http_open: Callable = loopback_urlopen,
    observe_logger: ObserveLogger | None = None,
    relay_state: RelayState | None = None,
) -> type[Relay]:
    coordinator = reset_coordinator or ResetCoordinator()
    state = relay_state or RelayState()
    logger = observe_logger
    if logger is None and config.observability_log_path is not None:
        logger = ObserveLogger(
            config.observability_log_path,
            max_bytes=config.observability_max_bytes,
            backup_count=config.observability_backup_count,
            retention_days=config.observability_retention_days,
        )

    class ConfiguredRelay(Relay):
        relay_config = config
        reset_coordinator = coordinator
        observe_logger = logger
        relay_state = state

    ConfiguredRelay.probe_fn = staticmethod(probe_fn)
    ConfiguredRelay.http_open = staticmethod(http_open)
    return ConfiguredRelay


def build_default_config(base_dir: Path | None = None, stack_config=None) -> RelayConfig:
    secret_base = base_dir if base_dir is not None else (stack_config.root if stack_config is not None else None)
    api_key = load_secret_text("api-key.txt", base_dir=secret_base)
    try:
        admin_token = load_secret_text("admin-token.txt", base_dir=secret_base)
    except FileNotFoundError:
        admin_token = ""

    if stack_config is None:
        rc = _load_runtime_config_module()
        if rc is not None:
            stack_config = rc.load_stack_config(root=base_dir if base_dir is not None else None, probe_proxy=False)

    if stack_config is not None:
        pol = getattr(stack_config, "relay_policy", None)
        pol_summary = (
            f"b={pol.budget_mode},o={pol.overflow_mode},g={pol.guard_mode},a={1 if pol.anchor else 0}"
            if pol is not None else "b=off,o=window,g=observe,a=0"
        )
        return RelayConfig(
            upstream=stack_config.gateway.base_url,
            api_key=api_key,
            admin_token=admin_token,
            proxy_host=stack_config.proxy.host,
            proxy_port=stack_config.proxy.port,
            proxy_enabled=stack_config.proxy.enabled,
            context_length=stack_config.relay.context_length,
            max_inline_prompt_bytes=stack_config.relay.max_inline_prompt_bytes,
            allowed_routes=getattr(stack_config.relay, "allowed_routes", DEFAULT_ALLOWED_ROUTES),
            observability_log_path=getattr(stack_config.relay, "observability_log_path", None),
            observability_max_bytes=getattr(stack_config.relay, "observability_max_bytes", 10 * 1024 * 1024),
            observability_backup_count=getattr(stack_config.relay, "observability_backup_count", 3),
            observability_retention_days=getattr(stack_config.relay, "observability_retention_days", 7),
            policy_summary=pol_summary,
            policy_source=pol.source if pol is not None else "default",
            budget_mode=pol.budget_mode if pol is not None else "off",
            overflow_mode=pol.overflow_mode if pol is not None else "window",
            budget_c_read_bytes=getattr(stack_config.relay, "budget_c_read_bytes", 150000),
            budget_reserve_bytes=getattr(stack_config.relay, "budget_reserve_bytes", 4000),
            budget_inline_target_bytes=getattr(stack_config.relay, "budget_inline_target_bytes", 124000),
            enable_overflow_400=getattr(stack_config.relay, "enable_overflow_400", False),
            guard_mode=pol.guard_mode if pol is not None else "observe",
            anchor=pol.anchor if pol is not None else False,
            guard_prelude_ms=getattr(stack_config.relay, "guard_prelude_ms", 250.0),
            guard_content_ms=getattr(stack_config.relay, "guard_content_ms", 180.0),
            guard_max_readers=getattr(stack_config.relay, "guard_max_readers", 8),
            cite_strip_enabled=getattr(stack_config.relay, "cite_strip_enabled", True),
            drop_late_reasoning_enabled=getattr(stack_config.relay, "drop_late_reasoning_enabled", True),
            config_path=getattr(stack_config, "config_path", None),
            listen_host=getattr(stack_config.relay, "host", "127.0.0.1"),
            client_auth_token=getattr(stack_config.relay, "client_auth_token", ""),
            allow_unauthenticated_lan=getattr(stack_config.relay, "allow_unauthenticated_lan", False),
            max_request_body_bytes=getattr(stack_config.relay, "max_request_body_bytes", DEFAULT_MAX_REQUEST_BODY_BYTES),
            max_relay_attempts=getattr(stack_config.relay, "max_relay_attempts", 2),
        )
    env_token = os.environ.get("WEBQUOTA_RELAY_TOKEN", "").strip()
    env_allow_lan = os.environ.get("WEBQUOTA_ALLOW_UNAUTHENTICATED_LAN", "").strip().lower() in ("1", "true", "yes", "on")
    return RelayConfig(
        api_key=api_key,
        admin_token=admin_token,
        client_auth_token=env_token,
        allow_unauthenticated_lan=env_allow_lan,
    )


class RelayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True
    error_log_path: Path | None = None

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address) -> None:
        exc_type, _, _ = sys.exc_info()
        if exc_type is not None and issubclass(exc_type, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        try:
            err_log = self.error_log_path or (Path(__file__).resolve().parents[1] / "relay-error.log")
            with err_log.open("a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {exc_type.__name__ if exc_type else 'Error'}\n")
        except OSError:
            pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local relay for the decoupled web-quota stack")
    parser.add_argument("positional_port", nargs="?", type=int, help="Legacy positional listen port")
    parser.add_argument("--host", default=None, help="Listen host (default from config)")
    parser.add_argument("--port", type=int, default=None, help="Listen port (default from config)")
    parser.add_argument("--upstream", default=None, help="Upstream gateway base URL")
    parser.add_argument("--proxy-host", default=None, help="Local proxy host for availability probe")
    parser.add_argument("--proxy-port", type=int, default=None, help="Local proxy port for availability probe")
    parser.add_argument("--config", default=None, help="Optional path to stack-config.json")
    parser.add_argument("--root", default=None, help="Optional stack root directory")
    parser.add_argument(
        "--signal-exit",
        action="store_true",
        help="Signal a running relay instance on --port to shut down gracefully (Windows)",
    )
    return parser.parse_args(argv)


def _is_container_runtime(env: dict[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    if str(environ.get("WEBQUOTA_ALLOW_CONTAINER_BIND", "")).strip().lower() in ("1", "true", "yes", "on"):
        return True
    if str(environ.get("WEBQUOTA_APP_DIR", "")).strip():
        return True
    return Path("/.dockerenv").is_file()


def _resolve_listen_host(raw_host: str, default_host: str = "127.0.0.1", *, env: dict[str, str] | None = None) -> str:
    host = (raw_host or default_host).strip() or default_host
    low = host.lower()
    if low in LOOPBACK_HOSTS:
        return host
    if low in ("0.0.0.0", "::", "[::]") and _is_container_runtime(env):
        return "::" if low == "[::]" else host
    return default_host


def main(argv: list[str] | None = None) -> None:
    ns = parse_args(sys.argv[1:] if argv is None else argv)
    rc = _load_runtime_config_module()
    stack_cfg = rc.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True) if rc is not None else None
    default_host = getattr(rc, "DEFAULT_RELAY_HOST", "127.0.0.1") if rc is not None else "127.0.0.1"
    default_port = getattr(rc, "DEFAULT_RELAY_PORT", 8084) if rc is not None else 8084
    raw_host = (ns.host or (stack_cfg.relay.host if stack_cfg else default_host)).strip()
    host = _resolve_listen_host(raw_host, default_host)
    port = (
        ns.port if ns.port is not None
        else (ns.positional_port if ns.positional_port is not None else (stack_cfg.relay.port if stack_cfg else default_port))
    )
    if getattr(ns, "signal_exit", False):
        if rc is not None and rc.signal_named_exit_event(rc.relay_exit_event_name(port)):
            return
        raise SystemExit(1)
    config = build_default_config(base_dir=Path(ns.root) if ns.root else None, stack_config=stack_cfg)
    config.listen_host = host
    if ns.upstream:
        config.upstream = ns.upstream.rstrip("/")
    if ns.proxy_host is not None:
        config.proxy_host = ns.proxy_host
    if ns.proxy_port is not None:
        config.proxy_port = ns.proxy_port
        config.proxy_enabled = ns.proxy_port > 0

    try:
        validate_listen_security(
            host,
            config.client_auth_token,
            allow_unauthenticated_lan=config.allow_unauthenticated_lan,
        )
    except RuntimeError as sec_err:
        if sys.stderr is not None:
            try:
                sys.stderr.write(f"ERROR: {sec_err}\n")
                sys.stderr.flush()
            except OSError:
                pass
        raise SystemExit(2) from sec_err

    coordinator = ResetCoordinator()
    handler_cls = make_relay_handler(config=config, reset_coordinator=coordinator)
    server = RelayHTTPServer((host, port), handler_cls)
    if stack_cfg is not None:
        server.error_log_path = stack_cfg.root / "relay-error.log"

    def _graceful_stop(_signum, _frame) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _graceful_stop)
            except (ValueError, OSError):
                pass
    if rc is not None:
        rc.start_named_exit_event_watcher(
            rc.relay_exit_event_name(server.server_address[1]),
            lambda: threading.Thread(target=server.shutdown, daemon=True).start(),
        )

    if sys.stdout is not None:
        try:
            print(f"relay listening on http://{host}:{port} -> {config.upstream}", flush=True)
        except OSError:
            pass
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
