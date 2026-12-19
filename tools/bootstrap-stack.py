"""Idempotent new-machine bootstrapper for the Antigravity Gemini Web Stack.

Pure Python 3.10+ stdlib (zero third-party dependencies).
Subcommands:
  - init-files    : Create missing config.json, stack-config.json, api-key.txt, admin-token.txt.
  - sync-gateway  : Align api-key.txt with 8083, apply v4.0 tuning, and sync/rebalance proxy.pool.
  - configure-lab : Safely register models, MCP, and web-quota-monitor in Antigravity Lab (Win/macOS/Linux).

Never overwrites existing user credentials or prints secret values.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Mapping


def _load_runtime_config():
    mod_name = "runtime_config"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    cfg_path = Path(__file__).resolve().parent / "runtime_config.py"
    spec = importlib.util.spec_from_file_location(mod_name, cfg_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load runtime_config.py from {cfg_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_RC = _load_runtime_config()
_LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))

RECOMMENDED_GATEWAY_TUNING: dict[str, Any] = {
    "multi_turn": False,
    "strict_model": True,
    "strict_model_cooldown_min": 120,
    "auto_delete_conversation": True,
    "web_channel": True,
    "image_upscale": True,
    "per_ip_concurrent": 16,
    "per_ip_rpm": 60,
    "per_ip_rph": 1200,
    "proxy_cooldown_min": 1,
    "request_timeout_sec": 360,
    "stream_idle_timeout_sec": 180,
    "max_prompt_bytes": 128000,
    "gemini_bl_auto": True,
    "fallback_direct": False,
    "fallback_anon": False,
    "anon_first": False,
    "strict_proxy_binding": True,
    "ext_sync_lease_min": 25,
    "retry_attempts": 3,
    "retry_delay_sec": 2,
    "retry_on_timeout": True,
}

DEFAULT_LAB_MODELS: tuple[str, ...] = (
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-carbon",
)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> tuple[int, dict[str, Any]]:
    req_headers = dict(headers or {})
    raw: bytes | None = None
    if body is not None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=raw, headers=req_headers, method=method)
    with _LOOPBACK.open(req, timeout=timeout) as resp:
        payload = resp.read().decode("utf-8", errors="replace")
        return int(getattr(resp, "status", 200)), (json.loads(payload) if payload.strip() else {})


def _parse_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    low = str(value).strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def _normalize_proxy_pool(raw_pool: Any) -> list[dict[str, Any]]:
    if raw_pool is None:
        return []
    if not isinstance(raw_pool, list):
        raise ValueError("proxy.pool must be a JSON list")

    normalized: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(raw_pool, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"proxy.pool[{idx - 1}] must be an object")
        raw_url = str(item.get("url") or "").strip()
        if not raw_url:
            raise ValueError(f"proxy.pool[{idx - 1}] is missing a non-empty 'url'")
        url = raw_url if "://" in raw_url else f"http://{raw_url}"
        parsed = urllib.parse.urlparse(url)
        raw_name = str(item.get("name") or "").strip()
        if not raw_name:
            host = parsed.hostname or "proxy"
            port = parsed.port or idx
            raw_name = f"{host}:{port}"
        if raw_name in seen_names:
            raise ValueError(f"Duplicate proxy name in pool: {raw_name!r}")
        seen_names.add(raw_name)

        try:
            weight = int(item.get("weight") if item.get("weight") is not None else 1)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid weight for proxy {raw_name!r}") from exc
        if weight < 1:
            weight = 1

        enabled = _parse_bool(item.get("enabled"), True)
        normalized.append(
            {
                "name": raw_name,
                "url": url,
                "weight": weight,
                "enabled": enabled,
            }
        )
    return normalized


def resolve_proxy_pool(
    root: Path,
    *,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Resolve multi-proxy pool from WEBQUOTA_PROXY_POOL_JSON (priority) or stack-config.json proxy.pool."""
    env_map = os.environ if environ is None else environ
    env_raw = str(env_map.get("WEBQUOTA_PROXY_POOL_JSON") or env_map.get("PROXY_POOL_JSON") or "").strip()
    if env_raw:
        try:
            parsed = json.loads(env_raw)
        except ValueError as exc:
            raise ValueError(f"Invalid WEBQUOTA_PROXY_POOL_JSON: {exc}") from exc
        return _normalize_proxy_pool(parsed)

    cfg_file = Path(config_path) if config_path else (Path(root).resolve() / "stack-config.json")
    if cfg_file.is_file():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(loaded, dict):
            px_raw = loaded.get("proxy")
            if isinstance(px_raw, dict) and "pool" in px_raw:
                return _normalize_proxy_pool(px_raw.get("pool"))
    return []


