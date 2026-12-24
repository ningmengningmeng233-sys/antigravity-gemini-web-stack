"""Single-source-of-truth runtime configuration & auto-discovery for the web-quota stack.

Zero third-party dependencies (Python 3.10+ stdlib only).
Zero hardcoded usernames, drive letters, or machine-specific paths.

Resolution priority:
  1. Explicit overrides (function kwargs / CLI flags)
  2. Environment variables (`WEBQUOTA_*`)
  3. JSON config file (`WEBQUOTA_CONFIG` or `<root>/stack-config.json`)
  4. Zero-config auto-discovery relative to `<root>`
"""
from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import json
import os
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlunparse

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]

DEFAULT_GATEWAY_HOST = "127.0.0.1"
DEFAULT_GATEWAY_PORT = 8083
DEFAULT_RELAY_HOST = "127.0.0.1"
DEFAULT_RELAY_PORT = 8084
DEFAULT_MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024
DEFAULT_CONTEXT_LENGTH = 1000000
DEFAULT_MAX_INLINE_PROMPT_BYTES = 3800000
DEFAULT_PROXY_FALLBACK = "http://127.0.0.1:7897"
DEFAULT_PROXY_CANDIDATES = (
    "http://127.0.0.1:7897",
    "http://127.0.0.1:7890",
    "http://127.0.0.1:10809",
    "http://127.0.0.1:10808",
)
LEGACY_DEFAULT_MUTEX = "Local\\AgyLabWebQuotaWatchdogMutex_v1"

VALID_BUDGET_MODES = ("off", "shadow", "apply")
VALID_OVERFLOW_MODES = ("window", "strict")
VALID_GUARD_MODES = ("observe", "correct_once")
RELAY_POLICY_ALLOWED_KEYS = frozenset({"budget_mode", "overflow_mode", "guard_mode", "anchor"})
DEFAULT_RELAY_ALLOWED_ROUTES = (
    "GET /_relay/health",
    "GET /v1/models",
    "POST /v1/chat/completions",
    "POST /v1/messages",
    "POST /v1/responses",
    "GET /v1beta/models",
    "POST /v1beta/models/{model}:{action}",
    "POST /mcp",
)
DEFAULT_OBSERVE_LOG_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_OBSERVE_LOG_BACKUPS = 3
DEFAULT_OBSERVE_LOG_RETENTION_DAYS = 7
DEFAULT_BUDGET_C_READ_BYTES = 150000
DEFAULT_BUDGET_RESERVE_BYTES = 4000
DEFAULT_BUDGET_INLINE_TARGET_BYTES = 124000

_LAST_VALID_POLICY_LOCK = threading.Lock()
_LAST_VALID_POLICIES: dict[str, "RelayPolicySettings"] = {}


def default_root() -> Path:
    env_root = os.environ.get("WEBQUOTA_ROOT", "").strip()
    if env_root:
        return Path(os.path.expandvars(env_root)).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def expand_path(raw: str | Path, root: Path) -> Path:
    text = str(raw).strip()
    expanded = os.path.expanduser(os.path.expandvars(text))
    path = Path(expanded)
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _parse_bool(value: Any, default: bool) -> bool:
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


def _parse_int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_float(value: Any, default: float) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def tcp_probe(host: str, port: int, timeout: float = 0.25) -> bool:
    if not host or port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def default_gateway_exe_name(platform: str | None = None) -> str:
    plat = platform or sys.platform
    return "gemini-web2api-go.exe" if plat == "win32" else "gemini-web2api-go"


def resolve_gateway_exe(
    root: Path,
    configured: str | None = None,
    *,
    platform: str | None = None,
) -> Path:
    """Resolve gateway binary path with automatic `.exe` -> extensionless fallback on POSIX."""
    plat = platform or sys.platform
    spec = (configured or "").strip() or default_gateway_exe_name(plat)
    resolved = expand_path(spec, root)
    if plat != "win32" and resolved.name.lower().endswith(".exe") and not resolved.is_file():
        alt = resolved.with_name(resolved.name[:-4])
        if alt.is_file() or resolved.name.lower() == "gemini-web2api-go.exe":
            return alt
    return resolved


def redact_proxy_url(url: str) -> str:
    """Hide embedded credentials in proxy URLs before public serialization or logging."""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.username is None and parsed.password is None:
        return cleaned
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


@dataclass(frozen=True)
class ProxyPoolEntry:
    name: str
    url: str
    weight: int = 1
    enabled: bool = True

    @property
    def host(self) -> str:
        return parse_proxy_url(self.url)[0]

    @property
    def port(self) -> int:
        return parse_proxy_url(self.url)[1]


def parse_proxy_pool(raw_pool: Any) -> tuple[ProxyPoolEntry, ...]:
    """Parse proxy pool entries from JSON string or list of dicts/URLs safely."""
    data = raw_pool
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return ()
        try:
            data = json.loads(text)
        except ValueError:
            return ()
    if not isinstance(data, (list, tuple)):
        return ()

    entries: list[ProxyPoolEntry] = []
    for idx, item in enumerate(data):
        if isinstance(item, str):
            raw_url = item.strip()
            if not raw_url:
                continue
            url = raw_url if "://" in raw_url else f"http://{raw_url}"
            entries.append(ProxyPoolEntry(name=f"proxy-{idx + 1}", url=url, weight=1, enabled=True))
        elif isinstance(item, dict):
            raw_url = str(item.get("url") or "").strip()
            if not raw_url:
                continue
            url = raw_url if "://" in raw_url else f"http://{raw_url}"
            name = str(item.get("name") or f"proxy-{idx + 1}").strip() or f"proxy-{idx + 1}"
            weight = max(1, _parse_int(item.get("weight"), 1))
            enabled = _parse_bool(item.get("enabled"), True)
            entries.append(ProxyPoolEntry(name=name, url=url, weight=weight, enabled=enabled))
    return tuple(entries)


def parse_proxy_url(url: str) -> tuple[str, int]:
    cleaned = url.strip()
    if not cleaned:
        return "", 0
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    parsed = urlparse(cleaned)
    host = parsed.hostname or ""
    if parsed.port is not None:
        port = parsed.port
    elif parsed.scheme in ("socks5", "socks5h", "socks4"):
        port = 1080
    elif parsed.scheme == "https":
        port = 443
    else:
        port = 80
    return host, port


