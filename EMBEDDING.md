# 外部程序集成、跨平台与容器化部署指南（v4.0.0）

本技术栈提供**两种官方无头嵌入形态**，均不依赖任何固定盘符、固定用户名、固定代理端口或桌面界面，可直接嵌入 Windows / macOS / Linux 桌面软件、CLI、工作流启动器、便携绿色包或 Docker 容器：

- **模式 A（纯 Go 单二进制极简嵌入）**：仅携带单个零 CGO 静态编译的 `gemini-web2api-go[.exe]`，**零 Python、零 Node 依赖**，单进程原生提供 OpenAI Chat + Anthropic `/v1/messages` + OpenAI Responses + Google GenAI `/v1beta/models/*` + `/mcp` + 原生只读上下文预算引擎 + 帧漂移哨兵。
- **模式 B（完整双层无头栈嵌入）**：`8083` Go 网关 + `8084` Python 中转（纯 Python 3.10+ 标准库，480KB 三层渐进预算、工具契约观察守卫、本机免密、安全 403/413/502 防护）+ 跨平台单实例看门狗。

---

## 一、最小可嵌入文件清单

### 模式 A（零 Python / 零 Node 单二进制最小清单）
```text
<stack_root>/
├── gemini-web2api-go[.exe]        # 五端预编译包或 scripts/build-gateway.{ps1,sh} 编译
├── config.example.json            # 8083 监听配置模板（默认 127.0.0.1:8083）
└── sync-extension/                # Chrome / Edge / ego Cookie 同步扩展（含 25m 单主控租约）
```
启动环境变量示例（凭据通过环境变量注入，勿用明文 CLI 参数）：
```bash
ADMIN_TOKEN="<random-hex>" API_KEY="<random-hex>" ./gemini-web2api-go --config ./config.json
```

### 模式 B（完整双层无头后端清单，零 Python 第三方依赖）
```text
<stack_root>/
├── gemini-web2api-go[.exe]        # 8083 核心网关
├── sync-extension/                # 浏览器单主控 Cookie 同步扩展
├── config.example.json            # 8083 监听模板
├── stack-config.example.json      # 8084 中转、预算、守卫与多代理池模板（默认 strict_binding=true）
├── runtime/python/                # 可选：绿色嵌入式 Python（Windows pythonw.exe / Unix bin/python3）
└── tools/
    ├── runtime_config.py          # 统一配置层、跨平台发现与多代理池解析
    ├── local-relay.py             # 8084 中转入口（4 协议、403/413 防护、Fail-Closed 鉴权、?deep=1）
    ├── relay_transport.py         # 上游连接管理、X-Request-ID 透传与毫秒级断连释放
    ├── relay_observability.py     # 结构化 JSONL 日志（含 rid 关联与 ?key= 脱敏）
    ├── relay_preprocess.py        # 480KB 高速上下文预处理
    ├── relay_budget.py            # 三层渐进式上下文预算（480KB 附件可读区 + 原子工具组保护）
    ├── relay_guard.py             # 工具调用结构契约观察守卫（白名单单点复用 relay_budget）
    ├── relay_cite.py              # [cite:...] 流式引用清洗
    ├── relay_anthropic.py         # Anthropic /v1/messages <-> OpenAI SSE 双向转换
    ├── relay_anthropic_handler.py # Anthropic 路由处理、X-Relay-Budget-Applied 协同与晚到思考过滤
    ├── relay_stream.py            # 上游 SSE 流式转发、2MiB 溢出显式 502 与延迟提交门禁
    ├── relay_fallback.py          # 非流式回退与错误收口
    ├── service-watchdog.py        # 跨平台单实例看门狗（Win Mutex / POSIX flock）与维护锁
    ├── start-all.py               # 启动器（支持 --headless）
    ├── health-check.py            # 全链路健康体检（支持 --headless --json）
    ├── stack-ctl.py               # 面向宿主程序的统一控制面 CLI
    └── bootstrap-stack.py         # 初始化、密钥对齐、推荐参数写入与多代理池权重重平衡
```

> **脱敏红线**：分发或迁移时，**切勿携带** `api-key.txt`、`admin-token.txt`、`data/gemini.db`、`relay-observe.jsonl` 及 `*.log` / `backups/`。

---

## 二、标准接入命令（供宿主程序调用）

所有控制面命令在 Windows / macOS / Linux 上均一致，并支持 `--json` 输出结构化 JSON（退出码 `0` 就绪，`1` 异常）：

