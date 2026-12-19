"""Unit and end-to-end HTTP tests for relay_anthropic.py and POST /v1/messages (v3.0)."""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent


def _load(filename: str, mod_name: str):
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


def test_anthropic_system_prompt_sanitization_only_removes_billing_and_conflicts():
    ra = _load("relay_anthropic.py", "relay_anthropic_unit_1")
    dirty = (
        "x-anthropic-billing-header: cc_version=2.1; cc_entrypoint=cli; cch=abc\n"
        "x-custom-billing-info: tier=pro\n"
        "You are Claude Code, Anthropic's official CLI for Claude.\n"
        "You are a helpful AI assistant created by Anthropic. Keep all user code clean.\n"
        "<system-conventions>\nInternal omp rules\n</system-conventions>\n"
        "Always respond in concise Simplified Chinese."
    )
    cleaned = ra.sanitize_anthropic_system_prompt(dirty)
    assert "x-anthropic-billing-header" not in cleaned
    assert "x-custom-billing-info" not in cleaned
    assert "You are Claude Code" not in cleaned
    assert "created by Anthropic" not in cleaned
    assert "<system-conventions>" not in cleaned
    assert "Keep all user code clean." in cleaned
    assert "Always respond in concise Simplified Chinese." in cleaned


def test_anthropic_request_translation_tools_images_thinking_and_server_tool_filtering():
    ra = _load("relay_anthropic.py", "relay_anthropic_unit_2")
    req = {
        "model": "gemini-4-neon-thinking",
        "max_tokens": 2048,
        "system": [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=1\nYou are Claude Code, official CLI.\nProject rule: use stdlib only."}
        ],
        "thinking": {"type": "enabled", "budget_tokens": 12000},
        "tools": [
            {"type": "web_fetch_20250910", "name": "web_fetch"},
            {"type": "code_execution_20250522", "name": "code_execution"},
            {"type": "mcp_toolset", "name": "remote_set"},
            {"type": "bash_20250124", "name": "bash"},
            {"type": "text_editor_20241022", "name": "str_replace_editor"},
            {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool"},
            {"type": "computer_20250124", "name": "computer", "display_width_px": 1280, "display_height_px": 720, "enable_zoom": True},
            {"name": "lookup_weather", "description": "Get weather", "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}},
        ],
        "tool_choice": {"type": "any"},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect this screenshot"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Checking screen..."},
                    {"type": "text", "text": "Running bash."},
                    {"type": "tool_use", "id": "toolu_01", "name": "bash", "input": {"command": "ls"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_01", "content": [{"type": "text", "text": "README.md"}]},
                    {"type": "text", "text": "Summarize what you saw."},
                ],
            },
        ],
    }

    oa, meta, err = ra.anthropic_request_to_openai(req)
    assert err is None and oa is not None and meta is not None
    assert meta.requested_model == "gemini-4-neon-thinking"
    assert meta.include_thoughts is True
    assert oa["reasoning_effort"] == "high"
    assert oa["tool_choice"] == "required"

    # System prompt cleaned
    assert oa["messages"][0]["role"] == "system"
    assert "x-anthropic-billing-header" not in oa["messages"][0]["content"]
    assert "Project rule: use stdlib only." in oa["messages"][0]["content"]

    # Image translated to OpenAI data URI
    user1 = oa["messages"][1]
    assert user1["role"] == "user"
    assert user1["content"][1]["type"] == "image_url"
    assert user1["content"][1]["image_url"]["url"] == "data:image/png;base64,iVBORw0KGgo="

    # Assistant tool_use + thinking
    asst = oa["messages"][2]
    assert asst["role"] == "assistant"
    assert asst["reasoning_content"] == "Checking screen..."
    assert asst["tool_calls"][0]["id"] == "toolu_01"
    assert asst["tool_calls"][0]["function"]["name"] == "bash"

    # tool_result precedes trailing user text
    assert oa["messages"][3] == {"role": "tool", "tool_call_id": "toolu_01", "content": "README.md"}
    assert oa["messages"][4] == {"role": "user", "content": "Summarize what you saw."}

    # Server tools filtered; built-in fixed schemas generated accurately
    tool_map = {t["function"]["name"]: t["function"] for t in oa["tools"]}
    assert "web_fetch" not in tool_map
    assert "code_execution" not in tool_map
    assert "remote_set" not in tool_map
    assert set(tool_map.keys()) == {"bash", "str_replace_editor", "str_replace_based_edit_tool", "computer", "lookup_weather"}
    assert "undo_edit" in tool_map["str_replace_editor"]["parameters"]["properties"]["command"]["enum"]
    assert "undo_edit" not in tool_map["str_replace_based_edit_tool"]["parameters"]["properties"]["command"]["enum"]
    assert "zoom" in tool_map["computer"]["parameters"]["properties"]["action"]["enum"]
    assert "region" in tool_map["computer"]["parameters"]["properties"]

    # tool_choice variants: tool & none & thinking disabled
    oa2, meta2, err2 = ra.anthropic_request_to_openai({
        "model": "gemini-4-neon",
        "thinking": {"type": "disabled"},
        "tools": [{"name": "bash", "type": "bash_20250124"}],
        "tool_choice": {"type": "tool", "name": "bash"},
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert err2 is None and oa2 is not None and meta2 is not None
    assert oa2["tool_choice"] == {"type": "function", "function": {"name": "bash"}}
    assert oa2["reasoning_effort"] == "none"
    assert meta2.include_thoughts is False


def test_e2e_v1_messages_auth_stream_nonstream_error_and_openai_isolation():
    relay_mod = _load("local-relay.py", "local_relay_anth_e2e")
    captured: list[tuple[str, dict]] = []

    class MockGateway(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured.append((self.path, body))
            assert self.headers.get("Authorization") == "Bearer secret-relay-key"

            if body.get("model") == "trigger-429":
                err = json.dumps({"error": {"type": "rate_limit_error", "message": "upstream busy"}}).encode("utf-8")
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                chunks = [
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                     "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "Let me think [cite: 1]."}, "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                     "choices": [{"index": 0, "delta": {"content": "Checking [ci"}, "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                     "choices": [{"index": 0, "delta": {"content": "te: 1, 2] now."}, "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                     "choices": [{"index": 0, "delta": {"reasoning_content": "LATE_THINK_DROP"}, "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                     "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "toolu_99", "type": "function", "function": {"name": "bash", "arguments": '{"com'}}]}, "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                     "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'mand":"pwd"}'}}]}, "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                     "usage": {"prompt_tokens": 42, "completion_tokens": 17}},
                ]
                for ch in chunks:
                    self.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            resp_obj = {
                "id": "chatcmpl-99",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "reasoning_content": "Thought [cite: 1]",
                        "content": "Final answer [cite: 2, 3].",
                    },
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7},
            }
            raw = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), MockGateway)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="secret-relay-key",
        admin_token="adm-tok",
    )
    srv = relay_mod.RelayHTTPServer(("127.0.0.1", 0), relay_mod.make_relay_handler(config=cfg))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{srv.server_port}"

    try:
        # 1. Missing/wrong auth -> 401 Anthropic error envelope
        bad_req = urllib.request.Request(
            f"{base}/v1/messages",
            data=json.dumps({"model": "gemini-4-neon", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json", "x-api-key": "wrong-key"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc401:
            opener.open(bad_req, timeout=5.0)
        assert exc401.value.code == 401
        env401 = json.loads(exc401.value.read().decode("utf-8"))
        assert env401["type"] == "error" and env401["error"]["type"] == "authentication_error"

        # 2. Non-streaming with x-api-key
        ns_req = urllib.request.Request(
            f"{base}/v1/messages",
            data=json.dumps({
                "model": "gemini-4-neon",
                "max_tokens": 128,
                "system": "x-anthropic-billing-header: cc_version=2\nYou are Claude Code, official CLI.\nKeep replies brief.",
                "messages": [{"role": "user", "content": "hello"}],
            }).encode(),
            headers={"Content-Type": "application/json", "x-api-key": "secret-relay-key"},
            method="POST",
        )
        with opener.open(ns_req, timeout=5.0) as resp:
            assert resp.status == 200
            msg = json.loads(resp.read().decode("utf-8"))
        assert msg["type"] == "message" and msg["role"] == "assistant"
        assert msg["stop_reason"] == "end_turn"
        assert msg["content"][0] == {"type": "thinking", "thinking": "Thought"}
        assert msg["content"][1] == {"type": "text", "text": "Final answer."}
        assert msg["usage"] == {"input_tokens": 11, "output_tokens": 7}
        assert "x-anthropic-billing-header" not in captured[-1][1]["messages"][0]["content"]

        # 3. Streaming with Authorization: Bearer + full Anthropic SSE sequence + cite strip + late reasoning drop
        s_req = urllib.request.Request(
            f"{base}/v1/messages",
            data=json.dumps({
                "model": "gemini-4-neon-thinking",
                "max_tokens": 256,
                "stream": True,
                "tools": [{"type": "bash_20250124", "name": "bash"}],
                "messages": [{"role": "user", "content": "run pwd"}],
            }).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer secret-relay-key"},
            method="POST",
        )
        with opener.open(s_req, timeout=5.0) as resp:
            assert resp.status == 200
            raw_sse = resp.read()
        assert b"LATE_THINK_DROP" not in raw_sse
        assert b"[cite:" not in raw_sse
        evs = _parse_anthropic_sse(raw_sse)
        ev_names = [name for name, _ in evs]
        assert ev_names[0] == "message_start"
        assert ev_names[-2] == "message_delta"
        assert ev_names[-1] == "message_stop"
        # Verify thinking_delta, text_delta, input_json_delta, and balanced content_block_start/stop
        delta_types = [d["delta"]["type"] for name, d in evs if name == "content_block_delta"]
        assert "thinking_delta" in delta_types
        assert "text_delta" in delta_types
        assert "input_json_delta" in delta_types
        starts = [d["index"] for name, d in evs if name == "content_block_start"]
        stops = [d["index"] for name, d in evs if name == "content_block_stop"]
        assert starts == [0, 1, 2] and stops == [0, 1, 2]
        msg_delta = [d for name, d in evs if name == "message_delta"][-1]
        assert msg_delta["delta"]["stop_reason"] == "tool_use"
        assert msg_delta["usage"]["output_tokens"] == 17

        # 4. Upstream 429 error -> Anthropic rate_limit_error envelope
        err_req = urllib.request.Request(
            f"{base}/v1/messages",
            data=json.dumps({"model": "trigger-429", "max_tokens": 32, "messages": [{"role": "user", "content": "x"}]}).encode(),
            headers={"Content-Type": "application/json", "x-api-key": "secret-relay-key"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc429:
            opener.open(err_req, timeout=5.0)
        assert exc429.value.code == 429
        env429 = json.loads(exc429.value.read().decode("utf-8"))
        assert env429["type"] == "error" and env429["error"]["type"] == "rate_limit_error"

        # 5. OpenAI /v1/chat/completions system prompt is NEVER altered by Anthropic prompt hygiene
        raw_sys = "x-anthropic-billing-header: cc_version=2\nYou are Claude Code, official CLI.\nRule A."
        oa_req = urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({
                "model": "gemini-4-neon",
                "messages": [{"role": "system", "content": raw_sys}, {"role": "user", "content": "hi"}],
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(oa_req, timeout=5.0) as resp:
            assert resp.status == 200
            resp.read()
        assert captured[-1][0] == "/v1/chat/completions"
        assert captured[-1][1]["messages"][0]["content"] == raw_sys

        # 6. Security boundary: /admin/* still strictly 403, GET /v1/messages -> 405
        with pytest.raises(urllib.error.HTTPError) as exc_adm:
            opener.open(urllib.request.Request(f"{base}/admin/api/config", method="GET"), timeout=5.0)
        assert exc_adm.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as exc_405:
            opener.open(urllib.request.Request(f"{base}/v1/messages", method="GET"), timeout=5.0)
        assert exc_405.value.code == 405
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()
