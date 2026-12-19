# Antigravity × Gemini Web Stack (v4.0.0)

一套**开箱即用、支持 Windows / macOS / Linux / Docker 四端一键部署**的 Gemini 网页版额度聚合与工程化中转技术栈。

> **上手前必看**：账号防风控红线、一账号一代理出口一致性、浏览器单主控租约与日常维护纪律已完整整理在 **[注意事项与避坑指南（CAUTIONS.md）](./CAUTIONS.md)**，建议部署前花 2 分钟扫一眼。版本演进记录详见 **[CHANGELOG.md](./CHANGELOG.md)**。

它把你浏览器里已登录的 Google Gemini 网页版账号（Ultra / Pro 等）安全转化为本地 **4 大标准 AI 协议 + 多媒体 MCP 一站式入口**：
- **OpenAI Chat Completions**（`/v1/chat/completions`、`/v1/models`）
- **Anthropic Messages API**（`/v1/messages` — 原生适配 Claude Code CLI）
- **OpenAI Responses API**（`/v1/responses` — 原生适配 Codex CLI 与新版 OpenAI SDK）
- **Google GenAI 原生 API**（`/v1beta/models`、`:generateContent`、`:streamGenerateContent?alt=sse`、`:countTokens` — 原生适配 Google GenAI SDK / Gemini CLI）
- **Nano Banana 2K 超分生图 / 透明底 / 搜索 MCP**（`/mcp`）

---

## 两大部署模式（v4.0.0 按需二选一）

| 对比维度 | 模式 A：纯 Go 单二进制极简模式（v4.0.0 全新） | 模式 B：Antigravity Lab 完整套件 |
|---|---|---|
| **运行时依赖** | **零 Python、零 Node**，仅需单个静态可执行文件 | Python 3.10+（零第三方依赖）+ 可选 Node.js 22+ |
| **接入端口** | 直连 `http://127.0.0.1:8083`（带 `api-key.txt`） | 统一连 `http://127.0.0.1:8084`（自动注入密钥、Lab 免密） |
| **支持协议** | **全部 4 大协议**（含原生 `/v1/messages`）+ `/mcp` | **全部 4 大协议** + `/mcp` + 深度探活 `?deep=1` |
| **上下文预算** | Go 原生只读工具预算引擎（`< 3ms`，27 白名单工具） | 480KB 三层渐进预算 + 工具契约观察守卫 + JSONL 遥测 |
| **桌面与保活** | 轻量单进程，适合服务器 / 容器 / Claude Code / Codex 直连 | 含跨平台看门狗 + Antigravity Lab 自动注册 + 侧栏「网页额度监控」 |
| **一键安装命令** | `./install.sh --gateway-only` / `.\scripts\install.ps1 -GatewayOnly` / Docker `GATEWAY_ONLY=1` | `./install.sh` / `.\scripts\install.ps1` / `docker compose up -d` |

---

## 核心特性一览（v4.0.0）

- **纯 Go 单二进制直连四大协议（零 Python / 零 Node 可跑）**
  - Go 8083 网关原生落地 Anthropic `/v1/messages`（完整覆盖 `text`/`image`/`document`/`tool_use`/`tool_result`/`thinking` 映射、`tool_choice` 四态、延迟提交 SSE 状态机、跨块 `[cite]` 剥离与客户端断开 499 毫秒级释放）及原生只读上下文预算引擎（588KB 实测 `< 3ms`）。
  - 搭配 8084 中转使用时，8084 自动传递 `X-Relay-Budget-Applied: 1` 头部，8083 零开销跳过重复裁剪。
- **出口一致性与防风控闭环**
  - **严禁直连泄漏**：配置代理池后（即便所有代理暂时冷却或停用），网关主链路与后台轮换一律阻断空代理直连 Google。
  - **严格出口绑定与真实权重**：支持 `strict_proxy_binding`（默认开启防账号跨出口漂移）；代理 `weight` 权重在加权调度与 `POST /admin/api/proxies/rebalance` 中按 `boundCount / max(weight, 1)` 精确生效；`strict_model_cooldowns` 429 冷却状态落盘 SQLite，重启不失忆。
