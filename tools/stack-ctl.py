"""Unified control-plane CLI for embedding the web-quota stack into external apps.

Zero third-party dependencies (Python 3.10+ stdlib only).
All subcommands support `--json` for machine-readable host integration.
Never prints or logs API keys, admin tokens, or account cookies.
"""
from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _load_tool(filename: str, mod_name: str):
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {filename} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_RC = _load_tool("runtime_config.py", "runtime_config")
_LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_up(url: str, timeout: float = 2.0) -> bool:
    try:
        with _LOOPBACK.open(url, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 500
    except urllib.error.HTTPError as err:
        return 200 <= err.code < 500
    except OSError:
        return False


def _count_enabled_accounts(db_path: Path) -> int:
    if not db_path.is_file():
        return 0
    try:
        with sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True) as db:
            return int(db.execute("select count(*) from accounts where status='enabled'").fetchone()[0])
    except sqlite3.Error:
        return 0


def _read_relay_health(url: str, timeout: float = 2.0) -> dict[str, Any] | None:
    try:
        with _LOOPBACK.open(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict):
                    return data
    except (urllib.error.HTTPError, OSError, ValueError):
        pass
    return None


def wait_for_relay_drain(stack_cfg, *, timeout_sec: float = 15.0, poll_sec: float = 0.2) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    last_in_flight: int | None = None
    while True:
        health = _read_relay_health(stack_cfg.relay.health_url, timeout=1.5)
        if health is None:
            return {"ok": True, "drained": True, "relay_alive": False, "in_flight": 0}
        in_flight = int(health.get("in_flight") or 0)
        last_in_flight = in_flight
        if in_flight <= 0:
            return {"ok": True, "drained": True, "relay_alive": True, "in_flight": 0}
        if time.monotonic() >= deadline:
            return {"ok": False, "drained": False, "relay_alive": True, "in_flight": last_in_flight}
        time.sleep(max(0.05, poll_sec))


def set_maintenance_lock(stack_cfg, *, enabled: bool, reason: str = "manual", drain_timeout_sec: float = 15.0) -> dict[str, Any]:
    lock_path = stack_cfg.watchdog.maintenance_lock_path
    if enabled:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "locked": True,
            "pid": os.getpid(),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "reason": str(reason)[:128],
        }
        tmp = lock_path.with_name(f".{lock_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, lock_path)
        drain = wait_for_relay_drain(stack_cfg, timeout_sec=drain_timeout_sec)
        return {
            "ok": bool(drain["ok"]),
            "maintenance_locked": True,
            "lock_path": str(lock_path),
            "drain": drain,
        }
    else:
        existed = lock_path.exists()
        if existed:
            lock_path.unlink()
        return {
            "ok": True,
            "maintenance_locked": False,
            "removed": existed,
            "lock_path": str(lock_path),
        }


def _find_stack_pids(stack_cfg) -> dict[str, list[int]]:
    """Find PIDs belonging strictly to this stack root (watchdog, relay, gateway)."""
    out: dict[str, list[int]] = {"watchdog": [], "relay": [], "gateway": []}
    if sys.platform != "win32":
        return out
    root_norm = str(stack_cfg.root.resolve()).lower()
    gw_exe_norm = str(stack_cfg.gateway.exe.resolve()).lower()
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match 'gemini-web2api|python' } | "
        "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Depth 2"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = proc.stdout.strip()
        if not raw:
            return out
        arr = json.loads(raw)
        if isinstance(arr, dict):
            arr = [arr]
        my_pid = os.getpid()
        for item in arr:
            pid = int(item.get("ProcessId") or 0)
            if pid <= 0 or pid == my_pid:
                continue
            cl = str(item.get("CommandLine") or "").lower()
            if root_norm not in cl and gw_exe_norm not in cl:
                continue
            if "service-watchdog.py" in cl:
                out["watchdog"].append(pid)
            elif "local-relay.py" in cl:
                out["relay"].append(pid)
            elif gw_exe_norm in cl or "gemini-web2api-go.exe" in cl:
                out["gateway"].append(pid)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return out


def _terminate_pid_windows(pid: int) -> bool:
    if sys.platform != "win32" or pid <= 0:
        return False
    PROCESS_TERMINATE = 0x0001
    SYNCHRONIZE = 0x00100000
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.TerminateProcess.restype = ctypes.c_bool
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_bool
    handle = k32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, int(pid))
    if not handle:
        return False
    try:
        ok = bool(k32.TerminateProcess(handle, 0))
        if ok:
            k32.WaitForSingleObject(handle, 5000)
        return ok
    finally:
        k32.CloseHandle(handle)


