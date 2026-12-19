"""WO-01 regression, security boundary, observability, maintenance lock, and 100-request simulation tests."""
from __future__ import annotations

import importlib.util
import json
import os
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


def _load(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _start_relay(relay_mod, cfg, *, observe_logger=None):
    coord = relay_mod.ResetCoordinator()
    state = relay_mod.RelayState()
    handler_cls = relay_mod.make_relay_handler(
        config=cfg,
        reset_coordinator=coord,
        observe_logger=observe_logger,
        relay_state=state,
    )
    srv = relay_mod.RelayHTTPServer(("127.0.0.1", 0), handler_cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, state


def _raw_http_request(port: int, raw: bytes) -> tuple[int, str, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(raw)
        buf = b""
        while True:
            part = sock.recv(4096)
            if not part:
                break
            buf += part
    head, _, body = buf.partition(b"\r\n\r\n")
    head_text = head.decode("iso-8859-1", errors="replace")
    status_line = head_text.splitlines()[0] if head_text else ""
    parts = status_line.split()
    code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    return code, head_text, body


def test_wo01_relay_policy_defaults_env_override_and_invalid_rollback(tmp_path: Path):
    rc = _load("runtime_config.py", "rc_wo01_policy_test")
    rc.clear_policy_cache()

    # 1. Defaults without stack-config.json
    cfg0 = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
    assert cfg0.relay_policy.budget_mode == "off"
    assert cfg0.relay_policy.overflow_mode == "window"
    assert cfg0.relay_policy.guard_mode == "observe"
    assert cfg0.relay_policy.anchor is False
    assert cfg0.relay_policy.rejected_invalid is False
    assert cfg0.relay_policy.source == "default"

    # 2. Valid file config becomes cached last-valid
    cfg_file = tmp_path / "stack-config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "relay_policy": {
                    "budget_mode": "shadow",
                    "overflow_mode": "strict",
                    "guard_mode": "observe",
                    "anchor": True,
                }
            }
        ),
        encoding="utf-8",
    )
    cfg1 = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
    assert cfg1.relay_policy.budget_mode == "shadow"
    assert cfg1.relay_policy.overflow_mode == "strict"
    assert cfg1.relay_policy.guard_mode == "observe"
    assert cfg1.relay_policy.anchor is True
    assert cfg1.relay_policy.rejected_invalid is False
    assert "stack-config.json" in cfg1.relay_policy.source

    # 3. Invalid enum or unknown key rejects switch and retains last-valid without printing secret values
    secret_bad_val = "SECRET_VALUE_MUST_NOT_APPEAR"
    cfg_file.write_text(
        json.dumps(
            {
                "relay_policy": {
                    "budget_mode": secret_bad_val,
                    "overflow_mode": "window",
                    "guard_mode": "observe",
                    "anchor": False,
                }
            }
        ),
        encoding="utf-8",
    )
    cfg2 = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
    assert cfg2.relay_policy.rejected_invalid is True
    assert "budget_mode" in cfg2.relay_policy.invalid_fields
    assert cfg2.relay_policy.budget_mode == "shadow"
    assert cfg2.relay_policy.overflow_mode == "strict"
    assert cfg2.relay_policy.anchor is True
    pub_json = json.dumps(cfg2.to_public_dict())
    assert secret_bad_val not in pub_json

    # 4. Broken JSON also retains last-valid
    cfg_file.write_text("{not-valid-json", encoding="utf-8")
    cfg3 = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
    assert cfg3.relay_policy.rejected_invalid is True
    assert "config_json" in cfg3.relay_policy.invalid_fields
    assert cfg3.relay_policy.budget_mode == "shadow"
    assert cfg3.relay_policy.overflow_mode == "strict"

    # 5. Valid WEBQUOTA_RELAY_* env vars override valid JSON
    cfg_file.write_text(
        json.dumps({"relay_policy": {"budget_mode": "off", "overflow_mode": "window", "guard_mode": "observe", "anchor": False}}),
        encoding="utf-8",
    )
    cfg4 = rc.load_stack_config(
        root=tmp_path,
        env={"WEBQUOTA_RELAY_BUDGET_MODE": "shadow", "WEBQUOTA_RELAY_ANCHOR": "true"},
        probe_proxy=False,
    )
    assert cfg4.relay_policy.rejected_invalid is False
    assert cfg4.relay_policy.budget_mode == "shadow"
    assert cfg4.relay_policy.anchor is True
    assert "env:WEBQUOTA_RELAY_BUDGET_MODE" in cfg4.relay_policy.source


