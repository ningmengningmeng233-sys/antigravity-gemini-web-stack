"""Unit and end-to-end HTTP tests for relay_cite.py and local-relay.py output filtering (v3.0)."""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent


def _load(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sse_chunk(delta: dict, *, index: int = 0, finish_reason: str | None = None, extra: dict | None = None) -> bytes:
    obj: dict = {
        "id": "chatcmpl-cite",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{"index": index, "delta": delta, "finish_reason": finish_reason}],
    }
    if extra:
        obj.update(extra)
    return f"data: {json.dumps(obj, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")


def _parse_sse_events(raw: bytes) -> list[dict | str]:
    events: list[dict | str] = []
    for block in raw.decode("utf-8").split("\n\n"):
        block = block.strip()
        if not block:
            continue
        if not block.startswith("data:"):
            events.append(block)
            continue
        payload = block[5:].strip()
        if payload == "[DONE]":
            events.append("[DONE]")
        else:
            events.append(json.loads(payload))
    return events


def test_cite_filter_cross_chunk_and_char_by_char_parity():
    rc = _load("relay_cite.py", "relay_cite_unit_1")
    samples = [
        ("Hello [cite_start]world [cite: 1, 2][cite_end]!", "Hello world!"),
        ("Sentence one [cite: 1]. Sentence two\t[cite: 2, 3, 4]!", "Sentence one. Sentence two!"),
        ("Keep escaped \\[cite: 1] and \\[cite_start]ok\\[cite_end].", "Keep escaped \\[cite: 1] and \\[cite_start]ok\\[cite_end]."),
        ("Even backslashes \\\\[cite: 1] strip marker.", "Even backslashes \\\\ strip marker."),
        ("Odd backslashes \\\\\\[cite: 1] keep marker.", "Odd backslashes \\\\\\[cite: 1] keep marker."),
        (
            "Before [cite: 1]\n```python\nx = '[cite: 2] [cite_start]literal[cite_end]'\n```\nAfter [cite: 3]",
            "Before\n```python\nx = '[cite: 2] [cite_start]literal[cite_end]'\n```\nAfter",
        ),
        (
            "Before [cite: 1]\n~~~\n[cite: 9]\n~~~\nAfter [cite: 2]",
            "Before\n~~~\n[cite: 9]\n~~~\nAfter",
        ),
        ("Plain brackets [not a cite] and [cite: abc] stay.", "Plain brackets [not a cite] and [cite: abc] stay."),
    ]
    for raw, expected in samples:
        assert rc.strip_cites(raw) == expected
        # Feed 1 character at a time to stress every possible boundary split
        f = rc.CiteFilter()
        out = "".join(f.push(ch) for ch in raw) + f.flush()
        assert out == expected, f"char-by-char mismatch for {raw!r}: got={out!r} want={expected!r}"


def test_cite_filter_json_tool_args_preserves_escaped_and_fenced_literals():
    rc = _load("relay_cite.py", "relay_cite_unit_2")
    raw_args = r'{"note":"fact [cite: 1, 2]","escaped":"\\[cite: 3]","code":"```md\n[cite: 4]\n[cite_start]keep[cite_end]\n```","tail":"end [cite: 5]"}'
    expected = r'{"note":"fact","escaped":"\\[cite: 3]","code":"```md\n[cite: 4]\n[cite_start]keep[cite_end]\n```","tail":"end"}'
    assert rc.strip_cites(raw_args, json_mode=True) == expected

    # Split mid-marker and mid-fence across small chunks
    f = rc.CiteFilter(json_mode=True)
    rebuilt = "".join(f.push(raw_args[i : i + 3]) for i in range(0, len(raw_args), 3)) + f.flush()
    assert rebuilt == expected
    parsed = json.loads(rebuilt)
    assert parsed["note"] == "fact"
    assert parsed["escaped"] == r"\[cite: 3]"
    assert "[cite: 4]" in parsed["code"] and "[cite_start]keep[cite_end]" in parsed["code"]
    assert parsed["tail"] == "end"