```bash
# 1. 新机器首次初始化：复制默认配置并生成独立随机密钥（绝不覆盖已有文件）
python3 tools/bootstrap-stack.py init-files --json

# 2. 宿主程序启动钩子（最常用）：无头拉起 8083 + 8084 + 看门狗，不启动 GUI
python3 tools/stack-ctl.py ensure-ready --init-secrets --json

# 3. 首次启动后对齐 8083 API Key、写入推荐参数，并同步多代理池与按权重重平衡
python3 tools/bootstrap-stack.py sync-gateway --apply-gateway-tuning --rebalance-proxies --json

# 4. 查询当前运行状态与接入端点（只读）
python3 tools/stack-ctl.py status --json

# 5. 运行无头健康体检（含多代理池探测与绑定汇总）
python3 tools/stack-ctl.py health --headless --json

# 6. 优雅排空在途请求并停止服务（写入 maintenance.lock 防看门狗误拉起）
python3 tools/stack-ctl.py stop --json

# 7. 手动解除维护锁（恢复允许启动）
python3 tools/stack-ctl.py maintenance off --json
```

标准本地接入端点（**8083 与 8084 均原生支持四大协议与 `X-Request-ID` 贯穿**）：
- **OpenAI Chat Completions**：`POST /v1/chat/completions`、`GET /v1/models`
- **Anthropic Messages API**：`POST /v1/messages`（模式 A 直连 `8083` 需传 `x-api-key` 或 `Bearer <api-key.txt>`；模式 B 走 `8084` 本机免密）
- **OpenAI Responses API**：`POST /v1/responses`
- **Google GenAI 原生 API**：`GET /v1beta/models`、`POST /v1beta/models/{model}:{generateContent|streamGenerateContent|countTokens}`（支持 `?alt=sse`）
- **多媒体与搜索 MCP**：`POST /mcp`
- **健康探活**：`GET http://127.0.0.1:8084/_relay/health`（轻量存活）与 `GET http://127.0.0.1:8084/_relay/health?deep=1`（深度校验 8083 连通性，失联返 `503`）
- **帧漂移哨兵**：`GET http://127.0.0.1:8083/admin/api/drift`（需 `Authorization: Bearer <admin-token.txt>`）
- **管理后台**：`http://127.0.0.1:8083/admin`（**8084 严格拦截空 `Host`、`/admin/*`、`/.well-known/*` 与路径穿越，统一返 `403`**）

---

## 三、多代理池、严格绑定与单主控租约管理 API

在 `stack-config.json` 配置 `proxy.pool` 与 `proxy.strict_binding: true`（或环境变量 `WEBQUOTA_PROXY_POOL_JSON` / `PROXY_POOL_JSON`）后，运行 `bootstrap-stack.py sync-gateway --rebalance-proxies` 即可幂等同步并按真实权重分配：

```json
{
  "proxy": {
    "url": "auto",
    "strict_binding": true,
    "pool": [
      { "name": "proxy-hk-1", "url": "http://127.0.0.1:7897", "weight": 2, "enabled": true },
      { "name": "proxy-jp-2", "url": "socks5://127.0.0.1:10808", "weight": 1, "enabled": true }
    ]
  }
}
```

8083 管理面核心接口（均需 `Authorization: Bearer <admin-token.txt>`）：
- `GET /admin/api/config` / `PUT /admin/api/config`：支持读写 `strict_proxy_binding`（严格出口绑定）与 `ext_sync_lease_min`（浏览器扩展单主控租约分钟数，默认 `25`）。
- `GET /admin/api/drift`：返回滑动窗口内 `status`、`window_requests`、`empty_frame_rate`、`unknown_models`、`tool_parse_errors`、`last_alert_at`。
- `GET /admin/api/cookies`：包含 `proxy_id`、`proxy_name`、`proxy_enabled`、`proxy_fail_count` 与租约同步信息。
- `PUT / PATCH / POST /admin/api/cookies`：支持绑定/解绑 `proxy_id`（非法 `proxy_id` 返 `400`）。
- `POST /admin/api/proxies/{id}/check`：实时测速代理连通性与 `latency_ms`（走 uTLS/H2 链路，8 秒超时，支持 `reset_on_ok`）。
- `POST /admin/api/proxies/rebalance`：对已启用账号按 `boundCount / max(weight, 1)` 权重均衡重分配。

---

## 四、Docker 无头集成（双模式 + Fail-Closed 鉴权）

内置多阶段 `Dockerfile`（非 root `10001:10001` 运行，零 CGO 静态网关 + `python:3.12-slim`，`HEALTHCHECK` 自动探测 `/_relay/health?deep=1` 或纯 Go `/v1/models`）与 `scripts/docker-entrypoint.py`：

