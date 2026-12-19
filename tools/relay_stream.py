"""OpenAI chat streaming, guard hold-window, and generic SSE/JSON passthrough for local-relay.py.

Non-streaming fallback & pre-commit fallback helpers live in `relay_fallback.py`
and are re-exported here for 100% backward compatibility.
Pure Python 3.10+ standard library, zero third-party dependencies.
"""
from __future__ import annotations

import http.client
import json
import queue
import sys
import urllib.error
from pathlib import Path
from typing import Any

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from relay_fallback import (
    _build_stream_obs_from_parser,
    _clone_observe_guard_ctx,
    _load_sibling_module,
    _obs,
    _write_chunks_through_cite,
    handle_nonstream_chat_with_guard,
    stream_chat_sse_with_fallback,
    try_nonstream_sse_fallback,
)
from relay_observability import (
    _classify_http_status,
    extract_sanitized_request_features,
)
from relay_preprocess import build_nonstream_fallback_body
from relay_transport import (
    HOP_BY_HOP,
    RequestAttemptLedger,
    is_retryable_sse_error,
)

DEFAULT_MANDATORY_SSE_MAX_BUFFER_BYTES = 2 * 1024 * 1024

__all__ = [
    "DEFAULT_MANDATORY_SSE_MAX_BUFFER_BYTES",
    "_build_stream_obs_from_parser",
    "_clone_observe_guard_ctx",
    "_load_sibling_module",
    "_obs",
    "_write_chunks_through_cite",
    "try_nonstream_sse_fallback",
    "stream_chat_sse_with_fallback",
    "handle_nonstream_chat_with_guard",
    "stream_mandatory_sse_sync",
    "stream_chat_sse_with_guard",
    "stream_response",
]