def stop_stack(stack_cfg, *, drain_timeout_sec: float = 10.0, keep_lock: bool = True) -> dict[str, Any]:
    """Acquire maintenance lock, drain in-flight relay requests, and stop only this stack's processes."""
    lock_res = set_maintenance_lock(stack_cfg, enabled=True, reason="stack-ctl stop", drain_timeout_sec=drain_timeout_sec)
    pids = _find_stack_pids(stack_cfg)
    stopped: dict[str, list[int]] = {"watchdog": [], "relay": [], "gateway": []}
    # Stop watchdog first so it cannot race, then relay, then gateway
    for role in ("watchdog", "relay", "gateway"):
        for pid in pids.get(role, []):
            if _terminate_pid_windows(pid):
                stopped[role].append(pid)
    # Wait briefly for sockets and mutex to close
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if (
            not _http_up(stack_cfg.relay.health_url, timeout=0.4)
            and not _http_up(f"{stack_cfg.gateway.base_url}/v1/models", timeout=0.4)
            and not _RC.is_mutex_held(stack_cfg.watchdog.mutex_name)
        ):
            break
        time.sleep(0.2)
    if not keep_lock:
        set_maintenance_lock(stack_cfg, enabled=False)
    return {
        "ok": True,
        "maintenance_locked": bool(keep_lock),
        "drain": lock_res.get("drain"),
        "stopped": stopped,
    }


