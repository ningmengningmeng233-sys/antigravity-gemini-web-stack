# Antigravity × Gemini Web Stack (v3.2.0)

一套**开箱即用、支持 Windows / macOS / Linux / Docker 四端一键部署、零 Python 第三方依赖**的 Gemini 网页版额度聚合与工程化中转技术栈。

> **上手前必看**：账号防风控红线、一账号一代理防连坐避坑、四端路径/权限注意事项与日常维护纪律已完整整理在 **[注意事项与避坑指南（CAUTIONS.md）](./CAUTIONS.md)**，建议部署前花 2 分钟扫一眼。版本演进记录详见 **[CHANGELOG.md](./CHANGELOG.md)**。

它把你浏览器里已登录的 Google Gemini 网页版账号（Ultra / Pro 等）安全转化为本机 `127.0.0.1:8084` 的 **4 大标准 AI 协议 + 多媒体 MCP 一站式入口**：
- **OpenAI Chat Completions**（`/v1/chat/completions`、`/v1/models`）
- **OpenAI Responses API**（`/v1/responses` — 原生适配 Codex CLI 与新版 OpenAI SDK）
- **Anthropic Messages API**（`/v1/messages` — 原生适配 Claude Code CLI）
- **Google GenAI 原生 API**（`/v1beta/models`、`:generateContent`、`:streamGenerateContent?alt=sse`、`:countTokens` — 原生适配 Google GenAI SDK / Gemini CLI）
- **Nano Banana 2K 超分生图 / 透明底 / 搜索 MCP**（`/mcp`）

并配套 **一账号一独立代理池防连坐管理**、**跨平台单实例保活看门狗** 以及 Antigravity Lab 侧栏 **「网页额度监控」** 插件。

---

## 核心特性一览（v3.2.0）

- **四端原生一键部署（Windows / macOS / Linux / Docker）**
  - GitHub Release 提供 **5 端零 CGO 静态预编译网关**（`windows-amd64`、`linux-amd64`、`linux-arm64`、`darwin-amd64`、`darwin-arm64`）与 `SHA256SUMS.txt`；安装脚本自动识别系统/架构下载并校验哈希。
  - Windows 提供 `install.cmd` / `start.cmd` / `stop.cmd` / `health.cmd`；macOS & Linux 提供 `install.sh` / `start.sh` / `stop.sh` / `health.sh`（严格 LF）；容器端提供非 root（`10001:10001`）多阶段 `Dockerfile` 与 `docker-compose.yml`。
- **一账号一独立代理池（防连坐隔离与自动重平衡）**
  - 支持在 `stack-config.json` 的 `proxy.pool` 或环境变量 `WEBQUOTA_PROXY_POOL_JSON` 配置多路代理（HTTP / SOCKS5），通过 `python tools/bootstrap-stack.py sync-gateway --rebalance-proxies` 一键同步至 `8083` 并为已启用账号均匀分配独立出口（停用账号零触碰）。
  - 8083 管理面新增单节点实时测速（`POST /admin/api/proxies/{id}/check`）、账号显式绑定/解绑 `proxy_id` 与自动重平衡（`POST /admin/api/proxies/rebalance`）。
- **4 大协议全打通 + 480KB 三层渐进式上下文预算**
  - 统一通过 `127.0.0.1:8084` 暴露 OpenAI Chat、OpenAI Responses、Anthropic Messages、Google GenAI `v1beta` 与 `/mcp`；自动注入本机密钥、对外声明 1M 上下文与识图能力。
  - 480KB 三层渐进式预算自动压缩历史过期只读工具结果、保护首部指令/报错/未闭环原子工具组；大上下文预处理延迟优化至 ~25ms（600KB 负载）。
- **全链路并发加固与秒级断连释放**
  - 8083 对话与全部媒体/回退路径统一接入 `least-in-flight`（最少在途请求）调度与幂等槽位释放；配额重置采用 `singleflight + CAS` 防雪崩；严格防跨族模型降级。
  - 客户端断开后 `<100ms` 透传至 8083 记录 `499` 并释放账号；支持 30 秒首帧快切（不误杀画图/生视频）、350ms 同代理错峰与 `[cite:...]` 流式引用清洗。
- **零信任安全与隐私收口**
  - 宿主机 `8083` 与 `8084` 默认**仅监听本机 `127.0.0.1`**。
  - `8084` 仅放行白名单推理/探活路由，严格正则校验 `/v1beta/models/*`，拦截所有 `/admin/*`、`/.well-known/*`、`../` 路径穿越、`%` 编码绕过与非白名单动作（统一返回 `403`）；自动剥离 `?key=` 参数，确保 `relay-observe.jsonl` 零密钥落盘。