def sync_proxy_pool(
    gateway_base_url: str,
    headers: dict[str, str],
    pool_entries: list[dict[str, Any]],
    *,
    rebalance: bool = False,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Idempotently sync proxy.pool entries into 8083 /admin/api/proxies and optionally rebalance."""
    base = gateway_base_url.rstrip("/")
    created: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []

    if pool_entries:
        g_status, list_resp = _http_json(f"{base}/admin/api/proxies", method="GET", headers=headers, timeout=timeout)
        if g_status != 200:
            raise RuntimeError(f"GET /admin/api/proxies returned HTTP {g_status}")
        raw_items = list_resp.get("items") or list_resp.get("proxies") or []
        by_name: dict[str, dict[str, Any]] = {}
        for row in raw_items:
            if isinstance(row, dict):
                rname = str(row.get("name") or "").strip()
                if rname and rname not in by_name:
                    by_name[rname] = row

        for entry in pool_entries:
            name = entry["name"]
            url = entry["url"]
            weight = int(entry["weight"])
            enabled = bool(entry["enabled"])
            existing = by_name.get(name)

            if existing is None:
                c_status, c_resp = _http_json(
                    f"{base}/admin/api/proxies",
                    method="POST",
                    headers=headers,
                    body={"name": name, "url": url, "weight": weight},
                    timeout=timeout,
                )
                if c_status != 200:
                    raise RuntimeError(f"POST /admin/api/proxies returned HTTP {c_status}")
                new_id = c_resp.get("id")
                if not enabled and new_id is not None:
                    p_status, _ = _http_json(
                        f"{base}/admin/api/proxies/{new_id}",
                        method="PATCH",
                        headers=headers,
                        body={"enabled": False},
                        timeout=timeout,
                    )
                    if p_status != 200:
                        raise RuntimeError(f"PATCH /admin/api/proxies/{new_id} returned HTTP {p_status}")
                created.append(name)
            else:
                pid = existing.get("id")
                cur_url = str(existing.get("url") or "").strip()
                cur_weight = int(existing.get("weight") or 1)
                cur_enabled = bool(existing.get("enabled", True))
                if cur_url == url and cur_weight == weight and cur_enabled == enabled:
                    unchanged.append(name)
                else:
                    p_status, _ = _http_json(
                        f"{base}/admin/api/proxies/{pid}",
                        method="PATCH",
                        headers=headers,
                        body={"name": name, "url": url, "weight": weight, "enabled": enabled},
                        timeout=timeout,
                    )
                    if p_status != 200:
                        raise RuntimeError(f"PATCH /admin/api/proxies/{pid} returned HTTP {p_status}")
                    updated.append(name)

    rebalance_result: dict[str, Any] | None = None
    if rebalance:
        rb_status, rb_resp = _http_json(
            f"{base}/admin/api/proxies/rebalance",
            method="POST",
            headers=headers,
            body={},
            timeout=timeout,
        )
        if rb_status != 200:
            raise RuntimeError(f"POST /admin/api/proxies/rebalance returned HTTP {rb_status}")
        rebalance_result = rb_resp

    return {
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "rebalanced": bool(rebalance),
        "rebalance_result": rebalance_result,
    }


def resolve_lab_appdata_dir(
    root: Path,
    *,
    lab_appdata_dir: Path | None = None,
    config_path: Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve Antigravity Lab data directory across Windows, macOS, and Linux."""
    if lab_appdata_dir is not None:
        return Path(lab_appdata_dir).resolve()

    env_map = os.environ if environ is None else environ
    plat = (platform or sys.platform).lower()
    home_dir = Path(home) if home is not None else Path.home()

    env_spec = str(env_map.get("WEBQUOTA_LAB_APPDATA") or "").strip()
    if env_spec and env_spec.lower() != "auto":
        return _RC.expand_path(env_spec, root)

    cfg_file = Path(config_path) if config_path else (Path(root).resolve() / "stack-config.json")
    if cfg_file.is_file():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("lab"), dict):
                cfg_spec = str(loaded["lab"].get("appdata_dir") or "").strip()
                if cfg_spec and cfg_spec.lower() != "auto":
                    return _RC.expand_path(cfg_spec, root)
        except (OSError, ValueError):
            pass

    if plat.startswith("win"):
        appdata = str(env_map.get("APPDATA") or "").strip()
        if appdata:
            return (Path(appdata) / "AGY Lab").resolve()
        return (home_dir / "AppData" / "Roaming" / "AGY Lab").resolve()
    if plat == "darwin":
        return (home_dir / "Library" / "Application Support" / "AGY Lab").resolve()

    xdg_cfg = str(env_map.get("XDG_CONFIG_HOME") or "").strip()
    if xdg_cfg:
        return (Path(xdg_cfg) / "AGY Lab").resolve()
    return (home_dir / ".config" / "AGY Lab").resolve()


