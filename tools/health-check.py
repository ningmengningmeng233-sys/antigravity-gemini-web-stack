"""Fast health verifier for both headless embedded deployments and full AGY Lab mode.

Zero hardcoded user paths, drive letters, or third-party dependencies.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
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
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def tcp_ok(host: str, port: int, timeout: float = 1.0) -> bool:
    if not host or port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _count_lab_processes(image_name: str = "Antigravity Lab.exe") -> int:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
            capture_output=True, text=True, timeout=8, encoding="gbk", errors="replace", creationflags=NO_WINDOW,
        ).stdout or ""
        return sum(1 for line in out.splitlines() if image_name.lower() in line.lower())
    except (OSError, subprocess.SubprocessError):
        return 0


def run_health_checks(stack_cfg=None, *, headless: bool = False) -> dict[str, Any]:
    if stack_cfg is None:
        stack_cfg = _RC.load_stack_config(probe_proxy=True)

    root = stack_cfg.root
    ok_all = True
    checks: list[dict[str, Any]] = []

    def add(name: str, passed: bool, detail: str) -> None:
        nonlocal ok_all
        if not passed:
            ok_all = False
        checks.append({"name": name, "ok": passed, "detail": detail})

    # 1. Local proxy
    if stack_cfg.proxy.enabled:
        p_ok = tcp_ok(stack_cfg.proxy.host, stack_cfg.proxy.port)
        add(
            f"代理 {stack_cfg.proxy.host}:{stack_cfg.proxy.port}",
            p_ok,
            "已连通" if p_ok else "未连通（请检查本机代理软件）",
        )
    else:
        add("代理配置", True, "已配置为直连模式（不走代理）")

    # 2. Gateway + account pool + proxy pool
    try:
        token_file = root / "admin-token.txt"
        token = token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else ""
        req = urllib.request.Request(
            f"{stack_cfg.gateway.base_url}/admin/api/config",
            headers={"Authorization": f"Bearer {token}"},
        )
        with NO_PROXY.open(req, timeout=3) as r:
            cfg = json.loads(r.read().decode("utf-8"))
        inner = cfg.get("config", cfg)
        deploy = cfg.get("deploy", {}) if isinstance(cfg.get("deploy"), dict) else {}
        deploy_host = str(deploy.get("host") or "")
        mt = inner.get("multi_turn")
        cd = inner.get("proxy_cooldown_min")
        wc = inner.get("web_channel")
        ad = inner.get("auto_delete_conversation")
        rph_cap = inner.get("per_ip_rph")
        db_path = stack_cfg.gateway.db_path
        accs: list = []
        proxies: list = []
        if db_path.is_file():
            con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                accs = con.execute("SELECT id, label, status, fail_count FROM accounts WHERE status='enabled'").fetchall()
                proxies = con.execute("SELECT id, enabled, fail_count FROM proxies WHERE enabled=1").fetchall()
            finally:
                con.close()
        acc_ok = len(accs) >= 1 and all(a[3] == 0 for a in accs)
        prx_ok = (not stack_cfg.proxy.enabled) or (len(proxies) >= 1 and all(p[2] < 3 for p in proxies))
        host_ok = (not deploy_host) or (deploy_host in ("127.0.0.1", "localhost", "::1"))
        add(
            f"{stack_cfg.gateway.port} 网页网关",
            host_ok,
            f"host={deploy_host or 'unknown'}, web_channel={wc}, multi_turn={mt}, auto_del={ad}, cooldown={cd}m, rph上限={rph_cap}, 启用账号={len(accs)}, 代理健康={prx_ok}",
        )
        add(
            f"{stack_cfg.gateway.port} 账号池",
            acc_ok,
            ", ".join(f"#{a[0]} {a[1]}(fail={a[3]})" for a in accs) or "无启用账号",
        )
    except Exception as err:
        add(f"{stack_cfg.gateway.port} 网页网关", False, f"不可达: {err}")

    # 3. Relay (/v1/models & /mcp)
    try:
        with NO_PROXY.open(f"{stack_cfg.relay.base_url}/v1/models", timeout=3) as r:
            md = json.loads(r.read().decode("utf-8"))
        neon = next((m for m in md.get("data", []) if m.get("id") == "gemini-4-neon"), None)
        ctx = neon.get("context_length") if neon else None
        vis = neon.get("supports_vision") if neon else None
        add(
            f"{stack_cfg.relay.port} 本机中转",
            ctx == stack_cfg.relay.context_length and vis is True,
            f"模型数={len(md.get('data', []))}, ctx={ctx}, 识图={vis}",
        )
    except Exception as err:
        add(f"{stack_cfg.relay.port} 本机中转", False, f"不可达: {err}")

    try:
        init_body = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "hc", "version": "1"}},
        }).encode("utf-8")
        req = urllib.request.Request(
            stack_cfg.relay.mcp_url,
            data=init_body,
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            method="POST",
        )
        with NO_PROXY.open(req, timeout=4) as r:
            add(f"{stack_cfg.relay.port} 网页版画图/搜索 MCP", r.status == 200, f"HTTP {r.status}")
    except Exception as err:
        add(f"{stack_cfg.relay.port} 网页版画图/搜索 MCP", False, f"不可达: {err}")

    # 4. Watchdog via non-blocking Named Mutex probe (<1ms, zero PowerShell overhead)
    dog_alive = _RC.is_mutex_held(stack_cfg.watchdog.mutex_name)
    add(
        "后台保活看门狗",
        dog_alive,
        f"单实例运行中 ({stack_cfg.watchdog.mutex_name})" if dog_alive else "未运行",
    )

    # 5. Optional Antigravity Lab desktop layer checks (skipped under --headless)
    if not headless and stack_cfg.lab.enabled:
        lab_roaming = stack_cfg.lab.appdata_dir
        orig_gemini = stack_cfg.lab.orig_gemini_dir
        lab_img = stack_cfg.lab.exe.name if stack_cfg.lab.exe else "Antigravity Lab.exe"
        lab_cnt = _count_lab_processes(lab_img)
        add("Antigravity Lab 进程", lab_cnt >= 1, f"运行中 ({lab_cnt} 进程)" if lab_cnt >= 1 else "未启动")

        cdp_file = lab_roaming / "Session Data" / "DevToolsActivePort"
        if not cdp_file.is_file():
            cdp_file = lab_roaming / "DevToolsActivePort"
        cdp_ok = False
        cdp_detail = "缺失"
        if cdp_file.is_file():
            try:
                port = int(cdp_file.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip())
                cdp_ok = tcp_ok("127.0.0.1", port, timeout=0.5)
                cdp_detail = f"端口 {port} ({'可达' if cdp_ok else '未监听'})"
            except (ValueError, IndexError, OSError):
                cdp_detail = "端口文件格式异常"
        add("Lab 皮肤调试端口", cdp_ok, cdp_detail)

        orig_md = orig_gemini / "GEMINI.md"
        lab_md = lab_roaming / "gemini" / "GEMINI.md"
        md_ok = orig_md.is_file() and lab_md.is_file() and os.stat(orig_md).st_ino == os.stat(lab_md).st_ino
        add("全局规则 GEMINI.md 同步", md_ok, "硬链接实时同源" if md_ok else "未链接")

        lab_arch = lab_roaming / "gemini" / "agy-lab" / "conversations_archive"
        arch_ok = lab_arch.exists()
        add("归档历史目录联接", arch_ok, "已联通" if arch_ok else "缺失")

        orig_mcp = orig_gemini / "config" / "mcp_config.json"
        lab_mcp = lab_roaming / "gemini" / "config" / "mcp_config.json"
        try:
            mcp_ok = (
                orig_mcp.is_file()
                and lab_mcp.is_file()
                and json.loads(orig_mcp.read_text(encoding="utf-8")) == json.loads(lab_mcp.read_text(encoding="utf-8"))
            )
        except Exception:
            mcp_ok = False
        add("MCP 配置同步", mcp_ok, "JSON 内容一致" if mcp_ok else "待重启 Lab 同步")

        mc = lab_roaming / "model-connections.json"
        mc_arr = json.loads(mc.read_text(encoding="utf-8")) if mc.is_file() else []
        expected_ctx = stack_cfg.relay.context_length
        mc_ok = len(mc_arr) >= 3 and all(
            r.get("contextTokens") == expected_ctx and r.get("supportsImages") is True for r in mc_arr
        )
        add(
            f"Lab 模型配置 ({expected_ctx // 1000}K+识图)",
            mc_ok,
            f"{len(mc_arr)} 个模型已对齐 {expected_ctx // 1000}K + 识图" if mc_ok else "配置不一致",
        )

    effective_headless = headless or (not stack_cfg.lab.enabled)
    return {
        "ok": ok_all,
        "mode": "headless" if effective_headless else "full",
        "summary": "ALL_GREEN" if ok_all else "NEEDS_ATTENTION",
        "checks": checks,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Health checker for the decoupled web-quota stack")
    parser.add_argument("--headless", action="store_true", help="Check backend stack only (skip Antigravity Lab checks)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print structured JSON output")
    parser.add_argument("--config", default=None, help="Optional path to stack-config.json")
    parser.add_argument("--root", default=None, help="Optional stack root directory")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = parse_args(sys.argv[1:] if argv is None else argv)
    stack_cfg = _RC.load_stack_config(root=ns.root, config_path=ns.config, probe_proxy=True)
    result = run_health_checks(stack_cfg, headless=ns.headless)
    if ns.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    else:
        for item in result["checks"]:
            mark = "OK  " if item["ok"] else "FAIL"
            print(f"[{mark}] {item['name']}: {item['detail']}", flush=True)
        print(f"\nSUMMARY: {result['summary']}", flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
