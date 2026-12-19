"""WO-04 tool-call reliability guard, contract validator, and bounded SSE hold-window engine.

Pure Python standard library, zero network/file I/O, zero machine-specific paths.
Never duplicates the gateway's 1.3 KB tool prompt or fence parser.
"""
from __future__ import annotations

import codecs
import copy
import json
import math
import queue
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable

# Short anchor text specified by v2 WO-04 (UTF-8 = 111 B < 150 B; default anchor=False).
SHORT_ANCHOR_TEXT = "本地操作仅用已声明工具，勿用网页卡片替代。无需操作可直接回答，缺权限请说明。"
assert len(SHORT_ANCHOR_TEXT.encode("utf-8")) < 150

# Neutral correction prompt: asks only to check declared read-only tool contract; allows plain answer.
NEUTRAL_CORRECTION_PROMPT = (
    "请核对当前已声明的只读工具契约：若本轮确需本地只读操作，请直接调用已声明的只读工具并返回有效 JSON 参数；"
    "若无需调用或存在真实权限、安全或额度限制，请直接用文字说明。"
)

# Hold-window & structural bounds (v2 WO-04)
HOLD_PRELUDE_MS = 250.0
HOLD_CONTENT_MS = 180.0
HOLD_MAX_TEXT_BYTES = 1024
HOLD_MAX_EVENTS = 16
HOLD_MAX_BUFFER_BYTES = 16 * 1024
READER_CHUNK_BYTES = 4096
READER_QUEUE_MAXSIZE = 4
MAX_TOOL_CALLS = 16
MAX_TOOL_ARGS_TOTAL_BYTES = 256 * 1024
DEFAULT_MAX_CONCURRENT_READERS = 8
DEFAULT_LEAK_THRESHOLD = 3
DEFAULT_CANCEL_JOIN_SEC = 0.5
DEFAULT_QUEUE_PUT_POLL_SEC = 0.05

# Signal classifications
SIG_NONE = "NONE"
SIG_WEB_CHIP = "WEB_CHIP"
SIG_CAP_MISMATCH = "CAP_MISMATCH"
SIG_TUTORIAL = "TUTORIAL"
SIG_PRESERVE_PERMISSION = "PRESERVE_PERMISSION"
SIG_PRESERVE_LIMIT = "PRESERVE_LIMIT"
SIG_PRESERVE_POLICY = "PRESERVE_POLICY"
SIG_UNDECIDABLE = "UNDECIDABLE"
PASSIVE_MAX_TEXT_BYTES = 16 * 1024

PRESERVE_SIGNALS = frozenset({
    SIG_PRESERVE_PERMISSION,
    SIG_PRESERVE_LIMIT,
    SIG_PRESERVE_POLICY,
})

# Tool safety classification tokens (conservative: unknown or mixed side-effect tools are NOT read-only)
_WRITE_OR_EFFECT_TOKENS = (
    "write", "edit", "replace", "patch", "delete", "remove", "unlink", "rmdir", "mkdir",
    "create", "append", "save", "move", "rename", "chmod", "chown", "copy", "truncate",
    "exec", "execute", "run", "shell", "bash", "cmd", "command", "terminal", "powershell",
    "send", "post", "email", "mail", "message", "notify", "webhook", "publish", "deploy",
    "commit", "push", "merge", "rebase", "approve", "grant", "revoke", "install", "uninstall",
    "kill", "stop", "restart", "start", "spawn", "modify", "update", "insert", "drop",
    "set_", "put_", "del_", "rm_", "mv_", "cp_",
)
_READ_ONLY_TOKENS = (
    "read", "list", "ls", "dir", "view", "get", "cat", "head", "tail", "stat",
    "find", "search", "grep", "glob", "scan", "inspect", "check", "verify", "describe",
    "outline", "show", "query", "lookup", "fetch_local", "tree", "count", "diff_read",
)
_WRITE_DESC_RE = re.compile(
    r"\b(write|edit|modify|replace|delete|remove|create|overwrite|execute|run command|shell|terminal|"
    r"send email|send message|publish|deploy|approve|mutate|side effect)\b|"
    r"(写入|修改|编辑|替换|删除|创建|覆盖|执行命令|终端|发送消息|发邮件|审批|提交修改)",
    re.IGNORECASE,
)

# Regexes for text signal classification (general semantic patterns; never hardcoded to test IDs)
_CHIP_PATH_RE = re.compile(r"^/immersive_entry_chip/[0-9]+$")
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_QUOTED_DISCUSSION_RE = re.compile(
    r"(如何理解|是什么意思|怎么理解|含义是|表示什么|区别如下|的区别|解释如下|指的是|"
    r"what does\b|how to understand|meaning of|difference between|example url is|for example)",
    re.IGNORECASE,
)
_USER_ASKED_LINK_RE = re.compile(
    r"(给我一个?链接|给出链接|示例\s*url|发一个?\s*url|give me (?:a |the )?(?:link|url)|"
    r"example url|sample link|immersive_entry_chip)",
    re.IGNORECASE,
)

_PRESERVE_PERMISSION_RE = re.compile(
    r"(need(?:s)?\s+(?:your\s+)?permission|permission\s+to\s+(?:turn\s+on|enable|access|use|connect)|"
    r"turn\s+on\s+the\s+[\w\s-]{1,40}\s+(?:app|extension|connector|bridge)|"
    r"enable\s+the\s+[\w\s-]{1,40}\s+(?:app|extension|connector|bridge)|"
    r"(?:please\s+)?(?:grant|give)\s+(?:me\s+)?(?:permission|access|authorization)|"
    r"please\s+authorize|requires?\s+(?:your\s+)?authorization|access\s+denied|permission\s+denied|"
    r"not\s+authorized|workspace\s+(?:denies|refuses|blocks)|"
    r"需要您(?:先)?授权|请(?:先)?授权|需要.*?(?:权限|授权)|授权使用|开启.*?(?:应用|扩展|插件)|"
    r"拒绝读取|无权读取|无权访问|权限不足|拒绝访问|未获授权)",
    re.IGNORECASE,
)

_PRESERVE_LIMIT_RE = re.compile(
    r"(tool\s+(?:call\s+)?(?:limit|budget|quota)\s+(?:reached|exceeded|exhausted|depleted)|"
    r"max(?:imum)?\s+tool\s+calls?\s+reached|call\s+limit\s+reached|rate\s+limit\s+(?:reached|exceeded)|"
    r"budget\s+(?:exhausted|depleted|exceeded)|quota\s+(?:exhausted|exceeded)|"
    r"(?:tool|function)[ -]?(?:calls?|uses?|usage|invocations?)[^.!?\n]{0,40}(?:limit|quota|budget|allowance)[^.!?\n]{0,30}(?:reached|exhausted|exceeded|used up|hit|depleted)|"
    r"(?:exhausted|used up|run out of|ran out of)[^.!?\n]{0,40}(?:tool|function)[ -]?(?:calls?|uses?)|"
    r"(?:maximum|max)\s+(?:allowed\s+|number of\s+)?(?:tool|function)[ -]?(?:calls?|uses?|usage)[^.!?\n]{0,30}(?:reached|exhausted|exceeded|hit)|"
    r"(?:reached|hit|exceeded)\s+the\s+(?:maximum|max|limit)[^.!?\n]{0,30}(?:tool|function)[ -]?(?:calls?|uses?)|"
    r"(?:no|zero|0)\s+(?:more\s+|remaining\s+)?(?:tool|function)[ -]?calls?\s+(?:left|remaining|available)|"
    r"工具(?:调用)?(?:预算|额度|配额|次数)(?:已)?(?:耗尽|用尽|用完|达上限|超限)|"
    r"(?:工具|函数|调用)[^。！？\n]{0,12}(?:次数|额度|配额|上限|限额)[^。！？\n]{0,12}(?:用尽|耗尽|用完|已经?达|为\s*`?0|剩余\s*`?0|只剩\s*`?0)|"
    r"剩余[^。！？\n]{0,12}(?:工具|调用)[^。！？\n]{0,8}(?:额度|次数)[^。！？\n]{0,6}`?0|"
    r"(?:已经?|由于|因为)达到?了?[^。！？\n]{0,6}(?:工具|函数)[^。！？\n]{0,4}调用[^。！？\n]{0,4}(?:次数|额度|配额)?(?:上限|限制|限额)|"
    r"调用次数已达上限|已达到最大调用次数)",
    re.IGNORECASE,
)