- **Antigravity Lab 侧栏「网页额度监控」插件（v3.2.0 含代理状态可视化）**
  - 直观查看全池与单账号 5 小时/7 天真实剩余额度、回充倒计时、12 小时/7 天消耗趋势与 `0.0001%` 级精度增量。
  - **新增代理状态展示**：只读查询本地 `proxies` 表与 `accounts.proxy_id`（绝不读取含账密的 `url` 列，零新增 Google 远端请求），在账号卡片和顶部/底部代理池状态条直观呈现每个账号绑定的出口名称与健康状态。

---

## 整体架构

```mermaid
flowchart LR
    C1["Antigravity Lab / OpenAI 客户端"] -->|"/v1/chat/completions & /mcp"| R
    C2["Claude Code CLI"] -->|"/v1/messages"| R
    C3["Codex CLI / OpenAI Responses"] -->|"/v1/responses"| R
    C4["Google GenAI SDK / Gemini CLI"] -->|"/v1beta/models/*"| R
    R["127.0.0.1:8084 Python 中转层\n(4 协议路由 · 480KB 预算 · ?key=脱敏 · 403防穿越)"] -->|"自动注入 api-key.txt"| G
    G["127.0.0.1:8083 Go 网页网关\n(独立代理池 · least-in-flight · 防降级 · 30s快切)"] -->|"一账号一代理出口"| W["Google Gemini 网页版"]
    P["Antigravity 侧栏插件\n(web-quota-monitor)"] -->|"只读 SQLite 代理/额度 + /admin API"| G
    D["跨平台单实例看门狗\n(Win Mutex / POSIX flock)"] -.->|"健康巡检 / 维护锁退让"| G
    D -.-> R
```

---

## 四端快速部署指南

> **前置准备**：
> 1. 宿主机部署需 **Python 3.10+**（零第三方依赖），以及已开启的本机代理（默认自动探测 `7897 / 7890 / 10809 / 10808`，也可在 `stack-config.json` 指定）。
> 2. *（可选）* 如需 Antigravity Lab 侧栏「网页额度监控」插件，请安装 **Node.js 22+**。
> 3. *（无需安装 Go）* 安装脚本会自动从 Release `v3.2.0` 下载并校验对应架构静态二进制；若想自编，可装 Go 1.26+ 并加 `-FromSource` / `--from-source`。

### 方式 A：Windows 一键部署

克隆到**不含中文与空格**的路径（如 `D:\AI\antigravity-gemini-web-stack`）：

```powershell
git clone https://github.com/ningmengningmeng233-sys/antigravity-gemini-web-stack.git
cd antigravity-gemini-web-stack

# 一键安装（也可直接双击根目录 install.cmd）
.\scripts\install.ps1
```

常用参数：`-FromSource`（本地编译）、`-SkipLab`（纯无头不改 Lab 配置）、`-Proxy http://127.0.0.1:7890`（指定下载代理）。  
日常运维：双击 `start.cmd`（启动）、`stop.cmd`（优雅排空停服）、`health.cmd`（全链路体检）、`launch-lab.vbs`（静默拉起全栈 + Lab）。

### 方式 B：macOS / Linux 一键部署（Intel & Apple Silicon / ARM64）

```bash
git clone https://github.com/ningmengningmeng233-sys/antigravity-gemini-web-stack.git
cd antigravity-gemini-web-stack

# 自动识别 darwin/linux 与 amd64/arm64，下载校验 v3.2.0 二进制并初始化启动
chmod +x install.sh start.sh stop.sh health.sh
./install.sh
```

常用参数：`--from-source`（本地 Go 编译）、`--force`（强制重下二进制）、`--no-lab`（服务器纯无头模式）、`--proxy http://127.0.0.1:7897`。  
日常运维：`./start.sh`、`./stop.sh`、`./health.sh`（支持 `--json` / `--headless`）。

### 方式 C：Docker / Docker Compose 一键部署

```bash
git clone https://github.com/ningmengningmeng233-sys/antigravity-gemini-web-stack.git
cd antigravity-gemini-web-stack

# Linux 宿主机先建持久化卷目录并授权非 root 用户 (10001:10001)
mkdir -p ./data && chown -R 10001:10001 ./data

# 默认仅绑定宿主机 127.0.0.1，且容器内 8083 默认仅本机回环不可从外部访问
docker compose up -d --build

# 首次需要从宿主机浏览器打开 http://127.0.0.1:8083/admin 导入账号时，临时放开宿主机回环映射：
GATEWAY_HOST=0.0.0.0 docker compose up -d
```

