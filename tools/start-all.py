"""Decoupled launcher for the web-quota stack and optional desktop UI.

Startup order (guarantees MCP + web models are ready BEFORE any UI boots):
  1. Probe local proxy (auto-detected or configured)
  2. Ensure upstream gateway (default 8083) is up & heal tripped proxies
  3. Ensure local-relay.py (default 8084, windowless pythonw.exe) is up
  4. Ensure single-instance service-watchdog.py is running
  5. Optional desktop UI layer: launch Antigravity Lab (skipped under --headless)
  6. Optional admin panel popup ONLY when not headless and accounts == 0

Zero hardcoded user paths, drive letters, or third-party dependencies.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any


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
ROOT = _RC.default_root()
LOG = ROOT / "start-log.txt"
PANEL_TITLE = "gemini-web2api"

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BG_CONSOLE = NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
DETACHED_GUI = (
    getattr(subprocess, "DETACHED_PROCESS", 0)
    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
)
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Active context pointers so legacy 0/1-arg helper functions remain test-compatible
_ACTIVE_ADMIN_BASE = f"http://{_RC.DEFAULT_GATEWAY_HOST}:{_RC.DEFAULT_GATEWAY_PORT}"
_ACTIVE_MUTEX_NAME = _RC.LEGACY_DEFAULT_MUTEX
_ACTIVE_DB_PATH: Path | None = None
_ACTIVE_LAB_IMAGE = "Antigravity Lab.exe" if sys.platform == "win32" else "Antigravity Lab"


def _bg_popen_kwargs(*, detached_gui: bool = False) -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": DETACHED_GUI if detached_gui else BG_CONSOLE}
    return {"start_new_session": True}


def tcp_alive(host: str, port: int, timeout: float = 0.8) -> bool:
    if not host or port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def up(url: str, timeout: float = 2.5) -> bool:
    try:
        with _LOOPBACK_OPENER.open(url, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 500
    except urllib.error.HTTPError as err:
        return 200 <= err.code < 500
    except OSError:
        return False


def wait_until(predicate, timeout_sec: float, interval_sec: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_sec)
    return bool(predicate())


def _is_lab_running() -> bool:
    if sys.platform == "win32":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {_ACTIVE_LAB_IMAGE}", "/NH"],
                capture_output=True, text=True, timeout=10, encoding="gbk", errors="replace", creationflags=NO_WINDOW,
            ).stdout or ""
            return _ACTIVE_LAB_IMAGE in out
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid=,args="],
            capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace",
        ).stdout or ""
        my_pid = str(os.getpid())
        needle = _ACTIVE_LAB_IMAGE.lower()
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) < 2 or parts[0] == my_pid:
                continue
            if needle in parts[1].lower():
                return True
        return False
    except (OSError, subprocess.SubprocessError):
        return False


def _is_watchdog_running() -> bool:
    return _RC.is_mutex_held(_ACTIVE_MUTEX_NAME)


_NON_PROXY_ERROR_NEEDLES = (
    "429",
    "rate_limit",
    "rate limit",
    "too many requests",
    "ip_slot_full",
    "slot",
    "quota",
    "downgraded",
    "401",
    "403",
    "unauthorized",
    "forbidden",
    "auth",
    "cookie",
    "login",
    "sign in",
)


def _reset_tripped_proxies(token: str) -> None:
    if not token:
        return
    headers = {"Authorization": f"Bearer {token}"}
    base = _ACTIVE_ADMIN_BASE.rstrip("/")
    try:
        req = urllib.request.Request(f"{base}/admin/api/proxies", headers=headers, method="GET")
        with _LOOPBACK_OPENER.open(req, timeout=2.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        items = payload if isinstance(payload, list) else (payload.get("items") or payload.get("proxies") or [])
        for item in items:
            if not isinstance(item, dict) or item.get("enabled") is False:
                continue
            err_blob = " ".join(
                str(item.get(k) or "")
                for k in ("last_error", "error", "reason", "last_status", "status")
            ).lower()
            if any(needle in err_blob for needle in _NON_PROXY_ERROR_NEEDLES):
                continue
            if (item.get("fail_count") or 0) >= 3:
                pid = item.get("id")
                if pid is not None:
                    rreq = urllib.request.Request(
                        f"{base}/admin/api/proxies/{pid}/reset",
                        data=b"", headers=headers, method="POST",
                    )
                    with _LOOPBACK_OPENER.open(rreq, timeout=2.5) as rresp:
                        rresp.read()
    except (urllib.error.HTTPError, OSError, ValueError):
        pass


def _count_enabled_accounts() -> int:
    db_path = _ACTIVE_DB_PATH or (ROOT / "data" / "gemini.db")
    if not db_path.is_file():
        return 0
    try:
        with sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True) as db:
            return int(db.execute("select count(*) from accounts where status='enabled'").fetchone()[0])
    except sqlite3.Error:
        return 0


def _open_admin_panel_if_needed(accounts: int, admin_url: str, note) -> None:
    if accounts > 0:
        return
    if sys.platform == "win32":
        edge = shutil.which("msedge")
        if edge:
            panel_open = False
            try:
                out = subprocess.run(
                    ["tasklist", "/FI", "IMAGENAME eq msedge.exe", "/V", "/NH"],
                    capture_output=True, text=True, timeout=10, encoding="gbk", errors="replace", creationflags=NO_WINDOW,
                ).stdout or ""
                panel_open = PANEL_TITLE in out
            except (OSError, subprocess.SubprocessError):
                pass
            if not panel_open:
                subprocess.Popen([edge, admin_url], creationflags=NO_WINDOW)
                note("account panel opened (no enabled accounts)")
            return
    webbrowser.open(admin_url)
    note("account panel opened in default browser (no enabled accounts)")


def _atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically via a PID/thread-scoped sibling temp file to prevent torn logs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _start_lock_mutex_name(relay_port: int) -> str:
    return f"Local\\WebQuotaStartLock_{relay_port}"


def start_stack(
    stack_cfg=None,
    *,
    headless: bool = False,
    no_watchdog: bool = False,
    init_secrets: bool = False,
    open_admin_panel: bool | None = None,
    write_log: bool = True,
    lock_wait_ms: int = 35000,
    ignore_maintenance_lock: bool = False,
) -> dict[str, Any]:
    global _ACTIVE_ADMIN_BASE, _ACTIVE_MUTEX_NAME, _ACTIVE_DB_PATH, _ACTIVE_LAB_IMAGE

    if stack_cfg is None:
        stack_cfg = _RC.load_stack_config(
            root=ROOT,
            probe_proxy=True,
            tcp_probe_fn=lambda h, p, t=0.25: tcp_alive(h, p, timeout=t),
        )

    lock_handle = _RC.acquire_lock_mutex(_start_lock_mutex_name(stack_cfg.relay.port), wait_ms=lock_wait_ms)
    try:
        return _start_stack_locked(
            stack_cfg,
            headless=headless,
            no_watchdog=no_watchdog,
            init_secrets=init_secrets,
            open_admin_panel=open_admin_panel,
            write_log=write_log,
            ignore_maintenance_lock=ignore_maintenance_lock,
        )
    finally:
        _RC.release_lock_mutex(lock_handle)


def _start_stack_locked(
    stack_cfg,
    *,
    headless: bool = False,
    no_watchdog: bool = False,
    init_secrets: bool = False,
    open_admin_panel: bool | None = None,
    write_log: bool = True,
    ignore_maintenance_lock: bool = False,
) -> dict[str, Any]:
    global _ACTIVE_ADMIN_BASE, _ACTIVE_MUTEX_NAME, _ACTIVE_DB_PATH, _ACTIVE_LAB_IMAGE

    active_root = stack_cfg.root
    log_path = LOG if active_root == ROOT else (active_root / "start-log.txt")
    _ACTIVE_ADMIN_BASE = stack_cfg.gateway.base_url
    _ACTIVE_MUTEX_NAME = stack_cfg.watchdog.mutex_name
    _ACTIVE_DB_PATH = stack_cfg.gateway.db_path
    default_lab_img = "Antigravity Lab.exe" if sys.platform == "win32" else "Antigravity Lab"
    _ACTIVE_LAB_IMAGE = stack_cfg.lab.exe.name if stack_cfg.lab.exe else default_lab_img

    lines: list[str] = []

    def note(text: str) -> None:
        lines.append(f"[{time.strftime('%H:%M:%S')}] {text}")

    maint_lock = getattr(stack_cfg.watchdog, "maintenance_lock_path", active_root / "maintenance.lock")
    if not ignore_maintenance_lock and maint_lock.exists():
        note(f"maintenance.lock present ({maint_lock.name}): startup blocked")
        if write_log:
            _atomic_write_text(log_path, "\n".join(lines) + "\n")
        return {
            "ok": False,
            "maintenance_locked": True,
            "mode": "headless" if headless else "desktop",
            "root": str(active_root),
            "maintenance_lock_path": str(maint_lock),
            "notes": lines,
        }

    if init_secrets:
        sec = _RC.ensure_secrets(active_root)
        if sec.get("created"):
            note(f"initialized secrets: {', '.join(sec['created'])}")

    # 1. Quick proxy probe
    if stack_cfg.proxy.enabled:
        proxy_up = tcp_alive(stack_cfg.proxy.host, stack_cfg.proxy.port, timeout=0.8)
        if not proxy_up:
            proxy_up = wait_until(
                lambda: tcp_alive(stack_cfg.proxy.host, stack_cfg.proxy.port, timeout=0.6),
                timeout_sec=3.0,
                interval_sec=0.5,
            )
            if not proxy_up:
                note(
                    f"warning: proxy {stack_cfg.proxy.host}:{stack_cfg.proxy.port} not reachable yet "
                    "(open your local proxy; watchdog will auto-heal)"
                )
    else:
        proxy_up = True

    # 2. Ensure upstream gateway is up
    token = ""
    token_file = active_root / "admin-token.txt"
    if token_file.is_file():
        token = token_file.read_text(encoding="utf-8").strip()

    gateway_models_url = f"{stack_cfg.gateway.base_url}/v1/models"
    iface_up = up(gateway_models_url)
    if not iface_up:
        gw_exe = stack_cfg.gateway.exe
        if gw_exe.is_file():
            gw_cmd = [str(gw_exe), "--port", str(stack_cfg.gateway.port)]
            gw_cfg_file = getattr(stack_cfg.gateway, "config_file", None)
            if gw_cfg_file is None:
                cand_cfg = active_root / "config.json"
                if cand_cfg.is_file():
                    gw_cfg_file = cand_cfg.resolve()
            if gw_cfg_file is not None and gw_cfg_file.is_file() and "--config" not in stack_cfg.gateway.extra_args and "-config" not in stack_cfg.gateway.extra_args:
                gw_cmd.extend(["--config", str(gw_cfg_file)])
            default_db = (active_root / "data" / "gemini.db").resolve()
            if stack_cfg.gateway.db_path.resolve() != default_db:
                gw_cmd.extend(["--db", str(stack_cfg.gateway.db_path)])
            if stack_cfg.proxy.enabled and stack_cfg.proxy.url:
                gw_cmd.extend(["--proxy", stack_cfg.proxy.url])
            if stack_cfg.gateway.extra_args:
                gw_cmd.extend(stack_cfg.gateway.extra_args)
            gw_env = _RC.apply_merged_no_proxy(os.environ.copy())
            if token:
                gw_env["ADMIN_TOKEN"] = token
            subprocess.Popen(
                gw_cmd,
                cwd=str(active_root),
                env=gw_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_bg_popen_kwargs(),
            )
            note(f"interface starting on {stack_cfg.gateway.port}")
            iface_up = wait_until(lambda: up(gateway_models_url), timeout_sec=25.0, interval_sec=0.25)
        else:
            note(f"ERROR: gateway executable missing: {gw_exe}")

    if iface_up and proxy_up and stack_cfg.proxy.enabled:
        _reset_tripped_proxies(token)

    # 3. Ensure local relay is up (windowless pythonw.exe) BEFORE any UI starts
    py_bg = str(stack_cfg.python.windowless)
    relay_health_url = stack_cfg.relay.health_url
    relay_up = up(relay_health_url)
    if not relay_up:
        relay_script = active_root / "tools" / "local-relay.py"
        if relay_script.is_file():
            rl_cmd = [
                py_bg,
                str(relay_script),
                "--host",
                stack_cfg.relay.host,
                "--port",
                str(stack_cfg.relay.port),
                "--root",
                str(active_root),
            ]
            if stack_cfg.config_path is not None:
                rl_cmd.extend(["--config", str(stack_cfg.config_path)])
            subprocess.Popen(
                rl_cmd,
                cwd=str(active_root),
                env=_RC.apply_merged_no_proxy(os.environ.copy()),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_bg_popen_kwargs(),
            )
            note(f"relay starting on {stack_cfg.relay.port}")
            relay_up = wait_until(lambda: up(relay_health_url), timeout_sec=12.0, interval_sec=0.25)
        else:
            note(f"ERROR: relay script missing: {relay_script}")

    # 4. Ensure single-instance watchdog is running
    watchdog_script = active_root / "tools" / "service-watchdog.py"
    if no_watchdog or not stack_cfg.watchdog.enabled:
        watchdog_state = "skipped"
    elif watchdog_script.is_file():
        if _is_watchdog_running():
            watchdog_state = "running"
        else:
            wd_cmd = [py_bg, str(watchdog_script), "--root", str(active_root)]
            if stack_cfg.config_path is not None:
                wd_cmd.extend(["--config", str(stack_cfg.config_path)])
            subprocess.Popen(
                wd_cmd,
                cwd=str(active_root),
                env=_RC.apply_merged_no_proxy(os.environ.copy()),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_bg_popen_kwargs(),
            )
            note("watchdog starting")
            watchdog_state = "started"
    else:
        watchdog_state = "missing"

    # 5. Optional desktop UI layer (Antigravity Lab)
    want_lab = (not headless) and stack_cfg.lab.enabled
    if not want_lab:
        lab_state = "skipped"
    elif _is_lab_running():
        lab_state = "running"
    elif stack_cfg.lab.exe and stack_cfg.lab.exe.is_file():
        lab_cmd = [str(stack_cfg.lab.exe), *stack_cfg.lab.extra_args]
        subprocess.Popen(
            lab_cmd,
            cwd=str(stack_cfg.lab.exe.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_bg_popen_kwargs(detached_gui=True),
        )
        note("Lab starting")
        lab_state = "started"
    else:
        note("Lab executable not found (running headless)")
        lab_state = "missing"

    # 6. Optional admin panel only when NOT headless and accounts == 0
    accounts = _count_enabled_accounts()
    allow_panel = (
        open_admin_panel
        if open_admin_panel is not None
        else ((not headless) and stack_cfg.lab.open_admin_panel_when_no_accounts)
    )
    if allow_panel:
        _open_admin_panel_if_needed(accounts, f"{stack_cfg.gateway.base_url}/admin", note)

    note(
        f"ready: interface={'up' if iface_up else 'DOWN'}, "
        f"relay={'up' if relay_up else 'DOWN'}, "
        f"watchdog={watchdog_state}, "
        f"lab={lab_state}, "
        f"accounts={accounts}"
    )
    if write_log:
        _atomic_write_text(log_path, "\n".join(lines) + "\n")

    return {
        "ok": bool(iface_up and relay_up),
        "mode": "headless" if headless else "desktop",
        "root": str(active_root),
        "proxy": {
            "enabled": stack_cfg.proxy.enabled,
            "url": stack_cfg.proxy.url,
            "host": stack_cfg.proxy.host,
            "port": stack_cfg.proxy.port,
            "reachable": proxy_up,
        },
        "gateway": {
            "base_url": stack_cfg.gateway.base_url,
            "alive": iface_up,
            "accounts": accounts,
        },
        "relay": {
            "base_url": stack_cfg.relay.base_url,
            "openai_base_url": stack_cfg.relay.openai_base_url,
            "mcp_url": stack_cfg.relay.mcp_url,
            "health_url": stack_cfg.relay.health_url,
            "alive": relay_up,
        },
        "watchdog": {"state": watchdog_state, "mutex_name": stack_cfg.watchdog.mutex_name},
        "lab": {
            "enabled": want_lab,
            "state": lab_state,
            "exe": str(stack_cfg.lab.exe) if stack_cfg.lab.exe else None,
        },
        "accounts": accounts,
        "notes": lines,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Start the decoupled web-quota stack")
    parser.add_argument("--headless", action="store_true", help="Start backend only (skip Antigravity Lab and browser popups)")
    parser.add_argument("--no-watchdog", action="store_true", help="Do not start the background watchdog")
    parser.add_argument("--init-secrets", action="store_true", help="Auto-create missing api-key.txt / admin-token.txt")
    parser.add_argument("--config", default=None, help="Optional path to stack-config.json")
    parser.add_argument("--root", default=None, help="Optional stack root directory")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print structured JSON result to stdout")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = parse_args([] if argv is None else argv)
    stack_cfg = (
        _RC.load_stack_config(
            root=ns.root or ROOT,
            config_path=ns.config,
            probe_proxy=True,
            tcp_probe_fn=lambda h, p, t=0.25: tcp_alive(h, p, timeout=t),
        )
        if (ns.root or ns.config)
        else None
    )
    res = start_stack(
        stack_cfg,
        headless=ns.headless,
        no_watchdog=ns.no_watchdog,
        init_secrets=ns.init_secrets,
    )
    if ns.as_json and sys.stdout is not None:
        print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except Exception as error:
        _atomic_write_text(LOG, f"[{time.strftime('%H:%M:%S')}] FAILED: {error!r}\n")
        sys.exit(1)