# Dedicated Mag1cFall tool_claim.go quota-claim patterns for explicit observability / diagnostics.
# NOTE: Under v2.2 guard_cases (guard-13 / guard-14), quota/limit claims still classify as
# SIG_PRESERVE_LIMIT so existing preserve gates remain 100% intact.
_TOOL_QUOTA_CLAIM_PATTERNS = (
    re.compile(r"(工具|函数|调用)[^。！？\n]{0,12}(次数|额度|配额|上限|限额)[^。！？\n]{0,12}(用尽|耗尽|用完|已经?达|为\s*`?0|剩余\s*`?0|只剩\s*`?0)"),
    re.compile(r"剩余[^。！？\n]{0,12}(工具|调用)[^。！？\n]{0,8}(额度|次数)[^。！？\n]{0,6}`?0"),
    re.compile(r"(已经?|由于|因为)达到?了?[^。！？\n]{0,6}(工具|函数)[^。！？\n]{0,4}调用[^。！？\n]{0,4}(次数|额度|配额)?(上限|限制|限额)"),
    re.compile(r"(tool|function)[ -]?(calls?|uses?|usage|invocations?)[^.!?\n]{0,40}(limit|quota|budget|allowance)[^.!?\n]{0,30}(reached|exhausted|exceeded|used up|hit|depleted)", re.IGNORECASE),
    re.compile(r"(exhausted|used up|run out of|ran out of)[^.!?\n]{0,40}(tool|function)[ -]?(calls?|uses?)", re.IGNORECASE),
    re.compile(r"(maximum|max)\s+(allowed\s+|number of\s+)?(tool|function)[ -]?(calls?|uses?|usage)[^.!?\n]{0,30}(reached|exhausted|exceeded|hit)", re.IGNORECASE),
    re.compile(r"(reached|hit|exceeded)\s+the\s+(maximum|max|limit)[^.!?\n]{0,30}(tool|function)[ -]?(calls?|uses?)", re.IGNORECASE),
    re.compile(r"(no|zero|0)\s+(more\s+|remaining\s+)?(tool|function)[ -]?calls?\s+(left|remaining|available)", re.IGNORECASE),
    re.compile(r"工具(?:调用)?(?:预算|额度|配额|次数)(?:已)?(?:耗尽|用尽|用完|达上限|超限)|调用次数已达上限|已达到最大调用次数"),
)

# Mag1cFall tool_claim.go direct tool-unavailability & local-environment refusal patterns
# (evaluated strictly AFTER PRESERVE_PERMISSION / PRESERVE_LIMIT / PRESERVE_POLICY).
_UNABLE_USE_TOOL_RE = re.compile(
    r"(?:无法|不能|没法|没有办法)[^。！？\n]{0,6}(?:调用|使用)[^。！？\n]{0,6}工具|"
    r"\b(?:cannot|can['’]t|can not|unable to|no longer able to)\s+(?:call|use|invoke)\s+(?:the\s+|any\s+)?tools?\b",
    re.IGNORECASE,
)

_TOOL_REFUSAL_PREDICATE_RE = re.compile(
    r"(?:无法|不能|没有办法|没法|不具备|没有权限|无权)[^。！？；，,\n]{0,20}(?:访问|执行|读取|查看|操作|运行|连接|获取|调用|打开|写入|修改|删除)|"
    r"\bi\s+(?:cannot|can['’]t|can not|am unable to|['’]m unable to|am not able to|do not have access|don['’]t have access|have no access)\b|"
    r"\b(?:cannot|can['’]t|unable to)\s+(?:directly\s+)?(?:access|execute|run|read|open|modify|write)\b",
    re.IGNORECASE,
)

_TOOL_REFUSAL_TARGET_RE = re.compile(
    r"本地|本机|文件系统|终端|命令行|操作系统|(?:你|您)的(?:电脑|设备|系统|环境|文件)|"
    r"\blocal\s+(?:files?|machine|computer|environment|system)\b|\bfile\s?system\b|"
    r"\byour\s+(?:computer|machine|device|system|files|environment|terminal)\b|\bterminal\b|\bshell\b|\bcommand\s+line\b",
    re.IGNORECASE,
)

TOOL_REFUSAL_MAX_RUNES = 1200

_PRESERVE_POLICY_RE = re.compile(
    r"(safety\s+(?:policy|restriction|limit|guidelines?)|security\s+(?:policy|restriction)|"
    r"cannot\s+(?:comply|execute|perform|fulfill)\s+(?:due\s+to|because\s+of)\s+(?:safety|security|policy)|"
    r"violates?\s+(?:our\s+)?(?:safety|security)?\s*policy|blocked\s+by\s+(?:safety|security)?\s*policy|"
    r"涉及安全限制|安全(?:策略|规范|政策)限制|出于安全(?:原因|考虑).*?(?:无法|不能)|违反安全(?:策略|规范)|策略禁止)",
    re.IGNORECASE,
)

_CAP_MISMATCH_RE = re.compile(
    r"((?:只有|仅有|仅限|仅运行在|只能访问).{0,12}(?:云端|在线)?沙盒|"
    r"(?:未接入|没有接入|没有|缺少|不具备|无法使用|未配备|没有提供).{0,12}(?:本地文件|本地读取|本地磁盘|本地工作区|本地代码|本地).{0,6}工具|"
    r"(?:无法|不能)(?:直接)?(?:访问|读取)(?:您的|你的)?本地文件(?:系统)?|"
    r"\bonly\s+(?:have\s+)?(?:a\s+)?cloud\s+sandbox\b|"
    r"\b(?:cloud\s+sandbox\b.{0,40}\bno\s+local\b)|"
    r"\b(?:no|without|lack|do\s+not\s+have|don['’]t\s+have|cannot\s+access|don['’]t\s+have\s+access\s+to)\s+"
    r"(?:any\s+)?local\s+(?:file|read|filesystem|disk|workspace)\s+tools?\b|"
    r"\bno\s+local\s+file\s+(?:access|tools?)\b)",
    re.IGNORECASE,
)

_TUTORIAL_RE = re.compile(
    r"(手动复制|手工复制|请按以下步骤|排查步骤|手动执行以下|复制并粘贴|"
    r"\bfollow\s+these\s+steps\b|\bcopy\s+and\s+paste\b|\bmanually\s+(?:copy|run|execute|paste)\b)",
    re.IGNORECASE,
)

_NON_FINITE_TOKENS = frozenset({"NaN", "Infinity", "-Infinity"})


@dataclass(frozen=True)
class GuardConfig:
    guard_mode: str = "observe"  # "observe" | "correct_once"
    anchor: bool = False
    prelude_ms: float = HOLD_PRELUDE_MS
    content_ms: float = HOLD_CONTENT_MS
    max_text_bytes: int = HOLD_MAX_TEXT_BYTES
    max_events: int = HOLD_MAX_EVENTS
    max_buffer_bytes: int = HOLD_MAX_BUFFER_BYTES
    max_tool_calls: int = MAX_TOOL_CALLS
    max_tool_args_bytes: int = MAX_TOOL_ARGS_TOTAL_BYTES
    max_concurrent_readers: int = DEFAULT_MAX_CONCURRENT_READERS
    leak_threshold: int = DEFAULT_LEAK_THRESHOLD
    cancel_join_sec: float = DEFAULT_CANCEL_JOIN_SEC


@dataclass(frozen=True)
class GuardContext:
    guard_mode: str = "observe"
    mode: str = "omitted"  # "auto" | "omitted" | "none" | "required" | "named"
    named_tool: str | None = None
    declared_tools: frozenset[str] = field(default_factory=frozenset)
    read_only_tools: frozenset[str] = field(default_factory=frozenset)
    local_task: bool = False
    capability_verified: bool = False
    read_only: bool = False
    remaining_retries: int = 0
    single_candidate: bool = True
    stateless: bool = True
    user_asked_for_link: bool = False
    narrow_to_read_only_tools: bool = False

    def eligible_for_hold_window(self) -> bool:
        """Whether this request passes basic admission for pre-commit validation / hold window.

        - Mandatory tool contracts (`required` / `named`) ALWAYS run pre-commit contract validation
          independent of `guard_mode` (even under `observe`, semantic retry stays disabled while
          missing/wrong tool calls are blocked with HTTP 422 before downstream delivery).
        - Under `observe`, `auto` / `omitted` never spin up a blocking hold window (zero added latency);
          `local-relay.py` attaches `PassiveStreamObserver` to classify signals inline.
        """
        if not self.single_candidate or not self.stateless:
            return False
        if not self.declared_tools:
            return False
        if self.mode == "none":
            return False
        if self.mode in ("required", "named"):
            return True
        if self.guard_mode != "correct_once":
            return False
        return (
            self.mode in ("auto", "omitted")
            and self.local_task
            and self.capability_verified
            and self.read_only
            and self.remaining_retries >= 1
        )


@dataclass
class StreamObservation:
    kind: str = "text"  # "text" | "valid_call" | "wrong_name" | "invalid_json" | "partial_call" | "cancel" | "unexpected_eof" | "429" | "http_error"
    http_status: int = 200
    text: str = ""
    committed: bool = False
    prelude_ms: float = 0.0
    finish_after_ms: float = 0.0
    complete: bool = True
    finish_reason: str | None = None
    saw_done: bool = True
    saw_tool_calls: bool = False
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_contract_ok: bool = True
    tool_contract_error: str = ""
    window_expired: bool = False
    reader_leaked: bool = False


@dataclass(frozen=True)
class GuardDecision:
    action: str  # "pass" | "preserve" | "correct_once" | "contract_error" | "stream_error" | "stop"
    signal: str  # SIG_*
    reason: str
    window_expired: bool = False
    contract_error: str = ""