def stream_mandatory_sse_sync(
    handler: Any,
    upstream_resp: Any,
    config: Any,
    guard_mod: Any,
    guard_ctx: Any,
    *,
    rid: str,
    ledger: RequestAttemptLedger,
    route_path: str,
    features: dict,
    t_req_start: float,
    t_up_start: float,
    preprocess_ms: float | None,
    retry_reason: str,
    make_cite_pipeline,
) -> None:
    """Bounded synchronous pre-commit contract check for required/named when reader pool is unavailable."""
    guard_cfg = guard_mod.GuardConfig(guard_mode="observe", anchor=config.anchor)
    max_buf_bytes = max(
        1024,
        int(getattr(config, "mandatory_sse_max_buffer_bytes", DEFAULT_MANDATORY_SSE_MAX_BUFFER_BYTES)),
    )
    parser = guard_mod.IncrementalSSEParser(max_calls=guard_cfg.max_tool_calls, max_args_bytes=guard_cfg.max_tool_args_bytes)
    buffered: list[bytes] = []
    buffered_bytes = 0
    t_first_event = t_first_content = None
    overflowed = read_err = False
    with upstream_resp:
        status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
        resp_headers = upstream_resp.headers
        read_fn = getattr(upstream_resp, "read1", None) or upstream_resp.read
        try:
            while True:
                ch = read_fn(4096)
                if not ch:
                    break
                now_c = handler.monotonic_fn()
                if buffered_bytes + len(ch) > max_buf_bytes:
                    overflowed = True
                    break
                buffered.append(ch)
                buffered_bytes += len(ch)
                fl = parser.feed(ch)
                if fl["first_event"] and t_first_event is None:
                    t_first_event = now_c
                if fl["first_content"] and t_first_content is None:
                    t_first_content = now_c
                if parser.saw_done or parser.saw_error_frame:
                    break
        except (OSError, http.client.HTTPException):
            read_err = True
        parser.finalize()

    if overflowed or read_err:
        err_code = "stream_buffer_overflow" if overflowed else "upstream_read_error"
        err_msg = (
            f"Upstream SSE stream exceeded buffer limit ({max_buf_bytes} bytes); aborted without truncating response."
            if overflowed
            else "Upstream SSE stream read error before response headers were committed."
        )
        features["guard_telemetry"] = {
            "guard_mode": config.guard_mode, "guard_checked": True, "guard_signal": guard_mod.SIG_NONE,
            "guard_eligible": False, "guard_action": err_code, "guard_recovery_ok": None,
            "guard_hold_ms": 0.0, "guard_window_expired": True, "guard_reader_leaked": False,
        }
        ledger.stop_retries(err_code)
        cancelled = handler._send_json_error(
            502,
            {"error": {"type": "upstream_stream_error", "code": err_code, "message": err_msg}},
        )
        ledger.mark_committed()
        if cancelled:
            ledger.mark_cancelled()
        t_end = handler.monotonic_fn()
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms,
            ttfb_sec=(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_sec=(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_sec=t_end - t_req_start,
            total_sec=t_end - t_req_start, cancelled=cancelled, status=502,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "incomplete_stream",
            committed=ledger.committed, stop_reason=err_code,
        )
        return

    obs = _build_stream_obs_from_parser(guard_mod, parser)
    decision = guard_mod.decide_guard_action(_clone_observe_guard_ctx(guard_mod, guard_ctx), obs, guard_cfg)
    features["guard_telemetry"] = {
        "guard_mode": config.guard_mode, "guard_checked": True, "guard_signal": decision.signal,
        "guard_eligible": False, "guard_action": decision.action, "guard_recovery_ok": None,
        "guard_hold_ms": 0.0, "guard_window_expired": True, "guard_reader_leaked": False,
    }
    if decision.action == "contract_error":
        ledger.mark_committed()
        handler._emit_guard_contract_error(
            config, rid=rid, attempt=ledger.attempts_issued, route_path=route_path, features=features,
            preprocess_ms=preprocess_ms, t_req_start=t_req_start, t_up_start=t_up_start,
            t_first_event=t_first_event, t_first_content=t_first_content, retry_reason=retry_reason,
            code=decision.contract_error or decision.reason,
        )
        return
    if decision.action == "stream_error":
        stop_code = decision.reason or "incomplete_stream"
        ledger.stop_retries(stop_code)
        cancelled = handler._send_json_error(
            502,
            {
                "error": {
                    "type": "upstream_stream_error",
                    "code": "incomplete_stream",
                    "message": "Upstream SSE stream ended prematurely before completion.",
                }
            },
        )
        ledger.mark_committed()
        if cancelled:
            ledger.mark_cancelled()
        t_end = handler.monotonic_fn()
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms,
            ttfb_sec=(t_first_event - t_up_start) if t_first_event is not None else None,
            first_content_sec=(t_first_content - t_up_start) if t_first_content is not None else None,
            first_emit_sec=t_end - t_req_start,
            total_sec=t_end - t_req_start, cancelled=cancelled, status=502,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "incomplete_stream",
            committed=ledger.committed, stop_reason=stop_code,
        )
        return
    if decision.action == "preserve":
        handler._get_state().inc_guard_preserved()
    cancelled = handler._send_sse_headers(status, resp_headers)
    ledger.mark_committed()
    t_first_emit = None
    if not cancelled:
        cancelled, t_first_emit = _write_chunks_through_cite(handler, buffered, make_cite_pipeline(config))
        if cancelled:
            ledger.mark_cancelled()
    incomplete = (not cancelled) and (status == 200) and (not parser.is_clean_complete)
    final_rc = (
        "cancelled"
        if cancelled
        else (
            "incomplete_stream"
            if incomplete
            else ("guard_preserved" if decision.action == "preserve" else _classify_http_status(status))
        )
    )
    final_stop = ledger.terminal_stop_reason or ("missing_done_marker" if incomplete else None)
    _obs(
        handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
        features=features, preprocess_ms=preprocess_ms,
        ttfb_sec=(t_first_event - t_up_start) if t_first_event is not None else None,
        first_content_sec=(t_first_content - t_up_start) if t_first_content is not None else None,
        first_emit_sec=(t_first_emit - t_req_start) if t_first_emit is not None else None,
        total_sec=handler.monotonic_fn() - t_req_start, cancelled=cancelled, status=status,
        retry_reason=retry_reason,
        result_class=final_rc,
        committed=ledger.committed, stop_reason=final_stop,
    )


