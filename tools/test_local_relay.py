"""Unit tests for local-relay.py (TDD suite)."""
from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

RELAY_PATH = Path(__file__).resolve().parent / "local-relay.py"


def load_relay_module():
    spec = importlib.util.spec_from_file_location("local_relay", RELAY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def get_unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _TcpAliveFixture:
    """Ephemeral TCP listener simulating an alive local proxy port."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = int(self._sock.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        self._sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
                conn.close()
            except TimeoutError:
                continue
            except OSError:
                break

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def _start_relay_server(relay_mod, config):
    coordinator = relay_mod.ResetCoordinator()
    handler_cls = relay_mod.make_relay_handler(config=config, reset_coordinator=coordinator)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, coordinator


def test_resolve_secret_path_and_load_secret_text_isolated(tmp_path: Path):
    relay_mod = load_relay_module()

    parent_dir = tmp_path / "root"
    tools_dir = parent_dir / "tools"
    tools_dir.mkdir(parents=True)

    parent_secret = parent_dir / "api-key.txt"
    parent_secret.write_text("  parent-secret-value \n", encoding="utf-8")

    # Falls back to base_dir.parent when not present in base_dir
    resolved = relay_mod.resolve_secret_path("api-key.txt", base_dir=tools_dir)
    assert resolved == parent_secret.resolve()
    assert relay_mod.load_secret_text("api-key.txt", base_dir=tools_dir) == "parent-secret-value"

    # Prefers base_dir over base_dir.parent
    local_secret = tools_dir / "api-key.txt"
    local_secret.write_text("  local-secret-value  \r\n", encoding="utf-8")
    resolved_local = relay_mod.resolve_secret_path("api-key.txt", base_dir=tools_dir)
    assert resolved_local == local_secret.resolve()
    assert relay_mod.load_secret_text("api-key.txt", base_dir=tools_dir) == "local-secret-value"

    # Missing file raises FileNotFoundError within tmp_path without touching real repo files
    missing_dir = tmp_path / "isolated" / "sub"
    missing_dir.mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        relay_mod.load_secret_text("admin-token.txt", base_dir=missing_dir)


def test_reset_coordinator_first_call_small_monotonic_timestamp_not_debounced():
    relay_mod = load_relay_module()
    coord = relay_mod.ResetCoordinator()
    cfg = relay_mod.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="test-api-key",
        admin_token="test-admin-token",
        reset_debounce_sec=3.0,
    )

    calls: list[tuple[str, str]] = []

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    def fake_open(req, timeout=5.0):
        calls.append((req.get_method(), req.full_url))
        assert req.get_header("Authorization") == "Bearer test-admin-token"
        if req.full_url.endswith("/admin/api/proxies"):
            return _FakeResp(json.dumps({"proxies": [{"id": 7, "enabled": True}, {"id": 8, "enabled": False}]}).encode())
        if req.full_url.endswith("/admin/api/proxies/7/reset"):
            return _FakeResp(b'{"ok":true}')
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    # First call at monotonic t=0.5 (< 3.0) must NOT be skipped
    res1 = coord.try_reset_proxies(cfg, http_open=fake_open, now_fn=lambda: 0.5)
    assert res1["attempted"] is True
    assert res1["debounced"] is False
    assert res1["reset_ids"] == [7]
    assert calls == [
        ("GET", "http://127.0.0.1:18083/admin/api/proxies"),
        ("POST", "http://127.0.0.1:18083/admin/api/proxies/7/reset"),
    ]

    # Second call at t=1.0 (< 3.0 since 0.5) must be debounced
    res2 = coord.try_reset_proxies(cfg, http_open=fake_open, now_fn=lambda: 1.0)
    assert res2 == {"attempted": False, "debounced": True, "reset_ids": []}
    assert len(calls) == 2

    # Third call at t=3.6 (>= 3.0 since 0.5) triggers again
    res3 = coord.try_reset_proxies(cfg, http_open=fake_open, now_fn=lambda: 3.6)
    assert res3["attempted"] is True
    assert res3["debounced"] is False
    assert res3["reset_ids"] == [7]


def test_reset_coordinator_payload_variants_and_error_safety(capsys):
    relay_mod = load_relay_module()
    secret_tok = "super-secret-admin-tok-xyz"
    cfg = relay_mod.RelayConfig(
        upstream="http://127.0.0.1:18083",
        admin_token=secret_tok,
    )

    class _FakeResp:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # Empty proxies list falls back to [1]; also supports list & {"items": [...]}
    for payload, expected_ids in [
        ([], [1]),
        ([{"id": 2, "enabled": True}], [2]),
        ({"items": [{"id": 3, "enabled": True}, {"id": 4, "enabled": False}]}, [3]),
    ]:
        coord = relay_mod.ResetCoordinator()
        reset_urls: list[str] = []

        def open_variant(req, timeout=5.0, _p=payload):
            if req.full_url.endswith("/admin/api/proxies"):
                return _FakeResp(json.dumps(_p).encode())
            reset_urls.append(req.full_url)
            return _FakeResp(b"{}")

        out = coord.try_reset_proxies(cfg, http_open=open_variant, now_fn=lambda: 10.0)
        assert out["attempted"] is True
        assert out["debounced"] is False
        assert out["reset_ids"] == expected_ids
        assert reset_urls == [f"http://127.0.0.1:18083/admin/api/proxies/{pid}/reset" for pid in expected_ids]

    # Error safety: OSError / HTTPError / ValueError never crash and never print secret_tok
    for err in [OSError("boom"), ValueError("bad json"), urllib.error.HTTPError("http://x", 500, "err", {}, None)]:
        coord = relay_mod.ResetCoordinator()

        def failing_open(req, timeout=5.0, _e=err):
            raise _e

        out = coord.try_reset_proxies(cfg, http_open=failing_open, now_fn=lambda: 10.0)
        assert out["attempted"] is True
        assert out["debounced"] is False
        assert out["error"] == type(err).__name__

    captured = capsys.readouterr()
    assert secret_tok not in captured.out
    assert secret_tok not in captured.err


def test_200_sse_zero_buffer_streaming():
    relay_mod = load_relay_module()
    first_chunk_received = threading.Event()
    allow_second_chunk = threading.Event()

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"data: first-event\n\n")
            self.wfile.flush()
            assert first_chunk_received.wait(timeout=3.0), "relay buffered first SSE chunk!"
            allow_second_chunk.wait(timeout=3.0)
            self.wfile.write(b"data: second-event\n\n")
            self.wfile.flush()

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="test-key",
        admin_token="test-admin",
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b'{"stream":true}',
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            assert resp.status == 200
            line1 = resp.readline()
            assert line1 == b"data: first-event\n"
            first_chunk_received.set()
            allow_second_chunk.set()
            rest = resp.read()
            assert b"data: second-event\n\n" in rest
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_502_proxy_unavailable_7897_alive_resets_and_retries_once():
    relay_mod = load_relay_module()
    proxy_mock = _TcpAliveFixture()
    state = {"chat_calls": 0, "proxies_gets": 0, "resets": 0, "chat_auth": [], "admin_auth": []}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/admin/api/proxies":
                state["proxies_gets"] += 1
                state["admin_auth"].append(self.headers.get("Authorization"))
                body = json.dumps([{"id": 1, "enabled": True}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self):
            if self.path == "/admin/api/proxies/1/reset":
                state["resets"] += 1
                state["admin_auth"].append(self.headers.get("Authorization"))
                body = b'{"reset":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            length = int(self.headers.get("Content-Length") or 0)
            req_body = self.rfile.read(length)
            assert req_body == b'{"msg":"hi"}'
            state["chat_calls"] += 1
            state["chat_auth"].append(self.headers.get("Authorization"))
            if state["chat_calls"] == 1:
                err_body = json.dumps({"error": {"type": "proxy_unavailable", "message": "circuit open"}}).encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)
            else:
                ok_body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(ok_body)))
                self.end_headers()
                self.wfile.write(ok_body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="unit-api-key",
        admin_token="unit-admin-tok",
        proxy_host="127.0.0.1",
        proxy_port=proxy_mock.port,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b'{"msg":"hi"}',
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            assert resp.status == 200
            assert resp.read() == b'{"ok":true}'
        assert state["chat_calls"] == 2
        assert state["proxies_gets"] == 1
        assert state["resets"] == 1
        assert state["chat_auth"] == ["Bearer unit-api-key", "Bearer unit-api-key"]
        assert state["admin_auth"] == ["Bearer unit-admin-tok", "Bearer unit-admin-tok"]
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()
        proxy_mock.close()


def test_502_second_failure_no_infinite_loop():
    relay_mod = load_relay_module()
    proxy_mock = _TcpAliveFixture()
    state = {"chat_calls": 0, "resets": 0}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/admin/api/proxies":
                body = b'[{"id": 1, "enabled": true}]'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self):
            if self.path == "/admin/api/proxies/1/reset":
                state["resets"] += 1
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            state["chat_calls"] += 1
            body = json.dumps({"error": {"type": "proxy_unavailable", "attempt": state["chat_calls"]}}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        proxy_port=proxy_mock.port,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b"{}",
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5.0)
        assert exc_info.value.code == 502
        payload = json.loads(exc_info.value.read().decode("utf-8"))
        assert payload["error"]["attempt"] == 2
        assert state["chat_calls"] == 2
        assert state["resets"] == 1
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()
        proxy_mock.close()


def test_502_7897_down_no_reset_returns_chinese_json():
    relay_mod = load_relay_module()
    closed_port = get_unused_tcp_port()
    state = {"chat_calls": 0, "admin_calls": 0}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            state["admin_calls"] += 1
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            if self.path.startswith("/admin/"):
                state["admin_calls"] += 1
                self.send_response(200)
                self.end_headers()
                return
            state["chat_calls"] += 1
            body = b'{"error":{"type":"proxy_unavailable"}}'
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        proxy_port=closed_port,
        probe_timeout_sec=0.3,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b"{}",
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5.0)
        err = exc_info.value
        assert err.code == 502
        assert "application/json" in err.headers.get("Content-Type", "")
        data = json.loads(err.read().decode("utf-8"))
        assert data["error"]["type"] == "local_proxy_unreachable"
        assert "未连通" in data["error"]["message"]
        assert "Clash Verge" in data["error"]["message"]
        assert state["admin_calls"] == 0
        assert state["chat_calls"] == 1
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_non_meltdown_502_passthrough():
    relay_mod = load_relay_module()
    state = {"chat_calls": 0, "admin_calls": 0, "probed": 0}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            if self.path.startswith("/admin/"):
                state["admin_calls"] += 1
                self.send_response(200)
                self.end_headers()
                return
            state["chat_calls"] += 1
            body = b'{"error":{"type":"bad_gateway","message":"upstream hiccup"}}'
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
    )

    def probe_spy(*args):
        state["probed"] += 1
        return True

    coordinator = relay_mod.ResetCoordinator()
    handler_cls = relay_mod.make_relay_handler(config=cfg, reset_coordinator=coordinator, probe_fn=probe_spy)
    relay_srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=relay_srv.serve_forever, daemon=True).start()

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b"{}",
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5.0)
        assert exc_info.value.code == 502
        assert exc_info.value.read() == b'{"error":{"type":"bad_gateway","message":"upstream hiccup"}}'
        assert state == {"chat_calls": 1, "admin_calls": 0, "probed": 0}
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


@pytest.mark.parametrize("status_code,err_body", [
    (400, b'{"error":{"message":"invalid_request"}}'),
    (429, b'{"error":{"message":"rate_limit_exceeded"}}'),
])
def test_non_502_http_error_passthrough(status_code: int, err_body: bytes):
    relay_mod = load_relay_module()
    state = {"calls": 0, "probed": 0, "admin_calls": 0}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            if self.path.startswith("/admin/"):
                state["admin_calls"] += 1
                self.send_response(200)
                self.end_headers()
                return
            state["calls"] += 1
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
    )

    def probe_spy(*args):
        state["probed"] += 1
        return True

    handler_cls = relay_mod.make_relay_handler(config=cfg, probe_fn=probe_spy)
    relay_srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=relay_srv.serve_forever, daemon=True).start()

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b"{}",
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5.0)
        assert exc_info.value.code == status_code
        assert exc_info.value.read() == err_body
        assert state == {"calls": 1, "probed": 0, "admin_calls": 0}
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_concurrent_502_reset_debounce_3s():
    relay_mod = load_relay_module()
    proxy_mock = _TcpAliveFixture()
    lock = threading.Lock()
    state = {"resets": 0, "proxies_gets": 0, "attempts": 0}
    barrier = threading.Barrier(5)

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/admin/api/proxies":
                with lock:
                    state["proxies_gets"] += 1
                body = b'[{"id": 1, "enabled": true}]'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self):
            if self.path == "/admin/api/proxies/1/reset":
                time.sleep(0.05)
                with lock:
                    state["resets"] += 1
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return

            length = int(self.headers.get("Content-Length") or 0)
            req_id = self.rfile.read(length).decode("utf-8")
            with lock:
                state["attempts"] += 1
                is_first = self.headers.get("X-Retry-Seen")
            # Track per-request first vs retry by path query param
            if "?retry=0" in self.path and not self.server.seen_first.get(req_id):  # type: ignore[attr-defined]
                self.server.seen_first[req_id] = True  # type: ignore[attr-defined]
                barrier.wait(timeout=5.0)
                err_body = b'{"error":{"type":"proxy_unavailable"}}'
                self.send_response(502)
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)
            else:
                ok_body = f"ok:{req_id}".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(ok_body)))
                self.end_headers()
                self.wfile.write(ok_body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    upstream.seen_first = {}  # type: ignore[attr-defined]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        proxy_port=proxy_mock.port,
        reset_debounce_sec=3.0,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    def send_one(idx: int) -> bytes:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions?retry=0",
            data=f"req-{idx}".encode("utf-8"),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            assert resp.status == 200
            return resp.read()

    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(send_one, range(5)))
        assert sorted(results) == [f"ok:req-{i}".encode("utf-8") for i in range(5)]
        assert state["resets"] == 1
        assert state["proxies_gets"] == 1
        assert state["attempts"] == 10
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()
        proxy_mock.close()


def test_502_no_content_frame_retries_once_and_recovers():
    relay_mod = load_relay_module()
    state = {"chat_calls": 0, "admin_calls": 0}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            if self.path.startswith("/admin/"):
                state["admin_calls"] += 1
                self.send_response(200)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            req_body = self.rfile.read(length)
            assert req_body == b'{"msg":"long-task"}'
            state["chat_calls"] += 1
            if state["chat_calls"] == 1:
                body = b'{"error":{"message":"upstream returned no content frame (raw 272 bytes)"}}'
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b'{"recovered":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.01,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b'{"msg":"long-task"}',
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            assert resp.status == 200
            assert resp.read() == b'{"recovered":true}'
        assert state["chat_calls"] == 2
        assert state["admin_calls"] == 0
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_502_no_content_frame_second_failure_passthrough():
    relay_mod = load_relay_module()
    state = {"chat_calls": 0}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            state["chat_calls"] += 1
            body = json.dumps({"error": {"message": "upstream returned no content frame", "n": state["chat_calls"]}}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.01,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b"{}",
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5.0)
        assert exc_info.value.code == 502
        payload = json.loads(exc_info.value.read().decode("utf-8"))
        assert payload["error"]["n"] == 2
        assert state["chat_calls"] == 2
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_normalize_chat_request_body_compat_fields():
    relay_mod = load_relay_module()

    raw = json.dumps({
        "model": "gemini-4-neon",
        "messages": [
            {"role": "developer", "content": "Be concise."},
            {"role": "user", "content": "hi"},
        ],
        "max_completion_tokens": 2048,
        "stream": True,
    }).encode("utf-8")

    out = json.loads(relay_mod.normalize_chat_request_body("/v1/chat/completions", raw).decode("utf-8"))
    assert out["messages"][0]["role"] == "system"
    assert out["messages"][1]["role"] == "user"
    assert out["max_tokens"] == 2048
    assert out["max_completion_tokens"] == 2048
    assert out["stream"] is True

    # Non-chat paths and invalid JSON pass through unchanged
    assert relay_mod.normalize_chat_request_body("/mcp", raw) == raw
    assert relay_mod.normalize_chat_request_body("/v1/chat/completions", b"not-json") == b"not-json"


def test_enrich_models_response_body_adds_compat_metadata():
    relay_mod = load_relay_module()

    raw = json.dumps({
        "object": "list",
        "data": [
            {"id": "gemini-4-neon", "object": "model"},
            {"id": "gemini-4-hydrogen", "object": "model", "context_length": 128000},
            {"id": "gemini-image", "object": "model"},
            {"id": "veo-3", "object": "model"},
        ],
    }).encode("utf-8")

    enriched = json.loads(relay_mod.enrich_models_response_body("/v1/models", raw).decode("utf-8"))
    by_id = {m["id"]: m for m in enriched["data"]}
    assert by_id["gemini-4-neon"]["context_length"] == 1000000
    assert by_id["gemini-4-neon"]["supports_vision"] is True
    assert by_id["gemini-4-neon"]["input_modalities"] == ["text", "image"]
    # Preserve upstream-provided value without overwriting
    assert by_id["gemini-4-hydrogen"]["context_length"] == 128000
    assert by_id["gemini-4-hydrogen"]["supports_vision"] is True
    assert by_id["gemini-4-hydrogen"]["input_modalities"] == ["text", "image"]
    # Do not tag pure media models with chat context_length
    assert "context_length" not in by_id["gemini-image"]
    assert "context_length" not in by_id["veo-3"]


def test_502_proxyconnect_7897_down_returns_chinese_json():
    relay_mod = load_relay_module()
    closed_port = get_unused_tcp_port()

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = b'{"error":{"message":"proxyconnect tcp: dial tcp 127.0.0.1:7897: connectex"}}'
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        proxy_port=closed_port,
        probe_timeout_sec=0.3,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b'{"model":"gemini-4-neon","messages":[{"role":"user","content":"hi"}]}',
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5.0)
        assert exc_info.value.code == 502
        data = json.loads(exc_info.value.read().decode("utf-8"))
        assert data["error"]["type"] == "local_proxy_unreachable"
        assert "Clash Verge" in data["error"]["message"]
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_502_tls_handshake_timeout_retries_once_and_recovers():
    relay_mod = load_relay_module()
    state = {"calls": 0}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            state["calls"] += 1
            if state["calls"] == 1:
                body = b'{"error":{"message":"net/http: TLS handshake timeout"}}'
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.01,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=b'{"model":"gemini-4-neon","messages":[{"role":"developer","content":"sys"}]}',
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            assert resp.status == 200
            assert resp.read() == b'{"ok":true}'
        assert state["calls"] == 2
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_get_v1_models_end_to_end_enriches_metadata():
    relay_mod = load_relay_module()

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = json.dumps({
                "object": "list",
                "data": [{"id": "gemini-4-carbon", "object": "model"}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{relay_srv.server_port}/v1/models", timeout=5.0) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
        assert data["data"][0]["context_length"] == 1000000
        assert data["data"][0]["supports_vision"] is True
        assert data["data"][0]["input_modalities"] == ["text", "image"]
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_502_windows_tls_client_connectex_and_winsock_reset():
    relay_mod = load_relay_module()
    assert relay_mod.is_proxy_unavailable_error(
        502,
        'dial tcp 127.0.0.1:7897: connectex: 由于目标计算机积极拒绝，无法连接。'.encode("utf-8"),
    ) is True
    assert relay_mod.is_transient_502_error(
        502,
        'read tcp: wsarecv: 远程主机强迫关闭了一个现有的连接。'.encode("utf-8"),
    ) is True
    assert relay_mod.is_transient_502_error(
        502,
        b"wsasend: An existing connection was forcibly closed by the remote host.",
    ) is True


def test_chunked_request_body_and_invalid_content_length_and_accept_encoding_stripped():
    relay_mod = load_relay_module()
    captured = {"body": None, "accept_encoding": None}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            captured["body"] = self.rfile.read(length)
            captured["accept_encoding"] = self.headers.get("Accept-Encoding")
            ok = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ok)))
            self.end_headers()
            self.wfile.write(ok)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        # 1. Chunked POST with Accept-Encoding: gzip -> body forwarded intact, Accept-Encoding stripped
        payload = b'{"model":"gemini-4-neon","messages":[{"role":"developer","content":"hi"}]}'
        chunk = f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n0\r\n\r\n"
        raw_req = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"Accept-Encoding: gzip, deflate, br\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
            + chunk
        )
        with socket.create_connection(("127.0.0.1", relay_srv.server_port), timeout=5.0) as sock:
            sock.sendall(raw_req)
            resp = b""
            while True:
                part = sock.recv(4096)
                if not part:
                    break
                resp += part
        assert b"200 OK" in resp
        # urllib/http.client may send default "identity" (uncompressed) when Accept-Encoding is stripped
        assert captured["accept_encoding"] in (None, "identity")
        parsed = json.loads(captured["body"].decode("utf-8"))
        assert parsed["messages"][0]["role"] == "system"

        # 2. Invalid Content-Length returns 400 JSON
        bad_req = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: not-a-number\r\n"
            b"Connection: close\r\n\r\n"
        )
        with socket.create_connection(("127.0.0.1", relay_srv.server_port), timeout=5.0) as sock:
            sock.sendall(bad_req)
            resp2 = b""
            while True:
                part = sock.recv(4096)
                if not part:
                    break
                resp2 += part
        assert b"400 Bad Request" in resp2
        assert b"invalid_request_error" in resp2
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_reset_coordinator_records_timestamp_after_slow_io():
    relay_mod = load_relay_module()
    coord = relay_mod.ResetCoordinator()
    cfg = relay_mod.RelayConfig(
        upstream="http://127.0.0.1:18083",
        admin_token="tok",
        reset_debounce_sec=3.0,
    )
    clock = iter([10.0, 14.0, 15.0])  # start=10, finish=14 (4s slow I/O), next caller at t=15 (< 3s since 14!)

    class _FakeResp:
        def __init__(self, d: bytes) -> None:
            self._d = d
        def read(self) -> bytes:
            return self._d
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=5.0):
        if req.full_url.endswith("/admin/api/proxies"):
            return _FakeResp(b'[{"id": 1, "enabled": true}]')
        return _FakeResp(b"{}")

    r1 = coord.try_reset_proxies(cfg, http_open=fake_open, now_fn=lambda: next(clock))
    assert r1["attempted"] is True and r1["debounced"] is False
    r2 = coord.try_reset_proxies(cfg, http_open=fake_open, now_fn=lambda: next(clock))
    assert r2["attempted"] is False and r2["debounced"] is True


def test_pythonw_none_stderr_does_not_crash_request(monkeypatch):
    relay_mod = load_relay_module()

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = b'{"data":[]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)
    try:
        monkeypatch.setattr(relay_mod.sys, "stderr", None)
        with urllib.request.urlopen(f"http://127.0.0.1:{relay_srv.server_port}/v1/models", timeout=5.0) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"data": []}
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_normalize_backfills_tool_name_and_stringifies_tool_content():
    relay_mod = load_relay_module()
    raw = json.dumps({
        "model": "gemini-4-neon",
        "messages": [
            {"role": "user", "content": "read file"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_abc", "type": "function", "function": {"name": "read_file", "arguments": '{"Path":"a.txt"}'}}
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_abc",
                "content": [{"type": "text", "text": "line1"}, {"type": "text", "text": "line2"}],
            },
        ],
    }).encode("utf-8")
    out = json.loads(relay_mod.normalize_chat_request_body("/v1/chat/completions", raw).decode("utf-8"))
    tool_msg = out["messages"][2]
    assert tool_msg["name"] == "read_file"
    assert tool_msg["content"] == "line1\nline2"


def test_compact_tools_schema_trims_verbose_descriptions_preserves_contract():
    relay_mod = load_relay_module()
    long_desc = "Tool description paragraph. " * 60
    long_prop = "Parameter detail explanation. " * 30
    raw = json.dumps({
        "model": "gemini-4-neon",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{
            "type": "function",
            "function": {
                "name": "swarm",
                "description": long_desc,
                "parameters": {
                    "type": "object",
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "status", "kill"],
                            "description": long_prop,
                        }
                    },
                },
            },
        }],
    }).encode("utf-8")
    out = json.loads(relay_mod.normalize_chat_request_body("/v1/chat/completions", raw).decode("utf-8"))
    fn = out["tools"][0]["function"]
    assert fn["name"] == "swarm"
    assert len(fn["description"]) <= relay_mod.MAX_TOOL_DESC_CHARS
    assert fn["parameters"]["required"] == ["action"]
    assert fn["parameters"]["properties"]["action"]["enum"] == ["add", "status", "kill"]
    assert len(fn["parameters"]["properties"]["action"]["description"]) <= relay_mod.MAX_PROP_DESC_CHARS


def test_fit_messages_slims_old_tool_outputs_and_preserves_atomic_tool_batches():
    """History vs v2.1 P0-2 diff:
    - Legacy v1 baseline silently dropped older `role=='user'` turns under 3.8 MB cap and inserted
      a synthetic '已省略较早的' marker.
    - v2.1 P0-2 strictly forbids silently deleting any `role=='user'` message in off/shadow/apply modes.
      `normalize_chat_request_body` (budget_mode='off') keeps ALL user turns intact while still
      normalizing tool names, and `fit_messages_within_budget` only L3-folds eligible expired
      whitelisted read-only tool outputs without ever dropping user turns or breaking tool pairs.
    """
    relay_mod = load_relay_module()
    big_old_output = "OLD_LOG_LINE " * 4000  # ~52KB
    messages = [
        {"role": "system", "content": "SYSTEM_RULE_KEEP"},
        {"role": "user", "content": "turn 1 goal"},
        {"role": "assistant", "content": "turn 1 ack"},
        {"role": "user", "content": "turn 2 read"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"old.log"}'}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": big_old_output},
        {"role": "assistant", "content": "turn 2 done"},
        {"role": "user", "content": "turn 3 " + ("X" * 60000)},
        {"role": "assistant", "content": "turn 3 reply " + ("Y" * 60000)},
        {"role": "user", "content": "FINAL_MARKER_999"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"cur.log"}'}}],
        },
        {"role": "tool", "tool_call_id": "c2", "content": "LATEST_TOOL_SECRET_777"},
    ]
    raw = json.dumps({"model": "gemini-4-neon", "messages": messages}).encode("utf-8")
    # 1) Under off mode (`normalize_chat_request_body`), ALL user messages and system/tool pairs stay 100% intact
    out_off = json.loads(relay_mod.normalize_chat_request_body("/v1/chat/completions", raw, max_prompt_bytes=30000).decode("utf-8"))
    out_msgs = out_off["messages"]
    assert out_msgs[0]["role"] == "system" and out_msgs[0]["content"] == "SYSTEM_RULE_KEEP"
    orig_users = [m["content"] for m in messages if m["role"] == "user"]
    assert [m["content"] for m in out_msgs if m["role"] == "user"] == orig_users
    assert out_msgs[-2]["role"] == "assistant" and out_msgs[-2]["tool_calls"][0]["id"] == "c2"
    assert out_msgs[-1]["role"] == "tool" and out_msgs[-1]["name"] == "read_file"
    assert out_msgs[-1]["content"] == "LATEST_TOOL_SECRET_777"

    # 2) Direct hard-ceiling compaction (`fit_messages_within_budget`) folds eligible old read-only tool
    #    outputs while STILL preserving 100% of user turns, system, and latest atomic tool pair.
    payload_copy = json.loads(json.dumps({"model": "gemini-4-neon", "messages": out_msgs}))
    changed = relay_mod.fit_messages_within_budget(payload_copy, max_prompt_bytes=30000)
    assert changed is True
    assert [m["content"] for m in payload_copy["messages"] if m["role"] == "user"] == orig_users
    c1_msg = next(m for m in payload_copy["messages"] if m.get("tool_call_id") == "c1")
    assert len(c1_msg["content"]) < len(big_old_output)
    assert payload_copy["messages"][-1]["content"] == "LATEST_TOOL_SECRET_777"


def test_base64_image_does_not_trigger_false_context_trimming():
    relay_mod = load_relay_module()
    huge_b64 = "A" * 200000
    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "OLD_MSG_SHOULD_STAY"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "describe image"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{huge_b64}"}},
            ],
        },
    ]
    raw = json.dumps({"model": "gemini-4-neon", "messages": messages}).encode("utf-8")
    out = json.loads(relay_mod.normalize_chat_request_body("/v1/chat/completions", raw, max_prompt_bytes=10000).decode("utf-8"))
    assert len(out["messages"]) == 3
    assert out["messages"][1]["content"] == "OLD_MSG_SHOULD_STAY"


def test_cap_attachments_keeps_newest_nine_and_replaces_older_images():
    relay_mod = load_relay_module()
    messages = [{"role": "system", "content": "SYS"}]
    for i in range(14):
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": f"turn {i}"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,IMG_{i}"}},
            ],
        })
    raw = json.dumps({"model": "gemini-4-neon", "messages": messages}).encode("utf-8")
    out = json.loads(relay_mod.normalize_chat_request_body("/v1/chat/completions", raw).decode("utf-8"))
    kept_urls = []
    omitted_markers = 0
    for msg in out["messages"][1:]:
        for part in msg["content"]:
            if part.get("type") == "image_url":
                kept_urls.append(part["image_url"]["url"])
            elif "已省略较早的历史图片" in str(part.get("text", "")):
                omitted_markers += 1
    assert len(kept_urls) == 9
    assert kept_urls == [f"data:image/png;base64,IMG_{i}" for i in range(5, 14)]
    assert omitted_markers == 5


def test_sse_empty_content_frame_falls_back_to_nonstream_tool_calls_and_content():
    relay_mod = load_relay_module()
    seen_bodies: list[dict] = []

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            req_json = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_bodies.append(req_json)
            if req_json.get("stream") is True:
                sse = (
                    b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}\n\n'
                    b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"reasoning_content":"thinking..."},"finish_reason":null}]}\n\n'
                    b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame (raw 26507 bytes)"}}\n\n'
                    b'data: [DONE]\n\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(sse)
                self.wfile.flush()
                return

            # Non-stream fallback response
            if req_json.get("tools"):
                resp_obj = {
                    "id": "fb-tc-1",
                    "object": "chat.completion",
                    "created": 2,
                    "model": "gemini-4-neon",
                    "choices": [{
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "ask_question", "arguments": '{"q":"230?"}'},
                            }],
                        },
                    }],
                }
            else:
                resp_obj = {
                    "id": "fb-txt-1",
                    "object": "chat.completion",
                    "created": 2,
                    "model": "gemini-4-neon",
                    "choices": [{
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "RECOVERED_CONTENT_OK"},
                    }],
                }
            data = json.dumps(resp_obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.0,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        # 1. Tool-calls recovery
        req1 = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=json.dumps({
                "model": "gemini-4-neon",
                "stream": True,
                "messages": [{"role": "user", "content": "price 230"}],
                "tools": [{"type": "function", "function": {"name": "ask_question", "parameters": {"type": "object"}}}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req1, timeout=5.0) as resp:
            raw1 = resp.read().decode("utf-8")
        assert '"error"' not in raw1
        assert "ask_question" in raw1
        assert '"finish_reason":"tool_calls"' in raw1
        assert "data: [DONE]" in raw1
        assert seen_bodies[0]["stream"] is True and seen_bodies[1]["stream"] is False

        # 2. Plain content recovery (no duplicate role chunk)
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=json.dumps({
                "model": "gemini-4-neon",
                "stream": True,
                "messages": [{"role": "user", "content": "price 230"}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=5.0) as resp:
            raw2 = resp.read().decode("utf-8")
        assert '"error"' not in raw2
        assert "RECOVERED_CONTENT_OK" in raw2
        assert raw2.count('"role":"assistant"') == 1
        assert "data: [DONE]" in raw2
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_sse_fallback_preserves_original_error_when_nonstream_retry_also_fails():
    relay_mod = load_relay_module()

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            req_json = json.loads(self.rfile.read(length).decode("utf-8"))
            if req_json.get("stream") is True:
                sse = (
                    b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame (raw 26507 bytes)"}}\n\n'
                    b'data: [DONE]\n\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(sse)
                return
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"still failing"}}')

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.0,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=json.dumps({"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
        assert "no content frame (raw 26507 bytes)" in raw
        assert "data: [DONE]" in raw
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_sse_fallback_escalates_from_fence_nudge_to_plain_text_when_tools_keep_failing():
    """History vs v2.1 P0-1 diff:
    - Legacy v1 baseline issued 3 outbound attempts (SSE + fence_nudge + plain_text stripping `tools`).
    - v2.1 P0-1 caps total 8084 attempts strictly at <= 2 per rid, performs fallback strictly BEFORE
      committing response headers, and FORBIDS stripping `tools`/`tool_choice` to downgrade to plain text.
      When the single pre-commit `fence_nudge` retry fails with 502, the relay MUST stop at 2 attempts
      and return the original SSE error frame without fabricating success or dropping tools.
    """
    relay_mod = load_relay_module()
    attempts: list[dict] = []

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            req_json = json.loads(self.rfile.read(length).decode("utf-8"))
            attempts.append(req_json)
            if req_json.get("stream") is True:
                sse = (
                    b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}\n\n'
                    b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame (raw 29650 bytes)"}}\n\n'
                    b'data: [DONE]\n\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(sse)
                return
            # Single fallback (still has tools) fails with 502 -> must NOT escalate to a 3rd plain_text attempt
            err = b'{"error":{"message":"upstream returned no content frame (raw 22519 bytes)"}}'
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.0,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions",
            data=json.dumps({
                "model": "gemini-4-neon",
                "stream": True,
                "messages": [{"role": "user", "content": "很好 价格改成230 质保"}],
                "tools": [{"type": "function", "function": {"name": "ask_question", "parameters": {"type": "object"}}}],
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
        # v2.1 P0-1: strictly <= 2 attempts, tools never stripped, original SSE error preserved
        assert len(attempts) == 2
        assert attempts[0]["stream"] is True and bool(attempts[0].get("tools"))
        assert attempts[1]["stream"] is False and bool(attempts[1].get("tools"))
        assert "default_api" in attempts[1]["messages"][-1]["content"]
        assert "no content frame (raw 29650 bytes)" in raw
        assert "data: [DONE]" in raw
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_client_disconnect_propagates_to_upstream_within_2_seconds(tmp_path):
    """When downstream client disconnects while 8084 awaits silent 8083 headers, 8084 must abort upstream <2s."""
    import select as _select
    import socket as _socket

    relay_mod = load_relay_module()
    upstream_received = threading.Event()
    upstream_eof_at: list[float] = []

    class SilentHangingUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            upstream_received.set()
            deadline = time.monotonic() + 8.0
            sock = self.connection
            while time.monotonic() < deadline:
                try:
                    rlist, _, xlist = _select.select([sock], [], [sock], 0.1)
                    if xlist:
                        upstream_eof_at.append(time.monotonic())
                        return
                    if rlist:
                        peek = sock.recv(1, _socket.MSG_PEEK)
                        if len(peek) == 0:
                            upstream_eof_at.append(time.monotonic())
                            return
                except OSError:
                    upstream_eof_at.append(time.monotonic())
                    return

        def log_message(self, *args):
            pass

    obs_path = tmp_path / "observe-cancel.jsonl"
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), SilentHangingUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{upstream.server_port}",
        api_key="k",
        admin_token="t",
        upstream_timeout_sec=20.0,
        observability_log_path=obs_path,
    )
    relay_srv, _, _ = _start_relay_server(relay_mod, cfg)

    try:
        payload = json.dumps({
            "model": "gemini-4-neon",
            "stream": True,
            "messages": [{"role": "user", "content": "ping"}],
        }).encode("utf-8")
        client = _socket.create_connection(("127.0.0.1", relay_srv.server_port), timeout=5.0)
        req_raw = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(payload)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + payload
        )
        client.sendall(req_raw)
        assert upstream_received.wait(timeout=3.0), "upstream never received request"
        t_close = time.monotonic()
        client.close()

        wait_until = time.monotonic() + 2.5
        while not upstream_eof_at and time.monotonic() < wait_until:
            time.sleep(0.05)
        assert upstream_eof_at, "upstream did NOT observe client disconnect within 2.5s"
        lag = upstream_eof_at[0] - t_close
        assert lag < 2.0, f"cancel propagation took too long: {lag:.2f}s"

        rec = None
        for _ in range(30):
            if obs_path.exists() and obs_path.stat().st_size > 0:
                lines = [json.loads(x) for x in obs_path.read_text(encoding="utf-8").splitlines() if x.strip()]
                if lines:
                    rec = lines[-1]
                    break
            time.sleep(0.05)
        assert rec is not None
        assert rec["cancelled"] is True
        assert rec["status"] == 499
        assert rec["result_class"] == "cancelled"
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        upstream.shutdown()
        upstream.server_close()
