#!/usr/bin/env python3
"""Production Docker entrypoint for Antigravity x Gemini Web Stack.

Manages:
  1. Idempotent /data initialization (api-key.txt, admin-token.txt, config.json, stack-config.json)
  2. Starting the 8083 Go gateway (bound to 127.0.0.1 inside container by default)
  3. Waiting for 8083 readiness and running bootstrap-stack.py sync-gateway
     (API key alignment, v3.2 tuning, and optional multi-proxy pool sync/rebalance)
  4. Starting the 8084 Python relay (listening on RELAY_HOST=0.0.0.0 for Docker port mapping)
  5. Supervising both processes and gracefully shutting down on SIGTERM / SIGINT
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _http_ready(url: str, timeout: float = 1.5) -> bool:
    try:
        with _LOOPBACK.open(url, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 500
    except urllib.error.HTTPError as err:
        return 200 <= err.code < 500
    except OSError:
        return False


def _wait_http_or_exit(proc: subprocess.Popen, url: str, name: str, timeout_sec: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            raise RuntimeError(f"{name} exited prematurely during startup with code {rc}")
        if _http_ready(url, timeout=1.5):
            return
        time.sleep(0.25)
    raise RuntimeError(f"{name} did not become ready at {url} within {timeout_sec:.0f}s")


def _terminate_proc(proc: subprocess.Popen | None, name: str, grace_sec: float = 8.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    print(f"[entrypoint] Stopping {name} (pid={proc.pid})...", flush=True)
    try:
        proc.terminate()
    except OSError:
        return
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.15)
    print(f"[entrypoint] Force killing {name} (pid={proc.pid})...", flush=True)
    try:
        proc.kill()
        proc.wait(timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        pass


def prepare_container_data(
    *,
    app_dir: Path,
    data_dir: Path,
    gateway_host: str,
    gateway_port: int,
    relay_host: str,
    relay_port: int,
    proxy_url: str,
    proxy_pool_json: str,
) -> dict[str, Any]:
    """Initialize /data configs and secrets without overwriting existing credentials."""
    data_dir.mkdir(parents=True, exist_ok=True)
    if not os.access(data_dir, os.W_OK):
        raise PermissionError(
            f"Data directory {data_dir} is not writable by uid={os.getuid()} gid={os.getgid()}. "
            f"If using a bind mount (e.g. ./data:/data), ensure host directory ownership allows uid {os.getuid()}."
        )

    # 1. Seed config.json & ensure gateway host matches GATEWAY_HOST
    gw_cfg_path = data_dir / "config.json"
    if not gw_cfg_path.is_file():
        tpl_cfg = app_dir / "config.example.json"
        if tpl_cfg.is_file():
            shutil.copy2(tpl_cfg, gw_cfg_path)
        else:
            _atomic_write_json(gw_cfg_path, {"host": gateway_host})

    try:
        gw_cfg = json.loads(gw_cfg_path.read_text(encoding="utf-8"))
        if not isinstance(gw_cfg, dict):
            gw_cfg = {}
    except (OSError, ValueError):
        gw_cfg = {}
    if gw_cfg.get("host") != gateway_host:
        gw_cfg["host"] = gateway_host
        _atomic_write_json(gw_cfg_path, gw_cfg)

    # 2. Seed stack-config.json if missing and align container paths
    stack_cfg_path = data_dir / "stack-config.json"
    created_stack_cfg = not stack_cfg_path.is_file()
    if created_stack_cfg:
        tpl_stack = app_dir / "stack-config.example.json"
        if tpl_stack.is_file():
            stack_cfg = json.loads(tpl_stack.read_text(encoding="utf-8"))
        else:
            stack_cfg = {}
    else:
        stack_cfg = json.loads(stack_cfg_path.read_text(encoding="utf-8"))
        if not isinstance(stack_cfg, dict):
            stack_cfg = {}

    gw_section = stack_cfg.setdefault("gateway", {})
    if isinstance(gw_section, dict):
        gw_section["host"] = "127.0.0.1"  # internal relay->gateway upstream address
        gw_section["port"] = gateway_port
        gw_section["exe"] = str(app_dir / "gemini-web2api-go")
        gw_section["db_path"] = str(data_dir / "gemini.db")
        gw_section["config_file"] = str(gw_cfg_path)

    rl_section = stack_cfg.setdefault("relay", {})
    if isinstance(rl_section, dict):
        rl_section["host"] = relay_host
        rl_section["port"] = relay_port
        rl_section["observability_log_path"] = str(data_dir / "relay-observe.jsonl")

    px_section = stack_cfg.setdefault("proxy", {})
    if isinstance(px_section, dict):
        if proxy_url:
            px_section["url"] = proxy_url
        elif created_stack_cfg:
            # Inside container, 127.0.0.1:7897 does not exist unless explicitly provided via PROXY_URL / host network.
            px_section["url"] = "none"
        if proxy_pool_json:
            parsed_pool = json.loads(proxy_pool_json)
            if not isinstance(parsed_pool, list):
                raise ValueError("PROXY_POOL_JSON must be a JSON array")
            px_section["pool"] = parsed_pool

    wd_section = stack_cfg.setdefault("watchdog", {})
    if isinstance(wd_section, dict):
        wd_section["enabled"] = False
        wd_section["maintenance_lock_path"] = str(data_dir / "maintenance.lock")

    lab_section = stack_cfg.setdefault("lab", {})
    if isinstance(lab_section, dict):
        lab_section["enabled"] = False

    _atomic_write_json(stack_cfg_path, stack_cfg)

    # 3. Bootstrap missing secrets via bootstrap-stack.py init-files
    bootstrap_py = app_dir / "tools" / "bootstrap-stack.py"
    init_proc = subprocess.run(
        [sys.executable, str(bootstrap_py), "init-files", "--root", str(data_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if init_proc.returncode != 0:
        raise RuntimeError(f"bootstrap-stack init-files failed: {init_proc.stderr or init_proc.stdout}")

    return {
        "config_path": gw_cfg_path,
        "stack_config_path": stack_cfg_path,
        "db_path": data_dir / "gemini.db",
        "admin_token_path": data_dir / "admin-token.txt",
        "api_key_path": data_dir / "api-key.txt",
    }


def main() -> int:
    app_dir = Path(os.environ.get("WEBQUOTA_APP_DIR", "/app")).resolve()
    data_dir = Path(os.environ.get("WEBQUOTA_DATA_DIR") or os.environ.get("WEBQUOTA_ROOT") or "/data").resolve()

    gateway_host = (os.environ.get("GATEWAY_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    gateway_port = int(os.environ.get("GATEWAY_PORT") or "8083")
    relay_host = (os.environ.get("RELAY_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    relay_port = int(os.environ.get("RELAY_PORT") or "8084")
    proxy_url = (os.environ.get("PROXY_URL") or os.environ.get("WEBQUOTA_PROXY_URL") or "").strip()
    proxy_pool_json = (os.environ.get("PROXY_POOL_JSON") or os.environ.get("WEBQUOTA_PROXY_POOL_JSON") or "").strip()
    rebalance_proxies = _parse_bool(os.environ.get("REBALANCE_PROXIES"), False)
    apply_tuning = _parse_bool(os.environ.get("APPLY_GATEWAY_TUNING"), True)

    paths = prepare_container_data(
        app_dir=app_dir,
        data_dir=data_dir,
        gateway_host=gateway_host,
        gateway_port=gateway_port,
        relay_host=relay_host,
        relay_port=relay_port,
        proxy_url=proxy_url,
        proxy_pool_json=proxy_pool_json,
    )

    child_env = os.environ.copy()
    child_env["WEBQUOTA_ROOT"] = str(data_dir)
    child_env["WEBQUOTA_CONFIG"] = str(paths["stack_config_path"])
    child_env["WEBQUOTA_GATEWAY_HOST"] = "127.0.0.1"
    child_env["WEBQUOTA_GATEWAY_PORT"] = str(gateway_port)
    child_env["WEBQUOTA_RELAY_HOST"] = relay_host
    child_env["WEBQUOTA_RELAY_PORT"] = str(relay_port)
    if proxy_pool_json:
        child_env["WEBQUOTA_PROXY_POOL_JSON"] = proxy_pool_json
    if proxy_url:
        child_env["WEBQUOTA_PROXY_URL"] = proxy_url

    admin_token = paths["admin_token_path"].read_text(encoding="utf-8").strip()
    gateway_bin = app_dir / "gemini-web2api-go"
    if not gateway_bin.is_file():
        raise FileNotFoundError(f"Gateway binary not found at {gateway_bin}")

    gw_cmd = [
        str(gateway_bin),
        "--port",
        str(gateway_port),
        "--config",
        str(paths["config_path"]),
        "--db",
        str(paths["db_path"]),
        "--admin-token",
        admin_token,
    ]
    if proxy_url and proxy_url.lower() not in ("auto", "none", "direct", "disabled", "off"):
        gw_cmd.extend(["--proxy", proxy_url])

    print(
        f"[entrypoint] Starting 8083 gateway on {gateway_host}:{gateway_port} (db={paths['db_path']})",
        flush=True,
    )
    if not proxy_url and not proxy_pool_json:
        print(
            "[entrypoint] Note: PROXY_URL / PROXY_POOL_JSON not set; using existing DB proxy pool or direct mode.",
            flush=True,
        )

    gw_proc: subprocess.Popen | None = None
    rl_proc: subprocess.Popen | None = None
    stop_requested = False

    def _on_signal(signum, _frame) -> None:
        nonlocal stop_requested
        if not stop_requested:
            print(f"[entrypoint] Received signal {signum}, shutting down gracefully...", flush=True)
        stop_requested = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        gw_proc = subprocess.Popen(gw_cmd, cwd=str(data_dir), env=child_env)
        internal_gw_base = f"http://127.0.0.1:{gateway_port}"
        _wait_http_or_exit(gw_proc, f"{internal_gw_base}/v1/models", "gateway(8083)", timeout_sec=30.0)
        print("[entrypoint] 8083 gateway is ready.", flush=True)

        if stop_requested:
            return 0

        # Align API key, v3.2 gateway tuning, and multi-proxy pool
        sync_cmd = [
            sys.executable,
            str(app_dir / "tools" / "bootstrap-stack.py"),
            "sync-gateway",
            "--root",
            str(data_dir),
            "--gateway-url",
            internal_gw_base,
        ]
        if apply_tuning:
            sync_cmd.append("--apply-gateway-tuning")
        if rebalance_proxies:
            sync_cmd.append("--rebalance-proxies")

        sync_proc = subprocess.run(sync_cmd, env=child_env, check=False)
        if sync_proc.returncode != 0:
            raise RuntimeError(f"bootstrap-stack sync-gateway failed with exit code {sync_proc.returncode}")

        rl_cmd = [
            sys.executable,
            str(app_dir / "tools" / "local-relay.py"),
            "--host",
            relay_host,
            "--port",
            str(relay_port),
            "--root",
            str(data_dir),
            "--config",
            str(paths["stack_config_path"]),
        ]
        print(f"[entrypoint] Starting 8084 relay on {relay_host}:{relay_port}", flush=True)
        rl_proc = subprocess.Popen(rl_cmd, cwd=str(data_dir), env=child_env)
        _wait_http_or_exit(rl_proc, f"http://127.0.0.1:{relay_port}/_relay/health", "relay(8084)", timeout_sec=15.0)
        print("[entrypoint] Stack ready (8083 gateway + 8084 relay active).", flush=True)

        while not stop_requested:
            gw_rc = gw_proc.poll()
            rl_rc = rl_proc.poll()
            if gw_rc is not None:
                print(f"[entrypoint] gateway(8083) exited unexpectedly with code {gw_rc}", file=sys.stderr, flush=True)
                return gw_rc or 1
            if rl_rc is not None:
                print(f"[entrypoint] relay(8084) exited unexpectedly with code {rl_rc}", file=sys.stderr, flush=True)
                return rl_rc or 1
            time.sleep(0.5)
        return 0
    finally:
        _terminate_proc(rl_proc, "relay(8084)")
        _terminate_proc(gw_proc, "gateway(8083)")


if __name__ == "__main__":
    raise SystemExit(main())
