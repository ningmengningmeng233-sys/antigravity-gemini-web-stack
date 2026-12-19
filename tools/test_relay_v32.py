"""v3.2.0 unit & end-to-end tests:
  - Full-protocol relay allowlist (/v1/responses + /v1beta/models/*)
  - Strict regex traversal blocking & ?key= scrubbing
  - Streaming zero-buffering SSE, ClientDisconnectWatcher cancellation, 502 auto-heal
  - Multi-proxy pool config & health-check reporting
  - 100% cross-platform runtime (POSIX fcntl mutex, ps/SIGTERM, Lab paths, no CREATE_NO_WINDOW crash)
  - v3.1 Nit clearance (relay_fallback.py split <1000L, Anthropic _record_observe consolidation)
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import os
import re
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent


def _load_mod(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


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


def _start_relay(relay_mod, cfg, *, probe_fn=None):
    coord = relay_mod.ResetCoordinator()
    state = relay_mod.RelayState()
    handler_cls = relay_mod.make_relay_handler(
        config=cfg,
        reset_coordinator=coord,
        probe_fn=probe_fn or (lambda h, p, t: True),
        relay_state=state,
    )
    srv = relay_mod.RelayHTTPServer(("127.0.0.1", 0), handler_cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, state


# =============================================================================
# 1. /v1/responses (Codex CLI) & /v1beta/models/* (Google GenAI) End-to-End
# =============================================================================

def test_v1_responses_stream_nonstream_502_heal_and_disconnect(tmp_path: Path):
    relay_mod = _load_mod("local-relay.py", "relay_v32_responses_test")
    seen_reqs: list[dict] = []
    proxy_resets: list[str] = []
    hang_ready = threading.Event()
    upstream_eof_at: list[float] = []
    flaky_state = {"calls": 0}

    class ResponsesUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/admin/api/proxies":
                body = b'[{"id":1,"enabled":true,"fail_count":4}]'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path == "/admin/api/proxies/1/reset":
                proxy_resets.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            seen_reqs.append({
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "payload": payload,
            })
            mode = payload.get("metadata_mode", "")
            if mode == "proxy_502_once":
                flaky_state["calls"] += 1
                if flaky_state["calls"] == 1:
                    err = b'{"error":{"type":"proxy_unavailable","message":"proxy_unavailable circuit open"}}'
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

            if mode == "hang_disconnect":
                hang_ready.set()
                deadline = time.monotonic() + 8.0
                sock = self.connection
                while time.monotonic() < deadline:
                    try:
                        rlist, _, xlist = select.select([sock], [], [sock], 0.1)
                        if xlist:
                            upstream_eof_at.append(time.monotonic())
                            return
                        if rlist and len(sock.recv(1, socket.MSG_PEEK)) == 0:
                            upstream_eof_at.append(time.monotonic())
                            return
                    except OSError:
                        upstream_eof_at.append(time.monotonic())
                        return
                return

            if payload.get("stream") is True:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hello "}\n\n')
                self.wfile.flush()
                self.wfile.write(b'event: response.completed\ndata: {"type":"response.completed"}\n\n')
                self.wfile.flush()
                return

            body = json.dumps({"id": "resp_1", "object": "response", "output_text": "world"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), ResponsesUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    obs_path = tmp_path / "responses-obs.jsonl"
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="sk-local-8083-secret",
        admin_token="adm-8083-tok",
        transient_retry_delay_sec=0.0,
        observability_log_path=obs_path,
    )
    srv, _ = _start_relay(relay_mod, cfg)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{srv.server_port}"

    try:
        # 1. Non-stream POST /v1/responses injects 8083 Bearer key & strips client auth
        req1 = urllib.request.Request(
            f"{base}/v1/responses",
            data=json.dumps({"model": "gemini-4-neon", "input": "SENSITIVE_INPUT_PROMPT"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer wrong-client-key"},
            method="POST",
        )
        with opener.open(req1, timeout=5) as r1:
            assert r1.status == 200
            assert json.loads(r1.read().decode("utf-8"))["output_text"] == "world"
        assert seen_reqs[-1]["auth"] == "Bearer sk-local-8083-secret"

        # 2. Stream POST /v1/responses SSE passthrough
        req2 = urllib.request.Request(
            f"{base}/v1/responses",
            data=json.dumps({"model": "gemini-4-neon", "stream": True, "input": "hi"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req2, timeout=5) as r2:
            assert r2.status == 200
            data2 = r2.read()
            assert b"response.output_text.delta" in data2
            assert b"response.completed" in data2

        # 3. 502 proxy_unavailable auto-heal
        req3 = urllib.request.Request(
            f"{base}/v1/responses",
            data=json.dumps({"model": "gemini-4-neon", "metadata_mode": "proxy_502_once", "input": "retry"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req3, timeout=5) as r3:
            assert r3.status == 200
            assert json.loads(r3.read().decode("utf-8"))["id"] == "resp_1"
        assert flaky_state["calls"] == 2
        assert proxy_resets == ["/admin/api/proxies/1/reset"]

        # 4. Millisecond ClientDisconnectWatcher propagation on POST /v1/responses
        payload4 = json.dumps({"model": "gemini-4-neon", "metadata_mode": "hang_disconnect", "input": "cancel"}).encode("utf-8")
        client = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5.0)
        client.sendall(
            b"POST /v1/responses HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(payload4)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + payload4
        )
        assert hang_ready.wait(timeout=3.0)
        t_close = time.monotonic()
        client.close()
        wait_end = time.monotonic() + 2.5
        while not upstream_eof_at and time.monotonic() < wait_end:
            time.sleep(0.05)
        assert upstream_eof_at, "Upstream did not observe client disconnect on /v1/responses"
        assert (upstream_eof_at[0] - t_close) < 2.0

        # 5. GET /v1/responses remains 403 (test_wo01_baseline contract), DELETE -> 405
        code_get, _, _ = _raw_http_request(srv.server_port, b"GET /v1/responses HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        assert code_get == 403
        code_del, _, _ = _raw_http_request(srv.server_port, b"DELETE /v1/responses HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        assert code_del == 405

        # Wait briefly for disconnect observe record flush
        time.sleep(0.25)
        raw_obs = obs_path.read_text(encoding="utf-8")
        assert "SENSITIVE_INPUT_PROMPT" not in raw_obs
        assert "sk-local-8083-secret" not in raw_obs
        assert "wrong-client-key" not in raw_obs
        rows = [json.loads(line) for line in raw_obs.splitlines() if line.strip()]
        assert any(r["route"] == "/v1/responses" and r["cancelled"] is True and r["status"] == 499 for r in rows)
    finally:
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


def test_v1beta_models_actions_key_redaction_unbuffered_sse_and_traversal_blocking(tmp_path: Path):
    relay_mod = _load_mod("local-relay.py", "relay_v32_v1beta_test")
    upstream_reqs: list[dict] = []
    release_second_chunk = threading.Event()
    hang_ready = threading.Event()
    upstream_eof_at: list[float] = []

    class GeminiUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            upstream_reqs.append({
                "method": "GET",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "goog_key": self.headers.get("x-goog-api-key"),
            })
            body = json.dumps({"models": [{"name": "models/gemini-2.5-pro"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            upstream_reqs.append({
                "method": "POST",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "goog_key": self.headers.get("x-goog-api-key"),
            })
            if ":streamGenerateContent" in self.path and b"hang_cancel" in raw:
                hang_ready.set()
                deadline = time.monotonic() + 8.0
                sock = self.connection
                while time.monotonic() < deadline:
                    try:
                        rlist, _, xlist = select.select([sock], [], [sock], 0.1)
                        if xlist:
                            upstream_eof_at.append(time.monotonic())
                            return
                        if rlist and len(sock.recv(1, socket.MSG_PEEK)) == 0:
                            upstream_eof_at.append(time.monotonic())
                            return
                    except OSError:
                        upstream_eof_at.append(time.monotonic())
                        return
                return

            if ":streamGenerateContent" in self.path:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'data: {"candidates":[{"content":{"parts":[{"text":"FIRST_FRAME"}]}}]}\n\n')
                self.wfile.flush()
                # Block second frame until client proves it already received FIRST_FRAME (zero buffering!)
                release_second_chunk.wait(timeout=4.0)
                self.wfile.write(b'data: {"candidates":[{"content":{"parts":[{"text":"SECOND_FRAME"}]}}]}\n\n')
                self.wfile.flush()
                return

            if ":countTokens" in self.path:
                body = b'{"totalTokens":42}'
            else:
                body = b'{"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    up = ThreadingHTTPServer(("127.0.0.1", 0), GeminiUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    obs_path = tmp_path / "v1beta-obs.jsonl"
    cfg = relay_mod.RelayConfig(
        upstream=f"http://127.0.0.1:{up.server_port}",
        api_key="sk-local-8083-goog",
        admin_token="adm-tok",
        observability_log_path=obs_path,
    )
    srv, _ = _start_relay(relay_mod, cfg)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{srv.server_port}"

    try:
        # 1. GET /v1beta/models?key=SECRET_Q1&pageSize=10 -> strips ?key=, keeps pageSize, injects local key
        with opener.open(f"{base}/v1beta/models?key=SECRET_Q1&pageSize=10", timeout=5) as r:
            assert r.status == 200
            assert "gemini-2.5-pro" in r.read().decode("utf-8")
        last = upstream_reqs[-1]
        assert last["path"] == "/v1beta/models?pageSize=10"
        assert "SECRET_Q1" not in last["path"]
        assert last["goog_key"] == "sk-local-8083-goog"
        assert last["auth"] == "Bearer sk-local-8083-goog"

        # 2. POST generateContent & countTokens with x-goog-api-key and ?key=
        req_gen = urllib.request.Request(
            f"{base}/v1beta/models/gemini-2.5-pro:generateContent?key=SECRET_Q2",
            data=b'{"contents":[{"parts":[{"text":"PRIVATE_GEMINI_TEXT"}]}]}',
            headers={"Content-Type": "application/json", "x-goog-api-key": "WRONG_CLIENT_GOOG_KEY"},
            method="POST",
        )
        with opener.open(req_gen, timeout=5) as r:
            assert r.status == 200
            assert b"candidates" in r.read()
        assert upstream_reqs[-1]["path"] == "/v1beta/models/gemini-2.5-pro:generateContent"
        assert upstream_reqs[-1]["goog_key"] == "sk-local-8083-goog"

        req_cnt = urllib.request.Request(
            f"{base}/v1beta/models/gemini-2.5-pro:countTokens",
            data=b'{"contents":[{"parts":[{"text":"hi"}]}]}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_cnt, timeout=5) as r:
            assert r.status == 200
            assert json.loads(r.read().decode("utf-8"))["totalTokens"] == 42

        # 3. POST streamGenerateContent?alt=sse&key=SECRET_Q3 -> unbuffered first SSE frame + preserves ?alt=sse
        s_sock = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5.0)
        s_body = b'{"contents":[{"parts":[{"text":"stream"}]}]}'
        s_sock.sendall(
            b"POST /v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse&key=SECRET_Q3 HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(s_body)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + s_body
        )
        s_sock.settimeout(2.0)
        received = b""
        while b"FIRST_FRAME" not in received:
            chunk = s_sock.recv(4096)
            assert chunk, "Connection closed before FIRST_FRAME arrived"
            received += chunk
        # First frame arrived BEFORE upstream released second chunk!
        release_second_chunk.set()
        while True:
            chunk = s_sock.recv(4096)
            if not chunk:
                break
            received += chunk
        s_sock.close()
        assert b"SECOND_FRAME" in received
        assert upstream_reqs[-1]["path"] == "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
        assert "SECRET_Q3" not in upstream_reqs[-1]["path"]

        # 4. Client disconnect on /v1beta streamGenerateContent propagates <2s
        c_body = b'{"contents":[{"parts":[{"text":"hang_cancel"}]}]}'
        c_sock = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5.0)
        c_sock.sendall(
            b"POST /v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse&key=SECRET_Q4 HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(c_body)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + c_body
        )
        assert hang_ready.wait(timeout=3.0)
        t_close = time.monotonic()
        c_sock.close()
        deadline = time.monotonic() + 2.5
        while not upstream_eof_at and time.monotonic() < deadline:
            time.sleep(0.05)
        assert upstream_eof_at and (upstream_eof_at[0] - t_close) < 2.0

        hits_before_attacks = len(upstream_reqs)

        # 5. Adversarial path traversal, encoding bypass, illegal actions, admin & well-known -> ALL 403/405
        for method, bad_path, expected_code in (
            ("POST", "/v1beta/models/../admin", 403),
            ("GET", "/v1beta/models/../admin/api/cookies", 403),
            ("POST", "/v1beta/models/..%2fadmin:generateContent", 403),
            ("POST", "/v1beta/models/%2e%2e/admin:generateContent", 403),
            ("POST", "/v1beta/models/foo..bar:generateContent", 403),
            ("POST", "/v1beta/models/a/b:generateContent", 403),
            ("POST", "/v1beta/models/foo:delete", 403),
            ("POST", "/v1beta/models/foo:embedContent", 403),
            ("POST", "/v1beta/models/{model}:{action}", 403),
            ("POST", "/v1beta/models/*", 403),
            ("POST", "/v1beta//models/gemini-2.5-pro:generateContent", 403),
            ("POST", "/v1beta/models//gemini-2.5-pro:generateContent", 403),
            ("GET", "/v1beta/models/gemini-2.5-pro:generateContent", 405),
            ("POST", "/v1beta/models", 405),
            ("GET", "/.well-known/openid-configuration", 403),
            ("GET", "/health", 403),
            ("GET", "/healthz", 403),
            ("GET", "/admin/api/proxies", 403),
        ):
            code, _, _ = _raw_http_request(
                srv.server_port,
                f"{method} {bad_path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii"),
            )
            assert code == expected_code, f"{method} {bad_path} expected {expected_code}, got {code}"

        # Zero malicious requests ever reached upstream
        assert len(upstream_reqs) == hits_before_attacks
        assert relay_mod.match_v1beta_model_action("//v1beta/models/gemini-2.5-pro:generateContent") is None
        assert relay_mod.match_v1beta_model_action("/v1beta/models/gemini-2.5-pro:generateContent") == ("gemini-2.5-pro", "generateContent")

        # 6. Verify observe log has ZERO leaked ?key= secrets or prompt text
        time.sleep(0.25)
        raw_obs = obs_path.read_text(encoding="utf-8")
        for secret in ("SECRET_Q1", "SECRET_Q2", "SECRET_Q3", "SECRET_Q4", "WRONG_CLIENT_GOOG_KEY", "sk-local-8083-goog", "PRIVATE_GEMINI_TEXT"):
            assert secret not in raw_obs, f"Leaked {secret} into observe log!"
        rows = [json.loads(line) for line in raw_obs.splitlines() if line.strip()]
        assert any(
            r["route"] == "/v1beta/models/gemini-2.5-pro:streamGenerateContent"
            and r["model"] == "gemini-2.5-pro"
            and r["stream"] is True
            for r in rows
        )
    finally:
        release_second_chunk.set()
        srv.shutdown()
        srv.server_close()
        up.shutdown()
        up.server_close()


# =============================================================================
# 2. Multi-Proxy Pool Configuration & Health Check
# =============================================================================

def test_multi_proxy_pool_config_env_override_redaction_and_health_check(tmp_path: Path, monkeypatch):
    rc = _load_mod("runtime_config.py", "rc_v32_pool_test")
    hc = _load_mod("health-check.py", "hc_v32_pool_test")

    # 1. Legacy single proxy.url -> 100% unchanged defaults
    cfg_legacy = rc.load_stack_config(
        root=tmp_path,
        env={"WEBQUOTA_PROXY_URL": "http://127.0.0.1:7897"},
        probe_proxy=False,
    )
    assert cfg_legacy.proxy.enabled is True
    assert cfg_legacy.proxy.url == "http://127.0.0.1:7897"
    assert cfg_legacy.proxy.pool == ()
    assert cfg_legacy.proxy.strict_binding is False

    # 2. stack-config.json proxy.pool + credential redaction in to_public_dict()
    (tmp_path / "stack-config.json").write_text(
        json.dumps({
            "proxy": {
                "url": "http://127.0.0.1:7897",
                "strict_binding": True,
                "pool": [
                    {"name": "us-1", "url": "http://user:s3cr3t@127.0.0.1:17891", "weight": 2, "enabled": True},
                    {"name": "jp-2", "url": "socks5://127.0.0.1:17892", "weight": 1, "enabled": False},
                ],
            }
        }),
        encoding="utf-8",
    )
    cfg_file = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
    assert cfg_file.proxy.strict_binding is True
    assert len(cfg_file.proxy.pool) == 2
    assert cfg_file.proxy.pool[0].name == "us-1"
    assert cfg_file.proxy.pool[0].port == 17891
    assert cfg_file.proxy.pool[0].weight == 2
    assert cfg_file.proxy.pool[1].enabled is False
    pub_text = json.dumps(cfg_file.to_public_dict())
    assert "s3cr3t" not in pub_text
    assert "127.0.0.1:17891" in pub_text

    # 3. WEBQUOTA_PROXY_POOL_JSON overrides file pool; invalid JSON falls back safely
    env_pool = json.dumps([
        {"name": "docker-a", "url": "http://127.0.0.1:18891", "weight": 3, "enabled": True},
        {"name": "docker-b", "url": "http://127.0.0.1:18892", "weight": 1, "enabled": True},
    ])
    cfg_env = rc.load_stack_config(
        root=tmp_path,
        env={"WEBQUOTA_PROXY_POOL_JSON": env_pool},
        probe_proxy=False,
    )
    assert [e.name for e in cfg_env.proxy.pool] == ["docker-a", "docker-b"]
    cfg_bad_env = rc.load_stack_config(
        root=tmp_path,
        env={"WEBQUOTA_PROXY_POOL_JSON": "{broken-json"},
        probe_proxy=False,
    )
    assert [e.name for e in cfg_bad_env.proxy.pool] == ["us-1", "jp-2"]

    # 4. health-check.py multi-proxy pool probing + DB account binding summary (with & without proxies table)
    db_path = tmp_path / "data" / "gemini.db"
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE proxies (id INTEGER PRIMARY KEY, name TEXT, enabled INTEGER, fail_count INTEGER)")
        con.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, label TEXT, status TEXT, fail_count INTEGER, proxy_id INTEGER)")
        con.execute("INSERT INTO proxies VALUES (1, 'docker-a', 1, 0)")
        con.execute("INSERT INTO accounts VALUES (12, 'acct-a', 'enabled', 0, 1)")

    accs, proxies = hc._read_db_accounts_and_proxies(db_path)
    assert len(accs) == 1 and accs[0]["proxy_name"] == "docker-a"
    assert len(proxies) == 1

    # Legacy DB without proxies table or accounts.proxy_id must degrade gracefully
    legacy_db = tmp_path / "data" / "legacy.db"
    with sqlite3.connect(legacy_db) as con:
        con.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, label TEXT, status TEXT, fail_count INTEGER)")
        con.execute("INSERT INTO accounts VALUES (1, 'old-acc', 'enabled', 0)")
    l_accs, l_proxies = hc._read_db_accounts_and_proxies(legacy_db)
    assert len(l_accs) == 1 and l_accs[0]["proxy_id"] is None and l_proxies == []

    # Verify health-check reports pool check (one reachable, one down -> FAIL)
    monkeypatch.setattr(hc, "tcp_ok", lambda host, port, timeout=1.0: port in (7897, 18891))
    monkeypatch.setattr(hc._RC, "is_mutex_held", lambda name: True)
    res_hc = hc.run_health_checks(cfg_env, headless=True)
    pool_chk = next(c for c in res_hc["checks"] if c["name"] == "多代理池连通性")
    assert pool_chk["ok"] is False
    assert "1/2 可达" in pool_chk["detail"]
    assert res_hc["proxy_pool"]["configured"] == 2
    assert len(res_hc["proxy_pool"]["items"]) == 2


# =============================================================================
# 3. 100% Cross-Platform Runtime (POSIX fcntl, ps/SIGTERM, Lab paths, no crash)
# =============================================================================

def test_cross_platform_binary_names_lab_paths_and_posix_fcntl_mutex(tmp_path: Path, monkeypatch):
    rc = _load_mod("runtime_config.py", "rc_v32_xplat_test")

    # 1. Gateway binary name adaptation & .exe -> extensionless fallback on Linux/macOS
    assert rc.default_gateway_exe_name("win32") == "gemini-web2api-go.exe"
    assert rc.default_gateway_exe_name("linux") == "gemini-web2api-go"
    assert rc.default_gateway_exe_name("darwin") == "gemini-web2api-go"

    posix_bin = tmp_path / "gemini-web2api-go"
    posix_bin.write_bytes(b"ELF")
    assert rc.resolve_gateway_exe(tmp_path, "gemini-web2api-go.exe", platform="linux") == posix_bin.resolve()
    assert rc.resolve_gateway_exe(tmp_path, "", platform="darwin") == posix_bin.resolve()
    assert rc.resolve_gateway_exe(tmp_path, "gemini-web2api-go.exe", platform="win32") == (tmp_path / "gemini-web2api-go.exe").resolve()

    # 2. Three-OS Antigravity Lab appdata resolution
    win_dir = rc.resolve_lab_appdata(tmp_path, "auto", platform="win32", env={"APPDATA": str(tmp_path / "WinAppData")})
    assert win_dir == (tmp_path / "WinAppData" / "AGY Lab").resolve()
    mac_dir = rc.resolve_lab_appdata(tmp_path, "auto", platform="darwin", env={})
    assert mac_dir.name == "AGY Lab" and "Library" in mac_dir.parts and "Application Support" in mac_dir.parts
    lin_dir = rc.resolve_lab_appdata(tmp_path, "auto", platform="linux", env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")})
    assert lin_dir == (tmp_path / "xdg" / "AGY Lab").resolve()

    # 3. POSIX fcntl.flock single-instance mutex lifecycle (mocked fcntl on Windows or real on POSIX)
    locked_inodes: dict[str, int] = {}

    class FakeFcntl:
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        @staticmethod
        def flock(fd: int, op: int) -> None:
            key = f"fd_path"
            # Track by file stat inode/ino or path map via fd->path not needed; use single lock table per test
            if op & FakeFcntl.LOCK_UN:
                for k, holder in list(locked_inodes.items()):
                    if holder == fd:
                        del locked_inodes[k]
                return
            if key in locked_inodes and locked_inodes[key] != fd:
                raise BlockingIOError("Resource temporarily unavailable")
            locked_inodes[key] = fd

    monkeypatch.setattr(rc.sys, "platform", "linux")
    monkeypatch.setattr(rc, "fcntl", FakeFcntl)
    monkeypatch.setattr(rc.tempfile, "gettempdir", lambda: str(tmp_path))

    mname = "Local\\TestPosixMutex_v32"
    assert rc.is_mutex_held(mname) is False
    h1 = rc.acquire_single_instance_mutex(mname)
    assert h1 is not None
    assert rc.is_mutex_held(mname) is True
    assert rc.acquire_single_instance_mutex(mname) is None
    assert rc.acquire_lock_mutex(mname, wait_ms=60) is None
    rc.release_mutex(h1)
    assert rc.is_mutex_held(mname) is False
    h2 = rc.acquire_lock_mutex(mname, wait_ms=100)
    assert h2 is not None
    rc.release_lock_mutex(h2)
    assert rc.is_mutex_held(mname) is False


def test_start_all_and_watchdog_import_cleanly_without_create_no_window_and_use_posix_session(tmp_path: Path, monkeypatch):
    # Temporarily remove subprocess.CREATE_NO_WINDOW to prove zero AttributeError on macOS/Linux import!
    had_attr = hasattr(subprocess, "CREATE_NO_WINDOW")
    orig_val = getattr(subprocess, "CREATE_NO_WINDOW", None)
    if had_attr:
        monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW")
    monkeypatch.setattr(sys, "platform", "linux")

    sa = _load_mod("start-all.py", "start_all_v32_posix_import_test")
    wd = _load_mod("service-watchdog.py", "watchdog_v32_posix_import_test")

    assert sa.NO_WINDOW == 0
    assert sa._bg_popen_kwargs() == {"start_new_session": True}
    assert sa._bg_popen_kwargs(detached_gui=True) == {"start_new_session": True}
    assert wd._bg_popen_kwargs() == {"start_new_session": True}

    # Verify watchdog spawns extensionless gateway binary on Linux
    (tmp_path / "gemini-web2api-go").write_bytes(b"ELF")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "local-relay.py").write_text("", encoding="utf-8")
    spawned: list[list[str]] = []
    dog = wd.ServiceWatchdog(
        wd.WatchdogConfig(root=tmp_path, log_path=tmp_path / "wd.log"),
        http_alive_fn=lambda url: False,
        tcp_alive_fn=lambda h, p: True,
        spawn_fn=lambda cmd, cwd: spawned.append(cmd),
        admin_token="tok",
    )
    dog.tick()
    assert spawned and spawned[0][0].endswith("gemini-web2api-go")

    if had_attr:
        setattr(subprocess, "CREATE_NO_WINDOW", orig_val)


def test_stack_ctl_posix_pid_discovery_and_sigterm_sigkill_fallback(tmp_path: Path, monkeypatch):
    ctl = _load_mod("stack-ctl.py", "stack_ctl_v32_posix_test")
    rc = _load_mod("runtime_config.py", "rc_v32_ctl_posix_test")

    monkeypatch.setattr(ctl.sys, "platform", "linux")
    monkeypatch.setattr(rc.sys, "platform", "linux")
    cfg = rc.load_stack_config(root=tmp_path, env={"WEBQUOTA_PROXY_URL": "none"}, probe_proxy=False)
    root_s = str(tmp_path.resolve())

    # Create optional PID file for gateway and fake ps output for watchdog/relay + unrelated process
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "gateway.pid").write_text("41003\n", encoding="utf-8")

    fake_ps_out = "\n".join([
        f"41001 /usr/bin/python3 {root_s}/tools/service-watchdog.py --root {root_s}",
        f"41002 /usr/bin/python3 {root_s}/tools/local-relay.py --root {root_s}",
        f"41003 {root_s}/gemini-web2api-go --port 8083",
        "49999 /usr/bin/python3 /other/project/tools/local-relay.py",
    ])
    monkeypatch.setattr(ctl, "_pid_alive_posix", lambda pid: pid in (41001, 41002, 41003))
    monkeypatch.setattr(
        ctl.subprocess,
        "run",
        lambda *a, **kw: types.SimpleNamespace(stdout=fake_ps_out, returncode=0),
    )

    pids = ctl._find_stack_pids(cfg)
    assert pids["watchdog"] == [41001]
    assert pids["relay"] == [41002]
    assert pids["gateway"] == [41003]

    # Verify graceful SIGTERM -> immediate exit
    sent_sigs: list[tuple[int, int]] = []
    alive_set = {41001, 41002}

    def fake_kill(pid: int, sig: int) -> None:
        if sig == 0:
            if pid not in alive_set:
                raise ProcessLookupError()
            return
        sent_sigs.append((pid, sig))
        if pid == 41001:
            alive_set.discard(41001)
        elif pid == 41002 and sig == getattr(signal, "SIGKILL", signal.SIGTERM):
            alive_set.discard(41002)

    monkeypatch.setattr(ctl.os, "kill", fake_kill)
    monkeypatch.setattr(ctl, "_pid_alive_posix", lambda pid: pid in alive_set)

    assert ctl._terminate_pid_posix(41001, grace_sec=0.2) is True
    assert ctl._terminate_pid_posix(41002, grace_sec=0.05) is True
    assert (41001, getattr(signal, "SIGTERM", 15)) in sent_sigs
    assert (41002, getattr(signal, "SIGTERM", 15)) in sent_sigs
    if hasattr(signal, "SIGKILL"):
        assert (41002, signal.SIGKILL) in sent_sigs


# =============================================================================
# 4. v3.1 Nit Clearance & Hygiene Contracts
# =============================================================================

def test_v31_nit_clearance_module_line_limits_reexports_and_zero_third_party():
    # 1. relay_stream.py and relay_fallback.py both < 1,000 lines
    stream_lines = len((TOOLS_DIR / "relay_stream.py").read_text(encoding="utf-8").splitlines())
    fallback_lines = len((TOOLS_DIR / "relay_fallback.py").read_text(encoding="utf-8").splitlines())
    anth_lines = len((TOOLS_DIR / "relay_anthropic_handler.py").read_text(encoding="utf-8").splitlines())
    assert stream_lines < 1000, f"relay_stream.py still {stream_lines} lines"
    assert fallback_lines < 1000, f"relay_fallback.py is {fallback_lines} lines"
    assert anth_lines < 800, f"relay_anthropic_handler.py should be slimmed, got {anth_lines} lines"

    # 2. relay_anthropic_handler.py consolidates all `_emit_observe` calls into `_record_observe`
    anth_src = (TOOLS_DIR / "relay_anthropic_handler.py").read_text(encoding="utf-8")
    assert "def _record_observe(" in anth_src
    assert len(re.findall(r"handler\._emit_observe\(", anth_src)) == 1

    # 3. Direct import + re-export compatibility
    fb_mod = importlib.import_module("relay_fallback")
    st_mod = importlib.import_module("relay_stream")
    assert st_mod.try_nonstream_sse_fallback is fb_mod.try_nonstream_sse_fallback
    assert st_mod.stream_chat_sse_with_fallback is fb_mod.stream_chat_sse_with_fallback
    assert st_mod.handle_nonstream_chat_with_guard is fb_mod.handle_nonstream_chat_with_guard

    # 3b. Listen host safety: clamped to 127.0.0.1 on desktop, permits 0.0.0.0 only inside container runtime
    rl_mod = _load_mod("local-relay.py", "relay_v32_host_bind_test")
    assert rl_mod._resolve_listen_host("0.0.0.0", "127.0.0.1", env={}) == "127.0.0.1"
    assert rl_mod._resolve_listen_host("192.168.1.5", "127.0.0.1", env={"WEBQUOTA_ALLOW_CONTAINER_BIND": "1"}) == "127.0.0.1"
    assert rl_mod._resolve_listen_host("0.0.0.0", "127.0.0.1", env={"WEBQUOTA_ALLOW_CONTAINER_BIND": "1"}) == "0.0.0.0"
    assert rl_mod._resolve_listen_host("0.0.0.0", "127.0.0.1", env={"WEBQUOTA_APP_DIR": "/app"}) == "0.0.0.0"

    # 4. Zero hardcoded user paths & zero third-party imports across all v3.2 modified/new modules
    stdlib = set(getattr(sys, "stdlib_module_names", set())) | {
        "__future__", "runtime_config", "relay_observability", "relay_preprocess",
        "relay_transport", "relay_fallback", "relay_stream",
    }
    cur_user = (os.environ.get("USERNAME") or os.environ.get("USER") or "").strip().lower()
    for name in (
        "runtime_config.py",
        "local-relay.py",
        "relay_observability.py",
        "relay_fallback.py",
        "relay_stream.py",
        "relay_anthropic_handler.py",
        "health-check.py",
        "start-all.py",
        "stack-ctl.py",
        "service-watchdog.py",
    ):
        src = (TOOLS_DIR / name).read_text(encoding="utf-8")
        low = src.lower()
        if len(cur_user) >= 3:
            assert cur_user not in low, f"Hardcoded username in {name}"
        assert not re.search(r"[a-z]:[/\\]users[/\\]", low), f"Hardcoded user path in {name}"
        assert not re.search(r"[a-z]:[/\\]ai[/\\]tools", low), f"Hardcoded tools path in {name}"

        tree = ast.parse(src)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mods.add(a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        third = sorted(m for m in mods if m not in stdlib)
        assert third == [], f"Unexpected third-party imports in {name}: {third}"
