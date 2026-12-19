"""Lightweight single-instance watchdog for the decoupled web-quota stack.

Runs windowless under pythonw.exe (~15MB RAM). Every `interval_sec` seconds:
  1. Ensures the upstream gateway (default 8083) is reachable; restarts if down.
  2. Ensures local-relay.py (default 8084) is reachable; restarts if down.
  3. If the configured local proxy is alive and any enabled upstream proxy entry
     is in cooldown or has accumulated failures, resets it automatically.

Uses a Windows kernel Named Mutex so repeated launches never spawn duplicates.
Never kills existing processes or opens UI windows. Zero hardcoded user paths.
"""
from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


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
MUTEX_NAME = _RC.LEGACY_DEFAULT_MUTEX
MAX_LOG_BYTES = 256 * 1024

BG_FLAGS = subprocess.CREATE_NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def loopback_open(req, timeout: float = 3.0):
    return _LOOPBACK_OPENER.open(req, timeout=timeout)


def tcp_alive(host: str, port: int, timeout: float = 1.0) -> bool:
    if not host or port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_alive(url: str, timeout: float = 2.5, http_open: Callable = loopback_open) -> bool:
    try:
        with http_open(url, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 500
    except urllib.error.HTTPError as err:
        return 200 <= err.code < 500
    except OSError:
        return False


def acquire_single_instance_mutex(name: str = MUTEX_NAME):
    """Return kernel mutex handle if acquired, or None if another instance holds it."""
    if sys.platform != "win32":
        return object()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return None
    err = ctypes.get_last_error()
    if err == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def release_mutex(handle) -> None:
    if sys.platform == "win32" and handle:
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
            kernel32.CloseHandle(handle)
        except Exception:
            pass


def append_log(log_path: Path, message: str, max_bytes: int = MAX_LOG_BYTES) -> None:
    try:
        if log_path.exists() and log_path.stat().st_size > max_bytes:
            data = log_path.read_bytes()
            tail = data[-(max_bytes // 2) :]
            nl = tail.find(b"\n")
            if nl != -1:
                tail = tail[nl + 1 :]
            log_path.write_bytes(tail)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    except OSError:
        pass


def load_admin_token(root: Path = ROOT) -> str:
    for cand in (root / "admin-token.txt", root / "tools" / "admin-token.txt"):
        if cand.is_file():
            return cand.read_text(encoding="utf-8").strip()
    return ""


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


def _proxy_needs_reset(item: dict) -> bool:
    if item.get("enabled") is False:
        return False
    # Never reset proxies for 429 / auth / slot-full / quota-downgrade conditions
    err_blob = " ".join(
        str(item.get(k) or "")
        for k in ("last_error", "error", "reason", "last_status", "status")
    ).lower()
    if any(needle in err_blob for needle in _NON_PROXY_ERROR_NEEDLES):
        return False
    fail_count = item.get("fail_count") or 0
    if isinstance(fail_count, (int, float)) and fail_count >= 3:
        return True
    for key in ("cooldown_until", "disabled_until", "in_cooldown"):
        val = item.get(key)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, (int, float)) and val > time.time():
            return True
    status = str(item.get("status") or "").lower()
    if status in ("cooldown", "tripped", "open", "unhealthy"):
        return True
    return False


@dataclass
class WatchdogConfig:
    root: Path = ROOT
    interface_url: str = f"http://{_RC.DEFAULT_GATEWAY_HOST}:{_RC.DEFAULT_GATEWAY_PORT}/v1/models"
    relay_url: str = f"http://{_RC.DEFAULT_RELAY_HOST}:{_RC.DEFAULT_RELAY_PORT}/_relay/health"
    admin_base: str = f"http://{_RC.DEFAULT_GATEWAY_HOST}:{_RC.DEFAULT_GATEWAY_PORT}"
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 7897
    proxy_url: str = _RC.DEFAULT_PROXY_FALLBACK
    proxy_enabled: bool = True
    gateway_host: str = _RC.DEFAULT_GATEWAY_HOST
    gateway_port: int = _RC.DEFAULT_GATEWAY_PORT
    gateway_exe: Path | None = None
    gateway_db_path: Path | None = None
    gateway_config_file: Path | None = None
    gateway_extra_args: tuple[str, ...] = ()
    relay_host: str = _RC.DEFAULT_RELAY_HOST
    relay_port: int = _RC.DEFAULT_RELAY_PORT
    python_bg: Path | None = None
    config_path: Path | None = None
    mutex_name: str = MUTEX_NAME
    interval_sec: float = 10.0
    restart_cooldown_sec: float = 15.0
    proxy_reset_debounce_sec: float = 20.0
    maintenance_lock_path: Path | None = None
    failure_threshold: int = 1
    max_restarts_per_window: int = 2
    restart_window_sec: float = 600.0
    log_path: Path = ROOT / "watchdog.log"

    @classmethod
    def from_stack_config(cls, cfg) -> "WatchdogConfig":
        return cls(
            root=cfg.root,
            interface_url=f"{cfg.gateway.base_url}/v1/models",
            relay_url=cfg.relay.health_url,
            admin_base=cfg.gateway.base_url,
            proxy_host=cfg.proxy.host,
            proxy_port=cfg.proxy.port,
            proxy_url=cfg.proxy.url,
            proxy_enabled=cfg.proxy.enabled,
            gateway_host=cfg.gateway.host,
            gateway_port=cfg.gateway.port,
            gateway_exe=cfg.gateway.exe,
            gateway_db_path=cfg.gateway.db_path,
            gateway_config_file=getattr(cfg.gateway, "config_file", None),
            gateway_extra_args=cfg.gateway.extra_args,
            relay_host=cfg.relay.host,
            relay_port=cfg.relay.port,
            python_bg=cfg.python.windowless,
            config_path=cfg.config_path,
            mutex_name=cfg.watchdog.mutex_name,
            interval_sec=cfg.watchdog.interval_sec,
            restart_cooldown_sec=cfg.watchdog.restart_cooldown_sec,
            proxy_reset_debounce_sec=cfg.watchdog.proxy_reset_debounce_sec,
            maintenance_lock_path=getattr(cfg.watchdog, "maintenance_lock_path", cfg.root / "maintenance.lock"),
            failure_threshold=getattr(cfg.watchdog, "failure_threshold", 1),
            max_restarts_per_window=getattr(cfg.watchdog, "max_restarts_per_window", 2),
            restart_window_sec=getattr(cfg.watchdog, "restart_window_sec", 600.0),
            log_path=cfg.root / "watchdog.log",
        )


class ServiceWatchdog:
    def __init__(
        self,
        config: WatchdogConfig | None = None,
        *,
        http_alive_fn: Callable[[str], bool] | None = None,
        tcp_alive_fn: Callable[[str, int], bool] | None = None,
        http_open_fn: Callable = loopback_open,
        spawn_fn: Callable[[list[str], Path], None] | None = None,
        now_fn: Callable[[], float] = time.monotonic,
        admin_token: str | None = None,
    ) -> None:
        self.config = config or WatchdogConfig()
        self._http_open = http_open_fn
        self._http_alive = http_alive_fn or (lambda url: http_alive(url, http_open=http_open_fn))
        self._tcp_alive = tcp_alive_fn or (lambda h, p: tcp_alive(h, p, timeout=1.0))
        self._spawn = spawn_fn or self._default_spawn
        self._now = now_fn
        self._admin_token = admin_token if admin_token is not None else load_admin_token(self.config.root)
        self._last_restart: dict[str, float] = {}
        self._restart_history: dict[str, list[float]] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._last_proxy_reset: float | None = None
        self._prev_state: dict[str, bool] = {}

    def _maintenance_lock_file(self) -> Path:
        return self.config.maintenance_lock_path or (self.config.root / "maintenance.lock")

    def is_maintenance_locked(self) -> bool:
        try:
            return self._maintenance_lock_file().exists()
        except OSError:
            return False

    @staticmethod
    def _default_spawn(cmd: list[str], cwd: Path) -> None:
        subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=BG_FLAGS,
        )

    def _can_restart(self, service: str) -> bool:
        now = self._now()
        last = self._last_restart.get(service)
        if last is not None and (now - last) < self.config.restart_cooldown_sec:
            return False
        window = max(1.0, float(self.config.restart_window_sec))
        max_allowed = max(1, int(self.config.max_restarts_per_window))
        recent = [ts for ts in self._restart_history.get(service, []) if (now - ts) < window]
        self._restart_history[service] = recent
        if len(recent) >= max_allowed:
            return False
        return True

    def _record_restart(self, service: str) -> None:
        now = self._now()
        self._last_restart[service] = now
        window = max(1.0, float(self.config.restart_window_sec))
        recent = [ts for ts in self._restart_history.get(service, []) if (now - ts) < window]
        recent.append(now)
        self._restart_history[service] = recent

    def _log(self, msg: str) -> None:
        append_log(self.config.log_path, msg)

    def _log_transition(self, key: str, is_up: bool, up_msg: str, down_msg: str) -> None:
        prev = self._prev_state.get(key)
        if prev is None:
            self._prev_state[key] = is_up
            if not is_up:
                self._log(down_msg)
            return
        if prev != is_up:
            self._prev_state[key] = is_up
            self._log(up_msg if is_up else down_msg)

    def _resolve_python_bg(self) -> Path:
        if self.config.python_bg and self.config.python_bg.is_file():
            return self.config.python_bg
        _, pyw = _RC.resolve_python_executables(self.config.root)
        return pyw

    def _start_interface(self) -> bool:
        if self.is_maintenance_locked():
            return False
        if not self._can_restart("interface"):
            return False
        exe = self.config.gateway_exe or (self.config.root / "gemini-web2api-go.exe")
        if not exe.is_file():
            self._log(f"ERROR: missing {exe}")
            self._record_restart("interface")
            return False
        token = self._admin_token or load_admin_token(self.config.root)
        cmd = [str(exe), "--port", str(self.config.gateway_port), "--admin-token", token]
        cfg_file = self.config.gateway_config_file
        if cfg_file is None:
            cand_cfg = self.config.root / "config.json"
            if cand_cfg.is_file():
                cfg_file = cand_cfg.resolve()
        if cfg_file is not None and cfg_file.is_file() and "--config" not in self.config.gateway_extra_args and "-config" not in self.config.gateway_extra_args:
            cmd.extend(["--config", str(cfg_file)])
        default_db = (self.config.root / "data" / "gemini.db").resolve()
        if self.config.gateway_db_path is not None and self.config.gateway_db_path.resolve() != default_db:
            cmd.extend(["--db", str(self.config.gateway_db_path)])
        if self.config.proxy_enabled and self.config.proxy_url:
            cmd.extend(["--proxy", self.config.proxy_url])
        if self.config.gateway_extra_args:
            cmd.extend(self.config.gateway_extra_args)
        self._spawn(cmd, self.config.root)
        self._record_restart("interface")
        self._consecutive_failures["interface"] = 0
        self._log(f"restarted gateway ({self.config.gateway_port})")
        return True

    def _start_relay(self) -> bool:
        if self.is_maintenance_locked():
            return False
        if not self._can_restart("relay"):
            return False
        relay_script = self.config.root / "tools" / "local-relay.py"
        if not relay_script.is_file():
            self._log(f"ERROR: missing {relay_script}")
            self._record_restart("relay")
            return False
        py = self._resolve_python_bg()
        cmd = [
            str(py),
            str(relay_script),
            "--host",
            self.config.relay_host,
            "--port",
            str(self.config.relay_port),
            "--root",
            str(self.config.root),
        ]
        if self.config.config_path is not None:
            cmd.extend(["--config", str(self.config.config_path)])
        self._spawn(cmd, self.config.root)
        self._record_restart("relay")
        self._consecutive_failures["relay"] = 0
        self._log(f"restarted local-relay.py ({self.config.relay_port})")
        return True

    def _maybe_heal_proxy_pool(self) -> list[int | str]:
        if not self.config.proxy_enabled or not self._admin_token:
            return []
        now = self._now()
        if self._last_proxy_reset is not None and (now - self._last_proxy_reset) < self.config.proxy_reset_debounce_sec:
            return []
        if not self._tcp_alive(self.config.proxy_host, self.config.proxy_port):
            return []

        headers = {"Authorization": f"Bearer {self._admin_token}"}
        base = self.config.admin_base.rstrip("/")
        reset_ids: list[int | str] = []
        try:
            list_req = urllib.request.Request(f"{base}/admin/api/proxies", headers=headers, method="GET")
            with self._http_open(list_req, timeout=3.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            items = payload if isinstance(payload, list) else (payload.get("items") or payload.get("proxies") or [])
            for item in items:
                if isinstance(item, dict) and item.get("id") is not None and _proxy_needs_reset(item):
                    pid = item["id"]
                    reset_req = urllib.request.Request(
                        f"{base}/admin/api/proxies/{pid}/reset",
                        data=b"",
                        headers=headers,
                        method="POST",
                    )
                    with self._http_open(reset_req, timeout=3.0) as rresp:
                        rresp.read()
                    reset_ids.append(pid)
            if reset_ids:
                self._last_proxy_reset = self._now()
                self._log(f"auto-reset gateway proxy pool ids={reset_ids} ({self.config.proxy_host}:{self.config.proxy_port} reachable)")
        except (urllib.error.HTTPError, OSError, ValueError):
            pass
        return reset_ids

    def tick(self) -> dict:
        locked = self.is_maintenance_locked()
        self._log_transition(
            "maintenance_lock",
            not locked,
            "maintenance.lock cleared: watchdog resumed",
            "maintenance.lock active: watchdog paused (no restarts or proxy resets)",
        )
        if locked:
            self._consecutive_failures["interface"] = 0
            self._consecutive_failures["relay"] = 0
            return {
                "maintenance_locked": True,
                "interface_up": None,
                "relay_up": None,
                "proxy_up": None,
                "actions": [],
            }

        actions: list[str] = []
        threshold = max(1, int(self.config.failure_threshold))

        iface_up = self._http_alive(self.config.interface_url)
        self._log_transition("interface", iface_up, f"gateway {self.config.gateway_port} recovered", f"gateway {self.config.gateway_port} down detected")
        if iface_up:
            self._consecutive_failures["interface"] = 0
        else:
            fails = self._consecutive_failures.get("interface", 0) + 1
            self._consecutive_failures["interface"] = fails
            if fails >= threshold:
                if self._start_interface():
                    actions.append("restart_interface")

        relay_up = self._http_alive(self.config.relay_url)
        self._log_transition("relay", relay_up, f"relay {self.config.relay_port} recovered", f"relay {self.config.relay_port} down detected")
        if relay_up:
            self._consecutive_failures["relay"] = 0
        else:
            fails = self._consecutive_failures.get("relay", 0) + 1
            self._consecutive_failures["relay"] = fails
            if fails >= threshold:
                if self._start_relay():
                    actions.append("restart_relay")

        if self.config.proxy_enabled:
            proxy_up = self._tcp_alive(self.config.proxy_host, self.config.proxy_port)
            self._log_transition(
                "proxy",
                proxy_up,
                f"proxy {self.config.proxy_host}:{self.config.proxy_port} reachable",
                f"proxy {self.config.proxy_host}:{self.config.proxy_port} unreachable",
            )
        else:
            proxy_up = True

        reset_ids: list[int | str] = []
        if iface_up and proxy_up and self.config.proxy_enabled and not self.is_maintenance_locked():
            reset_ids = self._maybe_heal_proxy_pool()
            if reset_ids:
                actions.append(f"reset_proxies:{reset_ids}")

        return {
            "maintenance_locked": False,
            "interface_up": iface_up,
            "relay_up": relay_up,
            "proxy_up": proxy_up,
            "actions": actions,
        }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Single-instance watchdog for the web-quota stack")
    parser.add_argument("--once", action="store_true", help="Run one tick and exit")
    parser.add_argument("--config", default=None, help="Optional path to stack-config.json")
    parser.add_argument("--root", default=None, help="Optional stack root directory")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = parse_args(sys.argv[1:] if argv is None else argv)
    stack_cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True)
    cfg = WatchdogConfig.from_stack_config(stack_cfg)
    # In live daemon mode without explicit JSON/env override, require 3 consecutive local failures
    if (
        not ns.once
        and stack_cfg.config_path is None
        and not os.environ.get("WEBQUOTA_WATCHDOG_FAILURE_THRESHOLD", "").strip()
        and cfg.failure_threshold < 3
    ):
        cfg.failure_threshold = 3
    mutex = acquire_single_instance_mutex(cfg.mutex_name)
    if mutex is None:
        return 0
    dog = ServiceWatchdog(cfg)
    append_log(
        cfg.log_path,
        f"watchdog started pid={os.getpid()} interval={cfg.interval_sec}s "
        f"fail_threshold={cfg.failure_threshold} max_restarts={cfg.max_restarts_per_window}/{int(cfg.restart_window_sec)}s "
        f"mutex={cfg.mutex_name}",
    )
    try:
        if ns.once:
            dog.tick()
            return 0
        while True:
            try:
                dog.tick()
            except Exception as err:
                append_log(cfg.log_path, f"tick error: {type(err).__name__}")
            time.sleep(cfg.interval_sec)
    finally:
        release_mutex(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