def resolve_proxy(
    raw_url: str,
    candidates: tuple[str, ...] = DEFAULT_PROXY_CANDIDATES,
    fallback: str = DEFAULT_PROXY_FALLBACK,
    *,
    probe: bool = True,
    tcp_probe_fn: Callable[[str, int, float], bool] = tcp_probe,
) -> tuple[bool, str, str, int]:
    spec = (raw_url or "auto").strip()
    low = spec.lower()
    if low in ("none", "direct", "disabled", "off"):
        return False, "", "", 0
    if low != "auto":
        url = spec if "://" in spec else f"http://{spec}"
        host, port = parse_proxy_url(url)
        return True, url, host, port

    if probe:
        for cand in candidates:
            host, port = parse_proxy_url(cand)
            if host and port > 0 and tcp_probe_fn(host, port, 0.25):
                url = cand if "://" in cand else f"http://{cand}"
                return True, url, host, port

    fb = (fallback or DEFAULT_PROXY_FALLBACK).strip()
    if fb.lower() in ("none", "direct", ""):
        return False, "", "", 0
    url = fb if "://" in fb else f"http://{fb}"
    host, port = parse_proxy_url(url)
    return True, url, host, port


def resolve_python_executables(
    root: Path,
    configured_exe: str = "auto",
    configured_windowless: str = "auto",
    *,
    platform: str | None = None,
) -> tuple[Path, Path]:
    """Return `(console_python, windowless_python)` with zero hardcoded user paths."""
    plat = platform or sys.platform
    bundled_dir = root / "runtime" / "python"
    if plat == "win32":
        bundled_py = bundled_dir / "python.exe"
        bundled_pyw = bundled_dir / "pythonw.exe"
    else:
        bundled_py = (
            bundled_dir / "bin" / "python3"
            if (bundled_dir / "bin" / "python3").is_file()
            else bundled_dir / "python3"
        )
        bundled_pyw = bundled_py

    # 1. Resolve console python
    if configured_exe and configured_exe.strip().lower() != "auto":
        py_exe = expand_path(configured_exe, root)
    elif bundled_py.is_file():
        py_exe = bundled_py.resolve()
    else:
        curr = Path(sys.executable).resolve()
        if plat == "win32" and curr.name.lower() == "pythonw.exe" and (curr.parent / "python.exe").is_file():
            py_exe = (curr.parent / "python.exe").resolve()
        elif curr.is_file():
            py_exe = curr
        else:
            found = shutil.which("python3") or shutil.which("python")
            py_exe = Path(found).resolve() if found else curr

    # 2. Resolve windowless python (pythonw.exe on Windows, console python on POSIX)
    if configured_windowless and configured_windowless.strip().lower() != "auto":
        pyw_exe = expand_path(configured_windowless, root)
    elif plat != "win32":
        pyw_exe = py_exe
    elif bundled_pyw.is_file():
        pyw_exe = bundled_pyw.resolve()
    elif bundled_py.is_file():
        pyw_exe = bundled_py.resolve()
    else:
        sibling_pyw = py_exe.parent / "pythonw.exe"
        if sibling_pyw.is_file():
            pyw_exe = sibling_pyw.resolve()
        else:
            found_pyw = shutil.which("pythonw")
            pyw_exe = Path(found_pyw).resolve() if found_pyw else py_exe

    return py_exe, pyw_exe


def discover_lab_exe(root: Path, configured: str = "auto", *, platform: str | None = None) -> Path | None:
    spec = (configured or "auto").strip()
    if spec.lower() in ("none", "disabled", "off", ""):
        return None
    if spec.lower() != "auto":
        p = expand_path(spec, root)
        return p if p.is_file() else p

    plat = platform or sys.platform
    if plat == "darwin":
        candidates = (
            root / "app" / "Antigravity Lab.app" / "Contents" / "MacOS" / "Antigravity Lab",
            Path("/Applications/Antigravity Lab.app/Contents/MacOS/Antigravity Lab"),
            Path.home() / "Applications" / "Antigravity Lab.app" / "Contents" / "MacOS" / "Antigravity Lab",
        )
    elif plat != "win32":
        which_lab = shutil.which("antigravity-lab")
        candidates = (
            root / "app" / "Antigravity Lab" / "antigravity-lab",
            root / "Antigravity Lab" / "antigravity-lab",
            Path.home() / ".local" / "bin" / "antigravity-lab",
            *(tuple([Path(which_lab)]) if which_lab else ()),
        )
    else:
        candidates = (
            root / "app" / "Antigravity Lab" / "Antigravity Lab.exe",
            root / "Antigravity Lab" / "Antigravity Lab.exe",
            root.parent / "agy-lab" / "app" / "Antigravity Lab" / "Antigravity Lab.exe",
        )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def resolve_lab_appdata(
    root: Path,
    configured: str = "auto",
    *,
    platform: str | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    spec = (configured or "auto").strip()
    if spec.lower() != "auto" and spec:
        return expand_path(spec, root)
    plat = platform or sys.platform
    environ = os.environ if env is None else env
    if plat == "darwin":
        return (Path.home() / "Library" / "Application Support" / "AGY Lab").resolve()
    if plat != "win32":
        xdg = environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(os.path.expanduser(xdg)) if xdg else (Path.home() / ".config")
        return (base / "AGY Lab").resolve()
    appdata = environ.get("APPDATA", "").strip()
    if appdata:
        return (Path(appdata) / "AGY Lab").resolve()
    return (Path.home() / "AppData" / "Roaming" / "AGY Lab").resolve()


def resolve_orig_gemini_dir(root: Path, configured: str = "auto") -> Path:
    spec = (configured or "auto").strip()
    if spec.lower() != "auto" and spec:
        return expand_path(spec, root)
    return (Path.home() / ".gemini").resolve()


def default_mutex_name(relay_port: int, configured: str = "") -> str:
    cleaned = (configured or "").strip()
    if cleaned:
        return cleaned
    if relay_port == DEFAULT_RELAY_PORT:
        return LEGACY_DEFAULT_MUTEX
    return f"Local\\WebQuotaWatchdogMutex_{relay_port}"


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p]
    k32.CreateEventW.restype = ctypes.c_void_p
    k32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_wchar_p]
    k32.OpenEventW.restype = ctypes.c_void_p
    k32.SetEvent.argtypes = [ctypes.c_void_p]
    k32.SetEvent.restype = ctypes.c_bool
    k32.ResetEvent.argtypes = [ctypes.c_void_p]
    k32.ResetEvent.restype = ctypes.c_bool
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    k32.ReleaseMutex.restype = ctypes.c_bool
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_bool
    return k32


