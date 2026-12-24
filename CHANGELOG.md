# 更新日志（Changelog）

本文件记录 Antigravity × Gemini Web Stack 各正式版本的架构演进、关键修复与实测性能变化。

---

## [v4.0.1] - 2026-12-24

### 运行时安全与生命周期加固（同步 C1 级工程实践）
- **全端口 `SO_EXCLUSIVEADDRUSE` 防劫持监听**：
  - Go `8083` 网关新增 `listen_windows.go`（`net.ListenConfig.Control` + `windows.SO_EXCLUSIVEADDRUSE`），Python `8084` 中转 `RelayHTTPServer.server_bind` 同步开启 `socket.SO_EXCLUSIVEADDRUSE`，彻底阻断 Windows 同机 `SO_REUSEADDR` 端口抢占。
- **8084 中转 49 项请求头全分类清洗**：
  - `tools/relay_transport.py` 新增 `REQUEST_STRIP_HEADERS`、动态 `Connection:` 令牌解析与 `should_strip_upstream_request_header()`，在转发至上游前系统剥离凭据/身份类（`Cookie`、`CF-Access-*`、`X-Auth-Token` 等）、代理链伪造类（`Forwarded`、`X-Forwarded-*`、`X-Real-IP`、`X-Organization-UUID`、`Anthropic-Organization-Id` 等）以及逐跳防走私类（`Content-MD5`、`Content-Digest`、`Digest`、`Expect`、`Proxy-*` 与动态 `Connection` 列表头），同时保留合法业务头（`Content-Type`、`Anthropic-Version`、`Anthropic-Beta` 等）。
- **`NO_PROXY` 无损去重合并 + 全面消除命令行明文 `--admin-token`**：
  - `tools/runtime_config.py` 新增 `merge_no_proxy()` / `apply_merged_no_proxy()`，子进程启动时完整保留用户已有直连规则（如 Tailscale `*.ts.net`、Clash 内网段）并去重补齐 `127.0.0.1,localhost`。
  - `tools/start-all.py` 与 `tools/service-watchdog.py` 全部改为通过 `ADMIN_TOKEN` 环境变量向 8083 网关传递管理口令，彻底消除进程列表中的命令行明文凭据。
- **Windows 命名内核事件优雅退出握手**：
  - Go `8083`（`Local\AgyGeminiGatewayExit_<port>` + `--signal-exit` + `server.Shutdown` + `closeDB`）、Python `8084`（`Local\AgyGeminiRelayExit_<port>` + `--signal-exit`）与看门狗（`Local\AgyGeminiWatchdogExit_<hash>` + `--signal-exit`）统一接入优雅退出握手；`tools/stack-ctl.py` 在 Windows 下停服优先发命名事件等待进程自行刷盘释放互斥锁退出，仅在超时后才兜底强杀。

---

## [v4.0.0] - 2026-12-19

### 架构里程碑：两大部署模式（纯 Go 单二进制直连 vs Antigravity Lab 完整套件）
- **模式 A（纯 Go 单二进制极简模式，`--gateway-only` / `-GatewayOnly` / `GATEWAY_ONLY=1`）**：
  - **Go 8083 原生实现 Anthropic `/v1/messages`**：零 Python、零 Node 依赖，单文件二进制直接原生支持 OpenAI Chat Completions、Anthropic Messages（含 `x-api-key`/`Bearer`、`system` 计费头清洗、`text`/`image`/`document`/`tool_use`/`tool_result`/`thinking` 完整映射、服务端工具过滤、`tool_choice` 四态、延迟提交 SSE 状态机、跨块 `[cite]` 剥离与客户端断开 499 释放）、OpenAI Responses API 与 Google GenAI `/v1beta/models/*` 四大协议及 `/mcp`。
  - **Go 原生只读上下文预算引擎（`budget.go`）**：内置 27 只读工具白名单 + 55 高危写入/执行词阻断，写时复制 L1 折叠超大工具结果并严格守护原子工具组不变量；588KB 负载实测处理耗时 `< 3ms`；识别 `X-Relay-Budget-Applied: 1` 自动零开销跳过，避免与 8084 重复裁剪。
