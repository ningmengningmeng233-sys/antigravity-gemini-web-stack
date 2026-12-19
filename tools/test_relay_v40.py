"""Comprehensive v4.0.0 WO-03 test suite for 8084 local-relay hardening.

Covers:
1. relay_stream.py mandatory SSE buffer fix (256KB+ passes intact; overflow returns 502 + incomplete_stream, never truncated 200).
2. Unified read-only tool classification (relay_guard delegates strictly to relay_budget.is_whitelisted_readonly_tool).
3. 32 MiB request body limit (HTTP 413) on both Content-Length and Transfer-Encoding: chunked (OpenAI & Anthropic).
4. X-Relay-Budget-Applied: 1 header, end-to-end X-Request-ID propagation, and configurable max_relay_attempts.
5. /_relay/health & /_relay/health?deep=1 active 8083 probe (200 reachable / 503 unreachable).
6. client_auth_token / WEBQUOTA_RELAY_TOKEN auth (401 constant-time), loopback zero-key compat,
   non-loopback 0.0.0.0 Fail-Closed startup & runtime, and missing Host header rejection (403).
7. Hygiene: zero third-party imports & zero hardcoded personal paths across all modified modules.
"""
from __future__ import annotations

import ast
import http.client
import importlib.util
import io
import json
import os
import re
import socket
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))