- **浏览器单主控保活租约（防双端抢刷）**
  - 使用 `sync-extension` 同步 Cookie 时自动建立 **25 分钟单主控租约**（`ext_sync_lease_min`），租约期内 8083 后台自动跳过主动 `RotateCookies`，避免浏览器与网关同时抢刷凭证；租约到期后网关自动无缝接管，轮换带 `±30%` 抖动与错峰。
- **代理链全量升级 uTLS + HTTP/2 浏览器指纹**
  - HTTP/HTTPS CONNECT 与 SOCKS5 代理隧道统一经由 `tls-client` 发起浏览器 uTLS ClientHello 与 ALPN HTTP/2 协商，兼顾代理隔离与真实浏览器 TLS/H2 指纹，断连零协程泄漏。
- **全链路 `X-Request-ID` 与帧漂移哨兵**
  - 四大协议端到端透传或生成 `X-Request-ID`，同步落盘响应头、8084 `relay-observe.jsonl` 与 8083 `gemini.db`（`requests.request_id`）。
  - 新增上游帧漂移哨兵 `GET /admin/api/drift` 与管理台首页漂移卡片，实时监控空帧率、未知模型与工具解析异常；8084 `/_relay/health?deep=1` 真实探测 8083 连通性，失联返回 `503`。
- **零信任安全与容器 Fail-Closed 鉴权**
  - 宿主机 `8083` 与 `8084` 默认**仅监听 `127.0.0.1`**；8084 拦截空 `Host`、`/admin/*`、`/v1beta/models/../admin` 等路径穿越（统一返回 `403`），强制 32MiB 请求体上限（`413`），消除流式 2MiB 静默截断（溢出返 `502` JSON）。
  - Docker 容器凭据全部经环境变量注入（零 CLI 明文密钥）；`8084` 在 `0.0.0.0` 非回环监听时强制校验 `WEBQUOTA_RELAY_TOKEN`（`hmac.compare_digest`，无 token 拒绝启动），同时保留 `127.0.0.1` 本机 Lab 免密体验。

---

## 整体架构

```mermaid
flowchart LR
    C1["Claude Code / Codex / OpenAI / GenAI\n(模式 A: 零 Python 直连)"] -->|"带 api-key.txt\n4 大协议 + /mcp"| G
    C2["Antigravity Lab & 本机多客户端\n(模式 B: 完整套件)"] -->|"/v1/*, /v1beta/*, /mcp\nX-Request-ID"| R
    R["127.0.0.1:8084 Python 中转层\n(480KB 三层预算 · 403/413/502 防护 · ?deep=1 探活)"] -->|"X-Relay-Budget-Applied: 1\nX-Request-ID + api-key.txt"| G
    G["127.0.0.1:8083 Go 网页网关 (v4.0.0)\n(原生 4 协议 · 原生预算 · uTLS/H2 代理 · 租约 · 漂移哨兵)"] -->|"一账号一代理\nuTLS + HTTP/2"| W["Google Gemini 网页版"]
    E["Chrome / Edge / ego\nsync-extension"] -->|"Cookie 同步 + 25m 单主控租约"| G
    P["Antigravity 侧栏插件\n(web-quota-monitor)"] -->|"只读 SQLite + /admin API"| G
    D["跨平台看门狗\n(Win Mutex / POSIX flock)"] -.->|"健康巡检 / 维护锁退让"| G
    D -.-> R
```

---

## 四端快速部署指南

> **前置准备**：
> 1. **模式 A（纯 Go 单二进制）**：**无需安装 Python、Node 或 Go**，只需已开启本机代理（默认自动探测 `7897 / 7890 / 10809 / 10808`）。
> 2. **模式 B（完整套件）**：需 **Python 3.10+**（零第三方依赖），如需 Antigravity Lab 侧栏「网页额度监控」插件另需 **Node.js 22+**。
> 3. GitHub Release `v4.0.0` 提供 **5 端零 CGO 静态预编译二进制**与 `SHA256SUMS.txt`；安装脚本自动下载并校验哈希（如需自编可装 Go 1.26+ 并加 `-FromSource` / `--from-source`）。

### 方式 1：Windows 一键部署

克隆到**不含中文与空格**的路径（如 `D:\AI\antigravity-gemini-web-stack`）：

