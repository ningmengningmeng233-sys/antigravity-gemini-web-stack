"""Regression tests for C1-grade hardening:
- SO_EXCLUSIVEADDRUSE on Windows (RelayHTTPServer)
- 45+ category upstream request header sanitization & dynamic Connection token stripping
- Order-preserving deduplicated NO_PROXY merge & env-only ADMIN_TOKEN launch
- Windows named kernel event graceful exit handshake & graceful-first stack-ctl stop
"""
from __future__ import annotations

import importlib.util
import socket
import sys
import threading
import time
from email.message import Message
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent


def _load_mod(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_45_plus_upstream_request_header_hygiene_and_connection_tokens():
    rt = _load_mod("relay_transport.py", "relay_transport_c1_test")
    assert len(rt.REQUEST_STRIP_HEADERS) >= 45

    headers = Message()
    headers["Connection"] = "keep-alive, X-Custom-Hop, X-Debug-Proxy"
    headers["Content-Type"] = "application/json"
    headers["Anthropic-Version"] = "2023-06-01"
    headers["Anthropic-Beta"] = "prompt-caching-2024-07-31"
    conn_tokens = rt.extract_connection_tokens(headers)
    assert "x-custom-hop" in conn_tokens
    assert "x-debug-proxy" in conn_tokens

    must_strip = [
        # Credential / identity
        "Authorization",
        "X-Api-Key",
        "X-Goog-Api-Key",
        "Api-Key",
        "X-Auth-Token",
        "X-Access-Token",
        "X-Authorization",
        "X-Api-Token",
        "X-Lingo-Token",
        "CF-Access-Token",
        "CF-Access-Jwt-Assertion",
        "CF-Access-Client-Id",
        "CF-Access-Client-Secret",
        "Cookie",
        "Set-Cookie",
        "Proxy-Authorization",
        # Proxy-chain spoofing
        "Host",
        "Forwarded",
        "X-Forwarded-For",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Forwarded-Port",
        "X-Forwarded-Server",
        "X-Forwarded-Prefix",
        "X-Real-IP",
        "CF-Connecting-IP",
        "True-Client-IP",
        "X-Client-IP",
        "X-Original-Forwarded-For",
        "X-Ssl-Client-Cert",
        "X-C1-Ingress",
        "X-Organization-Uuid",
        "Anthropic-Organization-Id",
        # Hop-by-hop / framing / dynamic Connection / proxy-*
        "Connection",
        "Content-Encoding",
        "Content-MD5",
        "Content-Digest",
        "Digest",
        "Content-Length",
        "Transfer-Encoding",
        "Expect",
        "TE",
        "Trailer",
        "Trailers",
        "Upgrade",
        "Proxy-Connection",
        "Proxy-Custom-Secret",
        "Keep-Alive",
        "Accept-Encoding",
        "X-Custom-Hop",
        "X-Debug-Proxy",
    ]
    for h in must_strip:
        assert rt.should_strip_upstream_request_header(h, conn_tokens), f"expected {h} to be stripped"

    must_keep = [
        "Content-Type",
        "Accept",
        "User-Agent",
        "Anthropic-Version",
        "Anthropic-Beta",
    ]
    for h in must_keep:
        assert not rt.should_strip_upstream_request_header(h, conn_tokens), f"expected {h} to be preserved"


def test_merge_no_proxy_preserves_existing_rules_without_duplicates():
    rc = _load_mod("runtime_config.py", "runtime_config_noproxy_test")
    assert rc.merge_no_proxy(None) == "127.0.0.1,localhost"
    assert (
        rc.merge_no_proxy("LOCALHOST, *.ts.net, 192.168.0.0/16, *.ts.net")
        == "LOCALHOST,*.ts.net,192.168.0.0/16,127.0.0.1"
    )
    env = {"NO_PROXY": "*.ts.net,10.0.0.0/8", "no_proxy": "localhost"}
    merged_env = rc.apply_merged_no_proxy(env)
    assert merged_env["NO_PROXY"] == "*.ts.net,10.0.0.0/8,localhost,127.0.0.1"
    assert merged_env["no_proxy"] == "*.ts.net,10.0.0.0/8,localhost,127.0.0.1"


def test_relay_http_server_exclusive_bind_on_windows():
    relay_mod = _load_mod("local-relay.py", "local_relay_exclusive_test")
    cfg = relay_mod.RelayConfig(upstream="http://127.0.0.1:18083", api_key="dummy")
    handler = relay_mod.make_relay_handler(config=cfg)
    srv = relay_mod.RelayHTTPServer(("127.0.0.1", 0), handler)
    try:
        port = srv.server_address[1]
        assert port > 0
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with pytest.raises(OSError):
                    probe.bind(("127.0.0.1", port))
    finally:
        srv.server_close()


def test_start_all_and_watchdog_pass_admin_token_via_env_and_merge_no_proxy(tmp_path, monkeypatch):
    rc = _load_mod("runtime_config.py", "runtime_config_env_test")
    start_mod = _load_mod("start-all.py", "start_all_env_test")
    wd_mod = _load_mod("service-watchdog.py", "service_watchdog_env_test")

    (tmp_path / rc.default_gateway_exe_name()).write_bytes(b"")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "local-relay.py").write_text("", encoding="utf-8")
    (tmp_path / "admin-token.txt").write_text("super-secret-admin-tok", encoding="utf-8")

    monkeypatch.setenv("NO_PROXY", "*.ts.net,192.168.1.0/24")

    # 1. Verify start-all.py
    cfg = rc.load_stack_config(
        root=tmp_path,
        env={"WEBQUOTA_PROXY_URL": "none", "WEBQUOTA_GATEWAY_PORT": "18883", "WEBQUOTA_RELAY_PORT": "18884"},
        probe_proxy=False,
    )
    spawned: list[tuple[list[str], dict | None]] = []
    calls = {"n": 0}

    def fake_up(url: str, timeout: float = 2.5) -> bool:
        calls["n"] += 1
        return calls["n"] > 2

    monkeypatch.setattr(start_mod, "up", fake_up)
    monkeypatch.setattr(start_mod, "_is_watchdog_running", lambda: True)
    monkeypatch.setattr(start_mod, "_count_enabled_accounts", lambda: 1)
    monkeypatch.setattr(
        start_mod.subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append((list(cmd), kw.get("env"))),
    )

    start_mod.start_stack(cfg, headless=True, no_watchdog=True)
    assert spawned, "expected gateway spawn"
    gw_cmd, gw_env = spawned[0]
    assert "--admin-token" not in gw_cmd
    assert "super-secret-admin-tok" not in " ".join(gw_cmd)
    assert gw_env is not None
    assert gw_env["ADMIN_TOKEN"] == "super-secret-admin-tok"
    assert "*.ts.net" in gw_env["NO_PROXY"]
    assert "127.0.0.1" in gw_env["NO_PROXY"]
    assert "localhost" in gw_env["NO_PROXY"]

    # 2. Verify service-watchdog.py
    wd_spawned: list[tuple[list[str], dict | None]] = []
    dog = wd_mod.ServiceWatchdog(
        wd_mod.WatchdogConfig.from_stack_config(cfg),
        http_alive_fn=lambda url: False,
        tcp_alive_fn=lambda h, p: True,
        spawn_fn=lambda cmd, cwd, env=None: wd_spawned.append((list(cmd), env)),
        admin_token="super-secret-admin-tok",
    )
    dog.tick()
    assert len(wd_spawned) >= 1
    wd_gw_cmd, wd_gw_env = wd_spawned[0]
    assert "--admin-token" not in wd_gw_cmd
    assert wd_gw_env is not None
    assert wd_gw_env["ADMIN_TOKEN"] == "super-secret-admin-tok"
    assert "*.ts.net" in wd_gw_env["NO_PROXY"]