def _load_mod(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _raw_http_request(port: int, raw_bytes: bytes, timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(raw_bytes)
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1", errors="replace").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


def _start_relay_server(rl_mod, config, *, http_open=None, relay_state=None):
    handler_cls = rl_mod.make_relay_handler(
        config=config,
        probe_fn=lambda _h, _p, _t=1.0: True,
        http_open=http_open or rl_mod.loopback_urlopen,
        relay_state=relay_state,
    )
    server = rl_mod.RelayHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, t


class _ChunkedMockResponse:
    """Minimal upstream HTTP response fixture returning scripted chunks."""

    def __init__(self, chunks: list[bytes], *, status: int = 200, content_type: str = "text/event-stream", raise_after: int | None = None):
        self.status = status
        self.code = status
        self.headers = http.client.HTTPMessage()
        self.headers.add_header("Content-Type", content_type)
        self._chunks = list(chunks)
        self._idx = 0
        self._raise_after = raise_after
        self.closed = False

    def read1(self, _n: int = 4096) -> bytes:
        if self._raise_after is not None and self._idx >= self._raise_after:
            raise OSError("simulated upstream socket drop")
        if self._idx >= len(self._chunks):
            return b""
        ch = self._chunks[self._idx]
        self._idx += 1
        return ch

    read = read1

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# =============================================================================
# 1. Mandatory SSE sync buffer fix (no 256KB silent truncation)
# =============================================================================

def test_v40_mandatory_sse_sync_large_stream_over_256kb_succeeds_and_overflow_returns_502(tmp_path: Path):
    rl = _load_mod("local-relay.py", "relay_v40_trunc_test")
    obs_log = tmp_path / "obs.jsonl"

    # Build a valid SSE stream > 300 KB (reasoning chunks + valid tool call + [DONE])
    big_reasoning = "R" * 4096
    valid_large_chunks: list[bytes] = []
    for _ in range(80):  # ~330 KB > 256 KB
        ev = json.dumps({"choices": [{"index": 0, "delta": {"reasoning_content": big_reasoning}}]}).encode("utf-8")
        valid_large_chunks.append(b"data: " + ev + b"\n\n")
    tc_ev = json.dumps({
        "choices": [{
            "index": 0,
            "delta": {
                "tool_calls": [{
                    "index": 0,
                    "id": "call_big_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
                }]
            },
            "finish_reason": "tool_calls",
        }]
    }).encode("utf-8")
    valid_large_chunks.append(b"data: " + tc_ev + b"\n\n")
    valid_large_chunks.append(b"data: [DONE]\n\n")

    # Force reader pool unavailable so Relay takes stream_mandatory_sse_sync directly!
    state_ok = rl.RelayState()
    cfg_ok = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        proxy_enabled=False,
        observability_log_path=obs_log,
        guard_mode="observe",
        guard_max_readers=1,
    )
    pool_ok = state_ok.get_reader_pool(cfg_ok)
    assert pool_ok is not None and pool_ok.try_acquire()  # Exhaust semaphore -> forces sync fallback

    srv_ok, _ = _start_relay_server(
        rl,
        cfg_ok,
        http_open=lambda req, timeout=None: _ChunkedMockResponse(valid_large_chunks),
        relay_state=state_ok,
    )
    try:
        req_body = json.dumps({
            "model": "gemini-4-neon",
            "stream": True,
            "tool_choice": "required",
            "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
            "messages": [{"role": "user", "content": "read a.txt"}],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv_ok.server_port}/v1/chat/completions",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=10.0) as resp:
            assert resp.status == 200
            raw_out = resp.read()
        assert len(raw_out) > 300_000
        assert b"call_big_1" in raw_out
        assert b"[DONE]" in raw_out
    finally:
        pool_ok.release()
        srv_ok.shutdown()
        srv_ok.server_close()

    # Now verify buffer overflow (> mandatory_sse_max_buffer_bytes): MUST return 502 + incomplete_stream, NEVER truncated 200
    obs_overflow = tmp_path / "obs_overflow.jsonl"
    state_ov = rl.RelayState()
    cfg_ov = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        proxy_enabled=False,
        observability_log_path=obs_overflow,
        guard_mode="observe",
        guard_max_readers=1,
        mandatory_sse_max_buffer_bytes=32 * 1024,  # explicit 32 KiB cap
    )
    pool_ov = state_ov.get_reader_pool(cfg_ov)
    assert pool_ov is not None and pool_ov.try_acquire()

    mock_ov_resp = _ChunkedMockResponse(valid_large_chunks)
    srv_ov, _ = _start_relay_server(
        rl,
        cfg_ov,
        http_open=lambda req, timeout=None: mock_ov_resp,
        relay_state=state_ov,
    )
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv_ov.server_port}/v1/chat/completions",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with pytest.raises(urllib.error.HTTPError) as exc:
            opener.open(req, timeout=10.0)
        assert exc.value.code == 502
        err_json = json.loads(exc.value.read().decode("utf-8"))
        assert err_json["error"]["code"] == "stream_buffer_overflow"
        assert mock_ov_resp.closed is True
    finally:
        pool_ov.release()
        srv_ov.shutdown()
        srv_ov.server_close()

    recs = _read_jsonl(obs_overflow)
    assert recs and recs[-1]["status"] == 502
    assert recs[-1]["result_class"] == "incomplete_stream"
    assert recs[-1]["stop_reason"] == "stream_buffer_overflow"

    # Also verify upstream read error before headers committed returns 502 + incomplete_stream (never 200)
    obs_rerr = tmp_path / "obs_rerr.jsonl"
    state_re = rl.RelayState()
    cfg_re = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        proxy_enabled=False,
        observability_log_path=obs_rerr,
        guard_mode="observe",
        guard_max_readers=1,
    )
    pool_re = state_re.get_reader_pool(cfg_re)
    assert pool_re is not None and pool_re.try_acquire()
    srv_re, _ = _start_relay_server(
        rl,
        cfg_re,
        http_open=lambda req, timeout=None: _ChunkedMockResponse(valid_large_chunks[:3], raise_after=1),
        relay_state=state_re,
    )
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv_re.server_port}/v1/chat/completions",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with pytest.raises(urllib.error.HTTPError) as exc:
            opener.open(req, timeout=10.0)
        assert exc.value.code == 502
        err_json = json.loads(exc.value.read().decode("utf-8"))
        assert err_json["error"]["code"] == "upstream_read_error"
    finally:
        pool_re.release()
        srv_re.shutdown()
        srv_re.server_close()

    recs_re = _read_jsonl(obs_rerr)
    assert recs_re and recs_re[-1]["result_class"] == "incomplete_stream"
    assert recs_re[-1]["stop_reason"] == "upstream_read_error"