- 在 `docker-compose.yml` 中可通过 `PROXY_URL: "http://host.docker.internal:7897"` 连接宿主机代理，或设置 `PROXY_POOL_JSON` + `REBALANCE_PROXIES: "true"` 自动配置多代理池。
- 容器首次启动会在 `./data/admin-token.txt` 生成管理密码，所有数据库与配置均持久化在 `./data`。

---

## 导入你的 Google Gemini 网页账号（Cookie 同步扩展）

1. 用已登录 `https://gemini.google.com` 的浏览器（Chrome / Edge / ego 等）打开扩展管理页（`chrome://extensions` 或 `edge://extensions`）；
2. 开启 **开发者模式** → **加载已解压的扩展程序** → 选中仓库中的 **`sync-extension`** 文件夹；
3. 复制本机自动生成的 **`admin-token.txt`**（Docker 部署在 `./data/admin-token.txt`）；
4. 点击浏览器右上角同步扩展图标，填写网关地址 `http://127.0.0.1:8083` 与管理密码，点击 **一键同步**；
5. 打开 [http://127.0.0.1:8083/admin](http://127.0.0.1:8083/admin) 确认主力账号绿灯即可。

> **混池避坑**：如果同时导入了 Ultra 和 Pro/免费号，请在管理后台**只启用同档位主力号**（例如纯 Ultra 池），其余保持停用，避免套餐混用触发降级冷却。

---

## 一账号一独立代理池防连坐指南（v3.2.0 重点）

多账号共用同一出口 IP 高并发请求时，一旦该 IP 触发 Google 临时限流，容易连累同出口的其他账号。v3.2.0 原生支持**为每个启用账号分配独立出口代理**：

### 第 1 步：在 `stack-config.json` 配置 `proxy.pool`

打开根目录 `stack-config.json`（参考 `stack-config.example.json`），在 `proxy.pool` 填入你的多路代理节点（支持 HTTP / SOCKS5）：

```json
"proxy": {
  "url": "auto",
  "strict_binding": false,
  "pool": [
    { "name": "hk-node-1", "url": "http://127.0.0.1:7897", "weight": 1, "enabled": true },
    { "name": "jp-node-2", "url": "socks5://127.0.0.1:10808", "weight": 1, "enabled": true },
    { "name": "sg-node-3", "url": "http://127.0.0.1:7898", "weight": 1, "enabled": true }
  ]
}
```

> 也可通过环境变量 `WEBQUOTA_PROXY_POOL_JSON`（Docker 为 `PROXY_POOL_JSON`）注入同格式 JSON，优先级高于文件。

### 第 2 步：一键同步代理池并均衡分配给启用账号

```bash
python tools/bootstrap-stack.py sync-gateway --rebalance-proxies
```

该命令幂等同步节点至 `8083`，并仅对**已启用账号**按「最少绑定 → 高权重 → 低失败 → 小 ID」均匀绑定独立出口（已停用账号的绑定不会被触碰）。

### 第 3 步：巡检与侧栏查看代理状态

- **命令行体检**：运行 `./health.sh` 或 `health.cmd`（加 `--json` 可见 `proxy_pool` 与 `account_bindings` 详情）。
- **单节点测速**：在 8083 管理后台或通过 `POST http://127.0.0.1:8083/admin/api/proxies/{id}/check` 实测代理连通性与 `latency_ms`（成功后支持自动重置失败计数）。
- **Antigravity 侧栏「网页额度监控」**：顶部/底部状态条显示全池代理健康概况，每张账号卡片直接标出当前绑定的出口名称与节点健康状态（全程只读 SQLite，不读取含账密的 `url` 列，零额外 Google 请求）。

---

## 4 大客户端实操接入示例

所有客户端**统一连接 `127.0.0.1:8084`**（`8084` 会自动注入本机 `api-key.txt`，客户端填写任意非空占位 Key 即可）。

### 1. Antigravity Lab（桌面 IDE + 侧栏监控 + 2K 画图 MCP）
- Windows 运行 `install.cmd` 或 macOS/Linux 运行 `./install.sh` 后，自动注册 `gemini-4-helium`、`gemini-4-hydrogen`、`gemini-4-neon`、`gemini-4-carbon`、`gemini-web-media` MCP 及侧栏「网页额度监控」插件。
- **彻底重启一次 Antigravity Lab** 即可在模型下拉框选用 4 档模型，在右侧栏打开「网页额度监控」。

### 2. Claude Code CLI（Anthropic `/v1/messages`）
```bash
# macOS / Linux
export ANTHROPIC_BASE_URL="http://127.0.0.1:8084"
export ANTHROPIC_API_KEY="local-relay"
claude --model gemini-4-neon
```
```powershell
# Windows PowerShell
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8084"
$env:ANTHROPIC_API_KEY  = "local-relay"
claude --model gemini-4-neon
```

### 3. Codex CLI / OpenAI Responses API（`POST /v1/responses`）
在 `~/.codex/config.toml` 配置自定义 Provider：
```toml
model_provider = "local-gemini"
model = "gemini-4-neon"

[model_providers.local-gemini]
name = "Local Gemini Web Stack"
base_url = "http://127.0.0.1:8084/v1"
env_key = "LOCAL_GEMINI_KEY"
wire_api = "responses"
```
```bash
export LOCAL_GEMINI_KEY="local-relay"
codex
```
> 传统 OpenAI 客户端（Cursor / Cherry Studio / OpenAI Chat SDK）直接配置 Base URL `http://127.0.0.1:8084/v1`、API Key `local-relay` 即可走 `/v1/chat/completions`。

### 4. Google GenAI SDK / Gemini 原生客户端（`/v1beta/models/*`）
```python
from google import genai
from google.genai import types

client = genai.Client(
    api_key="local-relay",
    http_options=types.HttpOptions(base_url="http://127.0.0.1:8084"),
)
resp = client.models.generate_content(
    model="gemini-4-helium",
    contents="用一句话介绍本地中转栈。",
)
print(resp.text)
```
> 也支持 `generate_content_stream`（走 `:streamGenerateContent?alt=sse`）与 `count_tokens`；即使客户端以 `?key=...` 传参，8084 也会在写入 `relay-observe.jsonl` 前彻底脱敏。

### 5. Nano Banana 2K 生图 / 透明底 / 网页搜索 MCP
在任意支持 Streamable HTTP MCP 的客户端里添加：
```json
{
  "mcpServers": {
    "gemini-web-media": {
      "url": "http://127.0.0.1:8084/mcp"
    }
  }
}
```

---

## 常用模型选型建议

| 模型 ID | 定位 | 推荐用途 |
|---|---|---|
| `gemini-4-helium` | 极速轻量档（原 `gemini-4-hydrogen` 自动兼容） | **子代理 / 批量读文件 / 巡检 / 日常快问快答** |
| `gemini-4-helium-thinking` | 轻量思考档 | 需要适度推理又追求速度的脚本/整理任务 |
| `gemini-4-neon` | 均衡主力档 | 常规全栈编码、代码审查、长对话工具调用 |
| `gemini-4-carbon` | 高难攻坚档 | 复杂架构设计、疑难排障、对抗式深度审查 |
| `gemini-4-argon` / `gemini-4-argon-thinking` | Argon 扩展通道 | 特定偏好或备选通道测试 |

完整模型列表可通过 `http://127.0.0.1:8084/v1/models` 或 `http://127.0.0.1:8084/v1beta/models` 查看（默认暴露 25 个模型）。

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
# 1. Go 网关单测
(cd gateway && go vet ./... && go test -count=1 ./...)

# 2. Python 8084 中转、预算、守卫、Anthropic、v3.2 路由、初始化与外部 29 项门禁
(cd tools && python3 -m pytest -q && python3 recheck_v2_local.py && python3 recheck_v21_supp_local.py)

# 3. 侧栏额度监控插件（含代理只读测试）与 Cookie 同步扩展单测（需 Node.js 22+）
(cd plugins/web-quota-monitor/sidecars/monitor && node --test test_*.mjs)
(cd sync-extension && node --test test_sync_extension.mjs)
```

### 嵌入与维护同步
- 无头嵌入、Docker 变量与控制面 CLI 详见 **[EMBEDDING.md](./EMBEDDING.md)**。
- 维护者从本地生产目录防漂移同步：`python scripts/sync-from-prod.py --prod-root "<生产目录>" --plugin-root "<监控插件目录>" --dry-run`（自动保留仓内独有文件、强制 `sidecar.json` 中 `WEBQUOTA_ROOT=""` 并执行内置隐私零泄露扫描）。

---

## 开源许可与致谢

本项目采用 [MIT License](./LICENSE) 开源。核心上游项目与集成补丁致谢详见 [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)。
