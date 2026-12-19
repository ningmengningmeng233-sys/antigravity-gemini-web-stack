"""v3.1 unit & end-to-end tests: decoupling contracts, Anthropic disconnect & late_reasoning,
SSE `: ping` delayed-commit safety, and 600KB preprocessing performance regression."""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import re
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent


def _load_mod(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_anthropic_sse(raw: bytes) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        block = block.strip()
        if not block:
            continue
        ev_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            out.append((ev_name, json.loads("\n".join(data_lines))))
    return out


def test_decoupled_modules_import_cleanly_and_local_relay_reexports_all_symbols():
    """Verify importlib loading without TOOLS_DIR on sys.path and complete re-export surface."""
    orig_path = list(sys.path)
    try:
        sys.path[:] = [p for p in sys.path if Path(p).resolve() != TOOLS_DIR.resolve()]
        relay_mod = _load_mod("local-relay.py", "local_relay_v31_reexport_check")
    finally:
        sys.path[:] = orig_path

    # Every decoupled module must be directly importable with zero circular import issues
    for mod_name in (
        "relay_transport",
        "relay_observability",
        "relay_preprocess",
        "relay_anthropic_handler",
        "relay_stream",
    ):
        mod = importlib.import_module(mod_name)
        assert mod is not None

    required_symbols = (
        # relay_transport
        "UPSTREAM",
        "loopback_urlopen",
        "ClientDisconnectWatcher",
        "_abort_http_connection",
        "_CancellableHTTPResponse",
        "_HTTPResponseAdapter",
        "open_cancellable_loopback",
        "probe_tcp_alive",
        "is_proxy_unavailable_error",
        "is_transient_502_error",
        "is_retryable_sse_error",
        "RequestAttemptLedger",
        "ResetCoordinator",
        "_extract_enabled_proxy_ids",
        "resolve_secret_path",
        "load_secret_text",
        # relay_observability
        "ObserveLogger",
        "extract_sanitized_request_features",
        "_derive_effective_tier",
        "_classify_http_status",
        "_round_ms",
        # relay_preprocess
        "_collapse_and_trim",
        "_compact_schema_descriptions",
        "compact_tools_schema",
        "_stringify_tool_content",
        "_estimate_message_text_bytes",
        "_estimate_payload_text_bytes",
        "_group_atomic_turns",
        "fit_messages_within_budget",
        "cap_attachments_in_messages",
        "preprocess_chat_request_body",
        "normalize_chat_request_body",
        "enrich_models_response_body",
        "build_nonstream_fallback_body",
        "completion_json_to_sse_chunks",
        # core relay entrypoint
        "RelayConfig",
        "RelayState",
        "Relay",
        "make_relay_handler",
        "build_default_config",
        "RelayHTTPServer",
        "parse_args",
        "main",
    )
    for sym in required_symbols:
        assert hasattr(relay_mod, sym), f"local-relay.py missing re-exported symbol: {sym}"
    assert relay_mod._HTTPResponseAdapter is relay_mod._CancellableHTTPResponse


@pytest.mark.parametrize("stream_flag,hang_phase", [
    (True, "before_headers"),
    (True, "mid_stream"),
    (False, "before_headers"),
    (False, "mid_body"),
])
def test_anthropic_v1_messages_disconnect_propagates_within_2s(tmp_path, stream_flag, hang_phase):
    """Both streaming and non-streaming POST /v1/messages must abort upstream <2s on client close."""
    relay_mod = _load_mod("local-relay.py", f"local_relay_anth_disc_{stream_flag}_{hang_phase}")
    upstream_ready = threading.Event()
    upstream_eof_at: list[float] = []

    class HangingUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _wait_client_eof(self) -> None:
            deadline = time.monotonic() + 8.0
            sock = self.connection
            while time.monotonic() < deadline:
                try:
                    rlist, _, xlist = select.select([sock], [], [sock], 0.1)
                    if xlist:
                        upstream_eof_at.append(time.monotonic())
                        return
                    if rlist:
                        peek = sock.recv(1, socket.MSG_PEEK)
                        if len(peek) == 0:
                            upstream_eof_at.append(time.monotonic())
                            return
                except OSError:
                    upstream_eof_at.append(time.monotonic())
                    return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > 0:
                self.rfile.read(length)
            if hang_phase == "mid_stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                first_ev = {
                    "id": "c1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "gemini-4-neon",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "thinking..."}, "finish_reason": None}],
                }
                self.wfile.write(f"data: {json.dumps(first_ev)}\n\n".encode("utf-8"))
                self.wfile.flush()
            elif hang_phase == "mid_body":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "4096")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'{"id":"partial"')
                self.wfile.flush()
            upstream_ready.set()
            self._wait_client_eof()

        def log_message(self, *args):
            pass

    obs_path = tmp_path / f"obs-anth-{stream_flag}-{hang_phase}.jsonl"
    up = ThreadingHTTPServer(("127.0.0.1", 0), HangingUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="anth-key",
        admin_token="adm",
        upstream_timeout_sec=20.0,
        observability_log_path=obs_path,
    )
    srv = relay_mod.RelayHTTPServer(("127.0.0.1", 0), relay_mod.make_relay_handler(config=cfg))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        payload = json.dumps({
            "model": "gemini-4-neon",
            "max_tokens": 128,
            "stream": stream_flag,
            "messages": [{"role": "user", "content": "hello"}],
        }).encode("utf-8")
        client = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5.0)
        req_raw = (
            b"POST /v1/messages HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"x-api-key: anth-key\r\n"
            + f"Content-Length: {len(payload)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + payload
        )
        client.sendall(req_raw)
        assert upstream_ready.wait(timeout=3.0), "upstream never received Anthropic request"
        if hang_phase == "mid_stream":
            # Read initial SSE bytes so relay has flushed first chunk before client drops
            client.settimeout(2.0)
            _ = client.recv(512)
        t_close = time.monotonic()
        client.close()

        wait_until = time.monotonic() + 2.5
        while not upstream_eof_at and time.monotonic() < wait_until:
            time.sleep(0.05)
        assert upstream_eof_at, f"upstream did NOT see EOF within 2.5s ({stream_flag}, {hang_phase})"
        lag = upstream_eof_at[0] - t_close
        assert lag < 2.0, f"Anthropic cancel propagation too slow: {lag:.2f}s"

        rec = None
        for _ in range(40):
            if obs_path.exists() and obs_path.stat().st_size > 0:
                lines = [json.loads(x) for x in obs_path.read_text(encoding="utf-8").splitlines() if x.strip()]
                if lines:
                    rec = lines[-1]
                    break
            time.sleep(0.05)
        assert rec is not None
        assert rec["cancelled"] is True
        assert rec["result_class"] == "cancelled"
        if hang_phase in ("before_headers", "mid_body"):
            assert rec["status"] == 499
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


