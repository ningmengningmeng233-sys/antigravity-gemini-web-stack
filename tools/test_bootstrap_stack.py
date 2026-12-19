"""Unit tests for tools/bootstrap-stack.py (offline, zero production touch)."""
from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent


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
