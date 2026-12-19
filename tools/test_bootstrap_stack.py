"""Unit tests for tools/bootstrap-stack.py (offline, zero production touch)."""
from __future__ import annotations

import importlib.util
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent


def _load_bootstrap():
    spec = importlib.util.spec_from_file_location("bootstrap_stack_test", TOOLS_DIR / "bootstrap-stack.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_init_files_creates_templates_and_secrets_idempotently(tmp_path: Path):
    bs = _load_bootstrap()
    (tmp_path / "config.example.json").write_text('{"host": "127.0.0.1"}\n', encoding="utf-8")
    (tmp_path / "stack-config.example.json").write_text('{"relay": {"port": 8084}}\n', encoding="utf-8")

    r1 = bs.init_files(tmp_path)
    assert r1["ok"] is True
    assert set(r1["created_configs"]) == {"config.json", "stack-config.json"}
    assert (tmp_path / "api-key.txt").is_file()
    assert (tmp_path / "admin-token.txt").is_file()
    first_key = (tmp_path / "api-key.txt").read_text(encoding="utf-8").strip()
    assert first_key.startswith("sk-") and len(first_key) >= 24

    # Second call must preserve existing files and keys
    (tmp_path / "config.json").write_text('{"host": "127.0.0.1", "custom": true}\n', encoding="utf-8")
    r2 = bs.init_files(tmp_path)
    assert r2["created_configs"] == []
    assert set(r2["kept_configs"]) == {"config.json", "stack-config.json"}
    assert (tmp_path / "api-key.txt").read_text(encoding="utf-8").strip() == first_key
    assert '"custom": true' in (tmp_path / "config.json").read_text(encoding="utf-8")


def test_sync_gateway_aligns_api_key_and_applies_tuning(tmp_path: Path):
    bs = _load_bootstrap()
    local_key = "sk-antigravity-testkey-0123456789abcdef"
    (tmp_path / "api-key.txt").write_text(local_key + "\n", encoding="utf-8")
    (tmp_path / "admin-token.txt").write_text("admin-tok-test\n", encoding="utf-8")

    state = {
        "key": "sk-gemini-test-initial-dummy-key",
        "locked": False,
        "config": {
            "multi_turn": True,
            "strict_model": False,
            "auto_delete_conversation": False,
            "per_ip_rph": 200,
            "custom_preserved": "keep-me",
        },
        "auth_headers": [],
    }

    class MockAdmin(BaseHTTPRequestHandler):
        def _json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            state["auth_headers"].append(self.headers.get("Authorization"))
            if self.path == "/admin/api/apikey":
                return self._json(200, {"key": state["key"], "locked": state["locked"]})
            if self.path == "/admin/api/config":
                return self._json(200, {"config": state["config"]})
            return self._json(404, {})

        def do_PATCH(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if self.path == "/admin/api/apikey":
                state["key"] = body["key"]
                return self._json(200, {"ok": True})
            return self._json(404, {})

        def do_PUT(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if self.path == "/admin/api/config":
                state["config"] = body
                return self._json(200, {"config": state["config"]})
            return self._json(404, {})

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAdmin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        res = bs.sync_gateway(tmp_path, gateway_base_url=base, apply_tuning=True)
        assert res["ok"] is True
        assert res["api_key_action"] == "synced_local_to_gateway"
        assert state["key"] == local_key
        assert res["tuning_applied"] is True
        assert state["config"]["multi_turn"] is False
        assert state["config"]["strict_model"] is True
        assert state["config"]["auto_delete_conversation"] is True
        assert state["config"]["per_ip_rph"] == 1200
        assert state["config"]["strict_proxy_binding"] is True
        assert state["config"]["ext_sync_lease_min"] == 25
        assert state["config"]["custom_preserved"] == "keep-me"
        assert all(h == "Bearer admin-tok-test" for h in state["auth_headers"])

        # Explicit WEBQUOTA_PROXY_STRICT_BINDING=0 overrides strict_proxy_binding
        res_override = bs.sync_gateway(
            tmp_path,
            gateway_base_url=base,
            apply_tuning=True,
            environ={"WEBQUOTA_PROXY_STRICT_BINDING": "0"},
        )
        assert res_override["ok"] is True
        assert state["config"]["strict_proxy_binding"] is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_sync_gateway_proxy_pool_idempotent_and_rebalance(tmp_path: Path):
    bs = _load_bootstrap()
    local_key = "sk-antigravity-testkey-0123456789abcdef"
    (tmp_path / "api-key.txt").write_text(local_key + "\n", encoding="utf-8")
    (tmp_path / "admin-token.txt").write_text("admin-tok-pool\n", encoding="utf-8")
    (tmp_path / "stack-config.json").write_text(
        json.dumps(
            {
                "proxy": {
                    "url": "none",
                    "pool": [
                        {"name": "hk-1", "url": "http://127.0.0.1:7897", "weight": 2, "enabled": True},
                        {"name": "jp-2", "url": "socks5://127.0.0.1:10808", "weight": 1, "enabled": True},
                        {"name": "us-disabled", "url": "http://127.0.0.1:10809", "weight": 1, "enabled": False},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    state = {
        "key": local_key,
        "next_id": 2,
        "proxies": [
            {"id": 1, "name": "hk-1", "url": "http://127.0.0.1:7890", "weight": 1, "enabled": True},
        ],
        "rebalance_calls": 0,
        "patch_calls": [],
        "post_calls": [],
    }

    class MockProxyAdmin(BaseHTTPRequestHandler):
        def _json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/admin/api/apikey":
                return self._json(200, {"key": state["key"], "locked": False})
            if self.path == "/admin/api/proxies":
                return self._json(200, {"items": state["proxies"]})
            return self._json(404, {})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8") if n else "{}"
            body = json.loads(raw or "{}")
            if self.path == "/admin/api/proxies":
                pid = state["next_id"]
                state["next_id"] += 1
                state["post_calls"].append(body)
                state["proxies"].append(
                    {
                        "id": pid,
                        "name": body["name"],
                        "url": body["url"],
                        "weight": body["weight"],
                        "enabled": True,
                    }
                )
                return self._json(200, {"id": pid})
            if self.path == "/admin/api/proxies/rebalance":
                state["rebalance_calls"] += 1
                return self._json(200, {"ok": True, "assigned": len(state["proxies"])})
            return self._json(404, {})

        def do_PATCH(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if self.path.startswith("/admin/api/proxies/"):
                pid = int(self.path.rsplit("/", 1)[-1])
                state["patch_calls"].append((pid, body))
                for row in state["proxies"]:
                    if row["id"] == pid:
                        for k in ("name", "url", "weight", "enabled"):
                            if k in body and body[k] != "":
                                row[k] = body[k]
                return self._json(200, {"ok": True})
            return self._json(404, {})

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockProxyAdmin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        # First sync: updates hk-1, creates jp-2 and us-disabled (then disables us-disabled), and rebalances
        res1 = bs.sync_gateway(tmp_path, gateway_base_url=base, rebalance_proxies=True, environ={})
        assert res1["ok"] is True
        pp1 = res1["proxy_pool"]
        assert pp1["updated"] == ["hk-1"]
        assert pp1["created"] == ["jp-2", "us-disabled"]
        assert pp1["unchanged"] == []
        assert pp1["rebalanced"] is True
        assert state["rebalance_calls"] == 1
        by_name = {p["name"]: p for p in state["proxies"]}
        assert by_name["hk-1"]["url"] == "http://127.0.0.1:7897"
        assert by_name["hk-1"]["weight"] == 2
        assert by_name["jp-2"]["url"] == "socks5://127.0.0.1:10808"
        assert by_name["us-disabled"]["enabled"] is False

        # Second sync without changes: zero POST/PATCH mutations (strictly idempotent)
        post_before = len(state["post_calls"])
        patch_before = len(state["patch_calls"])
        res2 = bs.sync_gateway(tmp_path, gateway_base_url=base, rebalance_proxies=False, environ={})
        pp2 = res2["proxy_pool"]
        assert pp2["created"] == []
        assert pp2["updated"] == []
        assert set(pp2["unchanged"]) == {"hk-1", "jp-2", "us-disabled"}
        assert pp2["rebalanced"] is False
        assert len(state["post_calls"]) == post_before
        assert len(state["patch_calls"]) == patch_before

        # WEBQUOTA_PROXY_POOL_JSON overrides stack-config.json
        env_override = {
            "WEBQUOTA_PROXY_POOL_JSON": json.dumps(
                [{"name": "env-sg-1", "url": "127.0.0.1:9999", "weight": 3, "enabled": True}]
            )
        }
        res3 = bs.sync_gateway(tmp_path, gateway_base_url=base, environ=env_override)
        assert res3["proxy_pool"]["created"] == ["env-sg-1"]
        assert any(p["name"] == "env-sg-1" and p["url"] == "http://127.0.0.1:9999" for p in state["proxies"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_resolve_lab_appdata_dir_across_platforms(tmp_path: Path):
    bs = _load_bootstrap()
    fake_home = tmp_path / "home"

    win_dir = bs.resolve_lab_appdata_dir(
        tmp_path,
        platform="win32",
        environ={"APPDATA": str(tmp_path / "AppDataRoaming")},
        home=fake_home,
    )
    assert win_dir == (tmp_path / "AppDataRoaming" / "AGY Lab").resolve()

    mac_dir = bs.resolve_lab_appdata_dir(
        tmp_path,
        platform="darwin",
        environ={},
        home=fake_home,
    )
    assert mac_dir == (fake_home / "Library" / "Application Support" / "AGY Lab").resolve()

    linux_default = bs.resolve_lab_appdata_dir(
        tmp_path,
        platform="linux",
        environ={},
        home=fake_home,
    )
    assert linux_default == (fake_home / ".config" / "AGY Lab").resolve()

    linux_xdg = bs.resolve_lab_appdata_dir(
        tmp_path,
        platform="linux",
        environ={"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
        home=fake_home,
    )
    assert linux_xdg == (tmp_path / "xdg" / "AGY Lab").resolve()


def test_configure_lab_preserves_existing_entries_and_sets_webquota_root(tmp_path: Path):
    bs = _load_bootstrap()
    stack_root = tmp_path / "stack"
    plugin_sc = stack_root / "plugins" / "web-quota-monitor" / "sidecars" / "monitor"
    plugin_sc.mkdir(parents=True)
    (plugin_sc / "sidecar.json").write_text(
        json.dumps({"command": "node", "env": {"NODE_USE_ENV_PROXY": "0", "WEBQUOTA_ROOT": ""}}),
        encoding="utf-8",
    )

    lab_dir = tmp_path / "AGY Lab"
    (lab_dir / "gemini" / "config").mkdir(parents=True)
    (lab_dir / "model-connections.json").write_text(
        json.dumps([{"id": "keep-1", "baseUrl": "http://127.0.0.1:9999/v1", "model": "other-model"}]),
        encoding="utf-8",
    )
    (lab_dir / "gemini" / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"existing-mcp": {"url": "http://127.0.0.1:7777/mcp"}}}),
        encoding="utf-8",
    )
    (lab_dir / "gemini" / "config" / "config.json").write_text(
        json.dumps({"plugins": {"other-plugin": {"enabled": True}}}),
        encoding="utf-8",
    )

    res = bs.configure_lab(stack_root, lab_appdata_dir=lab_dir)
    assert res["ok"] is True
    assert res["skipped"] is False
    assert set(res["added_models"]) == set(bs.DEFAULT_LAB_MODELS)
    assert res["plugin_installed"] is True

    mc = json.loads((lab_dir / "model-connections.json").read_text(encoding="utf-8"))
    assert any(r["model"] == "other-model" for r in mc)
    assert any(r["model"] == "gemini-4-helium" and r["contextTokens"] == 1000000 and r["supportsImages"] is True for r in mc)

    mcp = json.loads((lab_dir / "gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert "existing-mcp" in mcp["mcpServers"]
    assert mcp["mcpServers"]["gemini-web-media"]["url"] == "http://127.0.0.1:8084/mcp"

    installed_sc = json.loads(
        (lab_dir / "gemini" / "config" / "plugins" / "web-quota-monitor" / "sidecars" / "monitor" / "sidecar.json")
        .read_text(encoding="utf-8")
    )
    assert installed_sc["env"]["WEBQUOTA_ROOT"] == str(stack_root.resolve())

    lab_cfg = json.loads((lab_dir / "gemini" / "config" / "config.json").read_text(encoding="utf-8"))
    assert lab_cfg["plugins"]["other-plugin"]["enabled"] is True
    assert lab_cfg["plugins"]["web-quota-monitor"]["enabled"] is True


def test_wo04_artifacts_no_hardcoded_personal_paths_and_lf_shell_scripts():
    targets = [
        REPO_ROOT / "install.sh",
        REPO_ROOT / "start.sh",
        REPO_ROOT / "stop.sh",
        REPO_ROOT / "health.sh",
        REPO_ROOT / "scripts" / "build-gateway.sh",
        REPO_ROOT / "scripts" / "docker-entrypoint.py",
        REPO_ROOT / "Dockerfile",
        REPO_ROOT / "docker-compose.yml",
        REPO_ROOT / ".dockerignore",
        REPO_ROOT / "stack-config.example.json",
        REPO_ROOT / "tools" / "bootstrap-stack.py",
        REPO_ROOT / ".github" / "workflows" / "ci.yml",
        REPO_ROOT / ".github" / "workflows" / "release.yml",
    ]
    for fp in targets:
        assert fp.is_file(), f"Missing WO-04 deliverable: {fp}"
        raw = fp.read_bytes()
        if fp.suffix == ".sh":
            assert b"\r\n" not in raw, f"CRLF detected in shell script: {fp.name}"
            assert raw.startswith(b"#!/usr/bin/env bash\n"), f"Missing bash shebang in {fp.name}"
        text = raw.decode("utf-8")
        assert not re.search(r"[a-z]:[/\\]users[/\\]", text, re.IGNORECASE), f"Hardcoded user path in {fp}"
        assert not re.search(r"[a-z]:[/\\]ai[/\\]", text, re.IGNORECASE), f"Hardcoded local AI drive path in {fp}"

    # Verify stack-config.example.json is valid JSON with proxy.pool schema & v4.0 strict_binding default
    example_cfg = json.loads((REPO_ROOT / "stack-config.example.json").read_text(encoding="utf-8"))
    assert isinstance(example_cfg["proxy"]["pool"], list)
    assert example_cfg["proxy"]["strict_binding"] is True
    assert "POST /v1/responses" in example_cfg["relay"]["allowed_routes"]
    assert "GET /v1beta/models" in example_cfg["relay"]["allowed_routes"]

    # Verify Dockerfile, docker-compose.yml, install scripts, and build-gateway.sh v4.0 requirements
    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "/_relay/health?deep=1" in dockerfile_text
    assert "/v1/models" in dockerfile_text
    assert "GATEWAY_ONLY" in dockerfile_text

    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "127.0.0.1:8084:8084" in compose_text
    assert "127.0.0.1:8083:8083" in compose_text
    assert "GATEWAY_ONLY" in compose_text
    assert "WEBQUOTA_PROXY_STRICT_BINDING" in compose_text

    install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'VERSION="v4.0.0"' in install_sh
    assert "--gateway-only" in install_sh
    assert "--admin-token" not in install_sh

    install_ps1 = (REPO_ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
    assert '$Version = "v4.0.0"' in install_ps1
    assert "[switch]$GatewayOnly" in install_ps1
    assert "--admin-token" not in install_ps1

    build_sh = (REPO_ROOT / "scripts" / "build-gateway.sh").read_text(encoding="utf-8")
    for expected_asset in (
        "gemini-web2api-go-windows-amd64.exe",
        "gemini-web2api-go-linux-amd64",
        "gemini-web2api-go-linux-arm64",
        "gemini-web2api-go-darwin-amd64",
        "gemini-web2api-go-darwin-arm64",
    ):
        assert expected_asset in build_sh


def test_docker_entrypoint_prepare_container_data(tmp_path: Path):
    ep_path = REPO_ROOT / "scripts" / "docker-entrypoint.py"
    spec = importlib.util.spec_from_file_location("docker_entrypoint_test", ep_path)
    assert spec and spec.loader
    ep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ep)

    app_dir = tmp_path / "app"
    (app_dir / "tools").mkdir(parents=True)
    for fname in ("bootstrap-stack.py", "runtime_config.py"):
        (app_dir / "tools" / fname).write_text((TOOLS_DIR / fname).read_text(encoding="utf-8"), encoding="utf-8")
    (app_dir / "config.example.json").write_text('{"host": "127.0.0.1"}\n', encoding="utf-8")
    (app_dir / "stack-config.example.json").write_text(
        (REPO_ROOT / "stack-config.example.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    pool_json = json.dumps([{"name": "host-clash", "url": "http://host.docker.internal:7897", "weight": 1, "enabled": True}])
    res = ep.prepare_container_data(
        app_dir=app_dir,
        data_dir=data_dir,
        gateway_host="127.0.0.1",
        gateway_port=8083,
        relay_host="0.0.0.0",
        relay_port=8084,
        proxy_url="",
        proxy_pool_json=pool_json,
    )
    assert res["api_key_path"].is_file()
    assert res["admin_token_path"].is_file()
    gw_cfg = json.loads(res["config_path"].read_text(encoding="utf-8"))
    assert gw_cfg["host"] == "127.0.0.1"
    st_cfg = json.loads(res["stack_config_path"].read_text(encoding="utf-8"))
    assert st_cfg["gateway"]["host"] == "127.0.0.1"
    assert st_cfg["relay"]["host"] == "0.0.0.0"
    assert st_cfg["watchdog"]["enabled"] is False
    assert st_cfg["lab"]["enabled"] is False
    assert st_cfg["proxy"]["url"] == "none"
    assert len(st_cfg["proxy"]["pool"]) == 1
    assert st_cfg["proxy"]["pool"][0]["name"] == "host-clash"


def _load_entrypoint():
    ep_path = REPO_ROOT / "scripts" / "docker-entrypoint.py"
    spec = importlib.util.spec_from_file_location("docker_entrypoint_v40_test", ep_path)
    assert spec and spec.loader
    ep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ep)
    return ep


def test_docker_entrypoint_no_cli_admin_token_and_env_injection(tmp_path: Path):
    ep = _load_entrypoint()
    cmd, env = ep.build_gateway_launch(
        gateway_bin=tmp_path / "gemini-web2api-go",
        gateway_port=8083,
        config_path=tmp_path / "config.json",
        db_path=tmp_path / "gemini.db",
        proxy_url="",
        admin_token="adm-secret-xyz",
        api_key="sk-wq-secret-key-0123456789abcdef",
        base_env={"PATH": "/usr/bin"},
    )
    assert "--admin-token" not in cmd
    assert "--api-key" not in cmd
    assert "adm-secret-xyz" not in cmd
    assert "sk-wq-secret-key-0123456789abcdef" not in cmd
    assert env["ADMIN_TOKEN"] == "adm-secret-xyz"
    assert env["API_KEY"] == "sk-wq-secret-key-0123456789abcdef"


def test_docker_entrypoint_relay_token_injection_and_override():
    ep = _load_entrypoint()
    api_key = "sk-wq-auto-relay-token-0123456789"

    # Non-loopback 0.0.0.0 auto-injects WEBQUOTA_RELAY_TOKEN from api-key.txt
    rl_env, source = ep.build_relay_env(relay_host="0.0.0.0", api_key=api_key, base_env={"PATH": "/usr/bin"})
    assert source == "auto_api_key"
    assert rl_env["WEBQUOTA_RELAY_TOKEN"] == api_key

    # RELAY_CLIENT_TOKEN overrides auto-injected token
    rl_custom, source_custom = ep.build_relay_env(
        relay_host="0.0.0.0",
        api_key=api_key,
        base_env={"RELAY_CLIENT_TOKEN": "custom-client-secret-999"},
    )
    assert source_custom == "custom_token"
    assert rl_custom["WEBQUOTA_RELAY_TOKEN"] == "custom-client-secret-999"

    # Loopback without explicit token keeps zero-key Lab compatibility
    rl_loop, source_loop = ep.build_relay_env(relay_host="127.0.0.1", api_key=api_key, base_env={})
    assert source_loop == "disabled_loopback"
    assert "WEBQUOTA_RELAY_TOKEN" not in rl_loop


def test_docker_entrypoint_gateway_only_bind_and_main_flow(tmp_path: Path, monkeypatch):
    ep = _load_entrypoint()

    assert ep.resolve_gateway_bind({}) == ("127.0.0.1", 8083, False)
    assert ep.resolve_gateway_bind({"GATEWAY_ONLY": "1"}) == ("0.0.0.0", 8083, True)
    assert ep.resolve_gateway_bind({"GATEWAY_ONLY": "true", "PORT": "18083"}) == ("0.0.0.0", 18083, True)
    assert ep.resolve_gateway_bind({"GATEWAY_ONLY": "1", "GATEWAY_HOST": "127.0.0.1", "GATEWAY_PORT": "9083"}) == (
        "127.0.0.1",
        9083,
        True,
    )

    app_dir = tmp_path / "app"
    (app_dir / "tools").mkdir(parents=True)
    for fname in ("bootstrap-stack.py", "runtime_config.py"):
        (app_dir / "tools" / fname).write_text((TOOLS_DIR / fname).read_text(encoding="utf-8"), encoding="utf-8")
    (app_dir / "config.example.json").write_text('{"host": "127.0.0.1"}\n', encoding="utf-8")
    (app_dir / "stack-config.example.json").write_text(
        (REPO_ROOT / "stack-config.example.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    gw_bin = app_dir / "gemini-web2api-go"
    gw_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    data_dir = tmp_path / "data"
    spawned: list[dict[str, object]] = []
    synced_cmds: list[list[str]] = []

    class FakeProc:
        def __init__(self, cmd, env):
            self.pid = 4242
            self._terminated = False
            spawned.append({"cmd": list(cmd), "env": dict(env)})

        def poll(self):
            return 0 if self._terminated else None

        def terminate(self):
            self._terminated = True

        def kill(self):
            self._terminated = True

        def wait(self, timeout=None):
            return 0

    real_run = ep.subprocess.run

    def fake_run(cmd, **kwargs):
        if len(cmd) >= 3 and "bootstrap-stack.py" in str(cmd[1]):
            if cmd[2] == "init-files":
                bs_mod = _load_bootstrap()
                bs_mod.init_files(Path(cmd[4]))
                return ep.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[2] == "sync-gateway":
                synced_cmds.append(list(cmd))
                return ep.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    def trigger_stop(_sec):
        import signal
        handler = signal.getsignal(signal.SIGINT)
        if callable(handler):
            handler(signal.SIGINT, None)

    monkeypatch.setenv("WEBQUOTA_APP_DIR", str(app_dir))
    monkeypatch.setenv("WEBQUOTA_DATA_DIR", str(data_dir))
    monkeypatch.setenv("GATEWAY_ONLY", "1")
    monkeypatch.delenv("GATEWAY_HOST", raising=False)
    monkeypatch.setattr(ep.subprocess, "Popen", lambda cmd, cwd=None, env=None: FakeProc(cmd, env))
    monkeypatch.setattr(ep.subprocess, "run", fake_run)
    monkeypatch.setattr(ep, "_wait_http_or_exit", lambda *args, **kwargs: None)
    monkeypatch.setattr(ep.time, "sleep", trigger_stop)

    rc = ep.main()
    assert rc == 0
    # Only 8083 Go gateway spawned; zero local-relay.py process
    assert len(spawned) == 1
    gw_cmd = spawned[0]["cmd"]
    gw_env = spawned[0]["env"]
    assert str(gw_bin) in gw_cmd[0]
    assert "--admin-token" not in gw_cmd
    assert gw_env["ADMIN_TOKEN"] == (data_dir / "admin-token.txt").read_text(encoding="utf-8").strip()
    assert gw_env["API_KEY"] == (data_dir / "api-key.txt").read_text(encoding="utf-8").strip()
    gw_cfg = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert gw_cfg["host"] == "0.0.0.0"
    assert len(synced_cmds) == 1
    assert "--apply-gateway-tuning" in synced_cmds[0]


def test_docker_entrypoint_dual_process_main_flow_and_healthcheck_cmd(tmp_path: Path, monkeypatch):
    ep = _load_entrypoint()

    app_dir = tmp_path / "app"
    (app_dir / "tools").mkdir(parents=True)
    for fname in ("bootstrap-stack.py", "runtime_config.py"):
        (app_dir / "tools" / fname).write_text((TOOLS_DIR / fname).read_text(encoding="utf-8"), encoding="utf-8")
    (app_dir / "config.example.json").write_text('{"host": "127.0.0.1"}\n', encoding="utf-8")
    (app_dir / "stack-config.example.json").write_text(
        (REPO_ROOT / "stack-config.example.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    gw_bin = app_dir / "gemini-web2api-go"
    gw_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    data_dir = tmp_path / "data"
    spawned: list[dict[str, object]] = []
    waited_urls: list[str] = []

    class FakeProc:
        def __init__(self, cmd, env):
            self.pid = 5150 + len(spawned)
            self._terminated = False
            spawned.append({"cmd": list(cmd), "env": dict(env)})

        def poll(self):
            return 0 if self._terminated else None

        def terminate(self):
            self._terminated = True

        def kill(self):
            self._terminated = True

        def wait(self, timeout=None):
            return 0

    real_run = ep.subprocess.run

    def fake_run(cmd, **kwargs):
        if len(cmd) >= 3 and "bootstrap-stack.py" in str(cmd[1]):
            if cmd[2] == "init-files":
                bs_mod = _load_bootstrap()
                bs_mod.init_files(Path(cmd[4]))
                return ep.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[2] == "sync-gateway":
                return ep.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    def trigger_stop(_sec):
        import signal
        handler = signal.getsignal(signal.SIGINT)
        if callable(handler):
            handler(signal.SIGINT, None)

    monkeypatch.setenv("WEBQUOTA_APP_DIR", str(app_dir))
    monkeypatch.setenv("WEBQUOTA_DATA_DIR", str(data_dir))
    monkeypatch.setenv("GATEWAY_ONLY", "0")
    monkeypatch.setenv("RELAY_HOST", "0.0.0.0")
    monkeypatch.delenv("GATEWAY_HOST", raising=False)
    monkeypatch.delenv("RELAY_CLIENT_TOKEN", raising=False)
    monkeypatch.delenv("WEBQUOTA_RELAY_TOKEN", raising=False)
    monkeypatch.setattr(ep.subprocess, "Popen", lambda cmd, cwd=None, env=None: FakeProc(cmd, env))
    monkeypatch.setattr(ep.subprocess, "run", fake_run)
    monkeypatch.setattr(ep, "_wait_http_or_exit", lambda proc, url, name, **kw: waited_urls.append(url))
    monkeypatch.setattr(ep.time, "sleep", trigger_stop)

    rc = ep.main()
    assert rc == 0
    assert len(spawned) == 2
    gw_cmd, gw_env = spawned[0]["cmd"], spawned[0]["env"]
    rl_cmd, rl_env = spawned[1]["cmd"], spawned[1]["env"]
    assert "--admin-token" not in gw_cmd
    expected_api_key = (data_dir / "api-key.txt").read_text(encoding="utf-8").strip()
    assert gw_env["ADMIN_TOKEN"] == (data_dir / "admin-token.txt").read_text(encoding="utf-8").strip()
    assert gw_env["API_KEY"] == expected_api_key
    assert "local-relay.py" in rl_cmd[1]
    assert rl_env["WEBQUOTA_RELAY_TOKEN"] == expected_api_key
    assert any(u.endswith("/_relay/health?deep=1") for u in waited_urls)


def test_dockerfile_healthcheck_cmd(tmp_path: Path):
    import os
    import subprocess
    import sys

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    expected_api_key = "sk-wq-healthcheck-test-0123456789"
    (data_dir / "api-key.txt").write_text(expected_api_key + "\n", encoding="utf-8")

    # Validate Dockerfile HEALTHCHECK python3 -c expression executes cleanly against a mock HTTP server
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    m = re.search(r'CMD \["python3",\s*"-c",\s*"(.*)"\]', dockerfile)
    assert m, "Dockerfile HEALTHCHECK python3 -c command not found"
    hc_code = m.group(1).encode("utf-8").decode("unicode_escape")

    seen_reqs: list[tuple[str, str | None]] = []

    class MockHealth(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_reqs.append((self.path, self.headers.get("Authorization")))
            if self.path == "/_relay/health?deep=1":
                raw = json.dumps({"ok": True, "gateway_ok": True}).encode("utf-8")
                self.send_response(200)
            elif self.path == "/v1/models":
                if self.headers.get("Authorization") != f"Bearer {expected_api_key}":
                    self.send_response(401)
                    self.end_headers()
                    return
                raw = json.dumps({"data": []}).encode("utf-8")
                self.send_response(200)
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHealth)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = str(srv.server_address[1])
        base_env = os.environ.copy()
        base_env["WEBQUOTA_DATA_DIR"] = str(data_dir)
        base_env.pop("API_KEY", None)

        env_dual = dict(base_env, GATEWAY_ONLY="0", RELAY_PORT=port)
        p_dual = subprocess.run([sys.executable, "-c", hc_code], env=env_dual, check=False)
        assert p_dual.returncode == 0

        env_gw = dict(base_env, GATEWAY_ONLY="1", GATEWAY_PORT=port)
        p_gw = subprocess.run([sys.executable, "-c", hc_code], env=env_gw, check=False)
        assert p_gw.returncode == 0

        assert ("/_relay/health?deep=1", None) in seen_reqs
        assert ("/v1/models", f"Bearer {expected_api_key}") in seen_reqs
    finally:
        srv.shutdown()
        srv.server_close()