def _run_guard_stream_correction(
    handler: Any, config: Any, orig_payload: dict, guard_mod: Any, guard_ctx: Any, guard_cfg: Any,
    hold_res: Any, decision: Any, status: int, resp_headers: Any, *,
    rid: str, ledger: RequestAttemptLedger, route_path: str, features: dict,
    t_req_start: float, t_up_start: float, preprocess_ms: float | None, make_cite_pipeline,
) -> None:
    guard_retry_reason = f"guard_{decision.signal.lower()}"
    now_corr = handler.monotonic_fn()
    corr_timeout = ledger.effective_timeout(config.upstream_timeout_sec, now_corr)
    _obs(
        handler, config, rid=rid, attempt=ledger.attempts_issued, final=False, route_path=route_path,
        features=features, preprocess_ms=preprocess_ms,
        ttfb_sec=(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
        first_content_sec=(hold_res.t_first_content - t_up_start) if hold_res.t_first_content is not None else None,
        first_emit_sec=None, total_sec=now_corr - t_req_start, cancelled=False, status=status,
        retry_reason=guard_retry_reason, result_class="guard_retry", committed=False,
    )
    handler._get_state().inc_guard_corrected()
    corr_body = json.dumps(guard_mod.build_correction_payload(orig_payload, guard_ctx), ensure_ascii=False).encode("utf-8")
    ledger.consume_retry("guard_correct_once")
    t_corr_start = handler.monotonic_fn()
    corr_resp = None
    try:
        corr_resp = handler._open_upstream(handler._build_upstream_request(config, corr_body), timeout=corr_timeout, ledger=ledger)
    except (urllib.error.HTTPError, OSError, http.client.HTTPException) as err:
        if isinstance(err, urllib.error.HTTPError):
            err_raw = b""
            try:
                err_raw = err.read()
            except Exception:
                pass
            finally:
                try:
                    err.close()
                except Exception:
                    pass
            ledger.check_http_error_terminal(err.code, err_raw)
        corr_resp = None

    if corr_resp is not None:
        corr_status = corr_resp.status if hasattr(corr_resp, "status") else corr_resp.code
        corr_headers = corr_resp.headers
        if corr_status == 200 and "text/event-stream" in (corr_headers.get("Content-Type") or "").lower():
            raw_corr_chunks: list[bytes] = []
            corr_bytes = 0
            max_corr_bytes = max(
                1024,
                int(getattr(config, "mandatory_sse_max_buffer_bytes", DEFAULT_MANDATORY_SSE_MAX_BUFFER_BYTES)),
            )
            corr_parser = guard_mod.IncrementalSSEParser()
            t_corr_ev = t_corr_ct = None
            try:
                with corr_resp:
                    read_fn = getattr(corr_resp, "read1", None) or corr_resp.read
                    while True:
                        ch = read_fn(4096)
                        if not ch:
                            break
                        now_c = handler.monotonic_fn()
                        if corr_bytes + len(ch) > max_corr_bytes:
                            raw_corr_chunks = []
                            break
                        raw_corr_chunks.append(ch)
                        corr_bytes += len(ch)
                        fl = corr_parser.feed(ch)
                        if fl["first_event"] and t_corr_ev is None:
                            t_corr_ev = now_c
                        if fl["first_content"] and t_corr_ct is None:
                            t_corr_ct = now_c
                corr_parser.finalize()
            except (OSError, http.client.HTTPException):
                raw_corr_chunks = []

            if raw_corr_chunks and corr_parser.is_clean_complete:
                c_dec = guard_mod.decide_guard_action(
                    _clone_observe_guard_ctx(guard_mod, guard_ctx),
                    _build_stream_obs_from_parser(guard_mod, corr_parser),
                    guard_cfg,
                )
                if c_dec.action in ("pass", "preserve"):
                    features["guard_telemetry"]["guard_action"] = "correct_once_ok"
                    features["guard_telemetry"]["guard_recovery_ok"] = True
                    cancelled = handler._send_sse_headers(corr_status, corr_headers)
                    ledger.mark_committed()
                    t_first_emit = None
                    if not cancelled:
                        cancelled, t_first_emit = _write_chunks_through_cite(handler, raw_corr_chunks, make_cite_pipeline(config))
                        if cancelled:
                            ledger.mark_cancelled()
                    _obs(
                        handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
                        features=features, preprocess_ms=preprocess_ms,
                        ttfb_sec=(t_corr_ev - t_corr_start) if t_corr_ev is not None else None,
                        first_content_sec=(t_corr_ct - t_corr_start) if t_corr_ct is not None else None,
                        first_emit_sec=(t_first_emit - t_req_start) if t_first_emit is not None else None,
                        total_sec=handler.monotonic_fn() - t_req_start, cancelled=cancelled, status=corr_status,
                        retry_reason=guard_retry_reason, result_class="cancelled" if cancelled else "ok_guard_corrected",
                        committed=ledger.committed,
                    )
                    return
        else:
            try:
                corr_resp.close()
            except Exception:
                pass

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
    cancelled = handler._send_sse_headers(status, resp_headers)
    ledger.mark_committed()
    t_first_emit = None
    if not cancelled:
        cancelled, t_first_emit = _write_chunks_through_cite(handler, hold_res.buffered_chunks, make_cite_pipeline(config))
        if cancelled:
            ledger.mark_cancelled()
    _obs(
        handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
        features=features, preprocess_ms=preprocess_ms,
        ttfb_sec=(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
        first_content_sec=(hold_res.t_first_content - t_up_start) if hold_res.t_first_content is not None else None,
        first_emit_sec=(t_first_emit - t_req_start) if t_first_emit is not None else None,
        total_sec=handler.monotonic_fn() - t_req_start, cancelled=cancelled, status=status,
        retry_reason=guard_retry_reason, result_class="cancelled" if cancelled else "ok_guard_orig_preserved",
        committed=ledger.committed,
    )


def _run_guard_empty_fallback(
    handler: Any, config: Any, request_body: bytes, reader: Any, hold_res: Any, status: int, resp_headers: Any, *,
    rid: str, ledger: RequestAttemptLedger, route_path: str, features: dict,
    t_req_start: float, t_up_start: float, preprocess_ms: float | None,
) -> None:
    reader.cancel_and_join()
    _obs(
        handler, config, rid=rid, attempt=ledger.attempts_issued, final=False, route_path=route_path,
        features=features, preprocess_ms=preprocess_ms,
        ttfb_sec=(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
        first_content_sec=None, first_emit_sec=None, total_sec=handler.monotonic_fn() - t_req_start,
        cancelled=False, status=status, retry_reason="sse_empty_frame", result_class="upstream_502", committed=False,
    )
    fallback_events, fb_reason = handler._try_nonstream_sse_fallback(
        config, request_body, emit_role=True, emit_reasoning=True,
        rid=rid, ledger=ledger, route_path=route_path, features=features, preprocess_ms=preprocess_ms,
    )
    fb_ok = bool(fallback_events)
    if not fb_ok and fb_reason in ("required_tool_unsatisfied", "named_tool_unsatisfied", "tool_contract_unsatisfied"):
        ledger.mark_committed()
        handler._emit_guard_contract_error(
            config, rid=rid, attempt=ledger.attempts_issued, route_path=route_path, features=features,
            preprocess_ms=preprocess_ms, t_req_start=t_req_start, t_up_start=t_up_start,
            t_first_event=hold_res.t_first_event, t_first_content=hold_res.t_first_content,
            retry_reason=fb_reason, code=fb_reason,
        )
        return
    cancelled = handler._send_sse_headers(status, resp_headers)
    ledger.mark_committed()
    t_first_emit = None
    if not cancelled:
        try:
            for ch in (fallback_events if fallback_events else hold_res.buffered_chunks):
                handler.wfile.write(ch)
            handler.wfile.flush()
            t_first_emit = handler.monotonic_fn()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            cancelled = True
            ledger.mark_cancelled()
    _obs(
        handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
        features=features, preprocess_ms=preprocess_ms,
        ttfb_sec=(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
        first_content_sec=(handler.monotonic_fn() - t_up_start) if fb_ok else None,
        first_emit_sec=(t_first_emit - t_req_start) if t_first_emit is not None else None,
        total_sec=handler.monotonic_fn() - t_req_start, cancelled=cancelled, status=status,
        retry_reason=fb_reason, result_class="cancelled" if cancelled else ("ok_fallback" if fb_ok else "upstream_502"),
        committed=ledger.committed, stop_reason=ledger.terminal_stop_reason,
    )


def stream_chat_sse_with_guard(
    handler: Any, upstream_resp: Any, config: Any, request_body: bytes, orig_payload: dict,
    guard_mod: Any, guard_ctx: Any, reader_pool: Any, *,
    rid: str, ledger: RequestAttemptLedger, route_path: str, features: dict,
    t_req_start: float, t_up_start: float, preprocess_ms: float | None, retry_reason: str,
    allow_fallback: bool, make_cite_pipeline,
) -> None:
    status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
    resp_headers = upstream_resp.headers
    guard_cfg = guard_mod.GuardConfig(
        guard_mode=config.guard_mode, anchor=config.anchor,
        prelude_ms=config.guard_prelude_ms, content_ms=config.guard_content_ms,
        max_concurrent_readers=config.guard_max_readers, leak_threshold=config.guard_leak_threshold,
        cancel_join_sec=config.guard_cancel_join_sec,
    )
    reader = guard_mod.BoundedStreamReader(upstream_resp, reader_pool, cancel_join_sec=config.guard_cancel_join_sec)
    reader.start()

    hold_res = guard_mod.run_hold_window(reader, guard_ctx, cfg=guard_cfg, monotonic_fn=handler.monotonic_fn)
    if hold_res.parser.saw_tool_calls:
        ledger.mark_tool_delta()
    decision = hold_res.decision
    guard_eligible = bool(
        decision.signal in (guard_mod.SIG_WEB_CHIP, guard_mod.SIG_CAP_MISMATCH)
        and guard_ctx.local_task and guard_ctx.capability_verified and guard_ctx.read_only
        and not hold_res.window_expired and not hold_res.reader_leaked
    )
    features["guard_telemetry"] = {
        "guard_mode": config.guard_mode, "guard_checked": True, "guard_signal": decision.signal,
        "guard_eligible": guard_eligible, "guard_action": decision.action, "guard_recovery_ok": None,
        "guard_hold_ms": hold_res.hold_ms, "guard_window_expired": bool(hold_res.window_expired),
        "guard_reader_leaked": bool(hold_res.reader_leaked),
    }

    if decision.action == "stop":
        reader.cancel_and_join()
        ledger.mark_cancelled()
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
            features=features, preprocess_ms=preprocess_ms,
            ttfb_sec=(hold_res.t_first_event - t_up_start) if hold_res.t_first_event is not None else None,
            first_content_sec=(hold_res.t_first_content - t_up_start) if hold_res.t_first_content is not None else None,
            first_emit_sec=None, total_sec=handler.monotonic_fn() - t_req_start, cancelled=True, status=status,
            retry_reason=retry_reason, result_class="cancelled", committed=ledger.committed,
            stop_reason=ledger.terminal_stop_reason,
        )
        return

    if decision.action == "contract_error":
        reader.cancel_and_join()
        ledger.mark_committed()
        handler._emit_guard_contract_error(
            config, rid=rid, attempt=ledger.attempts_issued, route_path=route_path, features=features,
            preprocess_ms=preprocess_ms, t_req_start=t_req_start, t_up_start=t_up_start,
            t_first_event=hold_res.t_first_event, t_first_content=hold_res.t_first_content,
            retry_reason=retry_reason, code=decision.contract_error or decision.reason,
        )
        return

    if (
        decision.action == "correct_once"
        and ledger.can_retry("guard_correct_once", handler.monotonic_fn())
        and ledger.effective_timeout(config.upstream_timeout_sec, handler.monotonic_fn()) > 0.0
    ):
        _run_guard_stream_correction(
            handler, config, orig_payload, guard_mod, guard_ctx, guard_cfg, hold_res, decision, status, resp_headers,
            rid=rid, ledger=ledger, route_path=route_path, features=features, t_req_start=t_req_start,
            t_up_start=t_up_start, preprocess_ms=preprocess_ms, make_cite_pipeline=make_cite_pipeline,
        )
        return

    if decision.action == "preserve":
        handler._get_state().inc_guard_preserved()

    if (
        hold_res.parser.saw_error_frame and allow_fallback and not hold_res.parser.saw_content
        and is_retryable_sse_error(hold_res.parser.error_payload)
        and ledger.can_retry("empty_stream_fallback", handler.monotonic_fn())
    ):
        _run_guard_empty_fallback(
            handler, config, request_body, reader, hold_res, status, resp_headers,
            rid=rid, ledger=ledger, route_path=route_path, features=features,
            t_req_start=t_req_start, t_up_start=t_up_start, preprocess_ms=preprocess_ms,
        )
        return

    t_first_event, t_first_content, t_first_emit = hold_res.t_first_event, hold_res.t_first_content, None
    upstream_read_err = hold_res.reader_error is not None
    cancelled = handler._send_sse_headers(status, resp_headers)
    ledger.mark_committed()
    try:
        if not cancelled:
            cite_pipe = make_cite_pipeline(config)
            cancelled, t_first_emit = _write_chunks_through_cite(handler, hold_res.buffered_chunks, cite_pipe, finalize=False)
            if cancelled:
                ledger.mark_cancelled()
            if not cancelled and not hold_res.eof_reached and hold_res.reader_error is None:
                while True:
                    try:
                        item = reader.queue.get(timeout=1.0)
                    except queue.Empty:
                        if reader.finished_event.is_set():
                            break
                        continue
                    if item is guard_mod._EOF_SENTINEL:
                        break
                    if isinstance(item, guard_mod._ReaderError):
                        upstream_read_err = True
                        break
                    if t_first_event is None:
                        t_first_event = handler.monotonic_fn()
                    hold_res.parser.feed(item)
                    out_b = cite_pipe.feed(item) if cite_pipe is not None else item
                    if out_b:
                        handler.wfile.write(out_b)
                        handler.wfile.flush()
                        if t_first_emit is None:
                            t_first_emit = handler.monotonic_fn()
                hold_res.parser.finalize()
            if not cancelled and cite_pipe is not None:
                tail_b = cite_pipe.finalize()
                if tail_b:
                    handler.wfile.write(tail_b)
                    handler.wfile.flush()
                    if t_first_emit is None:
                        t_first_emit = handler.monotonic_fn()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        cancelled = True
        ledger.mark_cancelled()
    finally:
        reader.cancel_and_join()

    stream_incomplete = (not cancelled) and (upstream_read_err or (status == 200 and not hold_res.parser.is_clean_complete))
    if stream_incomplete:
        if features.get("guard_telemetry", {}).get("guard_action") == "pass":
            features["guard_telemetry"]["guard_action"] = "stream_incomplete"
        final_rc = "stream_error" if hold_res.parser.saw_error_frame else "incomplete_stream"
        final_stop = ledger.terminal_stop_reason or (
            "upstream_read_error" if upstream_read_err else ("upstream_stream_error" if hold_res.parser.saw_error_frame else "missing_done_marker")
        )
    else:
        final_rc = "cancelled" if cancelled else ("guard_preserved" if decision.action == "preserve" else _classify_http_status(status))
        final_stop = ledger.terminal_stop_reason
    _obs(
        handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
        features=features, preprocess_ms=preprocess_ms,
        ttfb_sec=(t_first_event - t_up_start) if t_first_event is not None else None,
        first_content_sec=(t_first_content - t_up_start) if t_first_content is not None else None,
        first_emit_sec=(t_first_emit - t_req_start) if t_first_emit is not None else None,
        total_sec=handler.monotonic_fn() - t_req_start, cancelled=cancelled, status=status,
        retry_reason=retry_reason, result_class=final_rc, committed=ledger.committed, stop_reason=final_stop,
    )


def stream_response(
    handler: Any, upstream_resp: Any, *,
    config: Any | None = None, request_body: bytes | None = None, orig_request_body: bytes | None = None,
    orig_parsed_payload: dict | None = None, route_path: str = "", rid: str = "",
    ledger: RequestAttemptLedger | None = None, features: dict | None = None,
    t_req_start: float | None = None, t_up_start: float | None = None, preprocess_ms: float | None = None,
    retry_reason: str = "none", allow_fallback: bool = True, allow_guard_retry: bool = True,
    make_cite_pipeline, filter_nonstream_body,
) -> None:
    if ledger is None:
        max_att = max(1, min(2, int(getattr(config, "max_relay_attempts", 2)))) if config is not None else 2
        ledger = RequestAttemptLedger(rid=rid, max_relay_attempts=max_att, attempts_issued=1)
    feats = features if features is not None else extract_sanitized_request_features(route_path, request_body)
    req_t0 = t_req_start if t_req_start is not None else handler.monotonic_fn()
    up_t0 = t_up_start if t_up_start is not None else req_t0
    status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
    ct = (upstream_resp.headers.get("Content-Type") or "").lower() if hasattr(upstream_resp, "headers") else ""

    orig_payload, guard_mod, guard_ctx = None, None, None
    if config is not None and status == 200 and route_path == "/v1/chat/completions":
        parsed_req = orig_parsed_payload
        if parsed_req is None:
            src_body = orig_request_body if orig_request_body is not None else request_body
            if src_body:
                try:
                    parsed_req = json.loads(src_body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    parsed_req = None
        if isinstance(parsed_req, dict) and parsed_req.get("tools"):
            orig_payload = parsed_req
            guard_mod = _load_sibling_module("relay_guard", "relay_guard.py")
            if guard_mod is not None:
                rem = 1 if (allow_guard_retry and ledger.can_retry("guard_correct_once", handler.monotonic_fn())) else 0
                guard_ctx = guard_mod.extract_guard_context(orig_payload, guard_mode=config.guard_mode, remaining_retries=rem)

    if config is not None and status == 200 and route_path == "/v1/chat/completions" and "text/event-stream" in ct:
        if orig_payload is not None and guard_mod is not None and guard_ctx is not None and guard_ctx.eligible_for_hold_window():
            pool = handler._get_state().get_reader_pool(config)
            if pool is not None and pool.try_acquire():
                handler._stream_chat_sse_with_guard(
                    upstream_resp, config, request_body or b"", orig_payload, guard_mod, guard_ctx, pool,
                    rid=rid, ledger=ledger, route_path=route_path, features=feats,
                    t_req_start=req_t0, t_up_start=up_t0, preprocess_ms=preprocess_ms,
                    retry_reason=retry_reason, allow_fallback=allow_fallback,
                )
                return
            if guard_ctx.mode in ("required", "named"):
                handler._stream_mandatory_sse_sync(
                    upstream_resp, config, guard_mod, guard_ctx, rid=rid, ledger=ledger,
                    route_path=route_path, features=feats, t_req_start=req_t0, t_up_start=up_t0,
                    preprocess_ms=preprocess_ms, retry_reason=retry_reason,
                )
                return
        if request_body and build_nonstream_fallback_body(request_body, mode="raw") is not None:
            handler._stream_chat_sse_with_fallback(
                upstream_resp, config, request_body, rid=rid, ledger=ledger, route_path=route_path,
                features=feats, t_req_start=req_t0, t_up_start=up_t0, preprocess_ms=preprocess_ms,
                retry_reason=retry_reason, allow_fallback=allow_fallback, guard_mod=guard_mod, guard_ctx=guard_ctx,
            )
            return

    if config is not None and status == 200 and route_path == "/v1/chat/completions" and "application/json" in ct:
        if orig_payload is not None and guard_mod is not None and guard_ctx is not None:
            if guard_ctx.eligible_for_hold_window():
                handler._handle_nonstream_chat_with_guard(
                    upstream_resp, config, orig_payload, guard_mod, guard_ctx, rid=rid, ledger=ledger,
                    route_path=route_path, features=feats, t_req_start=req_t0, t_up_start=up_t0,
                    preprocess_ms=preprocess_ms, retry_reason=retry_reason,
                )
                return
            t_head = handler.monotonic_fn()
            with upstream_resp:
                resp_headers, raw_body = upstream_resp.headers, upstream_resp.read()
            g_telem = guard_mod.build_passive_nonstream_telemetry(
                raw_body, guard_ctx, guard_mod.GuardConfig(guard_mode=config.guard_mode, anchor=config.anchor)
            )
            feats["guard_telemetry"] = g_telem
            if g_telem.get("guard_action") == "preserve":
                handler._get_state().inc_guard_preserved()
            cancelled = handler._send_buffered_response(status, resp_headers, filter_nonstream_body(config, raw_body))
            ledger.mark_committed()
            t_end = handler.monotonic_fn()
            _obs(
                handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
                features=feats, preprocess_ms=preprocess_ms, ttfb_sec=t_head - up_t0,
                first_content_sec=t_head - up_t0, first_emit_sec=t_end - req_t0, total_sec=t_end - req_t0,
                cancelled=cancelled, status=status, retry_reason=retry_reason,
                result_class="cancelled" if cancelled else _classify_http_status(status), committed=ledger.committed,
            )
            return
        if getattr(config, "cite_strip_enabled", True):
            t_head = handler.monotonic_fn()
            with upstream_resp:
                resp_headers, raw_body = upstream_resp.headers, upstream_resp.read()
            cancelled = handler._send_buffered_response(status, resp_headers, filter_nonstream_body(config, raw_body))
            ledger.mark_committed()
            t_end = handler.monotonic_fn()
            _obs(
                handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
                features=feats, preprocess_ms=preprocess_ms, ttfb_sec=t_head - up_t0,
                first_content_sec=t_head - up_t0, first_emit_sec=t_end - req_t0, total_sec=t_end - req_t0,
                cancelled=cancelled, status=status, retry_reason=retry_reason,
                result_class="cancelled" if cancelled else _classify_http_status(status), committed=ledger.committed,
            )
            return

    t_first_event = t_first_emit = None
    cancelled = False
    is_chat_sse = route_path == "/v1/chat/completions" and "text/event-stream" in ct
    saw_done_generic = False
    cite_pipe = make_cite_pipeline(config) if (is_chat_sse and status == 200) else None
    passive_obs = (
        guard_mod.PassiveStreamObserver()
        if (guard_mod is not None and guard_ctx is not None and "text/event-stream" in ct)
        else None
    )
    with upstream_resp:
        try:
            eff_rid = rid or getattr(handler, "_current_rid", "")
            handler.send_response(status)
            for name, value in upstream_resp.headers.items():
                low = name.lower()
                if low not in HOP_BY_HOP and not (eff_rid and low == "x-request-id"):
                    handler.send_header(name, value)
            if eff_rid:
                handler.send_header("X-Request-ID", eff_rid)
            handler.send_header("Connection", "close")
            handler.end_headers()
            ledger.mark_committed()
            read_fn = getattr(upstream_resp, "read1", None) or upstream_resp.read
            tail_buf = b""
            while True:
                chunk = read_fn(4096)
                if not chunk:
                    break
                if t_first_event is None:
                    t_first_event = handler.monotonic_fn()
                if passive_obs is not None:
                    passive_obs.feed(chunk)
                if is_chat_sse and not saw_done_generic:
                    tail_buf = (tail_buf + chunk)[-64:]
                    if b"[DONE]" in tail_buf:
                        saw_done_generic = True
                out_b = cite_pipe.feed(chunk) if cite_pipe is not None else chunk
                if out_b:
                    handler.wfile.write(out_b)
                    handler.wfile.flush()
                    if t_first_emit is None:
                        t_first_emit = handler.monotonic_fn()
            if cite_pipe is not None:
                tail_b = cite_pipe.finalize()
                if tail_b:
                    handler.wfile.write(tail_b)
                    handler.wfile.flush()
                    if t_first_emit is None:
                        t_first_emit = handler.monotonic_fn()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, http.client.HTTPException):
            cancelled = True
            ledger.mark_cancelled()

    if passive_obs is not None and config is not None:
        feats["guard_telemetry"] = passive_obs.finalize_telemetry(
            guard_ctx, guard_mod.GuardConfig(guard_mode=config.guard_mode, anchor=config.anchor), completed=not cancelled
        )
    if config is not None:
        t_end = handler.monotonic_fn()
        t_first_content = t_first_event if (status == 200 and t_first_event is not None) else None
        generic_incomplete = (
            not cancelled and is_chat_sse and status == 200
            and ((passive_obs is not None and not passive_obs.is_protocol_complete) or (passive_obs is None and not saw_done_generic))
        )
        final_rc = "cancelled" if cancelled else ("incomplete_stream" if generic_incomplete else _classify_http_status(status))
        final_stop = ledger.terminal_stop_reason or ("missing_done_marker" if generic_incomplete else None)
        _obs(
            handler, config, rid=rid, attempt=ledger.attempts_issued, final=True, route_path=route_path,
            features=feats, preprocess_ms=preprocess_ms,
            ttfb_sec=(t_first_event - up_t0) if t_first_event is not None else None,
            first_content_sec=(t_first_content - up_t0) if t_first_content is not None else None,
            first_emit_sec=(t_first_emit - req_t0) if t_first_emit is not None else None,
            total_sec=t_end - req_t0, cancelled=cancelled, status=status, retry_reason=retry_reason,
            result_class=final_rc, committed=ledger.committed, stop_reason=final_stop,
        )
