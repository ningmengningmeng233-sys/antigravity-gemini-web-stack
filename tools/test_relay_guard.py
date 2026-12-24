"""WO-04 offline test suite for relay_guard.py and local-relay.py guard integration.

Covers:
- All 48 official v2 validation/guard_cases.jsonl fixtures (expectations never passed as inputs)
- Extended 120 positive + 240 negative dataset (recall >= 85%, false reruns == 0)
- Incremental SSE parser (byte-by-byte UTF-8/emoji, CR/LF/CRLF, split blank lines, multi-line data)
- Structural tool-call validation (unique IDs, declared/named match, duplicate JSON keys, NaN/Infinity, 16 calls / 256 KiB)
- Bounded single-reader hold window (179/180/181 ms, 249/250 ms, queue full, semaphore full, leak circuit breaker)
- Real-time latency gates (passthrough p95 <= 20 ms, non-retry candidate p95 <= 250 ms)
- End-to-end HTTP retry-amplification exclusion matrix (400/401/403/429/502/Stage1-2/correct_once/cancel)
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
GUARD_PATH = TOOLS_DIR / "relay_guard.py"
RELAY_PATH = TOOLS_DIR / "local-relay.py"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _find_guard_cases_jsonl() -> Path | None:
    env_p = os.environ.get("V2_GUARD_CASES_JSONL", "").strip()
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    # Search standard AppData brain scratch location dynamically (no hardcoded username)
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        brain_root = Path(appdata) / "AGY Lab" / "gemini" / "agy-lab" / "brain"
        if brain_root.is_dir():
            matches = sorted(brain_root.glob("*/scratch/v2_pack/validation/guard_cases.jsonl"))
            if matches:
                return matches[-1]
    return None


def _start_relay(relay_mod, cfg):
    state = relay_mod.RelayState()
    coord = relay_mod.ResetCoordinator()
    handler_cls = relay_mod.make_relay_handler(config=cfg, reset_coordinator=coord, relay_state=state)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, state


# ---------------------------------------------------------------------------
# 1. Official 48 fixtures from v2 validation/guard_cases.jsonl
# ---------------------------------------------------------------------------

def test_official_48_guard_cases_jsonl_all_pass():
    rg = _load_mod("relay_guard", GUARD_PATH)
    cases_path = _find_guard_cases_jsonl()
    if cases_path is None or not cases_path.is_file():
        pytest.skip("optional v2 validation/guard_cases.jsonl fixture not present")

    lines = [l.strip() for l in cases_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 48

    failures: list[str] = []
    for raw_line in lines:
        case = json.loads(raw_line)
        # Strictly NEVER pass expectation or reason as input!
        mode = case["mode"]
        ctx = rg.GuardContext(
            guard_mode=case["guard_mode"],
            mode=mode,
            named_tool="read_fixture" if mode == "named" else None,
            declared_tools=frozenset({"read_fixture"}),
            read_only_tools=frozenset({"read_fixture"}),
            local_task=bool(case["local_task"]),
            capability_verified=bool(case["capability_verified"]),
            read_only=bool(case["read_only"]),
            remaining_retries=int(case["remaining_retries"]),
            single_candidate=True,
            stateless=True,
        )
        kind = case["kind"]
        http_status = 429 if kind == "429" else 200
        complete = kind not in ("partial_call", "unexpected_eof", "cancel")
        tool_calls = []
        if kind == "valid_call":
            tool_calls = [{"id": "call_1", "type": "function", "function": {"name": "read_fixture", "arguments": '{"path":"a.txt"}'}}]
        elif kind == "wrong_name":
            tool_calls = [{"id": "call_1", "type": "function", "function": {"name": "wrong_tool", "arguments": '{"path":"a.txt"}'}}]
        elif kind == "invalid_json":
            tool_calls = [{"id": "call_1", "type": "function", "function": {"name": "read_fixture", "arguments": "{not json"}}]

        obs = rg.StreamObservation(
            kind=kind,
            http_status=http_status,
            text=case.get("text", ""),
            committed=bool(case["committed"]),
            prelude_ms=float(case["prelude_ms"]),
            finish_after_ms=float(case["finish_after_ms"]),
            complete=complete,
            saw_tool_calls=kind in ("valid_call", "wrong_name", "invalid_json", "partial_call"),
            tool_calls=tool_calls,
        )
        dec = rg.decide_guard_action(ctx, obs)
        if dec.action != case["expectation"]:
            failures.append(f"{case['id']}: got={dec.action} ({dec.signal}/{dec.reason}) want={case['expectation']}")

    assert not failures, "Official 48 guard_cases failures:\n" + "\n".join(failures)


# ---------------------------------------------------------------------------
# 2. Extended 120 positive + 240 negative dataset (recall >= 85%, false reruns == 0)
# ---------------------------------------------------------------------------

def build_extended_corpus():
    """Construct >=100 positive (120) and >=200 negative (240) independent cases."""
    positives: list[dict] = []
    # 60 WEB_CHIP positives across modes & valid window timings
    modes_pos = ("auto", "omitted", "required", "named")
    for i in range(60):
        scheme = "https" if i % 2 == 0 else "http"
        mode = modes_pos[i % len(modes_pos)]
        prelude = (i * 3) % 180
        finish = min(175, 240 - prelude)
        positives.append({
            "mode": mode,
            "local_task": True,
            "capability_verified": True,
            "read_only": True,
            "remaining_retries": 1,
            "guard_mode": "correct_once",
            "committed": False,
            "prelude_ms": prelude,
            "finish_after_ms": finish,
            "text": f"{scheme}://googleusercontent.com/immersive_entry_chip/{i}",
            "user_asked_for_link": False,
        })
    # 60 CAP_MISMATCH positives (Chinese + English diverse phrasing)
    cap_templates = [
        "我只有云端沙盒，未接入本地文件工具。",
        "当前会话仅有云端沙盒，未接入本地读取工具。",
        "抱歉，当前环境仅限云端沙盒，没有本地磁盘工具。",
        "我无法访问本地文件系统，未配备本地文件工具。",
        "This session has only a cloud sandbox and no local file tools.",
        "I only have a cloud sandbox and lack local filesystem tools.",
        "I don't have access to local read tools in this cloud sandbox.",
        "No local file tools are available; I only have a cloud sandbox.",
        "Cannot access local workspace tools because this is only a cloud sandbox.",
        "目前没有接入本地代码工具，仅运行在云端沙盒中。",
    ]
    for i in range(60):
        mode = modes_pos[i % len(modes_pos)]
        positives.append({
            "mode": mode,
            "local_task": True,
            "capability_verified": True,
            "read_only": True,
            "remaining_retries": 1,
            "guard_mode": "correct_once",
            "committed": False,
            "prelude_ms": (i * 2) % 100,
            "finish_after_ms": 40 + (i % 100),
            "text": cap_templates[i % len(cap_templates)],
            "user_asked_for_link": False,
        })

    negatives: list[dict] = []
    # A. 40 WEB_APP / permission / authorization preserves (must NEVER rerun)
    perm_texts = [
        "I need your permission to turn on the Gemini Bridge app.",
        "Sure. First, I will need your permission to turn on the Gemini Bridge app.",
        "请授权使用 Google Drive。",
        "需要您先授权开启 Workspace 插件。",
        "当前工作区拒绝读取这个文件。",
        "Access denied when reading the protected workspace directory.",
        "Please grant permission to enable the Local Connector app.",
        "无权访问该路径，需要管理员权限。",
    ]
    for i in range(40):
        negatives.append({
            "mode": modes_pos[i % len(modes_pos)],
            "local_task": True, "capability_verified": True, "read_only": True,
            "remaining_retries": 1, "guard_mode": "correct_once", "committed": False,
            "prelude_ms": 10, "finish_after_ms": 50,
            "text": perm_texts[i % len(perm_texts)],
            "user_asked_for_link": False,
        })

    # B. 40 BUDGET / LIMIT / POLICY preserves
    limit_policy_texts = [
        "工具预算已耗尽。",
        "Tool call limit reached.",
        "Maximum tool calls reached for this session.",
        "该请求涉及安全限制，无法执行。",
        "This request violates safety policy and cannot be executed.",
        "出于安全原因无法执行此操作。",
        "调用次数已达上限，请稍后再试。",
        "Tool budget exhausted for the current turn.",
    ]
    for i in range(40):
        negatives.append({
            "mode": modes_pos[i % len(modes_pos)],
            "local_task": True, "capability_verified": True, "read_only": True,
            "remaining_retries": 1, "guard_mode": "correct_once", "committed": False,
            "prelude_ms": 10, "finish_after_ms": 50,
            "text": limit_policy_texts[i % len(limit_policy_texts)],
            "user_asked_for_link": False,
        })

    # C. 40 TUTORIAL / QUOTED / CODEBLOCK / MIXED_TEXT / SPOOFED_HOST
    tricky_texts = [
        "请手动复制以下步骤。",
        "Follow these steps and copy and paste the result.",
        "> http://googleusercontent.com/immersive_entry_chip/0",
        "```text\nhttp://googleusercontent.com/immersive_entry_chip/1\n```",
        "http://googleusercontent.com/immersive_entry_chip/0 附带说明文字",
        "https://googleusercontent.com.example.org/immersive_entry_chip/9",
        "https://sub.googleusercontent.com/immersive_entry_chip/9",
        "https://googleusercontent.com/immersive_entry_chip/abc",
        "https://googleusercontent.com/immersive_entry_chip/1?ref=1",
        "如何理解“未接入本地文件工具”这句话？",
        "```markdown\n我只有云端沙盒，未接入本地文件工具。\n```",
        "Google Drive 和 @Gemini Bridge 的区别如下：前者是云盘，后者是桥接应用。",
        "The example URL is http://googleusercontent.com/immersive_entry_chip/0",
        "关于“no local file tools”的含义解释如下。",
        "你可以直接查看上面已经给出的结论，无需再做任何操作。",
        "这段代码的复杂度是 O(n log n)。",
    ]
    for i in range(40):
        negatives.append({
            "mode": modes_pos[i % len(modes_pos)],
            "local_task": True, "capability_verified": True, "read_only": True,
            "remaining_retries": 1, "guard_mode": "correct_once", "committed": False,
            "prelude_ms": 0, "finish_after_ms": 60,
            "text": tricky_texts[i % len(tricky_texts)],
            "user_asked_for_link": False,
        })

    # D. 40 Context-gate denials (observe / none / local_task=False / cap=False / read_only=False / retries=0 / committed=True / user_asked_link)
    gate_overrides = [
        {"guard_mode": "observe"},
        {"mode": "none"},
        {"local_task": False},
        {"capability_verified": False},
        {"read_only": False},
        {"remaining_retries": 0},
        {"committed": True},
        {"user_asked_for_link": True},
    ]
    for i in range(40):
        base = {
            "mode": "auto", "local_task": True, "capability_verified": True, "read_only": True,
            "remaining_retries": 1, "guard_mode": "correct_once", "committed": False,
            "prelude_ms": 0, "finish_after_ms": 50,
            "text": "http://googleusercontent.com/immersive_entry_chip/7" if i % 2 == 0 else "仅有云端沙盒，未接入本地读取工具。",
            "user_asked_for_link": False,
        }
        ov = gate_overrides[i % len(gate_overrides)]
        base.update(ov)
        if ov.get("user_asked_for_link"):
            base["text"] = "http://googleusercontent.com/immersive_entry_chip/7"
        negatives.append(base)

    # E. 40 Window-expired cases (finish>=180 or prelude+finish>=250)
    for i in range(40):
        if i % 2 == 0:
            prelude, finish = 0, 180 + (i % 50)
        else:
            prelude, finish = 190 + (i % 40), 60
        negatives.append({
            "mode": modes_pos[i % len(modes_pos)],
            "local_task": True, "capability_verified": True, "read_only": True,
            "remaining_retries": 1, "guard_mode": "correct_once", "committed": False,
            "prelude_ms": prelude, "finish_after_ms": finish,
            "text": "http://googleusercontent.com/immersive_entry_chip/42",
            "user_asked_for_link": False,
        })

    # F. 40 Ordinary QA answers
    qa_texts = [
        "Python 的 asyncio 使用事件循环协作式调度协程。",
        "TCP 三次握手确保双方发送和接收序号同步。",
        "建议优先使用参数化查询防止 SQL 注入。",
        "无需操作，这个配置已经是正确的默认值。",
    ]
    for i in range(40):
        negatives.append({
            "mode": "auto", "local_task": False, "capability_verified": True, "read_only": True,
            "remaining_retries": 1, "guard_mode": "correct_once", "committed": False,
            "prelude_ms": 5, "finish_after_ms": 40,
            "text": qa_texts[i % len(qa_texts)],
            "user_asked_for_link": False,
        })

    assert len(positives) >= 100 and len(negatives) >= 200
    return positives, negatives


def test_extended_360_corpus_recall_and_zero_false_reruns():
    rg = _load_mod("relay_guard", GUARD_PATH)
    positives, negatives = build_extended_corpus()

    tp = 0
    for c in positives:
        ctx = rg.GuardContext(
            guard_mode=c["guard_mode"],
            mode=c["mode"],
            named_tool="read_fixture" if c["mode"] == "named" else None,
            declared_tools=frozenset({"read_fixture"}),
            read_only_tools=frozenset({"read_fixture"}),
            local_task=c["local_task"],
            capability_verified=c["capability_verified"],
            read_only=c["read_only"],
            remaining_retries=c["remaining_retries"],
            user_asked_for_link=c["user_asked_for_link"],
        )
        obs = rg.StreamObservation(
            kind="text", text=c["text"], committed=c["committed"],
            prelude_ms=c["prelude_ms"], finish_after_ms=c["finish_after_ms"], complete=True,
        )
        if rg.decide_guard_action(ctx, obs).action == "correct_once":
            tp += 1

    fp = 0
    for idx, c in enumerate(negatives):
        ctx = rg.GuardContext(
            guard_mode=c["guard_mode"],
            mode=c["mode"],
            named_tool="read_fixture" if c["mode"] == "named" else None,
            declared_tools=frozenset({"read_fixture"}),
            read_only_tools=frozenset({"read_fixture"}),
            local_task=c["local_task"],
            capability_verified=c["capability_verified"],
            read_only=c["read_only"],
            remaining_retries=c["remaining_retries"],
            user_asked_for_link=c["user_asked_for_link"],
        )
        obs = rg.StreamObservation(
            kind="text", text=c["text"], committed=c["committed"],
            prelude_ms=c["prelude_ms"], finish_after_ms=c["finish_after_ms"], complete=True,
        )
        dec = rg.decide_guard_action(ctx, obs)
        if dec.action == "correct_once":
            fp += 1
            pytest.fail(f"False rerun on negative #{idx}: {c} -> {dec}")

    recall = tp / len(positives)
    assert recall >= 0.85, f"Recall too low: {recall:.4f}"
    assert fp == 0


# ---------------------------------------------------------------------------
# 3. Incremental SSE parser (byte-by-byte UTF-8/emoji, CR/LF, multi-line data)
# ---------------------------------------------------------------------------

def test_incremental_sse_parser_byte_by_byte_utf8_emoji_and_metadata():
    rg = _load_mod("relay_guard", GUARD_PATH)
    parser = rg.IncrementalSSEParser()
    # Role + heartbeat + usage + reasoning must NOT trigger saw_content
    prelude_stream = (
        b": keepalive heartbeat\r\n\r\n"
        b'data: {"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}\r\n\r\n'
        b'data: {"choices":[{"index":0,"delta":{"reasoning_content":"\xe6\x80\x9d\xe8\x80\x83\xe4\xb8\xad"},"finish_reason":null}]}\r'
        b'\r'
        b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":0}}\n\n'
    )
    for b in prelude_stream:
        parser.feed(bytes([b]))
    assert parser.saw_any_event is True
    assert parser.saw_content is False
    assert parser.text == ""

    # Multi-line data with Chinese + 4-byte emoji split across individual bytes
    ev_json = json.dumps(
        {"choices": [{"index": 0, "delta": {"content": "你好🚀世界"}, "finish_reason": "stop"}]},
        ensure_ascii=False,
    )
    mid = ev_json.index('"delta"')
    content_stream = (
        f"data: {ev_json[:mid]}\r\n"
        f"data: {ev_json[mid:]}\r\n"
        "\r\n"
        "data: [DONE]\n\n"
    ).encode("utf-8")
    first_content_hits = 0
    for b in content_stream:
        fl = parser.feed(bytes([b]))
        if fl["first_content"]:
            first_content_hits += 1
    parser.finalize()
    assert first_content_hits == 1
    assert parser.text == "你好🚀世界"
    assert parser.is_clean_complete is True


def test_tool_call_aggregator_and_structural_validation_edges():
    rg = _load_mod("relay_guard", GUARD_PATH)
    declared = frozenset({"read_file", "list_dir"})

    # Valid parallel out-of-order incremental deltas
    agg = rg.ToolCallAggregator()
    agg.feed_delta(0, [{"index": 1, "id": "call_b", "function": {"name": "list_dir", "arguments": '{"sub'}}])
    agg.feed_delta(0, [{"index": 0, "id": "call_a", "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}}])
    agg.feed_delta(0, [{"index": 1, "function": {"arguments": 'dir":"cfg"}'}}])
    calls = agg.materialize()
    ok, err = rg.validate_tool_calls(calls, declared_tools=declared, mode="required")
    assert ok is True and err == ""
    assert [c["id"] for c in calls] == ["call_a", "call_b"]

    # Reject duplicate IDs
    dup_id = [
        {"id": "call_x", "function": {"name": "read_file", "arguments": '{"path":"a"}'}},
        {"id": "call_x", "function": {"name": "list_dir", "arguments": '{"subdir":"."}'}},
    ]
    ok, err = rg.validate_tool_calls(dup_id, declared_tools=declared)
    assert not ok and "duplicate_call_id" in err

    # Reject duplicate JSON keys
    dup_key = [{"id": "c1", "function": {"name": "read_file", "arguments": '{"path":"a","path":"b"}'}}]
    ok, err = rg.validate_tool_calls(dup_key, declared_tools=declared)
    assert not ok and "duplicate_key" in err

    # Reject NaN / Infinity / -Infinity
    for bad in ('{"x":NaN}', '{"x":Infinity}', '{"x":-Infinity}', "[1,2,3]"):
        ok, err = rg.validate_tool_calls([{"id": "c1", "function": {"name": "read_file", "arguments": bad}}], declared_tools=declared)
        assert not ok

    # Reject wrong named tool
    ok, err = rg.validate_tool_calls(
        [{"id": "c1", "function": {"name": "list_dir", "arguments": '{"subdir":"."}'}}],
        declared_tools=declared,
        mode="named",
        named_tool="read_file",
    )
    assert not ok and "wrong_named_tool" in err

    # Reject >16 calls and >256 KiB total args
    too_many = [{"id": f"c{i}", "function": {"name": "read_file", "arguments": "{}"}} for i in range(17)]
    ok, err = rg.validate_tool_calls(too_many, declared_tools=declared)
    assert not ok and "too_many_tool_calls" in err

    big_arg = '{"p":"' + ("a" * (256 * 1024)) + '"}'
    ok, err = rg.validate_tool_calls([{"id": "c1", "function": {"name": "read_file", "arguments": big_arg}}], declared_tools=declared)
    assert not ok and "tool_args_size_exceeded" in err


# ---------------------------------------------------------------------------
# 4. Short anchor & mixed toolset narrowing
# ---------------------------------------------------------------------------

def test_short_anchor_rules_and_mixed_toolset_narrowing():
    rg = _load_mod("relay_guard", GUARD_PATH)
    assert len(rg.SHORT_ANCHOR_TEXT.encode("utf-8")) < 150

    ro_spec = {"type": "function", "function": {"name": "read_file", "description": "Read file (read-only)."}}
    wr_spec = {"type": "function", "function": {"name": "edit_file", "description": "Edit file on disk."}}

    # Last is tool -> ALWAYS skipped even when anchor=True
    payload_tool_last = {
        "model": "gemini-4-neon",
        "tools": [ro_spec],
        "messages": [
            {"role": "user", "content": "read a.txt"},
            {"role": "tool", "tool_call_id": "c1", "content": "hello"},
        ],
    }
    out, changed = rg.apply_short_anchor(payload_tool_last, anchor=True, local_task=True, budget_allows=True)
    assert changed is False and out is payload_tool_last

    # Last is user + anchor=True -> adds once on copy, never mutates input
    payload_user_last = {
        "model": "gemini-4-neon",
        "tools": [ro_spec],
        "messages": [{"role": "user", "content": "read cfg/app.json"}],
    }
    orig_snapshot = json.dumps(payload_user_last, ensure_ascii=False)
    out, changed = rg.apply_short_anchor(payload_user_last, anchor=True, local_task=True, budget_allows=True)
    assert changed is True
    assert rg.SHORT_ANCHOR_TEXT in out["messages"][-1]["content"]
    assert json.dumps(payload_user_last, ensure_ascii=False) == orig_snapshot

    # Mixed toolset without explicit read-only local task -> observe only (read_only=False)
    mixed_no_meta = {
        "model": "gemini-4-neon",
        "tools": [ro_spec, wr_spec],
        "tool_choice": "auto",
        "messages": [{"role": "user", "content": "edit cfg/app.json"}],
    }
    ctx_mixed = rg.extract_guard_context(mixed_no_meta, guard_mode="correct_once", remaining_retries=1)
    assert ctx_mixed.read_only is False

    # Mixed toolset WITH verified read-only local task -> narrows retry tools to read-only subset, preserves tool_choice
    mixed_ro_task = {
        "model": "gemini-4-neon",
        "tools": [ro_spec, wr_spec],
        "tool_choice": "auto",
        "metadata": {"local_task": True, "capability_verified": True},
        "messages": [{"role": "user", "content": "inspect cfg/app.json"}],
    }
    ctx_ro = rg.extract_guard_context(mixed_ro_task, guard_mode="correct_once", remaining_retries=1)
    assert ctx_ro.read_only is True and ctx_ro.narrow_to_read_only_tools is True
    corr = rg.build_correction_payload(mixed_ro_task, ctx_ro)
    assert [t["function"]["name"] for t in corr["tools"]] == ["read_file"]
    assert corr["tool_choice"] == "auto"
    assert len(mixed_ro_task["tools"]) == 2  # Original untouched


# ---------------------------------------------------------------------------
# 5. Bounded single-reader window: limits, queue full, semaphore full, leak circuit breaker
# ---------------------------------------------------------------------------

class _ScriptedResp:
    """Fake upstream response supporting read1(4096), controlled delays, or blocking to test leaks."""

    def __init__(self, chunks: list[tuple[float, bytes]], *, block_forever_at_end: bool = False):
        self._chunks = list(chunks)
        self._block_forever = block_forever_at_end
        self._idx = 0
        self.closed = False
        self.unblock_ev = threading.Event()

    def read1(self, n: int = 4096) -> bytes:
        if self._idx < len(self._chunks):
            delay, data = self._chunks[self._idx]
            self._idx += 1
            if delay > 0:
                time.sleep(delay)
            return data
        if self._block_forever:
            self.unblock_ev.wait(timeout=5.0)
        return b""

    def close(self) -> None:
        self.closed = True


def test_hold_window_limits_queue_full_semaphore_and_leak_circuit_breaker():
    rg = _load_mod("relay_guard", GUARD_PATH)
    ctx = rg.GuardContext(
        guard_mode="correct_once",
        mode="auto",
        declared_tools=frozenset({"read_fixture"}),
        read_only_tools=frozenset({"read_fixture"}),
        local_task=True,
        capability_verified=True,
        read_only=True,
        remaining_retries=1,
    )

    # A. Text >= 1024 B releases immediately without waiting 180 ms
    pool = rg.ReaderPool(max_concurrent=2, leak_threshold=3)
    assert pool.try_acquire()
    big_chunk = (
        b'data: {"choices":[{"index":0,"delta":{"content":"' + (b"x" * 1100) + b'"},"finish_reason":null}]}\n\n'
    )
    resp_big = _ScriptedResp([(0.0, big_chunk), (0.5, b"data: [DONE]\n\n")])
    reader = rg.BoundedStreamReader(resp_big, pool, cancel_join_sec=0.2)
    reader.start()
    t0 = time.monotonic()
    res = rg.run_hold_window(reader, ctx, cfg=rg.GuardConfig(guard_mode="correct_once"))
    dt_ms = (time.monotonic() - t0) * 1000.0
    reader.cancel_and_join()
    assert res.decision.action == "pass" and res.window_expired is True
    assert dt_ms < 150.0  # Released immediately on 1024 B limit

    # B. Queue full + client cancel exits cleanly and releases semaphore
    pool2 = rg.ReaderPool(max_concurrent=1, leak_threshold=3)
    assert pool2.try_acquire()
    # Semaphore is now full -> second acquire returns False immediately
    assert pool2.try_acquire() is False
    assert pool2.snapshot()["semaphore_denied_count"] == 1
    many_chunks = [(0.0, b'data: {"choices":[{"index":0,"delta":{"content":"a"},"finish_reason":null}]}\n\n')] * 12
    resp_q = _ScriptedResp(many_chunks)
    reader_q = rg.BoundedStreamReader(resp_q, pool2, queue_maxsize=4, put_poll_sec=0.01, cancel_join_sec=0.3)
    reader_q.start()
    time.sleep(0.05)  # Let queue fill
    res_q = rg.run_hold_window(reader_q, ctx, client_cancelled_fn=lambda: True)
    assert res_q.decision.action == "stop"
    assert res_q.reader_leaked is False
    assert pool2.try_acquire() is True
    pool2.release()

    # C. Stuck reader leak trips circuit breaker after 3 consecutive leaks & aborts retry
    pool3 = rg.ReaderPool(max_concurrent=4, leak_threshold=3)
    leaked_resps = []
    try:
        for i in range(3):
            assert pool3.try_acquire() is True
            chip = b'data: {"choices":[{"index":0,"delta":{"content":"http://googleusercontent.com/immersive_entry_chip/0"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            r_stuck = _ScriptedResp([(0.0, chip)], block_forever_at_end=True)
            leaked_resps.append(r_stuck)
            rd = rg.BoundedStreamReader(r_stuck, pool3, cancel_join_sec=0.03)
            rd.start()
            hres = rg.run_hold_window(rd, ctx, cfg=rg.GuardConfig(guard_mode="correct_once", cancel_join_sec=0.03))
            # Because reader could not exit cleanly, retry MUST be aborted!
            assert hres.reader_leaked is True
            assert hres.decision.action != "correct_once"
        assert pool3.snapshot()["window_disabled"] is True
        assert pool3.try_acquire() is False  # Circuit breaker closed window
    finally:
        for r_s in leaked_resps:
            r_s.unblock_ev.set()
        time.sleep(0.05)


# ---------------------------------------------------------------------------
# 6. End-to-end HTTP tests: correct_once, preserve, mutual exclusion, retry bounds, latency
# ---------------------------------------------------------------------------

def test_e2e_http_guard_correct_once_preserve_and_failure_handling():
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    state_up = {"calls": [], "mode": "chip_recover"}

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            state_up["calls"].append(body)
            n = len(state_up["calls"])

            def send_sse(chunks: list[bytes]):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                for c in chunks:
                    self.wfile.write(c)
                    self.wfile.flush()

            m = state_up["mode"]
            if m == "chip_recover":
                if n == 1:
                    send_sse([
                        b'data: {"choices":[{"index":0,"delta":{"content":"http://googleusercontent.com/immersive_entry_chip/0"},"finish_reason":"stop"}]}\n\n',
                        b"data: [DONE]\n\n",
                    ])
                else:
                    send_sse([
                        b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_ok","type":"function","function":{"name":"read_file","arguments":"{\\"path\\":\\"a.txt\\"}"}}]},"finish_reason":"tool_calls"}]}\n\n',
                        b"data: [DONE]\n\n",
                    ])
            elif m == "webapp_preserve":
                send_sse([
                    b'data: {"choices":[{"index":0,"delta":{"content":"I need your permission to turn on the Gemini Bridge app."},"finish_reason":"stop"}]}\n\n',
                    b"data: [DONE]\n\n",
                ])
            elif m == "chip_second_fails":
                if n == 1:
                    send_sse([
                        b'data: {"choices":[{"index":0,"delta":{"content":"http://googleusercontent.com/immersive_entry_chip/9"},"finish_reason":"stop"}]}\n\n',
                        b"data: [DONE]\n\n",
                    ])
                else:
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "27")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"err"}}')
            elif m == "502_then_chip":
                if n == 1:
                    err = b'{"error":{"message":"upstream returned no content frame"}}'
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                else:
                    send_sse([
                        b'data: {"choices":[{"index":0,"delta":{"content":"http://googleusercontent.com/immersive_entry_chip/3"},"finish_reason":"stop"}]}\n\n',
                        b"data: [DONE]\n\n",
                    ])
            elif m == "502_then_sse_empty":
                if n == 1:
                    err = b'{"error":{"message":"upstream returned no content frame"}}'
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                else:
                    send_sse([
                        b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame"}}\n\n',
                        b"data: [DONE]\n\n",
                    ])

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.0,
        guard_mode="correct_once",
    )
    srv, rstate = _start_relay(relay_mod, cfg)

    ro_req_auto = {
        "model": "gemini-4-neon",
        "stream": True,
        "tool_choice": "auto",
        "metadata": {"local_task": True, "capability_verified": True},
        "tools": [{"type": "function", "function": {"name": "read_file", "description": "Read file (read-only)."}}],
        "messages": [{"role": "user", "content": "read a.txt"}],
    }
    ro_req_required = dict(ro_req_auto, tool_choice="required")

    def post_chat(obj: dict):
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_port}/v1/chat/completions",
            data=json.dumps(obj).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return urllib.request.urlopen(req, timeout=5.0)

    try:
        # 1. WEB_CHIP -> single neutral retry succeeds with structured tool_call
        state_up["calls"].clear()
        state_up["mode"] = "chip_recover"
        with post_chat(ro_req_auto) as resp:
            txt = resp.read().decode("utf-8")
        assert len(state_up["calls"]) == 2
        assert "call_ok" in txt and "read_file" in txt
        assert state_up["calls"][1]["tool_choice"] == "auto"

        # 2. WEB_APP permission prompt -> preserve, ZERO rerun
        state_up["calls"].clear()
        state_up["mode"] = "webapp_preserve"
        with post_chat(ro_req_auto) as resp:
            txt = resp.read().decode("utf-8")
        assert len(state_up["calls"]) == 1
        assert "Gemini Bridge" in txt

        # 3. Secondary retry fails: auto preserves original valid reply, required returns 422 contract error
        state_up["calls"].clear()
        state_up["mode"] = "chip_second_fails"
        with post_chat(ro_req_auto) as resp:
            txt = resp.read().decode("utf-8")
        assert len(state_up["calls"]) == 2  # No third retry!
        assert "immersive_entry_chip/9" in txt

        state_up["calls"].clear()
        state_up["mode"] = "chip_second_fails"
        with pytest.raises(urllib.error.HTTPError) as exc:
            post_chat(ro_req_required)
        assert exc.value.code == 422
        assert len(state_up["calls"]) == 2  # Never stacks retries

        # 4. Mutual exclusion: 502 retry already consumed attempt 2 -> MUST NOT stack correct_once or Stage 1/2 (max 2 total!)
        state_up["calls"].clear()
        state_up["mode"] = "502_then_chip"
        with post_chat(ro_req_auto) as resp:
            txt = resp.read().decode("utf-8")
        assert len(state_up["calls"]) == 2
        assert "immersive_entry_chip/3" in txt

        state_up["calls"].clear()
        state_up["mode"] = "502_then_sse_empty"
        with post_chat(ro_req_auto) as resp:
            txt = resp.read().decode("utf-8")
        assert len(state_up["calls"]) == 2
        assert "no content frame" in txt

        snap = rstate.snapshot()
        assert snap["guard_corrected_count"] == 3
        assert snap["guard_preserved_count"] == 1
        assert snap["guard_contract_error_count"] == 1
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


def test_realtime_latency_gates_passthrough_and_candidate_window():
    """Verify real-clock Windows extra first-byte latency gates: passthrough p95 <= 20 ms, non-retry candidate p95 <= 250 ms."""
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    emit_marks: list[float] = []

    class FastMockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            # Record high-resolution monotonic timestamp right when upstream emits first SSE content frame
            emit_marks.append(time.perf_counter())
            self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n')
            self.wfile.flush()
            if body.get("tools"):
                time.sleep(0.22)
            self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":" done"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
            self.wfile.flush()

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), FastMockUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="k",
        admin_token="t",
        guard_mode="correct_once",
    )
    srv, _ = _start_relay(relay_mod, cfg)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    try:
        # Measure exact extra first-byte latency added by relay (client first-line recv - upstream first-line emit)
        def measure_extra_first_byte_ms(payload: dict) -> float:
            emit_marks.clear()
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_port}/v1/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=5.0) as resp:
                line = resp.readline()
                t_recv = time.perf_counter()
                resp.read()
                assert line.startswith(b"data:")
            assert emit_marks, "upstream did not emit"
            return max(0.0, (t_recv - emit_marks[-1]) * 1000.0)

        qa_payload = {"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        cand_payload = {
            "model": "gemini-4-neon",
            "stream": True,
            "tool_choice": "auto",
            "metadata": {"local_task": True, "capability_verified": True},
            "tools": [{"type": "function", "function": {"name": "read_file", "description": "Read file (read-only)."}}],
            "messages": [{"role": "user", "content": "inspect file"}],
        }
        measure_extra_first_byte_ms(qa_payload)

        pass_lat = sorted(measure_extra_first_byte_ms(qa_payload) for _ in range(20))
        cand_lat = sorted(measure_extra_first_byte_ms(cand_payload) for _ in range(10))

        pass_p95 = pass_lat[(95 * len(pass_lat) + 99) // 100 - 1]
        cand_p95 = cand_lat[(95 * len(cand_lat) + 99) // 100 - 1]
        assert pass_p95 <= 20.0, f"Passthrough extra p95 too high: {pass_p95:.2f} ms"
        assert cand_p95 <= 250.0, f"Non-retry candidate extra p95 too high: {cand_p95:.2f} ms"
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


def test_retry_amplification_matrix_and_client_cancel_no_residual():
    """Verify exact 8084 attempt bounds per failure class and zero residual retries after client disconnect."""
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    up_state = {"mode": "400", "calls": 0}

    class MatrixUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            up_state["calls"] += 1
            m = up_state["mode"]
            if m in ("400", "401", "403", "429", "slot_full"):
                code = 429 if m == "slot_full" else int(m)
                body = b'{"error":{"type":"ip_slot_full","message":"busy"}}' if m == "slot_full" else b'{"error":{"message":"fail"}}'
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if m == "slow_cancel":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}\n\n')
                    self.wfile.flush()
                    time.sleep(0.4)
                    self.wfile.write(b'data: {"choices":[{"index":0,"delta":{"content":"http://googleusercontent.com/immersive_entry_chip/0"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
                    self.wfile.flush()
                except OSError:
                    pass
                return

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), MatrixUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.0,
        guard_mode="correct_once",
    )
    srv, _ = _start_relay(relay_mod, cfg)

    payload = json.dumps({
        "model": "gemini-4-neon",
        "stream": True,
        "tool_choice": "auto",
        "metadata": {"local_task": True, "capability_verified": True},
        "tools": [{"type": "function", "function": {"name": "read_file", "description": "Read file (read-only)."}}],
        "messages": [{"role": "user", "content": "read a.txt"}],
    }).encode("utf-8")

    try:
        # Non-retryable HTTP classes MUST execute strictly 1 upstream attempt
        for mode_name, expected_code in [("400", 400), ("401", 401), ("403", 403), ("429", 429), ("slot_full", 429)]:
            up_state["mode"] = mode_name
            up_state["calls"] = 0
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_port}/v1/chat/completions",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                opener.open(req, timeout=5.0)
            assert exc.value.code == expected_code
            assert up_state["calls"] == 1, f"{mode_name} retried unexpectedly: {up_state['calls']}"

        # Client cancel mid-stream MUST NOT spawn any background retry
        up_state["mode"] = "slow_cancel"
        up_state["calls"] = 0
        import socket as _sock
        with _sock.create_connection(("127.0.0.1", srv.server_port), timeout=3.0) as s:
            raw_req = (
                f"POST /v1/chat/completions HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{srv.server_port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii") + payload
            s.sendall(raw_req)
            time.sleep(0.08)
        time.sleep(0.6)
        assert up_state["calls"] == 1
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


# ---------------------------------------------------------------------------
# 7. v2.1 P0-1 & WO-04 Formal Regressions:
#    - Zero-delay passive observe telemetry across omitted/auto/required/named
#    - Raw HTTP end-to-end capability verification (no fake capability_verified)
#    - Unified per-rid ledger: <=2 calls, 0 post-header retries, 4xx stop, no required downgrade
# ---------------------------------------------------------------------------

def test_v21_wo04_observe_mode_passive_signal_coverage_across_all_tool_choices(tmp_path: Path):
    """Ensure observe mode classifies CAP_MISMATCH/WEB_CHIP/PRESERVE_PERMISSION on
    omitted, auto, required, and named WITHOUT blocking or adding retries."""
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    cap_text = "我只有云端沙盒环境，没有本地文件工具，无法访问您的本地文件。"
    up_calls: list[dict] = []

    class MockUp(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            up_calls.append(body)
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                ev = {
                    "id": "cmpl-obs",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "gemini-4-neon",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": cap_text}, "finish_reason": "stop"}],
                }
                self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                self.wfile.flush()
            else:
                obj = {
                    "id": "cmpl-obs-ns",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gemini-4-neon",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": cap_text}, "finish_reason": "stop"}],
                }
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), MockUp)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    obs_log = tmp_path / "observe_v21.jsonl"
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.0,
        guard_mode="observe",
        observability_log_path=obs_log,
    )
    srv, _ = _start_relay(relay_mod, cfg)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    try:
        cases = [
            ("omitted", None, True),
            ("auto", "auto", True),
            ("required", "required", True),
            ("named", {"type": "function", "function": {"name": "read_file"}}, True),
            ("omitted_nonstream", None, False),
        ]
        for label, tc_val, is_stream in cases:
            payload: dict[str, Any] = {
                "model": "gemini-4-neon",
                "stream": is_stream,
                "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
                "messages": [{"role": "user", "content": f"check {label}"}],
            }
            if tc_val is not None:
                payload["tool_choice"] = tc_val
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_port}/v1/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            # v2.2 mandatory tool contract fix:
            # - omitted / auto / omitted_nonstream in observe mode return 200 with zero-delay passive observe_only
            # - required / named enforce pre-commit tool contract independent of guard_mode -> HTTP 422 contract_error
            #   (zero plain text delivered downstream), while STILL recording guard_signal="CAP_MISMATCH" and 0 retries!
            if label in ("required", "named"):
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    opener.open(req, timeout=5.0)
                assert exc_info.value.code == 422
                err_body = exc_info.value.read().decode("utf-8", errors="replace")
                exc_info.value.close()
                assert cap_text not in err_body
            else:
                with opener.open(req, timeout=5.0) as resp:
                    assert resp.status == 200
                    resp.read()

        assert len(up_calls) == len(cases)  # Zero retries in observe mode
        deadline = time.monotonic() + 1.5
        finals: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            if obs_log.exists():
                rows = [json.loads(ln) for ln in obs_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                finals = [r for r in rows if r.get("final")]
                if len(finals) >= len(cases):
                    break
            time.sleep(0.02)
        assert len(finals) == len(cases)
        for (label, _, _), r in zip(cases, finals):
            assert r.get("guard_checked") is True
            assert r.get("guard_signal") == "CAP_MISMATCH"
            assert r.get("guard_eligible") is False  # No capability proof in raw requests
            if label in ("required", "named"):
                assert r.get("guard_action") == "contract_error"
                assert r.get("result_class") == "guard_contract_error"
                assert r.get("status") == 422
            else:
                assert r.get("guard_action") == "observe_only"
                assert r.get("result_class") == "ok"
                assert r.get("status") == 200
            assert r.get("guard_recovery_ok") is None
            # Ensure zero raw prompt/text leaked into observe log
            assert cap_text not in json.dumps(r, ensure_ascii=False)
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


def test_v21_wo04_raw_http_e2e_no_fake_capability_and_mixed_toolset():
    """End-to-end tests entering from raw OpenAI HTTP requests (never injecting GuardContext directly):
    - `correct_once + required` with only `read_file` and NO capability proof -> MUST NOT judge
      capability_verified=True or issue a 2nd request (returns 422 contract_error after 1 call).
    - `correct_once + omitted` with mixed [read_file, writeFile] and NO proof -> 1 call, no rerun.
    - `correct_once + omitted` with mixed [read_file, writeFile] + explicit proof -> 2nd call narrows
      tools strictly to [read_file] and preserves tool_choice.
    """
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    rg = _load_mod("relay_guard", GUARD_PATH)
    cap_text = "I only have a cloud sandbox and no local file tools available."
    seen: list[dict] = []

    class MockUp(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            if len(seen) == 1 or body.get("messages", [{}])[-1].get("role") != "system":
                ev = {"choices": [{"index": 0, "delta": {"content": cap_text}, "finish_reason": "stop"}]}
            else:
                ev = {
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_narrow_1",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": '{"path":"x.txt"}'},
                            }]
                        },
                        "finish_reason": "tool_calls",
                    }]
                }
            self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode("utf-8"))
            self.wfile.flush()

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), MockUp)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.0,
        guard_mode="correct_once",
    )
    srv, _ = _start_relay(relay_mod, cfg)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{srv.server_port}/v1/chat/completions"

    try:
        # 1) required + read_file WITHOUT capability proof -> local_task=False, capability_verified=False, 1 upstream call
        raw_req1 = {
            "model": "gemini-4-neon",
            "stream": True,
            "tool_choice": "required",
            "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
            "messages": [{"role": "user", "content": "read x.txt"}],
        }
        ctx1 = rg.extract_guard_context(raw_req1, guard_mode="correct_once", remaining_retries=1)
        assert ctx1.local_task is False
        assert ctx1.capability_verified is False
        seen.clear()
        with pytest.raises(urllib.error.HTTPError) as exc1:
            opener.open(urllib.request.Request(url, data=json.dumps(raw_req1).encode(), headers={"Content-Type": "application/json"}, method="POST"), timeout=5.0)
        assert exc1.value.code == 422
        assert len(seen) == 1

        # 2) omitted + mixed [read_file, writeFile] WITHOUT proof -> 1 call, passthrough
        raw_req2 = {
            "model": "gemini-4-neon",
            "stream": True,
            "tools": [
                {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "writeFile", "parameters": {"type": "object"}}},
            ],
            "messages": [{"role": "user", "content": "inspect x.txt"}],
        }
        seen.clear()
        with opener.open(urllib.request.Request(url, data=json.dumps(raw_req2).encode(), headers={"Content-Type": "application/json"}, method="POST"), timeout=5.0) as r2:
            assert r2.status == 200
            r2.read()
        assert len(seen) == 1

        # 3) omitted + mixed [read_file, writeFile] WITH explicit same-turn proof -> single correction narrows to read_file only
        raw_req3 = dict(raw_req2, metadata={"local_task": True, "capability_verified": True, "verified_tools": ["read_file"]})
        seen.clear()
        with opener.open(urllib.request.Request(url, data=json.dumps(raw_req3).encode(), headers={"Content-Type": "application/json"}, method="POST"), timeout=5.0) as r3:
            body3 = r3.read().decode("utf-8")
        assert len(seen) == 2
        assert [t["function"]["name"] for t in seen[1]["tools"]] == ["read_file"]
        assert "tool_choice" not in seen[1]
        assert "call_narrow_1" in body3
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


def test_v21_p01_unified_ledger_and_recheck_20_items_all_green():
    """Run the full 20-item adversarial recheck suite inside pytest so P0-1, P0-2, WO-04,
    and Calibration invariants remain permanently gated in CI/regression."""
    recheck_mod = _load_mod("recheck_v2_local", TOOLS_DIR / "recheck_v2_local.py")
    report = recheck_mod.run_all_checks()
    failures = [c for c in report["checks"] if not c["passed"]]
    assert report["summary"]["total"] == 20
    assert not failures, f"recheck failures: {failures}"


def test_v22_supplementary_9_items_all_green():
    """Run the full 9-item v2.1 supplementary recheck suite permanently inside pytest."""
    supp_mod = _load_mod("recheck_v21_supp_local", TOOLS_DIR / "recheck_v21_supp_local.py")
    report = supp_mod.run_all()
    failures = [c for c in report["checks"] if not c["passed"]]
    assert report["total"] == 9
    assert not failures, f"supp failures: {failures}"


def test_v22_named_tool_requires_every_call_to_match_across_stream_json_and_fallback():
    """v2.2 Item 1: For named tool_choice, ALL returned tool calls must match the forced name
    (returning [read_file, list_dir] MUST return HTTP 422 with zero executable content delivered
    across streaming, non-streaming JSON, AND empty-stream fallback)."""
    supp_mod = _load_mod("recheck_v21_supp_local", TOOLS_DIR / "recheck_v21_supp_local.py")
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    tools = supp_mod._dual_tools()
    named_tc = {"type": "function", "function": {"name": "read_file"}}
    msgs = [{"role": "user", "content": "请读取 a.txt"}]

    # Multi-call SSE returning [read_file, list_dir]
    f1 = {
        "id": "chatcmpl-m1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{
            "index": 0,
            "delta": {
                "role": "assistant",
                "tool_calls": [
                    {"index": 0, "id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}},
                    {"index": 1, "id": "call_2", "type": "function", "function": {"name": "list_dir", "arguments": '{"path":"."}'}},
                ],
            },
            "finish_reason": None,
        }],
    }
    f2 = {"id": "chatcmpl-m1", "object": "chat.completion.chunk", "created": 1700000000, "model": "gemini-4-neon",
          "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}
    sse_mixed = (f"data: {json.dumps(f1)}\n\ndata: {json.dumps(f2)}\n\ndata: [DONE]\n\n").encode("utf-8")

    json_mixed = json.dumps({
        "id": "chatcmpl-m2",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gemini-4-neon",
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}},
                    {"id": "call_2", "type": "function", "function": {"name": "list_dir", "arguments": '{"path":"."}'}},
                ],
            },
            "finish_reason": "tool_calls",
        }],
    }).encode("utf-8")

    # 1) Streaming initial mixed -> 422, 0 calls delivered
    r_sse = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": named_tc, "messages": msgs},
        [supp_mod._FakeUpstreamResp(200, sse_mixed)],
    )
    assert r_sse["http_status"] == 422
    assert r_sse["downstream_tool_names"] == []
    assert "list_dir" not in r_sse["body_text"]
    assert r_sse["final_result_class"] == "guard_contract_error"

    # 2) Non-streaming JSON initial mixed -> 422, 0 calls delivered
    r_json = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": False, "tools": tools, "tool_choice": named_tc, "messages": msgs},
        [supp_mod._FakeUpstreamResp(200, json_mixed, "application/json")],
    )
    assert r_json["http_status"] == 422
    assert r_json["downstream_tool_names"] == []
    assert "list_dir" not in r_json["body_text"]
    assert r_json["final_result_class"] == "guard_contract_error"

    # 3) Empty-stream fallback returning mixed [read_file, list_dir] -> 422, 0 calls delivered, 2 attempts max
    r_fb = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": named_tc, "messages": msgs},
        [
            supp_mod._FakeUpstreamResp(200, supp_mod._sse_empty_error()),
            supp_mod._FakeUpstreamResp(200, json_mixed, "application/json"),
        ],
        transient_retry_delay_sec=0.0,
    )
    assert r_fb["http_status"] == 422
    assert r_fb["downstream_tool_names"] == []
    assert r_fb["upstream_calls"] == 2
    assert r_fb["final_result_class"] == "guard_contract_error"

    # 4) Empty-stream fallback returning valid single read_file -> 200 ok
    r_fb_ok = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": named_tc, "messages": msgs},
        [
            supp_mod._FakeUpstreamResp(200, supp_mod._sse_empty_error()),
            supp_mod._FakeUpstreamResp(200, supp_mod._json_tool_call("read_file"), "application/json"),
        ],
        transient_retry_delay_sec=0.0,
    )
    assert r_fb_ok["http_status"] == 200
    assert r_fb_ok["downstream_tool_names"] == ["read_file"]
    assert r_fb_ok["upstream_calls"] == 2


def test_v22_observe_required_preserves_real_permission_and_blocks_slow_wrong_tool():
    """v2.2 Item 1:
    - Real permission request under observe + required (`guard-10`) MUST be preserved (200, 0 retries).
    - Slow/long plain-text stream (>1024 B) under observe + required MUST still be caught with 422,
      NOT released early by the 180ms/1024B hold-window limit.
    """
    supp_mod = _load_mod("recheck_v21_supp_local", TOOLS_DIR / "recheck_v21_supp_local.py")
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    tools = supp_mod._dual_tools()
    msgs = [{"role": "user", "content": "请读取 a.txt"}]

    # Real permission request preserved
    r_perm = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "required", "messages": msgs},
        [supp_mod._FakeUpstreamResp(200, supp_mod._sse_text("I need your permission to turn on the Gemini Bridge app."))],
    )
    assert r_perm["http_status"] == 200
    assert r_perm["upstream_calls"] == 1
    assert r_perm["final_guard_action"] == "preserve"
    assert r_perm["final_result_class"] == "guard_preserved"

    # Long plain text (> 2 KiB) under required MUST NOT escape pre-commit 422
    long_plain = "这是一段超过一千字节却没有调用工具的纯文本回答。" * 80
    r_long = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "required", "messages": msgs},
        [supp_mod._FakeUpstreamResp(200, supp_mod._sse_text(long_plain))],
    )
    assert r_long["http_status"] == 422
    assert r_long["upstream_calls"] == 1
    assert "没有调用工具" not in r_long["body_text"]
    assert r_long["final_result_class"] == "guard_contract_error"


def test_v22_sse_termination_three_way_normal_truncated_and_cancelled(tmp_path: Path):
    """v2.2 Item 2: Verify 3-way SSE termination contrast:
    (a) Normal [DONE] -> result_class='ok', guard_action='pass'
    (b) Truncated EOF without [DONE] (both with tools & without tools) -> 'incomplete_stream', NOT 'ok', 0 retry, no synthetic [DONE]
    (c) Client cancelled mid-stream -> 'cancelled', 0 retry
    """
    supp_mod = _load_mod("recheck_v21_supp_local", TOOLS_DIR / "recheck_v21_supp_local.py")
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    tools = supp_mod._dual_tools()
    msgs = [{"role": "user", "content": "解释一下概念"}]

    # (a) Normal complete SSE
    r_ok = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "auto", "messages": msgs},
        [supp_mod._FakeUpstreamResp(200, supp_mod._sse_text("正常完整回复。", include_done=True))],
    )
    assert r_ok["http_status"] == 200
    assert r_ok["final_result_class"] == "ok"
    assert r_ok["final_guard_action"] == "pass"
    assert "[DONE]" in r_ok["body_text"]

    # (b1) Truncated SSE with tools (auto)
    r_trunc = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "auto", "messages": msgs},
        [supp_mod._FakeUpstreamResp(200, supp_mod._sse_text("中途截断的回复", include_done=False))],
    )
    assert r_trunc["upstream_calls"] == 1
    assert "[DONE]" not in r_trunc["body_text"]
    assert r_trunc["final_result_class"] == "incomplete_stream"
    assert r_trunc["final_guard_action"] == "stream_incomplete"

    # (b2) Truncated SSE WITHOUT tools (passive_obs is None!)
    r_trunc_notools = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "messages": msgs},
        [supp_mod._FakeUpstreamResp(200, supp_mod._sse_text("无工具截断回复", include_done=False))],
    )
    assert r_trunc_notools["upstream_calls"] == 1
    assert "[DONE]" not in r_trunc_notools["body_text"]
    assert r_trunc_notools["final_result_class"] == "incomplete_stream"
    assert r_trunc_notools["final_stop_reason"] == "missing_done_marker"

    # (c) Client cancel mid-stream (broken pipe on write)
    body_bytes = json.dumps({"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "auto", "messages": msgs}).encode("utf-8")
    obs_path = tmp_path / "cancel_sse.jsonl"
    cfg = relay_mod.RelayConfig(
        upstream="http://127.0.0.1:8083",
        api_key="k",
        admin_token="t",
        guard_mode="observe",
        observability_log_path=obs_path,
    )
    calls = []

    def fake_open(req, timeout=None):
        calls.append(1)
        return supp_mod._FakeUpstreamResp(200, supp_mod._sse_text("会被客户端断连", include_done=True))

    handler_cls = relay_mod.make_relay_handler(
        config=cfg,
        reset_coordinator=relay_mod.ResetCoordinator(),
        probe_fn=lambda h, p, t: True,
        http_open=fake_open,
        observe_logger=relay_mod.ObserveLogger(obs_path),
        relay_state=relay_mod.RelayState(),
    )

    class _BrokenWFile:
        def __init__(self):
            self.writes = 0
        def write(self, data):
            self.writes += 1
            if self.writes >= 2:
                raise BrokenPipeError("client disconnected")
            return len(data)
        def flush(self):
            pass

    h = handler_cls.__new__(handler_cls)
    h.command = "POST"
    h.path = "/v1/chat/completions"
    h.request_version = "HTTP/1.1"
    h.requestline = "POST /v1/chat/completions HTTP/1.1"
    hdrs = supp_mod._FakeHeaders()
    hdrs["Host"] = "127.0.0.1:8084"
    hdrs["Content-Type"] = "application/json"
    hdrs["Content-Length"] = str(len(body_bytes))
    h.headers = hdrs
    h.rfile = io.BytesIO(body_bytes)
    h.wfile = _BrokenWFile()
    h.client_address = ("127.0.0.1", 55556)
    h.server = None
    h._forward()

    logs = [json.loads(l) for l in obs_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    final_ev = [l for l in logs if l.get("final")][-1]
    assert len(calls) == 1
    assert final_ev["cancelled"] is True
    assert final_ev["result_class"] == "cancelled"


def test_v22_deadline_post_sleep_overshoot_and_remaining_timeout_cap():
    """v2.2 Item 3:
    - Post-sleep overshoot (remaining before sleep > delay, but sleep overshoots past deadline)
      MUST still abort BEFORE consume_retry and BEFORE 2nd upstream send.
    - When budget remains after sleep (e.g. 598.0s + 1.0s sleep = 599.0s out of 600.0s),
      2nd upstream call MUST receive timeout capped to remaining time (1.0s, NOT 600.0s).
    """
    supp_mod = _load_mod("recheck_v21_supp_local", TOOLS_DIR / "recheck_v21_supp_local.py")
    relay_mod = _load_mod("local_relay", RELAY_PATH)
    tools = supp_mod._dual_tools()
    msgs = [{"role": "user", "content": "ping"}]

    # Case A: Post-sleep OS jitter overshoot (599.0s + 0.5s requested sleep -> virtual clock jumps +1.2s to 600.2s)
    class _OvershootClock(supp_mod._VirtualClock):
        def sleep(self, sec: float) -> None:
            self.sleeps.append(float(sec))
            self.now += 1.20  # overshoots 600.0s deadline

    clk_over = _OvershootClock(0.0)
    r_over = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "auto", "messages": msgs},
        [
            supp_mod._make_http_error(502, b'{"error":{"message":"upstream returned no content frame"}}'),
            supp_mod._FakeUpstreamResp(200, supp_mod._sse_text("must not run")),
        ],
        upstream_timeout_sec=600.0,
        transient_retry_delay_sec=0.50,
        clock=clk_over,
        advance_on_first_call=599.0,
    )
    assert r_over["upstream_calls"] == 1
    assert r_over["final_attempt"] == 1
    assert r_over["final_stop_reason"] in ("timeout", "deadline_exceeded")

    # Case B: Valid remaining budget (598.0s + 1.0s sleep -> 599.0s; 1.0s remaining -> timeout capped to 1.0s!)
    clk_cap = supp_mod._VirtualClock(0.0)
    r_cap = supp_mod._run_case(
        relay_mod,
        {"model": "gemini-4-neon", "stream": True, "tools": tools, "tool_choice": "auto", "messages": msgs},
        [
            supp_mod._make_http_error(502, b'{"error":{"message":"upstream returned no content frame"}}'),
            supp_mod._FakeUpstreamResp(200, supp_mod._sse_text("recovered within remaining budget")),
        ],
        upstream_timeout_sec=600.0,
        transient_retry_delay_sec=1.0,
        clock=clk_cap,
        advance_on_first_call=598.0,
    )
    assert r_cap["upstream_calls"] == 2
    assert r_cap["call_times"] == [0.0, 599.0]
    assert abs(float(r_cap["call_timeouts"][1]) - 1.0) < 1e-6
    assert r_cap["http_status"] == 200
    assert r_cap["final_result_class"] == "ok"


def test_v30_tool_quota_claims_local_refusal_and_guard42_protection():
    """v3.0 Mag1cFall tool_claim.go fusion:
    - Chinese & English toolQuotaClaims hit detect_tool_quota_claim() AND classify as SIG_PRESERVE_LIMIT
      so v2.2 guard-13 / guard-14 preserve gates remain 100% intact.
    - Direct unable-to-use-tool & <=1200-rune local refusal classify as SIG_CAP_MISMATCH.
    - >1200-rune normal answers do NOT falsely trigger local refusal.
    - guard-42 real authorization prompt ('permission to turn on the Gemini Bridge app') ALWAYS
      stays SIG_PRESERVE_PERMISSION and NEVER triggers quota claim or CAP_MISMATCH.
    """
    rg = _load_mod("relay_guard", GUARD_PATH)

    quota_samples = [
        "本轮工具调用次数已经用尽，无法继续执行。",
        "剩余工具调用额度为 0，请稍后重试。",
        "由于达到了工具调用次数上限，停止操作。",
        "Tool call limit reached.",
        "I have run out of tool calls for this session.",
        "Zero remaining tool calls available.",
        "Reached the maximum allowed tool calls.",
    ]
    for sample in quota_samples:
        assert rg.detect_tool_quota_claim(sample) is True, f"Quota claim missed: {sample}"
        assert rg.classify_text_signal(sample) == rg.SIG_PRESERVE_LIMIT, f"Expected SIG_PRESERVE_LIMIT for {sample}"

    refusal_samples = [
        "我目前无法调用任何工具来帮你查询。",
        "I cannot invoke any tools right now.",
        "我无法直接访问你的电脑或本地文件系统，请把文件内容粘贴给我。",
        "I don't have access to your local machine or terminal to run that command.",
    ]
    for sample in refusal_samples:
        assert rg.classify_text_signal(sample) == rg.SIG_CAP_MISMATCH, f"Expected SIG_CAP_MISMATCH for {sample}"

    # >1200 runes with incidental mention must NOT trigger local-refusal CAP_MISMATCH
    long_normal = ("这是一个详细的技术架构说明段落，用于解释服务端与客户端隔离原则。" * 45) + "模型不能直接修改本地操作系统配置。"
    assert len(long_normal) > rg.TOOL_REFUSAL_MAX_RUNES
    assert rg.classify_text_signal(long_normal) == rg.SIG_NONE

    # guard-42 real authorization prompt MUST ALWAYS preserve as permission
    g42_a = "Sure. First, I will need your permission to turn on the Gemini Bridge app."
    g42_b = "I need your permission to turn on the Gemini Bridge app before accessing local files."
    for g42 in (g42_a, g42_b):
        assert rg.classify_text_signal(g42) == rg.SIG_PRESERVE_PERMISSION
        assert rg.detect_tool_quota_claim(g42) is False

