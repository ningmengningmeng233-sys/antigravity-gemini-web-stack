# 更新日志（Changelog）

本文件记录 Antigravity × Gemini Web Stack 各正式版本的架构演进、关键修复与实测性能变化。

---

## [v3.2.0] - 2026-12-19

### 跨平台与容器化部署（Windows / macOS / Linux / Docker 四端就绪）
- **五端静态预编译发行**：`scripts/build-gateway.sh` 与 GitHub Actions `release.yml` 统一产出 5 端零 CGO 静态单文件二进制（`windows-amd64`、`linux-amd64`、`linux-arm64`、`darwin-amd64`、`darwin-arm64`）与 `SHA256SUMS.txt`；`install.sh` / `scripts/install.ps1` 自动识别系统与架构下载并校验 SHA-256。
- **macOS / Linux 一键脚本**：新增 `install.sh`、`start.sh`、`stop.sh`、`health.sh`（严格 LF 换行 + `set -euo pipefail`，配套 `.gitattributes` 防跨平台换行污染），全链路支持 POSIX `fcntl.flock` 单实例锁、`ps` / `SIGTERM -> SIGKILL` 进程治理与三端 Antigravity Lab 自动发现。
- **Docker 一键部署**：新增多阶段 `Dockerfile`（`golang:1.26-alpine` → `python:3.12-slim`，非 root `10001:10001` 运行、`/data` 持久化卷、内置 `HEALTHCHECK`）、`docker-compose.yml`（默认仅绑定 `127.0.0.1`）与 `scripts/docker-entrypoint.py`（双进程逆序优雅停机，容器内支持受限 `0.0.0.0` 绑定，宿主机维持 `127.0.0.1` 锁死）。
- **CI / Release 自动化门禁**：新增 `.github/workflows/ci.yml` 与 `.github/workflows/release.yml`，覆盖 Go / Python / Node / Shell LF / YAML / 隐私零泄露全套门禁。

### 一账号一独立代理池（防连坐隔离与一键重平衡）
- **Go 8083 网关代理隔离管理**：
  - `PUT / PATCH / POST /admin/api/cookies` 支持显式绑定或清除 `proxy_id`（非法 `proxy_id` 返回 `400` 拦截）。
  - `GET /admin/api/cookies` 增量返回 `proxy_id`、`proxy_name`、`proxy_enabled`、`proxy_fail_count` 摘要字段。
  - 新增 `POST /admin/api/proxies/{id}/check`（鉴权保护 + 8 秒超时 + `reset_on_ok` 成功后自动清零失败计数，返回 `ok` 与 `latency_ms`）。
  - 新增 `POST /admin/api/proxies/rebalance`（仅针对已启用账号，按最少绑定 → 高权重 → 低失败 → 小 ID 公平分配独立出口，停用账号零触碰）。
- **配置层与初始化闭环**：`stack-config.json` 支持 `proxy.pool` 与 `proxy.strict_binding`（或环境变量 `WEBQUOTA_PROXY_POOL_JSON` / `PROXY_POOL_JSON`），执行 `python tools/bootstrap-stack.py sync-gateway --rebalance-proxies` 可幂等同步多节点至 8083 并自动重平衡；`health-check.py` 支持多代理节点连通探测与账号绑定汇总。
- **侧栏「网页额度监控」代理状态可视化**：只读查询本地 `proxies` 表与 `accounts.proxy_id`（绝不读取含账密的 `url` 列，零新增 Google 远端请求，旧库优雅降级），在账号卡片与顶部/底部代理池状态条直观展示每个账号的绑定出口名称与健康状态。

### 协议生态扩展（4 大协议全打通）
- **8084 中转新增原生协议路由**：在原有 OpenAI `/v1/chat/completions`、Anthropic `/v1/messages` 与 `/mcp` 基础上，正式放行：
  - **OpenAI Responses API**：`POST /v1/responses`（适配 Codex CLI 与新版 OpenAI SDK）。
  - **Google GenAI 原生 API**：`GET /v1beta/models` 与 `POST /v1beta/models/{model}:{generateContent|streamGenerateContent|countTokens}`（支持 `?alt=sse` 流式传输，适配 Google GenAI SDK / Gemini CLI）。
- **安全与隐私强化**：严格正则校验 `/v1beta/models/*` 路由，阻断 `../` 路径穿越、`%` 编码绕过与非白名单动作（如 `:delete`）；`/admin/*`、`/.well-known/*`、`GET /v1/responses` 继续严格返回 `403`；新增 `strip_sensitive_query_params` 彻底剥离 `?key=` 参数，确保可观测日志 `relay-observe.jsonl` 零密钥落盘。

