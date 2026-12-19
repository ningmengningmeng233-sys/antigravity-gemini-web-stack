#!/usr/bin/env python3
"""Sanitized production-to-repository sync tool (anti-drift + privacy gate).

Synchronizes validated source trees from a local production deployment into the
public repository while:
  1. Preserving repository-only files (e.g. tools/bootstrap-stack.py).
  2. Removing obsolete/stale scripts left over in the repository.
  3. Filtering runtime/backup artifacts (*.bak*, *.db, *.log, *.exe, etc.).
  4. Enforcing sidecar.json sanitization (env.WEBQUOTA_ROOT == "").
  5. Running a built-in privacy & secret scan across synced files.

Zero hardcoded personal paths, usernames, tokens, or account identifiers.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Iterable

REPO_ONLY_TOOLS = frozenset({
    "bootstrap-stack.py",
    "test_bootstrap_stack.py",
})

IGNORE_DIR_NAMES = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    ".data",
    ".venv",
    "venv",
})

GATEWAY_EXCLUDED_TOP_DIRS = frozenset({
    ".github",
    "extension",
})

FORBIDDEN_SUFFIXES = frozenset({
    ".exe",
    ".dll",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".log",
    ".jsonl",
    ".zip",
    ".crx",
    ".pem",
    ".key",
})

TEXT_EXTENSIONS = frozenset({
    ".go", ".mod", ".sum", ".py", ".js", ".mjs", ".cjs", ".ts", ".json",
    ".md", ".txt", ".html", ".css", ".ps1", ".cmd", ".bat", ".vbs", ".sh",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".svg",
})

# Generic privacy patterns (no personal identifiers hardcoded here).
DEFAULT_PRIVACY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("windows_user_path", re.compile(r"[A-Za-z]:[/\\]{1,2}Users[/\\]{1,2}(?!<|YourName|UserName|user\b|username\b)[A-Za-z0-9._-]+", re.IGNORECASE)),
    ("github_pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("google_cookie_val", re.compile(r"__Secure-1PSID\s*=\s*[A-Za-z0-9_.-]{20,}")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIzaSy[A-Za-z0-9_-]{25,}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

SIDECAR_REL = "sidecars/monitor/sidecar.json"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_backup_or_junk(name: str) -> bool:
    low = name.lower()
    if ".bak" in low or low.startswith("config.backup-"):
        return True
    if low in {"api-key.txt", "admin-token.txt", "maintenance.lock", ".ds_store", "thumbs.db"}:
        return True
    if Path(name).suffix.lower() in FORBIDDEN_SUFFIXES:
        return True
    return False


def _sanitize_sidecar_json(raw: bytes) -> bytes:
    obj = json.loads(raw.decode("utf-8"))
    env = obj.setdefault("env", {})
    if isinstance(env, dict):
        env["WEBQUOTA_ROOT"] = ""
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _collect_gateway_files(src: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        parts = rel.parts
        if any(part in IGNORE_DIR_NAMES for part in parts):
            continue
        if parts[0] in GATEWAY_EXCLUDED_TOP_DIRS:
            continue
        if _is_backup_or_junk(p.name):
            continue
        files[rel.as_posix()] = p.read_bytes()
    return files


def _collect_tools_files(src: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for p in sorted(src.iterdir()):
        if not p.is_file():
            continue
        if p.suffix.lower() != ".py":
            continue
        if _is_backup_or_junk(p.name):
            continue
        if p.name in REPO_ONLY_TOOLS:
            continue
        files[p.name] = p.read_bytes()
    return files


def _collect_simple_tree(src: Path, *, sanitize_sidecar: bool = False) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        if any(part in IGNORE_DIR_NAMES for part in rel.parts):
            continue
        if _is_backup_or_junk(p.name):
            continue
        key = rel.as_posix()
        data = p.read_bytes()
        if sanitize_sidecar and key == SIDECAR_REL:
            data = _sanitize_sidecar_json(data)
        files[key] = data
    return files


def _existing_tree_keys(dst: Path, *, preserve: Iterable[str] = ()) -> set[str]:
    keep = set(preserve)
    keys: set[str] = set()
    if not dst.exists():
        return keys
    for p in sorted(dst.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(dst)
        if any(part in IGNORE_DIR_NAMES for part in rel.parts):
            continue
        key = rel.as_posix()
        if key in keep:
            continue
        keys.add(key)
    return keys


def _sync_section(
    name: str,
    desired: dict[str, bytes],
    dst: Path,
    *,
    preserve: Iterable[str] = (),
    dry_run: bool = False,
) -> dict[str, list[str]]:
    existing = _existing_tree_keys(dst, preserve=preserve)
    added: list[str] = []
    updated: list[str] = []
    deleted: list[str] = []
    unchanged: list[str] = []

    for rel, content in sorted(desired.items()):
        target = dst / Path(rel)
        if not target.exists():
            added.append(rel)
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
        else:
            cur = target.read_bytes()
            if _sha256_bytes(cur) != _sha256_bytes(content):
                updated.append(rel)
                if not dry_run:
                    target.write_bytes(content)
            else:
                unchanged.append(rel)

    for rel in sorted(existing - set(desired.keys())):
        deleted.append(rel)
        if not dry_run:
            target = dst / Path(rel)
            if target.exists():
                target.unlink()
                parent = target.parent
                while parent != dst and parent.exists() and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent

    return {
        "section": name,
        "added": added,
        "updated": updated,
        "deleted": deleted,
        "unchanged": unchanged,
    }


def scan_privacy(
    files_map: dict[str, bytes],
    extra_patterns: list[str] | None = None,
) -> list[dict[str, object]]:
    patterns = list(DEFAULT_PRIVACY_PATTERNS)
    for idx, raw_pat in enumerate(extra_patterns or []):
        if raw_pat:
            patterns.append((f"custom_{idx}", re.compile(raw_pat, re.IGNORECASE)))

    findings: list[dict[str, object]] = []
    for rel, raw in sorted(files_map.items()):
        suffix = Path(rel).suffix.lower()
        if suffix in FORBIDDEN_SUFFIXES:
            findings.append({"file": rel, "line": 0, "rule": "forbidden_suffix", "snippet": suffix})
            continue
        if suffix and suffix not in TEXT_EXTENSIONS:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue

        if rel.endswith(SIDECAR_REL):
            try:
                sc = json.loads(text)
                wq = (sc.get("env") or {}).get("WEBQUOTA_ROOT", "")
                if wq != "":
                    findings.append({
                        "file": rel,
                        "line": 0,
                        "rule": "sidecar_webquota_root_nonempty",
                        "snippet": str(wq),
                    })
            except Exception as exc:
                findings.append({"file": rel, "line": 0, "rule": "invalid_sidecar_json", "snippet": str(exc)})

        for lineno, line in enumerate(text.splitlines(), start=1):
            for rule, rx in patterns:
                m = rx.search(line)
                if m:
                    findings.append({
                        "file": rel,
                        "line": lineno,
                        "rule": rule,
                        "snippet": m.group(0)[:80],
                    })
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync sanitized production source trees into the public repository."
    )
    parser.add_argument("--prod-root", type=Path, required=True, help="Path to production stack root directory")
    parser.add_argument("--plugin-root", type=Path, default=None, help="Path to production web-quota-monitor plugin directory")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent, help="Path to public repository root")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes and run privacy scan without writing files")
    parser.add_argument("--forbid", action="append", default=[], help="Extra regex pattern to reject during privacy scan (repeatable)")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    args = parser.parse_args(argv)

    prod_root = args.prod_root.resolve()
    repo_root = args.repo_root.resolve()
    if not prod_root.is_dir():
        print(f"ERROR: --prod-root does not exist: {prod_root}", file=sys.stderr)
        return 2

    gw_src = prod_root / "src-v437"
    if not gw_src.is_dir():
        gw_src = prod_root / "gateway"
    if not gw_src.is_dir():
        print(f"ERROR: neither src-v437 nor gateway found under {prod_root}", file=sys.stderr)
        return 2

    tools_src = prod_root / "tools"
    ext_src = prod_root / "sync-extension"
    plugin_src = args.plugin_root.resolve() if args.plugin_root else (prod_root / "plugins" / "web-quota-monitor")

    plan_files: dict[str, dict[str, bytes]] = {
        "gateway": _collect_gateway_files(gw_src),
        "tools": _collect_tools_files(tools_src) if tools_src.is_dir() else {},
        "sync-extension": _collect_simple_tree(ext_src) if ext_src.is_dir() else {},
    }
    if plugin_src.is_dir():
        plan_files["plugins/web-quota-monitor"] = _collect_simple_tree(plugin_src, sanitize_sidecar=True)

    # Pre-write privacy audit over all staged content
    combined_for_audit: dict[str, bytes] = {}
    for prefix, mapping in plan_files.items():
        for rel, data in mapping.items():
            combined_for_audit[f"{prefix}/{rel}"] = data

    findings = scan_privacy(combined_for_audit, extra_patterns=args.forbid)
    if findings:
        report = {"ok": False, "dry_run": args.dry_run, "privacy_findings": findings}
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"PRIVACY CHECK FAILED ({len(findings)} finding(s)):", file=sys.stderr)
            for f in findings[:30]:
                print(f"  [{f['rule']}] {f['file']}:{f['line']} -> {f['snippet']}", file=sys.stderr)
        return 1

    results = [
        _sync_section("gateway", plan_files["gateway"], repo_root / "gateway", dry_run=args.dry_run),
        _sync_section("tools", plan_files["tools"], repo_root / "tools", preserve=REPO_ONLY_TOOLS, dry_run=args.dry_run),
        _sync_section("sync-extension", plan_files["sync-extension"], repo_root / "sync-extension", dry_run=args.dry_run),
    ]
    if "plugins/web-quota-monitor" in plan_files:
        results.append(
            _sync_section(
                "plugins/web-quota-monitor",
                plan_files["plugins/web-quota-monitor"],
                repo_root / "plugins" / "web-quota-monitor",
                dry_run=args.dry_run,
            )
        )

    summary = {
        "ok": True,
        "dry_run": args.dry_run,
        "scanned_files": len(combined_for_audit),
        "privacy_findings": 0,
        "sections": [
            {
                "section": r["section"],
                "added": len(r["added"]),
                "updated": len(r["updated"]),
                "deleted": len(r["deleted"]),
                "unchanged": len(r["unchanged"]),
                "added_files": r["added"],
                "updated_files": r["updated"],
                "deleted_files": r["deleted"],
            }
            for r in results
        ],
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN" if args.dry_run else "SYNCED"
        print(f"[{mode}] scanned={len(combined_for_audit)} files, privacy_findings=0")
        for s in summary["sections"]:
            print(f"  - {s['section']}: +{s['added']} ~{s['updated']} -{s['deleted']} ={s['unchanged']}")
            for k in ("added_files", "updated_files", "deleted_files"):
                if s[k]:
                    print(f"      {k}: {s[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
