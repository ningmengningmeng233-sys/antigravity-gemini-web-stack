"""Unit tests for the decoupled runtime_config, stack-ctl, headless mode, and portability guards."""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import sys
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = Path(__file__).resolve().parent


def load_module(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_config_priority_env_over_json_over_defaults(tmp_path):
    rc = load_module("runtime_config.py", "runtime_config_prio_test")
    cfg_file = tmp_path / "stack-config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "gateway": {"port": 18083, "exe": "bin/gw.exe"},
                "relay": {"port": 18084, "context_length": 32000},
                "proxy": {"url": "http://127.0.0.1:7890"},
                "lab": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )

    cfg1 = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
    assert cfg1.gateway.port == 18083
    assert cfg1.gateway.exe == (tmp_path / "bin" / "gw.exe").resolve()
    assert cfg1.relay.port == 18084
    assert cfg1.relay.context_length == 32000
    assert cfg1.proxy.port == 7890
    assert cfg1.lab.enabled is False
    assert cfg1.watchdog.mutex_name == "Local\\WebQuotaWatchdogMutex_18084"

    # Env vars must override JSON
    cfg2 = rc.load_stack_config(
        root=tmp_path,
        env={
            "WEBQUOTA_GATEWAY_PORT": "19083",
            "WEBQUOTA_RELAY_PORT": "19084",
            "WEBQUOTA_PROXY_URL": "none",
            "WEBQUOTA_LAB_ENABLED": "1",
        },
        probe_proxy=False,
    )
    assert cfg2.gateway.port == 19083
    assert cfg2.relay.port == 19084
    assert cfg2.proxy.enabled is False
    assert cfg2.proxy.url == ""
    assert cfg2.lab.enabled is True


def test_proxy_auto_probe_picks_first_reachable_or_fallback(tmp_path):
    rc = load_module("runtime_config.py", "runtime_config_proxy_test")
    cfg_hit = rc.load_stack_config(
        root=tmp_path,
        env={},
        probe_proxy=True,
        tcp_probe_fn=lambda h, p, t=0.25: (h, p) == ("127.0.0.1", 7890),
    )
    assert cfg_hit.proxy.enabled is True
    assert cfg_hit.proxy.port == 7890
    assert cfg_hit.proxy.url == "http://127.0.0.1:7890"

    cfg_fb = rc.load_stack_config(
        root=tmp_path,
        env={},
        probe_proxy=True,
        tcp_probe_fn=lambda h, p, t=0.25: False,
    )
    assert cfg_fb.proxy.enabled is True
    assert cfg_fb.proxy.port == 7897


def test_bundled_python_and_lab_discovery(tmp_path):
    rc = load_module("runtime_config.py", "runtime_config_disc_test")
    py_dir = tmp_path / "runtime" / "python"
    if sys.platform == "win32":
        py_dir.mkdir(parents=True)
        expected_py = py_dir / "python.exe"
        expected_pyw = py_dir / "pythonw.exe"
        expected_py.write_bytes(b"")
        expected_pyw.write_bytes(b"")
        lab_exe = tmp_path / "app" / "Antigravity Lab" / "Antigravity Lab.exe"
    elif sys.platform == "darwin":
        (py_dir / "bin").mkdir(parents=True)
        expected_py = py_dir / "bin" / "python3"
        expected_pyw = expected_py
        expected_py.write_bytes(b"")
        lab_exe = tmp_path / "app" / "Antigravity Lab.app" / "Contents" / "MacOS" / "Antigravity Lab"
    else:
        (py_dir / "bin").mkdir(parents=True)
        expected_py = py_dir / "bin" / "python3"
        expected_pyw = expected_py
        expected_py.write_bytes(b"")
        lab_exe = tmp_path / "app" / "Antigravity Lab" / "antigravity-lab"

    lab_exe.parent.mkdir(parents=True)
    lab_exe.write_bytes(b"")

    cfg = rc.load_stack_config(root=tmp_path, env={}, probe_proxy=False)
    assert cfg.python.executable == expected_py.resolve()
    assert cfg.python.windowless == expected_pyw.resolve()
    assert cfg.lab.exe == lab_exe.resolve()
    assert cfg.watchdog.mutex_name == rc.LEGACY_DEFAULT_MUTEX


