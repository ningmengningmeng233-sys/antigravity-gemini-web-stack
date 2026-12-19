# 外部程序集成、跨平台与容器化部署指南（v3.2.0）

本技术栈已完成彻底的前后端解耦与四端适配：**无头后端核心（`8083` Go 网页网关 + `8084` Python 多协议中转与大上下文守卫 + 跨平台单实例保活看门狗）**不依赖任何固定盘符、固定用户名、固定代理端口或桌面界面，可直接嵌入 Windows / macOS / Linux 桌面软件、CLI、工作流启动器、便携绿色包，或通过 Docker 容器独立运行。

---

## 一、最小可嵌入文件清单

仅嵌入无头后端时，只需携带以下文件（**零 Python 第三方依赖**，纯 Python 3.10+ 标准库；网关为单文件零 CGO 静态编译 Go 二进制）：

```text
<stack_root>/
├── gemini-web2api-go[.exe]        # 网页版核心网关（五端预编译包或 scripts/build-gateway.{ps1,sh} 编译）
├── sync-extension/                # Chrome / Edge / ego 通用 Cookie 同步扩展
├── config.example.json            # 8083 网关监听配置模板（默认 127.0.0.1）
├── stack-config.example.json      # 8084 中转、4 协议路由、预算、守卫与多代理池模板
├── runtime/python/                # 可选：放入绿色嵌入式 Python（Windows pythonw.exe / Unix bin/python3）
└── tools/
    ├── runtime_config.py          # 统一配置层、跨平台路径发现与多代理池解析
    ├── local-relay.py             # 8084 中转入口（OpenAI Chat/Responses + Anthropic + Google v1beta + MCP）
    ├── relay_transport.py         # 上游连接管理与毫秒级断连透传
    ├── relay_observability.py     # 结构化可观测日志（含 ?key= 自动脱敏）
    ├── relay_preprocess.py        # 480KB 高速上下文预处理
    ├── relay_budget.py            # 三层渐进式上下文预算（480KB 附件可读区 + 原子工具组保护）
    ├── relay_guard.py             # 工具调用结构契约校验与观察守卫
    ├── relay_cite.py              # [cite:...] 流式引用标号清洗
    ├── relay_anthropic.py         # Anthropic /v1/messages <-> OpenAI SSE 双向转换
    ├── relay_anthropic_handler.py # Anthropic 路由处理与晚到思考过滤
    ├── relay_stream.py            # 上游 SSE 流式转发与延迟提交门禁
    ├── relay_fallback.py          # 非流式回退与错误收口
    ├── service-watchdog.py        # 跨平台单实例保活（Windows 互斥锁 / POSIX fcntl.flock）、代理自愈与维护锁
    ├── start-all.py               # 启动器（支持 --headless）
    ├── health-check.py            # 全链路健康体检（含多代理池探测，支持 --headless --json）
    ├── stack-ctl.py               # 面向外部程序的统一控制面 CLI
    └── bootstrap-stack.py         # 新机器初始化、密钥对齐、推荐参数写入与多代理池同步/重平衡
```

> **脱敏红线**：分发或迁移到其他电脑时，**切勿携带**原电脑的 `api-key.txt`、`admin-token.txt`、`data/gemini.db`（内含账号 Cookie）、`relay-observe.jsonl` 及 `*.log` / `backups/`。新电脑运行 `bootstrap-stack.py init-files` 或 `stack-ctl.py init-secrets` 会自动生成本机独立随机密钥。

---

## 二、标准接入命令（供宿主程序调用）

所有控制面命令在 Windows / macOS / Linux 上均一致，并支持 `--json` 输出结构化 JSON（退出码 `0` 表示就绪，`1` 表示异常）：