def merge_no_proxy(
    existing: str | None,
    required: tuple[str, ...] = ("127.0.0.1", "localhost"),
) -> str:
    """Merge loopback bypass entries into an existing NO_PROXY value without duplicates."""
    out: list[str] = []
    seen: set[str] = set()
    for part in str(existing or "").split(","):
        item = part.strip()
        if not item:
            continue
        key = item.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    for req in required:
        item = str(req or "").strip()
        if not item:
            continue
        key = item.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return ",".join(out)


def apply_merged_no_proxy(
    env: dict[str, str],
    required: tuple[str, ...] = ("127.0.0.1", "localhost"),
) -> dict[str, str]:
    """Preserve user NO_PROXY/no_proxy entries (e.g. Tailscale/Clash) while ensuring loopback bypass."""
    existing_parts: list[str] = []
    has_lower = False
    for k, v in list(env.items()):
        if k.lower() == "no_proxy":
            if k == "no_proxy":
                has_lower = True
            if str(v or "").strip():
                existing_parts.append(str(v))
    merged = merge_no_proxy(",".join(existing_parts), required=required)
    env["NO_PROXY"] = merged
    if has_lower or sys.platform != "win32":
        env["no_proxy"] = merged
    return env


def gateway_exit_event_name(port: int) -> str:
    return f"Local\\AgyGeminiGatewayExit_{int(port)}"


def relay_exit_event_name(port: int) -> str:
    return f"Local\\AgyGeminiRelayExit_{int(port)}"


def watchdog_exit_event_name(mutex_name: str) -> str:
    digest = hashlib.sha256((mutex_name or LEGACY_DEFAULT_MUTEX).encode("utf-8")).hexdigest()[:12]
    return f"Local\\AgyGeminiWatchdogExit_{digest}"


def signal_named_exit_event(event_name: str) -> bool:
    """Signal a running process listening on a Windows named kernel event to exit gracefully."""
    if sys.platform != "win32" or not event_name:
        return False
    EVENT_MODIFY_STATE = 0x0002
    k32 = _kernel32()
    handle = k32.OpenEventW(EVENT_MODIFY_STATE, False, event_name)
    if not handle:
        return False
    try:
        return bool(k32.SetEvent(handle))
    finally:
        k32.CloseHandle(handle)


def start_named_exit_event_watcher(
    event_name: str,
    on_signal: Callable[[], None],
) -> threading.Thread | None:
    """Start a daemon thread waiting on a Windows named kernel event for graceful exit."""
    if sys.platform != "win32" or not event_name:
        return None

    def _watch() -> None:
        k32 = _kernel32()
        handle = k32.CreateEventW(None, True, False, event_name)
        if not handle:
            return
        try:
            k32.ResetEvent(handle)
            rc = k32.WaitForSingleObject(handle, 0xFFFFFFFF)
            if rc == 0:
                on_signal()
        finally:
            k32.CloseHandle(handle)

    thread = threading.Thread(target=_watch, name=f"exit-event-{event_name[-16:]}", daemon=True)
    thread.start()
    return thread


class _PosixMutexHandle:
    """File-descriptor backed advisory lock handle for POSIX (`fcntl.flock`)."""

    def __init__(self, fd: int, path: Path, name: str) -> None:
        self.fd = fd
        self.path = path
        self.name = name


def _posix_lock_path(mutex_name: str) -> Path:
    safe = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in mutex_name)[:48] or "mutex"
    digest = hashlib.sha256(mutex_name.encode("utf-8")).hexdigest()[:12]
    lock_dir = Path(tempfile.gettempdir()) / "webquota-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"{safe}_{digest}.lock"


def _posix_try_flock(mutex_name: str) -> _PosixMutexHandle | None:
    if fcntl is None or not mutex_name:
        return None
    lock_path = _posix_lock_path(mutex_name)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass
    return _PosixMutexHandle(fd=fd, path=lock_path, name=mutex_name)


def _posix_release_flock(handle: Any) -> None:
    if not isinstance(handle, _PosixMutexHandle) or handle.fd < 0:
        return
    fd = handle.fd
    handle.fd = -1
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
    try:
        os.close(fd)
    except OSError:
        pass


def acquire_single_instance_mutex(mutex_name: str):
    """Non-blocking cross-platform single-instance mutex (`CreateMutexW` on Windows, `fcntl.flock` on POSIX)."""
    if not mutex_name:
        return object()
    if sys.platform != "win32":
        return _posix_try_flock(mutex_name)
    kernel32 = _kernel32()
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    if not handle:
        return None
    err = ctypes.get_last_error()
    if err == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def release_mutex(handle) -> None:
    """Release a handle returned by `acquire_single_instance_mutex`."""
    if not handle:
        return
    if sys.platform != "win32":
        _posix_release_flock(handle)
        return
    try:
        kernel32 = _kernel32()
        kernel32.CloseHandle(handle)
    except Exception:
        pass


def is_mutex_held(mutex_name: str) -> bool:
    """Non-blocking sub-millisecond check whether a single-instance mutex is already held."""
    if not mutex_name:
        return False
    if sys.platform != "win32":
        if fcntl is None:
            return False
        probe = _posix_try_flock(mutex_name)
        if probe is None:
            return True
        _posix_release_flock(probe)
        return False
    kernel32 = _kernel32()
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    if not handle:
        return False
    err = ctypes.get_last_error()
    kernel32.CloseHandle(handle)
    return err == 183  # ERROR_ALREADY_EXISTS


def acquire_lock_mutex(mutex_name: str, wait_ms: int = 35000):
    """Acquire ownership of a cross-process mutex, waiting up to wait_ms."""
    if not mutex_name:
        return object()
    if sys.platform != "win32":
        if fcntl is None:
            return object()
        deadline = time.monotonic() + (max(0, int(wait_ms)) / 1000.0)
        while True:
            handle = _posix_try_flock(mutex_name)
            if handle is not None:
                return handle
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
    kernel32 = _kernel32()
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    if not handle:
        return None
    wait_res = kernel32.WaitForSingleObject(handle, max(0, int(wait_ms)))
    if wait_res in (0x00000000, 0x00000080):  # WAIT_OBJECT_0 or WAIT_ABANDONED
        return handle
    kernel32.CloseHandle(handle)
    return None