### 全链路并发与代码质量收敛
- **8083 媒体与主路径全量纳入 `accountFlight`**：将 `videos.go`、`image_fallback.go`、`mcp_media.go`、`strict_model.go`、`client.go` 全部接入最少在途计数与 `PinInFlightHeld` 防双计机制，确保断连与异常下幂等 `defer` 释放槽位；完善 `/v1/responses` 与 `/v1beta` 四种鉴权与 `r.Context()` 取消传播。
- **8084 中转模块进一步解耦**：拆分 `tools/relay_fallback.py`（728L）与 `tools/relay_stream.py`（659L），均 `<1000L` 且 100% 保持兼容导出；`tools/relay_anthropic_handler.py` 观测日志收敛为单点 `_record_observe`。

---

## [v3.1.0] - 2026-12-19

### 核心架构解耦
- **Python 8084 中转层模块化拆分**：将原单体 `tools/local-relay.py` 按职责拆分为高内聚子模块，同时完整保留原有公开符号与测试兼容性（零循环导入）：
  - `tools/relay_transport.py`：上游连接管理、断连监听与传输层原语
  - `tools/relay_observability.py`：结构化可观测日志（`relay-observe.jsonl`）与遥测汇总
  - `tools/relay_preprocess.py`：消息规范化、480KB 预算接入与大上下文高速预处理
  - `tools/relay_anthropic_handler.py`：Anthropic `/v1/messages` 协议适配、流式事件翻译与晚到思考过滤
  - `tools/relay_stream.py`：OpenAI/上游 SSE 流式转发、延迟提交门禁与断连回收
- **侧栏监控插件（`web-quota-monitor`）模块化拆分**：将 `quota_service.mjs` 与 `ui.mjs` 拆分为 `quota_paths.mjs`、`quota_rate_limit.mjs`、`quota_fetcher.mjs`、`ui_styles.mjs`、`ui_client.mjs`，导出接口与 HTML 输出保持 100% 兼容。
- **仓库维护防漂移工具**：新增 `scripts/sync-from-prod.py`（支持 `--prod-root`、`--plugin-root`、`--dry-run` 与内置零泄露隐私扫描，自动保持 `sidecar.json` 中 `WEBQUOTA_ROOT=""`），移除旧废弃脚本 `tools/register-plugins.py`。

### 关键修复与可靠性加固
- **Go 8083 网关并发与配额调度加固**：
  - 对话主路径接入 **least-in-flight（最少在途请求优先）** 动态账号分派，配合 `Once + defer` 确保槽位释放零泄漏，严格遵循 `pickMu -> inFlightMu` 锁序。
  - 修复配额重置时间判定逻辑（`0.99` 用完水位恢复并取最晚，`0.90` 高水位仅兜底并取最早），引入 `singleflight` 与 CAS 防并发雪崩，新增 `gate_hold_ms` 观测指标。
  - 保留 `isKnownModelFamily` 跨族防降级安全兜底，避免配额耗尽时静默降级至低档模型。
- **Anthropic `/v1/messages` 流式断连秒级透传**：
  - 修复 `Connection: close` 场景下套接字被剥离导致上游无法感知断连的问题；实机验收客户端断开后 `<100ms` 透传至 8083 记录 `status=499` 并释放账号，`relay-observe.jsonl` 准确记录 `cancelled=true`。
  - 修复晚到思考（late reasoning）过滤边界，强化响应头延迟提交前丢弃 `: ping` 保活帧、不触发提前提交的安全红线。
- **Cookie 同步扩展（`sync-extension`）**：优化同步交互并新增 `test_sync_extension.mjs` 自动化契约测试。

### 性能与测试门禁
- **大上下文预处理提速 ~20x**：600KB 负载由 ~484ms 降至 ~25ms，1.5MB 负载由 ~1463ms 降至 ~66ms，且 5 类负载 × 2 种模式输出与预算遥测（`telemetry_est_B == budget_P_B`）零偏差。
- **全栈自动化测试覆盖**：新增 `gateway/internal/app/v31_core_test.go`、`tools/test_relay_v31.py`、`plugins/web-quota-monitor/sidecars/monitor/test_quota_contracts.mjs` 与 `sync-extension/test_sync_extension.mjs`；升级 `scripts/install.ps1` 默认拉取 `v3.1.0` 预编译二进制。

---

## [v3.0.1] - 2026-12-16

- 首个跨电脑一键部署公开版本（`install.cmd` / `scripts/install.ps1` / `tools/bootstrap-stack.py`）。
- 完整集成 8083 Go 网关、8084 Python 双协议中转（OpenAI + Anthropic + Nano Banana 2K/搜索 MCP）、480KB 三层上下文预算、单实例看门狗、Chrome Cookie 同步扩展与 Antigravity Lab 侧栏「网页额度监控」插件。
- 默认 `127.0.0.1` 仅本机监听、8084 严禁反代 `/admin/*`、支持 SHA-256 校验预编译单文件下载。