```bash
# 1. 新机器首次初始化：复制默认配置并生成本机独立随机密钥（绝不覆盖已有文件）
python3 tools/bootstrap-stack.py init-files --json

# 2. 宿主程序启动钩子（最常用）：无头拉起 8083 + 8084 + 看门狗，不启动任何 GUI
python3 tools/stack-ctl.py ensure-ready --init-secrets --json

# 3. 首次启动后对齐 8083 API Key、写入 v3.2.0 推荐参数，并按需同步多代理池与重平衡
python3 tools/bootstrap-stack.py sync-gateway --apply-gateway-tuning --rebalance-proxies --json

# 4. 查询当前运行状态与接入端点（只读、不触发重启）
python3 tools/stack-ctl.py status --json

# 5. 运行无头模式健康体检（含多代理池连通与账号绑定汇总）
python3 tools/stack-ctl.py health --headless --json

# 6. 优雅排空在途请求并停止本目录对应服务（带 maintenance.lock，防止看门狗误拉起）
python3 tools/stack-ctl.py stop --json
```

`ensure-ready --json` 与 `8084` 暴露的标准本地接入点：
- **OpenAI Chat Completions**：`http://127.0.0.1:8084/v1/chat/completions`、`GET /v1/models`
- **OpenAI Responses API**：`http://127.0.0.1:8084/v1/responses`（适配 Codex CLI / 新版 OpenAI SDK）
- **Anthropic Messages API**：`http://127.0.0.1:8084/v1/messages`（适配 Claude Code CLI / Anthropic SDK）
- **Google GenAI 原生 API**：`GET http://127.0.0.1:8084/v1beta/models`、`POST /v1beta/models/{model}:{generateContent|streamGenerateContent|countTokens}`（支持 `?alt=sse`；查询参数 `?key=` 自动脱敏不落日志）
- **多媒体与搜索 MCP**：`http://127.0.0.1:8084/mcp`（Nano Banana 2K/透明底生图、音乐/视频、网页搜索）
- **毫秒级探活**：`http://127.0.0.1:8084/_relay/health`
- **上游管理后台**：`http://127.0.0.1:8083/admin`（**8084 严格拦截所有 `/admin/*`、`/.well-known/*`、路径穿越及非法动作，统一返回 `403`**）

---

## 三、多代理池自动同步与管理 API（一账号一独立出口）

在 `stack-config.json` 中配置 `proxy.pool`（或注入环境变量 `WEBQUOTA_PROXY_POOL_JSON` / `PROXY_POOL_JSON`）后，运行 `bootstrap-stack.py sync-gateway --rebalance-proxies` 即可幂等同步节点至 8083，并为所有**已启用账号**按「最少绑定 → 高权重 → 低失败 → 小 ID」均匀分配独立代理（停用账号不会被改动）：

```json
{
  "proxy": {
    "url": "auto",
    "strict_binding": false,
    "pool": [
      { "name": "proxy-hk-1", "url": "http://127.0.0.1:7897", "weight": 1, "enabled": true },
      { "name": "proxy-jp-2", "url": "socks5://127.0.0.1:10808", "weight": 1, "enabled": true }
    ]
  }
}
```

8083 管理面新增的代理隔离接口（均需携带 `Authorization: Bearer <admin-token.txt>`）：
- `GET /admin/api/cookies`：每个账号对象新增 `proxy_id`、`proxy_name`、`proxy_enabled`、`proxy_fail_count`。
- `PUT / PATCH / POST /admin/api/cookies`：支持显式绑定 `proxy_id` 或传 `0` 清除绑定（指向不存在代理返回 `400`）。
- `POST /admin/api/proxies/{id}/check`：实时探测该代理节点连通性与耗时（8 秒超时，支持 `reset_on_ok` 自动清零失败计数），返回 `{ "ok": true, "latency_ms": ... }`。
- `POST /admin/api/proxies/rebalance`：对当前所有已启用账号执行均衡重分配。

---

## 四、Docker 无头集成