# =============================================================================
# 2. Unified read-only tool classification (relay_guard == relay_budget)
# =============================================================================

def test_v40_unified_readonly_tool_classification_matches_relay_budget():
    rb = _load_mod("relay_budget.py", "relay_budget")
    rg = _load_mod("relay_guard.py", "relay_guard_v40_test")

    # Heuristic token tables must be removed (frozen guard)
    assert not hasattr(rg, "_WRITE_OR_EFFECT_TOKENS")
    assert not hasattr(rg, "_READ_ONLY_TOKENS")
    assert not hasattr(rg, "_WRITE_DESC_RE")

    specs = [
        ({"type": "function", "function": {"name": "read_file"}}, True),
        ({"type": "function", "function": {"name": "list_dir"}}, True),
        ({"type": "function", "function": {"name": "grep_search"}}, True),
        ({"type": "function", "function": {"name": "read_fixture"}}, True),
        ({"type": "function", "function": {"name": "write_file"}}, False),
        ({"type": "function", "function": {"name": "writeFile"}}, False),
        ({"type": "function", "function": {"name": "edit_file"}}, False),
        # Previously diverged between guard keyword-guessing vs budget whitelist:
        ({"type": "function", "function": {"name": "custom_get_secret", "description": "Get secret (read-only)"}}, False),
        ({"type": "function", "function": {"name": "query_unverified", "description": "只读查询"}}, False),
        ({"type": "function", "function": {"name": "custom_operation"}}, False),
        # Explicit safe annotations:
        ({"type": "function", "function": {"name": "custom_lookup"}, "annotations": {"readOnlyHint": True}}, True),
        ({"type": "function", "function": {"name": "custom_lookup"}, "read_only": True}, True),
        # Explicit deny annotations override whitelist:
        ({"type": "function", "function": {"name": "read_file"}, "annotations": {"destructiveHint": True}}, False),
        ({"type": "function", "function": {"name": "read_file"}, "annotations": {"readOnlyHint": False}}, False),
        ({"type": "function", "function": {"name": "read_file"}, "read_only": False}, False),
        # Risky name overrides readOnlyHint=True:
        ({"type": "function", "function": {"name": "delete_records"}, "annotations": {"readOnlyHint": True}}, False),
        ({"type": "function", "function": {"name": "exec_query"}, "read_only": True}, False),
    ]
    for spec, expected in specs:
        name = spec["function"]["name"]
        b_res = rb.is_whitelisted_readonly_tool(name, {name: spec})
        g_res = rg.is_tool_spec_read_only(spec)
        assert b_res is expected, f"budget mismatch for {name}"
        assert g_res is b_res, f"guard/budget divergence for {name}: guard={g_res} budget={b_res}"


# =============================================================================
# 3. 32 MiB Request Body Limit (Content-Length & chunked -> HTTP 413)
# =============================================================================