def init_files(root: Path) -> dict[str, Any]:
    """Create missing local config files from templates and bootstrap local secrets."""
    root = Path(root).resolve()
    created: list[str] = []
    kept: list[str] = []

    for example_name, target_name in (
        ("config.example.json", "config.json"),
        ("stack-config.example.json", "stack-config.json"),
    ):
        src = root / example_name
        dst = root / target_name
        if dst.is_file():
            kept.append(target_name)
        elif src.is_file():
            shutil.copy2(src, dst)
            created.append(target_name)
        elif target_name == "config.json":
            _atomic_write_json(dst, {"host": "127.0.0.1"})
            created.append(target_name)

    sec = _RC.ensure_secrets(root)
    return {
        "ok": bool(sec.get("ok", True)),
        "root": str(root),
        "created_configs": created,
        "kept_configs": kept,
        "secrets": sec,
    }


def sync_gateway(
    root: Path,
    *,
    gateway_base_url: str | None = None,
    apply_tuning: bool = False,
    rebalance_proxies: bool = False,
    proxy_pool: list[dict[str, Any]] | None = None,
    timeout: float = 8.0,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Align api-key.txt with 8083, optionally apply tuning, and sync/rebalance proxy pool."""
    root = Path(root).resolve()
    cfg = _RC.load_stack_config(root=root, probe_proxy=False)
    base = (gateway_base_url or cfg.gateway.base_url).rstrip("/")

    token_file = root / "admin-token.txt"
    token = token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else ""
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    api_key_file = root / "api-key.txt"
    local_key = api_key_file.read_text(encoding="utf-8").strip() if api_key_file.is_file() else ""

    # 1. Sync API key between api-key.txt and 8083's /admin/api/apikey
    status, key_info = _http_json(f"{base}/admin/api/apikey", method="GET", headers=headers, timeout=timeout)
    if status != 200:
        raise RuntimeError(f"GET /admin/api/apikey returned HTTP {status}")

    gw_key = str(key_info.get("key") or "").strip()
    locked = bool(key_info.get("locked", False))
    key_action = "unchanged"

    if local_key and len(local_key) >= 20 and local_key != gw_key and not locked:
        p_status, _ = _http_json(
            f"{base}/admin/api/apikey",
            method="PATCH",
            headers=headers,
            body={"key": local_key},
            timeout=timeout,
        )
        if p_status != 200:
            raise RuntimeError(f"PATCH /admin/api/apikey returned HTTP {p_status}")
        key_action = "synced_local_to_gateway"
    elif gw_key and local_key != gw_key:
        _atomic_write_text(api_key_file, gw_key + "\n")
        key_action = "synced_gateway_to_local"

    # 2. Optionally apply recommended gateway tuning (GET -> merge -> PUT)
    tuning_applied = False
    changed_keys: list[str] = []
    if apply_tuning:
        c_status, cfg_resp = _http_json(f"{base}/admin/api/config", method="GET", headers=headers, timeout=timeout)
        if c_status != 200:
            raise RuntimeError(f"GET /admin/api/config returned HTTP {c_status}")
        current = cfg_resp.get("config", cfg_resp)
        if not isinstance(current, dict):
            raise RuntimeError("Unexpected /admin/api/config payload shape")
        tuning_overrides = dict(RECOMMENDED_GATEWAY_TUNING)
        env_map = os.environ if environ is None else environ
        raw_strict = str(env_map.get("WEBQUOTA_PROXY_STRICT_BINDING") or "").strip()
        if raw_strict:
            tuning_overrides["strict_proxy_binding"] = _parse_bool(raw_strict, True)
        merged = dict(current)
        for k, v in tuning_overrides.items():
            if merged.get(k) != v:
                merged[k] = v
                changed_keys.append(k)
        if changed_keys:
            u_status, _ = _http_json(
                f"{base}/admin/api/config",
                method="PUT",
                headers=headers,
                body=merged,
                timeout=timeout,
            )
            if u_status != 200:
                raise RuntimeError(f"PUT /admin/api/config returned HTTP {u_status}")
        tuning_applied = True

    # 3. Idempotently sync proxy.pool / WEBQUOTA_PROXY_POOL_JSON and optionally rebalance
    resolved_pool = (
        _normalize_proxy_pool(proxy_pool)
        if proxy_pool is not None
        else resolve_proxy_pool(root, config_path=cfg.config_path, environ=environ)
    )
    proxy_sync_res: dict[str, Any] | None = None
    if resolved_pool or rebalance_proxies:
        proxy_sync_res = sync_proxy_pool(
            base,
            headers,
            resolved_pool,
            rebalance=rebalance_proxies,
            timeout=timeout,
        )

    result: dict[str, Any] = {
        "ok": True,
        "gateway_base_url": base,
        "api_key_action": key_action,
        "api_key_locked": locked,
        "tuning_applied": tuning_applied,
        "tuning_changed_keys": sorted(changed_keys),
    }
    if proxy_sync_res is not None:
        result["proxy_pool"] = proxy_sync_res
    return result


def configure_lab(
    root: Path,
    *,
    lab_appdata_dir: Path | None = None,
    relay_base_url: str | None = None,
    context_length: int | None = None,
    models: tuple[str, ...] = DEFAULT_LAB_MODELS,
) -> dict[str, Any]:
    """Safely configure Antigravity Lab models, MCP server, and web-quota-monitor plugin."""
    root = Path(root).resolve()
    cfg = _RC.load_stack_config(root=root, probe_proxy=False)
    lab_dir = resolve_lab_appdata_dir(
        root,
        lab_appdata_dir=lab_appdata_dir,
        config_path=cfg.config_path,
    )
    if not lab_dir or not lab_dir.is_dir():
        return {
            "ok": True,
            "skipped": True,
            "reason": "Antigravity Lab directory not found (headless/other client mode)",
            "lab_dir": str(lab_dir) if lab_dir else "",
        }

    r_base = (relay_base_url or cfg.relay.base_url).rstrip("/")
    openai_url = f"{r_base}/v1"
    mcp_url = f"{r_base}/mcp"
    ctx_tokens = int(context_length or cfg.relay.context_length)

    # 1. Merge model-connections.json (preserve existing non-matching connections)
    mc_path = lab_dir / "model-connections.json"
    existing_mc: list[dict[str, Any]] = []
    if mc_path.is_file():
        shutil.copy2(mc_path, mc_path.with_name(mc_path.name + ".bak-bootstrap"))
        loaded = json.loads(mc_path.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            existing_mc = loaded

    added_models: list[str] = []
    updated_models: list[str] = []
    for model_id in models:
        found = next(
            (
                row
                for row in existing_mc
                if isinstance(row, dict)
                and row.get("model") == model_id
                and str(row.get("baseUrl") or "").rstrip("/") == openai_url
            ),
            None,
        )
        if found is None:
            existing_mc.append(
                {
                    "id": str(uuid.uuid4()),
                    "baseUrl": openai_url,
                    "model": model_id,
                    "contextTokens": ctx_tokens,
                    "supportsImages": True,
                    "providerContextTokens": ctx_tokens,
                }
            )
            added_models.append(model_id)
        else:
            changed = False
            for k, v in (
                ("contextTokens", ctx_tokens),
                ("supportsImages", True),
                ("providerContextTokens", ctx_tokens),
            ):
                if found.get(k) != v:
                    found[k] = v
                    changed = True
            if changed:
                updated_models.append(model_id)
    _atomic_write_json(mc_path, existing_mc)

    # 2. Merge gemini/config/mcp_config.json
    mcp_path = lab_dir / "gemini" / "config" / "mcp_config.json"
    mcp_data: dict[str, Any] = {}
    if mcp_path.is_file():
        shutil.copy2(mcp_path, mcp_path.with_name(mcp_path.name + ".bak-bootstrap"))
        loaded = json.loads(mcp_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            mcp_data = loaded
    servers = mcp_data.setdefault("mcpServers", {})
    if isinstance(servers, dict):
        servers["gemini-web-media"] = {"url": mcp_url}
    _atomic_write_json(mcp_path, mcp_data)

    # 3. Install plugins/web-quota-monitor with actual local WEBQUOTA_ROOT
    plugin_installed = False
    plugin_src = root / "plugins" / "web-quota-monitor"
    plugin_dst = lab_dir / "gemini" / "config" / "plugins" / "web-quota-monitor"
    if plugin_src.is_dir():
        if plugin_dst.exists():
            shutil.rmtree(plugin_dst)
        shutil.copytree(plugin_src, plugin_dst)
        sidecar_cfg = plugin_dst / "sidecars" / "monitor" / "sidecar.json"
        if sidecar_cfg.is_file():
            sc = json.loads(sidecar_cfg.read_text(encoding="utf-8"))
            env_map = sc.setdefault("env", {})
            if isinstance(env_map, dict):
                env_map["WEBQUOTA_ROOT"] = str(root)
            _atomic_write_json(sidecar_cfg, sc)

        # Enable plugin in gemini/config/config.json
        lab_cfg_path = lab_dir / "gemini" / "config" / "config.json"
        lab_cfg: dict[str, Any] = {}
        if lab_cfg_path.is_file():
            shutil.copy2(lab_cfg_path, lab_cfg_path.with_name(lab_cfg_path.name + ".bak-bootstrap"))
            loaded = json.loads(lab_cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                lab_cfg = loaded
        plugins_map = lab_cfg.setdefault("plugins", {})
        if isinstance(plugins_map, dict):
            plugins_map["web-quota-monitor"] = {"enabled": True}
        _atomic_write_json(lab_cfg_path, lab_cfg)
        plugin_installed = True

    return {
        "ok": True,
        "skipped": False,
        "lab_dir": str(lab_dir),
        "added_models": added_models,
        "updated_models": updated_models,
        "mcp_registered": "gemini-web-media",
        "plugin_installed": plugin_installed,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bootstrap Antigravity Gemini Web Stack on a new machine")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-files", help="Create missing config templates and random secrets")
    p_init.add_argument("--root", default=None, help="Stack root directory")
    p_init.add_argument("--json", action="store_true", dest="as_json")

    p_sync = sub.add_parser(
        "sync-gateway",
        aliases=["sync"],
        help="Align api-key.txt with 8083, optionally apply tuning, and sync proxy pool",
    )
    p_sync.add_argument("--root", default=None, help="Stack root directory")
    p_sync.add_argument("--gateway-url", default=None, help="Override gateway base URL")
    p_sync.add_argument("--apply-gateway-tuning", action="store_true", help="Apply recommended gateway settings")
    p_sync.add_argument(
        "--rebalance-proxies",
        action="store_true",
        help="Call /admin/api/proxies/rebalance after syncing proxy pool",
    )
    p_sync.add_argument("--json", action="store_true", dest="as_json")

    p_lab = sub.add_parser("configure-lab", help="Register models, MCP, and web-quota-monitor in Antigravity Lab")
    p_lab.add_argument("--root", default=None, help="Stack root directory")
    p_lab.add_argument("--lab-dir", default=None, help="Override Antigravity Lab AppData directory")
    p_lab.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    root = Path(ns.root).resolve() if getattr(ns, "root", None) else _RC.default_root()

    if ns.command == "init-files":
        res = init_files(root)
    elif ns.command in ("sync-gateway", "sync"):
        res = sync_gateway(
            root,
            gateway_base_url=ns.gateway_url,
            apply_tuning=ns.apply_gateway_tuning,
            rebalance_proxies=ns.rebalance_proxies,
        )
    elif ns.command == "configure-lab":
        res = configure_lab(
            root,
            lab_appdata_dir=Path(ns.lab_dir) if ns.lab_dir else None,
        )
    else:
        return 2

    print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