- **模式 B（Antigravity Lab 完整套件）**：保留 8084 Python 中转（480KB 三层渐进预算、工具契约观察守卫、多客户端免密聚合）、跨平台看门狗、Chrome Cookie 同步扩展与 Antigravity Lab 侧栏「网页额度监控」插件。

### 账号防风控与出口一致性闭环
- **阻断代理池直连泄漏**：配置代理池后（即使全节点冷却或禁用），后台轮换与主请求路径一律禁止空代理直连 Google，彻底杜绝真实本机 IP 暴露。
- **严格出口绑定与真实权重调度**：新增 `strict_proxy_binding` 配置项（模板与初始化默认开启）阻断跨出口漂移；代理池 `weight` 权重在加权路由与 `POST /admin/api/proxies/rebalance` 中按 `boundCount / max(weight, 1)` 精确生效；单号检测不篡改已有 `proxy_id` 绑定；删除代理自动清理健康快照。
- **浏览器单主控保活租约（`ext_sync_lease_min`，默认 25 分钟）**：`sync-extension` 同步 Cookie 后自动建立租约，租约期内 8083 后台轮换主动退让避免双端并发抢刷 `RotateCookies`，到期自动无缝接管；后台轮换新增 `±30%` 随机抖动与 `500~3500ms` 错峰，并保证 `mergeSetCookie` 确定性排序；扩展弹窗新增单主控租约状态展示与 30 分钟去重。
- **代理链全量升级 uTLS + HTTP/2 浏览器指纹**：所有 HTTP/HTTPS CONNECT 与 SOCKS5 代理隧道统一经由 `tls-client` 发出浏览器 uTLS ClientHello + ALPN HTTP/2 帧指纹，使用 `context.AfterFunc` 绑定流式响应体实现断连零协程泄漏，并解包脱敏底层 URL 错误。
- **冷却持久化与纯 SQLite 收敛**：新增 `strict_model_cooldowns` 持久化表（重启不丢失 429 冷却状态，`Retry-After >= 1`），`requests` 表幂等迁移 `request_id` 列，移除历史冗余多方言死代码并收敛为纯 SQLite 引擎。

### 全链路可观测、帧漂移哨兵与中转安全加固
- **端到端 `X-Request-ID` 贯穿**：四大协议全链路透传或自动生成 `X-Request-ID`，同步写入响应头、8084 `relay-observe.jsonl`（`rid`）与 8083 `gemini.db`（`requests.request_id`），实现跨进程毫秒级排障关联。
- **上游帧漂移哨兵**：新增 `GET /admin/api/drift`（鉴权保护）及管理台首页漂移状态卡片，实时统计滑动窗口内空帧率、未知模型回显与工具解析错误，提前发现上游协议变动。
- **8084 中转边界与 Fail-Closed 安全加固**：
  - 消除 2MiB 流式响应静默截断：溢出或预提交断流主动中止并返回 `502` 结构化错误，记录 `incomplete_stream`。
  - 强制 32MiB 请求体上限（定长 + chunked 均返回 `413`）；空 `Host` 头与 `/admin/*`、`/v1beta/models/../admin` 严格返回 `403`。
  - 新增 `GET /_relay/health?deep=1` 真实探测上游 8083 `/v1/models`（失联返回 `503`），Docker `HEALTHCHECK` 同步升级至 `?deep=1`。
  - 鉴权 Fail-Closed：`0.0.0.0` 非回环监听必须配置 `WEBQUOTA_RELAY_TOKEN`（`hmac.compare_digest` 校验，缺失时拒绝启动退出码 `2`；`127.0.0.1` 本机回环保持 Lab 免密兼容）。
- **Docker 与安装脚本安全升级**：`scripts/docker-entrypoint.py` 全量改用子进程环境变量传递 `ADMIN_TOKEN` / `API_KEY`（消除命令行明文凭据），`RELAY_HOST=0.0.0.0` 自动注入 `WEBQUOTA_RELAY_TOKEN`；`install.sh` / `scripts/install.ps1` 升级默认拉取 `v4.0.0` 并支持 `--gateway-only` / `-GatewayOnly` 单二进制安装。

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
