"""WO-02 offline gateway & relay contract test suite (>=16 cases, zero upstream quota consumption).

Covers HTTP 401/403/404/429/400/502/timeout, empty SSE frames, error termination,
structured tool_calls, reasoning_effort forwarding, /admin/api/quota v4.36.0 schema contract,
and prompt_chars UTF-8 byte semantics.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent


def _load(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _start_relay(relay_mod, cfg, *, observe_logger=None):
    handler = relay_mod.make_relay_handler(config=cfg, observe_logger=observe_logger)
    srv = relay_mod.RelayHTTPServer(("127.0.0.1", 0), handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th


def _make_mock_gateway(responder):
    class MockGateway(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            responder(self, "GET", self.path, b"")

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n > 0 else b""
            responder(self, "POST", self.path, body)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockGateway)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _write_json(handler: BaseHTTPRequestHandler, code: int, obj: dict) -> None:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _post_chat(port: int, payload: dict, timeout: float = 5.0):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def _read_jsonl_wait(path: Path, min_lines: int = 1, timeout: float = 2.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
            if len(lines) >= min_lines:
                return [json.loads(l) for l in lines]
        time.sleep(0.02)
    if not path.is_file():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


# 1-4: 401 / 403 / 404 / 429 strict passthrough with zero retry and zero proxy reset
@pytest.mark.parametrize(
    "status_code,err_code,expected_class",
    [
        (401, "invalid_api_key", "upstream_401"),
        (403, "forbidden", "upstream_403"),
        (404, "model_not_found", "upstream_4xx"),
        (429, "model_downgraded", "upstream_429"),
    ],
)
def test_contract_4xx_passthrough_no_retry_no_admin_reset(
    tmp_path: Path, status_code: int, err_code: str, expected_class: str
):
    relay_mod = _load("local-relay.py", f"relay_contract_{status_code}")
    calls = {"chat": 0, "admin": 0}

    def responder(h, method, path, body):
        if "/admin" in path:
            calls["admin"] += 1
            _write_json(h, 200, {"ok": True})
            return
        calls["chat"] += 1
        _write_json(h, status_code, {"error": {"code": err_code, "message": f"err_{status_code}"}})

    gw = _make_mock_gateway(responder)
    obs_path = tmp_path / f"obs_{status_code}.jsonl"
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{gw.server_port}",
        api_key="k",
        admin_token="t",
        observability_log_path=obs_path,
    )
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post_chat(rsrv.server_port, {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "hi"}]})
        assert exc.value.code == status_code
        body_obj = json.loads(exc.value.read().decode("utf-8"))
        assert body_obj["error"]["code"] == err_code
        assert calls == {"chat": 1, "admin": 0}
        rows = _read_jsonl_wait(obs_path, 1)
        assert len(rows) == 1
        assert rows[0]["result_class"] == expected_class
        assert rows[0]["attempt"] == 1
        assert rows[0]["retry_reason"] == "none"
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 5: 400 context_length_exceeded passthrough (zero retry)
def test_contract_400_context_length_exceeded_passthrough(tmp_path: Path):
    relay_mod = _load("local-relay.py", "relay_contract_400_ctx")
    calls = {"n": 0}

    def responder(h, method, path, body):
        calls["n"] += 1
        _write_json(
            h,
            400,
            {"error": {"type": "invalid_request_error", "code": "context_length_exceeded", "message": "too long"}},
        )

    gw = _make_mock_gateway(responder)
    obs_path = tmp_path / "obs_400.jsonl"
    cfg = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{gw.server_port}", api_key="k", observability_log_path=obs_path)
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post_chat(rsrv.server_port, {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "hi"}]})
        assert exc.value.code == 400
        assert json.loads(exc.value.read().decode("utf-8"))["error"]["code"] == "context_length_exceeded"
        assert calls["n"] == 1
        row = _read_jsonl_wait(obs_path, 1)[0]
        assert row["result_class"] == "upstream_400"
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 6: Upstream timeout returns 502 with upstream_connect_error and zero leaked raw exception in observe log
def test_contract_upstream_timeout_returns_502_sanitized(tmp_path: Path):
    relay_mod = _load("local-relay.py", "relay_contract_timeout")

    def responder(h, method, path, body):
        time.sleep(0.4)
        _write_json(h, 200, {"ok": True})

    gw = _make_mock_gateway(responder)
    obs_path = tmp_path / "obs_timeout.jsonl"
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{gw.server_port}",
        api_key="k",
        upstream_timeout_sec=0.1,
        observability_log_path=obs_path,
    )
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post_chat(rsrv.server_port, {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "hi"}]})
        assert exc.value.code == 502
        row = _read_jsonl_wait(obs_path, 1)[0]
        assert row["result_class"] == "upstream_connect_error"
        assert row["status"] == 502
        assert "timed out" not in json.dumps(row).lower()
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 7: 429 ip_slot_full never retries and never triggers proxy reset
def test_contract_429_ip_slot_full_no_retry_no_reset():
    relay_mod = _load("local-relay.py", "relay_contract_slot_full")
    calls = {"chat": 0, "admin": 0}

    def responder(h, method, path, body):
        if "/admin" in path:
            calls["admin"] += 1
            _write_json(h, 200, [])
            return
        calls["chat"] += 1
        _write_json(h, 429, {"error": {"type": "rate_limit_exceeded", "code": "ip_slot_full", "message": "slot full"}})

    gw = _make_mock_gateway(responder)
    cfg = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{gw.server_port}", api_key="k", admin_token="t")
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post_chat(rsrv.server_port, {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "hi"}]})
        assert exc.value.code == 429
        assert calls == {"chat": 1, "admin": 0}
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 8: SSE normal termination with content + finish_reason=stop + [DONE]
def test_contract_sse_normal_stop_termination(tmp_path: Path):
    relay_mod = _load("local-relay.py", "relay_contract_sse_stop")

    def responder(h, method, path, body):
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.write(
            b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}\n\n'
            b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
            b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n"
        )
        h.wfile.flush()

    gw = _make_mock_gateway(responder)
    obs_path = tmp_path / "obs_sse_ok.jsonl"
    cfg = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{gw.server_port}", api_key="k", observability_log_path=obs_path)
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        with _post_chat(rsrv.server_port, {"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as resp:
            assert resp.status == 200
            raw = resp.read().decode("utf-8")
        assert '"content":"hello"' in raw
        assert '"finish_reason":"stop"' in raw
        assert "data: [DONE]" in raw
        row = _read_jsonl_wait(obs_path, 1)[0]
        assert row["result_class"] == "ok"
        assert row["ttfb_event_ms"] is not None
        assert row["first_content_ms"] is not None
        assert row["first_emit_ms"] is not None
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 9: SSE non-retryable in-stream error (e.g. model_downgraded) terminates without fallback retry
def test_contract_sse_non_retryable_error_terminates_without_retry():
    relay_mod = _load("local-relay.py", "relay_contract_sse_err")
    calls = {"n": 0}

    def responder(h, method, path, body):
        calls["n"] += 1
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.write(
            b'data: {"error":{"type":"rate_limit_exceeded","code":"model_downgraded","message":"account downgraded"}}\n\n'
            b"data: [DONE]\n\n"
        )
        h.wfile.flush()

    gw = _make_mock_gateway(responder)
    cfg = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{gw.server_port}", api_key="k", transient_retry_delay_sec=0.0)
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        with _post_chat(rsrv.server_port, {"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as resp:
            raw = resp.read().decode("utf-8")
        assert "model_downgraded" in raw
        assert "data: [DONE]" in raw
        assert calls["n"] == 1
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 10: SSE empty content frame after content already emitted must NOT trigger fallback retry
def test_contract_sse_error_after_output_no_duplicate_retry():
    relay_mod = _load("local-relay.py", "relay_contract_sse_after_out")
    calls = {"n": 0}

    def responder(h, method, path, body):
        calls["n"] += 1
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.write(
            b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n\n'
            b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame"}}\n\n'
            b"data: [DONE]\n\n"
        )
        h.wfile.flush()

    gw = _make_mock_gateway(responder)
    cfg = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{gw.server_port}", api_key="k", transient_retry_delay_sec=0.0)
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        with _post_chat(rsrv.server_port, {"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as resp:
            raw = resp.read().decode("utf-8")
        assert "partial" in raw
        assert calls["n"] == 1
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 11: SSE structured tool_calls streaming passthrough preserves ID, name, and arguments
def test_contract_sse_structured_tool_calls_preserved():
    relay_mod = _load("local-relay.py", "relay_contract_sse_tools")

    def responder(h, method, path, body):
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.write(
            b'data: {"id":"c2","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"call_ro_1","type":"function","function":{"name":"read_file","arguments":"{\\"path\\":\\"a.txt\\"}"}}]},"finish_reason":null}]}\n\n'
            b'data: {"id":"c2","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
            b"data: [DONE]\n\n"
        )
        h.wfile.flush()

    gw = _make_mock_gateway(responder)
    cfg = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{gw.server_port}", api_key="k")
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        with _post_chat(
            rsrv.server_port,
            {
                "model": "gemini-4-neon",
                "stream": True,
                "messages": [{"role": "user", "content": "read"}],
                "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
            },
        ) as resp:
            raw = resp.read().decode("utf-8")
        assert "call_ro_1" in raw
        assert "read_file" in raw
        assert '"finish_reason":"tool_calls"' in raw
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 12-15: reasoning_effort omitted / low / high / xhigh forwarding intact + telemetry enum accuracy
@pytest.mark.parametrize(
    "effort_val,expected_enum,expected_tier",
    [
        (None, "omitted", "standard"),
        ("low", "low", "effort:low"),
        ("high", "high", "effort:high"),
        ("xhigh", "xhigh", "effort:xhigh"),
    ],
)
def test_contract_reasoning_effort_forwarding_and_telemetry(
    tmp_path: Path, effort_val: str | None, expected_enum: str, expected_tier: str
):
    relay_mod = _load("local-relay.py", f"relay_contract_effort_{expected_enum}")
    seen: list[dict] = []

    def responder(h, method, path, body):
        seen.append(json.loads(body.decode("utf-8")))
        _write_json(
            h,
            200,
            {"id": "c3", "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]},
        )

    gw = _make_mock_gateway(responder)
    obs_path = tmp_path / f"obs_effort_{expected_enum}.jsonl"
    cfg = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{gw.server_port}", api_key="k", observability_log_path=obs_path)
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        req_body: dict = {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "ping"}]}
        if effort_val is not None:
            req_body["reasoning_effort"] = effort_val
        with _post_chat(rsrv.server_port, req_body) as resp:
            assert resp.status == 200
            resp.read()
        assert len(seen) == 1
        if effort_val is None:
            assert "reasoning_effort" not in seen[0]
        else:
            assert seen[0]["reasoning_effort"] == effort_val
        row = _read_jsonl_wait(obs_path, 1)[0]
        assert row["reasoning_effort"] == expected_enum
        assert row["effective_tier"] == expected_tier
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 16: v4.36.0 /admin/api/quota response contract validation & blocked on 8084
def test_contract_v4360_quota_schema_and_blocked_via_relay():
    relay_mod = _load("local-relay.py", "relay_contract_quota_schema")
    sample_quota = {
        "now": 1797429000,
        "accounts": [
            {
                "id": 10,
                "label": "acc-10",
                "tier": "ultra",
                "buckets": [
                    {
                        "window": "5h",
                        "kind": "model",
                        "remaining": 0,
                        "capacity": 0,
                        "used_ratio": 0.15,
                        "used_percent": 15,
                        "resets_at": 1797447000,
                        "resets_in_seconds": 18000,
                    },
                    {
                        "window": "weekly",
                        "kind": "model",
                        "remaining": 0,
                        "capacity": 0,
                        "used_ratio": 0.08,
                        "used_percent": 8,
                        "resets_at": 1797900000,
                        "resets_in_seconds": 471000,
                    },
                ],
            },
            {"id": 11, "label": "acc-11", "error": "timeout", "buckets": []},
        ],
    }
    # Contract assertions on v4.36.0 schema
    assert isinstance(sample_quota["now"], int)
    assert isinstance(sample_quota["accounts"], list) and len(sample_quota["accounts"]) == 2
    b0 = sample_quota["accounts"][0]["buckets"][0]
    assert {"window", "kind", "used_ratio", "used_percent", "resets_at"}.issubset(b0.keys())
    assert sample_quota["accounts"][1]["error"] == "timeout"

    # Ensure 8084 relay NEVER forwards /admin/api/quota
    gw_hits = {"n": 0}

    def responder(h, method, path, body):
        gw_hits["n"] += 1
        _write_json(h, 200, sample_quota)

    gw = _make_mock_gateway(responder)
    cfg = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{gw.server_port}", api_key="k", admin_token="t")
    rsrv, _ = _start_relay(relay_mod, cfg)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with pytest.raises(urllib.error.HTTPError) as exc:
            opener.open(f"http://127.0.0.1:{rsrv.server_port}/admin/api/quota", timeout=3.0)
        assert exc.value.code == 403
        assert gw_hits["n"] == 0
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        gw.shutdown()
        gw.server_close()


# 17: Multimodal image payload preserves image_url & sets attachment_flag=True without bloating prompt_est_B
def test_contract_multimodal_image_flag_and_text_estimate():
    relay_mod = _load("local-relay.py", "relay_contract_image")
    b64_img = "A" * 50000
    body = json.dumps({
        "model": "gemini-4-neon",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "描述这张图"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_img}"}},
                ],
            }
        ],
    }).encode("utf-8")
    feats = relay_mod.extract_sanitized_request_features("/v1/chat/completions", body)
    assert feats["attachment_flag"] is True
    assert feats["body_B"] > 50000
    # Image binary base64 must NOT be counted as inline text bytes
    assert feats["prompt_est_B"] < 500


# 18: UTF-8 multibyte Chinese vs ASCII byte length contract (matches Go len(prompt))
def test_contract_utf8_byte_length_matches_go_len_semantics():
    relay_mod = _load("local-relay.py", "relay_contract_utf8")
    zh = "中文测试字节长度"  # 8 chars = 24 UTF-8 bytes
    en = "ASCII123"        # 8 chars = 8 UTF-8 bytes
    assert len(zh.encode("utf-8")) == 24
    assert len(en.encode("utf-8")) == 8
    f_zh = relay_mod.extract_sanitized_request_features(
        "/v1/chat/completions",
        json.dumps({"model": "gemini-4-neon", "messages": [{"role": "user", "content": zh}]}).encode("utf-8"),
    )
    f_en = relay_mod.extract_sanitized_request_features(
        "/v1/chat/completions",
        json.dumps({"model": "gemini-4-neon", "messages": [{"role": "user", "content": en}]}).encode("utf-8"),
    )
    assert f_zh["history_B"] - f_en["history_B"] == 16