def release_lock_mutex(handle) -> None:
    """Release ownership and close a mutex obtained via acquire_lock_mutex."""
    if not handle:
        return
    if sys.platform != "win32":
        _posix_release_flock(handle)
        return
    try:
        kernel32 = _kernel32()
        kernel32.ReleaseMutex(handle)
        kernel32.CloseHandle(handle)
    except Exception:
        pass


def ensure_secrets(root: Path) -> dict[str, Any]:
    """Idempotently bootstrap missing secret files without ever overwriting or returning values."""
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    created: list[str] = []

    api_key_path = root / "api-key.txt"
    if not api_key_path.is_file() or not api_key_path.read_text(encoding="utf-8", errors="ignore").strip():
        api_key_path.write_text(f"sk-wq-{secrets.token_urlsafe(32)}\n", encoding="utf-8")
        created.append("api-key.txt")

    admin_token_path = root / "admin-token.txt"
    if not admin_token_path.is_file() or not admin_token_path.read_text(encoding="utf-8", errors="ignore").strip():
        admin_token_path.write_text(f"{secrets.token_hex(16)}\n", encoding="utf-8")
        created.append("admin-token.txt")

    return {
        "ok": True,
        "root": str(root),
        "api_key_ready": api_key_path.is_file(),
        "admin_token_ready": admin_token_path.is_file(),
        "created": created,
    }


def load_sibling_module(filename: str, mod_name: str, tools_dir: Path | None = None):
    """Safely load a sibling .py script even when imported via importlib or hyphenated names."""
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    base = Path(tools_dir).resolve() if tools_dir is not None else Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(mod_name, base / filename)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {filename} from {base}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_bool_strict(value: Any) -> tuple[bool, bool]:
    """Return `(parsed_bool, is_valid)` strictly rejecting unknown strings/types."""
    if isinstance(value, bool):
        return value, True
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True, True
        if low in ("0", "false", "no", "off"):
            return False, True
    return False, False


def clear_policy_cache() -> None:
    """Clear cached last-valid relay_policy snapshots (primarily for unit tests)."""
    with _LAST_VALID_POLICY_LOCK:
        _LAST_VALID_POLICIES.clear()


@dataclass
class RelayPolicySettings:
    budget_mode: str = "off"
    overflow_mode: str = "window"
    guard_mode: str = "observe"
    anchor: bool = False
    source: str = "default"
    rejected_invalid: bool = False
    invalid_fields: tuple[str, ...] = ()


def _policy_cache_key(root: Path, cfg_file: Path | None) -> str:
    return f"{root.resolve()}|{cfg_file.resolve() if cfg_file else ''}"


def resolve_relay_policy(
    raw_policy: Any,
    environ: dict[str, str],
    *,
    root: Path,
    cfg_file: Path | None,
    file_loaded: bool = False,
    parse_error: bool = False,
    last_valid: RelayPolicySettings | None = None,
) -> RelayPolicySettings:
    """Validate and resolve `relay_policy` with fail-closed fallback to last valid config.

    Never includes raw config values in `source` or `invalid_fields` so secrets/content never leak.
    """
    cache_key = _policy_cache_key(root, cfg_file)
    if last_valid is None:
        with _LAST_VALID_POLICY_LOCK:
            last_valid = _LAST_VALID_POLICIES.get(cache_key)
    fallback = last_valid or RelayPolicySettings(source="default")

    if parse_error:
        return RelayPolicySettings(
            budget_mode=fallback.budget_mode,
            overflow_mode=fallback.overflow_mode,
            guard_mode=fallback.guard_mode,
            anchor=fallback.anchor,
            source=f"retained:{fallback.source}",
            rejected_invalid=True,
            invalid_fields=("config_json",),
        )

    invalid_fields: list[str] = []
    sources: list[str] = []

    if raw_policy is not None and not isinstance(raw_policy, dict):
        invalid_fields.append("relay_policy")
        policy_dict: dict[str, Any] = {}
    else:
        policy_dict = dict(raw_policy) if isinstance(raw_policy, dict) else {}
        unknown_keys = sorted(str(k) for k in policy_dict.keys() if k not in RELAY_POLICY_ALLOWED_KEYS)
        for uk in unknown_keys:
            invalid_fields.append(f"unknown:{uk}")
        if file_loaded and policy_dict:
            sources.append(f"file:{cfg_file.name}" if cfg_file else "file")

    env_map = {
        "budget_mode": "WEBQUOTA_RELAY_BUDGET_MODE",
        "overflow_mode": "WEBQUOTA_RELAY_OVERFLOW_MODE",
        "guard_mode": "WEBQUOTA_RELAY_GUARD_MODE",
        "anchor": "WEBQUOTA_RELAY_ANCHOR",
    }

    def pick(field_name: str, default_val: Any):
        env_key = env_map[field_name]
        if env_key in environ and str(environ[env_key]).strip() != "":
            if f"env:{env_key}" not in sources:
                sources.append(f"env:{env_key}")
            return environ[env_key], True
        if field_name in policy_dict:
            return policy_dict[field_name], True
        return default_val, False

    raw_budget, _ = pick("budget_mode", "off")
    if isinstance(raw_budget, str) and raw_budget.strip().lower() in VALID_BUDGET_MODES:
        budget_mode = raw_budget.strip().lower()
    else:
        budget_mode = fallback.budget_mode
        invalid_fields.append("budget_mode")

    raw_overflow, _ = pick("overflow_mode", "window")
    if isinstance(raw_overflow, str) and raw_overflow.strip().lower() in VALID_OVERFLOW_MODES:
        overflow_mode = raw_overflow.strip().lower()
    else:
        overflow_mode = fallback.overflow_mode
        invalid_fields.append("overflow_mode")

    raw_guard, _ = pick("guard_mode", "observe")
    if isinstance(raw_guard, str) and raw_guard.strip().lower() in VALID_GUARD_MODES:
        guard_mode = raw_guard.strip().lower()
    else:
        guard_mode = fallback.guard_mode
        invalid_fields.append("guard_mode")

    raw_anchor, _ = pick("anchor", False)
    parsed_anchor, anchor_ok = _parse_bool_strict(raw_anchor)
    if anchor_ok:
        anchor = parsed_anchor
    else:
        anchor = fallback.anchor
        invalid_fields.append("anchor")

    if invalid_fields:
        return RelayPolicySettings(
            budget_mode=fallback.budget_mode,
            overflow_mode=fallback.overflow_mode,
            guard_mode=fallback.guard_mode,
            anchor=fallback.anchor,
            source=f"retained:{fallback.source}",
            rejected_invalid=True,
            invalid_fields=tuple(invalid_fields),
        )

    eff_source = "+".join(sources) if sources else "default"
    valid_policy = RelayPolicySettings(
        budget_mode=budget_mode,
        overflow_mode=overflow_mode,
        guard_mode=guard_mode,
        anchor=anchor,
        source=eff_source,
        rejected_invalid=False,
        invalid_fields=(),
    )
    with _LAST_VALID_POLICY_LOCK:
        _LAST_VALID_POLICIES[cache_key] = valid_policy
    return valid_policy


