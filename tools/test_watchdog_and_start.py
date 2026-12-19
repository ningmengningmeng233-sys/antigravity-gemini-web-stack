"""Unit tests for service-watchdog.py and start-all.py stability guarantees."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


TOOLS_DIR = Path(__file__).resolve().parent


def load_module(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, TOOLS_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeResp:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_watchdog_restarts_down_services_with_cooldown(tmp_path):
    mod = load_module("service-watchdog.py", "service_watchdog_test")
    # Prepare fake executables/scripts
    (tmp_path / "gemini-web2api-go.exe").write_bytes(b"")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "local-relay.py").write_text("", encoding="utf-8")

    spawned: list[list[str]] = []
    clock = [100.0]

    cfg = mod.WatchdogConfig(
        root=tmp_path,
        restart_cooldown_sec=15.0,
        log_path=tmp_path / "watchdog.log",
    )
    dog = mod.ServiceWatchdog(
        cfg,
        http_alive_fn=lambda url: False,
        tcp_alive_fn=lambda h, p: True,
        spawn_fn=lambda cmd, cwd: spawned.append(cmd),
        now_fn=lambda: clock[0],
        admin_token="tok",
    )

    res1 = dog.tick()
    assert "restart_interface" in res1["actions"]
    assert "restart_relay" in res1["actions"]
    assert len(spawned) == 2

    # Within cooldown (5s later): must NOT spam restarts
    clock[0] = 105.0
    res2 = dog.tick()
    assert res2["actions"] == []
    assert len(spawned) == 2

    # After cooldown (20s later): restarts again
    clock[0] = 120.0
    res3 = dog.tick()
    assert "restart_interface" in res3["actions"]
    assert "restart_relay" in res3["actions"]
    assert len(spawned) == 4


def test_watchdog_auto_resets_cooled_proxy_when_7897_alive(tmp_path):
    mod = load_module("service-watchdog.py", "service_watchdog_proxy_test")
    calls: list[tuple[str, str]] = []
    clock = [100.0]

    def fake_open(req, timeout=3.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        calls.append((method, url))
        if url.endswith("/admin/api/proxies"):
            return _FakeResp(200, json.dumps([
                {"id": 1, "enabled": True, "fail_count": 5},
                {"id": 2, "enabled": False, "fail_count": 9},
            ]).encode("utf-8"))
        return _FakeResp(200, b"{}")

    cfg = mod.WatchdogConfig(
        root=tmp_path,
        proxy_reset_debounce_sec=20.0,
        log_path=tmp_path / "watchdog.log",
    )
    dog = mod.ServiceWatchdog(
        cfg,
        http_alive_fn=lambda url: True,
        tcp_alive_fn=lambda h, p: True,
        http_open_fn=fake_open,
        now_fn=lambda: clock[0],
        admin_token="tok",
    )

    res1 = dog.tick()
    assert res1["actions"] == ["reset_proxies:[1]"]
    assert any(m == "POST" and u.endswith("/admin/api/proxies/1/reset") for m, u in calls)
    assert not any("/2/reset" in u for _, u in calls)

    # Debounced within 20s
    clock[0] = 110.0
    res2 = dog.tick()
    assert res2["actions"] == []


def test_watchdog_skips_proxy_reset_when_7897_down(tmp_path):
    mod = load_module("service-watchdog.py", "service_watchdog_noproxy_test")
    calls: list[str] = []

    def fake_open(req, timeout=3.0):
        calls.append(str(req))
        return _FakeResp(200, b"[]")

    cfg = mod.WatchdogConfig(root=tmp_path, log_path=tmp_path / "watchdog.log")
    dog = mod.ServiceWatchdog(
        cfg,
        http_alive_fn=lambda url: True,
        tcp_alive_fn=lambda h, p: False,
        http_open_fn=fake_open,
        admin_token="tok",
    )
    res = dog.tick()
    assert res["proxy_up"] is False
    assert res["actions"] == []
    assert calls == []


def test_watchdog_log_rotation_bounds_size(tmp_path):
    mod = load_module("service-watchdog.py", "service_watchdog_log_test")
    lp = tmp_path / "watchdog.log"
    lp.write_text("X" * 5000 + "\n", encoding="utf-8")
    mod.append_log(lp, "fresh entry", max_bytes=1024)
    txt = lp.read_text(encoding="utf-8")
    assert "fresh entry" in txt
    assert len(txt.encode("utf-8")) < 1024


def test_watchdog_single_instance_mutex_blocks_duplicate():
    mod = load_module("service-watchdog.py", "service_watchdog_mutex_test")
    unique_name = f"Local\\AgyLabWatchdogUnitTest_{id(mod)}"
    h1 = mod.acquire_single_instance_mutex(unique_name)
    assert h1 is not None
    try:
        h2 = mod.acquire_single_instance_mutex(unique_name)
        assert h2 is None
    finally:
        mod.release_mutex(h1)
    # After release, can acquire again cleanly
    h3 = mod.acquire_single_instance_mutex(unique_name)
    assert h3 is not None
    mod.release_mutex(h3)


def test_start_all_skips_edge_when_accounts_healthy_and_starts_watchdog(tmp_path, monkeypatch):
    mod = load_module("start-all.py", "start_all_test")
    log_file = tmp_path / "start-log.txt"
    wd_file = tmp_path / "tools" / "service-watchdog.py"
    wd_file.parent.mkdir(parents=True)
    wd_file.write_text("", encoding="utf-8")
    (tmp_path / "admin-token.txt").write_text("tok", encoding="utf-8")

    spawned: list[list[str]] = []
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "LOG", log_file)
    monkeypatch.setattr(mod, "tcp_alive", lambda h, p, timeout=0.8: True)
    monkeypatch.setattr(mod, "up", lambda url, timeout=2.5: True)
    monkeypatch.setattr(mod, "_reset_tripped_proxies", lambda tok: None)
    monkeypatch.setattr(mod, "_is_watchdog_running", lambda: False)
    monkeypatch.setattr(mod, "_is_lab_running", lambda: True)
    monkeypatch.setattr(mod, "_count_enabled_accounts", lambda: 2)
    monkeypatch.setattr(mod.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd))

    mod.main()

    log_text = log_file.read_text(encoding="utf-8")
    assert "interface=up" in log_text
    assert "relay=up" in log_text
    assert "watchdog=started" in log_text
    assert "lab=running" in log_text
    assert "accounts=2" in log_text
    # Only watchdog spawned; NO Edge browser popup!
    assert len(spawned) == 1
    assert "service-watchdog.py" in spawned[0][1]


def test_start_all_uses_local_relay_health_and_atomic_log_without_temp_files(tmp_path, monkeypatch):
    mod = load_module("start-all.py", "start_all_health_test")
    rc = load_module("runtime_config.py", "runtime_config_health_test")
    cfg = rc.load_stack_config(
        root=tmp_path,
        env={"WEBQUOTA_PROXY_URL": "none", "WEBQUOTA_RELAY_PORT": "18884"},
        probe_proxy=False,
    )
    probed_urls: list[str] = []

    def fake_up(url: str, timeout: float = 2.5) -> bool:
        probed_urls.append(url)
        return True

    monkeypatch.setattr(mod, "up", fake_up)
    monkeypatch.setattr(mod, "_is_watchdog_running", lambda: True)
    monkeypatch.setattr(mod, "_count_enabled_accounts", lambda: 2)

    res = mod.start_stack(cfg, headless=True)
    assert res["ok"] is True
    assert any(u.endswith("/_relay/health") for u in probed_urls)
    assert not any(":18884/v1/models" in u for u in probed_urls)
    log_file = tmp_path / "start-log.txt"
    assert log_file.is_file()
    assert list(tmp_path.glob(".*.tmp")) == []


def test_start_all_concurrent_double_click_serializes_cleanly(tmp_path, monkeypatch):
    import threading
    import time

    mod = load_module("start-all.py", "start_all_race_test")
    rc = load_module("runtime_config.py", "runtime_config_race_test")
    cfg = rc.load_stack_config(
        root=tmp_path,
        env={"WEBQUOTA_PROXY_URL": "none", "WEBQUOTA_RELAY_PORT": "18885"},
        probe_proxy=False,
    )
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "local-relay.py").write_text("", encoding="utf-8")

    state = {"relay_up": False, "spawns": 0, "in_critical": 0, "max_concurrent": 0}
    guard = threading.Lock()

    def fake_up(url: str, timeout: float = 2.5) -> bool:
        if url.endswith("/_relay/health"):
            return state["relay_up"]
        return True

    def fake_popen(cmd, **kw):
        with guard:
            state["in_critical"] += 1
            state["max_concurrent"] = max(state["max_concurrent"], state["in_critical"])
            state["spawns"] += 1
        time.sleep(0.15)
        state["relay_up"] = True
        with guard:
            state["in_critical"] -= 1

    monkeypatch.setattr(mod, "up", fake_up)
    monkeypatch.setattr(mod, "_is_watchdog_running", lambda: True)
    monkeypatch.setattr(mod, "_count_enabled_accounts", lambda: 2)
    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)

    results: list[dict] = []
    t1 = threading.Thread(target=lambda: results.append(mod.start_stack(cfg, headless=True, no_watchdog=True)))
    t2 = threading.Thread(target=lambda: results.append(mod.start_stack(cfg, headless=True, no_watchdog=True)))
    t1.start()
    time.sleep(0.03)
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(results) == 2
    assert all(r["ok"] for r in results)
    assert state["spawns"] == 1
    assert state["max_concurrent"] == 1
    log_lines = (tmp_path / "start-log.txt").read_text(encoding="utf-8").splitlines()
    assert len(log_lines) == 1
    assert log_lines[0].endswith("ready: interface=up, relay=up, watchdog=skipped, lab=skipped, accounts=2")


def test_vbs_launcher_has_no_unlocked_delete_race():
    vbs_path = TOOLS_DIR.parent / "launch-lab.vbs"
    if not vbs_path.exists():
        vbs_path = TOOLS_DIR.parent / "启动反重力Lab.vbs"
    vbs = vbs_path.read_text(encoding="ascii")
    assert "DeleteFile statusFile" not in vbs
    assert "On Error Resume Next" in vbs