def test_wo01_route_whitelist_admin_cors_host_and_method_blocking(tmp_path: Path):
    relay_mod = _load("local-relay.py", "relay_wo01_boundary_test")
    upstream_hits: list[tuple[str, str]] = []

    class MockUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _ok(self):
            upstream_hits.append((self.command, self.path))
            body = b'{"object":"list","data":[]}' if self.path == "/v1/models" else b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = _ok

        def log_message(self, *args):
            pass

    up_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()
    obs_path = tmp_path / "observe.jsonl"
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up_srv.server_port}",
        api_key="sk-secret-key-xyz",
        admin_token="adm-secret-tok-xyz",
        observability_log_path=obs_path,
    )
    relay_srv, _, state = _start_relay(relay_mod, cfg)

    try:
        p = relay_srv.server_port
        # Allowed whitelist routes
        for raw_req in (
            b"GET /_relay/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b'POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}',
            b'POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}',
        ):
            code, _, _ = _raw_http_request(p, raw_req)
            assert code == 200

        # Blocked admin routes (including double-slash & URL-encoded bypass attempts)
        for admin_path in ("/admin", "/admin/", "/admin/api/config", "/admin/api/cookies", "//admin/api/proxies", "/%61dmin/api/logs"):
            code, _, _ = _raw_http_request(
                p, f"GET {admin_path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            assert code == 403, f"Expected 403 for {admin_path}, got {code}"

        # Blocked CORS Origin -> 403, no ACAO header
        for origin in ("http://evil.example", "https://gemini.google.com", "null"):
            code, head, _ = _raw_http_request(
                p,
                f"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: {origin}\r\nConnection: close\r\n\r\n".encode("ascii"),
            )
            assert code == 403
            assert "access-control-allow-origin" not in head.lower()

        # Blocked unknown methods -> 405
        for raw_req in (
            b"GET /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"OPTIONS /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"DELETE /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"FOOBAR /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
        ):
            code, _, _ = _raw_http_request(p, raw_req)
            assert code == 405

        # Blocked unknown targets / host rebinding / traversal -> 403
        for raw_req in (
            b"GET /v1/models HTTP/1.1\r\nHost: attacker.evil:8084\r\nConnection: close\r\n\r\n",
            b"GET /v1/chat/../admin/api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET http://127.0.0.1:8083/admin/api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET /v1/responses HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
        ):
            code, _, _ = _raw_http_request(p, raw_req)
            assert code == 403

        # Zero admin requests ever reached upstream
        assert not any("/admin" in path.lower() for _, path in upstream_hits)
        assert len(upstream_hits) == 3  # /v1/models, /v1/chat/completions, /mcp
        assert state.snapshot()["admin_blocked_count"] == 6
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        up_srv.shutdown()
        up_srv.server_close()


def test_wo01_observability_desensitization_rotation_retention_and_unwritable(tmp_path: Path):
    relay_mod = _load("local-relay.py", "relay_wo01_obs_test")

    # 1. Verify feature extraction distinguishes omitted vs explicit auto & never leaks text/secrets
    secret_prompt = "TOP_SECRET_USER_PROMPT_999 user@example.com sk-secret-123"
    body_omitted = json.dumps({
        "model": "gemini-4-neon-thinking",
        "stream": True,
        "reasoning_effort": "high",
        "messages": [
            {"role": "system", "content": "SYS_SECRET_TEXT"},
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"p":"secret.txt"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "OLD_TOOL_CONTENT_" + ("A" * 200)},
            {"role": "user", "content": [{"type": "text", "text": secret_prompt}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": "NEW_TOOL_OUT"},
        ],
        "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
    }).encode("utf-8")
    f1 = relay_mod.extract_sanitized_request_features("/v1/chat/completions", body_omitted)
    assert f1["tool_choice_raw"] == "omitted"
    assert f1["reasoning_effort"] == "high"
    assert f1["effective_tier"] == "thinking:high"
    assert f1["last_is_tool"] is True
    assert f1["tool_count"] == 1
    assert f1["attachment_flag"] is True
    assert f1["old_tool_outputs_B"] >= 200
    assert f1["system_B"] > 0 and f1["tools_B"] > 0 and f1["history_B"] > 0 and f1["prompt_est_B"] > 0
    assert secret_prompt not in json.dumps(f1)
    assert "SYS_SECRET_TEXT" not in json.dumps(f1)

    body_auto = json.dumps({
        "model": "gemini-4-neon",
        "tool_choice": "auto",
        "messages": [{"role": "user", "content": "hi"}],
    }).encode("utf-8")
    f2 = relay_mod.extract_sanitized_request_features("/v1/chat/completions", body_auto)
    assert f2["tool_choice_raw"] == "auto"
    assert f2["reasoning_effort"] == "omitted"
    assert f2["last_is_tool"] is False

    # 2. Rotation (max_bytes x 3) and 7-day retention pruning
    now_wall = [1_800_000_000.0]
    log_path = tmp_path / "relay-observe.jsonl"
    obs = relay_mod.ObserveLogger(
        log_path,
        max_bytes=1024,
        backup_count=3,
        retention_days=7,
        now_wall_fn=lambda: now_wall[0],
    )
    for idx in range(60):
        assert obs.emit({"rid": f"r{idx:04d}", "attempt": 1, "pad": "x" * 120}) is True
    assert log_path.is_file()
    assert (tmp_path / "relay-observe.jsonl.1").is_file()
    assert (tmp_path / "relay-observe.jsonl.2").is_file()
    assert (tmp_path / "relay-observe.jsonl.3").is_file()
    assert not (tmp_path / "relay-observe.jsonl.4").exists()

    # Age backup .3 to 8 days old and advance wall clock > 1h so pruning runs
    old_mtime = now_wall[0] - (8 * 86400)
    os.utime(tmp_path / "relay-observe.jsonl.3", (old_mtime, old_mtime))
    now_wall[0] += 4000.0
    obs.emit({"rid": "prune_trigger", "attempt": 1})
    assert not (tmp_path / "relay-observe.jsonl.3").exists()

    # 3. Unwritable log path only increments error counter and never crashes relay
    unwritable_dir = tmp_path / "dir_as_file"
    unwritable_dir.mkdir()
    bad_obs = relay_mod.ObserveLogger(unwritable_dir)
    assert bad_obs.emit({"rid": "x", "attempt": 1}) is False
    assert bad_obs.write_error_count == 1


def test_wo01_maintenance_lock_watchdog_guardrails_and_no_proxy_reset_on_429_auth_slot(tmp_path: Path, monkeypatch):
    wd = _load("service-watchdog.py", "wd_wo01_guard_test")
    sa = _load("start-all.py", "sa_wo01_guard_test")
    rc = _load("runtime_config.py", "rc_wo01_guard_test")

    (tmp_path / "gemini-web2api-go.exe").write_bytes(b"")
    (tmp_path / "config.json").write_text('{"host":"127.0.0.1"}\n', encoding="utf-8")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "local-relay.py").write_text("", encoding="utf-8")
    lock_path = tmp_path / "maintenance.lock"

    # 1. Watchdog respects maintenance.lock (zero restarts, zero proxy resets)
    spawned: list[list[str]] = []
    proxy_calls: list[str] = []
    clock = [100.0]
    cfg = wd.WatchdogConfig(
        root=tmp_path,
        maintenance_lock_path=lock_path,
        failure_threshold=3,
        max_restarts_per_window=2,
        restart_window_sec=600.0,
        restart_cooldown_sec=15.0,
        log_path=tmp_path / "watchdog.log",
    )
    dog = wd.ServiceWatchdog(
        cfg,
        http_alive_fn=lambda url: False,
        tcp_alive_fn=lambda h, p: True,
        http_open_fn=lambda req, timeout=3.0: proxy_calls.append(str(req)),
        spawn_fn=lambda cmd, cwd: spawned.append(cmd),
        now_fn=lambda: clock[0],
        admin_token="tok",
    )
    lock_path.write_text('{"locked":true}\n', encoding="utf-8")
    r_locked = dog.tick()
    assert r_locked["maintenance_locked"] is True
    assert r_locked["actions"] == []
    assert spawned == [] and proxy_calls == []

    # start-all also respects maintenance.lock
    scfg = rc.load_stack_config(root=tmp_path, env={"WEBQUOTA_PROXY_URL": "none"}, probe_proxy=False)
    monkeypatch.setattr(sa.subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not spawn under lock")))
    sa_res = sa.start_stack(scfg, headless=True)
    assert sa_res["ok"] is False
    assert sa_res["maintenance_locked"] is True

    # 2. Unlock -> requires 3 consecutive failures before restart, and caps at 2 restarts per 10 minutes
    lock_path.unlink()
    assert dog.tick()["actions"] == []  # fail 1
    assert dog.tick()["actions"] == []  # fail 2
    r3 = dog.tick()  # fail 3 -> restart #1
    assert "restart_interface" in r3["actions"] and "restart_relay" in r3["actions"]
    assert "--config" in spawned[0]
    assert len(spawned) == 2

    # Advance past cooldown (20s), fail 3 more times -> restart #2
    clock[0] = 120.0
    assert dog.tick()["actions"] == []
    assert dog.tick()["actions"] == []
    r6 = dog.tick()
    assert "restart_interface" in r6["actions"] and "restart_relay" in r6["actions"]
    assert len(spawned) == 4

    # Advance past cooldown (20s), still inside 600s window -> restart #3 MUST be blocked!
    clock[0] = 150.0
    for _ in range(5):
        assert dog.tick()["actions"] == []
    assert len(spawned) == 4

    # Advance past 600s window -> allowed again after 3 consecutive failures
    clock[0] = 750.0
    r_after = dog.tick()  # already accumulated >=3 failures, window expired
    assert "restart_interface" in r_after["actions"]

    # 3. Never reset proxy on 429 / auth / slot-full errors
    for bad_item in (
        {"id": 1, "enabled": True, "fail_count": 5, "last_error": "HTTP 429 Too Many Requests"},
        {"id": 2, "enabled": True, "fail_count": 5, "last_error": "ip_slot_full rate_limit_exceeded"},
        {"id": 3, "enabled": True, "fail_count": 5, "last_error": "401 Unauthorized cookie expired"},
        {"id": 4, "enabled": True, "fail_count": 5, "last_error": "model downgraded quota exhausted"},
    ):
        assert wd._proxy_needs_reset(bad_item) is False

    # True proxy transport failure still eligible
    assert wd._proxy_needs_reset({"id": 5, "enabled": True, "fail_count": 4, "last_error": "proxyconnect tcp dial error"}) is True


def test_wo01_100_local_simulated_requests_and_nested_retry_amplification(tmp_path: Path):
    """Run 100 local simulated requests covering normal, SSE, client disconnect, 502 retry,
    route/CORS/admin blocking, and maintenance lock; assert 0 admin forwards and complete JSONL telemetry."""
    relay_mod = _load("local-relay.py", "relay_wo01_sim100_test")
    ctl = _load("stack-ctl.py", "ctl_wo01_sim100_test")
    rc = _load("runtime_config.py", "rc_wo01_sim100_test")

    lock = threading.Lock()
    stats = {"admin_forwards": 0, "chat_hits": 0, "models_hits": 0, "mcp_hits": 0}

    class SimUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            with lock:
                if "/admin" in self.path.lower():
                    stats["admin_forwards"] += 1
                elif self.path.startswith("/v1/models"):
                    stats["models_hits"] += 1
            body = b'{"object":"list","data":[{"id":"gemini-4-neon","object":"model"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            with lock:
                if "/admin" in self.path.lower():
                    stats["admin_forwards"] += 1
                elif self.path.startswith("/mcp"):
                    stats["mcp_hits"] += 1
                else:
                    stats["chat_hits"] += 1
            if self.path.startswith("/mcp"):
                body = b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            payload = json.loads(raw.decode("utf-8"))
            tag = payload.get("metadata_tag", "")
            if tag == "transient_502_once":
                # First call fails 502 transient, second succeeds
                if not getattr(self.server, "seen_t502", False):
                    self.server.seen_t502 = True  # type: ignore[attr-defined]
                    err = b'{"error":{"message":"upstream returned no content frame"}}'
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
            if payload.get("stream") is True:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(
                        b'data: {"id":"s1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}\n\n'
                    )
                    self.wfile.flush()
                    if tag == "slow_disconnect":
                        time.sleep(0.15)
                    self.wfile.write(
                        b'data: {"id":"s1","object":"chat.completion.chunk","created":1,"model":"gemini-4-neon","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
                    )
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except OSError:
                    pass
                return
            ok = b'{"id":"c1","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ok)))
            self.end_headers()
            self.wfile.write(ok)

        def log_message(self, *args):
            pass

    up_srv = ThreadingHTTPServer(("127.0.0.1", 0), SimUpstream)
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()
    obs_path = tmp_path / "sim100.jsonl"
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up_srv.server_port}",
        api_key="sk-sim-secret-must-not-leak",
        admin_token="adm-sim-secret-must-not-leak",
        transient_retry_delay_sec=0.0,
        observability_log_path=obs_path,
    )
    relay_srv, _, _ = _start_relay(relay_mod, cfg)

    try:
        port = relay_srv.server_port
        sent = 0

        # 30 normal chat requests (15 omitted tool_choice, 15 explicit auto)
        for i in range(30):
            body_obj = {
                "model": "gemini-4-neon",
                "messages": [{"role": "user", "content": f"SENSITIVE_MSG_{i}"}],
            }
            if i >= 15:
                body_obj["tool_choice"] = "auto"
            raw = json.dumps(body_obj).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=raw,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                assert resp.status == 200
                resp.read()
            sent += 1

        # 15 SSE streaming requests
        for i in range(15):
            raw = json.dumps({"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=raw,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                assert resp.status == 200
                assert b"data: [DONE]" in resp.read()
            sent += 1

        # 5 client-disconnect mid-stream requests
        for _ in range(5):
            payload = json.dumps({"model": "gemini-4-neon", "stream": True, "metadata_tag": "slow_disconnect", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
            raw_http = (
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + payload
            )
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as s:
                s.sendall(raw_http)
                s.recv(128)
            sent += 1

        # 10 /v1/models + 5 /mcp + 5 /_relay/health
        for _ in range(10):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5.0) as r:
                assert r.status == 200
                r.read()
            sent += 1
        for _ in range(5):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=b"{}", method="POST")
            with urllib.request.urlopen(req, timeout=5.0) as r:
                assert r.status == 200
                r.read()
            sent += 1
        for _ in range(5):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/_relay/health", timeout=5.0) as r:
                assert r.status == 200
                r.read()
            sent += 1

        # 10 transient 502 retry-and-recover requests
        for _ in range(10):
            up_srv.seen_t502 = False  # type: ignore[attr-defined]
            raw = json.dumps({"model": "gemini-4-neon", "metadata_tag": "transient_502_once", "messages": [{"role": "user", "content": "retry"}]}).encode("utf-8")
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=raw, method="POST")
            with urllib.request.urlopen(req, timeout=5.0) as r:
                assert r.status == 200
                r.read()
            sent += 1

        # 10 /admin/* blocked + 5 CORS blocked + 5 unknown route/method blocked = 20 blocked requests
        for i in range(10):
            code, _, _ = _raw_http_request(port, f"GET /admin/api/test{i} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii"))
            assert code == 403
            sent += 1
        for _ in range(5):
            code, _, _ = _raw_http_request(port, b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: https://evil.test\r\nConnection: close\r\n\r\n")
            assert code == 403
            sent += 1
        for _ in range(5):
            code, _, _ = _raw_http_request(port, b"DELETE /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            assert code == 405
            sent += 1

        assert sent == 100
        # Wait briefly for disconnect handler threads to finish logging
        time.sleep(0.3)

        # Verify maintenance lock + drain via stack-ctl
        scfg = rc.load_stack_config(
            root=tmp_path,
            env={"WEBQUOTA_RELAY_PORT": str(port), "WEBQUOTA_PROXY_URL": "none"},
            probe_proxy=False,
        )
        m_on = ctl.set_maintenance_lock(scfg, enabled=True, reason="sim100", drain_timeout_sec=3.0)
        assert m_on["ok"] is True and m_on["maintenance_locked"] is True and m_on["drain"]["drained"] is True
        m_off = ctl.set_maintenance_lock(scfg, enabled=False)
        assert m_off["ok"] is True and m_off["maintenance_locked"] is False

        # Verify ZERO admin forwards reached upstream
        assert stats["admin_forwards"] == 0

        # Verify de-identified JSONL log content
        raw_log = obs_path.read_text(encoding="utf-8")
        assert "SENSITIVE_MSG_" not in raw_log
        assert "sk-sim-secret" not in raw_log
        assert "adm-sim-secret" not in raw_log
        rows = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
        final_rows = [r for r in rows if r.get("final") is True]
        # 100 requests minus 5 /_relay/health (health doesn't spam observe log) = 95 final records
        assert len(final_rows) == 95
        required_keys = {
            "ts", "rid", "attempt", "final", "method", "route", "model", "stream",
            "preprocess_ms", "ttfb_event_ms", "first_content_ms", "first_emit_ms",
            "total_ms", "cancelled", "body_B", "system_B", "tools_B", "history_B",
            "old_tool_outputs_B", "prompt_est_B", "last_is_tool", "tool_count",
            "tool_choice_raw", "reasoning_effort", "effective_tier", "attachment_flag",
            "status", "retry_reason", "result_class", "policy_mode",
        }
        assert required_keys.issubset(set(final_rows[0].keys()))
        assert sum(1 for r in final_rows if r["result_class"] == "blocked_admin") == 10
        assert sum(1 for r in final_rows if r["result_class"] == "blocked_cors_origin") == 5
        assert sum(1 for r in final_rows if r["result_class"] == "blocked_method") == 5
        assert sum(1 for r in final_rows if r["retry_reason"] == "transient_502" and r["attempt"] == 2) == 10
        assert sum(1 for r in final_rows if r["tool_choice_raw"] == "auto") == 15
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        up_srv.shutdown()
        up_srv.server_close()


def test_wo01_q3_nested_retry_amplification_measurement(tmp_path: Path):
    """Simulate 8083 inner retry_attempts=3 under 8084 outer retry paths to measure exact amplification ceiling."""
    relay_mod = _load("local-relay.py", "relay_wo01_q3_test")
    counters = {"gateway_calls": 0, "simulated_upstream_attempts": 0}
    INNER_RETRY_ATTEMPTS = 3  # Mirrors v4.34.1/v4.36.0 gemini.go: for attempt := 0; attempt < RetryAttempts; attempt++

    class NestedMockGateway(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            counters["gateway_calls"] += 1
            scenario = payload.get("scenario")
            if scenario == "transient_502":
                counters["simulated_upstream_attempts"] += INNER_RETRY_ATTEMPTS
                err = b'{"error":{"message":"upstream returned no content frame"}}'
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            if scenario == "sse_empty_then_fail":
                counters["simulated_upstream_attempts"] += INNER_RETRY_ATTEMPTS
                if payload.get("stream") is True:
                    sse = (
                        b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame"}}\n\n'
                        b'data: [DONE]\n\n'
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(sse)
                    return
                err = b'{"error":{"message":"upstream returned no content frame"}}'
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            if scenario == "worst_case_502_then_sse_empty":
                counters["simulated_upstream_attempts"] += INNER_RETRY_ATTEMPTS
                if counters["gateway_calls"] == 1:
                    err = b'{"error":{"message":"upstream returned no content frame"}}'
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                if payload.get("stream") is True:
                    sse = (
                        b'data: {"error":{"type":"upstream_error","message":"upstream returned no content frame"}}\n\n'
                        b'data: [DONE]\n\n'
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(sse)
                    return
                err = b'{"error":{"message":"upstream returned no content frame"}}'
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)

        def log_message(self, *args):
            pass

    gw = ThreadingHTTPServer(("127.0.0.1", 0), NestedMockGateway)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{gw.server_port}",
        api_key="k",
        admin_token="t",
        transient_retry_delay_sec=0.0,
    )
    relay_srv, _, _ = _start_relay(relay_mod, cfg)

    try:
        url = f"http://127.0.0.1:{relay_srv.server_port}/v1/chat/completions"

        # History vs v2.1 P0-1 diff:
        # - Legacy WO-01 baseline observed 3 gateway calls on SSE empty (Stage 1 + Stage 2) and
        #   4 gateway calls on 502 -> SSE empty (502 retry stacked with Stage 1 + Stage 2).
        # - v2.1 P0-1 introduces unified per-rid RequestAttemptLedger capping 8084 outbound calls
        #   STRICTLY at <= 2 across ALL modes/paths (502 retry, empty-stream fallback, and guard
        #   correction are strictly mutually exclusive). Inner 8083 retry_attempts=3 is reported
        #   separately rather than multiplying 8084 calls as a global upper-bound claim.

        # Case 1: transient 502 -> strictly 2 gateway calls from 8084
        counters["gateway_calls"] = 0
        counters["simulated_upstream_attempts"] = 0
        req1 = urllib.request.Request(
            url,
            data=json.dumps({"model": "gemini-4-neon", "scenario": "transient_502", "messages": [{"role": "user", "content": "x"}]}).encode(),
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(req1, timeout=5.0)
        assert counters["gateway_calls"] == 2

        # Case 2: SSE empty frame -> 1 stream + at most 1 pre-commit fallback = 2 gateway calls (was 3 in v1/v2)
        counters["gateway_calls"] = 0
        counters["simulated_upstream_attempts"] = 0
        req2 = urllib.request.Request(
            url,
            data=json.dumps({
                "model": "gemini-4-neon",
                "stream": True,
                "scenario": "sse_empty_then_fail",
                "messages": [{"role": "user", "content": "x"}],
                "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
            }).encode(),
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=5.0) as r:
            r.read()
        assert counters["gateway_calls"] == 2

        # Case 3: 502 retry -> SSE empty -> mutually exclusive, stops at 2 gateway calls (was 4 in v1/v2)
        counters["gateway_calls"] = 0
        counters["simulated_upstream_attempts"] = 0
        req3 = urllib.request.Request(
            url,
            data=json.dumps({
                "model": "gemini-4-neon",
                "stream": True,
                "scenario": "worst_case_502_then_sse_empty",
                "messages": [{"role": "user", "content": "x"}],
                "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
            }).encode(),
            method="POST",
        )
        with urllib.request.urlopen(req3, timeout=5.0) as r:
            r.read()
        assert counters["gateway_calls"] == 2
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        gw.shutdown()
        gw.server_close()


def test_wo01_relay_never_resets_proxy_on_429_auth_or_slot_errors():
    relay_mod = _load("local-relay.py", "relay_wo01_noreset_test")
    assert relay_mod.is_proxy_unavailable_error(502, b'{"error":{"type":"proxy_unavailable","message":"ip_slot_full"}}') is False
    assert relay_mod.is_proxy_unavailable_error(502, b'{"error":{"message":"proxy_unavailable 429 rate_limit"}}') is False
    assert relay_mod.is_proxy_unavailable_error(502, b'{"error":{"message":"proxy_unavailable 401 unauthorized cookie"}}') is False
    assert relay_mod.is_proxy_unavailable_error(429, b'{"error":{"type":"proxy_unavailable"}}') is False
    assert relay_mod.is_proxy_unavailable_error(401, b'{"error":{"type":"proxy_unavailable"}}') is False
    assert relay_mod.is_proxy_unavailable_error(403, b'{"error":{"type":"proxy_unavailable"}}') is False
    assert relay_mod.is_proxy_unavailable_error(502, b'{"error":{"type":"proxy_unavailable","message":"circuit open"}}') is True

