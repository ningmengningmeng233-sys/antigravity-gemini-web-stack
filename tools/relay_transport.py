"""Transport, disconnect cancellation, retry ledger, and proxy reset helpers for local-relay.py.

Pure Python 3.10+ standard library, zero third-party dependencies.
"""
from __future__ import annotations

import http.client
import io
import json
import select
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

UPSTREAM = "http://127.0.0.1:8083"
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def loopback_urlopen(req, timeout=None):
    return _LOOPBACK_OPENER.open(req, timeout=timeout)


class _ClientDisconnectedError(OSError):
    """Raised when the downstream client TCP socket closes while awaiting upstream."""


def _is_socket_eof_or_closed(sock: socket.socket, timeout: float = 0.25) -> bool:
    """Non-destructively check whether a client socket has received FIN/RST (EOF)."""
    try:
        fd = sock.fileno()
        if fd < 0:
            return True
        rlist, _, xlist = select.select([sock], [], [sock], timeout)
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


def _extract_response_socket(resp: http.client.HTTPResponse | None) -> socket.socket | None:
    if resp is None:
        return None
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    return sock if isinstance(sock, socket.socket) else None


def _abort_http_connection(
    conn: http.client.HTTPConnection | None,
    sock: socket.socket | None = None,
) -> None:
    sockets: list[socket.socket] = []
    if isinstance(sock, socket.socket):
        sockets.append(sock)
    conn_sock = getattr(conn, "sock", None) if conn is not None else None
    if isinstance(conn_sock, socket.socket) and conn_sock not in sockets:
        sockets.append(conn_sock)
    for s in sockets:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            s.close()
        except OSError:
            pass
    if conn is not None:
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
        self._upstream_sock: socket.socket | None = None
        self.disconnected = False
        self._thread: threading.Thread | None = None

    def attach_connection(
        self,
        conn: http.client.HTTPConnection | None,
        upstream_sock: socket.socket | None = None,
    ) -> None:
        abort_now = False
        with self._lock:
            self._conn = conn
            if isinstance(upstream_sock, socket.socket):
                self._upstream_sock = upstream_sock
            elif conn is not None and isinstance(getattr(conn, "sock", None), socket.socket):
                self._upstream_sock = conn.sock
            abort_now = self.disconnected and (conn is not None or self._upstream_sock is not None)
            target_sock = self._upstream_sock
        if abort_now:
            _abort_http_connection(conn, sock=target_sock)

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
            up_sock = self._upstream_sock
        _abort_http_connection(conn, sock=up_sock)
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
            self._upstream_sock = None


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
            data = self._resp.read(amt) if amt is not None else self._resp.read()
        except (OSError, http.client.HTTPException):
            if self._watcher is not None and self._watcher.disconnected:
                raise _ClientDisconnectedError("client disconnected during upstream read")
            raise
        if self._watcher is not None and self._watcher.disconnected:
            raise _ClientDisconnectedError("client disconnected during upstream read")
        return data

    def read1(self, amt: int = 4096) -> bytes:
        try:
            fn = getattr(self._resp, "read1", None)
            data = fn(amt) if fn is not None else self._resp.read(amt)
        except (OSError, http.client.HTTPException):
            if self._watcher is not None and self._watcher.disconnected:
                raise _ClientDisconnectedError("client disconnected during upstream stream")
            raise
        if not data and self._watcher is not None and self._watcher.disconnected:
            raise _ClientDisconnectedError("client disconnected during upstream stream")
        return data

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


_HTTPResponseAdapter = _CancellableHTTPResponse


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
        # Capture the live socket BEFORE conn.getresponse() detaches conn.sock on `Connection: close`.
        watcher.attach_connection(conn, upstream_sock=getattr(conn, "sock", None))
        resp = conn.getresponse()
        resp_sock = _extract_response_socket(resp)
        if resp_sock is not None:
            watcher.attach_connection(conn, upstream_sock=resp_sock)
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
            disconnected = watcher.disconnected
            watcher.stop()
            try:
                resp.close()
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            if disconnected:
                raise _ClientDisconnectedError("client disconnected while reading upstream error")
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


DEFAULT_MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024


class RequestBodyTooLargeError(Exception):
    """Raised when an inbound HTTP request body exceeds max_request_body_bytes."""

    def __init__(self, limit: int) -> None:
        self.limit = int(limit)
        super().__init__(f"Request body exceeds limit of {self.limit} bytes.")


HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "authorization",
    "x-api-key",
    "x-goog-api-key",
    "accept-encoding",
    "proxy-connection",
}

CREDENTIAL_IDENTITY_HEADERS = frozenset({
    "authorization",
    "x-api-key",
    "x-goog-api-key",
    "api-key",
    "x-auth-token",
    "x-access-token",
    "x-authorization",
    "x-api-token",
    "x-lingo-token",
    "cf-access-token",
    "cf-access-jwt-assertion",
    "cf-access-client-id",
    "cf-access-client-secret",
    "cookie",
    "set-cookie",
    "proxy-authorization",
})

PROXY_CHAIN_SPOOF_HEADERS = frozenset({
    "host",
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-forwarded-server",
    "x-forwarded-prefix",
    "x-real-ip",
    "cf-connecting-ip",
    "true-client-ip",
    "x-client-ip",
    "x-original-forwarded-for",
    "x-ssl-client-cert",
    "x-c1-ingress",
    "x-organization-uuid",
    "anthropic-organization-id",
})

FRAMING_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "content-encoding",
    "content-md5",
    "content-digest",
    "digest",
    "content-length",
    "transfer-encoding",
    "expect",
    "te",
    "trailer",
    "trailers",
    "upgrade",
    "proxy-connection",
    "proxy-authenticate",
    "keep-alive",
    "accept-encoding",
})

REQUEST_STRIP_HEADERS = frozenset(
    CREDENTIAL_IDENTITY_HEADERS
    | PROXY_CHAIN_SPOOF_HEADERS
    | FRAMING_HOP_BY_HOP_HEADERS
)


def extract_connection_tokens(headers) -> frozenset[str]:
    """Parse dynamic header names listed in one or more `Connection:` headers."""
    if headers is None:
        return frozenset()
    raw_values: list[str] = []
    if hasattr(headers, "get_all"):
        raw_values = list(headers.get_all("Connection") or [])
    elif hasattr(headers, "items"):
        raw_values = [str(v) for k, v in headers.items() if str(k).lower() == "connection"]
    tokens: set[str] = set()
    for val in raw_values:
        for part in str(val).split(","):
            tok = part.strip().lower()
            if tok:
                tokens.add(tok)
    return frozenset(tokens)


def should_strip_upstream_request_header(
    name: str,
    connection_tokens: frozenset[str] = frozenset(),
) -> bool:
    """Return True if a client request header must be stripped before upstream forwarding."""
    low = str(name or "").strip().lower()
    if not low:
        return True
    return (
        low in REQUEST_STRIP_HEADERS
        or low.startswith("proxy-")
        or low in connection_tokens
    )


def resolve_secret_path(filename: str, base_dir: Path | None = None) -> Path:
    base = Path(base_dir).resolve() if base_dir is not None else Path(__file__).resolve().parent
    for candidate in (base / filename, base.parent / filename):
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(f"Secret file not found in {base} or {base.parent}: {filename}")


def load_secret_text(filename: str, base_dir: Path | None = None) -> str:
    return resolve_secret_path(filename, base_dir=base_dir).read_text(encoding="utf-8").strip()


def probe_tcp_alive(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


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
        config: Any,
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