内置多阶段 `Dockerfile`（非 root `10001:10001` 运行，零 CGO 静态编译网关 + `python:3.12-slim`）与 `scripts/docker-entrypoint.py`（统一托管 8083 + 8084 并在 `SIGTERM` / `SIGINT` 时按中转 → 网关逆序优雅停机）：

```bash
# Linux 宿主机建议先创建持久化卷目录并授权 10001:10001
mkdir -p ./data && chown -R 10001:10001 ./data

# 默认仅映射宿主机 127.0.0.1:8084（容器内 8083 默认仅 127.0.0.1 不对外暴露）
docker compose up -d --build

# 如需从宿主机浏览器打开 http://127.0.0.1:8083/admin 导入账号：
GATEWAY_HOST=0.0.0.0 docker compose up -d
```

容器内持久化文件全部落在 `/data`（对应宿主机 `./data`）：`gemini.db`、`api-key.txt`、`admin-token.txt`、`config.json`、`stack-config.json`、`relay-observe.jsonl`。

---

## 五、配置优先级与环境变量覆盖

配置生效优先级：**命令行参数 > `WEBQUOTA_*` 环境变量 > `stack-config.json` > 零配置自动发现**。

| 环境变量 | 说明 | 示例 |
|---|---|---|
| `WEBQUOTA_ROOT` | 覆盖技术栈根目录（容器内默认 `/data`） | `/opt/webquota` 或 `D:\MyApp\vendor\webquota` |
| `WEBQUOTA_CONFIG` | 指定自定义 JSON 配置文件 | `/etc/webquota/stack-config.json` |
| `WEBQUOTA_GATEWAY_HOST` / `GATEWAY_HOST` | 上游网关监听地址（宿主机强制 `127.0.0.1`） | `127.0.0.1` |
| `WEBQUOTA_GATEWAY_PORT` / `GATEWAY_PORT` | 上游网关端口（默认 `8083`） | `18083` |
| `WEBQUOTA_RELAY_HOST` / `RELAY_HOST` | 中转监听地址（宿主机默认 `127.0.0.1`，容器内可 `0.0.0.0`） | `127.0.0.1` |
| `WEBQUOTA_RELAY_PORT` / `RELAY_PORT` | 本机中转端口（默认 `8084`） | `18084` |
| `WEBQUOTA_PROXY_URL` / `PROXY_URL` | 单出口代理；`auto` 自动探测；`none` 直连 | `http://127.0.0.1:7897` |
| `WEBQUOTA_PROXY_POOL_JSON` / `PROXY_POOL_JSON` | 多代理池 JSON 数组（优先级高于配置文件） | `[{"name":"hk-1","url":"http://127.0.0.1:7897"}]` |
| `REBALANCE_PROXIES` | 容器启动时是否自动对已启用账号重平衡代理（`true`/`false`） | `true` |
| `WEBQUOTA_PYTHON` / `WEBQUOTA_PYTHONW` | 指定 Python 解释器路径 | `runtime/python/bin/python3` |
| `WEBQUOTA_WATCHDOG_ENABLED` | 是否启动后台保活看门狗（`1`/`0`） | `1` |
| `WEBQUOTA_LAB_ENABLED` | 是否启用 Antigravity Lab 桌面层（`1`/`0`） | `0` |
| `WEBQUOTA_CONTEXT_LENGTH` | 对外声明上下文窗口上限（默认 `1000000`） | `1000000` |
| `WEBQUOTA_BUDGET_MODE` | 上下文预算模式（`off` / `shadow` / `apply`） | `apply` |
| `WEBQUOTA_GUARD_MODE` | 工具契约守卫模式（默认 `observe`） | `observe` |

> **多实例隔离**：当 `WEBQUOTA_RELAY_PORT` 改为非 `8084` 端口时，Windows 看门狗命名互斥锁自动切换为 `Local\WebQuotaWatchdogMutex_<端口>`，macOS / Linux 自动基于数据目录与端口创建独立 `fcntl.flock` 锁文件，可在同一台机器安全并存多套独立栈。