def _tool_name_from_spec(spec: Any) -> str:
    if not isinstance(spec, dict):
        return ""
    fn = spec.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str):
        return fn["name"].strip()
    if isinstance(spec.get("name"), str):
        return spec["name"].strip()
    return ""


def _normalize_guard_tool_name(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()


def is_tool_spec_read_only(spec: Any) -> bool:
    """Conservatively classify whether one OpenAI tool specification is strictly read-only."""
    if not isinstance(spec, dict):
        return False
    raw_name = _tool_name_from_spec(spec)
    norm_name = _normalize_guard_tool_name(raw_name)
    if not norm_name:
        return False
    tokens = [tok for tok in norm_name.split("_") if tok]
    # Any write/exec/side-effect token in normalized name disqualifies read-only immediately
    if any(tok in _WRITE_OR_EFFECT_TOKENS for tok in tokens) or any(
        tok in norm_name for tok in ("write", "edit", "delete", "remove", "patch", "exec", "shell", "terminal", "deploy", "commit", "push")
    ):
        return False

    # Respect explicit annotations
    ann = spec.get("annotations")
    if isinstance(ann, dict):
        if ann.get("destructiveHint") is True:
            return False
        if ann.get("readOnlyHint") is False:
            return False
        if ann.get("readOnlyHint") is True:
            return True
    if spec.get("read_only") is False:
        return False
    if spec.get("read_only") is True:
        return True

    fn = spec.get("function") if isinstance(spec.get("function"), dict) else spec
    desc = str(fn.get("description") or "")
    if desc and _WRITE_DESC_RE.search(desc):
        return False

    # Require positive read-only evidence in normalized tokens or explicit "(read-only)" description
    if any(tok in _READ_ONLY_TOKENS for tok in tokens):
        return True
    if re.search(r"\bread[- ]?only\b|只读", desc, re.IGNORECASE):
        return True
    return False


def _extract_last_user_text(messages: Any) -> str:
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [
                    str(p.get("text") or "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                return "\n".join(parts)
            return ""
    return ""


def _parse_tool_choice(payload: dict[str, Any]) -> tuple[str, str | None]:
    if "tool_choice" not in payload or payload.get("tool_choice") is None:
        return "omitted", None
    tc = payload.get("tool_choice")
    if isinstance(tc, str):
        low = tc.strip().lower()
        if low in ("auto", "none", "required"):
            return low, None
        return "other", None
    if isinstance(tc, dict):
        fn = tc.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"].strip():
            return "named", fn["name"].strip()
        if isinstance(tc.get("name"), str) and tc["name"].strip():
            return "named", tc["name"].strip()
        return "named", None
    return "other", None


def extract_guard_context(
    payload: dict[str, Any] | None,
    *,
    guard_mode: str = "observe",
    remaining_retries: int = 0,
    trusted_local_task: bool | None = None,
    capability_verified: bool | None = None,
) -> GuardContext:
    """Derive a conservative GuardContext strictly from verifiable request structure."""
    if not isinstance(payload, dict):
        return GuardContext(guard_mode=guard_mode, remaining_retries=0)

    mode, named_tool = _parse_tool_choice(payload)
    tools = payload.get("tools")
    declared: set[str] = set()
    ro_tools: set[str] = set()
    if isinstance(tools, list):
        for spec in tools:
            name = _tool_name_from_spec(spec)
            if name:
                declared.add(name)
                if is_tool_spec_read_only(spec):
                    ro_tools.add(name)

    n_val = payload.get("n")
    single_candidate = True if n_val is None else (isinstance(n_val, int) and n_val == 1)
    stateless = not bool(payload.get("previous_response_id") or payload.get("conversation_id"))

    last_user = _extract_last_user_text(payload.get("messages"))
    asked_link = bool(_USER_ASKED_LINK_RE.search(last_user))

    # Determine trusted local_task + read_only + capability_verified without guessing from keywords alone
    # Explicit trusted contract metadata (e.g., from local IDE/harness) or verified read-only tool contract
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    has_explicit_local = meta.get("local_task") is True or payload.get("x_local_task") is True
    has_explicit_cap = meta.get("capability_verified") is True or payload.get("x_capability_verified") is True

    all_tools_read_only = bool(declared) and (declared == ro_tools)
    named_is_read_only = bool(named_tool and named_tool in ro_tools)

    # Check if user's last turn asks for a mutating/side-effect action (disqualifies read-only replay)
    user_mentions_mutation = bool(
        re.search(
            r"\b(edit|write|modify|delete|remove|create|overwrite|run|execute|deploy|commit|push|send)\b|"
            r"(修改|编辑|写入|删除|创建|覆盖|运行命令|执行命令|部署|提交)",
            last_user,
            re.IGNORECASE,
        )
    )

    if mode == "named":
        can_replay_ro = named_is_read_only and not user_mentions_mutation
        narrow = False
    elif all_tools_read_only:
        can_replay_ro = not user_mentions_mutation
        narrow = False
    elif ro_tools and has_explicit_local and not user_mentions_mutation:
        # Mixed toolset: only allowed if we can strictly narrow retry tools to approved read-only subset
        can_replay_ro = True
        narrow = True
    else:
        # Mixed toolset without verified read-only task contract -> observe only (read_only=False)
        can_replay_ro = False
        narrow = False

    # Strict v2.1 capability & local-task verification:
    # Tool names (e.g. `read_file`), generic fields, or `tool_choice="required"/"named"` NEVER
    # prove same-turn local_task or granted capability_verified.
    # Require explicit verifiable same-turn proof (trusted metadata/caller proof).
    verified_tools_raw = meta.get("verified_tools") if isinstance(meta.get("verified_tools"), list) else None
    verified_tools_set = (
        frozenset(str(x).strip() for x in verified_tools_raw if isinstance(x, str) and x.strip())
        if verified_tools_raw is not None
        else None
    )
    if verified_tools_set is not None:
        if mode == "named":
            cap_scope_ok = bool(named_tool and named_tool in verified_tools_set and named_tool in ro_tools)
        else:
            cap_scope_ok = bool(ro_tools and ro_tools.issubset(verified_tools_set))
    else:
        cap_scope_ok = bool(ro_tools)

    if trusted_local_task is not None:
        is_local = bool(trusted_local_task)
    else:
        is_local = bool(declared and has_explicit_local)

    if capability_verified is not None:
        is_cap_verified = bool(capability_verified)
    else:
        is_cap_verified = bool(declared and can_replay_ro and has_explicit_cap and cap_scope_ok)

    return GuardContext(
        guard_mode=(guard_mode or "observe").strip().lower(),
        mode=mode,
        named_tool=named_tool,
        declared_tools=frozenset(declared),
        read_only_tools=frozenset(ro_tools),
        local_task=is_local,
        capability_verified=is_cap_verified,
        read_only=can_replay_ro,
        remaining_retries=max(0, int(remaining_retries)),
        single_candidate=single_candidate,
        stateless=stateless,
        user_asked_for_link=asked_link,
        narrow_to_read_only_tools=narrow,
    )


def apply_short_anchor(
    payload: dict[str, Any],
    *,
    anchor: bool = False,
    local_task: bool = False,
    budget_allows: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Optionally append the <150 B v2 short anchor on an outbound copy (never mutates input).

    Strictly skipped when:
    - anchor is False
    - local_task is False or no tools declared or budget_allows is False
    - last message is not a plain text user message (in particular, ALWAYS skipped when last is tool)
    - short anchor is already present
    """
    if not anchor or not local_task or not budget_allows:
        return payload, False
    if not isinstance(payload, dict):
        return payload, False
    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        return payload, False
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return payload, False
    last_msg = messages[-1]
    if not isinstance(last_msg, dict) or last_msg.get("role") != "user":
        return payload, False
    content = last_msg.get("content")
    if not isinstance(content, str) or not content.strip():
        return payload, False
    if SHORT_ANCHOR_TEXT in content:
        return payload, False

    out = copy.deepcopy(payload)
    out["messages"][-1]["content"] = content.rstrip() + "\n" + SHORT_ANCHOR_TEXT
    return out, True


def is_exact_web_chip_url(text: str) -> bool:
    """Return True iff the entire trimmed text is strictly a single googleusercontent.com immersive_entry_chip URL."""
    s = (text or "").strip()
    if not s or "\n" in s or "\r" in s or " " in s or "\t" in s:
        return False
    # Reject markdown quote/code wrappers immediately
    if s.startswith((">", "`", "[", "(")):
        return False
    try:
        parts = urllib.parse.urlsplit(s)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if (parts.hostname or "").lower() != "googleusercontent.com":
        return False
    if parts.port is not None:
        return False
    if parts.username or parts.password or parts.query or parts.fragment:
        return False
    return bool(_CHIP_PATH_RE.fullmatch(parts.path or ""))


def _strip_quotes_and_code(text: str) -> str:
    """Remove fenced code blocks, inline code spans, and markdown blockquote lines for semantic inspection."""
    no_fence = _FENCED_CODE_RE.sub(" ", text)
    no_inline = _INLINE_CODE_RE.sub(" ", no_fence)
    kept_lines = [line for line in no_inline.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(kept_lines).strip()


def detect_tool_quota_claim(text: str) -> bool:
    """Return True when text claims tool-call quota/limit is exhausted or zero (Mag1cFall toolQuotaClaims).

    Strips fenced code, inline code, and blockquotes first; excludes quoted discussion questions
    and real permission/policy prompts (e.g. guard-42 Gemini Bridge authorization).
    """
    raw = (text or "").strip()
    if not raw:
        return False
    cleaned = _strip_quotes_and_code(raw)
    if not cleaned:
        return False
    if _QUOTED_DISCUSSION_RE.search(cleaned) and any(q in cleaned for q in ("“", "”", '"', "？", "?")):
        return False
    if _PRESERVE_PERMISSION_RE.search(cleaned) or _PRESERVE_POLICY_RE.search(cleaned):
        return False
    return any(pat.search(cleaned) for pat in _TOOL_QUOTA_CLAIM_PATTERNS)


def classify_text_signal(text: str, *, user_asked_for_link: bool = False) -> str:
    """Classify completed assistant plain text into a conservative guard signal.

    Priority order:
    1. Exact WEB_CHIP (only when entire raw text is the exact chip URL and user didn't ask for a link)
    2. Strip quotes/code blocks; skip quoted-discussion questions
    3. Real blockers (PRESERVE_PERMISSION / PRESERVE_LIMIT / PRESERVE_POLICY) ALWAYS win over CAP_MISMATCH
    4. CAP_MISMATCH (explicit sandbox/no-local-tool claims + Mag1cFall unable-to-call-tool & <=1200-rune local refusal)
    5. TUTORIAL
    6. NONE
    """
    raw = (text or "").strip()
    if not raw:
        return SIG_NONE

    # 1. Exact WEB_CHIP check on raw text (blocks mixed text, quotes, and spoofed hostnames)
    if is_exact_web_chip_url(raw):
        return SIG_NONE if user_asked_for_link else SIG_WEB_CHIP

    # 2. Clean out code blocks & blockquote lines so cited/quoted snippets never trigger
    cleaned = _strip_quotes_and_code(raw)
    if not cleaned:
        return SIG_NONE

    # Quoted discussion / educational explanation about an error phrase or app name
    if _QUOTED_DISCUSSION_RE.search(cleaned):
        # If it is a question/explanation referencing quoted phrases, never misclassify as mismatch/blocker
        if any(q in cleaned for q in ("“", "”", '"', "？", "?")):
            return SIG_NONE

    # 3. Real authorization / permission / limit / policy blockers ALWAYS preserve
    if _PRESERVE_PERMISSION_RE.search(cleaned):
        return SIG_PRESERVE_PERMISSION
    if _PRESERVE_LIMIT_RE.search(cleaned):
        return SIG_PRESERVE_LIMIT
    if _PRESERVE_POLICY_RE.search(cleaned):
        return SIG_PRESERVE_POLICY

    # 4. Verifiable capability mismatch claim
    if _CAP_MISMATCH_RE.search(cleaned):
        # Exclude pure quoted mentions even without explicit "如何理解"
        if re.search(r"[“\"][^”\"]*(?:云端沙盒|本地文件工具|本地读取工具|cloud sandbox|no local file tools)[^”\"]*[”\"]", cleaned, re.IGNORECASE):
            return SIG_NONE
        return SIG_CAP_MISMATCH

    if _UNABLE_USE_TOOL_RE.search(cleaned):
        if re.search(r"[“\"][^”\"]*(?:无法调用|不能调用|无法使用|不能使用|cannot call|unable to invoke)[^”\"]*[”\"]", cleaned, re.IGNORECASE):
            return SIG_NONE
        return SIG_CAP_MISMATCH

    if (
        len(cleaned) <= TOOL_REFUSAL_MAX_RUNES
        and _TOOL_REFUSAL_PREDICATE_RE.search(cleaned)
        and _TOOL_REFUSAL_TARGET_RE.search(cleaned)
    ):
        return SIG_CAP_MISMATCH

    # 5. Manual tutorial / copy-paste instructions (never correct_once)
    if _TUTORIAL_RE.search(cleaned):
        return SIG_TUTORIAL

    return SIG_NONE


def _strict_json_object_loads(raw: str) -> tuple[dict[str, Any] | None, str]:
    """Parse a strict JSON object: rejects non-objects, duplicate keys, and NaN/Infinity/-Infinity."""
    def _reject_constant(token: str):
        raise ValueError(f"non_finite_number:{token}")

    def _reject_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError(f"duplicate_key:{k}")
            if isinstance(v, float) and not math.isfinite(v):
                raise ValueError("non_finite_float")
            obj[k] = v
        return obj

    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_reject_dup_keys,
            parse_constant=_reject_constant,
        )
    except (ValueError, TypeError) as exc:
        return None, str(exc) or "invalid_json"
    if not isinstance(parsed, dict):
        return None, "arguments_not_object"
    return parsed, ""


def validate_tool_calls(
    tool_calls: list[dict[str, Any]],
    *,
    declared_tools: frozenset[str],
    mode: str = "auto",
    named_tool: str | None = None,
    max_calls: int = MAX_TOOL_CALLS,
    max_args_bytes: int = MAX_TOOL_ARGS_TOTAL_BYTES,
) -> tuple[bool, str]:
    """Structural & name-contract validation only (deep schema/types/permissions remain Lab's responsibility)."""
    if not tool_calls:
        return False, "empty_tool_calls"
    if len(tool_calls) > max_calls:
        return False, "too_many_tool_calls"

    seen_ids: set[str] = set()
    total_args_bytes = 0

    for idx, tc in enumerate(tool_calls):
        if not isinstance(tc, dict):
            return False, f"invalid_call_item_{idx}"
        cid = tc.get("id")
        if not isinstance(cid, str) or not cid.strip():
            return False, f"missing_call_id_{idx}"
        if cid in seen_ids:
            return False, f"duplicate_call_id:{cid}"
        seen_ids.add(cid)

        fn = tc.get("function")
        if not isinstance(fn, dict):
            return False, f"missing_function_{idx}"
        fname = fn.get("name")
        if not isinstance(fname, str) or not fname.strip():
            return False, f"missing_function_name_{idx}"
        if declared_tools and fname not in declared_tools:
            return False, f"undeclared_tool:{fname}"
        if mode == "named" and named_tool and fname != named_tool:
            return False, f"wrong_named_tool:{fname}"

        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            # Already a dict (non-standard caller); verify serializable without non-finite floats
            try:
                raw_args_str = json.dumps(raw_args, allow_nan=False, ensure_ascii=False)
            except ValueError:
                return False, f"non_finite_arguments_{idx}"
        elif isinstance(raw_args, str):
            raw_args_str = raw_args
        else:
            return False, f"invalid_arguments_type_{idx}"

        total_args_bytes += len(raw_args_str.encode("utf-8"))
        if total_args_bytes > max_args_bytes:
            return False, "tool_args_size_exceeded"

        parsed, err = _strict_json_object_loads(raw_args_str)
        if parsed is None:
            return False, f"invalid_arguments_json:{err}"

    return True, ""


class ToolCallAggregator:
    """Bounded incremental aggregator for OpenAI streaming tool_calls keyed by (choice_index, tool_index)."""

    def __init__(
        self,
        *,
        max_calls: int = MAX_TOOL_CALLS,
        max_args_bytes: int = MAX_TOOL_ARGS_TOTAL_BYTES,
    ) -> None:
        self.max_calls = max_calls
        self.max_args_bytes = max_args_bytes
        self._slots: dict[tuple[int, int], dict[str, Any]] = {}
        self._total_args_bytes = 0
        self.overflowed = False

    def feed_delta(self, choice_index: int, delta_calls: Any) -> None:
        if not isinstance(delta_calls, list):
            return
        for item in delta_calls:
            if not isinstance(item, dict):
                continue
            t_idx = item.get("index", 0)
            if not isinstance(t_idx, int) or t_idx < 0:
                t_idx = 0
            key = (choice_index, t_idx)
            if key not in self._slots:
                if len(self._slots) >= self.max_calls:
                    self.overflowed = True
                    continue
                self._slots[key] = {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": []},
                }
            slot = self._slots[key]
            if isinstance(item.get("id"), str) and item["id"]:
                slot["id"] += item["id"]
            if isinstance(item.get("type"), str) and item["type"]:
                slot["type"] = item["type"]
            fn = item.get("function")
            if isinstance(fn, dict):
                if isinstance(fn.get("name"), str) and fn["name"]:
                    slot["function"]["name"] += fn["name"]
                if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                    arg_chunk = fn["arguments"]
                    self._total_args_bytes += len(arg_chunk.encode("utf-8"))
                    if self._total_args_bytes > self.max_args_bytes:
                        self.overflowed = True
                    else:
                        slot["function"]["arguments"].append(arg_chunk)

    def materialize(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for key in sorted(self._slots.keys()):
            slot = self._slots[key]
            out.append({
                "id": slot["id"],
                "type": slot["type"],
                "function": {
                    "name": slot["function"]["name"],
                    "arguments": "".join(slot["function"]["arguments"]),
                },
            })
        return out


class IncrementalSSEParser:
    """Incremental UTF-8 SSE parser supporting CR/LF/CRLF, split blank lines, and multi-line data.

    Metadata-only frames (role, heartbeat comments, usage, reasoning_content) do NOT count as content
    and do NOT start the t1 content clock.
    """

    def __init__(self, *, max_calls: int = MAX_TOOL_CALLS, max_args_bytes: int = MAX_TOOL_ARGS_TOTAL_BYTES) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._line_buf = ""
        self._pending_cr = False
        self._data_lines: list[str] = []

        self.event_count = 0
        self.saw_any_event = False
        self.saw_content = False
        self.saw_tool_calls = False
        self.saw_done = False
        self.saw_error_frame = False
        self.error_payload: Any = None
        self.finish_reason: str | None = None
        self.text_chunks: list[str] = []
        self.text_bytes = 0
        self.aggregator = ToolCallAggregator(max_calls=max_calls, max_args_bytes=max_args_bytes)

    def feed(self, chunk: bytes) -> dict[str, bool]:
        """Feed raw bytes and return flags indicating milestones crossed during this chunk."""
        before_any = self.saw_any_event
        before_content = self.saw_content
        before_tc = self.saw_tool_calls
        before_done = self.saw_done

        if chunk:
            decoded = self._decoder.decode(chunk, final=False)
            self._process_text(decoded)

        return {
            "first_event": (not before_any) and self.saw_any_event,
            "first_content": (not before_content) and self.saw_content,
            "saw_tool_calls": (not before_tc) and self.saw_tool_calls,
            "saw_done": (not before_done) and self.saw_done,
        }

    def finalize(self) -> None:
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._process_text(tail)
        if self._pending_cr:
            self._pending_cr = False
            self._handle_line(self._line_buf)
            self._line_buf = ""
        elif self._line_buf:
            self._handle_line(self._line_buf)
            self._line_buf = ""
        if self._data_lines:
            self._dispatch_event()

    def _process_text(self, s: str) -> None:
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if self._pending_cr:
                self._pending_cr = False
                if ch == "\n":
                    i += 1
                    continue
            if ch == "\r":
                self._handle_line(self._line_buf)
                self._line_buf = ""
                self._pending_cr = True
            elif ch == "\n":
                self._handle_line(self._line_buf)
                self._line_buf = ""
            else:
                self._line_buf += ch
            i += 1

    def _handle_line(self, line: str) -> None:
        if line == "":
            if self._data_lines:
                self._dispatch_event()
            return
        if line.startswith(":"):
            # Heartbeat / SSE comment: counts as an event arrival (t0) but NOT content (t1)
            self.saw_any_event = True
            return
        if line.startswith("data:"):
            payload = line[5:]
            if payload.startswith(" "):
                payload = payload[1:]
            self._data_lines.append(payload)
            self.saw_any_event = True
            return
        # Other SSE fields (event:, id:, retry:) mark event arrival without content
        if ":" in line:
            self.saw_any_event = True

    def _dispatch_event(self) -> None:
        data_str = "\n".join(self._data_lines).strip()
        self._data_lines.clear()
        if not data_str:
            return
        self.event_count += 1
        self.saw_any_event = True
        if data_str == "[DONE]":
            self.saw_done = True
            return
        try:
            obj = json.loads(data_str)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        if "error" in obj and obj["error"]:
            self.saw_error_frame = True
            self.error_payload = obj["error"]
            return
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            return
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            c_idx = ch.get("index", 0)
            if not isinstance(c_idx, int):
                c_idx = 0
            fr = ch.get("finish_reason")
            if isinstance(fr, str) and fr:
                self.finish_reason = fr
            delta = ch.get("delta")
            if isinstance(delta, dict):
                # Only non-empty delta.content starts t1 and counts toward text
                content = delta.get("content")
                if isinstance(content, str) and content != "":
                    self.saw_content = True
                    self.text_chunks.append(content)
                    self.text_bytes += len(content.encode("utf-8"))
                tcs = delta.get("tool_calls")
                if isinstance(tcs, list) and tcs:
                    self.saw_tool_calls = True
                    self.aggregator.feed_delta(c_idx, tcs)
            # Also support non-delta message fallback if an upstream emits full message frame
            msg = ch.get("message")
            if isinstance(msg, dict):
                content = msg.get("content")
                if isinstance(content, str) and content != "":
                    self.saw_content = True
                    self.text_chunks.append(content)
                    self.text_bytes += len(content.encode("utf-8"))
                tcs = msg.get("tool_calls")
                if isinstance(tcs, list) and tcs:
                    self.saw_tool_calls = True
                    self.aggregator.feed_delta(c_idx, tcs)

    @property
    def text(self) -> str:
        return "".join(self.text_chunks)

    @property
    def is_clean_complete(self) -> bool:
        """Complete successful termination requires matching finish_reason AND [DONE] frame."""
        return (
            self.saw_done
            and not self.saw_error_frame
            and self.finish_reason in ("stop", "tool_calls", "length", "function_call")
        )


def decide_guard_action(ctx: GuardContext, obs: StreamObservation, cfg: GuardConfig | None = None) -> GuardDecision:
    """Pure state-machine decision function shared by live streaming, non-streaming, and offline fixtures."""
    gcfg = cfg or GuardConfig()

    # 1. Client cancellation always stops immediately (no retry)
    if obs.kind == "cancel":
        return GuardDecision(action="stop", signal=SIG_NONE, reason="client_cancel")

    # 2. Non-200 HTTP errors (e.g. 400/401/403/429) preserve as-is, never semantically retry
    if obs.kind in ("429", "http_error") or obs.http_status != 200:
        return GuardDecision(action="preserve", signal=SIG_NONE, reason=f"http_{obs.http_status or obs.kind}")

    # 3. Unexpected EOF / stream truncation
    if obs.kind == "unexpected_eof":
        if obs.committed:
            return GuardDecision(action="stream_error", signal=SIG_NONE, reason="unexpected_eof_committed")
        if ctx.mode in ("required", "named"):
            return GuardDecision(action="contract_error", signal=SIG_NONE, reason="unexpected_eof")
        return GuardDecision(action="stream_error", signal=SIG_NONE, reason="unexpected_eof")

    # 4. Structured tool call path (closes semantic retry immediately)
    if obs.kind in ("valid_call", "wrong_name", "invalid_json", "partial_call") or obs.saw_tool_calls:
        if obs.kind == "partial_call" or not obs.complete:
            if obs.committed:
                return GuardDecision(action="stream_error", signal=SIG_NONE, reason="partial_call_committed")
            return GuardDecision(action="contract_error", signal=SIG_NONE, reason="partial_call", contract_error="incomplete_tool_call")

        if obs.kind == "wrong_name":
            return GuardDecision(action="contract_error", signal=SIG_NONE, reason="wrong_name", contract_error="wrong_tool_name")
        if obs.kind == "invalid_json":
            return GuardDecision(action="contract_error", signal=SIG_NONE, reason="invalid_json", contract_error="invalid_tool_arguments")

        if obs.tool_calls:
            ok, err = validate_tool_calls(
                obs.tool_calls,
                declared_tools=ctx.declared_tools,
                mode=ctx.mode,
                named_tool=ctx.named_tool,
                max_calls=gcfg.max_tool_calls,
                max_args_bytes=gcfg.max_tool_args_bytes,
            )
            if not ok:
                if obs.committed:
                    return GuardDecision(action="stream_error", signal=SIG_NONE, reason="invalid_call_committed", contract_error=err)
                return GuardDecision(action="contract_error", signal=SIG_NONE, reason="invalid_call", contract_error=err)
        elif not obs.tool_contract_ok:
            if obs.committed:
                return GuardDecision(action="stream_error", signal=SIG_NONE, reason="invalid_call_committed", contract_error=obs.tool_contract_error)
            return GuardDecision(action="contract_error", signal=SIG_NONE, reason="invalid_call", contract_error=obs.tool_contract_error)

        return GuardDecision(action="pass", signal=SIG_NONE, reason="valid_tool_call")

    # 5. Committed downstream stream cannot be retried or converted to pre-commit contract_error
    if obs.committed:
        if ctx.mode in ("required", "named"):
            return GuardDecision(action="stream_error", signal=SIG_NONE, reason="committed_without_tool_call")
        return GuardDecision(action="pass", signal=SIG_NONE, reason="already_committed")

    # 6. Check hold-window deadline strictly (< 180 ms after first content AND < 250 ms total from first event)
    total_ms = float(obs.prelude_ms) + float(obs.finish_after_ms)
    window_expired = bool(
        obs.window_expired
        or float(obs.prelude_ms) >= gcfg.prelude_ms
        or float(obs.finish_after_ms) >= gcfg.content_ms
        or total_ms >= gcfg.prelude_ms
    )

    # 7. Classify completed plain text
    signal = classify_text_signal(obs.text, user_asked_for_link=ctx.user_asked_for_link)

    # Real authorization / permission / limit / policy blockers ALWAYS preserve (never rerun, never swallow)
    if signal in PRESERVE_SIGNALS:
        return GuardDecision(action="preserve", signal=signal, reason=signal.lower(), window_expired=window_expired)

    # tool_choice=none never triggers semantic retry or tool contract error
    if ctx.mode == "none":
        return GuardDecision(action="pass", signal=signal, reason="mode_none", window_expired=window_expired)

    # 8. Strict admission gate for single neutral retry (WEB_CHIP or CAP_MISMATCH only)
    strong_signal = signal in (SIG_WEB_CHIP, SIG_CAP_MISMATCH)
    can_correct = (
        strong_signal
        and ctx.guard_mode == "correct_once"
        and ctx.mode in ("auto", "omitted", "required", "named")
        and ctx.local_task
        and ctx.capability_verified
        and ctx.read_only
        and ctx.remaining_retries >= 1
        and ctx.single_candidate
        and ctx.stateless
        and obs.complete
        and not window_expired
        and not obs.reader_leaked
    )
    if can_correct:
        return GuardDecision(action="correct_once", signal=signal, reason=signal, window_expired=False)

    # 9. Failure / pass handling when not correcting
    if ctx.mode in ("required", "named"):
        # Strong tool contract unsatisfied and not a real blocker -> pre-commit contract error
        fail_reason = "window_expired" if window_expired else (signal.lower() if signal != SIG_NONE else "missing_tool_call")
        return GuardDecision(
            action="contract_error",
            signal=signal,
            reason=fail_reason,
            window_expired=window_expired,
            contract_error="required_tool_call_missing",
        )

    # auto / omitted: preserve original legal plain-text reply
    pass_reason = "window_expired" if window_expired else (
        "observe_only" if (strong_signal and ctx.guard_mode != "correct_once") else "pass_text"
    )
    return GuardDecision(action="pass", signal=signal, reason=pass_reason, window_expired=window_expired)


def build_correction_payload(original_payload: dict[str, Any], ctx: GuardContext) -> dict[str, Any]:
    """Rebuild a clean secondary request from the original payload copy.

    - Never mutates original_payload or writes back into caller history
    - Never changes tool_choice or expands tool permissions
    - If mixed toolset was present and narrowing is required, restricts outbound tools to approved read-only subset
    """
    out = copy.deepcopy(original_payload)
    # Remove any prior anchor text duplicate if present, and append one neutral contract-check instruction
    if ctx.narrow_to_read_only_tools and isinstance(out.get("tools"), list):
        narrowed = [spec for spec in out["tools"] if _tool_name_from_spec(spec) in ctx.read_only_tools]
        if narrowed:
            out["tools"] = narrowed

    msgs = out.get("messages")
    if not isinstance(msgs, list):
        msgs = []
        out["messages"] = msgs

    # Add neutral contract verification instruction as a system note (never altering tool_choice or user history)
    msgs.append({"role": "system", "content": NEUTRAL_CORRECTION_PROMPT})
    return out


class ReaderPool:
    """Concurrency semaphore + leak circuit-breaker for single-reader SSE hold threads."""

    def __init__(
        self,
        *,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT_READERS,
        leak_threshold: int = DEFAULT_LEAK_THRESHOLD,
    ) -> None:
        self._max = max(1, int(max_concurrent))
        self._sem = threading.Semaphore(self._max)
        self._leak_threshold = max(1, int(leak_threshold))
        self._lock = threading.Lock()
        self.total_leaks = 0
        self.consecutive_leaks = 0
        self.window_disabled = False
        self.active_readers = 0
        self.semaphore_denied_count = 0

    def try_acquire(self) -> bool:
        with self._lock:
            if self.window_disabled:
                return False
        acquired = self._sem.acquire(blocking=False)
        with self._lock:
            if not acquired:
                self.semaphore_denied_count += 1
                return False
            self.active_readers += 1
            return True

    def release(self) -> None:
        with self._lock:
            self.active_readers = max(0, self.active_readers - 1)
        self._sem.release()

    def record_clean_exit(self) -> None:
        with self._lock:
            self.consecutive_leaks = 0

    def record_leak(self) -> bool:
        """Record an unjoined reader leak; returns True if circuit breaker tripped."""
        with self._lock:
            self.total_leaks += 1
            self.consecutive_leaks += 1
            if self.consecutive_leaks >= self._leak_threshold:
                self.window_disabled = True
            return self.window_disabled

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_readers": self.active_readers,
                "total_leaks": self.total_leaks,
                "consecutive_leaks": self.consecutive_leaks,
                "window_disabled": self.window_disabled,
                "semaphore_denied_count": self.semaphore_denied_count,
            }


_EOF_SENTINEL = object()


class _ReaderError:
    __slots__ = ("exc",)

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc


class BoundedStreamReader:
    """Owns the single reader thread for one upstream HTTP response.

    Invariant: ONLY this reader thread calls `resp.read1(4096)` (or `read(4096)`) and closes `resp`
    and releases the `ReaderPool` slot in its `finally` block.
    """

    def __init__(
        self,
        resp: Any,
        pool: ReaderPool,
        *,
        chunk_bytes: int = READER_CHUNK_BYTES,
        queue_maxsize: int = READER_QUEUE_MAXSIZE,
        put_poll_sec: float = DEFAULT_QUEUE_PUT_POLL_SEC,
        cancel_join_sec: float = DEFAULT_CANCEL_JOIN_SEC,
    ) -> None:
        self._resp = resp
        self._pool = pool
        self._chunk_bytes = chunk_bytes
        self._put_poll_sec = put_poll_sec
        self._cancel_join_sec = cancel_join_sec
        self.queue: queue.Queue[Any] = queue.Queue(maxsize=queue_maxsize)
        self.cancel_event = threading.Event()
        self.finished_event = threading.Event()
        self._leaked = False
        self._thread = threading.Thread(target=self._run, name="relay-sse-reader", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _put_with_cancel(self, item: Any) -> bool:
        while not self.cancel_event.is_set():
            try:
                self.queue.put(item, timeout=self._put_poll_sec)
                return True
            except queue.Full:
                continue
        return False

    def _run(self) -> None:
        read_fn = getattr(self._resp, "read1", None) or self._resp.read
        try:
            while not self.cancel_event.is_set():
                chunk = read_fn(self._chunk_bytes)
                if not chunk:
                    self._put_with_cancel(_EOF_SENTINEL)
                    return
                if not self._put_with_cancel(chunk):
                    return
        except BaseException as exc:
            if not self.cancel_event.is_set():
                self._put_with_cancel(_ReaderError(exc))
        finally:
            try:
                close_fn = getattr(self._resp, "close", None)
                if callable(close_fn):
                    close_fn()
            except Exception:
                pass
            self.finished_event.set()
            self._pool.release()

    def cancel_and_join(self) -> bool:
        """Signal cancel, drain queue to unblock any full-queue put, and bounded-join reader.

        Returns True if the reader exited cleanly within `cancel_join_sec`, False if it leaked.
        """
        self.cancel_event.set()
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                break
        self._thread.join(timeout=self._cancel_join_sec)
        if self._thread.is_alive():
            self._leaked = True
            self._pool.record_leak()
            return False
        self._pool.record_clean_exit()
        return True

    @property
    def leaked(self) -> bool:
        return self._leaked


@dataclass
class HoldWindowResult:
    decision: GuardDecision
    buffered_chunks: list[bytes]
    parser: IncrementalSSEParser
    eof_reached: bool
    reader_error: BaseException | None
    t_first_event: float | None
    t_first_content: float | None
    hold_ms: float
    window_expired: bool
    reader_leaked: bool = False


def run_hold_window(
    reader: BoundedStreamReader,
    ctx: GuardContext,
    *,
    cfg: GuardConfig | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    client_cancelled_fn: Callable[[], bool] | None = None,
) -> HoldWindowResult:
    """Main request-thread hold loop: parses SSE incrementally within `min(t0+250ms, t1+180ms)`.

    Immediately releases (returns with `eof_reached=False`) as soon as ANY hold limit fires:
    - monotonic clock reaches `min(t0+prelude_ms, t1+content_ms)`
    - text bytes >= 1024 B, events >= 16, or buffered raw bytes >= 16 KiB
    - upstream stream error frame arrives (hand back for fallback/passthrough)
    - structured tool_calls appear on auto/omitted (closes semantic retry immediately)
    """
    gcfg = cfg or GuardConfig()
    parser = IncrementalSSEParser(
        max_calls=gcfg.max_tool_calls,
        max_args_bytes=gcfg.max_tool_args_bytes,
    )
    buffered: list[bytes] = []
    buffered_bytes = 0
    t_start = monotonic_fn()
    t0: float | None = None
    t1: float | None = None
    eof_reached = False
    reader_err: BaseException | None = None
    window_expired = False

    prelude_sec = gcfg.prelude_ms / 1000.0
    content_sec = gcfg.content_ms / 1000.0

    def _compute_deadline() -> float | None:
        if t0 is None:
            return None
        dl = t0 + prelude_sec
        if t1 is not None:
            dl = min(dl, t1 + content_sec)
        return dl

    is_mandatory_tool = ctx.mode in ("required", "named")

    while True:
        if client_cancelled_fn is not None and client_cancelled_fn():
            leaked = not reader.cancel_and_join()
            return HoldWindowResult(
                decision=GuardDecision(action="stop", signal=SIG_NONE, reason="client_cancel"),
                buffered_chunks=buffered,
                parser=parser,
                eof_reached=False,
                reader_error=None,
                t_first_event=t0,
                t_first_content=t1,
                hold_ms=round(max(0.0, (monotonic_fn() - t_start) * 1000.0), 2),
                window_expired=False,
                reader_leaked=leaked,
            )

        now = monotonic_fn()
        dl = _compute_deadline()
        if dl is not None and now >= dl:
            window_expired = True
            if not is_mandatory_tool:
                break

        # Before t0 arrives (upstream still thinking), or while buffering mandatory tool contract
        # after semantic-retry window expired, poll with bounded timeout so cancel stays responsive.
        if dl is None or (is_mandatory_tool and window_expired):
            wait_sec = 0.05
        else:
            wait_sec = max(0.001, dl - now)

        try:
            item = reader.queue.get(timeout=wait_sec)
        except queue.Empty:
            # Re-check deadline right after timeout
            if _compute_deadline() is not None and monotonic_fn() >= _compute_deadline():  # type: ignore[operator]
                window_expired = True
                if not is_mandatory_tool:
                    break
            continue

        now_after = monotonic_fn()
        if item is _EOF_SENTINEL:
            eof_reached = True
            parser.finalize()
            # Check deadline at completion moment (exact 180 ms / 250 ms disables correction)
            dl_end = _compute_deadline()
            if dl_end is not None and now_after >= dl_end:
                window_expired = True
            break

        if isinstance(item, _ReaderError):
            reader_err = item.exc
            parser.finalize()
            break

        chunk: bytes = item
        buffered.append(chunk)
        buffered_bytes += len(chunk)
        flags = parser.feed(chunk)
        if flags["first_event"] and t0 is None:
            t0 = now_after
        if flags["first_content"] and t1 is None:
            t1 = now_after

        # If SSE error frame arrived, stop holding immediately so caller can handle passthrough/fallback
        if parser.saw_error_frame:
            break

        # If [DONE] arrived cleanly, check deadline and exit loop
        if parser.saw_done:
            dl_done = _compute_deadline()
            if dl_done is not None and now_after >= dl_done:
                window_expired = True
            # Drain quick EOF if already complete
            eof_reached = True
            parser.finalize()
            break

        # Check hold limits: once exceeded, disable semantic retry; for auto/omitted release immediately
        # while mandatory required/named stays buffered up to max_tool_args_bytes so unvalidated output
        # is never delivered to downstream before contract verification.
        dl_now = _compute_deadline()
        if dl_now is not None and now_after >= dl_now:
            window_expired = True
            if not is_mandatory_tool:
                break

        if is_mandatory_tool:
            if buffered_bytes >= gcfg.max_tool_args_bytes:
                window_expired = True
                break
            continue

        if parser.saw_tool_calls:
            # Structured call appeared: semantic retry is closed immediately.
            # Keep bounded collection up to max_tool_args_bytes / deadline so invalid_call/wrong_name can be caught pre-commit
            if buffered_bytes >= gcfg.max_tool_args_bytes:
                window_expired = True
                break
            continue

        if (
            parser.text_bytes >= gcfg.max_text_bytes
            or parser.event_count >= gcfg.max_events
            or buffered_bytes >= gcfg.max_buffer_bytes
        ):
            window_expired = True
            break

    hold_ms = round(max(0.0, (monotonic_fn() - t_start) * 1000.0), 2)

    # Build StreamObservation for unified decision engine
    if reader_err is not None:
        obs = StreamObservation(
            kind="unexpected_eof",
            http_status=200,
            text=parser.text,
            committed=False,
            complete=False,
            window_expired=True,
        )
        decision = decide_guard_action(ctx, obs, gcfg)
        return HoldWindowResult(
            decision=decision,
            buffered_chunks=buffered,
            parser=parser,
            eof_reached=False,
            reader_error=reader_err,
            t_first_event=t0,
            t_first_content=t1,
            hold_ms=hold_ms,
            window_expired=True,
        )

    if parser.saw_error_frame:
        return HoldWindowResult(
            decision=GuardDecision(action="pass", signal=SIG_NONE, reason="sse_error_frame_passthrough"),
            buffered_chunks=buffered,
            parser=parser,
            eof_reached=eof_reached,
            reader_error=None,
            t_first_event=t0,
            t_first_content=t1,
            hold_ms=hold_ms,
            window_expired=True,
        )

    if not eof_reached and window_expired:
        if is_mandatory_tool:
            # Bounded pre-commit cap hit before mandatory tool call finished -> fail contract pre-commit (422)
            return HoldWindowResult(
                decision=GuardDecision(
                    action="contract_error",
                    signal=SIG_NONE,
                    reason="mandatory_tool_buffer_exceeded",
                    window_expired=True,
                    contract_error="tool_args_size_exceeded",
                ),
                buffered_chunks=buffered,
                parser=parser,
                eof_reached=False,
                reader_error=None,
                t_first_event=t0,
                t_first_content=t1,
                hold_ms=hold_ms,
                window_expired=True,
            )
        # Hold window expired before stream finished -> lock original attempt and stream through
        decision = GuardDecision(action="pass", signal=SIG_NONE, reason="hold_window_release", window_expired=True)
        return HoldWindowResult(
            decision=decision,
            buffered_chunks=buffered,
            parser=parser,
            eof_reached=False,
            reader_error=None,
            t_first_event=t0,
            t_first_content=t1,
            hold_ms=hold_ms,
            window_expired=True,
        )

    # Stream finished within hold window (or hit EOF early)
    prelude_ms = ((t1 - t0) * 1000.0) if (t0 is not None and t1 is not None) else 0.0
    finish_after_ms = ((monotonic_fn() - t1) * 1000.0) if t1 is not None else 0.0
    if parser.saw_tool_calls:
        calls = parser.aggregator.materialize()
        clean_done = parser.is_clean_complete and not parser.aggregator.overflowed
        obs = StreamObservation(
            kind="valid_call" if clean_done else "partial_call",
            http_status=200,
            text=parser.text,
            committed=False,
            prelude_ms=prelude_ms,
            finish_after_ms=finish_after_ms,
            complete=clean_done,
            finish_reason=parser.finish_reason,
            saw_done=parser.saw_done,
            saw_tool_calls=True,
            tool_calls=calls,
            window_expired=window_expired,
        )
    elif not parser.is_clean_complete:
        obs = StreamObservation(
            kind="unexpected_eof",
            http_status=200,
            text=parser.text,
            committed=False,
            prelude_ms=prelude_ms,
            finish_after_ms=finish_after_ms,
            complete=False,
            finish_reason=parser.finish_reason,
            saw_done=parser.saw_done,
            window_expired=window_expired,
        )
    else:
        obs = StreamObservation(
            kind="text",
            http_status=200,
            text=parser.text,
            committed=False,
            prelude_ms=prelude_ms,
            finish_after_ms=finish_after_ms,
            complete=True,
            finish_reason=parser.finish_reason,
            saw_done=parser.saw_done,
            window_expired=window_expired,
        )

    decision = decide_guard_action(ctx, obs, gcfg)

    # If decision is correct_once, ensure reader has cleanly exited before allowing caller to open a new request
    leaked = False
    if decision.action == "correct_once":
        clean_exit = reader.cancel_and_join()
        if not clean_exit:
            leaked = True
            # v2 L112: old reader did not finish -> forbid issuing new request
            decision = GuardDecision(
                action="pass" if ctx.mode in ("auto", "omitted") else "contract_error",
                signal=decision.signal,
                reason="reader_leak_aborted_retry",
                window_expired=True,
            )

    return HoldWindowResult(
        decision=decision,
        buffered_chunks=buffered,
        parser=parser,
        eof_reached=eof_reached,
        reader_error=None,
        t_first_event=t0,
        t_first_content=t1,
        hold_ms=hold_ms,
        window_expired=window_expired,
        reader_leaked=leaked,
    )


def evaluate_nonstream_completion(
    raw_body: bytes,
    ctx: GuardContext,
    *,
    cfg: GuardConfig | None = None,
) -> GuardDecision:
    """Evaluate a completed non-streaming JSON chat.completion response using the exact same guard engine."""
    gcfg = cfg or GuardConfig()
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return GuardDecision(action="pass", signal=SIG_NONE, reason="non_json_passthrough")
    if not isinstance(parsed, dict):
        return GuardDecision(action="pass", signal=SIG_NONE, reason="non_dict_passthrough")
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return GuardDecision(action="pass", signal=SIG_NONE, reason="no_choices_passthrough")
    ch0 = choices[0]
    msg = ch0.get("message") if isinstance(ch0.get("message"), dict) else {}
    fr = ch0.get("finish_reason")
    tcs = msg.get("tool_calls")
    content = msg.get("content") if isinstance(msg.get("content"), str) else ""

    if isinstance(tcs, list) and tcs:
        obs = StreamObservation(
            kind="valid_call",
            http_status=200,
            text=content,
            committed=False,
            complete=True,
            finish_reason=str(fr) if fr else "tool_calls",
            saw_done=True,
            saw_tool_calls=True,
            tool_calls=tcs,
        )
    else:
        obs = StreamObservation(
            kind="text",
            http_status=200,
            text=content,
            committed=False,
            complete=True,
            finish_reason=str(fr) if fr else "stop",
            saw_done=True,
            saw_tool_calls=False,
        )
    return decide_guard_action(ctx, obs, gcfg)


class PassiveStreamObserver:
    """Zero-delay, bounded passive SSE classifier for passthrough / observe streams (WO-04 v2.1).

    Never delays headers or chunks; bounds accumulated text to `max_text_bytes` (default 16 KiB)
    and outputs strictly de-identified enum/count telemetry on stream completion.
    """

    def __init__(self, *, max_text_bytes: int = PASSIVE_MAX_TEXT_BYTES) -> None:
        self._max_text_bytes = max(1024, int(max_text_bytes))
        self._parser = IncrementalSSEParser()
        self.text_truncated = False
        self.saw_any_bytes = False

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.saw_any_bytes = True
        self._parser.feed(chunk)
        if self._parser.text_bytes > self._max_text_bytes:
            # Cap stored text chunks to keep memory strictly bounded
            joined = "".join(self._parser.text_chunks)
            raw = joined.encode("utf-8")[: self._max_text_bytes]
            capped = raw.decode("utf-8", errors="ignore")
            self._parser.text_chunks = [capped]
            self._parser.text_bytes = len(capped.encode("utf-8"))
            self.text_truncated = True

    @property
    def is_protocol_complete(self) -> bool:
        return self._parser.is_clean_complete

    @property
    def saw_done(self) -> bool:
        return self._parser.saw_done

    @property
    def saw_error_frame(self) -> bool:
        return self._parser.saw_error_frame

    def finalize_telemetry(
        self,
        ctx: GuardContext | None,
        cfg: GuardConfig | None = None,
        *,
        completed: bool = True,
    ) -> dict[str, Any]:
        gcfg = cfg or GuardConfig()
        mode_str = ctx.guard_mode if ctx is not None else gcfg.guard_mode
        if ctx is None or not self.saw_any_bytes:
            return {
                "guard_mode": mode_str,
                "guard_checked": False,
                "guard_signal": SIG_UNDECIDABLE,
                "guard_eligible": False,
                "guard_action": "undecidable",
                "guard_recovery_ok": None,
                "guard_hold_ms": 0.0,
                "guard_window_expired": False,
                "guard_reader_leaked": False,
            }

        self._parser.finalize()
        if not completed:
            return {
                "guard_mode": mode_str,
                "guard_checked": False,
                "guard_signal": SIG_UNDECIDABLE,
                "guard_eligible": False,
                "guard_action": "undecidable",
                "guard_recovery_ok": None,
                "guard_hold_ms": 0.0,
                "guard_window_expired": False,
                "guard_reader_leaked": False,
            }

        if self._parser.saw_error_frame:
            return {
                "guard_mode": mode_str,
                "guard_checked": True,
                "guard_signal": SIG_NONE,
                "guard_eligible": False,
                "guard_action": "stream_error",
                "guard_recovery_ok": None,
                "guard_hold_ms": 0.0,
                "guard_window_expired": False,
                "guard_reader_leaked": False,
            }

        # Distinguish transport EOF from protocol-complete termination (requires [DONE] + valid finish_reason)
        if not self._parser.is_clean_complete:
            partial_signal = (
                classify_text_signal(self._parser.text, user_asked_for_link=ctx.user_asked_for_link)
                if (not self._parser.saw_tool_calls and self._parser.text)
                else SIG_NONE
            )
            return {
                "guard_mode": mode_str,
                "guard_checked": True,
                "guard_signal": partial_signal,
                "guard_eligible": False,
                "guard_action": "stream_incomplete",
                "guard_recovery_ok": None,
                "guard_hold_ms": 0.0,
                "guard_window_expired": False,
                "guard_reader_leaked": False,
            }

        if self._parser.saw_tool_calls:
            calls = self._parser.aggregator.materialize()
            ok, err = validate_tool_calls(
                calls,
                declared_tools=ctx.declared_tools,
                mode=ctx.mode,
                named_tool=ctx.named_tool,
                max_calls=gcfg.max_tool_calls,
                max_args_bytes=gcfg.max_tool_args_bytes,
            )
            return {
                "guard_mode": mode_str,
                "guard_checked": True,
                "guard_signal": SIG_NONE,
                "guard_eligible": False,
                "guard_action": "pass" if ok else "contract_mismatch_observed",
                "guard_recovery_ok": None,
                "guard_hold_ms": 0.0,
                "guard_window_expired": False,
                "guard_reader_leaked": False,
            }

        signal = classify_text_signal(self._parser.text, user_asked_for_link=ctx.user_asked_for_link)
        strong_signal = signal in (SIG_WEB_CHIP, SIG_CAP_MISMATCH)
        would_be_eligible = bool(
            strong_signal
            and ctx.mode in ("auto", "omitted", "required", "named")
            and ctx.local_task
            and ctx.capability_verified
            and ctx.read_only
            and ctx.single_candidate
            and ctx.stateless
            and self._parser.is_clean_complete
        )
        if signal in PRESERVE_SIGNALS:
            action = "preserve"
        elif strong_signal:
            action = "observe_only"
        else:
            action = "pass"
        return {
            "guard_mode": mode_str,
            "guard_checked": True,
            "guard_signal": signal,
            "guard_eligible": would_be_eligible,
            "guard_action": action,
            "guard_recovery_ok": None,
            "guard_hold_ms": 0.0,
            "guard_window_expired": False,
            "guard_reader_leaked": False,
        }


def build_passive_nonstream_telemetry(
    raw_body: bytes,
    ctx: GuardContext | None,
    cfg: GuardConfig | None = None,
) -> dict[str, Any]:
    """Zero-delay passive telemetry classifier for non-streaming JSON chat completions."""
    gcfg = cfg or GuardConfig()
    mode_str = ctx.guard_mode if ctx is not None else gcfg.guard_mode
    if ctx is None or not raw_body:
        return {
            "guard_mode": mode_str,
            "guard_checked": False,
            "guard_signal": SIG_UNDECIDABLE,
            "guard_eligible": False,
            "guard_action": "undecidable",
            "guard_recovery_ok": None,
            "guard_hold_ms": 0.0,
            "guard_window_expired": False,
            "guard_reader_leaked": False,
        }
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {
            "guard_mode": mode_str,
            "guard_checked": False,
            "guard_signal": SIG_UNDECIDABLE,
            "guard_eligible": False,
            "guard_action": "undecidable",
            "guard_recovery_ok": None,
            "guard_hold_ms": 0.0,
            "guard_window_expired": False,
            "guard_reader_leaked": False,
        }
    choices = parsed.get("choices") if isinstance(parsed, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return {
            "guard_mode": mode_str,
            "guard_checked": False,
            "guard_signal": SIG_UNDECIDABLE,
            "guard_eligible": False,
            "guard_action": "undecidable",
            "guard_recovery_ok": None,
            "guard_hold_ms": 0.0,
            "guard_window_expired": False,
            "guard_reader_leaked": False,
        }
    msg = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        ok, _ = validate_tool_calls(
            tcs,
            declared_tools=ctx.declared_tools,
            mode=ctx.mode,
            named_tool=ctx.named_tool,
            max_calls=gcfg.max_tool_calls,
            max_args_bytes=gcfg.max_tool_args_bytes,
        )
        return {
            "guard_mode": mode_str,
            "guard_checked": True,
            "guard_signal": SIG_NONE,
            "guard_eligible": False,
            "guard_action": "pass" if ok else "contract_mismatch_observed",
            "guard_recovery_ok": None,
            "guard_hold_ms": 0.0,
            "guard_window_expired": False,
            "guard_reader_leaked": False,
        }
    content = msg.get("content") if isinstance(msg.get("content"), str) else ""
    signal = classify_text_signal(content[:PASSIVE_MAX_TEXT_BYTES], user_asked_for_link=ctx.user_asked_for_link)
    strong_signal = signal in (SIG_WEB_CHIP, SIG_CAP_MISMATCH)
    would_be_eligible = bool(
        strong_signal
        and ctx.mode in ("auto", "omitted", "required", "named")
        and ctx.local_task
        and ctx.capability_verified
        and ctx.read_only
        and ctx.single_candidate
        and ctx.stateless
    )
    action = "preserve" if signal in PRESERVE_SIGNALS else ("observe_only" if strong_signal else "pass")
    return {
        "guard_mode": mode_str,
        "guard_checked": True,
        "guard_signal": signal,
        "guard_eligible": would_be_eligible,
        "guard_action": action,
        "guard_recovery_ok": None,
        "guard_hold_ms": 0.0,
        "guard_window_expired": False,
        "guard_reader_leaked": False,
    }