def test_cite_json_nonstream_strips_content_reasoning_and_tool_args():
    rc = _load("relay_cite.py", "relay_cite_unit_3")
    comp = {
        "id": "chatcmpl-ns",
        "object": "chat.completion",
        "model": "gemini-4-neon",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "reasoning_content": "Think [cite: 1] about \\[cite: 2].",
                    "content": "Answer [cite_start]here [cite: 3, 4][cite_end].\n```txt\n[cite: 5]\n```",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "write_note",
                                "arguments": r'{"body":"hi [cite: 6]","fence":"```py\n[cite: 7]\n```"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    raw = json.dumps(comp, ensure_ascii=False).encode("utf-8")
    cleaned = json.loads(rc.cite_json(raw).decode("utf-8"))
    msg = cleaned["choices"][0]["message"]
    assert msg["reasoning_content"] == "Think about \\[cite: 2]."
    assert msg["content"] == "Answer here.\n```txt\n[cite: 5]\n```"
    args = json.loads(msg["tool_calls"][0]["function"]["arguments"])
    assert args["body"] == "hi"
    assert "[cite: 7]" in args["fence"]


def test_sse_pipeline_flushes_reasoning_tail_before_content_and_drops_late_reasoning():
    rc = _load("relay_cite.py", "relay_cite_unit_4")
    pipe = rc.SSEOutputPipeline(strip_cites_enabled=True, drop_late_reasoning_enabled=True)

    stream_chunks = [
        # Pre-answer reasoning ending with trailing space (held by CiteFilter)
        _sse_chunk({"role": "assistant", "reasoning_content": "Step 1 [cite: 1] "}),
        # Empty content string must NOT start answer phase yet
        _sse_chunk({"content": ""}),
        # Still pre-answer reasoning
        _sse_chunk({"reasoning_content": "step 2 "}),
        # First non-empty content -> held reasoning tail (" ") must flush BEFORE content chunk!
        _sse_chunk({"content": "Answer [ci"}),
        # Marker split across chunks
        _sse_chunk({"content": "te: 1, 2] done"}),
        # Late reasoning arriving AFTER content started -> MUST be completely dropped!
        _sse_chunk({"reasoning_content": "LATE_SUMMARY_LEAK"}),
        _sse_chunk({"reasoning": "LATE_REASONING_LEAK"}),
        # Late reasoning mixed with real content -> only reasoning removed, content kept
        _sse_chunk({"reasoning_content": "DROP_ME", "content": "!"}),
        # Finish + usage + DONE
        _sse_chunk({}, finish_reason="stop", extra={"usage": {"prompt_tokens": 5, "completion_tokens": 3}}),
        b"data: [DONE]\n\n",
    ]
    out_bytes = b"".join(pipe.feed(c) for c in stream_chunks) + pipe.finalize()
    events = _parse_sse_events(out_bytes)
    assert events[-1] == "[DONE]"

    reasoning_acc = ""
    content_acc = ""
    saw_content = False
    for ev in events:
        if not isinstance(ev, dict):
            continue
        for ch in ev.get("choices") or []:
            d = ch.get("delta") or {}
            if "reasoning_content" in d or "reasoning" in d:
                assert not saw_content, f"Late reasoning leaked after content: {ev}"
                reasoning_acc += d.get("reasoning_content", "") + d.get("reasoning", "")
            if isinstance(d.get("content"), str) and d["content"]:
                saw_content = True
                content_acc += d["content"]

    assert reasoning_acc == "Step 1 step 2 "
    assert content_acc == "Answer done!"
    assert b"LATE_SUMMARY_LEAK" not in out_bytes
    assert b"LATE_REASONING_LEAK" not in out_bytes
    assert b"DROP_ME" not in out_bytes


def test_sse_pipeline_never_synthesizes_done_on_truncated_stream():
    rc = _load("relay_cite.py", "relay_cite_unit_5")
    pipe = rc.SSEOutputPipeline(strip_cites_enabled=True, drop_late_reasoning_enabled=True)
    out = pipe.feed(_sse_chunk({"content": "Partial [cite: 1] text"})) + pipe.finalize()
    assert b"[DONE]" not in out
    assert b"Partial text" in out


def test_e2e_local_relay_cite_strip_and_late_reasoning_with_config_toggle():
    relay_mod = _load("local-relay.py", "local_relay_cite_e2e")

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            if req.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                frames = [
                    _sse_chunk({"role": "assistant", "reasoning_content": "Plan [cite: 1] "}),
                    _sse_chunk({"content": "Result [ci"}),
                    _sse_chunk({"content": "te: 1, 2]."}),
                    _sse_chunk({"reasoning_content": "LATE_REASONING_SHOULD_DROP"}),
                    _sse_chunk({}, finish_reason="stop"),
                    b"data: [DONE]\n\n",
                ]
                for f in frames:
                    self.wfile.write(f)
                    self.wfile.flush()
            else:
                body = json.dumps({
                    "id": "cmpl-1",
                    "object": "chat.completion",
                    "model": "gemini-4-neon",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello [cite_start]world [cite: 1, 2][cite_end]!"},
                        "finish_reason": "stop",
                    }],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # 1) Default enabled
    cfg_on = relay_mod.RelayConfig(upstream=f"http://127.0.0.1:{up.server_port}", api_key="k")
    srv_on = relay_mod.RelayHTTPServer(("127.0.0.1", 0), relay_mod.make_relay_handler(config=cfg_on))
    threading.Thread(target=srv_on.serve_forever, daemon=True).start()

    # 2) Disabled via config toggles
    cfg_off = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="k",
        cite_strip_enabled=False,
        drop_late_reasoning_enabled=False,
    )
    srv_off = relay_mod.RelayHTTPServer(("127.0.0.1", 0), relay_mod.make_relay_handler(config=cfg_off))
    threading.Thread(target=srv_off.serve_forever, daemon=True).start()

    try:
        # Streaming ON
        req_s = urllib.request.Request(
            f"http://127.0.0.1:{srv_on.server_port}/v1/chat/completions",
            data=json.dumps({"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_s, timeout=5.0) as resp:
            raw_s = resp.read()
        assert b"[cite:" not in raw_s
        assert b"LATE_REASONING_SHOULD_DROP" not in raw_s
        assert b"[DONE]" in raw_s
        evs = _parse_sse_events(raw_s)
        content_joined = "".join(
            ch.get("delta", {}).get("content", "")
            for ev in evs if isinstance(ev, dict)
            for ch in (ev.get("choices") or [])
        )
        reasoning_joined = "".join(
            ch.get("delta", {}).get("reasoning_content", "")
            for ev in evs if isinstance(ev, dict)
            for ch in (ev.get("choices") or [])
        )
        assert reasoning_joined == "Plan "
        assert content_joined == "Result."

        # Non-streaming ON
        req_ns = urllib.request.Request(
            f"http://127.0.0.1:{srv_on.server_port}/v1/chat/completions",
            data=json.dumps({"model": "gemini-4-neon", "stream": False, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_ns, timeout=5.0) as resp:
            obj_ns = json.loads(resp.read().decode("utf-8"))
        assert obj_ns["choices"][0]["message"]["content"] == "Hello world!"

        # Streaming OFF -> markers & late reasoning preserved
        req_off = urllib.request.Request(
            f"http://127.0.0.1:{srv_off.server_port}/v1/chat/completions",
            data=json.dumps({"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_off, timeout=5.0) as resp:
            raw_off = resp.read()
        assert b"LATE_REASONING_SHOULD_DROP" in raw_off
        assert b"[cite: 1]" in raw_off
    finally:
        srv_on.shutdown()
        srv_on.server_close()
        srv_off.shutdown()
        srv_off.server_close()
        up.shutdown()
        up.server_close()