```bash
# Linux 宿主机首次挂载先创建并授权 ./data
mkdir -p ./data && chown -R 10001:10001 ./data

# 模式 B：完整双进程容器（8084 自动用 /data/api-key.txt 鉴权，8083 默认容器内仅听 127.0.0.1）
docker compose up -d --build

# 模式 A：纯 Go 单进程极简容器（不启动 Python 8084，直连 8083 四大协议）
GATEWAY_ONLY=1 GATEWAY_HOST=0.0.0.0 docker compose up -d --build
```

安全与运维要点：
- **零明文命令行凭据**：`docker-entrypoint.py` 仅通过环境变量向 `gemini-web2api-go` 传入 `ADMIN_TOKEN` 与 `API_KEY`。
- **8084 Fail-Closed 鉴权**：当 `RELAY_HOST` 为 `0.0.0.0` 等非回环地址时，必须提供 `WEBQUOTA_RELAY_TOKEN`（entrypoint 默认注入 `/data/api-key.txt`，也可用 `RELAY_CLIENT_TOKEN` 覆盖），否则 8084 拒绝启动（退出码 `2`）。
- 持久化文件全部落在 `/data`（宿主机 `./data`）：`gemini.db`、`api-key.txt`、`admin-token.txt`、`config.json`、`stack-config.json`、`relay-observe.jsonl`。

---

## 五、配置优先级与环境变量覆盖

生效优先级：**命令行参数 > `WEBQUOTA_*` 环境变量 > `stack-config.json` > 零配置自动发现**。

| 环境变量 | 说明 | 示例 |
|---|---|---|
| `GATEWAY_ONLY` | 容器纯 Go 单进程极简模式开关（`1` 仅启 8083，`0` 完整栈） | `1` |
| `WEBQUOTA_RELAY_TOKEN` / `RELAY_CLIENT_TOKEN` | 8084 客户端访问令牌（非 `127.0.0.1` 监听时强制必填） | `<strong-random-token>` |
| `WEBQUOTA_ROOT` | 覆盖技术栈根目录（容器默认 `/data`） | `/opt/webquota` |
| `WEBQUOTA_CONFIG` | 指定自定义 JSON 配置文件 | `/etc/webquota/stack-config.json` |
| `WEBQUOTA_GATEWAY_HOST` / `GATEWAY_HOST` | 8083 网关监听地址（宿主机默认 `127.0.0.1`） | `127.0.0.1` |
| `WEBQUOTA_GATEWAY_PORT` / `GATEWAY_PORT` | 8083 网关端口（默认 `8083`） | `18083` |
| `WEBQUOTA_RELAY_HOST` / `RELAY_HOST` | 8084 中转监听地址（宿主机默认 `127.0.0.1`，容器内可 `0.0.0.0`） | `127.0.0.1` |
| `WEBQUOTA_RELAY_PORT` / `RELAY_PORT` | 8084 中转端口（默认 `8084`） | `18084` |
| `WEBQUOTA_PROXY_URL` / `PROXY_URL` | 单出口代理；`auto` 自动探测；`none` 直连 | `http://127.0.0.1:7897` |
| `WEBQUOTA_PROXY_STRICT_BINDING` | 是否开启严格出口绑定（默认 `true`） | `true` |
| `WEBQUOTA_PROXY_POOL_JSON` / `PROXY_POOL_JSON` | 多代理池 JSON 数组（优先级高于配置文件） | `[{"name":"hk-1","url":"http://127.0.0.1:7897","weight":2}]` |
| `REBALANCE_PROXIES` | 容器启动时是否自动按权重重平衡已启用账号代理（`true`/`false`） | `true` |
| `WEBQUOTA_PYTHON` / `WEBQUOTA_PYTHONW` | 指定 Python 解释器路径 | `runtime/python/bin/python3` |
| `WEBQUOTA_WATCHDOG_ENABLED` | 是否启动后台看门狗（`1`/`0`） | `1` |
| `WEBQUOTA_LAB_ENABLED` | 是否启用 Antigravity Lab 桌面层（`1`/`0`） | `0` |
| `WEBQUOTA_CONTEXT_LENGTH` | 对外声明上下文窗口上限（默认 `1000000`） | `1000000` |
| `WEBQUOTA_BUDGET_MODE` | 上下文预算模式（`off` / `shadow` / `apply`） | `apply` |
| `WEBQUOTA_GUARD_MODE` | 工具契约守卫模式（默认 `observe`） | `observe` |

> **多实例隔离**：当 `WEBQUOTA_RELAY_PORT` 改为非 `8084` 端口时，Windows 互斥锁自动切换为 `Local\WebQuotaWatchdogMutex_<端口>`，macOS / Linux 自动基于数据目录与端口创建独立 `fcntl.flock` 锁文件，可在单机安全并存多套独立栈。