```powershell
git clone https://github.com/ningmengningmeng233-sys/antigravity-gemini-web-stack.git
cd antigravity-gemini-web-stack

# 模式 B：完整套件（8083 + 8084 + 看门狗 + Antigravity Lab 插件，也可双击 install.cmd）
.\scripts\install.ps1

# 模式 A：纯 Go 单二进制极简模式（零 Python / 零 Node 依赖，仅启动 8083）
.\scripts\install.ps1 -GatewayOnly
```

常用参数：`-FromSource`（本地编译）、`-SkipLab`（无头不改 Lab 配置）、`-Proxy http://127.0.0.1:7890`（指定下载代理）。  
日常运维：`start.cmd`（启动）、`stop.cmd`（优雅排空停服）、`health.cmd`（全链路体检）、`launch-lab.vbs`（静默拉起全栈 + Lab）。

### 方式 2：macOS / Linux 一键部署（Intel & Apple Silicon / ARM64）

```bash
git clone https://github.com/ningmengningmeng233-sys/antigravity-gemini-web-stack.git
cd antigravity-gemini-web-stack
chmod +x install.sh start.sh stop.sh health.sh

# 模式 B：完整套件
./install.sh

# 模式 A：纯 Go 单二进制极简模式（零 Python / 零 Node 依赖）
./install.sh --gateway-only
```

常用参数：`--from-source`（本地 Go 编译）、`--force`（强制重下二进制）、`--no-lab`（服务器纯无头模式）、`--proxy http://127.0.0.1:7897`。  
日常运维：`./start.sh`、`./stop.sh`、`./health.sh`（支持 `--json` / `--headless`）。

### 方式 3：Docker / Docker Compose 一键部署

```bash
git clone https://github.com/ningmengningmeng233-sys/antigravity-gemini-web-stack.git
cd antigravity-gemini-web-stack

# Linux 宿主机先建持久化卷目录并授权非 root 用户 (10001:10001)
mkdir -p ./data && chown -R 10001:10001 ./data

# 模式 B：完整双进程容器（默认仅绑定宿主机 127.0.0.1，8084 自动启用 api-key.txt 鉴权）
docker compose up -d --build

# 模式 A：纯 Go 单进程极简容器（不启动 Python 8084，直连 8083 四大协议）
GATEWAY_ONLY=1 GATEWAY_HOST=0.0.0.0 docker compose up -d --build
```

- 首次在宿主机浏览器打开 `http://127.0.0.1:8083/admin` 导入账号时，传 `GATEWAY_HOST=0.0.0.0`（宿主机仍锁死仅映射 `127.0.0.1:8083`）。
- 8084 容器内监听 `0.0.0.0` 时，`docker-entrypoint.py` 会自动把 `./data/api-key.txt` 注入 `WEBQUOTA_RELAY_TOKEN` 强制鉴权（也可通过 `RELAY_CLIENT_TOKEN` 指定自定义令牌）。
- 访问宿主机代理请配置 `PROXY_URL: "http://host.docker.internal:7897"`，多代理池可配置 `PROXY_POOL_JSON` + `REBALANCE_PROXIES: "true"` + `WEBQUOTA_PROXY_STRICT_BINDING: "true"`。

---

## 导入你的 Google Gemini 网页账号（浏览器单主控同步扩展）