@dataclass
class GatewaySettings:
    host: str = DEFAULT_GATEWAY_HOST
    port: int = DEFAULT_GATEWAY_PORT
    exe: Path = field(default_factory=lambda: default_root() / default_gateway_exe_name())
    db_path: Path = field(default_factory=lambda: default_root() / "data" / "gemini.db")
    config_file: Path | None = None
    extra_args: tuple[str, ...] = ()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


@dataclass
class RelaySettings:
    host: str = DEFAULT_RELAY_HOST
    port: int = DEFAULT_RELAY_PORT
    context_length: int = DEFAULT_CONTEXT_LENGTH
    max_inline_prompt_bytes: int = DEFAULT_MAX_INLINE_PROMPT_BYTES
    allowed_routes: tuple[str, ...] = DEFAULT_RELAY_ALLOWED_ROUTES
    observability_log_path: Path = field(default_factory=lambda: default_root() / "relay-observe.jsonl")
    observability_max_bytes: int = DEFAULT_OBSERVE_LOG_MAX_BYTES
    observability_backup_count: int = DEFAULT_OBSERVE_LOG_BACKUPS
    observability_retention_days: int = DEFAULT_OBSERVE_LOG_RETENTION_DAYS
    budget_c_read_bytes: int = DEFAULT_BUDGET_C_READ_BYTES
    budget_reserve_bytes: int = DEFAULT_BUDGET_RESERVE_BYTES
    budget_inline_target_bytes: int = DEFAULT_BUDGET_INLINE_TARGET_BYTES
    enable_overflow_400: bool = False
    guard_prelude_ms: float = 250.0
    guard_content_ms: float = 180.0
    guard_max_readers: int = 8
    cite_strip_enabled: bool = True
    drop_late_reasoning_enabled: bool = True
    client_auth_token: str = ""
    allow_unauthenticated_lan: bool = False
    max_request_body_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES
    max_relay_attempts: int = 2

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def openai_base_url(self) -> str:
        return f"{self.base_url}/v1"

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"

    @property
    def health_url(self) -> str:
        return f"{self.base_url}/_relay/health"


@dataclass
class ProxySettings:
    enabled: bool = True
    url: str = DEFAULT_PROXY_FALLBACK
    host: str = "127.0.0.1"
    port: int = 7897
    pool: tuple[ProxyPoolEntry, ...] = ()
    strict_binding: bool = False


@dataclass
class PythonSettings:
    executable: Path = field(default_factory=lambda: Path(sys.executable))
    windowless: Path = field(default_factory=lambda: Path(sys.executable))


@dataclass
class WatchdogSettings:
    enabled: bool = True
    interval_sec: float = 10.0
    restart_cooldown_sec: float = 15.0
    proxy_reset_debounce_sec: float = 20.0
    mutex_name: str = LEGACY_DEFAULT_MUTEX
    maintenance_lock_path: Path = field(default_factory=lambda: default_root() / "maintenance.lock")
    failure_threshold: int = 1
    max_restarts_per_window: int = 2
    restart_window_sec: float = 600.0


@dataclass
class LabSettings:
    enabled: bool = True
    exe: Path | None = None
    appdata_dir: Path = field(default_factory=lambda: resolve_lab_appdata(default_root()))
    orig_gemini_dir: Path = field(default_factory=lambda: Path.home() / ".gemini")
    extra_args: tuple[str, ...] = ("--remote-debugging-port=0",)
    open_admin_panel_when_no_accounts: bool = True


@dataclass
class StackConfig:
    root: Path
    config_path: Path | None
    gateway: GatewaySettings
    relay: RelaySettings
    proxy: ProxySettings
    python: PythonSettings
    watchdog: WatchdogSettings
    lab: LabSettings
    relay_policy: RelayPolicySettings = field(default_factory=RelayPolicySettings)
    config_source: str = "default"

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "config_path": str(self.config_path) if self.config_path else None,
            "config_source": self.config_source,
            "gateway": {
                "host": self.gateway.host,
                "port": self.gateway.port,
                "base_url": self.gateway.base_url,
                "exe": str(self.gateway.exe),
                "exe_exists": self.gateway.exe.is_file(),
                "db_path": str(self.gateway.db_path),
                "config_file": str(self.gateway.config_file) if self.gateway.config_file else None,
                "extra_args": list(self.gateway.extra_args),
            },
            "relay": {
                "host": self.relay.host,
                "port": self.relay.port,
                "base_url": self.relay.base_url,
                "openai_base_url": self.relay.openai_base_url,
                "mcp_url": self.relay.mcp_url,
                "health_url": self.relay.health_url,
                "context_length": self.relay.context_length,
                "max_inline_prompt_bytes": self.relay.max_inline_prompt_bytes,
                "allowed_routes": list(self.relay.allowed_routes),
                "observability_log_path": str(self.relay.observability_log_path),
                "budget_c_read_bytes": self.relay.budget_c_read_bytes,
                "budget_reserve_bytes": self.relay.budget_reserve_bytes,
                "budget_inline_target_bytes": self.relay.budget_inline_target_bytes,
                "enable_overflow_400": self.relay.enable_overflow_400,
                "cite_strip_enabled": self.relay.cite_strip_enabled,
                "drop_late_reasoning_enabled": self.relay.drop_late_reasoning_enabled,
                "client_auth_configured": bool(self.relay.client_auth_token),
                "allow_unauthenticated_lan": self.relay.allow_unauthenticated_lan,
                "max_request_body_bytes": self.relay.max_request_body_bytes,
                "max_relay_attempts": self.relay.max_relay_attempts,
            },
            "relay_policy": {
                "budget_mode": self.relay_policy.budget_mode,
                "overflow_mode": self.relay_policy.overflow_mode,
                "guard_mode": self.relay_policy.guard_mode,
                "anchor": self.relay_policy.anchor,
                "source": self.relay_policy.source,
                "rejected_invalid": self.relay_policy.rejected_invalid,
                "invalid_fields": list(self.relay_policy.invalid_fields),
            },
            "proxy": {
                "enabled": self.proxy.enabled,
                "url": redact_proxy_url(self.proxy.url),
                "host": self.proxy.host,
                "port": self.proxy.port,
                "strict_binding": self.proxy.strict_binding,
                "pool": [
                    {
                        "name": entry.name,
                        "url": redact_proxy_url(entry.url),
                        "host": entry.host,
                        "port": entry.port,
                        "weight": entry.weight,
                        "enabled": entry.enabled,
                    }
                    for entry in self.proxy.pool
                ],
            },
            "python": {
                "executable": str(self.python.executable),
                "windowless": str(self.python.windowless),
            },
            "watchdog": {
                "enabled": self.watchdog.enabled,
                "interval_sec": self.watchdog.interval_sec,
                "restart_cooldown_sec": self.watchdog.restart_cooldown_sec,
                "proxy_reset_debounce_sec": self.watchdog.proxy_reset_debounce_sec,
                "mutex_name": self.watchdog.mutex_name,
                "maintenance_lock_path": str(self.watchdog.maintenance_lock_path),
                "failure_threshold": self.watchdog.failure_threshold,
                "max_restarts_per_window": self.watchdog.max_restarts_per_window,
                "restart_window_sec": self.watchdog.restart_window_sec,
            },
            "lab": {
                "enabled": self.lab.enabled,
                "exe": str(self.lab.exe) if self.lab.exe else None,
                "exe_exists": bool(self.lab.exe and self.lab.exe.is_file()),
                "appdata_dir": str(self.lab.appdata_dir),
                "orig_gemini_dir": str(self.lab.orig_gemini_dir),
                "extra_args": list(self.lab.extra_args),
                "open_admin_panel_when_no_accounts": self.lab.open_admin_panel_when_no_accounts,
            },
        }


