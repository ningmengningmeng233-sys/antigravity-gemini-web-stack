"""Anthropic Messages API (`/v1/messages`) handler decoupled from local-relay.py.

Handles authentication, request translation, single-pass budget preprocessing,
502 backoff retry, `ClientDisconnectWatcher` cancellation propagation across
both streaming and non-streaming paths, late-reasoning scrubbing, SSE `: ping`
keepalive passthrough, and de-identified observability logging.
Pure Python 3.10+ standard library, zero third-party dependencies.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import socket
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
    extract_sanitized_request_features,
    extract_sanitized_request_features_from_payload,
)
from relay_preprocess import _preprocess_chat_payload_internal
from relay_transport import (
    RequestAttemptLedger,
    _ClientDisconnectedError,
    _is_socket_eof_or_closed,
    is_proxy_unavailable_error,
    is_transient_502_error,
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


def _emit_anthropic_early_error(
    handler: Any,
    config: Any,
    *,
    rid: str,
    route_path: str,
    features: dict[str, Any],
    t_req_start: float,
    status: int,
    error_envelope: dict[str, Any],
    result_class: str,
) -> None:
    cancelled = handler._send_json_error(status, error_envelope)
    t_end = handler.monotonic_fn()
    handler._emit_observe(
        config,
        rid=rid,
        attempt=0,
        final=True,
        method=handler.command,
        route=route_path,
        features=features,
        preprocess_ms=_round_ms(t_end - t_req_start),
        ttfb_event_ms=None,
        first_content_ms=None,
        first_emit_ms=_round_ms(t_end - t_req_start),
        total_ms=_round_ms(t_end - t_req_start),
        cancelled=cancelled,
        status=status,
        retry_reason="none",
        result_class=result_class,
    )


def _emit_anthropic_cancelled(
    handler: Any,
    config: Any,
    *,
    rid: str,
    ledger: RequestAttemptLedger,
    route_path: str,
    features: dict[str, Any],
    preprocess_ms: float | None,
    t_req_start: float,
    retry_reason: str,
    status: int = 499,
) -> None:
    ledger.mark_cancelled()
    t_end = handler.monotonic_fn()
    handler._emit_observe(
        config,
        rid=rid,
        attempt=ledger.attempts_issued,
        final=True,
        method=handler.command,
        route=route_path,
        features=features,
        preprocess_ms=preprocess_ms,
        ttfb_event_ms=None,
        first_content_ms=None,
        first_emit_ms=None,
        total_ms=_round_ms(t_end - t_req_start),
        cancelled=True,
        status=status,
        retry_reason=retry_reason,
        result_class="cancelled",
        committed=ledger.committed,
        stop_reason=ledger.terminal_stop_reason or "cancelled",
    )


def _client_already_disconnected(handler: Any, ledger: RequestAttemptLedger) -> bool:
    if ledger.cancelled:
        return True
    sock = getattr(handler, "connection", None)
    if isinstance(sock, socket.socket) and _is_socket_eof_or_closed(sock, timeout=0.0):
        ledger.mark_cancelled()
        return True
    return False


def _open_anthropic_upstream_with_retry(
    handler: Any,
    config: Any,
    ra: Any,
    openai_body: bytes,
    *,
    rid: str,
    ledger: RequestAttemptLedger,
    route_path: str,
    features: dict[str, Any],
    preprocess_ms: float | None,
    t_req_start: float,
) -> tuple[Any | None, float, str]:
    """Open upstream `/v1/chat/completions` for Anthropic path with single bounded 502 retry.

    Returns `(upstream_resp_or_None, t_up_start, retry_reason)`.
    When returning `None`, the error/cancellation response and observe log have already been emitted.
    """
    coordinator = handler._get_coordinator()
    t_up_start = handler.monotonic_fn()
    up_req = handler._build_upstream_request(config, openai_body, override_path="/v1/chat/completions")
    retry_reason = "none"

    try:
        resp = handler._open_upstream(up_req, timeout=config.upstream_timeout_sec, ledger=ledger)
        return resp, t_up_start, retry_reason
    except urllib.error.HTTPError as err:
        t_err = handler.monotonic_fn()
        try:
            err_body = err.read()
            err_code = err.code
        finally:
            err.close()

        is_terminal = ledger.check_http_error_terminal(err_code, err_body)
        can_retry_502 = (
            err_code == 502
            and not is_terminal
            and ledger.can_retry("502_retry", t_err)
            and (is_proxy_unavailable_error(err_code, err_body) or is_transient_502_error(err_code, err_body))
        )
        if not can_retry_502:
            cancelled = handler._send_json_error(err_code, ra.openai_error_to_anthropic(err_code, err_body))
            ledger.mark_committed()
            t_end = handler.monotonic_fn()
            handler._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=handler.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_err - t_up_start),
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=err_code,
                retry_reason="none",
                result_class="cancelled" if cancelled else _classify_http_status(err_code),
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason,
            )
            return None, t_up_start, retry_reason

        if is_proxy_unavailable_error(err_code, err_body):
            retry_reason = "proxy_unavailable"
            coordinator.try_reset_proxies(config, http_open=handler.http_open)
        else:
            retry_reason = "transient_502"
            delay = max(0.0, float(config.transient_retry_delay_sec))
            if delay > 0.0:
                if not ledger.has_budget_for_wait(delay, handler.monotonic_fn()):
                    ledger.stop_retries("deadline_exceeded")
                    cancelled = handler._send_json_error(err_code, ra.openai_error_to_anthropic(err_code, err_body))
                    ledger.mark_committed()
                    t_end = handler.monotonic_fn()
                    handler._emit_observe(
                        config,
                        rid=rid,
                        attempt=ledger.attempts_issued,
                        final=True,
                        method=handler.command,
                        route=route_path,
                        features=features,
                        preprocess_ms=preprocess_ms,
                        ttfb_event_ms=_round_ms(t_err - t_up_start),
                        first_content_ms=None,
                        first_emit_ms=_round_ms(t_end - t_req_start),
                        total_ms=_round_ms(t_end - t_req_start),
                        cancelled=cancelled,
                        status=err_code,
                        retry_reason="deadline_exceeded",
                        result_class="cancelled" if cancelled else _classify_http_status(err_code),
                        committed=ledger.committed,
                        stop_reason=ledger.terminal_stop_reason,
                    )
                    return None, t_up_start, retry_reason
                time.sleep(delay)

        if _client_already_disconnected(handler, ledger):
            _emit_anthropic_cancelled(
                handler,
                config,
                rid=rid,
                ledger=ledger,
                route_path=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                t_req_start=t_req_start,
                retry_reason=retry_reason,
            )
            return None, t_up_start, retry_reason

        t_retry_start = handler.monotonic_fn()
        retry_timeout = ledger.effective_timeout(config.upstream_timeout_sec, t_retry_start)
        if not ledger.can_retry("502_retry", t_retry_start) or retry_timeout <= 0.0:
            ledger.stop_retries("deadline_exceeded")
            cancelled = handler._send_json_error(err_code, ra.openai_error_to_anthropic(err_code, err_body))
            ledger.mark_committed()
            t_end = handler.monotonic_fn()
            handler._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=handler.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_err - t_up_start),
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=err_code,
                retry_reason="deadline_exceeded",
                result_class="cancelled" if cancelled else _classify_http_status(err_code),
                committed=ledger.committed,
                stop_reason=ledger.terminal_stop_reason,
            )
            return None, t_up_start, retry_reason

        ledger.consume_retry("502_retry")
        t_up_start = t_retry_start
        retry_req = handler._build_upstream_request(config, openai_body, override_path="/v1/chat/completions")
        try:
            resp = handler._open_upstream(retry_req, timeout=retry_timeout, ledger=ledger)
            return resp, t_up_start, retry_reason
        except urllib.error.HTTPError as r_err:
            try:
                rb = r_err.read()
                rc = r_err.code
            finally:
                r_err.close()
            cancelled = handler._send_json_error(rc, ra.openai_error_to_anthropic(rc, rb))
            ledger.mark_committed()
            t_end = handler.monotonic_fn()
            handler._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=handler.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=_round_ms(t_end - t_up_start),
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=rc,
                retry_reason=retry_reason,
                result_class="cancelled" if cancelled else _classify_http_status(rc),
                committed=ledger.committed,
            )
            return None, t_up_start, retry_reason
        except _ClientDisconnectedError:
            _emit_anthropic_cancelled(
                handler,
                config,
                rid=rid,
                ledger=ledger,
                route_path=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                t_req_start=t_req_start,
                retry_reason=retry_reason,
            )
            return None, t_up_start, retry_reason
        except OSError as r_err:
            cancelled = handler._send_json_error(
                502, ra.make_anthropic_error(502, f"relay cannot reach local interface: {r_err}")
            )
            ledger.mark_committed()
            t_end = handler.monotonic_fn()
            handler._emit_observe(
                config,
                rid=rid,
                attempt=ledger.attempts_issued,
                final=True,
                method=handler.command,
                route=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                ttfb_event_ms=None,
                first_content_ms=None,
                first_emit_ms=_round_ms(t_end - t_req_start),
                total_ms=_round_ms(t_end - t_req_start),
                cancelled=cancelled,
                status=502,
                retry_reason=retry_reason,
                result_class="upstream_connect_error",
                committed=ledger.committed,
            )
            return None, t_up_start, retry_reason
    except _ClientDisconnectedError:
        _emit_anthropic_cancelled(
            handler,
            config,
            rid=rid,
            ledger=ledger,
            route_path=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            t_req_start=t_req_start,
            retry_reason="none",
        )
        return None, t_up_start, retry_reason
    except OSError as err:
        cancelled = handler._send_json_error(
            502, ra.make_anthropic_error(502, f"relay cannot reach local interface: {err}")
        )
        ledger.mark_committed()
        t_end = handler.monotonic_fn()
        handler._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=handler.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=None,
            first_content_ms=None,
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=502,
            retry_reason="none",
            result_class="upstream_connect_error",
            committed=ledger.committed,
        )
        return None, t_up_start, retry_reason


def _stream_anthropic_sse(
    handler: Any,
    upstream_resp: Any,
    config: Any,
    ra: Any,
    meta: Any,
    *,
    rid: str,
    ledger: RequestAttemptLedger,
    route_path: str,
    features: dict[str, Any],
    preprocess_ms: float | None,
    t_req_start: float,
    t_up_start: float,
    retry_reason: str,
    make_cite_pipeline,
) -> None:
    t_first_event: float | None = None
    t_first_emit: float | None = None
    cancelled = False
    cite_pipe = make_cite_pipeline(config)
    drop_late = bool(getattr(config, "drop_late_reasoning_enabled", True))
    try:
        translator = ra.AnthropicSSETranslator(
            requested_model=meta.requested_model,
            message_id=meta.message_id,
            include_thoughts=meta.include_thoughts,
            drop_late_reasoning=drop_late,
        )
    except TypeError:
        translator = ra.AnthropicSSETranslator(
            requested_model=meta.requested_model,
            message_id=meta.message_id,
            include_thoughts=meta.include_thoughts,
        )

    with upstream_resp:
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("Connection", "close")
            handler.end_headers()
            ledger.mark_committed()
            read_fn = getattr(upstream_resp, "read1", None) or upstream_resp.read
            while True:
                chunk = read_fn(4096)
                if not chunk:
                    break
                if t_first_event is None:
                    t_first_event = handler.monotonic_fn()
                cleaned = cite_pipe.feed(chunk) if cite_pipe is not None else chunk
                if cleaned:
                    anth_bytes = translator.feed(cleaned)
                    if anth_bytes:
                        handler.wfile.write(anth_bytes)
                        handler.wfile.flush()
                        if t_first_emit is None:
                            t_first_emit = handler.monotonic_fn()
            if cite_pipe is not None:
                tail_c = cite_pipe.finalize()
                if tail_c:
                    anth_tail = translator.feed(tail_c)
                    if anth_tail:
                        handler.wfile.write(anth_tail)
                        handler.wfile.flush()
                        if t_first_emit is None:
                            t_first_emit = handler.monotonic_fn()
            final_anth = translator.finalize()
            if final_anth:
                handler.wfile.write(final_anth)
                handler.wfile.flush()
                if t_first_emit is None:
                    t_first_emit = handler.monotonic_fn()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, http.client.HTTPException):
            cancelled = True
            ledger.mark_cancelled()

    t_end = handler.monotonic_fn()
    if cancelled:
        final_rc = "cancelled"
    elif translator.saw_error:
        final_rc = "stream_error"
    elif not translator.saw_done:
        final_rc = "incomplete_stream"
    else:
        final_rc = "ok"
    handler._emit_observe(
        config,
        rid=rid,
        attempt=ledger.attempts_issued,
        final=True,
        method=handler.command,
        route=route_path,
        features=features,
        preprocess_ms=preprocess_ms,
        ttfb_event_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
        first_content_ms=_round_ms(t_first_event - t_up_start) if t_first_event is not None else None,
        first_emit_ms=_round_ms(t_first_emit - t_req_start) if t_first_emit is not None else None,
        total_ms=_round_ms(t_end - t_req_start),
        cancelled=cancelled,
        status=200,
        retry_reason=retry_reason,
        result_class=final_rc,
        committed=ledger.committed,
        stop_reason=ledger.terminal_stop_reason,
    )


def _handle_anthropic_nonstream(
    handler: Any,
    upstream_resp: Any,
    config: Any,
    ra: Any,
    meta: Any,
    *,
    rid: str,
    ledger: RequestAttemptLedger,
    route_path: str,
    features: dict[str, Any],
    preprocess_ms: float | None,
    t_req_start: float,
    t_up_start: float,
    retry_reason: str,
    filter_nonstream_body,
) -> None:
    t_head = handler.monotonic_fn()
    try:
        with upstream_resp:
            raw_up = upstream_resp.read()
    except _ClientDisconnectedError:
        _emit_anthropic_cancelled(
            handler,
            config,
            rid=rid,
            ledger=ledger,
            route_path=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            t_req_start=t_req_start,
            retry_reason=retry_reason,
            status=499,
        )
        return
    except (OSError, http.client.HTTPException) as err:
        cancelled = handler._send_json_error(
            502, ra.make_anthropic_error(502, f"upstream read error: {err}")
        )
        ledger.mark_committed()
        t_end = handler.monotonic_fn()
        handler._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=handler.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_head - t_up_start),
            first_content_ms=None,
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=502,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "upstream_connect_error",
            committed=ledger.committed,
        )
        return

    raw_up = filter_nonstream_body(config, raw_up)
    try:
        oa_obj = json.loads(raw_up.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        cancelled = handler._send_json_error(502, ra.make_anthropic_error(502, "Upstream returned invalid JSON."))
        ledger.mark_committed()
        t_end = handler.monotonic_fn()
        handler._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=handler.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_head - t_up_start),
            first_content_ms=None,
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=502,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "upstream_502",
            committed=ledger.committed,
        )
        return
    if not isinstance(oa_obj, dict):
        cancelled = handler._send_json_error(502, ra.make_anthropic_error(502, "Upstream returned non-object JSON."))
        ledger.mark_committed()
        t_end = handler.monotonic_fn()
        handler._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=handler.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_head - t_up_start),
            first_content_ms=None,
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=502,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "upstream_502",
            committed=ledger.committed,
        )
        return
    if "error" in oa_obj and oa_obj["error"] and "choices" not in oa_obj:
        cancelled = handler._send_json_error(502, ra.openai_error_to_anthropic(502, raw_up))
        ledger.mark_committed()
        t_end = handler.monotonic_fn()
        handler._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=handler.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_head - t_up_start),
            first_content_ms=None,
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=502,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else "upstream_502",
            committed=ledger.committed,
        )
        return

    anth_msg = ra.openai_completion_to_anthropic(
        oa_obj,
        requested_model=meta.requested_model,
        include_thoughts=meta.include_thoughts,
        message_id=meta.message_id,
    )
    cancelled = handler._send_json_error(200, anth_msg)
    ledger.mark_committed()
    t_end = handler.monotonic_fn()
    handler._emit_observe(
        config,
        rid=rid,
        attempt=ledger.attempts_issued,
        final=True,
        method=handler.command,
        route=route_path,
        features=features,
        preprocess_ms=preprocess_ms,
        ttfb_event_ms=_round_ms(t_head - t_up_start),
        first_content_ms=_round_ms(t_head - t_up_start),
        first_emit_ms=_round_ms(t_end - t_req_start),
        total_ms=_round_ms(t_end - t_req_start),
        cancelled=cancelled,
        status=200,
        retry_reason=retry_reason,
        result_class="cancelled" if cancelled else "ok",
        committed=ledger.committed,
    )


def handle_anthropic_messages(
    handler: Any,
    config: Any,
    route_path: str,
    rid: str,
    t_req_start: float,
    *,
    resolve_c_read_fn,
    make_cite_pipeline,
    filter_nonstream_body,
) -> None:
    """Handle `POST /v1/messages` by translating Anthropic Messages <-> OpenAI Chat Completions."""
    ra = _load_sibling_module("relay_anthropic", "relay_anthropic.py")
    empty_feats = extract_sanitized_request_features(route_path, None)
    if ra is None:
        handler._send_json_error(
            500, {"type": "error", "error": {"type": "api_error", "message": "Anthropic adapter unavailable."}}
        )
        return

    auth_ok, auth_msg = ra.verify_anthropic_auth(handler.headers, config.api_key)
    if not auth_ok:
        _emit_anthropic_early_error(
            handler,
            config,
            rid=rid,
            route_path=route_path,
            features=empty_feats,
            t_req_start=t_req_start,
            status=401,
            error_envelope=ra.make_anthropic_error(401, auth_msg),
            result_class="unauthorized",
        )
        return

    raw_body, ok = handler._read_request_body()
    if not ok or not raw_body:
        _emit_anthropic_early_error(
            handler,
            config,
            rid=rid,
            route_path=route_path,
            features=empty_feats,
            t_req_start=t_req_start,
            status=400,
            error_envelope=ra.make_anthropic_error(400, "Invalid or empty JSON request body."),
            result_class="invalid_request",
        )
        return

    try:
        req_obj = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _emit_anthropic_early_error(
            handler,
            config,
            rid=rid,
            route_path=route_path,
            features=empty_feats,
            t_req_start=t_req_start,
            status=400,
            error_envelope=ra.make_anthropic_error(400, "Malformed JSON request body."),
            result_class="invalid_request",
        )
        return

    openai_payload, meta, err_tuple = ra.anthropic_request_to_openai(req_obj)
    if err_tuple is not None or openai_payload is None or meta is None:
        err_status, err_env = err_tuple if err_tuple is not None else (400, ra.make_anthropic_error(400, "Invalid request."))
        _emit_anthropic_early_error(
            handler,
            config,
            rid=rid,
            route_path=route_path,
            features=empty_feats,
            t_req_start=t_req_start,
            status=err_status,
            error_envelope=err_env,
            result_class="invalid_request",
        )
        return

    # Single-pass feature extraction + budget preprocessing without redundant JSON round-trips
    features = extract_sanitized_request_features_from_payload(
        "/v1/chat/completions", openai_payload, body_b=len(raw_body)
    )
    eff_c_read = resolve_c_read_fn(config)
    openai_body, budget_telem, overflow_err, _, _ = _preprocess_chat_payload_internal(
        openai_payload,
        b"",
        max_prompt_bytes=config.max_inline_prompt_bytes,
        max_attachments=config.max_attachments,
        budget_mode=config.budget_mode,
        overflow_mode=config.overflow_mode,
        budget_c_read_bytes=eff_c_read,
        budget_reserve_bytes=config.budget_reserve_bytes,
        budget_inline_target_bytes=config.budget_inline_target_bytes,
        enable_overflow_400=config.enable_overflow_400,
        mutate_in_place=True,
    )
    if not openai_body:
        openai_body = json.dumps(openai_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    if budget_telem is not None:
        features["budget_telemetry"] = budget_telem
    if overflow_err is not None:
        _emit_anthropic_early_error(
            handler,
            config,
            rid=rid,
            route_path=route_path,
            features=features,
            t_req_start=t_req_start,
            status=400,
            error_envelope=ra.openai_error_to_anthropic(400, json.dumps(overflow_err, ensure_ascii=False)),
            result_class="context_overflow_400",
        )
        return

    t_pre_done = handler.monotonic_fn()
    preprocess_ms = _round_ms(t_pre_done - t_req_start)

    ledger = RequestAttemptLedger(
        rid=rid,
        max_relay_attempts=2,
        deadline_monotonic=t_req_start + max(1.0, float(config.upstream_timeout_sec)),
        tool_choice_mode=str(features.get("tool_choice_raw", "omitted")),
    )
    ledger.record_attempt()

    upstream_resp, t_up_start, retry_reason = _open_anthropic_upstream_with_retry(
        handler,
        config,
        ra,
        openai_body,
        rid=rid,
        ledger=ledger,
        route_path=route_path,
        features=features,
        preprocess_ms=preprocess_ms,
        t_req_start=t_req_start,
    )
    if upstream_resp is None:
        return

    status = upstream_resp.status if hasattr(upstream_resp, "status") else upstream_resp.code
    ct = (upstream_resp.headers.get("Content-Type") or "").lower() if hasattr(upstream_resp, "headers") else ""

    if status != 200:
        try:
            with upstream_resp:
                err_raw = upstream_resp.read()
        except _ClientDisconnectedError:
            _emit_anthropic_cancelled(
                handler,
                config,
                rid=rid,
                ledger=ledger,
                route_path=route_path,
                features=features,
                preprocess_ms=preprocess_ms,
                t_req_start=t_req_start,
                retry_reason=retry_reason,
                status=499,
            )
            return
        cancelled = handler._send_json_error(status, ra.openai_error_to_anthropic(status, err_raw))
        ledger.mark_committed()
        t_end = handler.monotonic_fn()
        handler._emit_observe(
            config,
            rid=rid,
            attempt=ledger.attempts_issued,
            final=True,
            method=handler.command,
            route=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            ttfb_event_ms=_round_ms(t_end - t_up_start),
            first_content_ms=None,
            first_emit_ms=_round_ms(t_end - t_req_start),
            total_ms=_round_ms(t_end - t_req_start),
            cancelled=cancelled,
            status=status,
            retry_reason=retry_reason,
            result_class="cancelled" if cancelled else _classify_http_status(status),
            committed=ledger.committed,
        )
        return

    if meta.stream and "text/event-stream" in ct:
        _stream_anthropic_sse(
            handler,
            upstream_resp,
            config,
            ra,
            meta,
            rid=rid,
            ledger=ledger,
            route_path=route_path,
            features=features,
            preprocess_ms=preprocess_ms,
            t_req_start=t_req_start,
            t_up_start=t_up_start,
            retry_reason=retry_reason,
            make_cite_pipeline=make_cite_pipeline,
        )
        return

    _handle_anthropic_nonstream(
        handler,
        upstream_resp,
        config,
        ra,
        meta,
        rid=rid,
        ledger=ledger,
        route_path=route_path,
        features=features,
        preprocess_ms=preprocess_ms,
        t_req_start=t_req_start,
        t_up_start=t_up_start,
        retry_reason=retry_reason,
        filter_nonstream_body=filter_nonstream_body,
    )