def test_ensure_secrets_is_idempotent_and_never_leaks_plaintext(tmp_path):
    rc = load_module("runtime_config.py", "runtime_config_sec_test")
    res1 = rc.ensure_secrets(tmp_path)
    assert res1["ok"] is True
    assert set(res1["created"]) == {"api-key.txt", "admin-token.txt"}

    k1 = (tmp_path / "api-key.txt").read_text(encoding="utf-8").strip()
    t1 = (tmp_path / "admin-token.txt").read_text(encoding="utf-8").strip()
    assert k1.startswith("sk-wq-") and len(k1) > 20
    assert len(t1) == 32
    serialized1 = json.dumps(res1)
    assert k1 not in serialized1
    assert t1 not in serialized1

    # Second call must not overwrite existing secrets
    res2 = rc.ensure_secrets(tmp_path)
    assert res2["created"] == []
    assert (tmp_path / "api-key.txt").read_text(encoding="utf-8").strip() == k1
    assert (tmp_path / "admin-token.txt").read_text(encoding="utf-8").strip() == t1


def test_relay_local_health_endpoint_and_cli_parsing():
    relay_mod = load_module("local-relay.py", "local_relay_decouple_test")

    ns_legacy = relay_mod.parse_args(["18084"])
    assert ns_legacy.positional_port == 18084

    ns_flags = relay_mod.parse_args([
        "--host", "127.0.0.1",
        "--port", "18085",
        "--upstream", "http://127.0.0.1:18083",
        "--proxy-host", "127.0.0.1",
        "--proxy-port", "7890",
    ])
    assert ns_flags.port == 18085
    assert ns_flags.upstream == "http://127.0.0.1:18083"
    assert ns_flags.proxy_port == 7890

    cfg = relay_mod.RelayConfig(
        upstream="http://127.0.0.1:18083",
        api_key="dummy-key",
        proxy_host="127.0.0.1",
        proxy_port=7890,
        context_length=1000000,
    )
    handler = relay_mod.make_relay_handler(
        config=cfg,
        http_open=lambda req, timeout=None: (_ for _ in ()).throw(AssertionError("should not hit upstream")),
    )
    srv = relay_mod.RelayHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/_relay/health", timeout=3) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["upstream"] == "http://127.0.0.1:18083"
        assert data["proxy_port"] == 7890
        assert "dummy-key" not in json.dumps(data)
    finally:
        srv.shutdown()
        srv.server_close()


def test_start_all_headless_skips_lab_and_browser_popup(tmp_path, monkeypatch):
    mod = load_module("start-all.py", "start_all_headless_test")
    rc = load_module("runtime_config.py", "runtime_config_hl_test")
    cfg = rc.load_stack_config(root=tmp_path, env={"WEBQUOTA_PROXY_URL": "none"}, probe_proxy=False)

    spawned: list[list[str]] = []
    monkeypatch.setattr(mod, "tcp_alive", lambda h, p, timeout=0.8: True)
    monkeypatch.setattr(mod, "up", lambda url, timeout=2.5: True)
    monkeypatch.setattr(mod, "_is_watchdog_running", lambda: True)
    monkeypatch.setattr(mod, "_count_enabled_accounts", lambda: 0)
    monkeypatch.setattr(mod.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd))
    monkeypatch.setattr(mod.webbrowser, "open", lambda url: (_ for _ in ()).throw(AssertionError("no popup in headless")))

    res = mod.start_stack(cfg, headless=True, no_watchdog=True, init_secrets=True)
    assert res["ok"] is True
    assert res["mode"] == "headless"
    assert res["lab"]["state"] == "skipped"
    assert res["watchdog"]["state"] == "skipped"
    assert spawned == []
    assert (tmp_path / "api-key.txt").is_file()
    assert (tmp_path / "admin-token.txt").is_file()