def read_hot_budget_c_read_bytes(
    config_path: Path | None,
    *,
    env: dict[str, str] | None = None,
    fallback: int = DEFAULT_BUDGET_C_READ_BYTES,
) -> int:
    """Safely read `relay.budget_c_read_bytes` for hot calibration updates (e.g. Ultra 300KB/500KB).

    Resolution priority: WEBQUOTA_BUDGET_C_READ_BYTES > stack-config.json > fallback.
    Fails closed to `fallback` on any missing file, parse error, or invalid value.
    """
    environ = os.environ if env is None else env
    env_val = environ.get("WEBQUOTA_BUDGET_C_READ_BYTES")
    if env_val is not None and str(env_val).strip() != "":
        parsed_env = _parse_int(env_val, -1)
        if parsed_env >= 1024:
            return parsed_env

    if config_path is not None:
        try:
            p = Path(config_path)
            if p.is_file():
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("relay"), dict):
                    raw_val = loaded["relay"].get("budget_c_read_bytes")
                    parsed_file = _parse_int(raw_val, -1)
                    if parsed_file >= 1024:
                        return parsed_file
        except (OSError, UnicodeDecodeError, ValueError):
            pass

    return max(1024, int(fallback))


def load_stack_config(
    *,
    root: str | Path | None = None,
    config_path: str | Path | None = None,
    env: dict[str, str] | None = None,
    probe_proxy: bool = True,
    tcp_probe_fn: Callable[[str, int, float], bool] = tcp_probe,
) -> StackConfig:
    environ = os.environ if env is None else env

    if root is not None:
        resolved_root = Path(os.path.expanduser(os.path.expandvars(str(root)))).resolve()
    elif environ.get("WEBQUOTA_ROOT", "").strip():
        resolved_root = Path(os.path.expanduser(os.path.expandvars(environ["WEBQUOTA_ROOT"].strip()))).resolve()
    else:
        resolved_root = Path(__file__).resolve().parents[1]

    cfg_file: Path | None = None
    if config_path is not None:
        cfg_file = expand_path(config_path, resolved_root)
    elif environ.get("WEBQUOTA_CONFIG", "").strip():
        cfg_file = expand_path(environ["WEBQUOTA_CONFIG"].strip(), resolved_root)
    else:
        candidate = resolved_root / "stack-config.json"
        if candidate.is_file():
            cfg_file = candidate.resolve()

    raw: dict[str, Any] = {}
    file_loaded = False
    parse_error = False
    if cfg_file is not None and cfg_file.is_file():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
                file_loaded = True
            else:
                parse_error = True
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            parse_error = True

    gw_raw = raw.get("gateway") if isinstance(raw.get("gateway"), dict) else {}
    rl_raw = raw.get("relay") if isinstance(raw.get("relay"), dict) else {}
    px_raw = raw.get("proxy") if isinstance(raw.get("proxy"), dict) else {}
    py_raw = raw.get("python") if isinstance(raw.get("python"), dict) else {}
    wd_raw = raw.get("watchdog") if isinstance(raw.get("watchdog"), dict) else {}
    lb_raw = raw.get("lab") if isinstance(raw.get("lab"), dict) else {}

    # Gateway
    gw_host = (environ.get("WEBQUOTA_GATEWAY_HOST") or gw_raw.get("host") or DEFAULT_GATEWAY_HOST).strip()
    gw_port = _parse_int(environ.get("WEBQUOTA_GATEWAY_PORT") or gw_raw.get("port"), DEFAULT_GATEWAY_PORT)
    gw_exe_spec = environ.get("WEBQUOTA_GATEWAY_EXE") or gw_raw.get("exe") or ""
    gw_db_spec = environ.get("WEBQUOTA_DB_PATH") or gw_raw.get("db_path") or "data/gemini.db"
    gw_cfg_spec = (environ.get("WEBQUOTA_GATEWAY_CONFIG") or gw_raw.get("config_file") or "").strip()
    if gw_cfg_spec:
        gw_cfg_file: Path | None = expand_path(gw_cfg_spec, resolved_root)
    else:
        default_gw_cfg = resolved_root / "config.json"
        gw_cfg_file = default_gw_cfg.resolve() if default_gw_cfg.is_file() else None
    gw_extra = tuple(str(x) for x in (gw_raw.get("extra_args") or ()) if str(x))
    gateway = GatewaySettings(
        host=gw_host,
        port=gw_port,
        exe=resolve_gateway_exe(resolved_root, gw_exe_spec),
        db_path=expand_path(gw_db_spec, resolved_root),
        config_file=gw_cfg_file,
        extra_args=gw_extra,
    )

    # Relay
    rl_host = (environ.get("WEBQUOTA_RELAY_HOST") or rl_raw.get("host") or DEFAULT_RELAY_HOST).strip()
    rl_port = _parse_int(environ.get("WEBQUOTA_RELAY_PORT") or rl_raw.get("port"), DEFAULT_RELAY_PORT)
    ctx_len = _parse_int(environ.get("WEBQUOTA_CONTEXT_LENGTH") or rl_raw.get("context_length"), DEFAULT_CONTEXT_LENGTH)
    max_inline = _parse_int(
        environ.get("WEBQUOTA_MAX_INLINE_PROMPT_BYTES") or rl_raw.get("max_inline_prompt_bytes"),
        DEFAULT_MAX_INLINE_PROMPT_BYTES,
    )
    raw_routes = rl_raw.get("allowed_routes")
    if isinstance(raw_routes, list) and raw_routes:
        cleaned_routes = tuple(
            str(r).strip()
            for r in raw_routes
            if isinstance(r, str) and str(r).strip() and "/admin" not in str(r).lower()
        )
        allowed_routes = cleaned_routes or DEFAULT_RELAY_ALLOWED_ROUTES
    else:
        allowed_routes = DEFAULT_RELAY_ALLOWED_ROUTES
    obs_log_spec = (environ.get("WEBQUOTA_OBSERVE_LOG") or rl_raw.get("observability_log_path") or "relay-observe.jsonl").strip()
    obs_max_bytes = max(
        1024,
        _parse_int(rl_raw.get("observability_max_bytes"), DEFAULT_OBSERVE_LOG_MAX_BYTES),
    )
    obs_backups = max(
        1,
        _parse_int(rl_raw.get("observability_backup_count"), DEFAULT_OBSERVE_LOG_BACKUPS),
    )
    obs_retention = max(
        1,
        _parse_int(rl_raw.get("observability_retention_days"), DEFAULT_OBSERVE_LOG_RETENTION_DAYS),
    )
    budget_c_read = max(
        1024,
        _parse_int(
            environ.get("WEBQUOTA_BUDGET_C_READ_BYTES") or rl_raw.get("budget_c_read_bytes"),
            DEFAULT_BUDGET_C_READ_BYTES,
        ),
    )
    budget_reserve = max(
        DEFAULT_BUDGET_RESERVE_BYTES,
        _parse_int(
            environ.get("WEBQUOTA_BUDGET_RESERVE_BYTES") or rl_raw.get("budget_reserve_bytes"),
            DEFAULT_BUDGET_RESERVE_BYTES,
        ),
    )
    budget_inline_target = min(
        DEFAULT_BUDGET_INLINE_TARGET_BYTES,
        max(
            1024,
            _parse_int(
                environ.get("WEBQUOTA_BUDGET_INLINE_TARGET_BYTES") or rl_raw.get("budget_inline_target_bytes"),
                DEFAULT_BUDGET_INLINE_TARGET_BYTES,
            ),
        ),
    )
    enable_overflow_400 = _parse_bool(
        environ.get("WEBQUOTA_ENABLE_OVERFLOW_400"),
        _parse_bool(rl_raw.get("enable_overflow_400"), False),
    )
    guard_prelude_ms = max(
        50.0,
        min(
            250.0,
            _parse_float(environ.get("WEBQUOTA_GUARD_PRELUDE_MS") or rl_raw.get("guard_prelude_ms"), 250.0),
        ),
    )
    guard_content_ms = max(
        20.0,
        min(
            180.0,
            _parse_float(environ.get("WEBQUOTA_GUARD_CONTENT_MS") or rl_raw.get("guard_content_ms"), 180.0),
        ),
    )
    guard_max_readers = max(
        1,
        min(
            64,
            _parse_int(environ.get("WEBQUOTA_GUARD_MAX_READERS") or rl_raw.get("guard_max_readers"), 8),
        ),
    )
    cite_strip_enabled = _parse_bool(
        environ.get("WEBQUOTA_CITE_STRIP_ENABLED"),
        _parse_bool(rl_raw.get("cite_strip_enabled"), True),
    )
    drop_late_reasoning_enabled = _parse_bool(
        environ.get("WEBQUOTA_DROP_LATE_REASONING_ENABLED"),
        _parse_bool(rl_raw.get("drop_late_reasoning_enabled"), True),
    )
    client_auth_token = (
        environ.get("WEBQUOTA_RELAY_TOKEN")
        or rl_raw.get("client_auth_token")
        or ""
    ).strip()
    allow_unauthenticated_lan = _parse_bool(
        environ.get("WEBQUOTA_ALLOW_UNAUTHENTICATED_LAN"),
        _parse_bool(rl_raw.get("allow_unauthenticated_lan"), False),
    )
    max_request_body_bytes = max(
        1024,
        _parse_int(
            environ.get("WEBQUOTA_MAX_REQUEST_BODY_BYTES") or rl_raw.get("max_request_body_bytes"),
            DEFAULT_MAX_REQUEST_BODY_BYTES,
        ),
    )
    max_relay_attempts = max(
        1,
        min(
            2,
            _parse_int(
                environ.get("WEBQUOTA_RELAY_MAX_ATTEMPTS") or rl_raw.get("max_relay_attempts"),
                2,
            ),
        ),
    )
    relay = RelaySettings(
        host=rl_host,
        port=rl_port,
        context_length=ctx_len,
        max_inline_prompt_bytes=max_inline,
        allowed_routes=allowed_routes,
        observability_log_path=expand_path(obs_log_spec, resolved_root),
        observability_max_bytes=obs_max_bytes,
        observability_backup_count=obs_backups,
        observability_retention_days=obs_retention,
        budget_c_read_bytes=budget_c_read,
        budget_reserve_bytes=budget_reserve,
        budget_inline_target_bytes=budget_inline_target,
        enable_overflow_400=enable_overflow_400,
        guard_prelude_ms=guard_prelude_ms,
        guard_content_ms=guard_content_ms,
        guard_max_readers=guard_max_readers,
        cite_strip_enabled=cite_strip_enabled,
        drop_late_reasoning_enabled=drop_late_reasoning_enabled,
        client_auth_token=client_auth_token,
        allow_unauthenticated_lan=allow_unauthenticated_lan,
        max_request_body_bytes=max_request_body_bytes,
        max_relay_attempts=max_relay_attempts,
    )

    # Relay policy (WO-01: defaults off/window/observe/false, fail-closed retain last valid)
    relay_policy = resolve_relay_policy(
        raw.get("relay_policy"),
        environ,
        root=resolved_root,
        cfg_file=cfg_file,
        file_loaded=file_loaded,
        parse_error=parse_error,
    )

    # Proxy
    px_spec = (environ.get("WEBQUOTA_PROXY_URL") or px_raw.get("url") or "auto").strip()
    raw_cands = px_raw.get("candidates")
    candidates = tuple(str(c) for c in raw_cands) if isinstance(raw_cands, list) and raw_cands else DEFAULT_PROXY_CANDIDATES
    fallback = str(px_raw.get("fallback") or DEFAULT_PROXY_FALLBACK)
    px_enabled, px_url, px_host, px_port = resolve_proxy(
        px_spec,
        candidates=candidates,
        fallback=fallback,
        probe=probe_proxy,
        tcp_probe_fn=tcp_probe_fn,
    )
    env_pool_json = environ.get("WEBQUOTA_PROXY_POOL_JSON", "").strip()
    px_pool = parse_proxy_pool(env_pool_json) if env_pool_json else ()
    if not px_pool and not env_pool_json:
        px_pool = parse_proxy_pool(px_raw.get("pool"))
    elif not px_pool and env_pool_json:
        # Invalid or empty env JSON safely falls back to file pool only on JSON parse error
        try:
            parsed_env_pool = json.loads(env_pool_json)
            if not isinstance(parsed_env_pool, list):
                px_pool = parse_proxy_pool(px_raw.get("pool"))
        except ValueError:
            px_pool = parse_proxy_pool(px_raw.get("pool"))
    px_strict = _parse_bool(
        environ.get("WEBQUOTA_PROXY_STRICT_BINDING"),
        _parse_bool(px_raw.get("strict_binding"), False),
    )
    proxy = ProxySettings(
        enabled=px_enabled,
        url=px_url,
        host=px_host,
        port=px_port,
        pool=px_pool,
        strict_binding=px_strict,
    )

    # Python
    py_exe_spec = (environ.get("WEBQUOTA_PYTHON") or py_raw.get("executable") or "auto").strip()
    pyw_spec = (environ.get("WEBQUOTA_PYTHONW") or py_raw.get("windowless") or "auto").strip()
    py_exe, pyw_exe = resolve_python_executables(resolved_root, py_exe_spec, pyw_spec)
    python_cfg = PythonSettings(executable=py_exe, windowless=pyw_exe)

    # Watchdog
    wd_enabled = _parse_bool(environ.get("WEBQUOTA_WATCHDOG_ENABLED"), _parse_bool(wd_raw.get("enabled"), True))
    wd_mutex_raw = (environ.get("WEBQUOTA_WATCHDOG_MUTEX") or wd_raw.get("mutex_name") or "").strip()
    wd_lock_spec = (
        environ.get("WEBQUOTA_MAINTENANCE_LOCK")
        or wd_raw.get("maintenance_lock_path")
        or "maintenance.lock"
    ).strip()
    wd_fail_threshold = max(
        1,
        _parse_int(
            environ.get("WEBQUOTA_WATCHDOG_FAILURE_THRESHOLD")
            or wd_raw.get("failure_threshold"),
            1,
        ),
    )
    wd_max_restarts = max(
        1,
        _parse_int(
            environ.get("WEBQUOTA_WATCHDOG_MAX_RESTARTS")
            or wd_raw.get("max_restarts_per_window"),
            2,
        ),
    )
    wd_restart_window = max(
        1.0,
        _parse_float(
            environ.get("WEBQUOTA_WATCHDOG_RESTART_WINDOW_SEC")
            or wd_raw.get("restart_window_sec"),
            600.0,
        ),
    )
    watchdog = WatchdogSettings(
        enabled=wd_enabled,
        interval_sec=_parse_float(wd_raw.get("interval_sec"), 10.0),
        restart_cooldown_sec=_parse_float(wd_raw.get("restart_cooldown_sec"), 15.0),
        proxy_reset_debounce_sec=_parse_float(wd_raw.get("proxy_reset_debounce_sec"), 20.0),
        mutex_name=default_mutex_name(relay.port, wd_mutex_raw),
        maintenance_lock_path=expand_path(wd_lock_spec, resolved_root),
        failure_threshold=wd_fail_threshold,
        max_restarts_per_window=wd_max_restarts,
        restart_window_sec=wd_restart_window,
    )

    # Lab (optional desktop UI layer)
    lab_enabled = _parse_bool(environ.get("WEBQUOTA_LAB_ENABLED"), _parse_bool(lb_raw.get("enabled"), True))
    lab_exe_spec = (environ.get("WEBQUOTA_LAB_EXE") or lb_raw.get("exe") or "auto").strip()
    lab_appdata_spec = (environ.get("WEBQUOTA_LAB_APPDATA") or lb_raw.get("appdata_dir") or "auto").strip()
    orig_gem_spec = (environ.get("WEBQUOTA_ORIG_GEMINI") or lb_raw.get("orig_gemini_dir") or "auto").strip()
    lab_extra = tuple(str(x) for x in (lb_raw.get("extra_args") if isinstance(lb_raw.get("extra_args"), list) else ["--remote-debugging-port=0"]))
    lab = LabSettings(
        enabled=lab_enabled,
        exe=discover_lab_exe(resolved_root, lab_exe_spec),
        appdata_dir=resolve_lab_appdata(resolved_root, lab_appdata_spec, env=environ),
        orig_gemini_dir=resolve_orig_gemini_dir(resolved_root, orig_gem_spec),
        extra_args=lab_extra,
        open_admin_panel_when_no_accounts=_parse_bool(lb_raw.get("open_admin_panel_when_no_accounts"), True),
    )

    cfg_source = (
        f"file:{cfg_file.name}"
        if (file_loaded and cfg_file is not None)
        else ("invalid_file_retained" if parse_error else "default")
    )
    if any(k.startswith("WEBQUOTA_") and str(v).strip() != "" for k, v in environ.items()):
        cfg_source = f"{cfg_source}+env"

    return StackConfig(
        root=resolved_root,
        config_path=cfg_file,
        gateway=gateway,
        relay=relay,
        proxy=proxy,
        python=python_cfg,
        watchdog=watchdog,
        lab=lab,
        relay_policy=relay_policy,
        config_source=cfg_source,
    )
