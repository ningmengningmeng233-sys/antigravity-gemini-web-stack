"""Local OpenAI & MCP relay for the decoupled Gemini Web2API stack.

Adds the local API key before forwarding to the upstream gateway, handles
transient 502 / proxy-cooldown auto-recovery, normalizes tool schemas and
context budgets, and exposes a local liveness endpoint (`GET /_relay/health`).
Zero third-party dependencies.
"""
import argparse
import copy
import datetime
import http.client
import importlib.util
import io
import json
import os
import queue
import re
import secrets
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable


def _load_runtime_config_module():
    mod_name = "runtime_config"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    cfg_path = Path(__file__).resolve().parent / "runtime_config.py"
    if not cfg_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, cfg_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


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


def _load_relay_guard_module():
    mod_name = "relay_guard"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    mod_path = Path(__file__).resolve().parent / "relay_guard.py"
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_relay_cite_module():
    mod_name = "relay_cite"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    mod_path = Path(__file__).resolve().parent / "relay_cite.py"
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_relay_anthropic_module():
    mod_name = "relay_anthropic"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    mod_path = Path(__file__).resolve().parent / "relay_anthropic.py"
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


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
        st = p.stat()
        mtime_ns = st.st_mtime_ns
        key = str(p)
        with _HOT_C_READ_LOCK:
            cached = _HOT_C_READ_CACHE.get(key)
            if cached is not None and cached[0] == mtime_ns:
                return cached[1]
        rc = _load_runtime_config_module()
        if rc is not None and hasattr(rc, "read_hot_budget_c_read_bytes"):
            val = int(rc.read_hot_budget_c_read_bytes(p, fallback=base))
        else:
            val = base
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
    if config is None or not raw_body:
        return raw_body
    if not bool(getattr(config, "cite_strip_enabled", True)):
        return raw_body
    rcite = _load_relay_cite_module()
    if rcite is None:
        return raw_body
    res = rcite.cite_json(raw_body)
    return res if isinstance(res, bytes) else raw_body


UPSTREAM = "http://127.0.0.1:8083"
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def loopback_urlopen(req, timeout=None):
    return _LOOPBACK_OPENER.open(req, timeout=timeout)


class _ClientDisconnectedError(OSError):
    """Raised when the downstream client TCP socket closes while awaiting upstream."""


def _is_socket_eof_or_closed(sock: socket.socket) -> bool:
    """Non-destructively check whether a client socket has received FIN/RST (EOF)."""
    try:
        fd = sock.fileno()
        if fd < 0:
            return True
        rlist, _, xlist = select.select([sock], [], [sock], 0.25)
        if xlist:
            return True
        if not rlist:
            return False
        data = sock.recv(1, socket.MSG_PEEK)
        return len(data) == 0
    except (BlockingIOError, InterruptedError):
        return False
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError, ValueError):
        return True


def _abort_http_connection(conn: http.client.HTTPConnection | None) -> None:
    if conn is None:
        return
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
    try:
        conn.close()
    except OSError:
        pass


class ClientDisconnectWatcher:
    """Background lightweight watcher that aborts an upstream loopback connection within ~0.25s of client EOF."""

    def __init__(
        self,
        client_sock: object,
        on_disconnect: Callable[[], None] | None = None,
    ) -> None:
        self._sock = client_sock if isinstance(client_sock, socket.socket) else None
        self._on_disconnect = on_disconnect
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self.disconnected = False
        self._thread: threading.Thread | None = None

    def attach_connection(self, conn: http.client.HTTPConnection | None) -> None:
        abort_now = False
        with self._lock:
            self._conn = conn
            abort_now = self.disconnected and conn is not None
        if abort_now:
            _abort_http_connection(conn)

    def start(self) -> None:
        if self._sock is None:
            return
        try:
            if self._sock.fileno() < 0:
                return
        except OSError:
            return
        t = threading.Thread(target=self._run, name="relay-client-watch", daemon=True)
        self._thread = t
        t.start()

    def _run(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                fd = sock.fileno()
                if fd < 0:
                    self._trigger()
                    return
                rlist, _, xlist = select.select([sock], [], [sock], 0.25)
                if self._stop.is_set():
                    return
                if xlist:
                    self._trigger()
                    return
                if not rlist:
                    continue
                data = sock.recv(1, socket.MSG_PEEK)
                if len(data) == 0:
                    self._trigger()
                    return
                # Unexpected unread client data (not EOF): stop polling rather than spinning or false-cancelling.
                return
            except (BlockingIOError, InterruptedError):
                continue
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError, ValueError):
                if not self._stop.is_set():
                    self._trigger()
                return

    def _trigger(self) -> None:
        with self._lock:
            if self.disconnected:
                return
            self.disconnected = True
            conn = self._conn
        _abort_http_connection(conn)
        cb = self._on_disconnect
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._conn = None


class _CancellableHTTPResponse:
    """Adapter around http.client.HTTPResponse matching urllib's context-manager & read1 interface."""

    def __init__(
        self,
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
        watcher: ClientDisconnectWatcher | None,
    ) -> None:
        self._conn = conn
        self._resp = resp
        self._watcher = watcher
        self.status = resp.status
        self.code = resp.status
        self.headers = resp.headers
        self._closed = False

    def read(self, amt: int | None = None) -> bytes:
        try:
            return self._resp.read(amt) if amt is not None else self._resp.read()
        except (OSError, http.client.HTTPException):
            if self._watcher is not None and self._watcher.disconnected:
                raise _ClientDisconnectedError("client disconnected during upstream read")
            raise

    def read1(self, amt: int = 4096) -> bytes:
        try:
            fn = getattr(self._resp, "read1", None)
            return fn(amt) if fn is not None else self._resp.read(amt)
        except (OSError, http.client.HTTPException):
            if self._watcher is not None and self._watcher.disconnected:
                raise _ClientDisconnectedError("client disconnected during upstream stream")
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._watcher is not None:
            self._watcher.stop()
        try:
            self._resp.close()
        except OSError:
            pass
        try:
            self._conn.close()
        except OSError:
            pass

    def __enter__(self) -> "_CancellableHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False


def open_cancellable_loopback(
    req: urllib.request.Request,
    timeout: float | None,
    client_sock: object,
    on_disconnect: Callable[[], None] | None = None,
):
    """Open a local HTTP/1.1 loopback request that aborts immediately when `client_sock` disconnects."""
    parsed = urllib.parse.urlsplit(req.full_url)
    if parsed.scheme.lower() != "http" or not parsed.hostname:
        return loopback_urlopen(req, timeout=timeout)

    host = parsed.hostname
    port = parsed.port or 80
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"

    body = req.data
    headers = {k: v for k, v in req.header_items()}
    has_conn = any(k.lower() == "connection" for k in headers)
    if not has_conn:
        headers["Connection"] = "close"
    if body is not None and not any(k.lower() == "content-length" for k in headers):
        headers["Content-Length"] = str(len(body))

    watcher = ClientDisconnectWatcher(client_sock, on_disconnect=on_disconnect)
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    watcher.attach_connection(conn)
    watcher.start()
    try:
        if watcher.disconnected:
            raise _ClientDisconnectedError("client already disconnected before upstream send")
        conn.request(req.get_method(), target, body=body, headers=headers)
        resp = conn.getresponse()
        if watcher.disconnected:
            try:
                resp.close()
            except OSError:
                pass
            raise _ClientDisconnectedError("client disconnected while awaiting upstream headers")
        if resp.status >= 400:
            err_body = resp.read()
            err_headers = resp.headers
            status_code = resp.status
            reason = resp.reason
            watcher.stop()
            try:
                resp.close()
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            raise urllib.error.HTTPError(
                req.full_url,
                status_code,
                reason,
                err_headers,
                io.BytesIO(err_body),
            )
        return _CancellableHTTPResponse(conn, resp, watcher)
    except urllib.error.HTTPError:
        raise
    except (OSError, http.client.HTTPException):
        disconnected = watcher.disconnected
        watcher.stop()
        _abort_http_connection(conn)
        if disconnected:
            raise _ClientDisconnectedError("client disconnected during upstream request")
        raise


HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "authorization",
    "x-api-key",
    "x-goog-api-key",
    "accept-encoding",
}


def resolve_secret_path(filename: str, base_dir: Path | None = None) -> Path:
    base = Path(base_dir).resolve() if base_dir is not None else Path(__file__).resolve().parent
    for candidate in (base / filename, base.parent / filename):
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(f"Secret file not found in {base} or {base.parent}: {filename}")


def load_secret_text(filename: str, base_dir: Path | None = None) -> str:
    return resolve_secret_path(filename, base_dir=base_dir).read_text(encoding="utf-8").strip()