def test_windows_named_exit_event_and_stack_ctl_graceful_first(monkeypatch):
    rc = _load_mod("runtime_config.py", "runtime_config_ev_test")
    ctl = _load_mod("stack-ctl.py", "stack_ctl_graceful_test")

    if sys.platform == "win32":
        ev_name = f"Local\\AgyGeminiExitUnitTest_{int(time.time() * 1000)}_{threading.get_ident()}"
        fired = threading.Event()
        rc.start_named_exit_event_watcher(ev_name, fired.set)
        signaled = False
        for _ in range(40):
            if rc.signal_named_exit_event(ev_name):
                signaled = True
                break
            time.sleep(0.02)
        assert signaled is True
        assert fired.wait(timeout=2.0)

    # Verify _stop_role_windows prefers graceful event over hard TerminateProcess
    hard_killed: list[int] = []
    alive_state = {51001: True, 51002: True}

    def fake_signal(ev: str) -> bool:
        alive_state[51001] = False  # 51001 exits gracefully on event; 51002 hangs
        return True

    monkeypatch.setattr(ctl._RC, "signal_named_exit_event", fake_signal)
    monkeypatch.setattr(ctl, "_pid_alive_windows", lambda pid: alive_state.get(pid, False))
    monkeypatch.setattr(
        ctl,
        "_terminate_pid_windows",
        lambda pid: (hard_killed.append(pid) or True),
    )

    stopped = ctl._stop_role_windows([51001, 51002], "Local\\FakeTestEvent", grace_sec=0.15)
    assert set(stopped) == {51001, 51002}
    assert hard_killed == [51002]
