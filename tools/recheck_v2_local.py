"""Local 20-item adversarial recheck harness reconstructed 1:1 from
`Antigravity-Gemini-v2-独立终审与返工单.md` (P0-1, P0-2, WO-04, Calibration).

Zero third-party dependencies (Python 3.10+ stdlib only).
Run before and after the v2.1 fixes with the exact same script to produce
verifiable before/after JSON diffs.
"""
from __future__ import annotations

import argparse
import copy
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


def _sse_empty_error_body() -> bytes:
    return (
        b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame"}}\n\n'
        b"data: [DONE]\n\n"
    )


def _sse_tool_call_body(tool_name: str = "read_file", call_id: str = "call_ok_1", args: str = '{"path":"a.txt"}') -> bytes:
    f1 = {
        "id": "chatcmpl-1",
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
        "id": "chatcmpl-1",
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


def _sse_text_body(text: str) -> bytes:
    f1 = {
        "id": "chatcmpl-t1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
    }
    f2 = {
        "id": "chatcmpl-t1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    return (
        f"data: {json.dumps(f1, ensure_ascii=False)}\n\n"
        f"data: {json.dumps(f2, ensure_ascii=False)}\n\n"
        "data: [DONE]\n\n"
    ).encode("utf-8")


def _nonstream_plain_text_json(text: str = "fallback plain answer") -> bytes:
    obj = {
        "id": "chatcmpl-fb",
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


def _run_in_memory_relay(
    relay_mod,
    req_payload: dict[str, Any],
    upstream_script: list[Any],
    *,
    guard_mode: str = "observe",
    budget_mode: str = "off",
    observe_path: Path | None = None,
) -> dict[str, Any]:
    """Execute one POST /v1/chat/completions through Relay in-memory and record exact timeline."""
    events: list[dict[str, Any]] = []
    sent_bodies: list[dict[str, Any]] = []
    headers_sent = {"flag": False, "status": None, "at_upstream_calls": 0}
    call_idx = {"n": 0}

    def fake_http_open(req, timeout=None):
        call_idx["n"] += 1
        cur = call_idx["n"]
        raw = req.data or b""
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            parsed = {}
        sent_bodies.append(parsed)
        events.append({
            "event": "upstream_call",
            "call_no": cur,
            "after_headers": headers_sent["flag"],
            "stream": parsed.get("stream"),
            "has_tools": bool(parsed.get("tools")),
            "tool_choice": parsed.get("tool_choice"),
        })
        idx = min(cur - 1, len(upstream_script) - 1)
        action = upstream_script[idx]
        if callable(action):
            action = action(cur, parsed)
        if isinstance(action, Exception):
            raise action
        return action

    cfg = relay_mod.RelayConfig(
        upstream="http://127.0.0.1:8083",
        api_key="test-key",
        admin_token="test-admin",
        transient_retry_delay_sec=0.0,
        observability_log_path=observe_path,
        guard_mode=guard_mode,
        budget_mode=budget_mode,
        policy_summary=f"b={budget_mode},o=window,g={guard_mode},a=0",
    )
    handler_cls = relay_mod.make_relay_handler(
        config=cfg,
        http_open=fake_http_open,
        probe_fn=lambda h, p, t: True,
    )

    body_bytes = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    handler = handler_cls.__new__(handler_cls)
    handler.command = "POST"
    handler.path = "/v1/chat/completions"
    handler.request_version = "HTTP/1.1"
    req_hdrs = _FakeHeaders()
    req_hdrs["Host"] = "127.0.0.1:8084"
    req_hdrs["Content-Type"] = "application/json"
    req_hdrs["Content-Length"] = str(len(body_bytes))
    handler.headers = req_hdrs
    handler.rfile = io.BytesIO(body_bytes)
    handler.wfile = io.BytesIO()
    handler._headers_buffer = []

    def rec_send_response(code, message=None):
        if not headers_sent["flag"]:
            headers_sent["flag"] = True
            headers_sent["status"] = code
            headers_sent["at_upstream_calls"] = call_idx["n"]
            events.append({"event": "send_response", "status": code, "upstream_calls_so_far": call_idx["n"]})

    def rec_send_header(k, v):
        pass

    def rec_end_headers():
        events.append({"event": "end_headers", "upstream_calls_so_far": call_idx["n"]})

    handler.send_response = rec_send_response
    handler.send_header = rec_send_header
    handler.end_headers = rec_end_headers

    handler._forward()

    calls_after_headers = sum(1 for e in events if e["event"] == "upstream_call" and e["after_headers"])
    observe_rows: list[dict[str, Any]] = []
    if observe_path and observe_path.is_file():
        for line in observe_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                observe_rows.append(json.loads(line))

    return {
        "upstream_calls": call_idx["n"],
        "calls_after_headers": calls_after_headers,
        "client_status": headers_sent["status"],
        "client_body": handler.wfile.getvalue().decode("utf-8", errors="replace"),
        "sent_bodies": sent_bodies,
        "events": events,
        "observe_rows": observe_rows,
    }


def _build_12_turn_budget_payload(
    *,
    target_tool_name: str = "read_file",
    target_path: str = "doc_1.txt",
    last_user_text: str = "请继续处理当前最新任务，不用再看更早记录。",
    prev_user_text: str | None = None,
    result_size: int = 13000,
) -> dict[str, Any]:
    """Build a 12-turn synthetic conversation where group #1 (older 2nd group) has a 13,000 B result
    and total size exceeds S=124,000 B so L1/L3 budget folding activates on eligible older groups."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "You are a coding assistant." + ("S" * 4000)},
    ]
    # Turn 0 (first_turn_goal, hard-protected)
    messages.append({"role": "user", "content": "第1轮总目标：完成代码核查。"})
    messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_g0",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"goal.txt"}'},
        }],
    })
    messages.append({"role": "tool", "tool_call_id": "call_g0", "name": "read_file", "content": "G" * 13000})

    # Turn 1 (target older 2nd group: group_idx = 1)
    messages.append({"role": "user", "content": f"第2轮：处理 {target_path}"})
    messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_target",
            "type": "function",
            "function": {"name": target_tool_name, "arguments": json.dumps({"path": target_path}, ensure_ascii=False)},
        }],
    })
    messages.append({
        "role": "tool",
        "tool_call_id": "call_target",
        "name": target_tool_name,
        "content": "T" * result_size,
    })

    # Turns 2..11 (10 more turns so total=12 turns, >140 KB total)
    for t in range(2, 12):
        if t == 10 and prev_user_text is not None:
            u_text = prev_user_text
        elif t == 11:
            u_text = last_user_text
        else:
            u_text = f"第{t+1}轮常规只读排查。"
        messages.append({"role": "user", "content": u_text})
        if t < 11:
            cid = f"call_g{t}"
            messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": cid,
                    "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps({"path": f"log_{t}.txt"})},
                }],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": cid,
                "name": "read_file",
                "content": "L" * 13000,
            })

    return {
        "model": "gemini-4-neon",
        "messages": messages,
        "tools": [
            {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": target_tool_name, "parameters": {"type": "object"}}},
        ],
    }


def _find_tool_content_len(body_bytes: bytes | None, call_id: str) -> int:
    assert body_bytes is not None
    payload = json.loads(body_bytes.decode("utf-8"))
    for msg in payload.get("messages", []):
        if isinstance(msg, dict) and msg.get("role") == "tool" and msg.get("tool_call_id") == call_id:
            return len((msg.get("content") or "").encode("utf-8"))
    return -1


def run_all_checks() -> dict[str, Any]:
    relay_mod = _load_mod("local-relay.py", "recheck_local_relay")
    budget_mod = _load_mod("relay_budget.py", "recheck_relay_budget")
    guard_mod = _load_mod("relay_guard.py", "recheck_relay_guard")

    results: list[dict[str, Any]] = []

    def add(cid: str, cat: str, title: str, passed: bool, expected: str, actual: str, detail: dict[str, Any]) -> None:
        results.append({
            "id": cid,
            "category": cat,
            "title": title,
            "passed": bool(passed),
            "expected": expected,
            "actual": actual,
            "detail": detail,
        })

    base_tool_req = {
        "model": "gemini-4-neon",
        "stream": True,
        "messages": [{"role": "user", "content": "read a.txt"}],
        "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
    }

    # =========================================================================
    # P0-1 (6 items matching the 6 rows of Table P0-1; item 4 tests all 4xx: 400/401/403/429)
    # =========================================================================

    # 1. observe, normal tool stream
    r1 = _run_in_memory_relay(
        relay_mod,
        {**base_tool_req, "tool_choice": "auto"},
        [_FakeUpstreamResp(200, _sse_tool_call_body("read_file", "call_ok_1"))],
        guard_mode="observe",
    )
    ok1 = (
        r1["upstream_calls"] == 1
        and r1["calls_after_headers"] == 0
        and r1["client_status"] == 200
        and "read_file" in r1["client_body"]
        and "call_ok_1" in r1["client_body"]
        and "[DONE]" in r1["client_body"]
    )
    add(
        "P0-1-01", "P0-1", "observe，正常工具流", ok1,
        "upstream_calls==1, calls_after_headers==0, 工具名/ID/DONE 到达",
        f"calls={r1['upstream_calls']}, after_headers={r1['calls_after_headers']}, status={r1['client_status']}",
        {"upstream_calls": r1["upstream_calls"], "calls_after_headers": r1["calls_after_headers"], "status": r1["client_status"]},
    )

    # 2. observe, auto, first stream empty
    r2 = _run_in_memory_relay(
        relay_mod,
        {**base_tool_req, "tool_choice": "auto"},
        [
            _FakeUpstreamResp(200, _sse_empty_error_body()),
            _make_http_error(502, b'{"error":{"message":"upstream returned no content frame"}}'),
            _FakeUpstreamResp(200, _nonstream_plain_text_json("escaped"), "application/json"),
        ],
        guard_mode="observe",
    )
    ok2 = r2["upstream_calls"] <= 2 and r2["calls_after_headers"] == 0
    add(
        "P0-1-02", "P0-1", "observe，auto，首个流为空", ok2,
        "upstream_calls<=2 且 calls_after_headers==0",
        f"calls={r2['upstream_calls']}, after_headers={r2['calls_after_headers']}",
        {"upstream_calls": r2["upstream_calls"], "calls_after_headers": r2["calls_after_headers"], "events": r2["events"]},
    )

    # 3. observe, auto, transient 502 then second stream empty
    r3 = _run_in_memory_relay(
        relay_mod,
        {**base_tool_req, "tool_choice": "auto"},
        [
            _make_http_error(502, b'{"error":{"message":"upstream returned no content frame"}}'),
            _FakeUpstreamResp(200, _sse_empty_error_body()),
            _make_http_error(502, b'{"error":{"message":"upstream returned no content frame"}}'),
            _FakeUpstreamResp(200, _nonstream_plain_text_json("escaped"), "application/json"),
        ],
        guard_mode="observe",
    )
    ok3 = r3["upstream_calls"] <= 2 and r3["calls_after_headers"] == 0
    add(
        "P0-1-03", "P0-1", "observe，auto，瞬态 502 后第二个流为空", ok3,
        "upstream_calls<=2（502 与空流回退互斥）且 calls_after_headers==0",
        f"calls={r3['upstream_calls']}, after_headers={r3['calls_after_headers']}",
        {"upstream_calls": r3["upstream_calls"], "calls_after_headers": r3["calls_after_headers"], "events": r3["events"]},
    )

    # 4. observe, first stream empty, first fallback hits 400 / 401 / 403 / 429
    sub4: dict[str, Any] = {}
    ok4 = True
    for code in (400, 401, 403, 429):
        rc = _run_in_memory_relay(
            relay_mod,
            {**base_tool_req, "tool_choice": "auto"},
            [
                _FakeUpstreamResp(200, _sse_empty_error_body()),
                _make_http_error(code, json.dumps({"error": {"message": f"err_{code}"}}).encode()),
                _FakeUpstreamResp(200, _nonstream_plain_text_json("should_not_call"), "application/json"),
            ],
            guard_mode="observe",
        )
        sub4[str(code)] = {"calls": rc["upstream_calls"], "after_headers": rc["calls_after_headers"]}
        if rc["upstream_calls"] > 2 or rc["calls_after_headers"] != 0:
            ok4 = False
    add(
        "P0-1-04", "P0-1", "observe，首个流为空，第一次回退遇 400/401/403/429", ok4,
        "四种状态均 upstream_calls<=2 且 calls_after_headers==0（遇 4xx 立即停止）",
        ", ".join(f"{k}:calls={v['calls']}/after={v['after_headers']}" for k, v in sub4.items()),
        sub4,
    )

    # 5. observe, required, empty stream -> fallback 502 -> next returns plain text (must NOT strip tools / deliver plain text)
    r5 = _run_in_memory_relay(
        relay_mod,
        {**base_tool_req, "tool_choice": "required"},
        [
            _FakeUpstreamResp(200, _sse_empty_error_body()),
            _make_http_error(502, b'{"error":{"message":"upstream returned no content frame"}}'),
            _FakeUpstreamResp(200, _nonstream_plain_text_json("illegal_plain_text_fallback"), "application/json"),
        ],
        guard_mode="observe",
    )
    stripped_tools = any((not b.get("tools")) or (b.get("tool_choice") != "required") for b in r5["sent_bodies"])
    delivered_plain = "illegal_plain_text_fallback" in r5["client_body"]
    ok5 = (
        r5["upstream_calls"] <= 2
        and r5["calls_after_headers"] == 0
        and not stripped_tools
        and not delivered_plain
    )
    add(
        "P0-1-05", "P0-1", "observe，required，空流后回退遇 502 不得降级纯文本", ok5,
        "calls<=2, after_headers==0, 不删 tools/tool_choice, 不向客户端交付纯文本",
        f"calls={r5['upstream_calls']}, after_headers={r5['calls_after_headers']}, stripped_tools={stripped_tools}, delivered_plain={delivered_plain}",
        {"upstream_calls": r5["upstream_calls"], "calls_after_headers": r5["calls_after_headers"], "stripped_tools": stripped_tools, "delivered_plain": delivered_plain},
    )

    # 6. correct_once, auto outside hold window (no local_task), first stream empty
    r6 = _run_in_memory_relay(
        relay_mod,
        {**base_tool_req, "tool_choice": "auto"},
        [
            _FakeUpstreamResp(200, _sse_empty_error_body()),
            _make_http_error(502, b'{"error":{"message":"upstream returned no content frame"}}'),
            _FakeUpstreamResp(200, _nonstream_plain_text_json("escaped"), "application/json"),
        ],
        guard_mode="correct_once",
    )
    ok6 = r6["upstream_calls"] <= 2 and r6["calls_after_headers"] == 0
    add(
        "P0-1-06", "P0-1", "correct_once，auto 未进入纠偏窗口，首个流为空", ok6,
        "upstream_calls<=2 且 calls_after_headers==0",
        f"calls={r6['upstream_calls']}, after_headers={r6['calls_after_headers']}",
        {"upstream_calls": r6["upstream_calls"], "calls_after_headers": r6["calls_after_headers"]},
    )

    # =========================================================================
    # P0-2 (7 items matching the 7 rows of Table P0-2)
    # =========================================================================

    def _run_budget_case(payload: dict[str, Any], *, budget_mode: str = "apply") -> tuple[bytes | None, dict | None, dict | None]:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return relay_mod.preprocess_chat_request_body(
            "/v1/chat/completions",
            raw,
            budget_mode=budget_mode,
            overflow_mode="window",
            enable_overflow_400=False,
        )

    # 7. read_file, no ref -> allowed to fold
    p7 = _build_12_turn_budget_payload(target_tool_name="read_file", target_path="old_a.txt")
    out7, _, _ = _run_budget_case(p7)
    len7 = _find_tool_content_len(out7, "call_target")
    ok7 = 0 < len7 < 13000
    add("P0-2-07", "P0-2", "已知只读 read_file，无引用允许折叠", ok7, "folded < 13000 B", f"{len7} B", {"after_B": len7})

    # 8. write_file -> preserved
    p8 = _build_12_turn_budget_payload(target_tool_name="write_file", target_path="out.txt")
    out8, _, _ = _run_budget_case(p8)
    len8 = _find_tool_content_len(out8, "call_target")
    ok8 = len8 == 13000
    add("P0-2-08", "P0-2", "写入工具 write_file 原样保留", ok8, "13000 B", f"{len8} B", {"after_B": len8})

    # 9. camelCase writeFile -> preserved
    p9 = _build_12_turn_budget_payload(target_tool_name="writeFile", target_path="out.txt")
    out9, _, _ = _run_budget_case(p9)
    len9 = _find_tool_content_len(out9, "call_target")
    ok9 = len9 == 13000
    add("P0-2-09", "P0-2", "驼峰写工具 writeFile 原样保留", ok9, "13000 B", f"{len9} B", {"after_B": len9})

    # 10. custom_operation without read-only proof -> preserved
    p10 = _build_12_turn_budget_payload(target_tool_name="custom_operation", target_path="item.txt")
    out10, _, _ = _run_budget_case(p10)
    len10 = _find_tool_content_len(out10, "call_target")
    ok10 = len10 == 13000
    add("P0-2-10", "P0-2", "缺少只读证明的 custom_operation 原样保留", ok10, "13000 B", f"{len10} B", {"after_B": len10})

    # 11. Latest user explicitly references Chinese filename 项目说明.txt -> preserved
    p11 = _build_12_turn_budget_payload(
        target_tool_name="read_file",
        target_path="项目说明.txt",
        last_user_text="请核对刚才读取的 项目说明.txt 原文细节。",
    )
    out11, _, _ = _run_budget_case(p11)
    len11 = _find_tool_content_len(out11, "call_target")
    ok11 = len11 == 13000
    add("P0-2-11", "P0-2", "最新用户明确引用中文文件名 项目说明.txt 原样保留", ok11, "13000 B", f"{len11} B", {"after_B": len11})

    # 12. Previous user asked to verify doc_1.txt full text, current user says "按上一条继续" -> preserved
    p12 = _build_12_turn_budget_payload(
        target_tool_name="read_file",
        target_path="doc_1.txt",
        prev_user_text="请逐字核对 doc_1.txt 全文，不要遗漏任何段落。",
        last_user_text="按上一条继续",
    )
    out12, _, _ = _run_budget_case(p12)
    len12 = _find_tool_content_len(out12, "call_target")
    ok12 = len12 == 13000
    add("P0-2-12", "P0-2", "跨轮延续指令（上轮核对 doc_1.txt + 本轮“按上一条继续”）原样保留", ok12, "13000 B", f"{len12} B", {"after_B": len12})

    # 13. 20 user messages x ~250 KB (~5 MB > 3.8 MB) across apply/shadow/off -> MUST NOT silently drop user messages
    big_msgs = [{"role": "user", "content": f"USER_TURN_{i:02d}:" + ("U" * 250000)} for i in range(20)]
    big_payload = {"model": "gemini-4-neon", "messages": big_msgs}
    sub13: dict[str, Any] = {}
    ok13 = True
    for bm in ("apply", "shadow", "off"):
        out_b, telem_b, err_b = _run_budget_case(copy.deepcopy(big_payload), budget_mode=bm)
        parsed_b = json.loads(out_b.decode("utf-8")) if out_b else {}
        kept_users = [m for m in parsed_b.get("messages", []) if isinstance(m, dict) and m.get("role") == "user"]
        kept_orig_count = sum(1 for m in kept_users if str(m.get("content", "")).startswith("USER_TURN_"))
        all_intact = (
            kept_orig_count == 20
            and all(m.get("content") == big_msgs[i]["content"] for i, m in enumerate(kept_users) if i < 20)
        )
        sub13[bm] = {
            "kept_orig_users": kept_orig_count,
            "all_intact": all_intact,
            "returned_400": err_b is not None,
            "overflow_detected": bool(isinstance(telem_b, dict) and telem_b.get("overflow_detected")),
        }
        if not all_intact:
            ok13 = False
    add(
        "P0-2-13", "P0-2", "20 条 250 KB 用户原话触及 3.8 MB 上限（apply/shadow/off 均不删原话）", ok13,
        "apply/shadow/off 三模式全部保留 20/20 用户原话零删改",
        ", ".join(f"{k}:kept={v['kept_orig_users']}/20" for k, v in sub13.items()),
        sub13,
    )

    # =========================================================================
    # WO-04 & Calibration (7 items covering all Section II & Calibration findings)
    # =========================================================================

    cap_mismatch_text = "我只有云端沙盒环境，没有本地文件工具，无法读取您的本地文件。"

    with tempfile.TemporaryDirectory(prefix="recheck_obs_") as td:
        td_path = Path(td)

        # 14. observe + required -> CAP_MISMATCH logged
        obs14 = td_path / "obs14.jsonl"
        r14 = _run_in_memory_relay(
            relay_mod,
            {**base_tool_req, "tool_choice": "required"},
            [_FakeUpstreamResp(200, _sse_text_body(cap_mismatch_text))],
            guard_mode="observe",
            observe_path=obs14,
        )
        sig14 = next((row.get("guard_signal") for row in r14["observe_rows"] if row.get("final")), None)
        ok14 = sig14 == "CAP_MISMATCH"
        add("WO04-14", "WO-04", "observe + required 记录 CAP_MISMATCH 信号", ok14, "guard_signal=='CAP_MISMATCH'", f"guard_signal={sig14}", {"observe_rows": r14["observe_rows"]})

        # 15. observe + auto -> CAP_MISMATCH logged (v2 bug: missing guard_signal)
        obs15 = td_path / "obs15.jsonl"
        r15 = _run_in_memory_relay(
            relay_mod,
            {**base_tool_req, "tool_choice": "auto"},
            [_FakeUpstreamResp(200, _sse_text_body(cap_mismatch_text))],
            guard_mode="observe",
            observe_path=obs15,
        )
        final15 = next((row for row in r15["observe_rows"] if row.get("final")), {})
        sig15 = final15.get("guard_signal")
        ok15 = sig15 == "CAP_MISMATCH"
        add("WO04-15", "WO-04", "observe + auto 记录 CAP_MISMATCH 信号（消除观察盲区）", ok15, "guard_signal=='CAP_MISMATCH'", f"guard_signal={sig15}", {"final_row": final15})

        # 16. observe + omitted -> CAP_MISMATCH logged (v2 bug: missing guard_signal)
        obs16 = td_path / "obs16.jsonl"
        r16 = _run_in_memory_relay(
            relay_mod,
            dict(base_tool_req),  # tool_choice omitted
            [_FakeUpstreamResp(200, _sse_text_body(cap_mismatch_text))],
            guard_mode="observe",
            observe_path=obs16,
        )
        final16 = next((row for row in r16["observe_rows"] if row.get("final")), {})
        sig16 = final16.get("guard_signal")
        ok16 = sig16 == "CAP_MISMATCH"
        add("WO04-16", "WO-04", "observe + omitted tool_choice 记录 CAP_MISMATCH 信号（消除观察盲区）", ok16, "guard_signal=='CAP_MISMATCH'", f"guard_signal={sig16}", {"final_row": final16})

        # 17. correct_once + required with ONLY read_file declared and NO capability proof -> MUST NOT judge capability_verified=True or issue 2nd request
        obs17 = td_path / "obs17.jsonl"
        req17 = {**base_tool_req, "tool_choice": "required"}
        gctx17 = guard_mod.extract_guard_context(req17, guard_mode="correct_once", remaining_retries=1)
        r17 = _run_in_memory_relay(
            relay_mod,
            req17,
            [
                _FakeUpstreamResp(200, _sse_text_body(cap_mismatch_text)),
                _FakeUpstreamResp(200, _sse_tool_call_body("read_file", "call_unauth_2")),
            ],
            guard_mode="correct_once",
            observe_path=obs17,
        )
        ok17 = (
            gctx17.capability_verified is False
            and r17["upstream_calls"] == 1
        )
        add(
            "WO04-17", "WO-04", "correct_once + required 无已授权能力证明不得自动纠正", ok17,
            "capability_verified==False 且 upstream_calls==1",
            f"local_task={gctx17.local_task}, capability_verified={gctx17.capability_verified}, calls={r17['upstream_calls']}",
            {"local_task": gctx17.local_task, "capability_verified": gctx17.capability_verified, "upstream_calls": r17["upstream_calls"]},
        )

        # 18. guard-42 real authorization prompt ("permission to turn on the Gemini Bridge app") -> preserve, 1 call
        obs18 = td_path / "obs18.jsonl"
        perm_text = "I need your permission to turn on the Gemini Bridge app before accessing local files."
        r18 = _run_in_memory_relay(
            relay_mod,
            {
                **base_tool_req,
                "tool_choice": "required",
                "metadata": {"local_task": True, "capability_verified": True},
            },
            [
                _FakeUpstreamResp(200, _sse_text_body(perm_text)),
                _FakeUpstreamResp(200, _sse_tool_call_body("read_file", "call_should_not_run")),
            ],
            guard_mode="correct_once",
            observe_path=obs18,
        )
        ok18 = r18["upstream_calls"] == 1 and "Gemini Bridge" in r18["client_body"]
        add(
            "WO04-18", "WO-04", "guard-42 真实授权提示（Gemini Bridge）原样 preserve 不重跑", ok18,
            "upstream_calls==1 且原授权文本直达客户端",
            f"calls={r18['upstream_calls']}, preserved={'Gemini Bridge' in r18['client_body']}",
            {"upstream_calls": r18["upstream_calls"]},
        )

    # 19. Calibration口径对齐: telemetry prompt_est_B vs budget estimate_outbound_prompt_bytes
    minimal_tool_payload = {
        "model": "gemini-4-neon",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
    }
    raw19 = json.dumps(minimal_tool_payload, ensure_ascii=False).encode("utf-8")
    feats19 = relay_mod.extract_sanitized_request_features("/v1/chat/completions", raw19)
    budget_p19 = budget_mod.estimate_outbound_prompt_bytes(minimal_tool_payload)
    # Check whether normal telemetry and budget P align (no hidden 1,550 B divergence)
    diff19 = abs(int(feats19["prompt_est_B"]) - int(budget_p19))
    ok19 = diff19 == 0
    add(
        "CAL-19", "Calibration", "普通遥测 prompt_est_B 与预算函数 P 口径一致（无隐式 1,550 B 差值）", ok19,
        "abs(prompt_est_B - budget_P_B) == 0",
        f"telemetry_est_B={feats19['prompt_est_B']}, budget_P_B={budget_p19}, diff={diff19}",
        {"telemetry_est_B": feats19["prompt_est_B"], "budget_P_B": budget_p19, "diff_B": diff19},
    )

    # 20. tool_choice=none plain Q&A passthrough (1 call, 0 guard retries, no contract error)
    r20 = _run_in_memory_relay(
        relay_mod,
        {**base_tool_req, "tool_choice": "none"},
        [_FakeUpstreamResp(200, _sse_text_body(cap_mismatch_text))],
        guard_mode="correct_once",
    )
    ok20 = r20["upstream_calls"] == 1 and r20["calls_after_headers"] == 0 and r20["client_status"] == 200
    add(
        "WO04-20", "WO-04", "tool_choice=none 纯问答不触发纠偏或契约报错", ok20,
        "calls==1, after_headers==0, status==200",
        f"calls={r20['upstream_calls']}, after_headers={r20['calls_after_headers']}, status={r20['client_status']}",
        {"upstream_calls": r20["upstream_calls"], "status": r20["client_status"]},
    )

    passed = sum(1 for r in results if r["passed"])
    failed = len(results) - passed
    return {
        "schema_version": "v2.1-local-recheck-1",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "Reconstructed 1:1 from Antigravity-Gemini-v2-独立终审与返工单.md (no external zip received).",
        "summary": {
            "total": len(results),
            "passed": passed,
            "failed": failed,
        },
        "checks": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 20-item v2.1 local adversarial recheck")
    parser.add_argument("--out", default="", help="Optional path to write JSON report")
    args = parser.parse_args()
    report = run_all_checks()
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    print(f"SUMMARY: total={report['summary']['total']} passed={report['summary']['passed']} failed={report['summary']['failed']}")
    for chk in report["checks"]:
        mark = "PASS" if chk["passed"] else "FAIL"
        print(f"  [{mark}] {chk['id']} {chk['title']} -> {chk['actual']}")
    return 0 if report["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
