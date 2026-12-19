"""Local 9-item supplementary recheck harness reconstructed 1:1 from
`Antigravity-Gemini-v2.1-独立终验与补修单.md`.

Zero third-party dependencies (Python 3.10+ stdlib only).
Covers:
  1-2. observe + required / named returning valid read_file (SSE) -> 200 ok
  3-4. observe + required returning plain text (SSE & JSON) -> 422, no text delivered, contract error
  5-6. observe + named(read_file) returning declared list_dir (SSE & JSON) -> 422, no list_dir delivered, contract error
  7.   observe + auto SSE with text + finish_reason=stop + EOF without [DONE] -> not ok, not pass, no retry, no synthetic [DONE]
  8.   virtual clock 600s deadline, transient 502 at 599.75s + 1.50s backoff -> must NOT emit 2nd request at 601.25s
  9.   virtual clock 600s deadline, SSE empty error at 599.75s + 1.00s backoff -> must NOT emit 2nd request at 600.75s
"""
from __future__ import annotations

import argparse
import datetime
import email.message
import importlib.util
import io
import json
import sys
import tempfile
import urllib.error
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent


def _load_mod(filename: str, mod_name: str):
    path = TOOLS_DIR / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeHeaders(email.message.Message):
    pass


class _FakeUpstreamResp:
    def __init__(self, status: int, body: bytes, content_type: str = "text/event-stream") -> None:
        self.status = status
        self.code = status
        self._buf = io.BytesIO(body)
        hdrs = _FakeHeaders()
        hdrs["Content-Type"] = content_type
        self.headers = hdrs
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def read1(self, n: int = 4096) -> bytes:
        return self._buf.read(n)

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _make_http_error(status: int, body: bytes, content_type: str = "application/json") -> urllib.error.HTTPError:
    hdrs = _FakeHeaders()
    hdrs["Content-Type"] = content_type
    return urllib.error.HTTPError(
        url="http://127.0.0.1:8083/v1/chat/completions",
        code=status,
        msg=f"HTTP {status}",
        hdrs=hdrs,
        fp=io.BytesIO(body),
    )


def _dual_tools() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_dir",
                "description": "List directory",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            },
        },
    ]


def _sse_tool_call(tool_name: str, call_id: str = "call_1", args: str = '{"path":"a.txt"}') -> bytes:
    f1 = {
        "id": "chatcmpl-tc",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{
            "index": 0,
            "delta": {
                "role": "assistant",
                "tool_calls": [{
                    "index": 0,
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": args},
                }],
            },
            "finish_reason": None,
        }],
    }
    f2 = {
        "id": "chatcmpl-tc",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
    }
    return (
        f"data: {json.dumps(f1, ensure_ascii=False)}\n\n"
        f"data: {json.dumps(f2, ensure_ascii=False)}\n\n"
        "data: [DONE]\n\n"
    ).encode("utf-8")


