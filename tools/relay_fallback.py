"""Non-streaming fallback, pre-commit SSE fallback, and non-stream guard helpers for local-relay.py.

Extracted from `relay_stream.py` to keep every relay module cohesive and under 1,000 lines.
Preserves:
  - v2.1 P0-1 attempt ledger & mutual exclusion
  - v2.2 delayed header commit (never commit early on `: ping` keepalives or 422 contract checks)
  - Citation stripping & late-reasoning scrubbing
Pure Python 3.10+ standard library, zero third-party dependencies.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import time
import urllib.error
from pathlib import Path
from typing import Any

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from relay_observability import (
    _classify_http_status,
    _round_ms,
)
from relay_preprocess import (
    build_nonstream_fallback_body,
    completion_json_to_sse_chunks,
)
from relay_transport import (
    RequestAttemptLedger,
    is_retryable_sse_error,
)


def _load_sibling_module(mod_name: str, filename: str):
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    mod_path = Path(__file__).resolve().parent / filename
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _obs(
    handler: Any,
    config: Any,
    *,
    rid: str,
    attempt: int,
    final: bool,
    route_path: str,
    features: dict,
    preprocess_ms: float | None,
    ttfb_sec: float | None,
    first_content_sec: float | None,
    first_emit_sec: float | None,
    total_sec: float | None,
    cancelled: bool,
    status: int,
    retry_reason: str,
    result_class: str,
    committed: bool | None = None,
    stop_reason: str | None = None,
) -> None:
    handler._emit_observe(
        config,
        rid=rid,
        attempt=attempt,
        final=final,
        method=handler.command,
        route=route_path,
        features=features,
        preprocess_ms=preprocess_ms,
        ttfb_event_ms=_round_ms(ttfb_sec),
        first_content_ms=_round_ms(first_content_sec),
        first_emit_ms=_round_ms(first_emit_sec),
        total_ms=_round_ms(total_sec),
        cancelled=cancelled,
        status=status,
        retry_reason=retry_reason,
        result_class=result_class,
        committed=committed,
        stop_reason=stop_reason,
    )


def _write_chunks_through_cite(
    handler: Any,
    chunks: list[bytes],
    cite_pipe: Any,
    *,
    finalize: bool = True,
) -> tuple[bool, float | None]:
    """Write buffered SSE chunks through optional `cite_pipe`. Returns `(cancelled, t_first_emit)`."""
    t_first_emit: float | None = None
    try:
        wrote_any = False
        for ch in chunks:
            out_b = cite_pipe.feed(ch) if cite_pipe is not None else ch
            if out_b:
                handler.wfile.write(out_b)
                wrote_any = True
        if finalize and cite_pipe is not None:
            tail_b = cite_pipe.finalize()
            if tail_b:
                handler.wfile.write(tail_b)
                wrote_any = True
        if wrote_any:
            handler.wfile.flush()
            t_first_emit = handler.monotonic_fn()
        return False, t_first_emit
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        return True, t_first_emit


def _clone_observe_guard_ctx(guard_mod: Any, guard_ctx: Any):
    return guard_mod.GuardContext(
        guard_mode="observe",
        mode=guard_ctx.mode,
        named_tool=guard_ctx.named_tool,
        declared_tools=guard_ctx.declared_tools,
        read_only_tools=guard_ctx.read_only_tools,
        local_task=guard_ctx.local_task,
        capability_verified=guard_ctx.capability_verified,
        read_only=guard_ctx.read_only,
        remaining_retries=0,
        single_candidate=guard_ctx.single_candidate,
        stateless=guard_ctx.stateless,
        user_asked_for_link=guard_ctx.user_asked_for_link,
    )


def _build_stream_obs_from_parser(guard_mod: Any, parser: Any, *, committed: bool = False):
    if parser.saw_tool_calls:
        calls = parser.aggregator.materialize()
        clean = parser.is_clean_complete and not parser.aggregator.overflowed
        return guard_mod.StreamObservation(
            kind="valid_call" if clean else "partial_call",
            http_status=200,
            text=parser.text,
            committed=committed,
            complete=clean,
            finish_reason=parser.finish_reason,
            saw_done=parser.saw_done,
            saw_tool_calls=True,
            tool_calls=calls,
        )
    if not parser.is_clean_complete:
        return guard_mod.StreamObservation(kind="unexpected_eof", http_status=200, text=parser.text, complete=False)
    return guard_mod.StreamObservation(
        kind="text",
        http_status=200,
        text=parser.text,
        committed=committed,
        complete=True,
        finish_reason=parser.finish_reason,
        saw_done=parser.saw_done,
    )


def try_nonstream_sse_fallback(
    handler: Any,
    config: Any,
    request_body: bytes,
    *,
    emit_role: bool,
    emit_reasoning: bool,
    rid: str,
    ledger: RequestAttemptLedger,
    route_path: str,
    features: dict,
    preprocess_ms: float | None,
) -> tuple[list[bytes], str]:
    """Single-shot pre-commit non-stream fallback governed strictly by `ledger` (v2.1 P0-1)."""
    if not ledger.can_retry("empty_stream_fallback", handler.monotonic_fn()):
        return [], "retry_blocked"

    has_tools = False
    declared_tools: frozenset[str] = frozenset()
    try:
        parsed_req = json.loads(request_body.decode("utf-8"))
        if isinstance(parsed_req, dict) and isinstance(parsed_req.get("tools"), list) and parsed_req["tools"]:
            has_tools = True
            names: set[str] = set()
            for spec in parsed_req["tools"]:
                if not isinstance(spec, dict):
                    continue
                fn_spec = spec.get("function") if spec.get("type") == "function" else spec
                if isinstance(fn_spec, dict) and isinstance(fn_spec.get("name"), str) and fn_spec["name"].strip():
                    names.add(fn_spec["name"].strip())
            declared_tools = frozenset(names)
    except (UnicodeDecodeError, ValueError):
        pass

    mode = "fence_nudge" if has_tools else "raw"
    nonstream_body = build_nonstream_fallback_body(request_body, mode=mode)
    if not nonstream_body:
        return [], "none"

    delay = min(max(0.0, float(config.transient_retry_delay_sec)), 1.0)
    if delay > 0.0:
        if not ledger.has_budget_for_wait(delay, handler.monotonic_fn()):
            ledger.stop_retries("deadline_exceeded")
            return [], "deadline_exceeded"
        time.sleep(delay)

    t_fb_start = handler.monotonic_fn()
    fb_timeout = ledger.effective_timeout(config.upstream_timeout_sec, t_fb_start)
    if not ledger.can_retry("empty_stream_fallback", t_fb_start) or fb_timeout <= 0.0:
        ledger.stop_retries("deadline_exceeded")
        return [], "deadline_exceeded"

    cur_attempt = ledger.consume_retry("empty_stream_fallback")
    reason = f"sse_empty_{mode}"
    fb_req = handler._build_upstream_request(config, nonstream_body)
    raw = b""
    try:
        with handler._open_upstream(fb_req, timeout=fb_timeout, ledger=ledger) as fb_resp:
            t_fb_head = handler.monotonic_fn()
            fb_status = fb_resp.status if hasattr(fb_resp, "status") else fb_resp.code
            raw = fb_resp.read()
            if fb_status != 200:
                ledger.check_http_error_terminal(fb_status, raw)
                ledger.stop_retries(f"fallback_http_{fb_status}")
                _obs(
                    handler, config, rid=rid, attempt=cur_attempt, final=False, route_path=route_path,
                    features=features, preprocess_ms=preprocess_ms, ttfb_sec=t_fb_head - t_fb_start,
                    first_content_sec=None, first_emit_sec=None, total_sec=handler.monotonic_fn() - t_fb_start,
                    cancelled=False, status=fb_status, retry_reason=reason,
                    result_class=_classify_http_status(fb_status), committed=ledger.committed,
                    stop_reason=ledger.terminal_stop_reason,
                )
                return [], reason
    except urllib.error.HTTPError as err:
        fb_status, err_raw = err.code, b""
        try:
            err_raw = err.read()
        except Exception:
            pass
        finally:
            try:
                err.close()
            except Exception:
                pass
        ledger.check_http_error_terminal(fb_status, err_raw)
        ledger.stop_retries(f"fallback_http_{fb_status}")
        now_e = handler.monotonic_fn()
        _obs(
            handler, config, rid=rid, attempt=cur_attempt, final=False, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms, ttfb_sec=now_e - t_fb_start,
            first_content_sec=None, first_emit_sec=None, total_sec=now_e - t_fb_start,
            cancelled=False, status=fb_status, retry_reason=reason,
            result_class=_classify_http_status(fb_status), committed=ledger.committed,
            stop_reason=ledger.terminal_stop_reason,
        )
        return [], reason
    except (OSError, http.client.HTTPException):
        ledger.stop_retries("fallback_connect_error")
        _obs(
            handler, config, rid=rid, attempt=cur_attempt, final=False, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms, ttfb_sec=None, first_content_sec=None,
            first_emit_sec=None, total_sec=handler.monotonic_fn() - t_fb_start, cancelled=False,
            status=502, retry_reason=reason, result_class="upstream_connect_error",
            committed=ledger.committed, stop_reason=ledger.terminal_stop_reason,
        )
        return [], reason

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        ledger.stop_retries("fallback_invalid_json")
        return [], reason
    if not isinstance(parsed, dict):
        ledger.stop_retries("fallback_invalid_payload")
        return [], reason

    if ledger.tool_choice_mode in ("required", "named"):
        choices = parsed.get("choices")
        ch0 = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        msg0 = ch0.get("message") if isinstance(ch0.get("message"), dict) else {}
        tcs = msg0.get("tool_calls")
        if not isinstance(tcs, list) or not tcs:
            ledger.stop_retries("required_tool_unsatisfied")
            return [], "required_tool_unsatisfied"
        rg_mod = _load_sibling_module("relay_guard", "relay_guard.py")
        if rg_mod is not None:
            ok_tc, err_tc = rg_mod.validate_tool_calls(
                tcs, declared_tools=declared_tools, mode=ledger.tool_choice_mode, named_tool=ledger.named_tool
            )
            if not ok_tc:
                stop_code = "named_tool_unsatisfied" if ledger.tool_choice_mode == "named" else "tool_contract_unsatisfied"
                ledger.stop_retries(err_tc or stop_code)
                return [], stop_code
        elif ledger.tool_choice_mode == "named" and ledger.named_tool:
            if not all(
                isinstance(tc, dict) and isinstance(tc.get("function"), dict) and tc["function"].get("name") == ledger.named_tool
                for tc in tcs
            ):
                ledger.stop_retries("named_tool_unsatisfied")
                return [], "named_tool_unsatisfied"

    if getattr(config, "cite_strip_enabled", True):
        rcite = _load_sibling_module("relay_cite", "relay_cite.py")
        if rcite is not None:
            rcite.cite_json_dict(parsed)

    events = completion_json_to_sse_chunks(parsed, emit_role=emit_role, emit_reasoning=emit_reasoning)
    return (events, reason) if events else ([], reason)


def stream_chat_sse_with_fallback(
    handler: Any,
    upstream_resp: Any,
    config: Any,
    request_body: bytes,
    *,
    rid: str,
    ledger: RequestAttemptLedger,
    route_path: str,
    features: dict,
    t_req_start: float,
    t_up_start: float,
    preprocess_ms: float | None,
    retry_reason: str,
    allow_fallback: bool = True,
    guard_mod=None,
    guard_ctx=None,
    make_cite_pipeline,
) -> None:
    t_first_event: float | None = None
    t_first_content: float | None = None
    t_first_emit: float | None = None
    cancelled = False
    status = 200
    swallowed_error_line: bytes | None = None
    saw_role = saw_reasoning = saw_output = saw_done = saw_error_frame_forwarded = False
    headers_committed = False
    pending_lines: list[bytes] = []
    pending_bytes = 0
    skip_next_blank = False
    passive_obs = guard_mod.PassiveStreamObserver() if (guard_mod is not None and guard_ctx is not None) else None
    guard_cfg = (
        guard_mod.GuardConfig(
            guard_mode=config.guard_mode, anchor=config.anchor,
            prelude_ms=config.guard_prelude_ms, content_ms=config.guard_content_ms,
        )
        if guard_mod is not None else None
    )
    resp_headers = None
    cite_pipe = make_cite_pipeline(config)

    def _write_sse_bytes(raw_bytes: bytes) -> None:
        nonlocal t_first_emit
        if not raw_bytes:
            return
        out_b = cite_pipe.feed(raw_bytes) if cite_pipe is not None else raw_bytes
        if out_b:
            handler.wfile.write(out_b)
            handler.wfile.flush()
            if t_first_emit is None:
                t_first_emit = handler.monotonic_fn()

    def _flush_sse_tail() -> None:
        nonlocal t_first_emit
        if cite_pipe is None:
            return
        tail_b = cite_pipe.finalize()
        if tail_b:
            handler.wfile.write(tail_b)
            handler.wfile.flush()
            if t_first_emit is None:
                t_first_emit = handler.monotonic_fn()

    def _commit_headers_and_pending() -> bool:
        nonlocal headers_committed, pending_bytes
        if headers_committed:
            return False
        c_err = handler._send_sse_headers(status, resp_headers)
        headers_committed = True
        ledger.mark_committed()
        if c_err:
            ledger.mark_cancelled()
            return True
        if pending_lines:
            try:
                _write_sse_bytes(b"".join(pending_lines))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                ledger.mark_cancelled()
                return True
            pending_lines.clear()
            pending_bytes = 0
        return False

    with upstream_resp:
        status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
        resp_headers = upstream_resp.headers
        read_fn = getattr(upstream_resp, "read1", None) or upstream_resp.read
        buf = b""
        try:
            while True:
                chunk = read_fn(4096)
                if not chunk:
                    break
                now_chunk = handler.monotonic_fn()
                if t_first_event is None:
                    t_first_event = now_chunk
                if passive_obs is not None:
                    passive_obs.feed(chunk)
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    full_line = line + b"\n"
                    stripped = line.strip()
                    if not headers_committed:
                        if stripped.startswith(b":"):
                            skip_next_blank = True
                            continue
                        if not stripped and skip_next_blank:
                            skip_next_blank = False
                            continue
                        skip_next_blank = False

                    should_commit_now = False
                    if stripped.startswith(b"data:"):
                        data_part = stripped[5:].strip()
                        if data_part == b"[DONE]":
                            saw_done = True
                            should_commit_now = True
                        elif data_part:
                            try:
                                ev = json.loads(data_part.decode("utf-8"))
                            except (UnicodeDecodeError, json.JSONDecodeError):
                                ev = None
                            if not isinstance(ev, dict):
                                should_commit_now = True
                            elif "error" in ev and ev["error"]:
                                if (
                                    not headers_committed and allow_fallback and not saw_output
                                    and is_retryable_sse_error(ev["error"])
                                    and ledger.can_retry("empty_stream_fallback", now_chunk)
                                ):
                                    swallowed_error_line = full_line
                                    break
                                saw_error_frame_forwarded = True
                                should_commit_now = True
                            else:
                                choices = ev.get("choices")
                                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                                    delta = choices[0].get("delta")
                                    if isinstance(delta, dict):
                                        if delta.get("role"):
                                            saw_role = True
                                        if delta.get("reasoning_content"):
                                            saw_reasoning = True
                                        if delta.get("tool_calls"):
                                            saw_output = True
                                            ledger.mark_tool_delta()
                                            should_commit_now = True
                                            if t_first_content is None:
                                                t_first_content = handler.monotonic_fn()
                                        elif delta.get("content"):
                                            saw_output = True
                                            should_commit_now = True
                                            if t_first_content is None:
                                                t_first_content = handler.monotonic_fn()
                                    if choices[0].get("finish_reason"):
                                        should_commit_now = True

                    if not headers_committed:
                        if should_commit_now or (pending_bytes + len(full_line) >= 16384) or len(pending_lines) >= 32:
                            if _commit_headers_and_pending():
                                cancelled = True
                                break
                            _write_sse_bytes(full_line)
                        else:
                            pending_lines.append(full_line)
                            pending_bytes += len(full_line)
                    else:
                        _write_sse_bytes(full_line)
                if swallowed_error_line is not None or cancelled:
                    break

            if swallowed_error_line is None and not cancelled:
                if buf:
                    tail_s = buf.strip()
                    if tail_s.startswith(b"data:") and tail_s[5:].strip() == b"[DONE]":
                        saw_done = True
                if not headers_committed and _commit_headers_and_pending():
                    cancelled = True
                if not cancelled and buf:
                    _write_sse_bytes(buf)
                if not cancelled:
                    _flush_sse_tail()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, http.client.HTTPException):
            cancelled = True
            ledger.mark_cancelled()

    if cancelled:
        if passive_obs is not None:
            features["guard_telemetry"] = passive_obs.finalize_telemetry(guard_ctx, guard_cfg, completed=False)
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms,
            ttfb_sec=(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_sec=(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_sec=(t_first_emit - t_req_start) if t_first_emit is not None else None,
            total_sec=handler.monotonic_fn() - t_req_start, cancelled=True, status=status,
            retry_reason=retry_reason, result_class="cancelled", committed=ledger.committed,
            stop_reason=ledger.terminal_stop_reason,
        )
        return

    if swallowed_error_line is not None:
        assert not headers_committed and not ledger.committed
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=False, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms,
            ttfb_sec=(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_sec=None, first_emit_sec=None, total_sec=handler.monotonic_fn() - t_req_start,
            cancelled=False, status=status, retry_reason="sse_empty_frame", result_class="upstream_502",
            committed=False,
        )
        fallback_events, fb_reason = handler._try_nonstream_sse_fallback(
            config, request_body, emit_role=not saw_role, emit_reasoning=not saw_reasoning,
            rid=rid, ledger=ledger, route_path=route_path, features=features, preprocess_ms=preprocess_ms,
        )
        fb_ok = bool(fallback_events)
        if not fb_ok and fb_reason in ("required_tool_unsatisfied", "named_tool_unsatisfied", "tool_contract_unsatisfied"):
            ledger.mark_committed()
            handler._emit_guard_contract_error(
                config, rid=rid, attempt=ledger.attempts_issued, route_path=route_path, features=features,
                preprocess_ms=preprocess_ms, t_req_start=t_req_start, t_up_start=t_up_start,
                t_first_event=t_first_event, t_first_content=t_first_content, retry_reason=fb_reason, code=fb_reason,
            )
            return
        if fb_ok and t_first_content is None:
            t_first_content = handler.monotonic_fn()
        cancelled = _commit_headers_and_pending()
        if not cancelled:
            try:
                if fallback_events:
                    for ev_bytes in fallback_events:
                        _write_sse_bytes(ev_bytes)
                    _flush_sse_tail()
                else:
                    _flush_sse_tail()
                    handler.wfile.write(swallowed_error_line)
                    if not swallowed_error_line.endswith(b"\n\n"):
                        handler.wfile.write(b"\n")
                    handler.wfile.write(b"data: [DONE]\n\n")
                    handler.wfile.flush()
                    if t_first_emit is None:
                        t_first_emit = handler.monotonic_fn()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                cancelled = True
                ledger.mark_cancelled()
        if passive_obs is not None:
            features["guard_telemetry"] = passive_obs.finalize_telemetry(guard_ctx, guard_cfg, completed=not cancelled)
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms,
            ttfb_sec=(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_sec=(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_sec=(t_first_emit - t_req_start) if t_first_emit is not None else None,
            total_sec=handler.monotonic_fn() - t_req_start, cancelled=cancelled, status=status,
            retry_reason=fb_reason, result_class="cancelled" if cancelled else ("ok_fallback" if fb_ok else "upstream_502"),
            committed=ledger.committed, stop_reason=ledger.terminal_stop_reason,
        )
        return

    if passive_obs is not None:
        g_telem = passive_obs.finalize_telemetry(guard_ctx, guard_cfg, completed=True)
        features["guard_telemetry"] = g_telem
        if g_telem.get("guard_action") == "preserve":
            handler._get_state().inc_guard_preserved()

    protocol_complete = saw_done and not saw_error_frame_forwarded and (passive_obs is None or passive_obs.is_protocol_complete)
    if status == 200 and not protocol_complete:
        final_rc = "stream_error" if saw_error_frame_forwarded else "incomplete_stream"
        final_stop = ledger.terminal_stop_reason or ("upstream_stream_error" if saw_error_frame_forwarded else "missing_done_marker")
    else:
        final_rc, final_stop = _classify_http_status(status), ledger.terminal_stop_reason
    _obs(
        handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
        features=features, preprocess_ms=preprocess_ms,
        ttfb_sec=(t_first_event - t_up_start) if t_first_event is not None else None,
        first_content_sec=(t_first_content - t_up_start) if t_first_content is not None else None,
        first_emit_sec=(t_first_emit - t_req_start) if t_first_emit is not None else None,
        total_sec=handler.monotonic_fn() - t_req_start, cancelled=False, status=status,
        retry_reason=retry_reason, result_class=final_rc, committed=ledger.committed, stop_reason=final_stop,
    )


def handle_nonstream_chat_with_guard(
    handler: Any, upstream_resp: Any, config: Any, orig_payload: dict, guard_mod: Any, guard_ctx: Any, *,
    rid: str, ledger: RequestAttemptLedger, route_path: str, features: dict,
    t_req_start: float, t_up_start: float, preprocess_ms: float | None, retry_reason: str, filter_nonstream_body,
) -> None:
    t_head = handler.monotonic_fn()
    with upstream_resp:
        status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
        resp_headers = upstream_resp.headers
        raw_body = upstream_resp.read()

    guard_cfg = guard_mod.GuardConfig(
        guard_mode=config.guard_mode, anchor=config.anchor,
        prelude_ms=config.guard_prelude_ms, content_ms=config.guard_content_ms,
    )
    decision = guard_mod.evaluate_nonstream_completion(raw_body, guard_ctx, cfg=guard_cfg)
    guard_eligible = bool(
        decision.signal in (guard_mod.SIG_WEB_CHIP, guard_mod.SIG_CAP_MISMATCH)
        and guard_ctx.local_task and guard_ctx.capability_verified and guard_ctx.read_only
    )
    features["guard_telemetry"] = {
        "guard_mode": config.guard_mode, "guard_checked": True, "guard_signal": decision.signal,
        "guard_eligible": guard_eligible, "guard_action": decision.action, "guard_recovery_ok": None,
        "guard_hold_ms": 0.0, "guard_window_expired": False, "guard_reader_leaked": False,
    }

    if decision.action == "contract_error":
        ledger.mark_committed()
        handler._emit_guard_contract_error(
            config, rid=rid, attempt=ledger.attempts_issued, route_path=route_path, features=features,
            preprocess_ms=preprocess_ms, t_req_start=t_req_start, t_up_start=t_up_start,
            t_first_event=t_head, t_first_content=t_head, retry_reason=retry_reason,
            code=decision.contract_error or decision.reason,
        )
        return

    if (
        decision.action == "correct_once"
        and ledger.can_retry("guard_correct_once", handler.monotonic_fn())
        and ledger.effective_timeout(config.upstream_timeout_sec, handler.monotonic_fn()) > 0.0
    ):
        guard_retry_reason = f"guard_{decision.signal.lower()}"
        now_corr = handler.monotonic_fn()
        corr_timeout = ledger.effective_timeout(config.upstream_timeout_sec, now_corr)
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=False, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms, ttfb_sec=t_head - t_up_start,
            first_content_sec=t_head - t_up_start, first_emit_sec=None, total_sec=now_corr - t_req_start,
            cancelled=False, status=status, retry_reason=guard_retry_reason, result_class="guard_retry", committed=False,
        )
        handler._get_state().inc_guard_corrected()
        corr_body = json.dumps(guard_mod.build_correction_payload(orig_payload, guard_ctx), ensure_ascii=False).encode("utf-8")
        ledger.consume_retry("guard_correct_once")
        t_corr_start = handler.monotonic_fn()
        corr_raw, corr_status, corr_headers = None, 0, None
        try:
            with handler._open_upstream(handler._build_upstream_request(config, corr_body), timeout=corr_timeout, ledger=ledger) as c_resp:
                corr_status = c_resp.status if hasattr(c_resp, "status") else c_resp.code
                corr_headers = c_resp.headers
                if corr_status == 200:
                    corr_raw = c_resp.read()
        except (urllib.error.HTTPError, OSError, http.client.HTTPException) as err:
            if isinstance(err, urllib.error.HTTPError):
                try:
                    err.close()
                except Exception:
                    pass

        if corr_raw is not None and corr_headers is not None:
            c_dec = guard_mod.evaluate_nonstream_completion(corr_raw, _clone_observe_guard_ctx(guard_mod, guard_ctx), cfg=guard_cfg)
            if c_dec.action in ("pass", "preserve"):
                features["guard_telemetry"]["guard_action"] = "correct_once_ok"
                features["guard_telemetry"]["guard_recovery_ok"] = True
                cancelled = handler._send_buffered_response(corr_status, corr_headers, filter_nonstream_body(config, corr_raw))
                ledger.mark_committed()
                t_end = handler.monotonic_fn()
                _obs(
                    handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
                    features=features, preprocess_ms=preprocess_ms, ttfb_sec=t_end - t_corr_start,
                    first_content_sec=t_end - t_corr_start, first_emit_sec=t_end - t_req_start,
                    total_sec=t_end - t_req_start, cancelled=cancelled, status=corr_status,
                    retry_reason=guard_retry_reason, result_class="cancelled" if cancelled else "ok_guard_corrected",
                    committed=ledger.committed,
                )
                return

        features["guard_telemetry"]["guard_recovery_ok"] = False
        if guard_ctx.mode in ("required", "named"):
            features["guard_telemetry"]["guard_action"] = "correct_once_contract_error"
            ledger.mark_committed()
            handler._emit_guard_contract_error(
                config, rid=rid, attempt=ledger.attempts_issued, route_path=route_path, features=features,
                preprocess_ms=preprocess_ms, t_req_start=t_req_start, t_up_start=t_corr_start,
                t_first_event=None, t_first_content=None, retry_reason=guard_retry_reason,
                code="correction_failed_contract_error",
            )
            return

        features["guard_telemetry"]["guard_action"] = "correct_once_fallback_orig"
        cancelled = handler._send_buffered_response(status, resp_headers, filter_nonstream_body(config, raw_body))
        ledger.mark_committed()
        t_end = handler.monotonic_fn()
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms, ttfb_sec=t_head - t_up_start,
            first_content_sec=t_head - t_up_start, first_emit_sec=t_end - t_req_start,
            total_sec=t_end - t_req_start, cancelled=cancelled, status=status,
            retry_reason=guard_retry_reason, result_class="cancelled" if cancelled else "ok_guard_orig_preserved",
            committed=ledger.committed,
        )
        return

    if decision.action == "preserve":
        handler._get_state().inc_guard_preserved()
    cancelled = handler._send_buffered_response(status, resp_headers, filter_nonstream_body(config, raw_body))
    ledger.mark_committed()
    t_end = handler.monotonic_fn()
    _obs(
        handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
        features=features, preprocess_ms=preprocess_ms, ttfb_sec=t_head - t_up_start,
        first_content_sec=t_head - t_up_start, first_emit_sec=t_end - t_req_start,
        total_sec=t_end - t_req_start, cancelled=cancelled, status=status, retry_reason=retry_reason,
        result_class="cancelled" if cancelled else ("guard_preserved" if decision.action == "preserve" else _classify_http_status(status)),
        committed=ledger.committed,
    )
