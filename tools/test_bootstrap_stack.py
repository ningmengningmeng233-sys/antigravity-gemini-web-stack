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
        assert state["config"]["custom_preserved"] == "keep-me"
        assert all(h == "Bearer admin-tok-test" for h in state["auth_headers"])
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

    # Verify stack-config.example.json is valid JSON with proxy.pool schema
    example_cfg = json.loads((REPO_ROOT / "stack-config.example.json").read_text(encoding="utf-8"))
    assert isinstance(example_cfg["proxy"]["pool"], list)
    assert "POST /v1/responses" in example_cfg["relay"]["allowed_routes"]
    assert "GET /v1beta/models" in example_cfg["relay"]["allowed_routes"]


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