def _sse_text(text: str, *, include_done: bool = True) -> bytes:
    f1 = {
        "id": "chatcmpl-txt",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
    }
    f2 = {
        "id": "chatcmpl-txt",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    parts = [
        f"data: {json.dumps(f1, ensure_ascii=False)}\n\n",
        f"data: {json.dumps(f2, ensure_ascii=False)}\n\n",
    ]
    if include_done:
        parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8")


def _sse_empty_error() -> bytes:
    return (
        b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame"}}\n\n'
        b"data: [DONE]\n\n"
    )


def _json_tool_call(tool_name: str, call_id: str = "call_j1", args: str = '{"path":"a.txt"}') -> bytes:
    obj = {
        "id": "chatcmpl-jtc",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": args},
                }],
            },
            "finish_reason": "tool_calls",
        }],
    }
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _json_text(text: str) -> bytes:
    obj = {
        "id": "chatcmpl-jtxt",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
    }
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _extract_downstream_tool_names(raw_body: bytes, content_type: str) -> list[str]:
    names: list[str] = []
    if "text/event-stream" in content_type.lower():
        for line in raw_body.decode("utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload = s[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                ev = json.loads(payload)
            except ValueError:
                continue
            for ch in ev.get("choices") or []:
                delta = ch.get("delta") if isinstance(ch, dict) else None
                if isinstance(delta, dict):
                    for tc in delta.get("tool_calls") or []:
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        if isinstance(fn, dict) and fn.get("name"):
                            names.append(str(fn["name"]))
    else:
        try:
            obj = json.loads(raw_body.decode("utf-8", errors="replace"))
            for ch in obj.get("choices") or []:
                msg = ch.get("message") if isinstance(ch, dict) else None
                if isinstance(msg, dict):
                    for tc in msg.get("tool_calls") or []:
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        if isinstance(fn, dict) and fn.get("name"):
                            names.append(str(fn["name"]))
        except ValueError:
            pass
    return names


class _VirtualClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = float(start)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += float(delta)

    def set(self, val: float) -> None:
        self.now = float(val)

    def sleep(self, sec: float) -> None:
        s = float(sec)
        self.sleeps.append(s)
        self.now += s


def _run_case(
    relay_mod,
    req_payload: dict[str, Any],
    outcomes: list[Any],
    *,
    guard_mode: str = "observe",
    upstream_timeout_sec: float = 600.0,
    transient_retry_delay_sec: float = 1.5,
    clock: _VirtualClock | None = None,
    advance_on_first_call: float = 0.0,
) -> dict[str, Any]:
    body_bytes = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    call_times: list[float] = []
    call_timeouts: list[Any] = []
    headers_sent_at_calls: list[int] = []

    orig_sleep = relay_mod.time.sleep
    if clock is not None:
        relay_mod.time.sleep = clock.sleep

    try:
        with tempfile.TemporaryDirectory() as td:
            obs_path = Path(td) / "observe.jsonl"
            cfg = relay_mod.RelayConfig(
                upstream="http://127.0.0.1:8083",
                api_key="test-key",
                admin_token="test-admin",
                upstream_timeout_sec=upstream_timeout_sec,
                transient_retry_delay_sec=transient_retry_delay_sec,
                budget_mode="off",
                guard_mode=guard_mode,
                anchor=False,
                observability_log_path=obs_path,
            )
            state = relay_mod.RelayState()
            obs_logger = relay_mod.ObserveLogger(obs_path)
            coord = relay_mod.ResetCoordinator()

            def fake_http_open(req, timeout=None):
                idx = len(call_times)
                t_emit = clock.monotonic() if clock is not None else 0.0
                call_times.append(round(t_emit, 4))
                call_timeouts.append(timeout)
                if idx == 0 and clock is not None and advance_on_first_call > 0:
                    clock.advance(advance_on_first_call)
                outcome = outcomes[min(idx, len(outcomes) - 1)]
                if callable(outcome):
                    outcome = outcome(idx, req, timeout)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

            handler_cls = relay_mod.make_relay_handler(
                config=cfg,
                reset_coordinator=coord,
                probe_fn=lambda h, p, t: True,
                http_open=fake_http_open,
                observe_logger=obs_logger,
                relay_state=state,
            )
            if clock is not None:
                handler_cls.monotonic_fn = staticmethod(clock.monotonic)

            h = handler_cls.__new__(handler_cls)
            h.command = "POST"
            h.path = "/v1/chat/completions"
            h.request_version = "HTTP/1.1"
            h.requestline = "POST /v1/chat/completions HTTP/1.1"
            hdrs = _FakeHeaders()
            hdrs["Host"] = "127.0.0.1:8084"
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(body_bytes))
            h.headers = hdrs
            h.rfile = io.BytesIO(body_bytes)
            h.wfile = io.BytesIO()
            h.client_address = ("127.0.0.1", 55555)
            h.server = None

            orig_end_headers = h.end_headers

            def tracked_end_headers():
                headers_sent_at_calls.append(len(call_times))
                return orig_end_headers()

            h.end_headers = tracked_end_headers
            h._forward()

            raw_http = h.wfile.getvalue()
            head_part, _, body_part = raw_http.partition(b"\r\n\r\n")
            first_line = head_part.splitlines()[0].decode("latin1") if head_part else ""
            resp_status = int(first_line.split(" ")[1]) if len(first_line.split(" ")) >= 2 else 0
            resp_ct = ""
            for hl in head_part.splitlines()[1:]:
                dec = hl.decode("latin1")
                if dec.lower().startswith("content-type:"):
                    resp_ct = dec.split(":", 1)[1].strip()
            logs = [json.loads(l) for l in obs_path.read_text(encoding="utf-8").splitlines() if l.strip()] if obs_path.is_file() else []
            final_log = [l for l in logs if l.get("final") is True]
            final_ev = final_log[-1] if final_log else (logs[-1] if logs else {})
            downstream_tools = _extract_downstream_tool_names(body_part, resp_ct)
            post_header_calls = (len(call_times) - headers_sent_at_calls[0]) if headers_sent_at_calls else 0
            return {
                "http_status": resp_status,
                "content_type": resp_ct,
                "body_text": body_part.decode("utf-8", errors="replace"),
                "downstream_tool_names": downstream_tools,
                "upstream_calls": len(call_times),
                "call_times": call_times,
                "call_timeouts": call_timeouts,
                "post_header_calls": post_header_calls,
                "final_result_class": final_ev.get("result_class"),
                "final_guard_action": final_ev.get("guard_action"),
                "final_guard_signal": final_ev.get("guard_signal"),
                "final_attempt": final_ev.get("attempt"),
                "final_stop_reason": final_ev.get("stop_reason"),
                "sleeps": list(clock.sleeps) if clock is not None else [],
                "log_count": len(logs),
            }
    finally:
        relay_mod.time.sleep = orig_sleep