DEFAULT_ALLOWED_ROUTES = (
    "GET /_relay/health",
    "GET /v1/models",
    "POST /v1/chat/completions",
    "POST /v1/messages",
    "POST /mcp",
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
VALID_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
_SAFE_MODEL_RE = re.compile(r"[^a-zA-Z0-9._:/-]")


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


def _is_allowed_host_header(host_header: str | None) -> bool:
    if not host_header:
        return True
    raw = host_header.strip().lower()
    if not raw:
        return True
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        host_part = raw[: end + 1]
    else:
        host_part = raw.split(":", 1)[0]
    return host_part in LOOPBACK_HOSTS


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


def extract_sanitized_request_features(route_path: str, body: bytes | None) -> dict:
    """Extract strictly de-identified numeric/enum telemetry from a request body.

    Never captures prompt text, tool arguments, headers, secrets, or user identifiers.
    """
    body_b = len(body) if body else 0
    feats = {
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
    if not body or route_path != "/v1/chat/completions":
        return feats
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return feats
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
    tools_b = 0
    if isinstance(tools, list) and tools:
        feats["tool_count"] = len(tools)
        tools_b = len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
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
            if role == "tool" and idx < old_cutoff:
                content = msg.get("content")
                if isinstance(content, str):
                    old_tool_b += len(content.encode("utf-8"))
                elif content is not None:
                    norm_s = _stringify_tool_content(content) or ""
                    old_tool_b += len(norm_s.encode("utf-8"))
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in ATTACHMENT_PART_TYPES:
                        has_attach = True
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


def probe_tcp_alive(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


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


_NO_PROXY_RESET_NEEDLES = (
    b"rate_limit",
    b"ip_slot_full",
    b"too many requests",
    b"quota",
    b"downgraded",
    b"unauthorized",
    b"forbidden",
    b"invalid api key",
    b"cookie",
    b"sign in",
    b"login",
)


def is_proxy_unavailable_error(status: int, body: bytes) -> bool:
    if status != 502:
        return False
    low = body.lower()
    if any(needle in low for needle in _NO_PROXY_RESET_NEEDLES):
        return False
    return (
        b"proxy_unavailable" in low
        or b"proxyconnect tcp" in low
        or (b"connectex" in low and (b"127.0.0.1:" in low or b"actively refused" in low or "积极拒绝".encode("utf-8") in body))
    )


def is_transient_502_error(status: int, body: bytes) -> bool:
    if status != 502:
        return False
    low = body.lower()
    return (
        b"no content frame" in low
        or b"unexpected eof" in low
        or b": eof" in low
        or b"tls handshake timeout" in low
        or b"connection reset by peer" in low
        or b"broken pipe" in low
        or b"wsarecv" in low
        or b"wsasend" in low
        or b"forcibly closed" in low
        or b"stream error" in low
        or b"rst_stream" in low
        or b"inner[31]" in low
        or "远程主机强迫关闭".encode("utf-8") in body
        or "中止了一个已建立的连接".encode("utf-8") in body
    )


def is_retryable_sse_error(error_obj: object) -> bool:
    """Return True when an in-stream SSE error is a transient empty-frame / upstream hiccup."""
    if not isinstance(error_obj, dict):
        return False
    msg = str(error_obj.get("message") or "").lower()
    err_type = str(error_obj.get("type") or "").lower()
    if any(
        needle in msg
        for needle in (
            "no content frame",
            "inner[31]",
            "failure reply",
            "unexpected eof",
            "connection reset",
        )
    ):
        return True
    return err_type == "upstream_error" and "empty" in msg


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


_TERMINAL_BODY_NEEDLES = (
    b"ip_slot_full",
    b"concurrent",
    b"rate_limit",
    b"too many requests",
    b"unauthorized",
    b"forbidden",
    b"invalid api key",
)


@dataclass
class RequestAttemptLedger:
    """Unified per-rid attempt, commit, and mutual-exclusion ledger (v2.1 P0-1).

    Shared across ALL outbound paths (502 retry, empty-stream fallback, guard correction,
    normal SSE, hold-window SSE, non-streaming) so that:
      - Total 8084 outbound attempts per rid is STRICTLY <= max_relay_attempts (2, including initial).
      - 502 retry, empty-stream fallback, and guard semantic correction are strictly mutually exclusive.
      - Once response headers/heartbeat/content/tool_delta are committed (or on 400/401/403/429,
        ip_slot_full/concurrent, timeout, client cancel), ALL further retries are permanently closed.
    """

    rid: str
    max_relay_attempts: int = 2
    deadline_monotonic: float = 0.0
    attempts_issued: int = 0
    retry_kind_used: str | None = None
    committed: bool = False
    saw_tool_delta: bool = False
    cancelled: bool = False
    terminal_stop_reason: str | None = None
    tool_choice_mode: str = "omitted"
    named_tool: str | None = None

    def is_expired(self, now_monotonic: float) -> bool:
        return self.deadline_monotonic > 0.0 and now_monotonic >= self.deadline_monotonic

    def remaining_sec(self, now_monotonic: float) -> float | None:
        if self.deadline_monotonic <= 0.0:
            return None
        return self.deadline_monotonic - now_monotonic

    def has_budget_for_wait(self, wait_sec: float, now_monotonic: float) -> bool:
        rem = self.remaining_sec(now_monotonic)
        if rem is None:
            return True
        return rem > max(0.0, float(wait_sec))

    def effective_timeout(self, default_timeout: float, now_monotonic: float) -> float:
        rem = self.remaining_sec(now_monotonic)
        if rem is None:
            return float(default_timeout)
        return min(float(default_timeout), max(0.0, rem))

    def record_attempt(self) -> int:
        self.attempts_issued += 1
        return self.attempts_issued

    def mark_committed(self) -> None:
        self.committed = True

    def mark_tool_delta(self) -> None:
        self.saw_tool_delta = True

    def mark_cancelled(self) -> None:
        self.cancelled = True
        if self.terminal_stop_reason is None:
            self.terminal_stop_reason = "cancelled"

    def stop_retries(self, reason: str) -> None:
        if self.terminal_stop_reason is None:
            self.terminal_stop_reason = reason

    def check_http_error_terminal(self, status: int, body: bytes = b"") -> bool:
        if status in (400, 401, 403, 429):
            self.stop_retries(f"http_{status}")
            return True
        if body:
            low = body.lower()
            if any(needle in low for needle in _TERMINAL_BODY_NEEDLES):
                self.stop_retries("slot_or_auth_or_rate_limit")
                return True
        return False

    def can_retry(self, kind: str, now_monotonic: float | None = None) -> bool:
        if self.committed:
            return False
        if self.saw_tool_delta:
            return False
        if self.cancelled or self.terminal_stop_reason is not None:
            return False
        if self.attempts_issued >= self.max_relay_attempts:
            return False
        if self.retry_kind_used is not None:
            return False
        if now_monotonic is not None and self.is_expired(now_monotonic):
            self.stop_retries("timeout")
            return False
        return True

    def consume_retry(self, kind: str) -> int:
        self.retry_kind_used = kind
        return self.record_attempt()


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


DEFAULT_CONTEXT_LENGTH = 1000000
MAX_INLINE_PROMPT_BYTES = 3800000
MAX_ATTACHMENTS_PER_REQUEST = 9
ATTACHMENT_PART_TYPES = ("image_url", "input_image", "file", "input_file", "input_audio", "audio_url")
MAX_TOOL_DESC_CHARS = 320
MAX_PROP_DESC_CHARS = 160
OLD_TOOL_RESULT_MAX_CHARS = 1200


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
        total += len(content.encode("utf-8"))
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                ptype = part.get("type")
                if ptype in ("text", "input_text") and isinstance(part.get("text"), str):
                    total += len(part["text"].encode("utf-8"))
                elif ptype in ATTACHMENT_PART_TYPES:
                    total += 64  # attachments are uploaded separately, not inline prompt text
            elif isinstance(part, str):
                total += len(part.encode("utf-8"))
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        total += len(json.dumps(tcs, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return total


def _estimate_payload_text_bytes(messages: list, tools: object) -> int:
    total = sum(_estimate_message_text_bytes(m) for m in messages if isinstance(m, dict))
    if isinstance(tools, list) and tools:
        total += len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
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
    if _estimate_payload_text_bytes(messages, tools) <= max_prompt_bytes:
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
            if isinstance(part, dict) and part.get("type") in ATTACHMENT_PART_TYPES:
                seen += 1
                if seen > max_attachments:
                    content[idx] = {
                        "type": "text",
                        "text": "[已省略较早的历史图片/文件附件，以满足网页端单次最多 10 个附件限制]",
                    }
                    changed = True
    return changed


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
    if eff_mode in ("shadow", "apply") and rb is not None:
        bcfg = rb.BudgetConfig(
            budget_mode=eff_mode,
            overflow_mode=overflow_mode,
            c_read_bytes=budget_c_read_bytes,
            reserve_bytes=budget_reserve_bytes,
            inline_target_bytes=budget_inline_target_bytes,
            enable_overflow_400=enable_overflow_400,
        )
        bres = rb.apply_layered_budget(payload, bcfg)
        budget_telemetry = bres.to_telemetry_dict()
        budget_telemetry["telemetry_est_B"] = post_norm_est
        if bres.reject_with_400 and bres.error_payload is not None:
            return body, budget_telemetry, bres.error_payload
        if eff_mode == "apply" and bres.changed:
            payload = bres.outbound_payload
            changed = True

    # Final hard-ceiling guard (v2.1 P0-2):
    # - Reuses exact same hard-protected set; NEVER drops user messages in off / shadow / apply.
    # - Under off / shadow: strictly zero message mutations; only records overflow telemetry if > max_prompt_bytes.
    # - Under apply: folds only eligible non-protected read-only groups; if protected floor still exceeds ceiling,
    #   either returns 400 context_length_exceeded (when enable_overflow_400=True) or keeps all user messages intact
    #   with explicit overflow telemetry (when enable_overflow_400=False).
    if rb is not None and hasattr(rb, "apply_hard_ceiling_guard"):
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
            return body, budget_telemetry, ceil_err
        if eff_mode == "apply" and ceil_changed:
            payload = payload_after_ceil
            changed = True
            if budget_telemetry is not None:
                new_p = rb.estimate_outbound_prompt_bytes(payload)
                budget_telemetry["budget_after_B"] = new_p
                budget_telemetry["budget_P_B"] = new_p
                budget_telemetry["budget_saved_B"] = max(0, int(budget_telemetry.get("budget_before_B", new_p)) - new_p)

    if not changed:
        return body, budget_telemetry, None
    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), budget_telemetry, None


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


def _extract_enabled_proxy_ids(payload: object) -> list[int | str]:
    items: list[object]
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        raw_items = payload.get("items")
        if raw_items is None:
            raw_items = payload.get("proxies")
        items = raw_items if isinstance(raw_items, list) else []
    else:
        items = []

    ids: list[int | str] = []
    for item in items:
        if isinstance(item, dict):
            if item.get("enabled") is not False and item.get("id") is not None:
                ids.append(item["id"])
        elif isinstance(item, (int, str)):
            ids.append(item)
    return ids or [1]


class ResetCoordinator:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_reset_at: float | None = None

    def try_reset_proxies(
        self,
        config: RelayConfig,
        http_open: Callable = loopback_urlopen,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> dict:
        with self._lock:
            now = now_fn()
            if (
                self._last_reset_at is not None
                and (now - self._last_reset_at) < config.reset_debounce_sec
            ):
                return {"attempted": False, "debounced": True, "reset_ids": []}

            reset_ids: list[int | str] = []
            base_url = config.upstream.rstrip("/")
            headers = {"Authorization": f"Bearer {config.admin_token}"}
            try:
                list_req = urllib.request.Request(
                    f"{base_url}/admin/api/proxies",
                    method="GET",
                    headers=headers,
                )
                with http_open(list_req, timeout=config.admin_timeout_sec) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))

                for pid in _extract_enabled_proxy_ids(payload):
                    reset_req = urllib.request.Request(
                        f"{base_url}/admin/api/proxies/{pid}/reset",
                        data=b"",
                        method="POST",
                        headers=headers,
                    )
                    with http_open(reset_req, timeout=config.admin_timeout_sec) as reset_resp:
                        reset_resp.read()
                    reset_ids.append(pid)

                self._last_reset_at = now_fn()
                return {"attempted": True, "debounced": False, "reset_ids": reset_ids}
            except (urllib.error.HTTPError, OSError, ValueError) as err:
                if isinstance(err, urllib.error.HTTPError):
                    try:
                        err.close()
                    except Exception:
                        pass
                self._last_reset_at = now_fn()
                return {
                    "attempted": True,
                    "debounced": False,
                    "reset_ids": reset_ids,
                    "error": type(err).__name__,
                }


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


class RelayState:
    """Thread-safe counters shared across requests on one relay server instance."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.in_flight = 0
        self.admin_blocked_count = 0
        self.cors_blocked_count = 0
        self.route_blocked_count = 0
        self.guard_corrected_count = 0
        self.guard_preserved_count = 0
        self.guard_contract_error_count = 0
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
                else {
                    "active_readers": 0,
                    "total_leaks": 0,
                    "consecutive_leaks": 0,
                    "window_disabled": False,
                    "semaphore_denied_count": 0,
                }
            )
            return {
                "in_flight": self.in_flight,
                "admin_blocked_count": self.admin_blocked_count,
                "cors_blocked_count": self.cors_blocked_count,
                "route_blocked_count": self.route_blocked_count,
                "guard_corrected_count": self.guard_corrected_count,
                "guard_preserved_count": self.guard_preserved_count,
                "guard_contract_error_count": self.guard_contract_error_count,
                "guard_reader_leaks": pool_snap["total_leaks"],
                "guard_window_disabled": pool_snap["window_disabled"],
            }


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
            "route": str(route)[:64],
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
            # Explicitly mark unchecked chat requests instead of omitting or faking 0 hits
            record["guard_checked"] = False
        logger.emit(record)

    def _build_upstream_request(
        self,
        config: RelayConfig,
        body: bytes | None,
        *,
        override_path: str | None = None,
    ) -> urllib.request.Request:
        target = config.upstream.rstrip("/") + (override_path if override_path is not None else self.path)
        request = urllib.request.Request(target, data=body, method=self.command)
        for name, value in self.headers.items():
            low = name.lower()
            if low in HOP_BY_HOP:
                continue
            if override_path is not None and low.startswith("anthropic-"):
                continue
            request.add_header(name, value)
        if override_path is not None and not request.has_header("Content-Type"):
            request.add_header("Content-Type", "application/json")
        request.add_header("Authorization", f"Bearer {config.api_key}")
        return request

    def _open_upstream(
        self,
        req: urllib.request.Request,
        timeout: float | None,
        ledger: RequestAttemptLedger | None = None,
    ):
        if self.http_open is loopback_urlopen:
            client_sock = getattr(self, "connection", None)
            if isinstance(client_sock, socket.socket):
                on_disc = ledger.mark_cancelled if ledger is not None else None
                return open_cancellable_loopback(
                    req,
                    timeout=timeout,
                    client_sock=client_sock,
                    on_disconnect=on_disc,
                )
        return self.http_open(req, timeout=timeout)

    def _send_json_error(self, status: int, payload_obj: dict) -> bool:
        payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            return False
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return True

    def _send_buffered_response(self, status: int, headers, body: bytes) -> bool:
        try:
            self.send_response(status)
            for name, value in headers.items():
                if name.lower() not in HOP_BY_HOP:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if body:
                self.wfile.write(body)
            self.wfile.flush()
            return False
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return True

    def _try_nonstream_sse_fallback(
        self,
        config: RelayConfig,
        request_body: bytes,
        *,
        emit_role: bool,
        emit_reasoning: bool,
        rid: str,
        ledger: RequestAttemptLedger,
        route_path: str,
        features: dict,
        preprocess_ms: float | None,
    ) -> tuple[list[bytes], str]:
        """Single-shot pre-commit non-stream fallback governed strictly by `ledger` (v2.1 P0-1).

        Invariants:
          - Must only run BEFORE response headers are committed (`not ledger.committed`).
          - Consumes the single mutually exclusive retry slot (`attempts_issued` becomes 2 max).
          - NEVER strips `tools` or `tool_choice`; NEVER falls back to plain_text for `required`/`named`.
          - Immediately stops on 400/401/403/429, ip_slot_full/concurrent, timeout, or any HTTP/IO error.
        """
        if not ledger.can_retry("empty_stream_fallback", self.monotonic_fn()):
            return [], "retry_blocked"

        has_tools = False
        declared_tools: frozenset[str] = frozenset()
        try:
            parsed_req = json.loads(request_body.decode("utf-8"))
            if isinstance(parsed_req, dict) and isinstance(parsed_req.get("tools"), list) and parsed_req["tools"]:
                has_tools = True
                names: set[str] = set()
                for spec in parsed_req["tools"]:
                    if not isinstance(spec, dict):
                        continue
                    fn_spec = spec.get("function") if spec.get("type") == "function" else spec
                    if isinstance(fn_spec, dict) and isinstance(fn_spec.get("name"), str) and fn_spec["name"].strip():
                        names.add(fn_spec["name"].strip())
                declared_tools = frozenset(names)
        except (UnicodeDecodeError, ValueError):
            parsed_req = None

        mode = "fence_nudge" if has_tools else "raw"
        nonstream_body = build_nonstream_fallback_body(request_body, mode=mode)
        if not nonstream_body:
            return [], "none"

        delay = min(max(0.0, float(config.transient_retry_delay_sec)), 1.0)
        if delay > 0.0:
            if not ledger.has_budget_for_wait(delay, self.monotonic_fn()):
                ledger.stop_retries("deadline_exceeded")
                return [], "deadline_exceeded"
            time.sleep(delay)

        # Re-check deadline, cancellation, and commit state strictly AFTER backoff sleep and BEFORE sending
        t_fb_start = self.monotonic_fn()
        fb_timeout = ledger.effective_timeout(config.upstream_timeout_sec, t_fb_start)
        if not ledger.can_retry("empty_stream_fallback", t_fb_start) or fb_timeout <= 0.0:
            ledger.stop_retries("deadline_exceeded")
            return [], "deadline_exceeded"

        cur_attempt = ledger.consume_retry("empty_stream_fallback")
        reason = f"sse_empty_{mode}"
        fb_req = self._build_upstream_request(config, nonstream_body)
        fb_status = 0
        raw = b""
        try:
            with self._open_upstream(fb_req, timeout=fb_timeout, ledger=ledger) as fb_resp:
                t_fb_head = self.monotonic_fn()
                fb_status = fb_resp.status if hasattr(fb_resp, "status") else fb_resp.code
                raw = fb_resp.read()
                if fb_status != 200:
                    ledger.check_http_error_terminal(fb_status, raw)
                    ledger.stop_retries(f"fallback_http_{fb_status}")
                    self._emit_observe(
                        config,
                        rid=rid,
                        attempt=cur_attempt,
                        final=False,
                        method=self.command,
                        route=route_path,
                        features=features,
                        preprocess_ms=preprocess_ms,
                        ttfb_event_ms=_round_ms(t_fb_head - t_fb_start),
                        first_content_ms=None,
                        first_emit_ms=None,
                        total_ms=_round_ms(self.monotonic_fn() - t_fb_start),
                        cancelled=False,
                        status=fb_status,
                        retry_reason=reason,
                        result_class=_classify_http_status(fb_status),
                        committed=ledger.committed,
                        stop_reason=ledger.terminal_stop_reason,
                    )
                    return [], reason
        except urllib.error.HTTPError as err:
            fb_status = err.code
            err_raw = b""
            try:
                err_raw = err.read()
            except Exception:
                pass
            finally:
                try:
                    err.close()
                except Exception:
                    pass
            ledger.check_http_error_terminal(fb_status, err_raw)
            ledger.stop_retries(f"fallback_http_{fb_status}")
            self._emit_observe(
                config,
                rid=rid,
                attempt=cur_attempt,
                final=False,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(self.monotonic_fn() - t_fb_start),
                first_content_ms=None,
                first_emit_ms=None,
                total_ms=_round_ms(self.monotonic_fn() - t_fb_start),
                cancelled=False,
                status=fb_status,
                retry_reason=reason,
                result_class=_classify_http_status(fb_status),
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason,
            )
            return [], reason
        except (OSError, http.client.HTTPException):
            ledger.stop_retries("fallback_connect_error")
            self._emit_observe(
                config,
                rid=rid,
                attempt=cur_attempt,
                final=False,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=None,
                total_ms=_round_ms(self.monotonic_fn() - t_fb_start),
                cancelled=False,
                status=502,
                retry_reason=reason,
                result_class="upstream_connect_error",
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason,
            )
            return [], reason

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            ledger.stop_retries("fallback_invalid_json")
            return [], reason
        if not isinstance(parsed, dict):
            ledger.stop_retries("fallback_invalid_payload")
            return [], reason

        # Enforce unified mandatory tool contract on fallback (every tool call must satisfy declared/named & JSON schema)
        if ledger.tool_choice_mode in ("required", "named"):
            choices = parsed.get("choices")
            ch0 = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
            msg0 = ch0.get("message") if isinstance(ch0.get("message"), dict) else {}
            tcs = msg0.get("tool_calls")
            if not isinstance(tcs, list) or not tcs:
                ledger.stop_retries("required_tool_unsatisfied")
                return [], "required_tool_unsatisfied"
            rg_mod = _load_relay_guard_module()
            if rg_mod is not None:
                ok_tc, err_tc = rg_mod.validate_tool_calls(
                    tcs,
                    declared_tools=declared_tools,
                    mode=ledger.tool_choice_mode,
                    named_tool=ledger.named_tool,
                )
                if not ok_tc:
                    stop_code = "named_tool_unsatisfied" if ledger.tool_choice_mode == "named" else "tool_contract_unsatisfied"
                    ledger.stop_retries(err_tc or stop_code)
                    return [], stop_code
            elif ledger.tool_choice_mode == "named" and ledger.named_tool:
                all_named = all(
                    isinstance(tc, dict)
                    and isinstance(tc.get("function"), dict)
                    and tc["function"].get("name") == ledger.named_tool
                    for tc in tcs
                )
                if not all_named:
                    ledger.stop_retries("named_tool_unsatisfied")
                    return [], "named_tool_unsatisfied"

        if getattr(config, "cite_strip_enabled", True):
            rcite = _load_relay_cite_module()
            if rcite is not None:
                rcite.cite_json_dict(parsed)

        events = completion_json_to_sse_chunks(
            parsed,
            emit_role=emit_role,
            emit_reasoning=emit_reasoning,
        )
        if events:
            return events, reason
        return [], reason

    def _stream_chat_sse_with_fallback(
        self,
        upstream_resp,
        config: RelayConfig,
        request_body: bytes,
        *,
        rid: str,
        ledger: RequestAttemptLedger,
        route_path: str,
        features: dict,
        t_req_start: float,
        t_up_start: float,
        preprocess_ms: float | None,
        retry_reason: str,
        allow_fallback: bool = True,
        guard_mod=None,
        guard_ctx=None,
    ) -> None:
        t_first_event: float | None = None
        t_first_content: float | None = None
        t_first_emit: float | None = None
        cancelled = False
        status = 200
        swallowed_error_line: bytes | None = None
        saw_role = False
        saw_reasoning = False
        saw_output = False
        saw_done = False
        saw_error_frame_forwarded = False
        headers_committed = False
        pending_lines: list[bytes] = []
        pending_bytes = 0
        passive_obs = (
            guard_mod.PassiveStreamObserver()
            if (guard_mod is not None and guard_ctx is not None)
            else None
        )
        guard_cfg = (
            guard_mod.GuardConfig(
                guard_mode=config.guard_mode,
                anchor=config.anchor,
                prelude_ms=config.guard_prelude_ms,
                content_ms=config.guard_content_ms,
            )
            if guard_mod is not None
            else None
        )

        resp_headers = None
        cite_pipe = _make_cite_pipeline(config)

        def _write_sse_bytes(raw_bytes: bytes) -> None:
            nonlocal t_first_emit
            if not raw_bytes:
                return
            out_b = cite_pipe.feed(raw_bytes) if cite_pipe is not None else raw_bytes
            if out_b:
                self.wfile.write(out_b)
                self.wfile.flush()
                if t_first_emit is None:
                    t_first_emit = self.monotonic_fn()

        def _flush_sse_tail() -> None:
            nonlocal t_first_emit
            if cite_pipe is None:
                return
            tail_b = cite_pipe.finalize()
            if tail_b:
                self.wfile.write(tail_b)
                self.wfile.flush()
                if t_first_emit is None:
                    t_first_emit = self.monotonic_fn()

        def _commit_headers_and_pending() -> bool:
            nonlocal headers_committed, t_first_emit, pending_bytes
            if headers_committed:
                return False
            c_err = self._send_sse_headers(status, resp_headers)
            headers_committed = True
            ledger.mark_committed()
            if c_err:
                ledger.mark_cancelled()
                return True
            if pending_lines:
                try:
                    joined = b"".join(pending_lines)
                    _write_sse_bytes(joined)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    ledger.mark_cancelled()
                    return True
                pending_lines.clear()
                pending_bytes = 0
            return False

        with upstream_resp:
            status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
            resp_headers = upstream_resp.headers
            read_fn = getattr(upstream_resp, "read1", None) or upstream_resp.read
            buf = b""

            try:
                while True:
                    chunk = read_fn(4096)
                    if not chunk:
                        break
                    now_chunk = self.monotonic_fn()
                    if t_first_event is None:
                        t_first_event = now_chunk
                    if passive_obs is not None:
                        passive_obs.feed(chunk)
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        full_line = line + b"\n"
                        stripped = line.strip()
                        should_commit_now = False
                        if stripped.startswith(b"data:"):
                            data_part = stripped[5:].strip()
                            if data_part == b"[DONE]":
                                saw_done = True
                                should_commit_now = True
                            elif data_part:
                                try:
                                    ev = json.loads(data_part.decode("utf-8"))
                                except (UnicodeDecodeError, json.JSONDecodeError):
                                    ev = None
                                if not isinstance(ev, dict):
                                    # Non-JSON SSE data frame (e.g. generic/custom SSE stream): commit immediately for zero-buffer streaming
                                    should_commit_now = True
                                else:
                                    if "error" in ev and ev["error"]:
                                        if (
                                            not headers_committed
                                            and allow_fallback
                                            and not saw_output
                                            and is_retryable_sse_error(ev["error"])
                                            and ledger.can_retry("empty_stream_fallback", now_chunk)
                                        ):
                                            swallowed_error_line = full_line
                                            break
                                        saw_error_frame_forwarded = True
                                        should_commit_now = True
                                    else:
                                        choices = ev.get("choices")
                                        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                                            delta = choices[0].get("delta")
                                            if isinstance(delta, dict):
                                                if delta.get("role"):
                                                    saw_role = True
                                                if delta.get("reasoning_content"):
                                                    saw_reasoning = True
                                                if delta.get("tool_calls"):
                                                    saw_output = True
                                                    ledger.mark_tool_delta()
                                                    should_commit_now = True
                                                    if t_first_content is None:
                                                        t_first_content = self.monotonic_fn()
                                                elif delta.get("content"):
                                                    saw_output = True
                                                    should_commit_now = True
                                                    if t_first_content is None:
                                                        t_first_content = self.monotonic_fn()
                                            if choices[0].get("finish_reason"):
                                                should_commit_now = True

                        if not headers_committed:
                            if should_commit_now or (pending_bytes + len(full_line) >= 16384) or len(pending_lines) >= 32:
                                if _commit_headers_and_pending():
                                    cancelled = True
                                    break
                                _write_sse_bytes(full_line)
                            else:
                                pending_lines.append(full_line)
                                pending_bytes += len(full_line)
                        else:
                            _write_sse_bytes(full_line)
                    if swallowed_error_line is not None or cancelled:
                        break

                if swallowed_error_line is None and not cancelled:
                    if buf:
                        tail_s = buf.strip()
                        if tail_s.startswith(b"data:") and tail_s[5:].strip() == b"[DONE]":
                            saw_done = True
                    if not headers_committed:
                        if _commit_headers_and_pending():
                            cancelled = True
                    if not cancelled and buf:
                        _write_sse_bytes(buf)
                    if not cancelled:
                        _flush_sse_tail()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, http.client.HTTPException):
                cancelled = True
                ledger.mark_cancelled()

        if cancelled:
            if passive_obs is not None:
                features["guard_telemetry"] = passive_obs.finalize_telemetry(guard_ctx, guard_cfg, completed=False)
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
                first_content_ms=_round_ms(t_first_content - t_up_start) if t_first_content is not None else None,
                first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
                total_ms=_round_ms(self.monotonic_fn() - t_req_start),
                cancelled=True,
                status=status,
                retry_reason=retry_reason,
                result_class="cancelled",
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason,
            )
            return

        if swallowed_error_line is not None:
            # Headers have NOT been committed yet! Execute single mutually-exclusive pre-commit fallback.
            assert not headers_committed and not ledger.committed
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=False,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
                first_content_ms=None,
                first_emit_ms=None,
                total_ms=_round_ms(self.monotonic_fn() - t_req_start),
                cancelled=False,
                status=status,
                retry_reason="sse_empty_frame",
                result_class="upstream_502",
                committed=False,
            )
            fallback_events, fb_reason = self._try_nonstream_sse_fallback(
                config,
                request_body,
                emit_role=not saw_role,
                emit_reasoning=not saw_reasoning,
                rid=rid,
                ledger=ledger,
                route_path=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
            )
            fb_ok = bool(fallback_events)
            if not fb_ok and fb_reason in ("required_tool_unsatisfied", "named_tool_unsatisfied", "tool_contract_unsatisfied"):
                # Pre-commit mandatory tool contract failure on fallback -> emit explicit HTTP 422, zero invalid body
                ledger.mark_committed()
                self._emit_guard_contract_error(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    route_path=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    t_req_start=t_req_start,
                    t_up_start=t_up_start,
                    t_first_event=t_first_event,
                    t_first_content=t_first_content,
                    retry_reason=fb_reason,
                    code=fb_reason,
                )
                return
            if fb_ok and t_first_content is None:
                t_first_content = self.monotonic_fn()

            # Now commit headers once after fallback outcome is known (zero post-header upstream calls!)
            cancelled = _commit_headers_and_pending()
            if not cancelled:
                try:
                    if fallback_events:
                        for ev_bytes in fallback_events:
                            _write_sse_bytes(ev_bytes)
                        _flush_sse_tail()
                    else:
                        _flush_sse_tail()
                        self.wfile.write(swallowed_error_line)
                        if not swallowed_error_line.endswith(b"\n\n"):
                            self.wfile.write(b"\n")
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                        if t_first_emit is None:
                            t_first_emit = self.monotonic_fn()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    cancelled = True
                    ledger.mark_cancelled()
            if passive_obs is not None:
                features["guard_telemetry"] = passive_obs.finalize_telemetry(guard_ctx, guard_cfg, completed=not cancelled)
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
                first_content_ms=_round_ms(t_first_content - t_up_start) if t_first_content is not None else None,
                first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
                total_ms=_round_ms(self.monotonic_fn() - t_req_start),
                cancelled=cancelled,
                status=status,
                retry_reason=fb_reason,
                result_class="cancelled" if cancelled else ("ok_fallback" if fb_ok else "upstream_502"),
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason,
            )
            return

        if passive_obs is not None:
            g_telem = passive_obs.finalize_telemetry(guard_ctx, guard_cfg, completed=True)
            features["guard_telemetry"] = g_telem
            if g_telem.get("guard_action") == "preserve":
                self._get_state().inc_guard_preserved()

        protocol_complete = saw_done and not saw_error_frame_forwarded
        if passive_obs is not None and not passive_obs.is_protocol_complete:
            protocol_complete = False

        if status == 200 and not protocol_complete:
            final_rc = "stream_error" if saw_error_frame_forwarded else "incomplete_stream"
            final_stop = ledger.terminal_stop_reason or (
                "upstream_stream_error" if saw_error_frame_forwarded else "missing_done_marker"
            )
        else:
            final_rc = _classify_http_status(status)
            final_stop = ledger.terminal_stop_reason

        self._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=self.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_ms=_round_ms(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
            total_ms=_round_ms(self.monotonic_fn() - t_req_start),
            cancelled=False,
            status=status,
            retry_reason=retry_reason,
            result_class=final_rc,
            committed=ledger.committed,
            stop_reason=final_stop,
        )

    def _send_sse_headers(self, status: int, headers) -> bool:
        try:
            self.send_response(status)
            for name, value in headers.items():
                if name.lower() not in HOP_BY_HOP and name.lower() != "content-length":
                    self.send_header(name, value)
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
            {
                "error": {
                    "type": "tool_contract_error",
                    "code": enum_code,
                    "message": "Upstream response did not satisfy the required tool contract.",
                }
            },
        )
        t_end = self.monotonic_fn()
        self._emit_observe(
            config,
            rid=rid,
            attempt=attempt,
            final=True,
            method=self.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_ms=_round_ms(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=422,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "guard_contract_error",
        )

    def _stream_mandatory_sse_sync(
        self,
        upstream_resp,
        config: RelayConfig,
        guard_mod,
        guard_ctx,
        *,
        rid: str,
        ledger: RequestAttemptLedger,
        route_path: str,
        features: dict,
        t_req_start: float,
        t_up_start: float,
        preprocess_ms: float | None,
        retry_reason: str,
    ) -> None:
        """Bounded synchronous pre-commit contract check for required/named when reader pool is unavailable."""
        guard_cfg = guard_mod.GuardConfig(guard_mode="observe", anchor=config.anchor)
        parser = guard_mod.IncrementalSSEParser(
            max_calls=guard_cfg.max_tool_calls,
            max_args_bytes=guard_cfg.max_tool_args_bytes,
        )
        buffered: list[bytes] = []
        buffered_bytes = 0
        t_first_event: float | None = None
        t_first_content: float | None = None
        overflowed = False
        read_err = False
        with upstream_resp:
            status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
            resp_headers = upstream_resp.headers
            read_fn = getattr(upstream_resp, "read1", None) or upstream_resp.read
            try:
                while True:
                    ch = read_fn(4096)
                    if not ch:
                        break
                    now_c = self.monotonic_fn()
                    buffered.append(ch)
                    buffered_bytes += len(ch)
                    fl = parser.feed(ch)
                    if fl["first_event"] and t_first_event is None:
                        t_first_event = now_c
                    if fl["first_content"] and t_first_content is None:
                        t_first_content = now_c
                    if parser.saw_done or parser.saw_error_frame:
                        break
                    if buffered_bytes >= guard_cfg.max_tool_args_bytes:
                        overflowed = True
                        break
            except (OSError, http.client.HTTPException):
                read_err = True
            parser.finalize()

        sync_ctx = guard_mod.GuardContext(
            guard_mode="observe",
            mode=guard_ctx.mode,
            named_tool=guard_ctx.named_tool,
            declared_tools=guard_ctx.declared_tools,
            read_only_tools=guard_ctx.read_only_tools,
            local_task=guard_ctx.local_task,
            capability_verified=guard_ctx.capability_verified,
            read_only=guard_ctx.read_only,
            remaining_retries=0,
            single_candidate=guard_ctx.single_candidate,
            stateless=guard_ctx.stateless,
            user_asked_for_link=guard_ctx.user_asked_for_link,
        )
        if read_err or overflowed:
            obs = guard_mod.StreamObservation(kind="unexpected_eof", http_status=200, complete=False, committed=False)
        elif parser.saw_tool_calls:
            calls = parser.aggregator.materialize()
            clean = parser.is_clean_complete and not parser.aggregator.overflowed
            obs = guard_mod.StreamObservation(
                kind="valid_call" if clean else "partial_call",
                http_status=200,
                text=parser.text,
                complete=clean,
                finish_reason=parser.finish_reason,
                saw_done=parser.saw_done,
                saw_tool_calls=True,
                tool_calls=calls,
            )
        elif not parser.is_clean_complete:
            obs = guard_mod.StreamObservation(kind="unexpected_eof", http_status=200, text=parser.text, complete=False)
        else:
            obs = guard_mod.StreamObservation(
                kind="text",
                http_status=200,
                text=parser.text,
                complete=True,
                finish_reason=parser.finish_reason,
                saw_done=parser.saw_done,
            )
        decision = guard_mod.decide_guard_action(sync_ctx, obs, guard_cfg)
        features["guard_telemetry"] = {
            "guard_mode": config.guard_mode,
            "guard_checked": True,
            "guard_signal": decision.signal,
            "guard_eligible": False,
            "guard_action": decision.action,
            "guard_recovery_ok": None,
            "guard_hold_ms": 0.0,
            "guard_window_expired": True,
            "guard_reader_leaked": False,
        }
        if decision.action == "contract_error":
            ledger.mark_committed()
            self._emit_guard_contract_error(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                route_path=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                t_req_start=t_req_start,
                t_up_start=t_up_start,
                t_first_event=t_first_event,
                t_first_content=t_first_content,
                retry_reason=retry_reason,
                code=decision.contract_error or decision.reason,
            )
            return
        if decision.action == "preserve":
            self._get_state().inc_guard_preserved()
        cancelled = self._send_sse_headers(status, resp_headers)
        ledger.mark_committed()
        t_first_emit = None
        if not cancelled:
            try:
                cite_pipe = _make_cite_pipeline(config)
                for ch in buffered:
                    out_b = cite_pipe.feed(ch) if cite_pipe is not None else ch
                    if out_b:
                        self.wfile.write(out_b)
                if cite_pipe is not None:
                    tail_b = cite_pipe.finalize()
                    if tail_b:
                        self.wfile.write(tail_b)
                self.wfile.flush()
                t_first_emit = self.monotonic_fn()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                cancelled = True
                ledger.mark_cancelled()
        self._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=self.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_ms=_round_ms(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
            total_ms=_round_ms(self.monotonic_fn() - t_req_start),
            cancelled=cancelled,
            status=status,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else (
                "guard_preserved" if decision.action == "preserve" else _classify_http_status(status)
            ),
            committed=ledger.committed,
            stop_reason=ledger.terminal_stop_reason,
        )

    def _stream_chat_sse_with_guard(
        self,
        upstream_resp,
        config: RelayConfig,
        request_body: bytes,
        orig_payload: dict,
        guard_mod,
        guard_ctx,
        reader_pool,
        *,
        rid: str,
        ledger: RequestAttemptLedger,
        route_path: str,
        features: dict,
        t_req_start: float,
        t_up_start: float,
        preprocess_ms: float | None,
        retry_reason: str,
        allow_fallback: bool,
    ) -> None:
        status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
        resp_headers = upstream_resp.headers
        guard_cfg = guard_mod.GuardConfig(
            guard_mode=config.guard_mode,
            anchor=config.anchor,
            prelude_ms=config.guard_prelude_ms,
            content_ms=config.guard_content_ms,
            max_concurrent_readers=config.guard_max_readers,
            leak_threshold=config.guard_leak_threshold,
            cancel_join_sec=config.guard_cancel_join_sec,
        )
        reader = guard_mod.BoundedStreamReader(
            upstream_resp,
            reader_pool,
            cancel_join_sec=config.guard_cancel_join_sec,
        )
        reader.start()

        hold_res = guard_mod.run_hold_window(
            reader,
            guard_ctx,
            cfg=guard_cfg,
            monotonic_fn=self.monotonic_fn,
        )
        if hold_res.parser.saw_tool_calls:
            ledger.mark_tool_delta()
        decision = hold_res.decision
        strong_sig = decision.signal in (guard_mod.SIG_WEB_CHIP, guard_mod.SIG_CAP_MISMATCH)
        guard_eligible = bool(
            strong_sig
            and guard_ctx.local_task
            and guard_ctx.capability_verified
            and guard_ctx.read_only
            and not hold_res.window_expired
            and not hold_res.reader_leaked
        )
        features["guard_telemetry"] = {
            "guard_mode": config.guard_mode,
            "guard_checked": True,
            "guard_signal": decision.signal,
            "guard_eligible": guard_eligible,
            "guard_action": decision.action,
            "guard_recovery_ok": None,
            "guard_hold_ms": hold_res.hold_ms,
            "guard_window_expired": bool(hold_res.window_expired),
            "guard_reader_leaked": bool(hold_res.reader_leaked),
        }

        if decision.action == "stop":
            reader.cancel_and_join()
            ledger.mark_cancelled()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
                first_content_ms=_round_ms(hold_res.t_first_content - t_up_start) if hold_res.t_first_content is not None else None,
                first_emit_ms=None,
                total_ms=_round_ms(self.monotonic_fn() - t_req_start),
                cancelled=True,
                status=status,
                retry_reason=retry_reason,
                result_class="cancelled",
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason,
            )
            return

        if decision.action == "contract_error":
            reader.cancel_and_join()
            ledger.mark_committed()
            self._emit_guard_contract_error(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                route_path=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                t_req_start=t_req_start,
                t_up_start=t_up_start,
                t_first_event=hold_res.t_first_event,
                t_first_content=hold_res.t_first_content,
                retry_reason=retry_reason,
                code=decision.contract_error or decision.reason,
            )
            return

        if (
            decision.action == "correct_once"
            and ledger.can_retry("guard_correct_once", self.monotonic_fn())
            and ledger.effective_timeout(config.upstream_timeout_sec, self.monotonic_fn()) > 0.0
        ):
            # Old reader has already exited cleanly inside run_hold_window; issue one mutually exclusive neutral retry
            guard_retry_reason = f"guard_{decision.signal.lower()}"
            now_corr = self.monotonic_fn()
            corr_timeout = ledger.effective_timeout(config.upstream_timeout_sec, now_corr)
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=False,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
                first_content_ms=_round_ms(hold_res.t_first_content - t_up_start) if hold_res.t_first_content is not None else None,
                first_emit_ms=None,
                total_ms=_round_ms(now_corr - t_req_start),
                cancelled=False,
                status=status,
                retry_reason=guard_retry_reason,
                result_class="guard_retry",
                committed=False,
            )
            self._get_state().inc_guard_corrected()
            corr_payload = guard_mod.build_correction_payload(orig_payload, guard_ctx)
            corr_body = json.dumps(corr_payload, ensure_ascii=False).encode("utf-8")
            ledger.consume_retry("guard_correct_once")
            t_corr_start = self.monotonic_fn()
            corr_req = self._build_upstream_request(config, corr_body)
            corr_resp = None
            try:
                corr_resp = self._open_upstream(corr_req, timeout=corr_timeout, ledger=ledger)
            except (urllib.error.HTTPError, OSError, http.client.HTTPException) as err:
                if isinstance(err, urllib.error.HTTPError):
                    err_raw = b""
                    try:
                        err_raw = err.read()
                    except Exception:
                        pass
                    finally:
                        try:
                            err.close()
                        except Exception:
                            pass
                    ledger.check_http_error_terminal(err.code, err_raw)
                corr_resp = None

            if corr_resp is not None:
                corr_status = corr_resp.status if hasattr(corr_resp, "status") else corr_resp.code
                corr_headers = corr_resp.headers
                corr_ct = (corr_headers.get("Content-Type") or "").lower()
                if corr_status == 200 and "text/event-stream" in corr_ct:
                    # Validate secondary stream (no further retries allowed; remaining_retries=0)
                    corr_ctx = guard_mod.GuardContext(
                        guard_mode="observe",
                        mode=guard_ctx.mode,
                        named_tool=guard_ctx.named_tool,
                        declared_tools=guard_ctx.declared_tools,
                        read_only_tools=guard_ctx.read_only_tools,
                        local_task=guard_ctx.local_task,
                        capability_verified=guard_ctx.capability_verified,
                        read_only=guard_ctx.read_only,
                        remaining_retries=0,
                        single_candidate=guard_ctx.single_candidate,
                        stateless=guard_ctx.stateless,
                        user_asked_for_link=guard_ctx.user_asked_for_link,
                    )
                    raw_corr_chunks: list[bytes] = []
                    corr_parser = guard_mod.IncrementalSSEParser()
                    t_corr_ev: float | None = None
                    t_corr_ct: float | None = None
                    try:
                        with corr_resp:
                            read_fn = getattr(corr_resp, "read1", None) or corr_resp.read
                            while True:
                                ch = read_fn(4096)
                                if not ch:
                                    break
                                now_c = self.monotonic_fn()
                                raw_corr_chunks.append(ch)
                                fl = corr_parser.feed(ch)
                                if fl["first_event"] and t_corr_ev is None:
                                    t_corr_ev = now_c
                                if fl["first_content"] and t_corr_ct is None:
                                    t_corr_ct = now_c
                        corr_parser.finalize()
                    except (OSError, http.client.HTTPException):
                        raw_corr_chunks = []

                    if raw_corr_chunks and corr_parser.is_clean_complete:
                        if corr_parser.saw_tool_calls:
                            c_calls = corr_parser.aggregator.materialize()
                            c_obs = guard_mod.StreamObservation(
                                kind="valid_call" if not corr_parser.aggregator.overflowed else "partial_call",
                                http_status=200,
                                text=corr_parser.text,
                                committed=False,
                                complete=not corr_parser.aggregator.overflowed,
                                finish_reason=corr_parser.finish_reason,
                                saw_done=corr_parser.saw_done,
                                saw_tool_calls=True,
                                tool_calls=c_calls,
                            )
                        else:
                            c_obs = guard_mod.StreamObservation(
                                kind="text",
                                http_status=200,
                                text=corr_parser.text,
                                committed=False,
                                complete=True,
                                finish_reason=corr_parser.finish_reason,
                                saw_done=corr_parser.saw_done,
                            )
                        c_dec = guard_mod.decide_guard_action(corr_ctx, c_obs, guard_cfg)
                        if c_dec.action in ("pass", "preserve"):
                            features["guard_telemetry"]["guard_action"] = "correct_once_ok"
                            features["guard_telemetry"]["guard_recovery_ok"] = True
                            cancelled = self._send_sse_headers(corr_status, corr_headers)
                            ledger.mark_committed()
                            t_first_emit = None
                            if not cancelled:
                                try:
                                    cite_pipe = _make_cite_pipeline(config)
                                    for ch in raw_corr_chunks:
                                        out_b = cite_pipe.feed(ch) if cite_pipe is not None else ch
                                        if out_b:
                                            self.wfile.write(out_b)
                                    if cite_pipe is not None:
                                        tail_b = cite_pipe.finalize()
                                        if tail_b:
                                            self.wfile.write(tail_b)
                                    self.wfile.flush()
                                    t_first_emit = self.monotonic_fn()
                                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                                    cancelled = True
                                    ledger.mark_cancelled()
                            self._emit_observe(
                                config,
                                rid=rid,
                                attempt=ledger.attempts_issued,
                                final=True,
                                method=self.command,
                                route=route_path,
                                features=features,
                                preprocess_ms=preprocess_ms,
                                ttfb_event_ms=_round_ms(t_corr_ev - t_corr_start) if t_corr_ev is not None else None,
                                first_content_ms=_round_ms(t_corr_ct - t_corr_start) if t_corr_ct is not None else None,
                                first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
                                total_ms=_round_ms(self.monotonic_fn() - t_req_start),
                                cancelled=cancelled,
                                status=corr_status,
                                retry_reason=guard_retry_reason,
                                result_class="cancelled" if cancelled else "ok_guard_corrected",
                                committed=ledger.committed,
                            )
                            return
                else:
                    try:
                        corr_resp.close()
                    except Exception:
                        pass

            # Secondary attempt failed or did not satisfy contract (v2 L116)
            features["guard_telemetry"]["guard_recovery_ok"] = False
            if guard_ctx.mode in ("required", "named"):
                features["guard_telemetry"]["guard_action"] = "correct_once_contract_error"
                ledger.mark_committed()
                self._emit_guard_contract_error(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    route_path=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    t_req_start=t_req_start,
                    t_up_start=t_corr_start,
                    t_first_event=None,
                    t_first_content=None,
                    retry_reason=guard_retry_reason,
                    code="correction_failed_contract_error",
                )
                return

            # auto / omitted: preserve original valid reply (never fabricate success)
            features["guard_telemetry"]["guard_action"] = "correct_once_fallback_orig"
            cancelled = self._send_sse_headers(status, resp_headers)
            ledger.mark_committed()
            t_first_emit = None
            if not cancelled:
                try:
                    cite_pipe = _make_cite_pipeline(config)
                    for ch in hold_res.buffered_chunks:
                        out_b = cite_pipe.feed(ch) if cite_pipe is not None else ch
                        if out_b:
                            self.wfile.write(out_b)
                    if cite_pipe is not None:
                        tail_b = cite_pipe.finalize()
                        if tail_b:
                            self.wfile.write(tail_b)
                    self.wfile.flush()
                    t_first_emit = self.monotonic_fn()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    cancelled = True
                    ledger.mark_cancelled()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
                first_content_ms=_round_ms(hold_res.t_first_content - t_up_start) if hold_res.t_first_content is not None else None,
                first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
                total_ms=_round_ms(self.monotonic_fn() - t_req_start),
                cancelled=cancelled,
                status=status,
                retry_reason=guard_retry_reason,
                result_class="cancelled" if cancelled else "ok_guard_orig_preserved",
                committed=ledger.committed,
            )
            return

        if decision.action == "preserve":
            self._get_state().inc_guard_preserved()

        # SSE retryable empty-frame error inside hold window -> pre-commit single-shot fallback BEFORE sending headers!
        if (
            hold_res.parser.saw_error_frame
            and allow_fallback
            and not hold_res.parser.saw_content
            and is_retryable_sse_error(hold_res.parser.error_payload)
            and ledger.can_retry("empty_stream_fallback", self.monotonic_fn())
        ):
            reader.cancel_and_join()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=False,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
                first_content_ms=None,
                first_emit_ms=None,
                total_ms=_round_ms(self.monotonic_fn() - t_req_start),
                cancelled=False,
                status=status,
                retry_reason="sse_empty_frame",
                result_class="upstream_502",
                committed=False,
            )
            fallback_events, fb_reason = self._try_nonstream_sse_fallback(
                config,
                request_body,
                emit_role=True,
                emit_reasoning=True,
                rid=rid,
                ledger=ledger,
                route_path=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
            )
            fb_ok = bool(fallback_events)
            if not fb_ok and fb_reason in ("required_tool_unsatisfied", "named_tool_unsatisfied", "tool_contract_unsatisfied"):
                ledger.mark_committed()
                self._emit_guard_contract_error(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    route_path=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    t_req_start=t_req_start,
                    t_up_start=t_up_start,
                    t_first_event=hold_res.t_first_event,
                    t_first_content=hold_res.t_first_content,
                    retry_reason=fb_reason,
                    code=fb_reason,
                )
                return
            # Commit headers ONLY AFTER pre-commit fallback has completed!
            cancelled = self._send_sse_headers(status, resp_headers)
            ledger.mark_committed()
            t_first_emit = None
            if not cancelled:
                try:
                    if fallback_events:
                        for ev_bytes in fallback_events:
                            self.wfile.write(ev_bytes)
                        self.wfile.flush()
                        t_first_emit = self.monotonic_fn()
                    else:
                        for ch in hold_res.buffered_chunks:
                            self.wfile.write(ch)
                        self.wfile.flush()
                        t_first_emit = self.monotonic_fn()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    cancelled = True
                    ledger.mark_cancelled()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
                first_content_ms=_round_ms(self.monotonic_fn() - t_up_start) if fb_ok else None,
                first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
                total_ms=_round_ms(self.monotonic_fn() - t_req_start),
                cancelled=cancelled,
                status=status,
                retry_reason=fb_reason,
                result_class="cancelled" if cancelled else ("ok_fallback" if fb_ok else "upstream_502"),
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason,
            )
            return

        # Pass / preserve / window-expired release: commit headers, flush buffered chunks, stream remainder via reader queue
        t_first_event = hold_res.t_first_event
        t_first_content = hold_res.t_first_content
        t_first_emit: float | None = None
        upstream_read_err = hold_res.reader_error is not None
        cancelled = self._send_sse_headers(status, resp_headers)
        ledger.mark_committed()
        try:
            if not cancelled:
                cite_pipe = _make_cite_pipeline(config)
                wrote_any = False
                for ch in hold_res.buffered_chunks:
                    out_b = cite_pipe.feed(ch) if cite_pipe is not None else ch
                    if out_b:
                        self.wfile.write(out_b)
                        wrote_any = True
                if wrote_any:
                    self.wfile.flush()
                    t_first_emit = self.monotonic_fn()
                if not hold_res.eof_reached and hold_res.reader_error is None:
                    while True:
                        try:
                            item = reader.queue.get(timeout=1.0)
                        except queue.Empty:
                            if reader.finished_event.is_set():
                                break
                            continue
                        if item is guard_mod._EOF_SENTINEL:
                            break
                        if isinstance(item, guard_mod._ReaderError):
                            upstream_read_err = True
                            break
                        now_ch = self.monotonic_fn()
                        if t_first_event is None:
                            t_first_event = now_ch
                        hold_res.parser.feed(item)
                        out_b = cite_pipe.feed(item) if cite_pipe is not None else item
                        if out_b:
                            self.wfile.write(out_b)
                            self.wfile.flush()
                            if t_first_emit is None:
                                t_first_emit = self.monotonic_fn()
                    hold_res.parser.finalize()
                if cite_pipe is not None:
                    tail_b = cite_pipe.finalize()
                    if tail_b:
                        self.wfile.write(tail_b)
                        self.wfile.flush()
                        if t_first_emit is None:
                            t_first_emit = self.monotonic_fn()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            cancelled = True
            ledger.mark_cancelled()
        finally:
            reader.cancel_and_join()

        stream_incomplete = (not cancelled) and (
            upstream_read_err
            or (status == 200 and not hold_res.parser.is_clean_complete)
        )
        if stream_incomplete:
            if features.get("guard_telemetry", {}).get("guard_action") == "pass":
                features["guard_telemetry"]["guard_action"] = "stream_incomplete"
            final_rc = "stream_error" if hold_res.parser.saw_error_frame else "incomplete_stream"
            final_stop = ledger.terminal_stop_reason or (
                "upstream_read_error" if upstream_read_err else (
                    "upstream_stream_error" if hold_res.parser.saw_error_frame else "missing_done_marker"
                )
            )
        else:
            final_rc = "cancelled" if cancelled else (
                "guard_preserved" if decision.action == "preserve" else _classify_http_status(status)
            )
            final_stop = ledger.terminal_stop_reason

        self._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=self.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_ms=_round_ms(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
            total_ms=_round_ms(self.monotonic_fn() - t_req_start),
            cancelled=cancelled,
            status=status,
            retry_reason=retry_reason,
            result_class=final_rc,
            committed=ledger.committed,
            stop_reason=final_stop,
        )

    def _handle_nonstream_chat_with_guard(
        self,
        upstream_resp,
        config: RelayConfig,
        orig_payload: dict,
        guard_mod,
        guard_ctx,
        *,
        rid: str,
        ledger: RequestAttemptLedger,
        route_path: str,
        features: dict,
        t_req_start: float,
        t_up_start: float,
        preprocess_ms: float | None,
        retry_reason: str,
    ) -> None:
        t_head = self.monotonic_fn()
        with upstream_resp:
            status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
            resp_headers = upstream_resp.headers
            raw_body = upstream_resp.read()

        guard_cfg = guard_mod.GuardConfig(
            guard_mode=config.guard_mode,
            anchor=config.anchor,
            prelude_ms=config.guard_prelude_ms,
            content_ms=config.guard_content_ms,
        )
        decision = guard_mod.evaluate_nonstream_completion(raw_body, guard_ctx, cfg=guard_cfg)
        strong_sig = decision.signal in (guard_mod.SIG_WEB_CHIP, guard_mod.SIG_CAP_MISMATCH)
        guard_eligible = bool(
            strong_sig
            and guard_ctx.local_task
            and guard_ctx.capability_verified
            and guard_ctx.read_only
        )
        features["guard_telemetry"] = {
            "guard_mode": config.guard_mode,
            "guard_checked": True,
            "guard_signal": decision.signal,
            "guard_eligible": guard_eligible,
            "guard_action": decision.action,
            "guard_recovery_ok": None,
            "guard_hold_ms": 0.0,
            "guard_window_expired": False,
            "guard_reader_leaked": False,
        }

        if decision.action == "contract_error":
            ledger.mark_committed()
            self._emit_guard_contract_error(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                route_path=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                t_req_start=t_req_start,
                t_up_start=t_up_start,
                t_first_event=t_head,
                t_first_content=t_head,
                retry_reason=retry_reason,
                code=decision.contract_error or decision.reason,
            )
            return

        if (
            decision.action == "correct_once"
            and ledger.can_retry("guard_correct_once", self.monotonic_fn())
            and ledger.effective_timeout(config.upstream_timeout_sec, self.monotonic_fn()) > 0.0
        ):
            guard_retry_reason = f"guard_{decision.signal.lower()}"
            now_corr = self.monotonic_fn()
            corr_timeout = ledger.effective_timeout(config.upstream_timeout_sec, now_corr)
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=False,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_head - t_up_start),
                first_content_ms=_round_ms(t_head - t_up_start),
                first_emit_ms=None,
                total_ms=_round_ms(now_corr - t_req_start),
                cancelled=False,
                status=status,
                retry_reason=guard_retry_reason,
                result_class="guard_retry",
                committed=False,
            )
            self._get_state().inc_guard_corrected()
            corr_payload = guard_mod.build_correction_payload(orig_payload, guard_ctx)
            corr_body = json.dumps(corr_payload, ensure_ascii=False).encode("utf-8")
            ledger.consume_retry("guard_correct_once")
            t_corr_start = self.monotonic_fn()
            corr_req = self._build_upstream_request(config, corr_body)
            corr_raw: bytes | None = None
            corr_status = 0
            corr_headers = None
            try:
                with self._open_upstream(corr_req, timeout=corr_timeout, ledger=ledger) as c_resp:
                    corr_status = c_resp.status if hasattr(c_resp, "status") else c_resp.code
                    corr_headers = c_resp.headers
                    if corr_status == 200:
                        corr_raw = c_resp.read()
            except (urllib.error.HTTPError, OSError, http.client.HTTPException) as err:
                if isinstance(err, urllib.error.HTTPError):
                    try:
                        err.close()
                    except Exception:
                        pass

            if corr_raw is not None and corr_headers is not None:
                corr_ctx = guard_mod.GuardContext(
                    guard_mode="observe",
                    mode=guard_ctx.mode,
                    named_tool=guard_ctx.named_tool,
                    declared_tools=guard_ctx.declared_tools,
                    read_only_tools=guard_ctx.read_only_tools,
                    local_task=guard_ctx.local_task,
                    capability_verified=guard_ctx.capability_verified,
                    read_only=guard_ctx.read_only,
                    remaining_retries=0,
                    single_candidate=guard_ctx.single_candidate,
                    stateless=guard_ctx.stateless,
                    user_asked_for_link=guard_ctx.user_asked_for_link,
                )
                c_dec = guard_mod.evaluate_nonstream_completion(corr_raw, corr_ctx, cfg=guard_cfg)
                if c_dec.action in ("pass", "preserve"):
                    features["guard_telemetry"]["guard_action"] = "correct_once_ok"
                    features["guard_telemetry"]["guard_recovery_ok"] = True
                    corr_out = _filter_nonstream_chat_body(config, corr_raw)
                    cancelled = self._send_buffered_response(corr_status, corr_headers, corr_out)
                    ledger.mark_committed()
                    t_end = self.monotonic_fn()
                    self._emit_observe(
                        config,
                        rid=rid,
                        attempt=ledger.attempts_issued,
                        final=True,
                        method=self.command,
                        route=route_path,
                        features=features,
                        preprocess_ms=preprocess_ms,
                        ttfb_event_ms=_round_ms(t_end - t_corr_start),
                        first_content_ms=_round_ms(t_end - t_corr_start),
                        first_emit_ms=_round_ms(t_end - t_req_start),
                        total_ms=_round_ms(t_end - t_req_start),
                        cancelled=cancelled,
                        status=corr_status,
                        retry_reason=guard_retry_reason,
                        result_class="cancelled" if cancelled else "ok_guard_corrected",
                        committed=ledger.committed,
                    )
                    return

            features["guard_telemetry"]["guard_recovery_ok"] = False
            if guard_ctx.mode in ("required", "named"):
                features["guard_telemetry"]["guard_action"] = "correct_once_contract_error"
                ledger.mark_committed()
                self._emit_guard_contract_error(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    route_path=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    t_req_start=t_req_start,
                    t_up_start=t_corr_start,
                    t_first_event=None,
                    t_first_content=None,
                    retry_reason=guard_retry_reason,
                    code="correction_failed_contract_error",
                )
                return

            features["guard_telemetry"]["guard_action"] = "correct_once_fallback_orig"
            raw_out = _filter_nonstream_chat_body(config, raw_body)
            cancelled = self._send_buffered_response(status, resp_headers, raw_out)
            ledger.mark_committed()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_head - t_up_start),
                first_content_ms=_round_ms(t_head - t_up_start),
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=status,
                retry_reason=guard_retry_reason,
                result_class="cancelled" if cancelled else "ok_guard_orig_preserved",
                committed=ledger.committed,
            )
            return

        if decision.action == "preserve":
            self._get_state().inc_guard_preserved()

        raw_out = _filter_nonstream_chat_body(config, raw_body)
        cancelled = self._send_buffered_response(status, resp_headers, raw_out)
        ledger.mark_committed()
        t_end = self.monotonic_fn()
        self._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=self.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_head - t_up_start),
            first_content_ms=_round_ms(t_head - t_up_start),
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=status,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else (
                "guard_preserved" if decision.action == "preserve" else _classify_http_status(status)
            ),
            committed=ledger.committed,
        )

    def _stream_response(
        self,
        upstream_resp,
        *,
        config: RelayConfig | None = None,
        request_body: bytes | None = None,
        orig_request_body: bytes | None = None,
        route_path: str = "",
        rid: str = "",
        ledger: RequestAttemptLedger | None = None,
        features: dict | None = None,
        t_req_start: float | None = None,
        t_up_start: float | None = None,
        preprocess_ms: float | None = None,
        retry_reason: str = "none",
        allow_fallback: bool = True,
        allow_guard_retry: bool = True,
    ) -> None:
        if ledger is None:
            ledger = RequestAttemptLedger(rid=rid, max_relay_attempts=2, attempts_issued=1)
        feats = features if features is not None else extract_sanitized_request_features(route_path, request_body)
        req_t0 = t_req_start if t_req_start is not None else self.monotonic_fn()
        up_t0 = t_up_start if t_up_start is not None else req_t0
        status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
        ct = (upstream_resp.headers.get("Content-Type") or "").lower() if hasattr(upstream_resp, "headers") else ""

        # Parse original payload once if WO-04 guard / passive observe applies to this /v1/chat/completions 200 response
        orig_payload: dict | None = None
        guard_mod = None
        guard_ctx = None
        if config is not None and status == 200 and route_path == "/v1/chat/completions":
            src_body = orig_request_body if orig_request_body is not None else request_body
            if src_body:
                try:
                    parsed_req = json.loads(src_body.decode("utf-8"))
                    if isinstance(parsed_req, dict) and parsed_req.get("tools"):
                        orig_payload = parsed_req
                        guard_mod = _load_relay_guard_module()
                        if guard_mod is not None:
                            rem = 1 if (allow_guard_retry and ledger.can_retry("guard_correct_once", self.monotonic_fn())) else 0
                            guard_ctx = guard_mod.extract_guard_context(
                                orig_payload,
                                guard_mode=config.guard_mode,
                                remaining_retries=rem,
                            )
                except (UnicodeDecodeError, ValueError):
                    orig_payload = None

        if (
            config is not None
            and status == 200
            and route_path == "/v1/chat/completions"
            and "text/event-stream" in ct
        ):
            if (
                orig_payload is not None
                and guard_mod is not None
                and guard_ctx is not None
                and guard_ctx.eligible_for_hold_window()
            ):
                pool = self._get_state().get_reader_pool(config)
                if pool is not None and pool.try_acquire():
                    self._stream_chat_sse_with_guard(
                        upstream_resp,
                        config,
                        request_body or b"",
                        orig_payload,
                        guard_mod,
                        guard_ctx,
                        pool,
                        rid=rid,
                        ledger=ledger,
                        route_path=route_path,
                        features=feats,
                        t_req_start=req_t0,
                        t_up_start=up_t0,
                        preprocess_ms=preprocess_ms,
                        retry_reason=retry_reason,
                        allow_fallback=allow_fallback,
                    )
                    return
                if guard_ctx.mode in ("required", "named"):
                    # Even if reader pool semaphore is saturated or disabled, mandatory tool contract
                    # validation MUST still run pre-commit synchronously (never leak unvalidated calls).
                    self._stream_mandatory_sse_sync(
                        upstream_resp,
                        config,
                        guard_mod,
                        guard_ctx,
                        rid=rid,
                        ledger=ledger,
                        route_path=route_path,
                        features=feats,
                        t_req_start=req_t0,
                        t_up_start=up_t0,
                        preprocess_ms=preprocess_ms,
                        retry_reason=retry_reason,
                    )
                    return

            if request_body and build_nonstream_fallback_body(request_body, mode="raw") is not None:
                self._stream_chat_sse_with_fallback(
                    upstream_resp,
                    config,
                    request_body,
                    rid=rid,
                    ledger=ledger,
                    route_path=route_path,
                    features=feats,
                    t_req_start=req_t0,
                    t_up_start=up_t0,
                    preprocess_ms=preprocess_ms,
                    retry_reason=retry_reason,
                    allow_fallback=allow_fallback,
                    guard_mod=guard_mod,
                    guard_ctx=guard_ctx,
                )
                return

        if (
            config is not None
            and status == 200
            and route_path == "/v1/chat/completions"
            and "application/json" in ct
            and orig_payload is not None
            and guard_mod is not None
            and guard_ctx is not None
        ):
            if guard_ctx.eligible_for_hold_window():
                self._handle_nonstream_chat_with_guard(
                    upstream_resp,
                    config,
                    orig_payload,
                    guard_mod,
                    guard_ctx,
                    rid=rid,
                    ledger=ledger,
                    route_path=route_path,
                    features=feats,
                    t_req_start=req_t0,
                    t_up_start=up_t0,
                    preprocess_ms=preprocess_ms,
                    retry_reason=retry_reason,
                )
                return
            # Zero-delay passive classification for non-streaming observe/auto/omitted responses
            t_head = self.monotonic_fn()
            with upstream_resp:
                resp_headers = upstream_resp.headers
                raw_body = upstream_resp.read()
            guard_cfg = guard_mod.GuardConfig(guard_mode=config.guard_mode, anchor=config.anchor)
            g_telem = guard_mod.build_passive_nonstream_telemetry(raw_body, guard_ctx, guard_cfg)
            feats["guard_telemetry"] = g_telem
            if g_telem.get("guard_action") == "preserve":
                self._get_state().inc_guard_preserved()
            raw_out = _filter_nonstream_chat_body(config, raw_body)
            cancelled = self._send_buffered_response(status, resp_headers, raw_out)
            ledger.mark_committed()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=feats,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_head - up_t0),
                first_content_ms=_round_ms(t_head - up_t0),
                first_emit_ms=_round_ms(t_end - req_t0),
                total_ms=_round_ms(t_end - req_t0),
                cancelled=cancelled,
                status=status,
                retry_reason=retry_reason,
                result_class="cancelled" if cancelled else _classify_http_status(status),
                committed=ledger.committed,
            )
            return

        if (
            config is not None
            and status == 200
            and route_path == "/v1/chat/completions"
            and "application/json" in ct
            and getattr(config, "cite_strip_enabled", True)
        ):
            t_head = self.monotonic_fn()
            with upstream_resp:
                resp_headers = upstream_resp.headers
                raw_body = upstream_resp.read()
            raw_out = _filter_nonstream_chat_body(config, raw_body)
            cancelled = self._send_buffered_response(status, resp_headers, raw_out)
            ledger.mark_committed()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=feats,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_head - up_t0),
                first_content_ms=_round_ms(t_head - up_t0),
                first_emit_ms=_round_ms(t_end - req_t0),
                total_ms=_round_ms(t_end - req_t0),
                cancelled=cancelled,
                status=status,
                retry_reason=retry_reason,
                result_class="cancelled" if cancelled else _classify_http_status(status),
                committed=ledger.committed,
            )
            return

        t_first_event: float | None = None
        t_first_emit: float | None = None
        cancelled = False
        is_chat_sse = route_path == "/v1/chat/completions" and "text/event-stream" in ct
        saw_done_generic = False
        cite_pipe = _make_cite_pipeline(config) if (is_chat_sse and status == 200) else None
        passive_obs = (
            guard_mod.PassiveStreamObserver()
            if (guard_mod is not None and guard_ctx is not None and "text/event-stream" in ct)
            else None
        )
        with upstream_resp:
            try:
                self.send_response(status)
                for name, value in upstream_resp.headers.items():
                    if name.lower() not in HOP_BY_HOP:
                        self.send_header(name, value)
                self.send_header("Connection", "close")
                self.end_headers()
                ledger.mark_committed()
                read_fn = getattr(upstream_resp, "read1", None) or upstream_resp.read
                tail_buf = b""
                while True:
                    chunk = read_fn(4096)
                    if not chunk:
                        break
                    if t_first_event is None:
                        t_first_event = self.monotonic_fn()
                    if passive_obs is not None:
                        passive_obs.feed(chunk)
                    if is_chat_sse and not saw_done_generic:
                        tail_buf = (tail_buf + chunk)[-64:]
                        if b"[DONE]" in tail_buf:
                            saw_done_generic = True
                    out_b = cite_pipe.feed(chunk) if cite_pipe is not None else chunk
                    if out_b:
                        self.wfile.write(out_b)
                        self.wfile.flush()
                        if t_first_emit is None:
                            t_first_emit = self.monotonic_fn()
                if cite_pipe is not None:
                    tail_b = cite_pipe.finalize()
                    if tail_b:
                        self.wfile.write(tail_b)
                        self.wfile.flush()
                        if t_first_emit is None:
                            t_first_emit = self.monotonic_fn()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, http.client.HTTPException):
                cancelled = True
                ledger.mark_cancelled()

        if passive_obs is not None and config is not None:
            gcfg = guard_mod.GuardConfig(guard_mode=config.guard_mode, anchor=config.anchor)
            feats["guard_telemetry"] = passive_obs.finalize_telemetry(guard_ctx, gcfg, completed=not cancelled)

        if config is not None:
            t_end = self.monotonic_fn()
            t_first_content = t_first_event if (status == 200 and t_first_event is not None) else None
            generic_incomplete = (
                not cancelled
                and is_chat_sse
                and status == 200
                and (
                    (passive_obs is not None and not passive_obs.is_protocol_complete)
                    or (passive_obs is None and not saw_done_generic)
                )
            )
            final_rc = (
                "cancelled"
                if cancelled
                else ("incomplete_stream" if generic_incomplete else _classify_http_status(status))
            )
            final_stop = ledger.terminal_stop_reason or ("missing_done_marker" if generic_incomplete else None)
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=feats,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_first_event - up_t0) if t_first_event is not None else None,
                first_content_ms=_round_ms(t_first_content - up_t0) if t_first_content is not None else None,
                first_emit_ms=_round_ms(t_first_emit - req_t0) if t_first_emit is not None else None,
                total_ms=_round_ms(t_end - req_t0),
                cancelled=cancelled,
                status=status,
                retry_reason=retry_reason,
                result_class=final_rc,
                committed=ledger.committed,
                stop_reason=final_stop,
            )

    def _read_request_body(self) -> tuple[bytes | None, bool]:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    return None, False
                size_str = line.split(b";", 1)[0].strip()
                try:
                    chunk_size = int(size_str, 16)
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
                data = self.rfile.read(chunk_size)
                if len(data) != chunk_size:
                    return None, False
                chunks.append(data)
                crlf = self.rfile.readline(4)
                if not crlf:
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
        return (self.rfile.read(length) if length > 0 else None), True

    def _validate_boundary(self, config: RelayConfig) -> tuple[str, int, str] | None:
        """Validate loopback host, target path safety, Origin CORS, admin block, and route whitelist.

        Returns None when allowed, or `(http_status_code, result_class, error_message)` when denied.
        """
        state = self._get_state()
        norm_path, path_ok = _normalize_route_path(self.path)
        if not path_ok:
            state.inc_route_blocked()
            return ("", 403, "blocked_target")

        host_hdr = self.headers.get("Host")
        if not _is_allowed_host_header(host_hdr):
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

        allowed_map = _parse_allowed_routes(config.allowed_routes)
        allowed_methods = allowed_map.get(norm_path)
        if allowed_methods is None:
            state.inc_route_blocked()
            return (norm_path, 403, "blocked_route")
        if self.command.upper() not in allowed_methods:
            state.inc_route_blocked()
            return (norm_path, 405, "blocked_method")
        return None

    def _forward(self) -> None:
        config = self._get_config()
        t_req_start = self.monotonic_fn()
        rid = secrets.token_hex(8)
        empty_feats = extract_sanitized_request_features("", None)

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
                config,
                rid=rid,
                attempt=0,
                final=True,
                method=self.command,
                route=norm_path or "<invalid>",
                features=empty_feats,
                preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=status_code,
                retry_reason="none",
                result_class=result_class,
            )
            return

        route_path, _ = _normalize_route_path(self.path)
        state = self._get_state()
        if self.command == "GET" and route_path == "/_relay/health":
            snap = state.snapshot()
            obs = self._get_observer(config)
            self._send_json_error(
                200,
                {
                    "ok": True,
                    "upstream": config.upstream,
                    "proxy_enabled": config.proxy_enabled,
                    "proxy_host": config.proxy_host,
                    "proxy_port": config.proxy_port,
                    "context_length": config.context_length,
                    "in_flight": snap["in_flight"],
                    "admin_blocked_count": snap["admin_blocked_count"],
                    "cors_blocked_count": snap["cors_blocked_count"],
                    "route_blocked_count": snap["route_blocked_count"],
                    "observe_log_errors": obs.write_error_count if obs is not None else 0,
                    "policy_mode": config.policy_summary,
                    "policy_source": config.policy_source,
                    "guard_corrected_count": snap["guard_corrected_count"],
                    "guard_preserved_count": snap["guard_preserved_count"],
                    "guard_contract_error_count": snap["guard_contract_error_count"],
                    "guard_reader_leaks": snap["guard_reader_leaks"],
                    "guard_window_disabled": snap["guard_window_disabled"],
                },
            )
            return

        state.enter_request()
        try:
            self._forward_allowed(config, route_path, rid, t_req_start)
        finally:
            state.leave_request()

    def _handle_anthropic_messages(
        self,
        config: RelayConfig,
        route_path: str,
        rid: str,
        t_req_start: float,
    ) -> None:
        """Handle `POST /v1/messages` by translating Anthropic Messages <-> OpenAI Chat Completions."""
        ra = _load_relay_anthropic_module()
        empty_feats = extract_sanitized_request_features(route_path, None)
        if ra is None:
            self._send_json_error(500, {"type": "error", "error": {"type": "api_error", "message": "Anthropic adapter unavailable."}})
            return

        auth_ok, auth_msg = ra.verify_anthropic_auth(self.headers, config.api_key)
        if not auth_ok:
            cancelled = self._send_json_error(401, ra.make_anthropic_error(401, auth_msg))
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=0,
                final=True,
                method=self.command,
                route=route_path,
                features=empty_feats,
                preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=401,
                retry_reason="none",
                result_class="unauthorized",
            )
            return

        raw_body, ok = self._read_request_body()
        if not ok or not raw_body:
            cancelled = self._send_json_error(400, ra.make_anthropic_error(400, "Invalid or empty JSON request body."))
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=0,
                final=True,
                method=self.command,
                route=route_path,
                features=empty_feats,
                preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=400,
                retry_reason="none",
                result_class="invalid_request",
            )
            return

        try:
            req_obj = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            cancelled = self._send_json_error(400, ra.make_anthropic_error(400, "Malformed JSON request body."))
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=0,
                final=True,
                method=self.command,
                route=route_path,
                features=empty_feats,
                preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=400,
                retry_reason="none",
                result_class="invalid_request",
            )
            return

        openai_payload, meta, err_tuple = ra.anthropic_request_to_openai(req_obj)
        if err_tuple is not None or openai_payload is None or meta is None:
            err_status, err_env = err_tuple if err_tuple is not None else (400, ra.make_anthropic_error(400, "Invalid request."))
            cancelled = self._send_json_error(err_status, err_env)
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=0,
                final=True,
                method=self.command,
                route=route_path,
                features=empty_feats,
                preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=err_status,
                retry_reason="none",
                result_class="invalid_request",
            )
            return

        openai_body = json.dumps(openai_payload, ensure_ascii=False).encode("utf-8")
        features = extract_sanitized_request_features("/v1/chat/completions", openai_body)
        features["body_B"] = len(raw_body)
        eff_c_read = _resolve_effective_budget_c_read_bytes(config)
        openai_body, budget_telem, overflow_err = preprocess_chat_request_body(
            "/v1/chat/completions",
            openai_body,
            max_prompt_bytes=config.max_inline_prompt_bytes,
            max_attachments=config.max_attachments,
            budget_mode=config.budget_mode,
            overflow_mode=config.overflow_mode,
            budget_c_read_bytes=eff_c_read,
            budget_reserve_bytes=config.budget_reserve_bytes,
            budget_inline_target_bytes=config.budget_inline_target_bytes,
            enable_overflow_400=config.enable_overflow_400,
        )
        if budget_telem is not None:
            features["budget_telemetry"] = budget_telem
        if overflow_err is not None:
            cancelled = self._send_json_error(400, ra.openai_error_to_anthropic(400, json.dumps(overflow_err, ensure_ascii=False)))
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=0,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=400,
                retry_reason="none",
                result_class="context_overflow_400",
            )
            return

        t_pre_done = self.monotonic_fn()
        preprocess_ms = _round_ms(t_pre_done - t_req_start)
        coordinator = self._get_coordinator()

        ledger = RequestAttemptLedger(
            rid=rid,
            max_relay_attempts=2,
            deadline_monotonic=t_req_start + max(1.0, float(config.upstream_timeout_sec)),
            tool_choice_mode=str(features.get("tool_choice_raw", "omitted")),
        )
        ledger.record_attempt()

        t_up_start = self.monotonic_fn()
        up_req = self._build_upstream_request(config, openai_body, override_path="/v1/chat/completions")
        retry_reason = "none"
        upstream_resp = None
        try:
            upstream_resp = self._open_upstream(up_req, timeout=config.upstream_timeout_sec, ledger=ledger)
        except urllib.error.HTTPError as err:
            t_err = self.monotonic_fn()
            try:
                err_body = err.read()
                err_code = err.code
            finally:
                err.close()
            is_terminal = ledger.check_http_error_terminal(err_code, err_body)
            can_retry_502 = (
                err_code == 502
                and not is_terminal
                and ledger.can_retry("502_retry", t_err)
                and (is_proxy_unavailable_error(err_code, err_body) or is_transient_502_error(err_code, err_body))
            )
            if not can_retry_502:
                cancelled = self._send_json_error(err_code, ra.openai_error_to_anthropic(err_code, err_body))
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=_round_ms(t_err - t_up_start),
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=err_code,
                    retry_reason="none",
                    result_class="cancelled" if cancelled else _classify_http_status(err_code),
                    committed=ledger.committed,
                    stop_reason=ledger.terminal_stop_reason,
                )
                return

            if is_proxy_unavailable_error(err_code, err_body):
                retry_reason = "proxy_unavailable"
                coordinator.try_reset_proxies(config, http_open=self.http_open)
            else:
                retry_reason = "transient_502"
                delay = max(0.0, float(config.transient_retry_delay_sec))
                if delay > 0.0:
                    if not ledger.has_budget_for_wait(delay, self.monotonic_fn()):
                        ledger.stop_retries("deadline_exceeded")
                        cancelled = self._send_json_error(err_code, ra.openai_error_to_anthropic(err_code, err_body))
                        ledger.mark_committed()
                        t_end = self.monotonic_fn()
                        self._emit_observe(
                            config,
                            rid=rid,
                            attempt=ledger.attempts_issued,
                            final=True,
                            method=self.command,
                            route=route_path,
                            features=features,
                            preprocess_ms=preprocess_ms,
                            ttfb_event_ms=_round_ms(t_err - t_up_start),
                            first_content_ms=None,
                            first_emit_ms=_round_ms(t_end - t_req_start),
                            total_ms=_round_ms(t_end - t_req_start),
                            cancelled=cancelled,
                            status=err_code,
                            retry_reason="deadline_exceeded",
                            result_class="cancelled" if cancelled else _classify_http_status(err_code),
                            committed=ledger.committed,
                            stop_reason=ledger.terminal_stop_reason,
                        )
                        return
                    time.sleep(delay)

            t_retry_start = self.monotonic_fn()
            retry_timeout = ledger.effective_timeout(config.upstream_timeout_sec, t_retry_start)
            if not ledger.can_retry("502_retry", t_retry_start) or retry_timeout <= 0.0:
                ledger.stop_retries("deadline_exceeded")
                cancelled = self._send_json_error(err_code, ra.openai_error_to_anthropic(err_code, err_body))
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=_round_ms(t_err - t_up_start),
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=err_code,
                    retry_reason="deadline_exceeded",
                    result_class="cancelled" if cancelled else _classify_http_status(err_code),
                    committed=ledger.committed,
                    stop_reason=ledger.terminal_stop_reason,
                )
                return

            ledger.consume_retry("502_retry")
            t_up_start = t_retry_start
            retry_req = self._build_upstream_request(config, openai_body, override_path="/v1/chat/completions")
            try:
                upstream_resp = self._open_upstream(retry_req, timeout=retry_timeout, ledger=ledger)
            except urllib.error.HTTPError as r_err:
                try:
                    rb = r_err.read()
                    rc = r_err.code
                finally:
                    r_err.close()
                cancelled = self._send_json_error(rc, ra.openai_error_to_anthropic(rc, rb))
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=_round_ms(t_end - t_up_start),
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=rc,
                    retry_reason=retry_reason,
                    result_class="cancelled" if cancelled else _classify_http_status(rc),
                    committed=ledger.committed,
                )
                return
            except _ClientDisconnectedError:
                ledger.mark_cancelled()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=None,
                    first_content_ms=None,
                    first_emit_ms=None,
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=True,
                    status=499,
                    retry_reason=retry_reason,
                    result_class="cancelled",
                    committed=ledger.committed,
                    stop_reason=ledger.terminal_stop_reason or "cancelled",
                )
                return
            except OSError as r_err:
                cancelled = self._send_json_error(502, ra.make_anthropic_error(502, f"relay cannot reach local interface: {r_err}"))
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=None,
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=502,
                    retry_reason=retry_reason,
                    result_class="upstream_connect_error",
                    committed=ledger.committed,
                )
                return
        except _ClientDisconnectedError:
            ledger.mark_cancelled()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=None,
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=True,
                status=499,
                retry_reason="none",
                result_class="cancelled",
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason or "cancelled",
            )
            return
        except OSError as err:
            cancelled = self._send_json_error(502, ra.make_anthropic_error(502, f"relay cannot reach local interface: {err}"))
            ledger.mark_committed()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=502,
                retry_reason="none",
                result_class="upstream_connect_error",
                committed=ledger.committed,
            )
            return

        assert upstream_resp is not None
        status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
        ct = (upstream_resp.headers.get("Content-Type") or "").lower() if hasattr(upstream_resp, "headers") else ""

        if status != 200:
            with upstream_resp:
                err_raw = upstream_resp.read()
            cancelled = self._send_json_error(status, ra.openai_error_to_anthropic(status, err_raw))
            ledger.mark_committed()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_end - t_up_start),
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=status,
                retry_reason=retry_reason,
                result_class="cancelled" if cancelled else _classify_http_status(status),
                committed=ledger.committed,
            )
            return

        if meta.stream and "text/event-stream" in ct:
            t_first_event: float | None = None
            t_first_emit: float | None = None
            cancelled = False
            cite_pipe = _make_cite_pipeline(config)
            translator = ra.AnthropicSSETranslator(
                requested_model=meta.requested_model,
                message_id=meta.message_id,
                include_thoughts=meta.include_thoughts,
            )
            with upstream_resp:
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    ledger.mark_committed()
                    read_fn = getattr(upstream_resp, "read1", None) or upstream_resp.read
                    while True:
                        chunk = read_fn(4096)
                        if not chunk:
                            break
                        if t_first_event is None:
                            t_first_event = self.monotonic_fn()
                        cleaned = cite_pipe.feed(chunk) if cite_pipe is not None else chunk
                        if cleaned:
                            anth_bytes = translator.feed(cleaned)
                            if anth_bytes:
                                self.wfile.write(anth_bytes)
                                self.wfile.flush()
                                if t_first_emit is None:
                                    t_first_emit = self.monotonic_fn()
                    if cite_pipe is not None:
                        tail_c = cite_pipe.finalize()
                        if tail_c:
                            anth_tail = translator.feed(tail_c)
                            if anth_tail:
                                self.wfile.write(anth_tail)
                                self.wfile.flush()
                                if t_first_emit is None:
                                    t_first_emit = self.monotonic_fn()
                    final_anth = translator.finalize()
                    if final_anth:
                        self.wfile.write(final_anth)
                        self.wfile.flush()
                        if t_first_emit is None:
                            t_first_emit = self.monotonic_fn()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, http.client.HTTPException):
                    cancelled = True
                    ledger.mark_cancelled()
            t_end = self.monotonic_fn()
            if cancelled:
                final_rc = "cancelled"
            elif translator.saw_error:
                final_rc = "stream_error"
            elif not translator.saw_done:
                final_rc = "incomplete_stream"
            else:
                final_rc = "ok"
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
                first_content_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
                first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=200,
                retry_reason=retry_reason,
                result_class=final_rc,
                committed=ledger.committed,
            )
            return

        # Non-streaming JSON response (or JSON fallback)
        t_head = self.monotonic_fn()
        with upstream_resp:
            raw_up = upstream_resp.read()
        raw_up = _filter_nonstream_chat_body(config, raw_up)
        try:
            oa_obj = json.loads(raw_up.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            cancelled = self._send_json_error(502, ra.make_anthropic_error(502, "Upstream returned invalid JSON."))
            ledger.mark_committed()
            return
        if not isinstance(oa_obj, dict):
            cancelled = self._send_json_error(502, ra.make_anthropic_error(502, "Upstream returned non-object JSON."))
            ledger.mark_committed()
            return
        if "error" in oa_obj and oa_obj["error"] and "choices" not in oa_obj:
            cancelled = self._send_json_error(502, ra.openai_error_to_anthropic(502, raw_up))
            ledger.mark_committed()
            return

        anth_msg = ra.openai_completion_to_anthropic(
            oa_obj,
            requested_model=meta.requested_model,
            include_thoughts=meta.include_thoughts,
            message_id=meta.message_id,
        )
        cancelled = self._send_json_error(200, anth_msg)
        ledger.mark_committed()
        t_end = self.monotonic_fn()
        self._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=self.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_head - t_up_start),
            first_content_ms=_round_ms(t_head - t_up_start),
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=200,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "ok",
            committed=ledger.committed,
        )

    def _forward_allowed(self, config: RelayConfig, route_path: str, rid: str, t_req_start: float) -> None:
        if self.command == "POST" and route_path == "/v1/messages":
            self._handle_anthropic_messages(config, route_path, rid, t_req_start)
            return

        coordinator = self._get_coordinator()
        body, ok = self._read_request_body()
        if not ok:
            cancelled = self._send_json_error(
                400,
                {"error": {"type": "invalid_request_error", "message": "Invalid Content-Length or chunked request body."}},
            )
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=0,
                final=True,
                method=self.command,
                route=route_path,
                features=extract_sanitized_request_features(route_path, None),
                preprocess_ms=_round_ms(t_end - t_req_start),
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=400,
                retry_reason="none",
                result_class="invalid_request",
            )
            return

        features = extract_sanitized_request_features(route_path, body)
        pre_anchor_body = body
        if self.command == "POST" and body:
            body, budget_telem, overflow_err = preprocess_chat_request_body(
                self.path,
                body,
                max_prompt_bytes=config.max_inline_prompt_bytes,
                max_attachments=config.max_attachments,
                budget_mode=config.budget_mode,
                overflow_mode=config.overflow_mode,
                budget_c_read_bytes=_resolve_effective_budget_c_read_bytes(config),
                budget_reserve_bytes=config.budget_reserve_bytes,
                budget_inline_target_bytes=config.budget_inline_target_bytes,
                enable_overflow_400=config.enable_overflow_400,
            )
            if budget_telem is not None:
                features["budget_telemetry"] = budget_telem
            if overflow_err is not None:
                cancelled = self._send_json_error(400, overflow_err)
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=0,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=_round_ms(t_end - t_req_start),
                    ttfb_event_ms=None,
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=400,
                    retry_reason="none",
                    result_class="context_overflow_400",
                )
                return
            pre_anchor_body = body
            # Optional WO-04 short anchor (<150 B, default anchor=False, skipped when last is tool)
            if config.anchor and route_path == "/v1/chat/completions" and body:
                rg = _load_relay_guard_module()
                if rg is not None:
                    try:
                        parsed_for_anchor = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        parsed_for_anchor = None
                    if isinstance(parsed_for_anchor, dict):
                        gctx_a = rg.extract_guard_context(
                            parsed_for_anchor,
                            guard_mode=config.guard_mode,
                            remaining_retries=0,
                        )
                        budget_ok = not bool(
                            isinstance(budget_telem, dict) and budget_telem.get("overflow_detected")
                        )
                        anchored_payload, anchored = rg.apply_short_anchor(
                            parsed_for_anchor,
                            anchor=True,
                            local_task=gctx_a.local_task,
                            budget_allows=budget_ok,
                        )
                        if anchored:
                            body = json.dumps(anchored_payload, ensure_ascii=False).encode("utf-8")
        t_pre_done = self.monotonic_fn()
        preprocess_ms = _round_ms(t_pre_done - t_req_start)

        # Record post-normalization telemetry_est_B aligned 1:1 with relay_budget P
        tc_mode = str(features.get("tool_choice_raw", "omitted"))
        named_tool: str | None = None
        if route_path == "/v1/chat/completions" and pre_anchor_body:
            try:
                p_norm = json.loads(pre_anchor_body.decode("utf-8"))
                if isinstance(p_norm, dict):
                    features["telemetry_est_B"] = _estimate_payload_text_bytes(
                        p_norm.get("messages") if isinstance(p_norm.get("messages"), list) else [],
                        p_norm.get("tools"),
                    )
                    raw_tc = p_norm.get("tool_choice")
                    if isinstance(raw_tc, dict):
                        fn = raw_tc.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"].strip():
                            named_tool = fn["name"].strip()
                        elif isinstance(raw_tc.get("name"), str) and raw_tc["name"].strip():
                            named_tool = raw_tc["name"].strip()
            except (UnicodeDecodeError, ValueError):
                pass

        ledger = RequestAttemptLedger(
            rid=rid,
            max_relay_attempts=2,
            deadline_monotonic=t_req_start + max(1.0, float(config.upstream_timeout_sec)),
            tool_choice_mode=tc_mode,
            named_tool=named_tool,
        )
        ledger.record_attempt()

        t_up_start = self.monotonic_fn()
        request = self._build_upstream_request(config, body)
        try:
            upstream_resp = self._open_upstream(request, timeout=config.upstream_timeout_sec, ledger=ledger)
        except urllib.error.HTTPError as err:
            t_err = self.monotonic_fn()
            try:
                err_body = err.read()
                err_headers = err.headers
                err_code = err.code
            finally:
                err.close()

            is_terminal = ledger.check_http_error_terminal(err_code, err_body)
            if err_code != 502 or is_terminal or not ledger.can_retry("502_retry", t_err):
                cancelled = self._send_buffered_response(err_code, err_headers, err_body)
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=_round_ms(t_err - t_up_start),
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=err_code,
                    retry_reason="none",
                    result_class="cancelled" if cancelled else _classify_http_status(err_code),
                    committed=ledger.committed,
                    stop_reason=ledger.terminal_stop_reason,
                )
                return

            retry_reason = "none"
            if is_proxy_unavailable_error(err_code, err_body):
                if (
                    config.proxy_enabled
                    and config.proxy_host
                    and config.proxy_port > 0
                    and not self.probe_fn(config.proxy_host, config.proxy_port, config.probe_timeout_sec)
                ):
                    cancelled = self._send_json_error(
                        502,
                        {
                            "error": {
                                "type": "local_proxy_unreachable",
                                "message": f"本机代理 {config.proxy_host}:{config.proxy_port} 未连通，请检查本地代理软件（如 Clash Verge）是否已开启。",
                            }
                        },
                    )
                    ledger.mark_committed()
                    t_end = self.monotonic_fn()
                    self._emit_observe(
                        config,
                        rid=rid,
                        attempt=ledger.attempts_issued,
                        final=True,
                        method=self.command,
                        route=route_path,
                        features=features,
                        preprocess_ms=preprocess_ms,
                        ttfb_event_ms=_round_ms(t_err - t_up_start),
                        first_content_ms=None,
                        first_emit_ms=_round_ms(t_end - t_req_start),
                        total_ms=_round_ms(t_end - t_req_start),
                        cancelled=cancelled,
                        status=502,
                        retry_reason="none",
                        result_class="proxy_unreachable",
                        committed=ledger.committed,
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
                        cancelled = self._send_buffered_response(err_code, err_headers, err_body)
                        ledger.mark_committed()
                        t_end = self.monotonic_fn()
                        self._emit_observe(
                            config,
                            rid=rid,
                            attempt=ledger.attempts_issued,
                            final=True,
                            method=self.command,
                            route=route_path,
                            features=features,
                            preprocess_ms=preprocess_ms,
                            ttfb_event_ms=_round_ms(t_err - t_up_start),
                            first_content_ms=None,
                            first_emit_ms=_round_ms(t_end - t_req_start),
                            total_ms=_round_ms(t_end - t_req_start),
                            cancelled=cancelled,
                            status=err_code,
                            retry_reason="deadline_exceeded",
                            result_class="cancelled" if cancelled else _classify_http_status(err_code),
                            committed=ledger.committed,
                            stop_reason=ledger.terminal_stop_reason,
                        )
                        return
                    time.sleep(delay)
            else:
                cancelled = self._send_buffered_response(err_code, err_headers, err_body)
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=_round_ms(t_err - t_up_start),
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=err_code,
                    retry_reason="none",
                    result_class="cancelled" if cancelled else _classify_http_status(err_code),
                    committed=ledger.committed,
                )
                return

            # Re-check deadline, cancellation, and commit state strictly AFTER backoff/reset and BEFORE sending
            t_retry_start = self.monotonic_fn()
            retry_timeout = ledger.effective_timeout(config.upstream_timeout_sec, t_retry_start)
            if not ledger.can_retry("502_retry", t_retry_start) or retry_timeout <= 0.0:
                ledger.stop_retries("deadline_exceeded")
                cancelled = self._send_buffered_response(err_code, err_headers, err_body)
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=_round_ms(t_err - t_up_start),
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=err_code,
                    retry_reason="deadline_exceeded",
                    result_class="cancelled" if cancelled else _classify_http_status(err_code),
                    committed=ledger.committed,
                    stop_reason=ledger.terminal_stop_reason,
                )
                return

            # Record failed attempt 1 before issuing mutually exclusive retry attempt 2
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=False,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_err - t_up_start),
                first_content_ms=None,
                first_emit_ms=None,
                total_ms=_round_ms(t_err - t_req_start),
                cancelled=False,
                status=err_code,
                retry_reason=retry_reason,
                result_class="upstream_502",
                committed=False,
            )

            ledger.consume_retry("502_retry")
            retry_request = self._build_upstream_request(config, body)
            try:
                retry_resp = self._open_upstream(retry_request, timeout=retry_timeout, ledger=ledger)
            except urllib.error.HTTPError as retry_err:
                t_rerr = self.monotonic_fn()
                try:
                    retry_body = retry_err.read()
                    retry_headers = retry_err.headers
                    retry_code = retry_err.code
                finally:
                    retry_err.close()
                ledger.check_http_error_terminal(retry_code, retry_body)
                cancelled = self._send_buffered_response(retry_code, retry_headers, retry_body)
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=_round_ms(t_rerr - t_retry_start),
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=retry_code,
                    retry_reason=retry_reason,
                    result_class="cancelled" if cancelled else _classify_http_status(retry_code),
                    committed=ledger.committed,
                    stop_reason=ledger.terminal_stop_reason,
                )
                return
            except _ClientDisconnectedError:
                ledger.mark_cancelled()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=None,
                    first_content_ms=None,
                    first_emit_ms=None,
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=True,
                    status=499,
                    retry_reason=retry_reason,
                    result_class="cancelled",
                    committed=ledger.committed,
                    stop_reason=ledger.terminal_stop_reason or "cancelled",
                )
                return
            except OSError as retry_err:
                cancelled = self._send_json_error(
                    502,
                    {"error": {"message": f"relay cannot reach the local interface: {retry_err}"}},
                )
                ledger.mark_committed()
                t_end = self.monotonic_fn()
                self._emit_observe(
                    config,
                    rid=rid,
                    attempt=ledger.attempts_issued,
                    final=True,
                    method=self.command,
                    route=route_path,
                    features=features,
                    preprocess_ms=preprocess_ms,
                    ttfb_event_ms=None,
                    first_content_ms=None,
                    first_emit_ms=_round_ms(t_end - t_req_start),
                    total_ms=_round_ms(t_end - t_req_start),
                    cancelled=cancelled,
                    status=502,
                    retry_reason=retry_reason,
                    result_class="upstream_connect_error",
                    committed=ledger.committed,
                )
                return

            # Attempt 2 is already consumed by 502_retry: BOTH empty-stream fallback and guard retry are strictly closed!
            self._stream_response(
                retry_resp,
                config=config,
                request_body=body,
                orig_request_body=pre_anchor_body,
                route_path=route_path,
                rid=rid,
                ledger=ledger,
                features=features,
                t_req_start=t_req_start,
                t_up_start=t_retry_start,
                preprocess_ms=preprocess_ms,
                retry_reason=retry_reason,
                allow_fallback=False,
                allow_guard_retry=False,
            )
            return
        except _ClientDisconnectedError:
            ledger.mark_cancelled()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=None,
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=True,
                status=499,
                retry_reason="none",
                result_class="cancelled",
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason or "cancelled",
            )
            return
        except OSError as err:
            cancelled = self._send_json_error(
                502,
                {"error": {"message": f"relay cannot reach the local interface: {err}"}},
            )
            ledger.mark_committed()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=502,
                retry_reason="none",
                result_class="upstream_connect_error",
                committed=ledger.committed,
            )
            return

        if self.command == "GET" and route_path == "/v1/models":
            t_head = self.monotonic_fn()
            with upstream_resp:
                status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
                raw_body = upstream_resp.read()
                resp_headers = upstream_resp.headers
            if status == 200:
                raw_body = enrich_models_response_body(
                    self.path,
                    raw_body,
                    default_context_length=config.context_length,
                )
            cancelled = self._send_buffered_response(status, resp_headers, raw_body)
            ledger.mark_committed()
            t_end = self.monotonic_fn()
            self._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=self.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_head - t_up_start),
                first_content_ms=_round_ms(t_head - t_up_start) if status == 200 else None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=status,
                retry_reason="none",
                result_class="cancelled" if cancelled else _classify_http_status(status),
                committed=ledger.committed,
            )
            return

        self._stream_response(
            upstream_resp,
            config=config,
            request_body=body,
            orig_request_body=pre_anchor_body,
            route_path=route_path,
            rid=rid,
            ledger=ledger,
            features=features,
            t_req_start=t_req_start,
            t_up_start=t_up_start,
            preprocess_ms=preprocess_ms,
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
    secret_base = base_dir
    if secret_base is None and stack_config is not None:
        secret_base = stack_config.root
    api_key = load_secret_text("api-key.txt", base_dir=secret_base)
    try:
        admin_token = load_secret_text("admin-token.txt", base_dir=secret_base)
    except FileNotFoundError:
        admin_token = ""

    if stack_config is None:
        rc = _load_runtime_config_module()
        if rc is not None:
            stack_config = rc.load_stack_config(
                root=base_dir if base_dir is not None else None,
                probe_proxy=False,
            )

    if stack_config is not None:
        pol = getattr(stack_config, "relay_policy", None)
        pol_summary = (
            f"b={pol.budget_mode},o={pol.overflow_mode},g={pol.guard_mode},a={1 if pol.anchor else 0}"
            if pol is not None
            else "b=off,o=window,g=observe,a=0"
        )
        pol_source = pol.source if pol is not None else "default"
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
            policy_source=pol_source,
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
        )
    return RelayConfig(api_key=api_key, admin_token=admin_token)


class RelayHTTPServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR allows multiple processes to bind the same port simultaneously.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True
    error_log_path: Path | None = None

    def handle_error(self, request, client_address) -> None:
        exc_type, _, _ = sys.exc_info()
        if exc_type is not None and issubclass(
            exc_type, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
        ):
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    ns = parse_args(sys.argv[1:] if argv is None else argv)
    rc = _load_runtime_config_module()
    stack_cfg = (
        rc.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True)
        if rc is not None
        else None
    )
    host = (ns.host or (stack_cfg.relay.host if stack_cfg else "127.0.0.1")).strip()
    if host.lower() not in LOOPBACK_HOSTS:
        host = "127.0.0.1"
    port = (
        ns.port
        if ns.port is not None
        else (ns.positional_port if ns.positional_port is not None else (stack_cfg.relay.port if stack_cfg else 8084))
    )
    config = build_default_config(
        base_dir=Path(ns.root) if ns.root else None,
        stack_config=stack_cfg,
    )
    if ns.upstream:
        config.upstream = ns.upstream.rstrip("/")
    if ns.proxy_host is not None:
        config.proxy_host = ns.proxy_host
    if ns.proxy_port is not None:
        config.proxy_port = ns.proxy_port
        config.proxy_enabled = ns.proxy_port > 0

    coordinator = ResetCoordinator()
    handler_cls = make_relay_handler(config=config, reset_coordinator=coordinator)
    server = RelayHTTPServer((host, port), handler_cls)
    if stack_cfg is not None:
        server.error_log_path = stack_cfg.root / "relay-error.log"
    if sys.stdout is not None:
        try:
            print(f"relay listening on http://{host}:{port} -> {config.upstream}", flush=True)
        except OSError:
            pass
    server.serve_forever()


if __name__ == "__main__":
    main()
