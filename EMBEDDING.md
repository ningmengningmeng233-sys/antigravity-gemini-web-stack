# 外部程序集成与便携打包指南（v3.0.1）

本技术栈已完成彻底的前后端解耦：**无头后端核心（`8083` Go 网页网关 + `8084` Python 中转与大上下文守卫 + 单实例保活看门狗）**不依赖任何固定盘符、固定用户名、固定代理端口或桌面界面，可直接嵌入其他桌面软件、CLI、工作流启动器或便携绿色包。

---

## 一、最小可嵌入文件清单

仅嵌入无头后端时，只需携带以下文件（**零 Python 第三方依赖**，纯 Python 3.10+ 标准库；网关为单文件静态编译 Go 二进制）：

```text
<stack_root>/
├── gemini-web2api-go.exe          # 网页版核心网关（从 GitHub Release 下载或 scripts/build-gateway.ps1 编译）
├── sync-extension/                # Chrome / Edge / ego 通用 Cookie 同步扩展
├── config.example.json            # 8083 网关监听配置模板（默认 127.0.0.1）
├── stack-config.example.json      # 8084 中转、预算、守卫与代理自动探测模板
├── runtime/python/                # 可选：放入 Windows 绿色嵌入式 Python（pythonw.exe / python.exe）
└── tools/
    ├── runtime_config.py          # 统一配置层与自动发现
    ├── local-relay.py             # 8084 中转（OpenAI + Anthropic + MCP + 断连秒级透传）
    ├── relay_budget.py            # 三层渐进式上下文预算（480KB 附件可读区 + 原子工具组保护）
    ├── relay_guard.py             # 工具调用结构契约校验与观察守卫
    ├── relay_cite.py              # [cite:...] 流式引用标号清洗
    ├── relay_anthropic.py         # Anthropic /v1/messages <-> OpenAI SSE 双向转换
    ├── service-watchdog.py        # 单实例后台保活、代理自愈与维护锁响应
    ├── start-all.py               # 启动器（支持 --headless）
    ├── health-check.py            # 全链路健康体检（支持 --headless --json）
    ├── stack-ctl.py               # 面向外部程序的统一控制面 CLI
    └── bootstrap-stack.py         # 新机器首次配置初始化、密钥对齐与推荐参数写入
```

> **脱敏红线**：分发或迁移到其他电脑时，**切勿携带**原电脑的 `api-key.txt`、`admin-token.txt`、`data/gemini.db`（内含账号 Cookie）、`relay-observe.jsonl` 及 `*.log` / `backups/`。新电脑运行 `bootstrap-stack.py init-files` 或 `stack-ctl.py init-secrets` 会自动生成本机独立随机密钥。

---

## 二、标准接入命令（供宿主程序调用）

所有控制面命令均支持 `--json`，通过标准输出返回结构化 JSON（退出码 `0` 表示就绪，`1` 表示异常）：

```powershell
# 1. 新机器首次初始化：复制默认配置并生成本机独立随机密钥（绝不覆盖已有文件）
python tools/bootstrap-stack.py init-files --json

# 2. 宿主程序启动钩子（最常用）：无头拉起 8083 + 8084 + 看门狗，不启动任何 GUI
python tools/stack-ctl.py ensure-ready --init-secrets --json

# 3. 首次启动后对齐 8083 API Key 并应用 v3.0.1 防降级/并发推荐参数
python tools/bootstrap-stack.py sync-gateway --apply-gateway-tuning --json

# 4. 查询当前运行状态与接入端点（只读、不触发重启）
python tools/stack-ctl.py status --json

# 5. 运行无头模式健康体检
python tools/stack-ctl.py health --headless --json

# 6. 优雅排空在途请求并停止本目录对应服务（带 maintenance.lock，防止看门狗误拉起）
python tools/stack-ctl.py stop --json
```

`ensure-ready --json` 返回的标准本地接入点：
- `relay.openai_base_url`：OpenAI 兼容接口（默认 `http://127.0.0.1:8084/v1`，中转自动注入本机 `api-key.txt`）
- Anthropic 兼容接口：`http://127.0.0.1:8084/v1/messages`（供 Claude Code CLI 等 Anthropic SDK 客户端直接接入）
- `relay.mcp_url`：网页版画图（Nano Banana 2K/透明底）/ 音乐 / 视频 / 搜索 MCP 端点（默认 `http://127.0.0.1:8084/mcp`）
- `relay.health_url`：毫秒级探活与在途请求水位端点（默认 `http://127.0.0.1:8084/_relay/health`）
- `gateway.base_url`：上游网页网关管理后台（默认 `http://127.0.0.1:8083`，**8084 严禁转发任何 `/admin/*` 路由**）

---

## 三、配置优先级与环境变量覆盖

配置生效优先级：**命令行参数 > `WEBQUOTA_*` 环境变量 > `stack-config.json` > 零配置自动发现**。

| 环境变量 | 说明 | 示例 |
|---|---|---|
| `WEBQUOTA_ROOT` | 覆盖技术栈根目录 | `D:\MyApp\vendor\webquota` |
| `WEBQUOTA_CONFIG` | 指定自定义 JSON 配置文件 | `D:\MyApp\config\webquota.json` |
| `WEBQUOTA_GATEWAY_PORT` | 上游网关端口（默认 `8083`） | `18083` |
| `WEBQUOTA_RELAY_PORT` | 本机中转端口（默认 `8084`） | `18084` |
| `WEBQUOTA_PROXY_URL` | 出口代理；`auto` 自动探测常见端口；`none` 直连 | `http://127.0.0.1:7890` |
| `WEBQUOTA_PYTHON` / `WEBQUOTA_PYTHONW` | 指定 Python 解释器路径 | `runtime\python\pythonw.exe` |
| `WEBQUOTA_WATCHDOG_ENABLED` | 是否启动后台保活看门狗（`1`/`0`） | `1` |
| `WEBQUOTA_LAB_ENABLED` | 是否启用 Antigravity Lab 桌面层（`1`/`0`） | `0` |
| `WEBQUOTA_CONTEXT_LENGTH` | 对外声明上下文窗口上限（默认 `1000000`） | `1000000` |
| `WEBQUOTA_BUDGET_MODE` | 上下文预算模式（`off` / `shadow` / `apply`） | `apply` |
| `WEBQUOTA_GUARD_MODE` | 工具契约守卫模式（默认 `observe`） | `observe` |

> **多实例隔离**：当 `WEBQUOTA_RELAY_PORT` 改为非 `8084` 端口时，看门狗单实例 Windows 命名互斥锁会自动切换为 `Local\WebQuotaWatchdogMutex_<端口>`，可在同一台机器安全并存多套独立栈。