def collect_status(stack_cfg) -> dict[str, Any]:
    proxy_ok = (
        _RC.tcp_probe(stack_cfg.proxy.host, stack_cfg.proxy.port, 0.6)
        if stack_cfg.proxy.enabled
        else True
    )
    gw_ok = _http_up(f"{stack_cfg.gateway.base_url}/v1/models")
    rl_health = _read_relay_health(stack_cfg.relay.health_url)
    rl_ok = rl_health is not None or _http_up(f"{stack_cfg.relay.base_url}/v1/models")
    wd_ok = _RC.is_mutex_held(stack_cfg.watchdog.mutex_name)
    accounts = _count_enabled_accounts(stack_cfg.gateway.db_path)
    maint_locked = stack_cfg.watchdog.maintenance_lock_path.exists()

    return {
        "ok": bool(gw_ok and rl_ok),
        "root": str(stack_cfg.root),
        "maintenance_locked": maint_locked,
        "maintenance_lock_path": str(stack_cfg.watchdog.maintenance_lock_path),
        "proxy": {
            "enabled": stack_cfg.proxy.enabled,
            "url": stack_cfg.proxy.url,
            "reachable": proxy_ok,
        },
        "gateway": {
            "base_url": stack_cfg.gateway.base_url,
            "alive": gw_ok,
            "accounts": accounts,
        },
        "relay": {
            "base_url": stack_cfg.relay.base_url,
            "openai_base_url": stack_cfg.relay.openai_base_url,
            "mcp_url": stack_cfg.relay.mcp_url,
            "health_url": stack_cfg.relay.health_url,
            "alive": rl_ok,
            "in_flight": int((rl_health or {}).get("in_flight") or 0),
        },
        "relay_policy": {
            "budget_mode": stack_cfg.relay_policy.budget_mode,
            "overflow_mode": stack_cfg.relay_policy.overflow_mode,
            "guard_mode": stack_cfg.relay_policy.guard_mode,
            "anchor": stack_cfg.relay_policy.anchor,
            "source": stack_cfg.relay_policy.source,
        },
        "watchdog": {
            "alive": wd_ok,
            "mutex_name": stack_cfg.watchdog.mutex_name,
        },
        "secrets": {
            "api_key_ready": (stack_cfg.root / "api-key.txt").is_file(),
            "admin_token_ready": (stack_cfg.root / "admin-token.txt").is_file(),
        },
    }


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stack-ctl",
        description="Control plane CLI for embedding the decoupled web-quota stack",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", default=None, help="Optional path to stack-config.json")
        p.add_argument("--root", default=None, help="Optional stack root directory")
        p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    p_cfg = sub.add_parser("config", help="Print resolved public config (zero secrets)")
    add_common(p_cfg)

    p_sec = sub.add_parser("init-secrets", help="Idempotently create missing secret files")
    add_common(p_sec)

    p_stat = sub.add_parser("status", help="Non-mutating status check of core services")
    add_common(p_stat)

    p_start = sub.add_parser("start", help="Start stack services")
    add_common(p_start)
    p_start.add_argument("--headless", action="store_true", help="Do not launch desktop UI or browser popups")
    p_start.add_argument("--no-watchdog", action="store_true", help="Do not start watchdog")
    p_start.add_argument("--init-secrets", action="store_true", help="Bootstrap missing secrets before start")

    p_ready = sub.add_parser("ensure-ready", help="Idempotent headless startup hook for host apps")
    add_common(p_ready)
    p_ready.add_argument("--with-lab", action="store_true", help="Also allow launching Antigravity Lab")
    p_ready.add_argument("--no-watchdog", action="store_true", help="Do not start watchdog")
    p_ready.add_argument("--init-secrets", action="store_true", help="Bootstrap missing secrets before start")

    p_hc = sub.add_parser("health", help="Run health verification suite")
    add_common(p_hc)
    p_hc.add_argument("--headless", action="store_true", help="Check backend stack only")

    p_maint = sub.add_parser("maintenance", help="Manage maintenance.lock and graceful drain")
    add_common(p_maint)
    p_maint.add_argument("action", choices=("on", "off", "status"), help="Enable, disable, or inspect maintenance.lock")
    p_maint.add_argument("--reason", default="manual", help="Short maintenance reason tag")
    p_maint.add_argument("--drain-timeout", type=float, default=15.0, help="Seconds to wait for in-flight relay requests")

    p_drain = sub.add_parser("drain", help="Wait for in-flight relay requests to drain")
    add_common(p_drain)
    p_drain.add_argument("--timeout", type=float, default=15.0, help="Seconds to wait for drain")

    p_stop = sub.add_parser("stop", help="Gracefully lock, drain, and stop this stack's services")
    add_common(p_stop)
    p_stop.add_argument("--drain-timeout", type=float, default=10.0, help="Seconds to wait for drain")
    p_stop.add_argument("--keep-lock", action="store_true", help="Keep maintenance.lock after stopping")

    p_restart = sub.add_parser("restart", help="Gracefully restart this stack under maintenance.lock")
    add_common(p_restart)
    p_restart.add_argument("--headless", action="store_true", help="Restart backend only without launching Lab")
    p_restart.add_argument("--no-watchdog", action="store_true", help="Do not start watchdog after restart")
    p_restart.add_argument("--drain-timeout", type=float, default=10.0, help="Seconds to wait for drain")

    return parser


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(sys.argv[1:] if argv is None else argv)

    if ns.command == "init-secrets":
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=False)
        res = _RC.ensure_secrets(cfg.root)
        _emit(res, ns.as_json)
        return 0 if res.get("ok") else 1

    if ns.command == "config":
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True)
        _emit(cfg.to_public_dict(), ns.as_json)
        return 0

    if ns.command == "status":
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True)
        res = collect_status(cfg)
        _emit(res, ns.as_json)
        return 0 if res["ok"] else 1

    if ns.command == "maintenance":
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=False)
        if ns.action == "status":
            health = _read_relay_health(cfg.relay.health_url, timeout=1.5)
            res = {
                "ok": True,
                "maintenance_locked": cfg.watchdog.maintenance_lock_path.exists(),
                "lock_path": str(cfg.watchdog.maintenance_lock_path),
                "in_flight": int((health or {}).get("in_flight") or 0),
            }
        else:
            res = set_maintenance_lock(
                cfg,
                enabled=(ns.action == "on"),
                reason=ns.reason,
                drain_timeout_sec=ns.drain_timeout,
            )
        _emit(res, ns.as_json)
        return 0 if res["ok"] else 1

    if ns.command == "drain":
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=False)
        res = wait_for_relay_drain(cfg, timeout_sec=ns.timeout)
        _emit(res, ns.as_json)
        return 0 if res["ok"] else 1

    if ns.command == "stop":
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=False)
        res = stop_stack(cfg, drain_timeout_sec=ns.drain_timeout, keep_lock=ns.keep_lock)
        _emit(res, ns.as_json)
        return 0 if res["ok"] else 1

    if ns.command == "restart":
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True)
        stop_res = stop_stack(cfg, drain_timeout_sec=ns.drain_timeout, keep_lock=True)
        set_maintenance_lock(cfg, enabled=False)
        starter = _load_tool("start-all.py", "webquota_start_all")
        start_res = starter.start_stack(
            cfg,
            headless=ns.headless,
            no_watchdog=ns.no_watchdog,
        )
        res = {"ok": bool(start_res.get("ok")), "stop": stop_res, "start": start_res}
        _emit(res, ns.as_json)
        return 0 if res["ok"] else 1

    if ns.command in ("start", "ensure-ready"):
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True)
        starter = _load_tool("start-all.py", "webquota_start_all")
        headless = True if (ns.command == "ensure-ready" and not ns.with_lab) else getattr(ns, "headless", False)
        res = starter.start_stack(
            cfg,
            headless=headless,
            no_watchdog=ns.no_watchdog,
            init_secrets=ns.init_secrets,
        )
        _emit(res, ns.as_json)
        return 0 if res["ok"] else 1

    if ns.command == "health":
        cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True)
        hc = _load_tool("health-check.py", "webquota_health_check")
        res = hc.run_health_checks(cfg, headless=ns.headless)
        if ns.as_json:
            _emit(res, True)
        else:
            for item in res["checks"]:
                mark = "OK  " if item["ok"] else "FAIL"
                print(f"[{mark}] {item['name']}: {item['detail']}", flush=True)
            print(f"\nSUMMARY: {res['summary']}", flush=True)
        return 0 if res["ok"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
