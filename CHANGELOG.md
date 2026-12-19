# 更新日志（Changelog）

本文件记录 Antigravity × Gemini Web Stack 各正式版本的架构演进、关键修复与实测性能变化。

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