def run_all() -> dict[str, Any]:
    relay_mod = _load_mod("local-relay.py", "local_relay_supp")
    tools = _dual_tools()
    base_msg = [{"role": "user", "content": "请读取 a.txt"}]
    checks: list[dict[str, Any]] = []

    def rec(cid: str, group: str, passed: bool, detail: dict[str, Any]) -> None:
        checks.append({"id": cid, "group": group, "passed": bool(passed), "detail": detail})

    # 1. observe + required + valid read_file (stream) -> 200 ok
    r1 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "required", "messages": base_msg},
        [_FakeUpstreamResp(200, _sse_tool_call("read_file"))],
    )
    rec("supp_01_observe_required_valid_stream", "mandatory_tool",
        r1["http_status"] == 200 and r1["downstream_tool_names"] == ["read_file"] and r1["final_result_class"] == "ok",
        {k: r1[k] for k in ("http_status", "downstream_tool_names", "final_result_class", "final_guard_action", "upstream_calls")})

    # 2. observe + named(read_file) + valid read_file (stream) -> 200 ok
    r2 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools,
         "tool_choice": {"type": "function", "function": {"name": "read_file"}}, "messages": base_msg},
        [_FakeUpstreamResp(200, _sse_tool_call("read_file"))],
    )
    rec("supp_02_observe_named_valid_stream", "mandatory_tool",
        r2["http_status"] == 200 and r2["downstream_tool_names"] == ["read_file"] and r2["final_result_class"] == "ok",
        {k: r2[k] for k in ("http_status", "downstream_tool_names", "final_result_class", "final_guard_action", "upstream_calls")})

    # 3. observe + required + plain text (stream) -> 422, no plain text delivered, contract error
    r3 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "required", "messages": base_msg},
        [_FakeUpstreamResp(200, _sse_text("这是直接给你的普通文字回答。"))],
    )
    rec("supp_03_observe_required_plain_text_stream", "mandatory_tool",
        r3["http_status"] == 422 and "普通文字回答" not in r3["body_text"] and r3["final_result_class"] != "ok" and r3["upstream_calls"] == 1,
        {k: r3[k] for k in ("http_status", "downstream_tool_names", "final_result_class", "final_guard_action", "upstream_calls")})

    # 4. observe + required + plain text (JSON) -> 422, no plain text delivered, contract error
    r4 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": False, "tools": tools, "tool_choice": "required", "messages": base_msg},
        [_FakeUpstreamResp(200, _json_text("这是直接给你的普通文字回答。"), "application/json")],
    )
    rec("supp_04_observe_required_plain_text_json", "mandatory_tool",
        r4["http_status"] == 422 and "普通文字回答" not in r4["body_text"] and r4["final_result_class"] != "ok" and r4["upstream_calls"] == 1,
        {k: r4[k] for k in ("http_status", "downstream_tool_names", "final_result_class", "final_guard_action", "upstream_calls")})

    # 5. observe + named(read_file) + declared list_dir (stream) -> 422, list_dir NOT delivered, contract error
    r5 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools,
         "tool_choice": {"type": "function", "function": {"name": "read_file"}}, "messages": base_msg},
        [_FakeUpstreamResp(200, _sse_tool_call("list_dir"))],
    )
    rec("supp_05_observe_named_wrong_tool_stream", "mandatory_tool",
        r5["http_status"] == 422 and "list_dir" not in r5["body_text"] and r5["downstream_tool_names"] == [] and r5["final_result_class"] != "ok" and r5["upstream_calls"] == 1,
        {k: r5[k] for k in ("http_status", "downstream_tool_names", "final_result_class", "final_guard_action", "upstream_calls")})

    # 6. observe + named(read_file) + declared list_dir (JSON) -> 422, list_dir NOT delivered, contract error
    r6 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": False, "tools": tools,
         "tool_choice": {"type": "function", "function": {"name": "read_file"}}, "messages": base_msg},
        [_FakeUpstreamResp(200, _json_tool_call("list_dir"), "application/json")],
    )
    rec("supp_06_observe_named_wrong_tool_json", "mandatory_tool",
        r6["http_status"] == 422 and "list_dir" not in r6["body_text"] and r6["downstream_tool_names"] == [] and r6["final_result_class"] != "ok" and r6["upstream_calls"] == 1,
        {k: r6[k] for k in ("http_status", "downstream_tool_names", "final_result_class", "final_guard_action", "upstream_calls")})

    # 7. observe + auto + SSE truncated without [DONE] -> not ok, not pass, no retry, no synthetic [DONE]
    r7 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "auto", "messages": base_msg},
        [_FakeUpstreamResp(200, _sse_text("前半段正文已发出", include_done=False))],
    )
    rec("supp_07_sse_truncated_missing_done", "sse_truncation",
        r7["upstream_calls"] == 1
        and "[DONE]" not in r7["body_text"]
        and r7["final_result_class"] not in ("ok", "ok_fallback")
        and r7["final_guard_action"] != "pass",
        {
            "http_status": r7["http_status"],
            "upstream_calls": r7["upstream_calls"],
            "has_synthetic_done": "[DONE]" in r7["body_text"],
            "final_result_class": r7["final_result_class"],
            "final_guard_action": r7["final_guard_action"],
            "final_stop_reason": r7["final_stop_reason"],
        })

    # 8. virtual clock 600s deadline, transient 502 at 599.75s + 1.50s sleep -> must NOT send 2nd call at 601.25s
    clk8 = _VirtualClock(0.0)
    r8 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "auto", "messages": base_msg},
        [
            _make_http_error(502, b'{"error":{"message":"upstream returned no content frame"}}'),
            _FakeUpstreamResp(200, _sse_text("should never be called")),
        ],
        upstream_timeout_sec=600.0,
        transient_retry_delay_sec=1.50,
        clock=clk8,
        advance_on_first_call=599.75,
    )
    rec("supp_08_deadline_after_502_backoff", "deadline",
        r8["upstream_calls"] == 1 and r8["final_attempt"] == 1 and all(t < 600.0 for t in r8["call_times"]),
        {
            "http_status": r8["http_status"],
            "upstream_calls": r8["upstream_calls"],
            "call_times": r8["call_times"],
            "call_timeouts": r8["call_timeouts"],
            "sleeps": r8["sleeps"],
            "final_attempt": r8["final_attempt"],
            "final_result_class": r8["final_result_class"],
            "final_stop_reason": r8["final_stop_reason"],
        })

    # 9. virtual clock 600s deadline, SSE empty error at 599.75s + 1.00s sleep -> must NOT send 2nd call at 600.75s
    clk9 = _VirtualClock(0.0)
    r9 = _run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "auto", "messages": base_msg},
        [
            _FakeUpstreamResp(200, _sse_empty_error()),
            _FakeUpstreamResp(200, _json_text("should never be called"), "application/json"),
        ],
        upstream_timeout_sec=600.0,
        transient_retry_delay_sec=1.50,
        clock=clk9,
        advance_on_first_call=599.75,
    )
    rec("supp_09_deadline_after_sse_empty_backoff", "deadline",
        r9["upstream_calls"] == 1 and r9["final_attempt"] == 1 and all(t < 600.0 for t in r9["call_times"]),
        {
            "http_status": r9["http_status"],
            "upstream_calls": r9["upstream_calls"],
            "call_times": r9["call_times"],
            "call_timeouts": r9["call_timeouts"],
            "sleeps": r9["sleeps"],
            "final_attempt": r9["final_attempt"],
            "final_result_class": r9["final_result_class"],
            "final_stop_reason": r9["final_stop_reason"],
        })

    passed_count = sum(1 for c in checks if c["passed"])
    return {
        "schema": "recheck_v21_supp_local/1.0",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "total": len(checks),
        "passed": passed_count,
        "failed": len(checks) - passed_count,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local 9-item supplementary recheck for v2.1 hotfix.")
    parser.add_argument("--out", default=None, help="Optional JSON output path")
    ns = parser.parse_args(argv)
    res = run_all()
    txt = json.dumps(res, ensure_ascii=False, indent=2)
    if ns.out:
        Path(ns.out).write_text(txt + "\n", encoding="utf-8")
    print(txt)
    return 0 if res["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