def test_anthropic_late_reasoning_dropped_after_tool_calls_without_corrupting_tool_block():
    """Late reasoning arriving AFTER tool_calls (with zero text) must be dropped without closing tool_use."""
    ra = _load_mod("relay_anthropic.py", "relay_anthropic_late_think_unit")
    tr = ra.AnthropicSSETranslator(
        requested_model="gemini-4-neon-thinking",
        message_id="msg_late_tool",
        include_thoughts=True,
        drop_late_reasoning=True,
    )
    chunks = [
        {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon-thinking",
         "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "Initial thought."}, "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon-thinking",
         "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "toolu_1", "type": "function", "function": {"name": "bash", "arguments": '{"cmd":'}}]}, "finish_reason": None}]},
        # Late isolated reasoning AFTER tool_calls started -> MUST be dropped!
        {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon-thinking",
         "choices": [{"index": 0, "delta": {"reasoning_content": "LATE_AFTER_TOOL_DROP"}, "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon-thinking",
         "choices": [{"index": 0, "delta": {"reasoning": "LATE_ALT_FIELD_DROP"}, "finish_reason": None}]},
        # Continuation of tool_calls arguments MUST stay in the same open block index 1
        {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon-thinking",
         "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"ls"}'}}]}, "finish_reason": None}]},
        {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gemini-4-neon-thinking",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    out = b"".join(tr.feed(f"data: {json.dumps(c)}\n\n".encode("utf-8")) for c in chunks)
    out += tr.feed(b"data: [DONE]\n\n") + tr.finalize()

    assert b"LATE_AFTER_TOOL_DROP" not in out
    assert b"LATE_ALT_FIELD_DROP" not in out
    assert tr.dropped_late_reasoning_count == 2

    evs = _parse_anthropic_sse(out)
    starts = [(d["index"], d["content_block"]["type"]) for n, d in evs if n == "content_block_start"]
    stops = [d["index"] for n, d in evs if n == "content_block_stop"]
    assert starts == [(0, "thinking"), (1, "tool_use")]
    assert stops == [0, 1]
    json_parts = [
        d["delta"]["partial_json"]
        for n, d in evs
        if n == "content_block_delta" and d["delta"]["type"] == "input_json_delta"
    ]
    assert json.loads("".join(json_parts)) == {"cmd": "ls"}


def test_sse_ping_preserves_delayed_header_commit_and_passes_safely_post_commit():
    """Pre-commit `: ping` must NEVER trigger early header commit or break 422 / fallback;
    post-commit `: ping` passes through safely on both OpenAI and Anthropic SSE."""
    relay_mod = _load_mod("local-relay.py", "local_relay_sse_ping_test")
    call_count = 0

    class PingUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            nonlocal call_count
            call_count += 1
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            mode = req.get("model")

            if mode == "ping-then-empty-fallback":
                if req.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    # Send 25 `: ping\n\n` frames (> 32 lines) BEFORE retryable error!
                    for _ in range(25):
                        self.wfile.write(b": ping\n\n")
                    err_ev = {"error": {"type": "upstream_error", "message": "no content frame (raw 100 bytes)"}}
                    self.wfile.write(f"data: {json.dumps(err_ev)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                body = json.dumps({
                    "id": "cmpl-fb",
                    "object": "chat.completion",
                    "model": mode,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Recovered after pings"}, "finish_reason": "stop"}],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if mode == "ping-then-422-guard":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b": ping\n\n: ping\n\n")
                txt_ev = {"id": "c2", "object": "chat.completion.chunk", "created": 1, "model": mode,
                          "choices": [{"index": 0, "delta": {"content": "plain text without tool"}, "finish_reason": None}]}
                fin_ev = {"id": "c2", "object": "chat.completion.chunk", "created": 1, "model": mode,
                          "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                self.wfile.write(f"data: {json.dumps(txt_ev)}\n\n".encode("utf-8"))
                self.wfile.write(f"data: {json.dumps(fin_ev)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            # Post-commit `: ping` passthrough test (OpenAI & Anthropic)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            frames = [
                f"data: {json.dumps({'id': 'c3', 'object': 'chat.completion.chunk', 'created': 1, 'model': mode, 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'Hello '}, 'finish_reason': None}]})}\n\n".encode(),
                b": ping\n\n",
                f"data: {json.dumps({'id': 'c3', 'object': 'chat.completion.chunk', 'created': 1, 'model': mode, 'choices': [{'index': 0, 'delta': {'content': 'world'}, 'finish_reason': None}]})}\n\n".encode(),
                f"data: {json.dumps({'id': 'c3', 'object': 'chat.completion.chunk', 'created': 1, 'model': mode, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n".encode(),
                b"data: [DONE]\n\n",
            ]
            for f in frames:
                self.wfile.write(f)
                self.wfile.flush()

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), PingUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="k",
        transient_retry_delay_sec=0.0,
        guard_mode="observe",
    )
    srv = relay_mod.RelayHTTPServer(("127.0.0.1", 0), relay_mod.make_relay_handler(config=cfg))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{srv.server_port}"

    try:
        # 1) 25 pre-commit `: ping` frames must NOT trigger early commit -> pre-commit fallback recovers!
        call_count = 0
        r1 = urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({"model": "ping-then-empty-fallback", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(r1, timeout=5.0) as resp:
            raw1 = resp.read()
        assert call_count == 2
        assert b"Recovered after pings" in raw1
        assert b"no content frame" not in raw1

        # 2) Pre-commit `: ping` under mandatory required tool -> still cleanly rejected with HTTP 422
        r2 = urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({
                "model": "ping-then-422-guard",
                "stream": True,
                "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object", "properties": {}}}}],
                "tool_choice": "required",
                "messages": [{"role": "user", "content": "read a.txt"}],
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc422:
            opener.open(r2, timeout=5.0)
        assert exc422.value.code == 422

        # 3) Post-commit `: ping` passes through safely on OpenAI SSE
        r3 = urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({"model": "ping-post-commit", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(r3, timeout=5.0) as resp:
            raw3 = resp.read()
        assert b": ping\n\n" in raw3
        assert b"data: [DONE]" in raw3
        joined_content = ""
        for blk in raw3.decode("utf-8").split("\n\n"):
            blk = blk.strip()
            if blk.startswith("data:") and blk[5:].strip() != "[DONE]":
                ev = json.loads(blk[5:].strip())
                for ch in ev.get("choices") or []:
                    joined_content += (ch.get("delta") or {}).get("content") or ""
        assert joined_content == "Hello world"

        # 4) Post-commit `: ping` passes through safely on Anthropic /v1/messages SSE
        r4 = urllib.request.Request(
            f"{base}/v1/messages",
            data=json.dumps({"model": "ping-post-commit", "max_tokens": 64, "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json", "x-api-key": "k"},
            method="POST",
        )
        with opener.open(r4, timeout=5.0) as resp:
            raw4 = resp.read()
        assert b": ping\n\n" in raw4
        evs = _parse_anthropic_sse(raw4)
        ev_names = [n for n, _ in evs]
        assert ev_names[0] == "message_start" and ev_names[-1] == "message_stop"
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


def test_600kb_preprocess_performance_and_invariants():
    """600KB realistic payload must preprocess well under 120ms while preserving all v2.2 invariants."""
    relay_mod = _load_mod("local-relay.py", "local_relay_perf_600kb")

    tools_spec = []
    for i in range(25):
        name = "read_file" if i == 0 else ("write_file" if i == 1 else ("writeFile" if i == 2 else f"tool_fn_{i}"))
        tools_spec.append({
            "type": "function",
            "function": {
                "name": name,
                "description": ("Detailed tool specification for coding agent operations. " * 12),
                "parameters": {
                    "type": "object",
                    "properties": {
                        f"param_{j}": {"type": "string", "description": ("Parameter doc text   with extra spaces. " * 6)}
                        for j in range(6)
                    },
                    "required": ["param_0"],
                },
            },
        })

    msgs = [{"role": "system", "content": "System policy.\n" + ("Keep code clean.\n" * 180)}]
    for t in range(58):
        cid = f"call_{t:03d}"
        fname = "项目关键配置.json" if t == 4 else f"src/module_{t:03d}.py"
        msgs.append({"role": "user", "content": f"Turn {t}: inspect {fname} and check logic."})
        if t % 5 == 2:
            tname = "write_file"
        elif t % 7 == 3:
            tname = "writeFile"
        else:
            tname = "read_file"
        msgs.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": tname, "arguments": json.dumps({"path": fname})}}],
        })
        body_txt = f"# File {fname}\n" + ("val = compute(a, b)  # 中文注释\n" * 240)
        if t == 6:
            body_txt += "\nTraceback (most recent call last):\nValueError: critical failure\n"
        elif t == 8:
            body_txt += "\ndiff --git a/x.py b/x.py\n@@ -1,2 +1,2 @@\n-old\n+new\n"
        msgs.append({"role": "tool", "tool_call_id": cid, "name": tname, "content": body_txt})
    msgs.append({"role": "user", "content": "请务必对照 项目关键配置.json 给出结论。"})

    raw = json.dumps({"model": "gemini-4-neon", "stream": True, "tools": tools_spec, "messages": msgs}, ensure_ascii=False).encode("utf-8")
    assert len(raw) >= 600_000, f"expected >=600KB payload, got {len(raw)}"

    cfg = relay_mod.RelayConfig(
        budget_mode="apply",
        overflow_mode="window",
        budget_c_read_bytes=150000,
        budget_reserve_bytes=4000,
        budget_inline_target_bytes=124000,
    )
    dummy = object.__new__(relay_mod.Relay)
    dummy.command = "POST"

    # Warm up module caches once, then measure median of 3 runs
    dummy._prepare_chat_request(cfg, "/v1/chat/completions", raw)
    timings_ms: list[float] = []
    last_out = None
    last_feats = None
    for _ in range(3):
        t0 = time.perf_counter()
        out_b, _, feats, err, _, _ = dummy._prepare_chat_request(cfg, "/v1/chat/completions", raw)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        assert err is None and out_b is not None
        last_out = out_b
        last_feats = feats

    median_ms = sorted(timings_ms)[1]
    assert median_ms < 120.0, f"600KB preprocess too slow: median={median_ms:.1f}ms (runs={timings_ms})"

    # Verify telemetry_est_B == budget_P_B exact parity on outbound payload
    assert last_feats is not None and last_out is not None
    btelem = last_feats["budget_telemetry"]
    assert last_feats["telemetry_est_B"] == btelem["budget_P_B"]
    parsed_out = json.loads(last_out.decode("utf-8"))
    recalc_est = relay_mod._estimate_payload_text_bytes(parsed_out["messages"], parsed_out["tools"])
    assert recalc_est == btelem["budget_P_B"]
    assert btelem["budget_saved_B"] > 100_000

    # Verify v2.2 hard-protected invariants: all 59 user turns + write_file + writeFile + error + diff + referenced file
    out_msgs = parsed_out["messages"]
    user_msgs = [m for m in out_msgs if m.get("role") == "user"]
    assert len(user_msgs) == 59
    by_cid = {m["tool_call_id"]: m for m in out_msgs if m.get("role") == "tool"}
    for protected_turn in (4, 6, 8):  # referenced Chinese filename, traceback error, git diff
        content = by_cid[f"call_{protected_turn:03d}"]["content"]
        assert "[上下文预算L" not in content, f"Protected turn {protected_turn} was folded!"
    for t in range(58):
        if t % 5 == 2 or t % 7 == 3:  # write_file / writeFile
            assert "[上下文预算L" not in by_cid[f"call_{t:03d}"]["content"], f"Write tool turn {t} was folded!"
    # Old unreferenced read_file turn (e.g. turn 11: 11%5=1, 11%7=4) MUST be folded
    assert "[上下文预算L" in by_cid["call_011"]["content"]


def test_obsolete_debug_scripts_removed_and_no_hardcoded_personal_paths():
    obsolete = (
        "conversation-summary.py",
        "list-admin-actions.py",
        "paths-in-conversation.py",
        "probe-account.py",
        "register-plugins.py",
        "set-account-label.py",
        "tools-used.py",
    )
    for name in obsolete:
        assert not (TOOLS_DIR / name).exists(), f"Obsolete script still present: {name}"

    production_files = (
        "local-relay.py",
        "relay_transport.py",
        "relay_observability.py",
        "relay_preprocess.py",
        "relay_anthropic_handler.py",
        "relay_stream.py",
        "relay_budget.py",
        "relay_cite.py",
        "relay_anthropic.py",
        "service-watchdog.py",
        "start-all.py",
    )
    cur_user = (os.environ.get("USERNAME") or os.environ.get("USER") or "").strip().lower()
    for fname in production_files:
        text = (TOOLS_DIR / fname).read_text(encoding="utf-8")
        low = text.lower()
        assert not re.search(r"[a-z]:[/\\]{1,2}users[/\\]{1,2}", low), f"Hardcoded Windows user path found in {fname}"
        assert not re.search(r"/users/[a-z0-9._-]+/", low), f"Hardcoded POSIX user path found in {fname}"
        assert not re.search(r"[a-z]:[/\\]{1,2}ai[/\\]{1,2}tools", low), f"Hardcoded local tools path found in {fname}"
        if len(cur_user) >= 3:
            assert cur_user not in low, f"Hardcoded username found in {fname}"
