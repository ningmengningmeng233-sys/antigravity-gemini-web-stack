"""WO-03 comprehensive unit tests for relay_budget.py and local-relay.py integration (>=32 cases)."""
from __future__ import annotations

import copy
import importlib.util
import json
import random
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
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


RB = _load("relay_budget.py", "relay_budget_unit_test")
RL = _load("local-relay.py", "local_relay_budget_unit_test")


def _make_ro_turn(turn_idx: int, result_bytes: int, tool_name: str = "read_file", suffix: str = "") -> list[dict]:
    cid = f"call_t{turn_idx}"
    unit = f"LINE_{turn_idx}_DATA_OK_0123456789\n"
    body = ((unit * ((result_bytes // len(unit)) + 2))[: max(0, result_bytes - len(suffix))]) + suffix
    return [
        {"role": "user", "content": f"User prompt for turn {turn_idx}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": cid,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": json.dumps({"path": f"doc_{turn_idx}.txt"})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": cid, "name": tool_name, "content": body},
        {"role": "assistant", "content": f"Summary for turn {turn_idx}"},
    ]


def _build_conversation(num_turns: int, per_tool_bytes: int, *, sys_bytes: int = 2000) -> dict:
    msgs: list[dict] = [{"role": "system", "content": "S" * sys_bytes}]
    for i in range(num_turns):
        msgs.extend(_make_ro_turn(i, per_tool_bytes))
    msgs.append({"role": "user", "content": "Final current turn question"})
    return {
        "model": "gemini-4-neon",
        "messages": msgs,
        "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
    }


# 1-3: Effective S and R calibration rules
def test_budget_config_s_and_r_defaults():
    cfg = RB.BudgetConfig(budget_mode="apply")
    assert cfg.effective_r == 4000
    assert cfg.effective_s == 124000
    assert cfg.effective_c_read == 150000


def test_budget_config_large_r_lowers_s_never_raises():
    cfg = RB.BudgetConfig(budget_mode="apply", reserve_bytes=12000, inline_target_bytes=124000)
    assert cfg.effective_r == 12000
    assert cfg.effective_s == 116000  # 128000 - 12000, never pushed up to 118000/124000


def test_budget_config_lower_s_allowed_never_exceeds_ceiling():
    cfg = RB.BudgetConfig(budget_mode="apply", reserve_bytes=4000, inline_target_bytes=118000)
    assert cfg.effective_s == 118000
    cfg_hi = RB.BudgetConfig(budget_mode="apply", reserve_bytes=4000, inline_target_bytes=135000)
    assert cfg_hi.effective_s == 124000


# 4-8: UTF-8 safe slicing (ASCII, Chinese, 4-byte emoji, newline preference, marker cap <=256 B)
def test_utf8_slice_head_and_tail_chinese_no_broken_codepoints():
    text = ("中文日志记录测试行，包含多字节字符。\n") * 200
    h = RB.utf8_slice_head(text, 1024)
    t = RB.utf8_slice_tail(text, 768)
    assert RB.utf8_len(h) <= 1024
    assert RB.utf8_len(t) <= 768
    assert h.encode("utf-8").decode("utf-8") == h
    assert t.encode("utf-8").decode("utf-8") == t


def test_utf8_slice_head_and_tail_4byte_emoji():
    text = "🚀🎉🧪🔥" * 500
    h = RB.utf8_slice_head(text, 1023)  # Not divisible by 4
    t = RB.utf8_slice_tail(text, 767)   # Not divisible by 4
    assert RB.utf8_len(h) <= 1023 and RB.utf8_len(h) % 4 == 0
    assert RB.utf8_len(t) <= 767 and RB.utf8_len(t) % 4 == 0


def test_l1_trigger_exact_4096_vs_4097_bytes():
    exact_4096 = "A" * 4096
    over_4097 = "A" * 4097
    assert RB.build_l1_folded_content(exact_4096, "read_file") == exact_4096
    folded = RB.build_l1_folded_content(over_4097, "read_file")
    assert folded != over_4097
    assert RB.L1_MARKER_TAG in folded
    marker_line = [ln for ln in folded.splitlines() if RB.L1_MARKER_TAG in ln][0]
    assert RB.utf8_len(marker_line) <= 256


def test_l3_marker_cap_under_256_bytes():
    m = RB.build_l3_compact_marker("X" * 50000, "very_long_readonly_tool_name_" + ("a" * 80))
    assert RB.L3_MARKER_TAG in m
    assert "50000" in m
    assert RB.utf8_len(m) <= 256


def test_l1_and_l3_folding_are_idempotent():
    big = "HEAD_LINE\n" + ("MID_DATA_0123456789\n" * 400) + "TAIL_LINE"
    f1 = RB.build_l1_folded_content(big, "read_file")
    f2 = RB.build_l1_folded_content(f1, "read_file")
    assert f1 == f2
    c1 = RB.build_l3_compact_marker(f1, "read_file")
    c2 = RB.build_l3_compact_marker(c1, "read_file")
    assert c1 == c2 and "原" in c1


# 9-12: Threshold +/-1 B tests around S=124k, 128k, C_read=150k
def test_threshold_s_124000_minus_and_plus_1_byte():
    # Build payload with 10 turns so old read-only turns are eligible for L1
    base = _build_conversation(10, 6000, sys_bytes=1000)
    cur = RB.estimate_outbound_prompt_bytes(base)
    delta = 124000 - cur
    assert delta > 0
    # Adjust system message to hit exact 124000 and 124001
    p_at_s = copy.deepcopy(base)
    p_at_s["messages"][0]["content"] += "X" * delta
    assert RB.estimate_outbound_prompt_bytes(p_at_s) == 124000
    res_at = RB.apply_layered_budget(p_at_s, RB.BudgetConfig(budget_mode="apply"))
    assert res_at.changed is False and res_at.hit_layer == "none"

    p_over_s = copy.deepcopy(base)
    p_over_s["messages"][0]["content"] += "X" * (delta + 1)
    assert RB.estimate_outbound_prompt_bytes(p_over_s) == 124001
    res_over = RB.apply_layered_budget(p_over_s, RB.BudgetConfig(budget_mode="apply"))
    assert res_over.changed is True and res_over.l1_folded_groups >= 1
    assert res_over.after_P_B <= 124000 and res_over.hit_layer == "L1_inline"


def test_threshold_l2_attachment_zone_allows_without_reject_up_to_c_read():
    # System + protected content lands at P=146,000 -> U = 150,000 == C_read (L2 allowed)
    payload = {"model": "gemini-4-neon", "messages": [{"role": "system", "content": "S" * 100}, {"role": "user", "content": "hi"}]}
    cur = RB.estimate_outbound_prompt_bytes(payload)
    payload["messages"][0]["content"] = "S" * (100 + (146000 - cur))
    assert RB.estimate_outbound_prompt_bytes(payload) == 146000
    res = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply", enable_overflow_400=True))
    assert res.after_U_B == 150000
    assert res.hit_layer == "L2_attach"
    assert res.overflow_detected is False
    assert res.reject_with_400 is False


def test_threshold_c_read_plus_1_triggers_overflow_and_respects_400_flag():
    payload = {"model": "gemini-4-neon", "messages": [{"role": "system", "content": "S" * 100}, {"role": "user", "content": "hi"}]}
    cur = RB.estimate_outbound_prompt_bytes(payload)
    payload["messages"][0]["content"] = "S" * (100 + (146001 - cur))
    assert RB.estimate_outbound_prompt_bytes(payload) == 146001

    # Default enable_overflow_400=False -> detects overflow & deficit=1, does NOT reject with 400
    r_safe = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply", enable_overflow_400=False))
    assert r_safe.hit_layer == "overflow"
    assert r_safe.overflow_detected is True
    assert r_safe.overflow_deficit_B == 1
    assert r_safe.reject_with_400 is False

    # Explicit enable_overflow_400=True -> returns 400 context_length_exceeded + /compact hint
    r_hard = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply", enable_overflow_400=True))
    assert r_hard.reject_with_400 is True
    assert r_hard.error_payload["error"]["code"] == "context_length_exceeded"
    assert "/compact" in r_hard.error_payload["error"]["message"]


def test_overflow_mode_strict_skips_l3_while_window_applies_l3():
    # 10 turns x 20,000 B -> even after L1 (turns 1..3 folded to ~2KB each, turns 4..9 kept in 6-group window)
    # P stays ~166k so U ~170k > C_read(150k). window tightens to (2 turns U 4 groups) and folds turns 4..5 + L3-compacts!
    payload = _build_conversation(10, 20000, sys_bytes=20000)
    r_strict = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply", overflow_mode="strict"))
    r_window = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply", overflow_mode="window"))
    assert r_strict.l3_folded_groups == 0
    assert r_strict.overflow_detected is True
    assert r_window.after_P_B < r_strict.after_P_B
    assert r_window.l3_folded_groups >= 1 or r_window.l1_folded_groups > r_strict.l1_folded_groups


# 13-22: Hard protection invariants (original immutability, parallel/out-of-order, unclosed, write/error/diff, references, first turn, recency)
def test_original_input_never_mutated():
    payload = _build_conversation(10, 18000, sys_bytes=15000)
    snapshot = copy.deepcopy(payload)
    res = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply"))
    assert res.changed is True
    assert payload == snapshot


def test_first_turn_goal_and_all_user_messages_protected():
    payload = _build_conversation(10, 18000, sys_bytes=15000)
    first_tool_orig = payload["messages"][3]["content"]
    user_origs = [m["content"] for m in payload["messages"] if m["role"] == "user"]
    res = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply", overflow_mode="window"))
    out_msgs = res.outbound_payload["messages"]
    # Turn 0 tool output protected as first_turn_goal
    assert out_msgs[3]["content"] == first_tool_orig
    # Every user message unchanged
    assert [m["content"] for m in out_msgs if m["role"] == "user"] == user_origs


def test_l1_recency_union_last_3_turns_and_last_6_groups():
    # 10 turns (groups 0..9): L1 protects turn 0 (first goal) + groups 4..9 (last 6 groups)
    payload = _build_conversation(10, 16000, sys_bytes=1000)
    res = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply", overflow_mode="strict"))
    out_msgs = res.outbound_payload["messages"]
    tool_msgs = [m for m in out_msgs if m["role"] == "tool"]
    assert len(tool_msgs) == 10
    # Groups 4..9 must remain untouched under L1
    for g in range(4, 10):
        assert RB.L1_MARKER_TAG not in tool_msgs[g]["content"]
    # At least one of groups 1..3 got folded
    assert any(RB.L1_MARKER_TAG in tool_msgs[g]["content"] for g in (1, 2, 3))


def test_parallel_and_out_of_order_tool_results_grouped_by_id():
    big_a = "A_READ_LINE\n" * 600
    big_b = "B_READ_LINE\n" * 600
    msgs: list[dict] = [
        {"role": "system", "content": "S" * 50000},
        *_make_ro_turn(0, 1000),
        {"role": "user", "content": "parallel read"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "par_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"p1.txt"}'}},
                {"id": "par_2", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"p2.txt"}'}},
            ],
        },
        # Deliberately out of order: par_2 before par_1
        {"role": "tool", "tool_call_id": "par_2", "name": "read_file", "content": big_b},
        {"role": "tool", "tool_call_id": "par_1", "name": "read_file", "content": big_a},
    ]
    for i in range(2, 10):
        msgs.extend(_make_ro_turn(i, 12000))
    msgs.append({"role": "user", "content": "done"})
    payload = {"model": "gemini-4-neon", "messages": msgs}
    res = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply"))
    out_tools = [m for m in res.outbound_payload["messages"] if m["role"] == "tool"]
    # Exact order & IDs preserved
    assert [m["tool_call_id"] for m in out_tools[:3]] == ["call_t0", "par_2", "par_1"]
    assert RB.L1_MARKER_TAG in out_tools[1]["content"]
    assert RB.L1_MARKER_TAG in out_tools[2]["content"]


def test_mixed_readonly_and_write_in_same_group_protects_whole_group():
    big_ro = "RO_DATA\n" * 1500
    msgs: list[dict] = [
        {"role": "system", "content": "S" * 60000},
        *_make_ro_turn(0, 1000),
        {"role": "user", "content": "read and edit"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "mix_ro", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}},
                {"id": "mix_wr", "type": "function", "function": {"name": "edit_file", "arguments": '{"path":"a.py"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "mix_ro", "name": "read_file", "content": big_ro},
        {"role": "tool", "tool_call_id": "mix_wr", "name": "edit_file", "content": "ok"},
    ]
    for i in range(2, 10):
        msgs.extend(_make_ro_turn(i, 12000))
    msgs.append({"role": "user", "content": "next"})
    res = RB.apply_layered_budget({"model": "gemini-4-neon", "messages": msgs}, RB.BudgetConfig(budget_mode="apply"))
    mix_ro_out = next(m for m in res.outbound_payload["messages"] if m.get("tool_call_id") == "mix_ro")
    assert mix_ro_out["content"] == big_ro  # Whole mixed group protected!


def test_unclosed_tool_call_group_hard_protected():
    big_ro = "UNCLOSED_RO\n" * 1500
    msgs: list[dict] = [
        {"role": "system", "content": "S" * 60000},
        *_make_ro_turn(0, 1000),
        {"role": "user", "content": "two calls"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "uc_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                {"id": "uc_2", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            ],
        },
        # uc_2 missing -> unclosed group!
        {"role": "tool", "tool_call_id": "uc_1", "name": "read_file", "content": big_ro},
    ]
    for i in range(2, 10):
        msgs.extend(_make_ro_turn(i, 12000))
    msgs.append({"role": "user", "content": "next"})
    res = RB.apply_layered_budget({"model": "gemini-4-neon", "messages": msgs}, RB.BudgetConfig(budget_mode="apply"))
    uc1 = next(m for m in res.outbound_payload["messages"] if m.get("tool_call_id") == "uc_1")
    assert uc1["content"] == big_ro


@pytest.mark.parametrize(
    "risky_content",
    [
        "Traceback (most recent call last):\n  File 'a.py', line 1\nValueError: bad\n" + ("x" * 9000),
        "Command exited with code 1\n" + ("x" * 9000),
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n-old\n+new\n" + ("x" * 9000),
        "AssertionError: expected 1 got 2\n" + ("x" * 9000),
        '{"ok": false, "reason": "denied"}\n' + ("x" * 9000),
    ],
)
def test_error_stack_nonzero_exit_and_diff_results_hard_protected(risky_content: str):
    msgs: list[dict] = [
        {"role": "system", "content": "S" * 60000},
        *_make_ro_turn(0, 1000),
        {"role": "user", "content": "inspect"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "err_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "err_1", "name": "read_file", "content": risky_content},
    ]
    for i in range(2, 10):
        msgs.extend(_make_ro_turn(i, 12000))
    msgs.append({"role": "user", "content": "next"})
    res = RB.apply_layered_budget({"model": "gemini-4-neon", "messages": msgs}, RB.BudgetConfig(budget_mode="apply"))
    out = next(m for m in res.outbound_payload["messages"] if m.get("tool_call_id") == "err_1")
    assert out["content"] == risky_content


def test_exit_code_zero_readonly_is_eligible_for_folding():
    ok_content = "status: exit code 0\n" + ("OK_LINE_DATA\n" * 1000)
    msgs: list[dict] = [
        {"role": "system", "content": "S" * 60000},
        *_make_ro_turn(0, 1000),
        {"role": "user", "content": "inspect"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "ok_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "ok_1", "name": "read_file", "content": ok_content},
    ]
    for i in range(2, 10):
        msgs.extend(_make_ro_turn(i, 12000))
    msgs.append({"role": "user", "content": "next"})
    res = RB.apply_layered_budget({"model": "gemini-4-neon", "messages": msgs}, RB.BudgetConfig(budget_mode="apply"))
    out = next(m for m in res.outbound_payload["messages"] if m.get("tool_call_id") == "ok_1")
    assert out["content"] != ok_content


def test_referenced_old_tool_result_is_hard_protected():
    big_ref = "IMPORTANT_SPEC_LINE\n" * 1000
    msgs: list[dict] = [
        {"role": "system", "content": "S" * 60000},
        *_make_ro_turn(0, 1000),
        {"role": "user", "content": "read spec"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "ref_spec", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"critical_spec.yaml"}'}}],
        },
        {"role": "tool", "tool_call_id": "ref_spec", "name": "read_file", "content": big_ref},
    ]
    for i in range(2, 10):
        msgs.extend(_make_ro_turn(i, 12000))
    # Current turn explicitly references critical_spec.yaml -> must protect ref_spec!
    msgs.append({"role": "user", "content": "Compare the values in critical_spec.yaml now."})
    res = RB.apply_layered_budget({"model": "gemini-4-neon", "messages": msgs}, RB.BudgetConfig(budget_mode="apply"))
    out = next(m for m in res.outbound_payload["messages"] if m.get("tool_call_id") == "ref_spec")
    assert out["content"] == big_ref


@pytest.mark.parametrize("tool_name", ["write_file", "edit_file", "run_command", "delete_file", "send_message", "apply_patch"])
def test_mutating_or_exec_tool_names_always_protected(tool_name: str):
    big_txt = "MUTATION_LOG\n" * 1000
    msgs: list[dict] = [
        {"role": "system", "content": "S" * 60000},
        *_make_ro_turn(0, 1000),
        {"role": "user", "content": "do action"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "mut_1", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "mut_1", "name": tool_name, "content": big_txt},
    ]
    for i in range(2, 10):
        msgs.extend(_make_ro_turn(i, 12000))
    msgs.append({"role": "user", "content": "next"})
    res = RB.apply_layered_budget({"model": "gemini-4-neon", "messages": msgs}, RB.BudgetConfig(budget_mode="apply"))
    out = next(m for m in res.outbound_payload["messages"] if m.get("tool_call_id") == "mut_1")
    assert out["content"] == big_txt


# 23-26: Mode semantics (off / shadow / apply) & 3.8 MB early exit removed for soft budget while keeping 3.8 MB hard limit
def test_shadow_mode_records_metrics_without_altering_outbound_bytes():
    payload = _build_conversation(10, 18000, sys_bytes=20000)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    out_raw, telem, err = RL.preprocess_chat_request_body(
        "/v1/chat/completions", raw, budget_mode="shadow", overflow_mode="window"
    )
    assert err is None
    assert telem is not None
    assert telem["budget_mode"] == "shadow"
    assert telem["budget_saved_B"] > 0
    assert telem["budget_after_B"] < telem["budget_before_B"]
    # Outbound messages MUST remain completely unfolded under shadow!
    out_obj = json.loads(out_raw.decode("utf-8"))
    assert out_obj["messages"] == payload["messages"]


def test_apply_mode_runs_below_3_8mb_early_exit_and_reduces_outbound_bytes():
    payload = _build_conversation(10, 18000, sys_bytes=20000)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert len(raw) < 3800000  # Previously skipped by 3.8 MB early exit!
    out_raw, telem, err = RL.preprocess_chat_request_body(
        "/v1/chat/completions", raw, budget_mode="apply", overflow_mode="window"
    )
    assert err is None
    assert telem is not None and telem["budget_saved_B"] > 0
    assert len(out_raw) < len(raw)


def test_hard_3_8mb_ceiling_still_enforced_when_hard_protected_exceeds_3_8mb():
    """History vs v2.1 P0-2 diff:
    - Legacy v2 test asserted `len(out_raw) < 3800000`, which passed only because legacy
      `fit_messages_within_budget` silently deleted the earliest 5 user turns in apply/shadow/off.
    - v2.1 P0-2 forbids silently deleting ANY `role=='user'` message in ALL modes (off/shadow/apply):
      * Under enable_overflow_400=False: all 20 user turns remain 100% intact and explicit overflow
        telemetry (`overflow_detected=True`, `protected_floor_exceeded=True`, `overflow_deficit_B > 0`) is recorded.
      * Under enable_overflow_400=True (apply): returns 400 `context_length_exceeded` with `/compact` hint.
    """
    msgs = [{"role": "system", "content": "SYS"}]
    for i in range(20):
        msgs.append({"role": "user", "content": f"U{i:02d}_" + ("Z" * 250000)})
        msgs.append({"role": "assistant", "content": "ok"})
    orig_users = [m["content"] for m in msgs if m["role"] == "user"]
    raw = json.dumps({"model": "gemini-4-neon", "messages": msgs}).encode("utf-8")
    assert len(raw) > 3800000

    for bm in ("off", "shadow", "apply"):
        out_raw, telem, err = RL.preprocess_chat_request_body(
            "/v1/chat/completions", raw, max_prompt_bytes=3800000, budget_mode=bm, enable_overflow_400=False
        )
        assert err is None
        out_obj = json.loads(out_raw.decode("utf-8"))
        assert [m["content"] for m in out_obj["messages"] if m["role"] == "user"] == orig_users
        assert telem is not None and telem.get("overflow_detected") is True
        assert telem.get("protected_floor_exceeded") is True
        assert int(telem.get("overflow_deficit_B", 0)) > 0

    _, telem_400, err_400 = RL.preprocess_chat_request_body(
        "/v1/chat/completions", raw, max_prompt_bytes=3800000, budget_mode="apply", enable_overflow_400=True
    )
    assert err_400 is not None
    assert err_400["error"]["code"] == "context_length_exceeded"
    assert "/compact" in err_400["error"]["message"]
    assert telem_400 is not None and telem_400.get("overflow_detected") is True


# 27-29: Attachments 9 / 10 / 11 slot preservation (newest attachments never silently lost)
@pytest.mark.parametrize("attach_count,expected_kept", [(9, 9), (10, 9), (11, 9)])
def test_attachments_9_10_11_preserve_newest_9_under_budget_apply(attach_count: int, expected_kept: int):
    msgs = [{"role": "system", "content": "S" * 40000}]
    for i in range(attach_count):
        msgs.append({
            "role": "user",
            "content": [
                {"type": "text", "text": f"img turn {i}"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,IMG_{i}"}},
            ],
        })
    raw = json.dumps({"model": "gemini-4-neon", "messages": msgs}).encode("utf-8")
    out_raw, _, err = RL.preprocess_chat_request_body("/v1/chat/completions", raw, budget_mode="apply")
    assert err is None
    out_obj = json.loads(out_raw.decode("utf-8"))
    kept = []
    for m in out_obj["messages"][1:]:
        for p in m["content"]:
            if isinstance(p, dict) and p.get("type") == "image_url":
                kept.append(p["image_url"]["url"])
    assert len(kept) == expected_kept
    assert kept == [f"data:image/png;base64,IMG_{i}" for i in range(attach_count - expected_kept, attach_count)]


# 30: End-to-end HTTP relay test for budget_mode=apply & optional 400 overflow guard
def test_e2e_relay_budget_apply_and_optional_400(tmp_path: Path):
    seen_sizes: list[int] = []

    class MockUp(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen_sizes.append(n)
            self.rfile.read(n)
            ok = b'{"id":"ok","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ok)))
            self.end_headers()
            self.wfile.write(ok)

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), MockUp)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    obs = tmp_path / "budget_e2e.jsonl"
    cfg = RL.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="k",
        budget_mode="apply",
        overflow_mode="window",
        enable_overflow_400=True,
        observability_log_path=obs,
    )
    rsrv = RL.RelayHTTPServer(("127.0.0.1", 0), RL.make_relay_handler(cfg))
    threading.Thread(target=rsrv.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        # 1. Foldable long conversation shrinks before hitting upstream
        p1 = _build_conversation(10, 18000, sys_bytes=20000)
        raw1 = json.dumps(p1).encode("utf-8")
        req1 = urllib.request.Request(f"http://127.0.0.1:{rsrv.server_port}/v1/chat/completions", data=raw1, method="POST")
        with opener.open(req1, timeout=5) as r:
            assert r.status == 200
            r.read()
        assert len(seen_sizes) == 1 and seen_sizes[0] < len(raw1)

        # 2. Unfoldable hard-protected > C_read returns 400 context_length_exceeded when enable_overflow_400=True
        p2 = {"model": "gemini-4-neon", "messages": [{"role": "system", "content": "S" * 160000}, {"role": "user", "content": "hi"}]}
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{rsrv.server_port}/v1/chat/completions",
            data=json.dumps(p2).encode("utf-8"),
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            opener.open(req2, timeout=5)
        assert exc.value.code == 400
        err_obj = json.loads(exc.value.read().decode("utf-8"))
        assert err_obj["error"]["code"] == "context_length_exceeded"
        assert len(seen_sizes) == 1  # Never hit upstream!
    finally:
        rsrv.shutdown()
        rsrv.server_close()
        up.shutdown()
        up.server_close()


# 31: 100 synthetic replay invariance test (100% original input, protected set, IDs, order intact)
def test_100_synthetic_replays_preserve_input_protected_set_ids_and_order():
    rng = random.Random(20261216)
    for case_idx in range(100):
        num_turns = rng.randint(4, 14)
        msgs: list[dict] = [{"role": "system", "content": "SYS_" + ("R" * rng.randint(5000, 45000))}]
        protected_ids: set[str] = set()
        all_call_ids: list[str] = []
        for t in range(num_turns):
            msgs.append({"role": "user", "content": f"Turn {t} user directive"})
            is_risky = (t == 0) or (rng.random() < 0.25)
            tname = rng.choice(["edit_file", "run_command"]) if (is_risky and t > 0) else "read_file"
            has_err = (not is_risky) and (rng.random() < 0.2)
            n_calls = rng.choice([1, 1, 2])
            tcs = []
            tool_res = []
            for k in range(n_calls):
                cid = f"c_{case_idx}_{t}_{k}"
                all_call_ids.append(cid)
                tcs.append({"id": cid, "type": "function", "function": {"name": tname, "arguments": f'{{"i":{k}}}'}})
                body = ("Traceback (most recent call last):\nValueError: x\n" if has_err else "OK_中文_🚀\n") * rng.randint(200, 900)
                tool_res.append({"role": "tool", "tool_call_id": cid, "name": tname, "content": body})
            if n_calls == 2 and rng.random() < 0.5:
                tool_res.reverse()  # Out-of-order results
            if t == 0 or is_risky or has_err:
                protected_ids.update(tc["id"] for tc in tcs)
            msgs.append({"role": "assistant", "content": None, "tool_calls": tcs})
            msgs.extend(tool_res)
            msgs.append({"role": "assistant", "content": f"Ack {t}"})
        msgs.append({"role": "user", "content": "Final current question"})

        payload = {"model": "gemini-4-neon", "messages": msgs}
        orig_snapshot = copy.deepcopy(payload)
        res = RB.apply_layered_budget(payload, RB.BudgetConfig(budget_mode="apply", overflow_mode="window"))

        # 1. Original input 100% immutable
        assert payload == orig_snapshot
        out_msgs = res.outbound_payload["messages"]
        # 2. Message count, roles, tool_call IDs, names, arguments, and exact order 100% preserved
        assert len(out_msgs) == len(orig_snapshot["messages"])
        assert [m["role"] for m in out_msgs] == [m["role"] for m in orig_snapshot["messages"]]
        for om, nm in zip(orig_snapshot["messages"], out_msgs):
            if om["role"] in ("system", "user"):
                assert nm == om
            elif om["role"] == "assistant":
                assert nm == om
            elif om["role"] == "tool":
                assert nm["tool_call_id"] == om["tool_call_id"]
                assert nm.get("name") == om.get("name")
                if om["tool_call_id"] in protected_ids:
                    assert nm["content"] == om["content"]
        # 3. Repeated application is idempotent
        res2 = RB.apply_layered_budget(res.outbound_payload, RB.BudgetConfig(budget_mode="apply", overflow_mode="window"))
        assert res2.outbound_payload == res.outbound_payload


# 32: Runtime config parses WO-03 budget parameters cleanly
def test_runtime_config_parses_budget_calibration_parameters(tmp_path: Path):
    rc = _load("runtime_config.py", "rc_wo03_budget_test")
    cfg = rc.load_stack_config(
        root=tmp_path,
        env={
            "WEBQUOTA_BUDGET_C_READ_BYTES": "150000",
            "WEBQUOTA_BUDGET_RESERVE_BYTES": "4000",
            "WEBQUOTA_BUDGET_INLINE_TARGET_BYTES": "124000",
            "WEBQUOTA_ENABLE_OVERFLOW_400": "0",
            "WEBQUOTA_RELAY_BUDGET_MODE": "shadow",
        },
        probe_proxy=False,
    )
    assert cfg.relay.budget_c_read_bytes == 150000
    assert cfg.relay.budget_reserve_bytes == 4000
    assert cfg.relay.budget_inline_target_bytes == 124000
    assert cfg.relay.enable_overflow_400 is False
    assert cfg.relay_policy.budget_mode == "shadow"


# ---------------------------------------------------------------------------
# v2.1 P0-2 Formal Regressions: Explicit Whitelist, Unicode/Cross-turn Refs,
# Mixed Parallel Group Protection, Full Protected-Set Invariant, Calibration Parity
# ---------------------------------------------------------------------------

def _build_12_turn_targeted_payload(
    *,
    target_tool_name: str,
    target_path: str = "doc_1.txt",
    last_user_text: str = "继续做当前最新步骤。",
    prev_user_text: str | None = None,
    result_size: int = 13000,
    extra_parallel_tool: str | None = None,
) -> dict:
    msgs: list[dict] = [{"role": "system", "content": "SYS_KEEP_" + ("S" * 4000)}]
    msgs.append({"role": "user", "content": "第1轮总目标：核查仓库。"})
    msgs.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_g0", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"goal.txt"}'}}],
    })
    msgs.append({"role": "tool", "tool_call_id": "call_g0", "name": "read_file", "content": "G" * 13000})

    msgs.append({"role": "user", "content": f"第2轮：查看 {target_path}"})
    tcs = [{
        "id": "call_target",
        "type": "function",
        "function": {"name": target_tool_name, "arguments": json.dumps({"path": target_path}, ensure_ascii=False)},
    }]
    if extra_parallel_tool:
        tcs.append({
            "id": "call_target_par",
            "type": "function",
            "function": {"name": extra_parallel_tool, "arguments": json.dumps({"path": "par.txt"}, ensure_ascii=False)},
        })
    msgs.append({"role": "assistant", "content": None, "tool_calls": tcs})
    msgs.append({"role": "tool", "tool_call_id": "call_target", "name": target_tool_name, "content": "T" * result_size})
    if extra_parallel_tool:
        msgs.append({"role": "tool", "tool_call_id": "call_target_par", "name": extra_parallel_tool, "content": "P" * result_size})

    for t in range(2, 12):
        u_txt = prev_user_text if (t == 10 and prev_user_text is not None) else (last_user_text if t == 11 else f"第{t+1}轮常规检查")
        msgs.append({"role": "user", "content": u_txt})
        if t < 11:
            cid = f"call_g{t}"
            msgs.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": cid, "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": f"log_{t}.txt"})}}],
            })
            msgs.append({"role": "tool", "tool_call_id": cid, "name": "read_file", "content": "L" * 13000})

    tools = [
        {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": target_tool_name, "parameters": {"type": "object"}}},
    ]
    if extra_parallel_tool:
        tools.append({"type": "function", "function": {"name": extra_parallel_tool, "parameters": {"type": "object"}}})
    return {"model": "gemini-4-neon", "messages": msgs, "tools": tools}


@pytest.mark.parametrize("tool_name", [
    "writeFile",
    "editFile",
    "write_file",
    "runCommand",
    "deleteFile",
    "applyPatch",
    "custom_operation",
    "opaquePluginAction",
])
def test_v21_p02_whitelist_protects_camelcase_writes_and_unknown_tools(tool_name: str):
    payload = _build_12_turn_targeted_payload(target_tool_name=tool_name)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    out_raw, _, err = RL.preprocess_chat_request_body("/v1/chat/completions", raw, budget_mode="apply")
    assert err is None
    out_obj = json.loads(out_raw.decode("utf-8"))
    target_msg = next(m for m in out_obj["messages"] if m.get("tool_call_id") == "call_target")
    assert len(target_msg["content"].encode("utf-8")) == 13000


def test_v21_p02_mixed_parallel_group_protects_entire_group():
    # read_file paired with unknown custom_operation in the same parallel assistant turn -> BOTH protected
    payload = _build_12_turn_targeted_payload(
        target_tool_name="read_file",
        extra_parallel_tool="custom_operation",
    )
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    out_raw, _, err = RL.preprocess_chat_request_body("/v1/chat/completions", raw, budget_mode="apply")
    assert err is None
    out_obj = json.loads(out_raw.decode("utf-8"))
    m1 = next(m for m in out_obj["messages"] if m.get("tool_call_id") == "call_target")
    m2 = next(m for m in out_obj["messages"] if m.get("tool_call_id") == "call_target_par")
    assert len(m1["content"].encode("utf-8")) == 13000
    assert len(m2["content"].encode("utf-8")) == 13000


def test_v21_p02_unicode_chinese_filename_and_cross_turn_continuation_protection():
    # 1) Chinese filename directly referenced in latest user turn
    p_cn = _build_12_turn_targeted_payload(
        target_tool_name="read_file",
        target_path="docs/项目说明.txt",
        last_user_text="请核对刚才读取的 项目说明.txt 原文。",
    )
    out_cn, _, _ = RL.preprocess_chat_request_body(
        "/v1/chat/completions", json.dumps(p_cn, ensure_ascii=False).encode("utf-8"), budget_mode="apply"
    )
    m_cn = next(m for m in json.loads(out_cn.decode("utf-8"))["messages"] if m.get("tool_call_id") == "call_target")
    assert len(m_cn["content"].encode("utf-8")) == 13000

    # 2) Cross-turn continuation ("按上一条继续" / "continue") pointing back to doc_1.txt
    for cont in ("按上一条继续", "同上，请继续", "continue"):
        p_ct = _build_12_turn_targeted_payload(
            target_tool_name="read_file",
            target_path="doc_1.txt",
            prev_user_text="请逐字核对 doc_1.txt 全文，不要遗漏。",
            last_user_text=cont,
        )
        out_ct, _, _ = RL.preprocess_chat_request_body(
            "/v1/chat/completions", json.dumps(p_ct, ensure_ascii=False).encode("utf-8"), budget_mode="apply"
        )
        m_ct = next(m for m in json.loads(out_ct.decode("utf-8"))["messages"] if m.get("tool_call_id") == "call_target")
        assert len(m_ct["content"].encode("utf-8")) == 13000, f"failed cross-turn protection for {cont!r}"


def test_v21_p02_calibration_parity_between_telemetry_and_budget_p():
    minimal = {
        "model": "gemini-4-neon",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
    }
    raw = json.dumps(minimal, ensure_ascii=False).encode("utf-8")
    feats = RL.extract_sanitized_request_features("/v1/chat/completions", raw)
    p_budget = RB.estimate_outbound_prompt_bytes(minimal)
    assert feats["prompt_est_B"] == p_budget
    _, telem, _ = RL.preprocess_chat_request_body("/v1/chat/completions", raw, budget_mode="shadow")
    assert telem is not None
    assert telem["telemetry_est_B"] == telem["budget_P_B"] == p_budget


def test_v21_p02_final_outbound_protected_set_100pct_invariants():
    # Assert system, first-turn goal, ALL user turns, write tool, error stack, diff, current turn,
    # key attachment, and tool_call_id pairing remain 100% unaltered in the final outbound copy.
    msgs = [
        {"role": "system", "content": "SYS_IMMUTABLE_" + ("S" * 3000)},
        {"role": "user", "content": "FIRST_TURN_GOAL_EXACT"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c_goal", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"goal.md"}'}}],
        },
        {"role": "tool", "tool_call_id": "c_goal", "name": "read_file", "content": "GOAL_BODY_" + ("G" * 12000)},
        # Fold-eligible old read-only group
        {"role": "user", "content": "USER_OLD_READ"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c_ro", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"scrap.log"}'}}],
        },
        {"role": "tool", "tool_call_id": "c_ro", "name": "read_file", "content": "SCRAP_" + ("R" * 25000)},
        # Write tool
        {"role": "user", "content": "USER_WRITE"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c_wr", "type": "function", "function": {"name": "writeFile", "arguments": '{"path":"app.py"}'}}],
        },
        {"role": "tool", "tool_call_id": "c_wr", "name": "writeFile", "content": "WRITE_OK_" + ("W" * 12000)},
        # Error stack
        {"role": "user", "content": "USER_ERR"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c_err", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"err.log"}'}}],
        },
        {"role": "tool", "tool_call_id": "c_err", "name": "read_file", "content": "Traceback (most recent call last):\nValueError: boom\n" + ("E" * 12000)},
        # Diff
        {"role": "user", "content": "USER_DIFF"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c_diff", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"patch.diff"}'}}],
        },
        {"role": "tool", "tool_call_id": "c_diff", "name": "read_file", "content": "diff --git a/x.py b/x.py\n@@ -1,2 +1,2 @@\n" + ("D" * 12000)},
    ]
    for i in range(6):
        msgs.extend(_make_ro_turn(10 + i, 14000))
    msgs.append({
        "role": "user",
        "content": [
            {"type": "text", "text": "CURRENT_TURN_ATTACHMENT_CHECK"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,KEY_IMG_999"}},
        ],
    })
    payload = {
        "model": "gemini-4-neon",
        "messages": msgs,
        "tools": [
            {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "writeFile", "parameters": {"type": "object"}}},
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    out_raw, telem, err = RL.preprocess_chat_request_body("/v1/chat/completions", raw, budget_mode="apply")
    assert err is None and telem is not None and telem["budget_saved_B"] > 0
    out_msgs = json.loads(out_raw.decode("utf-8"))["messages"]
    assert len(out_msgs) == len(msgs)
    assert out_msgs[0] == msgs[0]
    assert [m["content"] for m in out_msgs if m["role"] == "user"] == [m["content"] for m in msgs if m["role"] == "user"]
    by_id_orig = {m["tool_call_id"]: m["content"] for m in msgs if m.get("role") == "tool"}
    by_id_out = {m["tool_call_id"]: m["content"] for m in out_msgs if m.get("role") == "tool"}
    assert list(by_id_out.keys()) == list(by_id_orig.keys())
    for protected_id in ("c_goal", "c_wr", "c_err", "c_diff"):
        assert by_id_out[protected_id] == by_id_orig[protected_id]
    assert len(by_id_out["c_ro"]) < len(by_id_orig["c_ro"])
    assert out_msgs[-1] == msgs[-1]


def test_v30_ultra_high_c_read_configurable_and_hot_reloadable(tmp_path: Path):
    """v3.0: budget_c_read_bytes defaults to 150,000 B for backward compatibility,
    and scales cleanly to Ultra 300 KB / 500 KB via stack-config.json or hot reload."""
    rc = _load("runtime_config.py", "runtime_config_v30_cread")
    cfg_file = tmp_path / "stack-config.json"

    # Default remains 150,000 B
    cfg_default = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
    assert cfg_default.relay.budget_c_read_bytes == 150000
    assert RB.DEFAULT_C_READ_BYTES == 150000

    # Configure 300 KB and 500 KB via stack-config.json (no hardcoded 150 KB cap)
    for target_c_read in (300000, 500000):
        cfg_file.write_text(json.dumps({"relay": {"budget_c_read_bytes": target_c_read}}), encoding="utf-8")
        cfg = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
        assert cfg.relay.budget_c_read_bytes == target_c_read
        assert rc.read_hot_budget_c_read_bytes(cfg_file, env={}) == target_c_read

        # Payload of (target_c_read - 12000) bytes stays cleanly in L2_attach with zero overflow
        user_blob = "U" * (target_c_read - 12000)
        payload = {"model": "gemini-4-neon", "messages": [{"role": "user", "content": user_blob}]}
        bcfg = RB.BudgetConfig(budget_mode="apply", c_read_bytes=target_c_read)
        assert bcfg.effective_c_read == target_c_read
        res = RB.apply_layered_budget(payload, bcfg)
        assert res.hit_layer == "L2_attach"
        assert res.overflow_detected is False
        assert res.reject_with_400 is False

    # Hot-update fallback safety: corrupt JSON fails closed to fallback value
    cfg_file.write_text("{corrupt", encoding="utf-8")
    assert rc.read_hot_budget_c_read_bytes(cfg_file, env={}, fallback=300000) == 300000