def test_stack_ctl_config_and_init_secrets_json(tmp_path, capsys):
    ctl = load_module("stack-ctl.py", "stack_ctl_test")
    code1 = ctl.main(["init-secrets", "--root", str(tmp_path), "--json"])
    assert code1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["ok"] is True
    assert set(out1["created"]) == {"api-key.txt", "admin-token.txt"}

    code2 = ctl.main(["config", "--root", str(tmp_path), "--json"])
    assert code2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["root"] == str(tmp_path.resolve())
    assert out2["relay"]["openai_base_url"].endswith("/v1")
    assert out2["relay"]["mcp_url"].endswith("/mcp")
    assert out2["relay"]["health_url"].endswith("/_relay/health")


def test_custom_db_path_forwarded_to_gateway_spawn(tmp_path):
    rc = load_module("runtime_config.py", "runtime_config_db_test")
    wd = load_module("service-watchdog.py", "service_watchdog_db_test")
    (tmp_path / rc.default_gateway_exe_name()).write_bytes(b"")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "local-relay.py").write_text("", encoding="utf-8")

    custom_db = tmp_path / "isolated" / "custom.db"
    scfg = rc.load_stack_config(
        root=tmp_path,
        env={
            "WEBQUOTA_DB_PATH": str(custom_db),
            "WEBQUOTA_GATEWAY_PORT": "18083",
            "WEBQUOTA_RELAY_PORT": "18084",
            "WEBQUOTA_PROXY_URL": "none",
        },
        probe_proxy=False,
    )
    spawned: list[list[str]] = []
    dog = wd.ServiceWatchdog(
        wd.WatchdogConfig.from_stack_config(scfg),
        http_alive_fn=lambda url: False,
        tcp_alive_fn=lambda h, p: True,
        spawn_fn=lambda cmd, cwd: spawned.append(cmd),
        admin_token="tok",
    )
    dog.tick()
    gw_cmd = spawned[0]
    assert "--db" in gw_cmd and str(custom_db.resolve()) in gw_cmd
    assert "--proxy" not in gw_cmd
    assert "--port" in gw_cmd and "18083" in gw_cmd


def test_no_hardcoded_machine_paths_or_third_party_imports():
    runtime_py_files = [
        TOOLS_DIR / "runtime_config.py",
        TOOLS_DIR / "local-relay.py",
        TOOLS_DIR / "service-watchdog.py",
        TOOLS_DIR / "start-all.py",
        TOOLS_DIR / "health-check.py",
        TOOLS_DIR / "stack-ctl.py",
    ]
    vbs_path = ROOT / "launch-lab.vbs"
    if not vbs_path.exists():
        vbs_path = ROOT / "启动反重力Lab.vbs"
    text_files = runtime_py_files + [
        vbs_path,
        ROOT / "stack-config.example.json",
        ROOT / "EMBEDDING.md",
    ]

    cur_user = (os.environ.get("USERNAME") or os.environ.get("USER") or "").strip().lower()
    for fp in text_files:
        content = fp.read_text(encoding="utf-8")
        low = content.lower()
        if len(cur_user) >= 3:
            assert cur_user not in low, f"Hardcoded username found in {fp.name}"
        assert not re.search(r"[a-z]:[/\\]users[/\\]", low), f"Hardcoded Windows user home path found in {fp.name}"
        assert not re.search(r"[a-z]:[/\\]ai[/\\]tools", low), f"Hardcoded local tools path found in {fp.name}"

    # Verify VBS is 100% pure ASCII so Windows Script Host never hits encoding/mojibake bugs
    vbs_bytes = vbs_path.read_bytes()
    assert all(b < 128 for b in vbs_bytes), f"{vbs_path.name} must be pure ASCII for cross-locale WSH safety"

    # Verify zero third-party imports in runtime Python scripts
    stdlib = set(getattr(sys, "stdlib_module_names", set())) | {"__future__", "runtime_config"}
    for fp in runtime_py_files:
        tree = ast.parse(fp.read_text(encoding="utf-8"))
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mods.add(a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        third = sorted(m for m in mods if m not in stdlib)
        assert third == [], f"Unexpected third-party imports in {fp.name}: {third}"