def test_v40_request_body_size_limit_413_content_length_and_chunked(tmp_path: Path):
    rl = _load_mod("local-relay.py", "relay_v40_413_test")
    rc = _load_mod("runtime_config.py", "runtime_config_v40_413_test")
    assert rl.RelayConfig().max_request_body_bytes == 32 * 1024 * 1024
    assert rc.RelaySettings().max_request_body_bytes == 32 * 1024 * 1024

    upstream_calls: list[str] = []
    obs_log = tmp_path / "obs_413.jsonl"
    cfg = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        proxy_enabled=False,
        observability_log_path=obs_log,
        max_request_body_bytes=1024,
    )

    def _fake_open(req, timeout=None):
        upstream_calls.append(req.full_url)
        body = json.dumps({
            "id": "cmpl_ok",
            "object": "chat.completion",
            "model": "gemini-4-neon",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode("utf-8")
        return _ChunkedMockResponse([body], status=200, content_type="application/json")

    srv, _ = _start_relay_server(rl, cfg, http_open=_fake_open)
    try:
        # A) Content-Length > limit on /v1/chat/completions -> 413 without touching upstream
        big_payload = json.dumps({"model": "gemini-4-neon", "messages": [{"role": "user", "content": "A" * 1500}]}).encode("utf-8")
        raw_cl = (
            f"POST /v1/chat/completions HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.server_port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(big_payload)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + big_payload
        code, hdrs, body = _raw_http_request(srv.server_port, raw_cl)
        assert code == 413
        assert hdrs.get("x-request-id")
        assert json.loads(body.decode("utf-8"))["error"]["type"] == "payload_too_large"
        assert upstream_calls == []

        # B) Transfer-Encoding: chunked cumulative > limit -> 413 without touching upstream
        c1 = b"x" * 600
        c2 = b"y" * 600
        chunked_body = (
            f"{len(c1):x}\r\n".encode("ascii") + c1 + b"\r\n"
            + f"{len(c2):x}\r\n".encode("ascii") + c2 + b"\r\n"
            + b"0\r\n\r\n"
        )
        raw_ch = (
            f"POST /v1/chat/completions HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.server_port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + chunked_body
        code_ch, _, body_ch = _raw_http_request(srv.server_port, raw_ch)
        assert code_ch == 413
        assert json.loads(body_ch.decode("utf-8"))["error"]["code"] == "payload_too_large"
        assert upstream_calls == []

        # C) Content-Length > limit on Anthropic /v1/messages -> 413 Anthropic envelope
        raw_anth = (
            f"POST /v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.server_port}\r\n"
            f"Content-Type: application/json\r\n"
            f"x-api-key: gw-key\r\n"
            f"Content-Length: {len(big_payload)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + big_payload
        code_a, _, body_a = _raw_http_request(srv.server_port, raw_anth)
        assert code_a == 413
        env_a = json.loads(body_a.decode("utf-8"))
        assert env_a["type"] == "error" and env_a["error"]["type"] == "request_too_large"
        assert upstream_calls == []

        # D) Valid small chunked request <= limit -> 200
        small_json = json.dumps({"model": "gemini-4-neon", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        small_chunked = f"{len(small_json):x}\r\n".encode("ascii") + small_json + b"\r\n0\r\n\r\n"
        raw_ok = (
            f"POST /v1/chat/completions HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.server_port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + small_chunked
        code_ok, _, _ = _raw_http_request(srv.server_port, raw_ok)
        assert code_ok == 200
        assert len(upstream_calls) == 1
    finally:
        srv.shutdown()
        srv.server_close()

    recs = _read_jsonl(obs_log)
    rc_413 = [r for r in recs if r["status"] == 413]
    assert len(rc_413) == 3
    assert all(r["result_class"] == "payload_too_large" for r in rc_413)


# =============================================================================
# 4. X-Request-ID propagation, X-Relay-Budget-Applied: 1, max_relay_attempts=1
# =============================================================================

def test_v40_request_id_budget_applied_header_and_retry_cap(tmp_path: Path):
    rl = _load_mod("local-relay.py", "relay_v40_trace_test")
    obs_log = tmp_path / "obs_trace.jsonl"
    seen_headers: list[dict[str, str]] = []

    def _fake_open(req, timeout=None):
        hdr_map = {k.lower(): v for k, v in req.header_items()}
        seen_headers.append(hdr_map)
        if req.full_url.endswith("/v1/models"):
            return _ChunkedMockResponse([b'{"object":"list","data":[]}'], status=200, content_type="application/json")
        return _ChunkedMockResponse(
            [
                b'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"hi"}}]}\n\n',
                b"data: [DONE]\n\n",
            ],
            status=200,
            content_type="text/event-stream",
        )

    cfg = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        proxy_enabled=False,
        observability_log_path=obs_log,
    )
    srv, _ = _start_relay_server(rl, cfg, http_open=_fake_open)
    try:
        # 1) Valid client X-Request-ID reused end-to-end + X-Relay-Budget-Applied: 1 enforced (even if spoofed to 0)
        body = json.dumps({"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        raw = (
            f"POST /v1/chat/completions HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.server_port}\r\n"
            f"Content-Type: application/json\r\n"
            f"X-Request-ID: trace_v40.abc-123\r\n"
            f"X-Relay-Budget-Applied: 0\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + body
        code, resp_hdrs, _ = _raw_http_request(srv.server_port, raw)
        assert code == 200
        assert resp_hdrs.get("x-request-id") == "trace_v40.abc-123"
        assert seen_headers[-1].get("x-request-id") == "trace_v40.abc-123"
        assert seen_headers[-1].get("x-relay-budget-applied") == "1"

        # 2) Unsafe client X-Request-ID replaced with safe 32-hex ID across upstream, client header, and observe log
        raw_bad_id = (
            f"GET /v1/models HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.server_port}\r\n"
            f"X-Request-ID: ../bad id with spaces\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        code2, resp_hdrs2, _ = _raw_http_request(srv.server_port, raw_bad_id)
        assert code2 == 200
        gen_rid = resp_hdrs2.get("x-request-id", "")
        assert re.match(r"^[0-9a-f]{32}$", gen_rid)
        assert seen_headers[-1].get("x-request-id") == gen_rid
        assert "x-relay-budget-applied" not in seen_headers[-1]

        # 3) Anthropic /v1/messages also forwards X-Request-ID + X-Relay-Budget-Applied: 1 and returns X-Request-ID
        anth_body = json.dumps({
            "model": "claude-sonnet-4-5",
            "max_tokens": 64,
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        }).encode("utf-8")
        raw_anth = (
            f"POST /v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.server_port}\r\n"
            f"Content-Type: application/json\r\n"
            f"x-api-key: gw-key\r\n"
            f"X-Request-ID: anth-trace-99\r\n"
            f"Content-Length: {len(anth_body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + anth_body
        code3, resp_hdrs3, _ = _raw_http_request(srv.server_port, raw_anth)
        assert code3 == 200
        assert resp_hdrs3.get("x-request-id") == "anth-trace-99"
        assert seen_headers[-1].get("x-request-id") == "anth-trace-99"
        assert seen_headers[-1].get("x-relay-budget-applied") == "1"
    finally:
        srv.shutdown()
        srv.server_close()

    recs = _read_jsonl(obs_log)
    rids = [r["rid"] for r in recs]
    assert "trace_v40.abc-123" in rids
    assert gen_rid in rids
    assert "anth-trace-99" in rids

    # 4) max_relay_attempts=1 suppresses outer 502 retry
    attempts = {"n": 0}

    def _fail_502(req, timeout=None):
        attempts["n"] += 1
        raise urllib.error.HTTPError(
            req.full_url, 502, "Bad Gateway", http.client.HTTPMessage(), io.BytesIO(b"no content frame")
        )

    cfg_no_retry = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        proxy_enabled=False,
        max_relay_attempts=1,
        transient_retry_delay_sec=0.0,
    )
    srv_nr, _ = _start_relay_server(rl, cfg_no_retry, http_open=_fail_502)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv_nr.server_port}/v1/chat/completions",
            data=b'{"model":"gemini-4-neon","messages":[{"role":"user","content":"hi"}]}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with pytest.raises(urllib.error.HTTPError) as exc:
            opener.open(req, timeout=5.0)
        assert exc.value.code == 502
        assert attempts["n"] == 1
    finally:
        srv_nr.shutdown()
        srv_nr.server_close()


# =============================================================================
# 5. /_relay/health & /_relay/health?deep=1 active 8083 probe
# =============================================================================

def test_v40_health_deep_probe_200_and_503():
    rl = _load_mod("local-relay.py", "relay_v40_health_test")
    gw_alive = {"ok": True}
    probe_calls: list[dict[str, str]] = []

    def _mock_gateway(req, timeout=None):
        probe_calls.append({k.lower(): v for k, v in req.header_items()})
        if not gw_alive["ok"]:
            raise OSError("connection refused")
        return _ChunkedMockResponse([b'{"object":"list","data":[]}'], status=200, content_type="application/json")

    cfg = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-secret-key",
        client_auth_token="relay-client-secret",
        proxy_enabled=False,
        health_deep_timeout_sec=1.5,
    )
    srv, _ = _start_relay_server(rl, cfg, http_open=_mock_gateway)
    try:
        # 1) Fast default health: 200 without probing upstream, includes gateway_ok, no auth required, no secret leaked
        c0, h0, b0 = _raw_http_request(
            srv.server_port,
            f"GET /_relay/health HTTP/1.1\r\nHost: 127.0.0.1:{srv.server_port}\r\nConnection: close\r\n\r\n".encode("ascii"),
        )
        assert c0 == 200
        assert h0.get("x-request-id")
        j0 = json.loads(b0.decode("utf-8"))
        assert j0["ok"] is True
        assert j0["deep"] is False
        assert "gateway_ok" in j0
        assert j0["auth_required"] is True
        assert "relay-client-secret" not in b0.decode("utf-8")
        assert "gw-secret-key" not in b0.decode("utf-8")
        assert len(probe_calls) == 0

        # 2) ?deep=1 with reachable 8083 -> 200, gateway_ok=True
        c1, h1, b1 = _raw_http_request(
            srv.server_port,
            f"GET /_relay/health?deep=1 HTTP/1.1\r\nHost: 127.0.0.1:{srv.server_port}\r\nX-Request-ID: health-probe-1\r\nConnection: close\r\n\r\n".encode("ascii"),
        )
        assert c1 == 200
        assert h1.get("x-request-id") == "health-probe-1"
        j1 = json.loads(b1.decode("utf-8"))
        assert j1["ok"] is True and j1["deep"] is True and j1["gateway_ok"] is True and j1["gateway_status"] == 200
        assert len(probe_calls) == 1
        assert probe_calls[0].get("authorization") == "Bearer gw-secret-key"
        assert probe_calls[0].get("x-request-id") == "health-probe-1"

        # 3) ?deep=1 with unreachable 8083 -> 503, ok=False, gateway_ok=False
        gw_alive["ok"] = False
        c2, _, b2 = _raw_http_request(
            srv.server_port,
            f"GET /_relay/health?deep=1 HTTP/1.1\r\nHost: 127.0.0.1:{srv.server_port}\r\nConnection: close\r\n\r\n".encode("ascii"),
        )
        assert c2 == 503
        j2 = json.loads(b2.decode("utf-8"))
        assert j2["ok"] is False and j2["deep"] is True and j2["gateway_ok"] is False
        assert j2["gateway_error"] == "OSError"
    finally:
        srv.shutdown()
        srv.server_close()


# =============================================================================
# 6. Non-loopback mandatory auth (401), Fail-Closed, loopback zero-key, Host fix
# =============================================================================

def test_v40_client_auth_non_loopback_fail_closed_and_missing_host_header(tmp_path: Path):
    rl = _load_mod("local-relay.py", "relay_v40_auth_test")
    rc = _load_mod("runtime_config.py", "runtime_config_v40_auth_test")

    # 1) Missing / empty Host header is ALWAYS rejected (403 blocked_host)
    assert rl._is_allowed_host_header(None) is False
    assert rl._is_allowed_host_header("") is False
    assert rl._is_allowed_host_header("   ") is False
    assert rl._is_allowed_host_header(None, allow_non_loopback=True) is False
    assert rl._is_allowed_host_header("127.0.0.1:8084") is True
    assert rl._is_allowed_host_header("evil.example:8084") is False
    assert rl._is_allowed_host_header("gemini-stack:8084", allow_non_loopback=True) is True

    # 2) Startup Fail-Closed validation
    rl.validate_listen_security("127.0.0.1", "")  # Loopback without token -> OK (Antigravity Lab compat)
    rl.validate_listen_security("::1", "")  # IPv6 loopback -> OK
    rl.validate_listen_security("0.0.0.0", "secret-tok")  # Non-loopback WITH token -> OK
    rl.validate_listen_security("0.0.0.0", "", allow_unauthenticated_lan=True)  # Explicit opt-in -> OK
    rl.validate_listen_security("0.0.0.0", "", env={"WEBQUOTA_ALLOW_UNAUTHENTICATED_LAN": "1"})  # Env opt-in -> OK
    with pytest.raises(RuntimeError):
        rl.validate_listen_security("0.0.0.0", "", env={})
    with pytest.raises(RuntimeError):
        rl.validate_listen_security("::", "", env={})

    # Also verify runtime_config parses WEBQUOTA_RELAY_TOKEN and never leaks raw token in to_public_dict()
    sc = rc.load_stack_config(
        root=tmp_path,
        probe_proxy=False,
        env={"WEBQUOTA_RELAY_TOKEN": "super-secret-relay-tok", "WEBQUOTA_RELAY_MAX_ATTEMPTS": "1"},
    )
    assert sc.relay.client_auth_token == "super-secret-relay-tok"
    assert sc.relay.max_relay_attempts == 1
    d = sc.to_public_dict()
    assert d["relay"]["client_auth_configured"] is True
    assert "super-secret-relay-tok" not in json.dumps(d)

    # 2b) Loopback 127.0.0.1 without token preserves zero-key direct access (Antigravity Lab compat)
    def _ok_upstream(req, timeout=None):
        if req.full_url.endswith("/v1/models"):
            return _ChunkedMockResponse([b'{"object":"list","data":[]}'], status=200, content_type="application/json")
        body = json.dumps({
            "id": "cmpl_1",
            "object": "chat.completion",
            "model": "gemini-4-neon",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode("utf-8")
        return _ChunkedMockResponse([body], status=200, content_type="application/json")

    cfg_loop = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        listen_host="127.0.0.1",
        client_auth_token="",
        proxy_enabled=False,
    )
    srv_loop, _ = _start_relay_server(rl, cfg_loop, http_open=_ok_upstream)
    try:
        c_loop, _, _ = _raw_http_request(
            srv_loop.server_port,
            f"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1:{srv_loop.server_port}\r\nConnection: close\r\n\r\n".encode("ascii"),
        )
        assert c_loop == 200
    finally:
        srv_loop.shutdown()
        srv_loop.server_close()

    # 3) Live server with client_auth_token on non-loopback listen_host="0.0.0.0"

    cfg_auth = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        listen_host="0.0.0.0",
        client_auth_token="tok-v40-secret",
        proxy_enabled=False,
    )
    srv, _ = _start_relay_server(rl, cfg_auth, http_open=_ok_upstream)
    try:
        # Missing Host header -> 403 blocked_host
        c_nohost, _, b_nohost = _raw_http_request(
            srv.server_port,
            b"GET /v1/models HTTP/1.1\r\nAuthorization: Bearer tok-v40-secret\r\nConnection: close\r\n\r\n",
        )
        assert c_nohost == 403
        assert json.loads(b_nohost.decode("utf-8"))["error"]["code"] == "blocked_host"

        # Missing auth -> 401
        c_unauth, _, _ = _raw_http_request(
            srv.server_port,
            b"GET /v1/models HTTP/1.1\r\nHost: gemini-stack:8084\r\nConnection: close\r\n\r\n",
        )
        assert c_unauth == 401

        # Wrong token -> 401
        c_wrong, _, _ = _raw_http_request(
            srv.server_port,
            b"GET /v1/models HTTP/1.1\r\nHost: gemini-stack:8084\r\nAuthorization: Bearer wrong\r\nConnection: close\r\n\r\n",
        )
        assert c_wrong == 401

        # Valid Authorization: Bearer -> 200 (even with non-loopback Docker Host header!)
        c_bearer, _, _ = _raw_http_request(
            srv.server_port,
            b"GET /v1/models HTTP/1.1\r\nHost: gemini-stack:8084\r\nAuthorization: Bearer tok-v40-secret\r\nConnection: close\r\n\r\n",
        )
        assert c_bearer == 200

        # Valid x-api-key on /v1/messages -> 200 (even though client_auth_token != config.api_key!)
        anth_payload = json.dumps({
            "model": "claude-sonnet-4-5",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode("utf-8")
        c_xapi, _, _ = _raw_http_request(
            srv.server_port,
            (
                f"POST /v1/messages HTTP/1.1\r\nHost: gemini-stack:8084\r\n"
                f"Content-Type: application/json\r\nx-api-key: tok-v40-secret\r\n"
                f"Content-Length: {len(anth_payload)}\r\nConnection: close\r\n\r\n"
            ).encode("ascii") + anth_payload,
        )
        assert c_xapi == 200

        # Valid x-goog-api-key on /v1beta/models -> 200
        c_goog, _, _ = _raw_http_request(
            srv.server_port,
            b"GET /v1beta/models HTTP/1.1\r\nHost: gemini-stack:8084\r\nx-goog-api-key: tok-v40-secret\r\nConnection: close\r\n\r\n",
        )
        assert c_goog == 200

        # /_relay/health exempt from auth -> 200
        c_health, _, _ = _raw_http_request(
            srv.server_port,
            b"GET /_relay/health HTTP/1.1\r\nHost: gemini-stack:8084\r\nConnection: close\r\n\r\n",
        )
        assert c_health == 200
    finally:
        srv.shutdown()
        srv.server_close()

    # 4) Runtime Fail-Closed: non-loopback 0.0.0.0 with NO token & allow_unauthenticated_lan=False -> 401
    cfg_fc = rl.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="gw-key",
        listen_host="0.0.0.0",
        client_auth_token="",
        allow_unauthenticated_lan=False,
        proxy_enabled=False,
    )
    srv_fc, _ = _start_relay_server(rl, cfg_fc, http_open=_ok_upstream)
    try:
        c_fc, _, _ = _raw_http_request(
            srv_fc.server_port,
            b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
        )
        assert c_fc == 401
    finally:
        srv_fc.shutdown()
        srv_fc.server_close()

    # 5) Main() Fail-Closed: container bind 0.0.0.0 without token exits with code 2
    (tmp_path / "api-key.txt").write_text("dummy-gw-key\n", encoding="utf-8")
    old_env = {k: os.environ.get(k) for k in ("WEBQUOTA_ALLOW_CONTAINER_BIND", "WEBQUOTA_RELAY_TOKEN", "WEBQUOTA_ALLOW_UNAUTHENTICATED_LAN")}
    try:
        os.environ["WEBQUOTA_ALLOW_CONTAINER_BIND"] = "1"
        os.environ.pop("WEBQUOTA_RELAY_TOKEN", None)
        os.environ.pop("WEBQUOTA_ALLOW_UNAUTHENTICATED_LAN", None)
        with pytest.raises(SystemExit) as se:
            rl.main(["--root", str(tmp_path), "--host", "0.0.0.0", "--port", "0"])
        assert se.value.code == 2
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# =============================================================================
# 7. Hygiene: zero third-party imports & zero hardcoded user paths
# =============================================================================

def test_v40_zero_third_party_imports_and_no_personal_paths():
    stdlib = set(getattr(sys, "stdlib_module_names", set())) | {
        "__future__",
        "runtime_config",
        "relay_observability",
        "relay_preprocess",
        "relay_transport",
        "relay_fallback",
        "relay_stream",
    }
    cur_user = (os.environ.get("USERNAME") or os.environ.get("USER") or "").strip().lower()
    for name in (
        "local-relay.py",
        "relay_stream.py",
        "relay_guard.py",
        "relay_transport.py",
        "relay_observability.py",
        "relay_anthropic_handler.py",
        "runtime_config.py",
    ):
        src = (TOOLS_DIR / name).read_text(encoding="utf-8")
        low = src.lower()
        if len(cur_user) >= 3:
            assert cur_user not in low, f"Hardcoded username in {name}"
        assert not re.search(r"[a-z]:[/\\]users[/\\]", low), f"Hardcoded user path in {name}"
        assert not re.search(r"[a-z]:[/\\]ai[/\\]tools", low), f"Hardcoded tools path in {name}"
        tree = ast.parse(src)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mods.add(a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        third = sorted(m for m in mods if m not in stdlib)
        assert third == [], f"Unexpected third-party imports in {name}: {third}"