1. 用已登录 `https://gemini.google.com` 的浏览器（Chrome / Edge / ego 等）打开扩展管理页（`chrome://extensions` 或 `edge://extensions`）；
2. 开启 **开发者模式** → **加载已解压的扩展程序** → 选中仓库中的 **`sync-extension`** 文件夹；
3. 复制本机自动生成的 **`admin-token.txt`**（Docker 部署在 `./data/admin-token.txt`）；
4. 点击浏览器右上角同步扩展图标，填写网关地址 `http://127.0.0.1:8083` 与管理密码，点击 **一键同步**（扩展自动开启 25 分钟单主控租约，弹窗可实时查看租约状态，防止浏览器与网关双端抢刷）；
5. 打开 [http://127.0.0.1:8083/admin](http://127.0.0.1:8083/admin) 确认主力账号绿灯、顶部漂移哨兵状态正常即可。

> **混池避坑**：如果同时导入了 Ultra 和 Pro/免费号，请在管理后台**只启用同档位主力号**（例如纯 Ultra 池），其余保持停用，避免套餐混用触发降级冷却。

---

## 一账号一独立代理池防连坐指南（严格绑定 + 真实权重）

多账号共用同一出口 IP 高并发请求时容易连坐限流。v4.0.0 将独立代理池升级为**全链路 uTLS/H2 + 阻断直连泄漏 + 默认严格绑定 + 真实权重调度**：

### 第 1 步：在 `stack-config.json` 配置 `proxy.pool`

```json
"proxy": {
  "url": "auto",
  "strict_binding": true,
  "pool": [
    { "name": "hk-node-1", "url": "http://127.0.0.1:7897", "weight": 2, "enabled": true },
    { "name": "jp-node-2", "url": "socks5://127.0.0.1:10808", "weight": 1, "enabled": true },
    { "name": "sg-node-3", "url": "http://127.0.0.1:7898", "weight": 1, "enabled": true }
  ]
}
```

> 也可通过环境变量 `WEBQUOTA_PROXY_POOL_JSON`（Docker 为 `PROXY_POOL_JSON`）注入同格式 JSON，优先级高于文件。

### 第 2 步：一键同步代理池并按权重均衡分配

```bash
python tools/bootstrap-stack.py sync-gateway --rebalance-proxies
```

该命令幂等同步节点与 `strict_proxy_binding` 至 `8083`，仅对**已启用账号**按「`boundCount / max(weight, 1)` 最低 → 高权重 → 低失败 → 小 ID」均匀绑定独立出口（停用账号零触碰）。

### 第 3 步：巡检、漂移哨兵与侧栏查看

- **命令行体检**：运行 `./health.sh` 或 `health.cmd`（加 `--json` 查看 `proxy_pool` 与 `account_bindings`）。
- **单节点测速**：`POST http://127.0.0.1:8083/admin/api/proxies/{id}/check` 实测连通性与 `latency_ms`。
- **帧漂移哨兵**：`GET http://127.0.0.1:8083/admin/api/drift`（带 `Authorization: Bearer <admin-token.txt>`）或直接看 `/admin` 首页漂移卡片。
- **深度探活**：`GET http://127.0.0.1:8084/_relay/health?deep=1` 校验 8084 + 8083 双层存活。

---

## 4 大客户端实操接入示例

> **端口与密钥说明**：
> - **模式 B（本机完整套件）**：统一连接 `http://127.0.0.1:8084`，客户端填写任意非空占位 Key 即可（Docker 部署需填 `./data/api-key.txt` 或自定义 `RELAY_CLIENT_TOKEN`）。
> - **模式 A（纯 Go 单二进制）**：将下方 `8084` 改为 `8083`，并将 API Key 设为本机 `api-key.txt` 内容即可直接对接全部 4 大协议！

### 1. Antigravity Lab（模式 B：桌面 IDE + 侧栏监控 + 2K 画图 MCP）
- Windows 运行 `install.cmd` 或 macOS/Linux 运行 `./install.sh` 后，自动注册 `gemini-4-helium`、`gemini-4-hydrogen`、`gemini-4-neon`、`gemini-4-carbon`、`gemini-web-media` MCP 及侧栏「网页额度监控」插件。
- **彻底重启一次 Antigravity Lab** 即可选用 4 档模型并打开右侧栏「网页额度监控」。

### 2. Claude Code CLI（Anthropic `/v1/messages`）
```bash
# 模式 B（经 8084 中转）
export ANTHROPIC_BASE_URL="http://127.0.0.1:8084"
export ANTHROPIC_API_KEY="local-relay"

# 模式 A（零 Python 直连 Go 8083 原生 /v1/messages）
export ANTHROPIC_BASE_URL="http://127.0.0.1:8083"
export ANTHROPIC_API_KEY="$(cat api-key.txt)"

claude --model gemini-4-neon
```
```powershell
# Windows PowerShell（模式 A 直连 8083 示例）
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8083"
$env:ANTHROPIC_API_KEY  = (Get-Content .\api-key.txt -Raw).Trim()
claude --model gemini-4-neon
```

### 3. Codex CLI / OpenAI Responses API（`POST /v1/responses`）
在 `~/.codex/config.toml` 配置自定义 Provider：
```toml
model_provider = "local-gemini"
model = "gemini-4-neon"

[model_providers.local-gemini]
name = "Local Gemini Web Stack"
base_url = "http://127.0.0.1:8084/v1" # 模式 A 改为 http://127.0.0.1:8083/v1
env_key = "LOCAL_GEMINI_KEY"
wire_api = "responses"
```
```bash
export LOCAL_GEMINI_KEY="local-relay" # 模式 A 填 api-key.txt
codex
```
> 传统 OpenAI 客户端（Cursor / Cherry Studio / OpenAI Chat SDK）直接配置 Base URL `http://127.0.0.1:8084/v1`（或模式 A `8083/v1`）即可走 `/v1/chat/completions`。

### 4. Google GenAI SDK / Gemini 原生客户端（`/v1beta/models/*`）
```python
from google import genai
from google.genai import types

client = genai.Client(
    api_key="local-relay",  # 模式 A 或 Docker 请填 api-key.txt
    http_options=types.HttpOptions(base_url="http://127.0.0.1:8084"),
)
resp = client.models.generate_content(
    model="gemini-4-helium",
    contents="用一句话介绍 v4.0.0 架构。",
)
print(resp.text)
```
> 支持 `generate_content_stream`（`:streamGenerateContent?alt=sse`）与 `count_tokens`；请求头支持自定义 `X-Request-ID` 实现全链路追踪，查询参数 `?key=` 自动脱敏不落日志。

### 5. Nano Banana 2K 生图 / 透明底 / 网页搜索 MCP
```json
{
  "mcpServers": {
    "gemini-web-media": {
      "url": "http://127.0.0.1:8084/mcp"
    }
  }
}
```
> 模式 A 直连 `http://127.0.0.1:8083/mcp` 时请在客户端请求头附带 `Authorization: Bearer <api-key.txt>`。

---

## 常用模型选型建议

| 模型 ID | 定位 | 推荐用途 |
|---|---|---|
| `gemini-4-helium` | 极速轻量档（自动兼容 `gemini-4-hydrogen`） | **子代理 / 批量读文件 / 巡检 / 日常快问快答** |
| `gemini-4-helium-thinking` | 轻量思考档 | 需要适度推理又追求速度的脚本/整理任务 |
| `gemini-4-neon` | 均衡主力档 | 常规全栈编码、代码审查、长对话工具调用 |
| `gemini-4-carbon` | 高难攻坚档 | 复杂架构设计、疑难排障、对抗式深度审查 |
| `gemini-4-argon` / `gemini-4-argon-thinking` | Argon 扩展通道 | 特定偏好或备选通道测试 |

完整模型列表可通过 `GET /v1/models` 或 `GET /v1beta/models` 查看（默认暴露 25 个模型）。

---

## 从源码编译与运行测试（面向开发者）

### 本地编译 Go 网关（零 CGO 静态单文件）
```powershell
# Windows
.\scripts\build-gateway.ps1
```
```bash
# macOS / Linux（单平台，或加 --all 一次交叉编译五端 + SHA256SUMS.txt）
bash scripts/build-gateway.sh
```

### 运行全量自动化测试（全部离线运行，不消耗任何 Google 额度）
```bash
# 1. Go 网关全套单测（含 v4.0.0 出口一致性 / uTLS 代理 / 原生 /v1/messages / 预算 / 漂移哨兵）
(cd gateway && go vet ./... && go test -count=1 ./...)

# 2. Python 8084 中转、预算、守卫、安全加固、初始化与外部 29 项门禁
(cd tools && python3 -m pytest -q && python3 recheck_v2_local.py && python3 recheck_v21_supp_local.py)

# 3. 侧栏额度监控插件与 Cookie 同步扩展单测（需 Node.js 22+）
(cd plugins/web-quota-monitor/sidecars/monitor && node --test test_*.mjs)
(cd sync-extension && node --test test_sync_extension.mjs)
```

### 嵌入与维护同步
- 无头嵌入、Docker 变量与控制面 CLI 详见 **[EMBEDDING.md](./EMBEDDING.md)**。
- 维护者从本地生产目录防漂移同步：`python scripts/sync-from-prod.py --prod-root "<生产目录>" --plugin-root "<监控插件目录>" --dry-run`（自动保留仓内独有文件、强制 `sidecar.json` 中 `WEBQUOTA_ROOT=""` 并执行内置隐私零泄露扫描）。

---

## 开源许可与致谢

本项目采用 [MIT License](./LICENSE) 开源。核心上游项目与集成补丁致谢详见 [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)。
